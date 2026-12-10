# Báo cáo Day 24 · Track 3 · Le Hoang Anh · 2A202603691

Fork: https://github.com/hoanganh2910/K5-L3A-Track3-Day24-LeHoangAnh-2A202603691-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `32319b6` (`32319b635e3d3d9289ba07cbe8ed9b4062eeebb3`), lúc 2026-12-10 21:52:21 +0700. Lần `fault=` đầu tiên trong `results/runs.csv` có `at=2026-12-10T14:52:48Z` (21:52:48 +0700), sau commit 27 giây.

Lần `day24 run --note "dev"` (server fault-rate 0, cùng `workflow.py`) đo được `requests=471`, `server_calls=471`, `retries=0`, `failures=0`, `fallback_cases=0`. Dự đoán dưới đây dùng N = 471 lời gọi logic đó.

`RetryPolicy.max_attempts=3`. Lỗi 503 được tiêm độc lập với xác suất f trên mỗi lần chạm server. Một lần thất bại khi còn lượt thì tính 1 retry. Kỳ vọng số retry trên một lời gọi là f + f². Lời gọi chỉ rơi `GatewayError` khi cả 3 lần đều lỗi, xác suất f³. Case đang chạy gặp `GatewayError` thì dừng các tool còn lại của case đó và CLI ghi fallback.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Không có lỗi tiêm. Mỗi lời gọi logic là đúng 1 `server_call`. Idempotency không tạo retry. Kết quả phải trùng lần `dev`: 471 request, 471 server call. |
| `fault=0.05` | 25 | 0 | E[retries] = 471 × (0.05 + 0.05²) = 24.7, làm tròn 25. E[lời gọi chết] = 471 × 0.05³ = 0.06, nên kỳ vọng 0 case fallback. `server_calls` kỳ vọng khoảng 496 vì mỗi retry là một lần chạm server thêm. |
| `fault=0.2` | 110 | 4 | Nếu cả 471 lời gọi vẫn được thử thì E[retries] = 471 × (0.2 + 0.04) = 113. Khoảng 471 × 0.008 = 3.8 lời gọi sẽ hết 3 lần thử, nên khoảng 4 case fallback. Case fallback dừng sớm nên số request và retry thực tế có thể thấp hơn một chút so với 113. Phương sai của biến cố hiếm này lớn: fallback có thể rơi trong khoảng 1 đến 8. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

`fault=0` khớp đúng: `retries=0`, `fallback_cases=0`, `requests=471`, `server_calls=471`.

`fault=0.05`: `retries=25` khớp công thức 471 × (0.05 + 0.05²) = 24.7. `fallback_cases` dự đoán 0 nhưng đo được 1 (`L3A_MOCK_002`, `get_policy` hết 3 lần, `failures=1`). Kỳ vọng số lời gọi chết là 471 × 0.05³ = 0.06, nên 1 lần là một lần rút của biến cố hiếm, không phải retry hỏng. Vì tool chết là `get_policy`, lời gọi cuối của case, `requests` vẫn 471. `server_calls=496` = 471 + 25.

`fault=0.2`: dự đoán 110 retry và 4 fallback, đo được `retries=118` và `fallback_cases=7`. 7 nằm trong khoảng 1 đến 8 đã ghi trước khi chạy. `requests` giảm từ 471 xuống 454 vì 7 case dừng giữa chừng và bỏ 17 lời gọi còn lại. `server_calls=572` = 454 + 118. Retry thực tế cao hơn 110 khoảng 8 vì số lần 503 trên các lời gọi vẫn được thử dao động quanh trung bình f + f², không phải vì `max_attempts` đổi.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv`. Cả ba dòng dùng `workflow_sha=1cf2c80335b3`. `cache_hits=0` ở cả ba.

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `1cf2c80335b3` | 471 | 471 | 0 | 0 | 0 |
| `fault=0.05` | `1cf2c80335b3` | 471 | 496 | 25 | 1 | 1 |
| `fault=0.2` | `1cf2c80335b3` | 454 | 572 | 118 | 7 | 7 |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? Ở `fault=0.05`, 25 retry cứu 24 trong 25 chuỗi lỗi và còn 1 fallback trên 100 case (`failures=1`). Ở `fault=0.2`, 118 retry vẫn để 7 lời gọi hết 3 lần thử (`failures=7`, `fallback_cases=7`). Với `max_attempts=3`, xác suất một lời gọi không cứu được là f³: 0.000125 ở f = 0.05 và 0.008 ở f = 0.2.
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? `cache_hits=0`, nên mỗi retry là một lần chạm server thêm: `server_calls = requests + retries`. Ở `fault=0.05` chênh 496 − 471 = 25. Ở `fault=0.2` chênh 572 − 454 = 118. Ở `fault=0` chênh 471 − 471 = 0.
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? Bảy case: `L3A_MOCK_002` (`get_order`), `L3A_MOCK_006` (`get_order_items`), `L3A_MOCK_014` (`get_policy`), `L3A_MOCK_057` (`get_payments`), `L3A_MOCK_059` (`get_order`), `L3A_MOCK_086` (`get_policy`), `L3A_MOCK_089` (`get_payments`). CLI ghi mỗi case đó thành `insufficient_evidence`, confidence 0.2, hoàn 0 BRL, không giữ evidence đã nhận. Kết luận nghiệp vụ của case bị thay bằng fallback. Lần `final` (fault-rate 0) chạy sau đó có `fallback_cases=0` và là bản trong `outputs/`.

## 2. Naive so với resilient (`day24 simulate`)

Lệnh `day24 simulate` (không mạng, không đụng mock-server), bảng in ra:

| scenario | naive | calls | resilient | calls | retry | dedup | llm | detail |
|---|---|---|---|---|---|---|---|---|
| happy_path | OK | 4 | OK | 4 | 0 | 0 | - | |
| transient_timeout | CRASH | 2 | OK | 3 | 1 | 0 | - | naive: TimeoutError trên `get_payments` |
| server_503_twice | CRASH | 1 | OK | 4 | 2 | 0 | - | naive: 503 service unavailable |
| hung_call | OK | 2 | OK | 3 | 1 | 0 | - | resilient cắt bằng `call_timeout` rồi retry |
| full_outage | CRASH | 2 | FALLBACK | 4 | 2 | 0 | - | transient thành `insufficient_evidence` |
| not_found | CRASH | 1 | FALLBACK | 1 | 0 | 0 | - | không retry, 1 server call |
| bad_response | CRASH | 2 | FALLBACK | 2 | 0 | 0 | - | `invalid_response` |
| duplicate_calls | OK | 5 | OK | 2 | 0 | 3 | - | 5 lời gọi logic còn 2 lần chạm server |
| llm_primary_down | CRASH | 1 | OK | 1 | 0 | 0 | secondary | failover |
| llm_bad_json | CRASH | 1 | OK | 1 | 0 | 0 | secondary | JSON hỏng không được nhận |
| llm_all_down | CRASH | 1 | FALLBACK | 1 | 0 | 0 | rule_fallback | về luật |

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó: ở `duplicate_calls`, naive chạm server 5 lần cho các lời gọi lặp; resilient còn 2 lần (`dedup=3`). `idempotency_key(case_id, tool, args)` gom các lời gọi cùng khóa, cache kết quả và cho lời gọi song song dùng chung future đang chạy (`inflight_joins`). Ở `server_503_twice`, naive crash ngay lần 503 đầu; `_call_with_retry` phân loại chuỗi `503` / `unavailable` là `ErrorKind.TRANSIENT` và thử lại đến `max_attempts=3`.

## 3. Phân tích 3 case

Số liệu dưới đây lấy từ `outputs/` của lần `day24 run --note "final"` (server không `--fault-rate`).

### 3.1 Một case `insufficient_evidence`

`L3A_MOCK_007`. Khách nói đã trả cho đơn `17730abfa8d9d28e57620c6e99043790` và không nhận được tin. Order-agent gọi `get_order` và nhận `found=false`, ref `ev_MOCK_K6PgPt69hGJT20n8ALsTduQ8luN-VCzD`. Handoff `ORDER_MISSING`. Không gọi payment, shipment, refund hay policy, vì không có đơn để bám. Verifier `PASS`. Kết luận `insufficient_evidence`, `needs_investigation`, confidence 0.35, hoàn 0 BRL, hành động `ESCALATE_TO_MANUAL_REVIEW`. Đây không phải `unsupported_claim`: không có evidence nào nói ngược lời khách, chỉ có evidence của sự vắng mặt.

### 3.2 Một case có `data_conflicts`

`L3A_MOCK_021`. Khách nói đơn `be8e82214fcaada34c6b645f54e20737` giao trễ 22 ngày. Refund rỗng, payment không trùng authorization và không thu thừa. Shipment và order cùng cho thấy ngày giao sau ngày ước tính theo ngày lịch, nhưng hai timestamp `delivered_at` khác nhau. Policy `data_sources` chọn shipment. `data_conflicts`: field `delivery_date`, sources `order` và `shipment`, `selected_source=shipment`, `resolution_code=CARRIER_TRACKING_AUTHORITATIVE`. Bàn giao cho hãng không sau `shipping_limit_date` muộn nhất, nên `late_delivery_logistics`, bên chịu trách nhiệm `logistics_provider` / `carrier_loggi`, hoàn phí ship 14.10 BRL, confidence 0.93. Ref đã trích: order `ev_MOCK_JEdA4tPnzejb09RmQnZdOr6y5_I4UpBk`, items `ev_MOCK_iewZlC29hPOUfBP96W36QZQqshQVr1dj`, shipment `ev_MOCK_BHkzbjzXUeIHuTp3NnfoDCRCP0lG-OXO`, policy late_delivery `ev_MOCK_clwfzgAEPWer_43TJTUBgy-3d-rwHC3k`, policy data_sources `ev_MOCK_UJXKNsMT4jLjaxVq1pcb3qVdJePZTLqH`.

### 3.3 Một case bạn làm sai hoặc không chắc

`L3A_MOCK_022`, đơn `e6b23db78d4473c921fb9315e04b5c0f`, cũng lệch ngày giao giữa order và shipment, và có hai seller (`c1d1ebb4745cc43cb6f05e9c8a705c9a`, `cac4c8e7b1ca6252d8f20b2fc1a2e4af`). `handed_to_carrier_at` sau mốc `shipping_limit_date` muộn nhất của các item, nên cả hai seller đều trễ theo câu chữ của policy ("sau latest shipping_limit"). Output ghi `late_delivery_seller`, hoàn tổng freight 32.65 BRL, hai `responsible_parties` kiểu seller. Ref seller `ev_MOCK_KEEIRI-Ser06XyLMwXoKGIgoMOtN0KHR` và `ev_MOCK_kC9N67bn5P3OqtPJ8xGhpM9H0lDkL2ZT`, shipment `ev_MOCK_9RjPRhCRx1zUxDYBJPVa2weou5ZTDFO0`. Chỗ không chắc: scorer có thể chỉ muốn seller của item giữ mốc muộn nhất, không phải cả hai. Nếu bị trừ ở phần trách nhiệm, sửa bằng cách chỉ gắn `party_id` của item có `shipping_limit_date` bằng max, vẫn giữ đủ `seller_ids` trong `affected_entities`.

## 4. Giới hạn

Bài là mô phỏng. Với mỗi phần, một hệ quả cụ thể cho kết luận:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Refund, trừ trùng và thu thừa không phải nhật ký vận hành thật. Một đơn giao trễ theo ngày Olist có thể bị xếp sau một lỗi thanh toán được tiêm, nên kết luận không chuyển được sang một sàn đang chạy. |
| Lời khiếu nại sinh từ mẫu câu | Câu "charged twice" có thể là tách thanh toán hợp lệ (`L3A_MOCK_006`) và câu "more than a week late" có thể là giao đúng hạn (`L3A_MOCK_033`). Không được lấy số ngày hay số tiền trong câu khách làm số hoàn. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi chỉ là 503 độc lập trên từng call, tối đa 3 lần thử. Không mô phỏng đứt mạng hàng loạt hay dữ liệu sai lệch có tương quan, nên số fallback ở f = 0.2 không phải SLO của một gateway thật. |
| Chấm bằng scorer so với đáp án có sẵn | Điểm đo độ khớp với nhãn đã sinh cùng bộ case, không đo việc một nhân viên CS có chấp nhận mức hoàn freight hay không. |

## 5. Ghi nhận hỗ trợ

AI: Cursor Grok đã viết `solve_case` trong `src/student_agent/workflow.py` và bản nháp báo cáo này, bám `docs/GUIDE.md`, schema `l3a-output-v2` và nội dung `get_policy` (refund, late_delivery, refund_sla, payments, data_sources). Không có người khác sửa code hay số đo. Tài liệu đã dùng: README, GUIDE, RULES, RUBRIC, `docs/resilience.md`, `docs/mock-server.md`, `resilience.py`.

## 6. Bonus (nếu làm)

Không làm MCP Apps và AG-UI trong lần nộp này.
