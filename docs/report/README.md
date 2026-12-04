# Báo cáo cuối kỳ — cách biên dịch và cách sửa

**Nhóm đã duyệt Phần A, B và C.** Phần D trình bày kết quả thí điểm và các yêu
cầu chưa có đủ bằng chứng.

[Mở PDF báo cáo](report.pdf) · [Nguồn LaTeX](report.tex).

## Biên dịch

```
tectonic docs/report/report.tex
```

Hoặc chạy XeLaTeX ba lượt từ thư mục `docs/report` để mục lục và tham chiếu chéo ổn định:

```
xelatex report.tex
```

Cần font `texgyretermes` (TeX Gyre Termes, có trong TeX Live). Không đặt
`\setmonofont` để tránh phụ thuộc thêm font.

Bìa dùng logo UTC do nhóm cung cấp tại `assets/utc-logo.png`. Mã sinh viên được
nạp từ `student-ids.local.tex`; khi không có tệp này, bìa chỉ in tên thành viên.
Tệp chứa mã sinh viên và PDF biên dịch được loại khỏi Git. Chia sẻ bản có mã
sinh viên qua kênh nộp bài của trường, không đăng công khai.

## Kiểm trước khi nộp

```powershell
python scripts/reproduce.py
```

Chạy 48 phép đối chiếu trên CPU: môi trường, bộ kiểm, số liệu C.2/C.3/C.4,
tổng hợp PPL A.2, đối chiếu số trong báo cáo với tài liệu nguồn, và cấu trúc
`\input` cùng tham chiếu chéo. Trả mã khác 0 nếu có mục lệch.

Xem [README gốc của kho mã](../../README.md) để tra đường dẫn mã, notebook và
hướng dẫn thiết lập môi trường. PDF chỉ giữ lệnh tái lập chính và liên kết kho mã.

## Cấu trúc

Báo cáo dùng lớp LaTeX `report`: sáu chương đánh số, phụ lục khai báo AI và
tài liệu tham khảo. Bốn phần A–D tương ứng Chương 2–5; chương cuối gộp tái lập,
đạo đức và giới hạn. Giữ mã bài A.1–D.5 để đối chiếu với đề gốc.

| Tệp | Nội dung | Yêu cầu của đề |
|---|---|---|
| `report.tex` | Preamble, trang bìa, mục lục, thư mục tham khảo | G7 |
| `sections/00-loi-cam-on.tex` | Lời cảm ơn | |
| `sections/00-tom-tat.tex` | Tóm tắt | |
| `sections/00-thuat-ngu.tex` | Thuật ngữ và cách dùng trong đề tài | |
| `sections/01-gioi-thieu.tex` | Bài toán, phạm vi, đầu vào/đầu ra, phân công | G1, G12 |
| `sections/02-phan-a.tex` | Dẫn xuất → cài đặt → đối chiếu cho A.1–A.4 | A, G2 |
| `sections/03-phan-b.tex` | Sáu chứng minh B.1–B.6 | B, G3 |
| `sections/04-phan-c.tex` | Bốn bài tập C.1–C.4 | C, G4 |
| `sections/05-phan-d.tex` | Trạng thái thực tế D.1–D.5 | D, G5 |
| `sections/06-tai-lap.tex` | Môi trường, seed, bộ kiểm, hạng mục còn thiếu | G8 |
| `sections/07-dao-duc.tex` | Nguồn, quyền, dữ liệu người, ranh giới AI | G9 |
| `sections/08-gioi-han.tex` | Giới hạn, rủi ro, hướng mở rộng | |
| `sections/09-phu-luc-ai.tex` | Khai báo phạm vi dùng AI | G11 |

Hai hiện vật G7 còn lại nằm ngoài thư mục này:
[datasheet](../data/datasheet.md) và [model card](../model/model-card.md).

## Quy ước phải giữ khi sửa

1. **Nhãn trạng thái.** Mỗi hạng mục dùng `\dalam`, `\motphan` hoặc `\chualam` theo
   **bằng chứng file**, không theo kế hoạch. Một hạng mục đã lập kế hoạch nhưng
   chưa chạy vẫn là `\chualam`.
2. **Không điền số chưa đo.** Các ô `— chưa đo` trong model card và các mục
   `\chualam` trong báo cáo chỉ được điền sau khi có lượt chạy thật.
3. **Phân biệt số đo với số minh họa.** C.1 và C.4 dùng đầu vào minh họa có ghi
   nguồn; không trình bày chúng như số liệu đề chính thức.
4. **Logarit tự nhiên** xuyên suốt.
5. **Ký hiệu toán** dùng chung macro với `docs/theory/part-b.tex` (`\E`, `\R`, `\PE`,
   `\Attn`, `\PPL`, `\pref`, `\pdata`, `\dmodel`, `\KL`, …). Nếu thêm macro, thêm ở
   cả hai tệp.

## Việc còn lại trước khi nộp

- [x] Nhóm đã duyệt A, B và C; xem [ma trận yêu cầu](../progress/requirements-matrix.md)
  và [PDF độc lập Phần B](../theory/part-b.pdf).
- [x] Rút báo cáo từ 51 trang về dưới 40 trang (tính cả bìa), giữ đầy đủ sáu chứng minh; kiểm log biên dịch, lề, mục lục và liên kết trong PDF.
- [x] Đã chốt A.4 theo kiểm chứng CPU và C.1 với bộ Q/K/V minh họa do nhóm chọn. Phép đối chiếu A.4 trên minibatch thật thuộc G5; chỉ thay đầu vào C.1 hoặc C.4 nếu giảng viên chỉ định.
- [ ] Bổ sung log môi trường và checkpoint của A.2 (đang thiếu PyTorch/CUDA version).
- [ ] Cập nhật `sections/09-phu-luc-ai.tex` nếu có thêm phiên hỗ trợ AI; nguồn là
      [docs/progress/ai-use.md](../progress/ai-use.md).
