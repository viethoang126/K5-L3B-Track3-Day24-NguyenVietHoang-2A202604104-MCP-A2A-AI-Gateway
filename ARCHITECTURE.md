# Architecture Record · Day 24 · Track 3

Hệ chỉ dùng luật (không LLM), toàn bộ nằm trong `src/student_agent/workflow.py`.

## 1. System overview

```text
inputs/<case_id>.json
        │
        ▼
Coordinator (solve_case) ── order-agent: get_order
        │                      │ found=false → insufficient_evidence
        │
        ├─ status canceled/unavailable → closed_order_agent  (payment, refund, [items])
        ├─ lời khách về giao hàng      → delivery_agent      (shipment, [policy], [items])
        └─ còn lại                     → payment_agent       (payment, items)
        │
        ▼
policy_agent: get_policy(topic)  →  build_output  →  verifier  →  outputs/<case_id>.json
                                                        │
Mọi lời gọi: ResilientGateway → MCP server              └─ mọi bước ghi vào traces/trace.jsonl
```

Coordinator chọn nhánh theo **trạng thái đơn trước, lời khách sau**. Lời khách chỉ dùng để chọn hướng điều tra
(regex `DELIVERY_CLAIM`); kết luận chỉ dựa trên evidence.

## 2. Agent ownership

| Actor | Tool được gọi | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- | --- |
| Coordinator | không | case input | Giao việc, chọn nhánh, ghép output | `task_assigned` |
| Order/item | `get_order`, `get_order_items` | `order_id` | Đơn có tồn tại không, trạng thái, item, seller | `ORDER_FOUND`, `ORDER_NOT_FOUND`, `ITEMS_LISTED`, `NO_ITEMS` |
| Payment | `get_payments` | `order_id` | Các lần capture | `CAPTURES_FOUND`, `NO_CAPTURE` |
| Shipment | `get_shipment` | `order_id` | Ngày giao, ngày bàn giao, trễ hay đúng hạn | `DELIVERED_LATE`, `DELIVERED_ON_TIME`, `NOT_DELIVERED`, `NO_SHIPMENT` |
| Refund | `get_refunds` | `order_id` | Trạng thái hoàn tiền | `REFUND_FOUND`, `NO_REFUND` |
| Policy | `get_policy` | `topic` | Lấy luật áp dụng, phân xử nguồn dữ liệu | `POLICY_APPLIED`, `SHIPMENT_AUTHORITATIVE` |
| Verifier | không | output nháp, danh sách ref đã nhận | Kiểm chéo, hạ cấp nếu không đạt | `PASS` hoặc mã lỗi |

Quyền gọi tool khai báo trong `AGENT_TOOLS`; `Investigation.fetch` raise `ValueError` nếu agent gọi tool ngoài quyền.
Các hàm quyết định kết luận là `closed_order_agent`, `delivery_agent` và `payment_agent`.

## 3. Giao tiếp giữa các agent

- Message: coordinator truyền đối tượng `Investigation` (gắn với đúng một `case_id`) và bản ghi đơn hàng cho
  specialist; specialist trả về một `Finding` (issue, status, confidence, cause, policy topic, actions, bên chịu
  trách nhiệm, các dòng hoàn tiền).
- Correlation: mọi sự kiện trace và lời gọi MCP đều mang `case_id`.
- Handoff: xảy ra khi specialist đã đọc xong evidence của miền mình; kết quả ghi bằng `decision_code`.
- Timeout: `call_timeout` 60 s cho mỗi lời gọi (`resilience.py`).
- Tránh vòng lặp: luồng là cây quyết định một chiều, không agent nào gọi lại coordinator để giao việc mới.
- Trace chỉ ghi sự kiện và decision code, không ghi nội dung suy luận hay lời khách.

## 4. Evidence lifecycle

1. MCP client kiểm response theo schema `mcp-evidence-response-v1`; sai contract thì không dùng.
2. `Investigation.fetch` lưu `evidence_ref` vào `inv.refs` và emit ngay `tool_result_consumed`.
3. Output trích đúng các ref trong `inv.refs`. Agent chỉ gọi tool cần cho nhánh đang xét, nên không trích evidence
   không liên quan.
4. `found=false` được trích như bằng chứng của sự vắng mặt.
5. `Investigation` tạo mới cho mỗi case và CLI gọi `forget_case`, nên evidence không bị tái sử dụng giữa các case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Hết lần retry thì `GatewayError(transient)`, case ra `insufficient_evidence` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key | Fallback của CLI | `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| Entity `found=false` | Không phải lỗi | Kết luận `insufficient_evidence`, confidence 0,4, trích ref đó | handoff `ORDER_NOT_FOUND` / `NO_SHIPMENT` |
| LLM lỗi | Không áp dụng: hệ không dùng LLM | | |
| Source conflict (`delivered_at` của order khác shipment) | Không | Gọi `get_policy("data_sources")`, dùng shipment, ghi vào `data_conflicts`, giảm confidence còn 0,9 nếu giao trễ | handoff `SHIPMENT_AUTHORITATIVE` |
| Invalid specialist result | Không | Verifier thay output bằng `insufficient_evidence`, giữ các ref đã nhận | `verification_completed` với mã lỗi |
| Thiếu dữ liệu để kết luận (chưa giao, không có capture) | Không | `insufficient_evidence`, không đoán | handoff tương ứng |

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`).

Retry có giới hạn và idempotent. Missing evidence không bị chuyển thành dữ liệu phỏng đoán.

## 6. Verification invariants

Hàm `verify` kiểm, không gọi tool:

| Invariant | Mã khi vi phạm |
| --- | --- |
| Tổng `refund_lines` bằng `recommended_refund_brl` (2 chữ số) | `REFUND_TOTAL_MISMATCH` |
| Chỉ `action_required` mới có tiền hoàn | `REFUND_WITHOUT_ACTION` |
| `action_required` phải có hành động | `ACTION_MISSING` |
| Có ít nhất một ref, và mọi ref nhận được trong case này | `EVIDENCE_NOT_FROM_THIS_CASE` |
| Seller bị quy trách nhiệm phải nằm trong `seller_ids` lấy từ evidence | `SELLER_NOT_IN_EVIDENCE` |
| `insufficient_evidence` không có confidence trên 0,5 | `OVERCONFIDENT` |

Không có ref nào thì ghi `NO_EVIDENCE`. Schema (gồm giới hạn confidence trong [0, 1]) do CLI kiểm bằng
`contracts.validate_output`. Entity chỉ được thêm từ dữ liệu evidence nên luôn thuộc phạm vi case.

## 7. Reproducibility

- Model: không dùng LLM; cùng dữ liệu cho cùng kết luận (chỉ `evidence_ref`, `event_id` và thời gian thay đổi).
- Môi trường: Python 3.12, phụ thuộc theo khoảng phiên bản trong `pyproject.toml`.
- Concurrency: 100 case chạy tuần tự, mỗi lời gọi một lần.
- Ngẫu nhiên: lỗi tiêm theo `--fault-rate` và jitter của backoff không đặt seed, nên số `retries` đổi giữa các lần.
- Lệnh chạy:

```sh
pip install -e ".[dev]"
day24 mock-server                 # terminal riêng
day24 run --note "final"
day24 validate
day24 package
day24 verify --mssv 2A202604104
```

- Tài nguyên: CPU; một lần chạy không lỗi gọi MCP 379 lần.
