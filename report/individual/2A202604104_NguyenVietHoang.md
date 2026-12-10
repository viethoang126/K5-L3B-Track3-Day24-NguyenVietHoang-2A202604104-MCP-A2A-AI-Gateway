# Báo cáo Day 24 · Track 3 · Nguyễn Việt Hoàng · 2A202604104

Fork: https://github.com/viethoang126/K5-L3B-Track3-Day24-NguyenVietHoang-2A202604104-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: 5ebc5d8

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Server local không tiêm lỗi, nên không có lời gọi nào cần retry. Lần chạy `dev` có 379 `requests`. |
| `fault=0.05` | khoảng 20 | 0 | Retry khi lần 1 lỗi (p) và khi lần 2 cũng lỗi (p²): 379 × (0,05 + 0,0025) ≈ 20. Fallback cần cả 3 lần lỗi: 379 × 0,05³ ≈ 0,05 case. |
| `fault=0.2` | khoảng 90 | khoảng 3 | 379 × (0,2 + 0,04) ≈ 91 retry. Một lời gọi lỗi cả 3 lần với xác suất 0,2³ = 0,008, nên 379 × 0,008 ≈ 3 case rơi về fallback. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- `fault=0`: đúng cả hai (0 `retries`, 0 `fallback_cases`).
- `fault=0.05`: `retries` gần đúng (dự đoán khoảng 20, đo được 19). `fallback_cases` sai: dự đoán 0, đo được 1
  (`L3A_MOCK_083`, `get_order` lỗi cả 3 lần). Giá trị kỳ vọng 379 × 0,05³ ≈ 0,05 case nghĩa là xác suất có ít nhất
  một case fallback chỉ khoảng 5 %, nhưng không bằng 0. Lỗi được tiêm ngẫu nhiên nên một lần chạy có thể rơi vào 5 % đó.
- `fault=0.2`: `retries` đo được 83 so với dự đoán khoảng 90; `fallback_cases` đo được 2 so với dự đoán khoảng 3.
  Cơ chế dự đoán đúng, chênh lệch nằm trong dao động ngẫu nhiên của một lần chạy (số lời gọi lỗi cả 3 lần có kỳ vọng 3,
  độ lệch chuẩn khoảng 1,7).

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | 7f06c8b31169 | 379 | 379 | 0 | 0 | 0 |
| `fault=0.05` | 7f06c8b31169 | 376 | 395 | 19 | 1 | 1 |
| `fault=0.2` | 7f06c8b31169 | 377 | 460 | 83 | 2 | 2 |

Ngoài ba lần trên, `runs.csv` còn một lần `dev` (chạy khi viết code, trước thí nghiệm) và một lần `final`
(chạy lại sau thí nghiệm với server không lỗi để tạo bài nộp: 379 `requests`, 0 `retries`, 0 `fallback_cases`).

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- **Retry che được lỗi tới mức nào?** Không mức nào có lỗi được che hoàn toàn trong lần đo này. Ở `fault=0.05`,
  19 `retries` giữ được 99/100 case, còn 1 `fallback_cases`. Ở `fault=0.2`, 83 `retries` giữ được 98/100 case,
  còn 2 `fallback_cases`. Fallback bắt đầu xuất hiện từ `fault=0.05`, khi một lời gọi lỗi cả 3 lần liên tiếp
  (`max_attempts=3`).
- **Vì sao `server_calls` lớn hơn `requests` khi có lỗi?** `requests` đếm lời gọi logic của agent, `server_calls`
  đếm cả các lần thử lại, nên `server_calls` = `requests` + `retries`. Ở `fault=0.05`: 376 + 19 = 395 (nhiều hơn
  `requests` 5 %). Ở `fault=0.2`: 377 + 83 = 460 (nhiều hơn `requests` 22 %).
- `requests` ở `fault=0.05` (376) và `fault=0.2` (377) thấp hơn ở `fault=0` (379) vì case bị fallback dừng giữa
  chừng, các tool còn lại của case đó không được gọi.
- **Case nào bị fallback ở `fault=0.2`?** `L3A_MOCK_066` (lỗi ở `get_policy`) và `L3A_MOCK_096` (lỗi ở
  `get_payments`). Cả hai bị ghi `insufficient_evidence`, `needs_investigation`, confidence 0,2, không hoàn tiền.
  Ở lần `final` (không lỗi), `L3A_MOCK_066` là `refund_pending` và `L3A_MOCK_096` là `duplicate_charge` hoàn
  R$ 49,69. Như vậy fallback không bịa kết luận, nhưng khách ở case 096 chưa được đề xuất hoàn tiền cho tới khi
  có người xử lý tay.

Đường đi của một lỗi 503: server trả tool error → MCP client raise `RuntimeError` → `classify()` trong
`resilience.py` xếp là `transient` → `_call_with_retry` chờ backoff rồi gọi lại, tối đa 3 lần → `GatewayError` →
`cli.py` bắt lỗi → `fallback.py` tạo output `insufficient_evidence`.

## 2. Naive so với resilient (`day24 simulate`)

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó:

- **Crash, kịch bản `server_503_twice`:** hệ naive crash sau 1 lời gọi. Hệ resilient kết thúc `OK` với 4 lời gọi,
  trong đó 2 `retry`. Cơ chế: `classify()` nhận ra "503" thuộc `TRANSIENT_MARKERS`, và
  `ResilientGateway._call_with_retry` gọi lại với exponential backoff theo `RetryPolicy`.
- **Gọi trùng, kịch bản `duplicate_calls`:** hệ naive gửi 5 lời gọi tới server, hệ resilient chỉ gửi 2 (`dedup` = 3).
  Cơ chế: `idempotency_key(case_id, tool, args)` cùng cache kết quả và gộp các lời gọi đang chờ.

## 3. Phân tích 3 case

Các `evidence_ref` dưới đây lấy từ lần chạy `final`.

### 3.1 Một case `insufficient_evidence`: `L3A_MOCK_007`

- Lời khách: đã trả tiền cho đơn `17730abfa8d9d28e57620c6e99043790` và không nghe phản hồi.
- order-agent gọi `get_order`, nhận `found=false` (ref `ev_MOCK_RQ6btZPQubPh5HQUrKoVy005grFmkPCL`).
- Kết luận: `insufficient_evidence`, `needs_investigation`, confidence 0,4, hoàn 0 BRL, chuyển người xử lý.
- Vì sao không phải `unsupported_claim`: `unsupported_claim` cần evidence nói ngược lời khách. Ở đây không có bản
  ghi đơn hàng nào, nên không xác nhận được mà cũng không bác bỏ được lời khách. `found=false` vẫn được trích dẫn
  vì nó chứng minh đã tra và không thấy.

### 3.2 Một case có `data_conflicts`: `L3A_MOCK_021`

- Lời khách: đơn `be8e82214fcaada34c6b645f54e20737` đến trễ 22 ngày, đòi bồi thường.
- order-agent gọi `get_order` (`ev_MOCK_4pfNG-upy9tcXOVHubo22NjN9sLO4DBY`): ngày giao 2018-01-08, ngày hẹn 2017-12-18.
- shipment-agent gọi `get_shipment` (`ev_MOCK_73vbyK8-QllgvIbBvKJk-JUu0YvfPL18`): ngày giao 2018-01-09. Hai nguồn lệch.
- policy-agent gọi `get_policy("data_sources")` (`ev_MOCK__0QwKtb_7XTmcfD76CttGQUOXoxDQ9dV`): tracking của hãng vận
  chuyển được tin hơn bản ghi đơn. Output ghi `selected_source=shipment`.
- order-agent gọi `get_order_items` (`ev_MOCK_Yf-K90v68RKtDaUDnSCpbqNf-L8zvUNu`): seller bàn giao lúc
  2017-11-29 18:59, trước hạn 2017-12-04 03:31, nên lỗi thuộc hãng vận chuyển.
- policy-agent gọi `get_policy("late_delivery")` (`ev_MOCK_IkPCA7eWSlU4fbUkBo45OaGh46NgNxRt`): hoàn phí ship.
- Kết luận: `late_delivery_logistics`, `carrier_loggi` chịu trách nhiệm, hoàn R$ 14,10, confidence 0,9 (thấp hơn
  0,95 của case trễ không có xung đột). Con số 22 ngày của khách khớp với nguồn shipment; theo nguồn order sẽ là
  21 ngày. Cả hai nguồn đều cho kết quả "trễ", nên xung đột không đổi `primary_issue`.

### 3.3 Một case không chắc: `L3A_MOCK_005`

- Lời khách: hàng hết nhưng vẫn bị trừ tiền, đơn `68664ce4c84bcf1e6682d90992c7504d`.
- Evidence: `get_order` (`ev_MOCK_aD9Ak_211cgNU3F7saRlmBwzGDr4Rmfd`) trạng thái `unavailable`; `get_order_items`
  (`ev_MOCK_SpQMNUFqoexB4QG_GOvW9sFMSRvUKzGg`) không có item; `get_payments`
  (`ev_MOCK_FnJVKpqLDgfWidNWNiA2O8aBe0w23pwz`) đã thu R$ 245,66; `get_refunds`
  (`ev_MOCK_DBZKcut4ylQ2EGK3AF1yP5IrKodX2aKf`) không có refund; `get_policy("refund")`
  (`ev_MOCK_heG1t1Z5Rb1xITJZ5OFJXJ59HtlvBZB2`) yêu cầu hoàn toàn bộ.
- Kết luận: `unavailable_order_paid`, hoàn R$ 245,66, confidence 0,95, bên chịu trách nhiệm `platform`.
- Chỗ không chắc: loại vấn đề và số tiền có evidence trực tiếp, nhưng **bên chịu trách nhiệm** thì chính sách
  `refund` không nói. Hết hàng có thể là lỗi seller, song đơn không có item nên không có `seller_id` nào để quy.
  Tôi chọn `platform` vì sàn là bên giữ tiền. Confidence 0,95 hiện không phản ánh sự không chắc này. Cách sửa: nếu
  có phản hồi từ scorer hoặc có chính sách quy trách nhiệm, tách quy tắc cho `unavailable`, hoặc ghi `unknown`.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Refund, trừ trùng và xung đột nguồn là dữ liệu sinh, khá sạch (ví dụ trừ trùng luôn cùng `authorization_id` và số tiền). Luật của tôi có thể bỏ sót trừ trùng thật có mã uỷ quyền khác nhau. |
| Lời khiếu nại sinh từ mẫu câu | Coordinator chọn nhánh giao hàng hay thanh toán bằng một regex tiếng Anh. Với tin nhắn tiếng Bồ Đào Nha hoặc mơ hồ, khiếu nại giao trễ có thể bị đưa sang payment-agent và kết luận sai. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi độc lập giữa các lời gọi nên 3 lần thử gần như đủ (2 `fallback_cases` ở `fault=0.2`). Sự cố thật thường kéo dài, 3 lần thử chỉ cách nhau khoảng 0,5 s rồi 1 s sẽ cùng thất bại và số fallback cao hơn nhiều. |
| Chấm bằng scorer so với đáp án có sẵn | Verifier PASS 100/100 ở lần `final` chỉ chứng minh output nhất quán, không chứng minh đúng nghiệp vụ. Các lựa chọn tự quyết (bên chịu trách nhiệm, `refund_pending` là `no_action`) có thể khác đáp án hoặc khác cách nhân viên chăm sóc khách hàng xử lý. |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

- AI: Claude Code (model Claude Sonnet 5.5) cài đặt môi trường, viết `workflow.py`, tính và soạn dự đoán ở mục 0,
  chạy thí nghiệm, soạn `ARCHITECTURE.md` và báo cáo này.
- Tài liệu: `README.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `RUBRIC.md`, `RULES.md` của repo.
- Người đã trao đổi: không có.

## 6. Bonus (nếu làm)

Không làm bonus.
