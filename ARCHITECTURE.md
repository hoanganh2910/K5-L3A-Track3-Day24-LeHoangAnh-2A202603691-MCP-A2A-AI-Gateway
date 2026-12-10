# Architecture Record · Day 24 · Track 3

Thiết kế của `solve_case` trong `src/student_agent/workflow.py`. Lời khách chỉ là đầu mối. Mọi số tiền, ngày và bên chịu trách nhiệm lấy từ evidence MCP và từ `get_policy`.

## 1. System overview

`day24 run` đọc `inputs/<case_id>.json`, ghi `case_received`, rồi gọi `solve_case(case, gateway, trace)`.

```text
input
  → coordinator
      → order-agent      get_order, get_order_items, get_seller
      → refund-agent     get_refunds
      → payment-agent    get_payments
      → shipment-agent   get_shipment
      → policy-agent     get_policy
      → verifier         không gọi tool
  → output JSON + trace (task_assigned, tool_result_consumed, handoff,
    policy_decided, verification_completed)
  → CLI ghi case_finalized
```

Gateway là `ResilientGateway`: cùng `(case_id, tool, args)` chỉ tới server một lần, lỗi tạm thời được retry tối đa 3 lần. Hết retry thì `GatewayError` nổi lên và CLI ghi fallback `insufficient_evidence` cho đúng case đó, không đoán dữ liệu.

Thứ tự kết luận, cái đứng trước thắng cái đứng sau:

1. Đơn không có trong nguồn (`found=false`) → `insufficient_evidence`.
2. Có refund `failed` → `refund_failed` (làm lại đúng số tiền refund, không hoàn thêm một lần nữa).
3. Có refund `pending` → `refund_pending` (không phát hành refund mới khi còn trong hạn).
4. Hai capture cùng `authorization_id` và cùng số tiền → `duplicate_charge`.
5. `order_status=unavailable` và đã capture → `unavailable_order_paid`.
6. `order_status=canceled` và đã capture → `canceled_order_paid`.
7. Tổng capture lớn hơn giá hàng + phí ship → `payment_mismatch`.
8. Ngày giao (ngày lịch) sau ngày ước tính → `late_delivery_seller` hoặc `late_delivery_logistics`.
9. Nhiều capture, tổng khớp giá hàng + phí ship, không trễ → `valid_split_payment`.
10. Còn lại, evidence bác lời khách → `unsupported_claim`.

Bước 5 đứng trước bước 7 vì đơn hết hàng thường có `items: []`. Nếu so tiền trước, tổng hàng bằng 0 sẽ bị coi nhầm là thu thừa.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case_id`, `referenced_order_ids`, `received_at` | Giao việc, không gọi tool | `task_assigned` |
| Order/item | `order_id`, sau đó `seller_id` nếu seller chịu trách nhiệm | `get_order`, `get_order_items`, `get_seller` | `ORDER_FOUND` / `ORDER_MISSING` / `ITEMS_FOUND` / `NO_ITEMS` / `SELLER_FOUND` |
| Payment | `order_id` | `get_payments`: capture, authorization, tổng tiền | `PAYMENTS_REVIEWED` |
| Shipment | `order_id` | `get_shipment`: ngày giao, ngày bàn giao, hãng | `SHIPMENT_FOUND` / `SHIPMENT_MISSING`. Chỉ được gọi khi refund, trùng authorization, trạng thái đơn và thu thừa không giải quyết được case |
| Refund | `order_id` | `get_refunds` | `REFUND_FOUND` / `NO_REFUND` |
| Policy | `topic` | `get_policy`. Topic: `refund`, `late_delivery`, `refund_sla`, `payments`; thêm `data_sources` khi hai ngày giao lệch nhau | `policy_decided`, `POLICY_APPLIED` |
| Verifier | output nháp và tập ref đã nhận trong case | Không gọi tool. Kiểm tổng tiền, trạng thái, ref, confidence | `verification_completed` (`PASS` hoặc `DOWNGRADE_...`) |

Không agent nào gọi `get_customer` hay `get_product`: hai tool đó không cần cho 11 loại vấn đề.

## 3. Giao tiếp giữa các agent

Mỗi specialist nhận `case_id` và đúng một định danh (`order_id` hoặc `seller_id` hoặc `topic`). Kết quả trả về coordinator là payload tool cộng mã handoff, không phải một đoạn suy luận. Coordinator không gọi lại một agent cho cùng tool và cùng tham số.

Điều kiện dừng sớm, để khỏi gọi tool không phục vụ kết luận:

- không có `order_id`, hoặc `get_order` trả `found=false`: dừng sau order-agent;
- refund `failed` hoặc `pending`: dừng sau refund-agent và policy-agent;
- có capture trùng authorization: dừng sau payment-agent và policy-agent;
- đơn unavailable, canceled và đã trả, hoặc thu thừa: dừng sau order-agent (items), payment-agent và policy-agent;
- các case còn lại mới tới shipment-agent.

Không có vòng lặp: mỗi agent được giao một mã việc, gọi tool, handoff một lần (riêng `get_seller` lặp theo từng seller của đơn, mỗi seller một vòng assign/handoff). Timeout và retry nằm ở `RetryPolicy` (`max_attempts=3`, `base_delay=0.5`, `max_delay=8`, `call_timeout=60`), không nằm trong agent.

`received_at` của case được dùng làm mốc "hiện tại" khi so với `expected_by` của refund. Pending mà đã quá hạn thì `needs_investigation` và `ESCALATE_OVERDUE_REFUND`, vẫn không bịa một khoản hoàn mới. Trong bộ 100 case, mọi refund pending đều còn trong hạn 15 ngày của `get_policy(topic="refund_sla")`.

## 4. Evidence lifecycle

`gateway.call` trả envelope `day24-mcp-evidence-v1`. Agent chỉ việc khi `tool_result_consumed` đã ghi đúng `evidence_ref` do server cấp. Ref được giữ trong bộ nhớ của case rồi đưa vào `evidence_refs` của output nếu tool đó thực sự tham gia kết luận.

`found=false` vẫn là evidence: case đơn không tồn tại trích đúng ref của `get_order`, confidence 0.35, hoàn 0, hành động `ESCALATE_TO_MANUAL_REVIEW`.

Map evidence sang output:

- refund failed: số tiền và `refund_id` lấy từ bản ghi refund;
- duplicate: hoàn từng capture thừa, `entity_id` là `payment_reference` của capture sau;
- canceled / unavailable: hoàn toàn bộ số đã capture, `entity_id` là `order_id`;
- overcharge: hoàn phần capture trừ (giá hàng + phí ship), `entity_id` là `order_id`;
- giao trễ: hoàn tổng `freight_value`, `entity_id` là `order_id`;
- pending trong hạn, valid split, unsupported: hoàn 0.

Ngày giao trễ so theo ngày lịch của `delivered_at` với `estimated_delivery_date`. Bàn giao trễ so cả giờ: `handed_to_carrier_at` sau `shipping_limit_date` muộn nhất của các item thì lỗi seller, ngược lại lỗi hãng. Khi `order_delivered_customer_date` khác `shipment.delivered_at`, nguồn được chọn là shipment (`resolution_code=CARRIER_TRACKING_AUTHORITATIVE`), đúng câu của `get_policy(topic="data_sources")`.

Cache idempotency gắn với `case_id`. CLI gọi `forget_case` sau mỗi case, nên ref không sang case khác.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429, kể cả chuỗi `503 service unavailable, try again` | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`). `503` và `try again` nằm trong `TRANSIENT_MARKERS` | Hết lần retry thì `GatewayError(transient)`, case ra `insufficient_evidence` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key | `try_call` để agent hạ cấp kết luận, hoặc fallback của CLI. Entity `found=false` không phải lỗi này: đó là evidence hợp lệ | `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc. Workflow này không gọi LLM: luật ở `classify_case` là đường chính, không phải đường dự phòng | Không trace prompt |
| Source conflict | Không retry | Giữ cả hai nguồn trong `data_conflicts`, kết luận theo shipment | `policy_decided` kèm ref `data_sources` |
| Invalid specialist result | Không retry | Verifier hạ output xuống `needs_investigation`, hoàn 0, `ESCALATE_TO_MANUAL_REVIEW` | `verification_completed` / `DOWNGRADE_...` |

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`).

Retry có giới hạn và idempotent. Thiếu evidence không được đổi thành dữ liệu phỏng đoán.

## 6. Verification invariants

Verifier kiểm trước khi chốt, và hạ cấp nếu vỡ một invariant:

- schema do CLI kiểm thêm bằng `contracts.validate_output`;
- tổng `refund_lines` bằng `recommended_refund_brl` ở đơn vị cent;
- `no_action` thì tiền hoàn bằng 0;
- `action_required` thì có ít nhất một `resolution_actions`;
- mọi ref trong output thuộc tập ref gateway đã trả trong chính case này;
- `order_ids`, `item_ids`, `seller_ids`, `payment_references`, `shipment_ids` chỉ chứa id xuất hiện trong evidence đã trích;
- `insufficient_evidence` đi với confidence không quá 0.5 và tiền hoàn bằng 0;
- confidence nằm trong [0, 1];
- seller chịu trách nhiệm thì mỗi `party_id` là một `seller_id` của item; hãng vận chuyển thì `party_id` là `carrier_id`.

## 7. Reproducibility

- Không gọi LLM. `LLM_PROVIDER` để trống. Kết luận là hàm tất định của evidence.
- Phụ thuộc khóa trong `pyproject.toml` (`mcp>=2,<3`, `httpx2>=2,<3`, `jsonschema>=4.25,<5`).
- Case chạy tuần tự trong `day24 run`. Không có seed riêng: jitter của retry chỉ ảnh hưởng thời gian chờ, không ảnh hưởng nội dung khi server không lỗi.
- Lệnh: `day24 mock-server` (fault-rate 0) rồi `day24 run --note "final"`. Thí nghiệm dùng `--fault-rate` 0, 0.05 và 0.2, mỗi lần một `--note "fault=..."`.
- `workflow_sha` trong `results/runs.csv` là 12 ký tự đầu của SHA-256 file `workflow.py`.
