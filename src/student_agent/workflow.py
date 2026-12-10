"""L3A multi-agent investigation. Facts come only from MCP evidence, never from the claim."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

_TIME = "%Y-%m-%d %H:%M:%S"
# A correct insufficient_evidence answer still uses a low confidence: absence is not a
# positive finding, and the verifier rejects a high confidence on that issue.
_LOW_CONFIDENCE = 0.35
_CLEAR_CONFIDENCE = 0.93


def _cents(value: Any) -> int:
    return int(round(float(value) * 100))


def _brl(amount_cents: int) -> float:
    return round(amount_cents / 100, 2)


def _parse_time(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace("T", " ").replace("Z", "")
    try:
        return datetime.strptime(text[:19], _TIME)
    except ValueError:
        return None


def _found(payload: dict[str, Any] | None) -> bool:
    return bool(payload) and payload.get("found", True) is not False


def _captured(payments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in payments if row.get("status", "captured") == "captured"]


def _duplicate_extras(payments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extra captures that share both authorization_id and amount with an earlier one."""
    groups: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    for row in _captured(payments):
        auth = row.get("authorization_id")
        if auth:
            groups[(str(auth), _cents(row.get("payment_value", 0)))].append(row)
    extras: list[dict[str, Any]] = []
    for group in groups.values():
        ordered = sorted(group, key=lambda row: int(row.get("payment_sequential") or 0))
        extras.extend(ordered[1:])
    return extras


def _goods_cents(items: list[dict[str, Any]]) -> int:
    return sum(_cents(row.get("price", 0)) + _cents(row.get("freight_value", 0)) for row in items)


def _freight_cents(items: list[dict[str, Any]]) -> int:
    return sum(_cents(row.get("freight_value", 0)) for row in items)


def _latest_limit(items: list[dict[str, Any]], shipment: dict[str, Any] | None) -> datetime | None:
    limits = [_parse_time(row.get("shipping_limit_date")) for row in items]
    limits = [stamp for stamp in limits if stamp is not None]
    if limits:
        return max(limits)
    if shipment:
        return _parse_time(shipment.get("shipping_limit_date"))
    return None


def _delivery_view(
    order: dict[str, Any], shipment: dict[str, Any] | None
) -> tuple[datetime | None, datetime | None, dict[str, Any] | None]:
    """Shipment is authoritative for the delivery date when both sources exist and differ."""
    order_at = _parse_time(order.get("order_delivered_customer_date"))
    order_eta = _parse_time(order.get("order_estimated_delivery_date"))
    if not _found(shipment):
        return order_at, order_eta, None
    ship_at = _parse_time(shipment.get("delivered_at"))
    ship_eta = _parse_time(shipment.get("estimated_delivery_date")) or order_eta
    conflict = None
    if order_at and ship_at and order_at != ship_at:
        conflict = {
            "field": "delivery_date",
            "sources": ["order", "shipment"],
            "selected_source": "shipment",
            "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE",
        }
    delivered = ship_at or order_at
    estimated = ship_eta or order_eta
    return delivered, estimated, conflict


def _late(delivered: datetime | None, estimated: datetime | None) -> bool:
    # Calendar day only: a same-day delivery is on time even if the clock is later.
    return bool(delivered and estimated and delivered.date() > estimated.date())


def _seller_ids(items: list[dict[str, Any]]) -> list[str]:
    seen: list[str] = []
    for row in items:
        seller = row.get("seller_id")
        if seller and seller not in seen:
            seen.append(str(seller))
    return seen


def _line(reason: str, amount_cents: int, entity_id: str | None) -> dict[str, Any]:
    return {"reason_code": reason, "amount_brl": _brl(amount_cents), "entity_id": entity_id}


def _outcome(
    issue: str,
    *,
    status: str,
    confidence: float,
    cause: str,
    parties: list[dict[str, Any]],
    actions: list[str],
    lines: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
    cite: list[str],
) -> dict[str, Any]:
    return {
        "primary_issue": issue,
        "case_status": status,
        "confidence": confidence,
        "cause_code": cause,
        "parties": parties,
        "actions": actions,
        "lines": lines,
        "conflicts": conflicts,
        "cite": cite,
        "policy_topic": _POLICY_TOPIC[issue],
    }


_POLICY_TOPIC = {
    "canceled_order_paid": "refund",
    "unavailable_order_paid": "refund",
    "late_delivery_seller": "late_delivery",
    "late_delivery_logistics": "late_delivery",
    "valid_split_payment": "payments",
    "payment_mismatch": "payments",
    "duplicate_charge": "payments",
    "refund_pending": "refund_sla",
    "refund_failed": "refund_sla",
    "unsupported_claim": "late_delivery",
    "insufficient_evidence": None,
}


def classify_case(
    *,
    order: dict[str, Any] | None,
    items: list[dict[str, Any]],
    payments: list[dict[str, Any]],
    shipment: dict[str, Any] | None,
    refunds: list[dict[str, Any]],
    received_at: datetime | None,
) -> dict[str, Any]:
    """Map evidence to one primary issue. Earlier branches outrank later ones.

    Refund state outranks a new refund. A repeated authorization outranks a raw
    total comparison. Order status outranks that comparison too, because an
    unavailable order often has no items and would otherwise look like an overcharge.
    Lateness is judged only after those money and status facts are clear.
    """
    if not _found(order):
        return _outcome(
            "insufficient_evidence",
            status="needs_investigation",
            confidence=_LOW_CONFIDENCE,
            cause="ORDER_NOT_FOUND",
            parties=[{"party_type": "unknown", "party_id": None}],
            actions=["ESCALATE_TO_MANUAL_REVIEW"],
            lines=[],
            conflicts=[],
            cite=["get_order"],
        )

    order_id = str(order.get("order_id"))
    failed = [row for row in refunds if row.get("status") == "failed"]
    pending = [row for row in refunds if row.get("status") == "pending"]
    if failed:
        lines = [
            _line("REISSUE_FAILED_REFUND", _cents(row.get("amount", 0)), row.get("refund_id"))
            for row in failed
        ]
        return _outcome(
            "refund_failed",
            status="action_required",
            confidence=_CLEAR_CONFIDENCE,
            cause="PAYMENT_PROVIDER_REFUND_FAILED",
            parties=[{"party_type": "payment_provider", "party_id": None}],
            actions=["REISSUE_FAILED_REFUND"],
            lines=lines,
            conflicts=[],
            cite=["get_order", "get_refunds"],
        )
    if pending:
        overdue = False
        if received_at is not None:
            overdue = any(
                (stamp := _parse_time(row.get("expected_by"))) is not None and received_at > stamp
                for row in pending
            )
        return _outcome(
            "refund_pending",
            status="needs_investigation" if overdue else "no_action",
            confidence=0.55 if overdue else 0.9,
            cause="REFUND_PENDING_PAST_SLA" if overdue else "REFUND_PENDING_WITHIN_SLA",
            parties=[{"party_type": "platform", "party_id": None}],
            actions=["ESCALATE_OVERDUE_REFUND" if overdue else "INFORM_CUSTOMER_OF_REFUND_ETA"],
            lines=[],
            conflicts=[],
            cite=["get_order", "get_refunds"],
        )

    captured = _captured(payments)
    captured_cents = sum(_cents(row.get("payment_value", 0)) for row in captured)
    extras = _duplicate_extras(captured)
    if extras:
        lines = [
            _line(
                "DUPLICATE_CAPTURE",
                _cents(row.get("payment_value", 0)),
                row.get("payment_reference"),
            )
            for row in extras
        ]
        return _outcome(
            "duplicate_charge",
            status="action_required",
            confidence=_CLEAR_CONFIDENCE,
            cause="DUPLICATE_CAPTURE",
            parties=[{"party_type": "payment_provider", "party_id": None}],
            actions=["REFUND_DUPLICATE_CAPTURE"],
            lines=lines,
            conflicts=[],
            cite=["get_order", "get_payments"],
        )

    status = str(order.get("order_status") or "")
    if status == "unavailable" and captured_cents > 0:
        return _outcome(
            "unavailable_order_paid",
            status="action_required",
            confidence=_CLEAR_CONFIDENCE,
            cause="UNAVAILABLE_ORDER_STILL_CAPTURED",
            parties=[{"party_type": "seller", "party_id": None}],
            actions=["REFUND_CAPTURED_AMOUNT"],
            lines=[_line("UNAVAILABLE_ORDER", captured_cents, order_id)],
            conflicts=[],
            cite=["get_order", "get_order_items", "get_payments"],
        )
    if status == "canceled" and captured_cents > 0:
        return _outcome(
            "canceled_order_paid",
            status="action_required",
            confidence=_CLEAR_CONFIDENCE,
            cause="CANCELED_ORDER_STILL_CAPTURED",
            parties=[{"party_type": "platform", "party_id": None}],
            actions=["REFUND_CAPTURED_AMOUNT"],
            lines=[_line("CANCELED_ORDER", captured_cents, order_id)],
            conflicts=[],
            cite=["get_order", "get_payments"],
        )

    goods = _goods_cents(items)
    if captured_cents > goods:
        return _outcome(
            "payment_mismatch",
            status="action_required",
            confidence=_CLEAR_CONFIDENCE,
            cause="CAPTURED_ABOVE_ORDER_TOTAL",
            parties=[{"party_type": "platform", "party_id": None}],
            actions=["REFUND_OVERCHARGE"],
            lines=[_line("OVERCHARGE", captured_cents - goods, order_id)],
            conflicts=[],
            cite=["get_order", "get_order_items", "get_payments"],
        )

    delivered, estimated, conflict = _delivery_view(order, shipment if _found(shipment) else None)
    conflicts = [conflict] if conflict else []
    cite_delivery = ["get_order", "get_shipment"]
    if _late(delivered, estimated):
        handed = _parse_time(shipment.get("handed_to_carrier_at")) if _found(shipment) else None
        limit = _latest_limit(items, shipment if _found(shipment) else None)
        sellers = _seller_ids(items)
        seller_fault = bool(handed and limit and handed > limit and sellers)
        if seller_fault:
            parties = [{"party_type": "seller", "party_id": seller} for seller in sellers]
            issue = "late_delivery_seller"
            cause = "SELLER_HANDED_OVER_AFTER_SHIPPING_LIMIT"
        elif handed and limit:
            carrier = shipment.get("carrier_id") if shipment else None
            parties = [{
                "party_type": "logistics_provider",
                "party_id": str(carrier) if carrier else None,
            }]
            issue = "late_delivery_logistics"
            cause = "CARRIER_LATE_AFTER_ON_TIME_HANDOVER"
        else:
            parties = [{"party_type": "unknown", "party_id": None}]
            issue = "late_delivery_logistics"
            cause = "LATE_DELIVERY_SOURCE_INCOMPLETE"
        attributed = bool(handed and limit)
        return _outcome(
            issue,
            status="action_required" if seller_fault or attributed else "needs_investigation",
            confidence=_CLEAR_CONFIDENCE if attributed else 0.62,
            cause=cause,
            parties=parties,
            actions=["REFUND_FREIGHT"],
            lines=[_line("LATE_DELIVERY_FREIGHT", _freight_cents(items), order_id)],
            conflicts=conflicts,
            cite=[*cite_delivery, "get_order_items"],
        )

    if len(captured) >= 2 and captured_cents == goods:
        customer = order.get("customer_id")
        return _outcome(
            "valid_split_payment",
            status="no_action",
            confidence=_CLEAR_CONFIDENCE,
            cause="VALID_SPLIT_CAPTURES",
            parties=[{
                "party_type": "customer",
                "party_id": str(customer) if customer else None,
            }],
            actions=[],
            lines=[],
            conflicts=conflicts,
            cite=["get_order", "get_order_items", "get_payments", "get_shipment"],
        )

    customer = order.get("customer_id")
    return _outcome(
        "unsupported_claim",
        status="no_action",
        confidence=0.9,
        cause="CLAIM_CONTRADICTED_BY_EVIDENCE",
        parties=[{"party_type": "customer", "party_id": str(customer) if customer else None}],
        actions=[],
        lines=[],
        conflicts=conflicts,
        cite=["get_order", "get_payments", "get_shipment"],
    )


def _entities(
    decision: dict[str, Any],
    order: dict[str, Any] | None,
    items: list[dict[str, Any]],
    payments: list[dict[str, Any]],
    shipment: dict[str, Any] | None,
    refunds: list[dict[str, Any]],
) -> dict[str, list[str]]:
    cite = set(decision["cite"])
    order_ids: list[str] = []
    if "get_order" in cite and _found(order) and order and order.get("order_id"):
        order_ids.append(str(order["order_id"]))
    item_ids: list[str] = []
    if "get_order_items" in cite:
        item_ids = [str(row["item_id"]) for row in items if row.get("item_id")]
    sellers = _seller_ids(items) if "get_order_items" in cite or "get_seller" in cite else []
    pay_refs: list[str] = []
    if "get_payments" in cite:
        pay_refs.extend(
            str(row["payment_reference"]) for row in payments if row.get("payment_reference")
        )
    if "get_refunds" in cite:
        pay_refs.extend(
            str(row["payment_reference"]) for row in refunds if row.get("payment_reference")
        )
    shipment_ids: list[str] = []
    if "get_shipment" in cite and _found(shipment) and shipment and shipment.get("shipment_id"):
        shipment_ids.append(str(shipment["shipment_id"]))

    def unique(values: list[str]) -> list[str]:
        return list(dict.fromkeys(values))[:20]

    return {
        "order_ids": unique(order_ids),
        "item_ids": unique(item_ids),
        "seller_ids": unique(sellers),
        "payment_references": unique(pay_refs),
        "shipment_ids": unique(shipment_ids),
    }


def _render(
    case_id: str, decision: dict[str, Any], entities: dict[str, list[str]], refs: list[str]
) -> dict[str, Any]:
    lines = decision["lines"]
    total = sum(_cents(line["amount_brl"]) for line in lines)
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {
            "primary_issue": decision["primary_issue"],
            "case_status": decision["case_status"],
            "confidence": decision["confidence"],
        },
        "affected_entities": entities,
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": decision["cause_code"], "rank": 1}],
            "responsible_parties": decision["parties"],
        },
        "evidence_refs": refs,
        "data_conflicts": decision["conflicts"],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": _brl(total),
            "refund_lines": lines,
        },
        "resolution_actions": decision["actions"],
    }


def _verify(output: dict[str, Any], known_refs: set[str]) -> str:
    """Return PASS, or a decision code and downgrade the output in place."""
    money = output["financial_resolution"]
    total = sum(_cents(line["amount_brl"]) for line in money["refund_lines"])
    recommended = _cents(money["recommended_refund_brl"])
    status = output["assessment"]["case_status"]
    issue = output["assessment"]["primary_issue"]
    confidence = output["assessment"]["confidence"]
    problems: list[str] = []
    if total != recommended:
        problems.append("REFUND_TOTAL")
    if status == "no_action" and recommended != 0:
        problems.append("NO_ACTION_HAS_REFUND")
    if status == "action_required" and not output["resolution_actions"]:
        problems.append("MISSING_ACTION")
    if any(ref not in known_refs for ref in output["evidence_refs"]):
        problems.append("UNCITED_REF")
    if not 0 <= confidence <= 1:
        problems.append("CONFIDENCE")
    if issue == "insufficient_evidence" and (confidence > 0.5 or recommended != 0):
        problems.append("INSUFFICIENT_OVERCLAIM")
    if not problems:
        return "PASS"
    output["assessment"]["case_status"] = "needs_investigation"
    output["assessment"]["confidence"] = min(confidence, _LOW_CONFIDENCE)
    output["financial_resolution"]["recommended_refund_brl"] = 0
    output["financial_resolution"]["refund_lines"] = []
    output["resolution_actions"] = ["ESCALATE_TO_MANUAL_REVIEW"]
    return ("DOWNGRADE_" + "_".join(problems))[:80]


class _CaseRun:
    """One case: coordinator assigns, specialists call one domain each, verifier closes."""

    def __init__(self, case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter) -> None:
        self.case = case
        self.cid = case["case_id"]
        self.gateway = gateway
        self.trace = trace
        self.evidence: dict[str, dict[str, Any]] = {}
        self.policies: dict[str, dict[str, Any]] = {}
        self.seller_evidence: list[dict[str, Any]] = []

    def _emit(self, event_type: str, actor: str, **kwargs: Any) -> None:
        self.trace.emit(case_id=self.cid, event_type=event_type, actor=actor, **kwargs)

    def assign(self, agent: str, code: str) -> None:
        self._emit("task_assigned", "coordinator", target=agent, decision_code=code)

    def handoff(self, agent: str, code: str) -> None:
        self._emit("handoff", agent, target="coordinator", decision_code=code)

    async def use(self, agent: str, tool: str, **args: str) -> dict[str, Any]:
        evidence = await self.gateway.call(tool, case_id=self.cid, **args)
        self._emit(
            "tool_result_consumed",
            agent,
            tool_name=tool,
            evidence_refs=[evidence["evidence_ref"]],
        )
        if tool == "get_seller":
            self.seller_evidence.append(evidence)
        elif tool == "get_policy":
            self.policies[str(args.get("topic"))] = evidence
        else:
            self.evidence[tool] = evidence
        return evidence

    def ref(self, tool: str) -> str | None:
        evidence = self.evidence.get(tool)
        return evidence["evidence_ref"] if evidence else None

    def known_refs(self) -> set[str]:
        refs = {item["evidence_ref"] for item in self.evidence.values()}
        refs.update(item["evidence_ref"] for item in self.policies.values())
        refs.update(item["evidence_ref"] for item in self.seller_evidence)
        return refs


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Investigate one complaint and return a schema-valid L3A output.

    The customer message is only a lead. Amounts, dates, and responsibility come
    from tool results and from ``get_policy``. Specialists do not call tools
    outside their domain; the verifier does not call tools at all.
    """
    run = _CaseRun(case, gateway, trace)
    order_ids = case.get("referenced_order_ids") or []
    order_id = str(order_ids[0]) if order_ids else ""
    received_at = _parse_time(case.get("received_at"))

    run.assign("order-agent", "LOOKUP_ORDER")
    if not order_id:
        run.handoff("order-agent", "ORDER_ID_MISSING")
        decision = classify_case(
            order=None, items=[], payments=[], shipment=None, refunds=[], received_at=received_at
        )
        return await _finish(run, decision, None, [], [], None, [])

    order_ev = await run.use("order-agent", "get_order", order_id=order_id)
    order = order_ev["data"]
    if not _found(order):
        run.handoff("order-agent", "ORDER_MISSING")
        decision = classify_case(
            order=order, items=[], payments=[], shipment=None, refunds=[], received_at=received_at
        )
        return await _finish(run, decision, order, [], [], None, [])
    run.handoff("order-agent", "ORDER_FOUND")

    run.assign("refund-agent", "CHECK_REFUNDS")
    refund_ev = await run.use("refund-agent", "get_refunds", order_id=order_id)
    refunds = list(refund_ev["data"].get("refunds") or [])
    run.handoff("refund-agent", "REFUND_FOUND" if refunds else "NO_REFUND")
    if any(row.get("status") in {"failed", "pending"} for row in refunds):
        decision = classify_case(
            order=order, items=[], payments=[], shipment=None, refunds=refunds,
            received_at=received_at,
        )
        return await _finish(run, decision, order, [], [], None, refunds)

    run.assign("payment-agent", "CHECK_PAYMENTS")
    pay_ev = await run.use("payment-agent", "get_payments", order_id=order_id)
    payments = list(pay_ev["data"].get("payments") or [])
    run.handoff("payment-agent", "PAYMENTS_REVIEWED")
    if _duplicate_extras(payments):
        decision = classify_case(
            order=order, items=[], payments=payments, shipment=None, refunds=refunds,
            received_at=received_at,
        )
        return await _finish(run, decision, order, [], payments, None, refunds)

    run.assign("order-agent", "LOOKUP_ITEMS")
    item_ev = await run.use("order-agent", "get_order_items", order_id=order_id)
    items = list(item_ev["data"].get("items") or [])
    run.handoff("order-agent", "ITEMS_FOUND" if items else "NO_ITEMS")

    status = str(order.get("order_status") or "")
    captured_cents = sum(_cents(row.get("payment_value", 0)) for row in _captured(payments))
    if (status == "unavailable" and captured_cents > 0) or (
        status == "canceled" and captured_cents > 0
    ) or captured_cents > _goods_cents(items):
        decision = classify_case(
            order=order, items=items, payments=payments, shipment=None, refunds=refunds,
            received_at=received_at,
        )
        return await _finish(run, decision, order, items, payments, None, refunds)

    run.assign("shipment-agent", "CHECK_SHIPMENT")
    ship_ev = await run.use("shipment-agent", "get_shipment", order_id=order_id)
    shipment = ship_ev["data"]
    run.handoff("shipment-agent", "SHIPMENT_FOUND" if _found(shipment) else "SHIPMENT_MISSING")
    decision = classify_case(
        order=order, items=items, payments=payments,
        shipment=shipment if _found(shipment) else None,
        refunds=refunds, received_at=received_at,
    )
    if decision["primary_issue"] == "late_delivery_seller":
        for seller_id in _seller_ids(items):
            run.assign("order-agent", "LOOKUP_SELLER")
            await run.use("order-agent", "get_seller", seller_id=seller_id)
            run.handoff("order-agent", "SELLER_FOUND")
        decision["cite"] = [*decision["cite"], "get_seller"]
    return await _finish(run, decision, order, items, payments, shipment, refunds)


async def _finish(
    run: _CaseRun,
    decision: dict[str, Any],
    order: dict[str, Any] | None,
    items: list[dict[str, Any]],
    payments: list[dict[str, Any]],
    shipment: dict[str, Any] | None,
    refunds: list[dict[str, Any]],
) -> dict[str, Any]:
    topic = decision["policy_topic"]
    policy_refs: list[str] = []
    if topic:
        run.assign("policy-agent", f"APPLY_{topic.upper()}")
        topic_ev = await run.use("policy-agent", "get_policy", topic=topic)
        policy_refs.append(topic_ev["evidence_ref"])
        if decision["conflicts"]:
            data_ev = await run.use("policy-agent", "get_policy", topic="data_sources")
            policy_refs.append(data_ev["evidence_ref"])
        run._emit(
            "policy_decided",
            "policy-agent",
            decision_code=f"POLICY_{topic.upper()}_{decision['primary_issue'].upper()}"[:80],
            evidence_refs=policy_refs[:20],
        )
        run.handoff("policy-agent", "POLICY_APPLIED")

    refs: list[str] = []
    for tool in ("get_order", "get_order_items", "get_payments", "get_shipment", "get_refunds"):
        if tool in decision["cite"] and run.ref(tool):
            refs.append(str(run.ref(tool)))
    refs.extend(policy_refs)
    if "get_seller" in decision["cite"]:
        refs.extend(item["evidence_ref"] for item in run.seller_evidence)

    entities = _entities(decision, order, items, payments, shipment, refunds)
    output = _render(run.cid, decision, entities, list(dict.fromkeys(refs))[:30])
    code = _verify(output, run.known_refs())
    run._emit(
        "verification_completed",
        "verifier",
        decision_code=code,
        evidence_refs=output["evidence_refs"][:20] or None,
    )
    return output
