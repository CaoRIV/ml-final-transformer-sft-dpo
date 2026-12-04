# Trợ lý hỏi đáp thủ tục hành chính tiếng Việt

Dự án nghiên cứu Transformer, tinh chỉnh có giám sát (SFT) và tối ưu theo cặp ưu tiên (DPO) cho bài toán hỏi đáp về **hộ tịch và chứng thực tại Hà Nội**. Mục tiêu là trả lời câu hỏi về hồ sơ, thời hạn và lệ phí dựa trên văn bản có thể kiểm chứng, đồng thời từ chối khi không đủ căn cứ.

**Kết quả hiện có:** A–C đã được nhóm duyệt; Phần D có kết quả SFT thí điểm và so sánh minh họa với mô hình nền. Hiện vật trong kho chưa xác nhận huấn luyện DPO hoàn tất hoặc đánh giá mù trên tập khảo sát. Bản thử nghiệm không thay thế hướng dẫn của cơ quan có thẩm quyền.

[Báo cáo kỹ thuật](docs/report/README.md) · [Hồ sơ dữ liệu](docs/data/datasheet.md) · [Hồ sơ mô hình](docs/model/model-card.md) · [Yêu cầu Đề tài 9](docs/progress/requirements-matrix.md)

## Bắt đầu trên CPU

Từ thư mục gốc, dùng môi trường Python đã cài PyTorch. Lệnh sau kiểm tra cơ chế attention và causal mask mà không cần GPU, dữ liệu riêng hay checkpoint:

```sh
python -m unittest discover -s tests -p "test_attention.py" -v
```

Để chạy bộ kiểm và đối chiếu các số liệu A–C với báo cáo, dùng môi trường có thêm `pytest`:

```sh
python scripts/reproduce.py
```

[Script tái lập](scripts/reproduce.py) tính lại số tham số, số phép tính và gradient; với mô hình ký tự, script tổng hợp perplexity từ các lần chạy đã ghi. Lệnh này không huấn luyện lại mô hình.

## Nội dung nghiên cứu

| Phần | Nội dung | Mã và tài liệu |
|---|---|---|
| A · Cài đặt | Tự viết Transformer decoder, mô hình ngôn ngữ ký tự, LoRA và hàm mất mát DPO bằng PyTorch. Mô hình ký tự học trên *Truyện Kiều* bản 1911, độc lập với trợ lý hành chính. | [Mã nguồn](src/) · [Corpus ký tự](docs/data/char-corpus.md) · [Kiểm thử](tests/) |
| B · Lý thuyết | Sáu chứng minh về attention, mã hóa vị trí, LoRA, DPO và mối liên hệ giữa cross-entropy, KL và perplexity. | [PDF đã chốt](docs/theory/part-b.pdf) · [Nguồn LaTeX](docs/theory/part-b.tex) |
| C · Kiểm chứng | Tính attention có mask, chi phí decoder, số tham số và bộ nhớ LoRA/QLoRA, loss và gradient DPO. Bộ nhớ ở C.3 là ước lượng, không phải số đo GPU. | [Các notebook tính toán](notebooks/) |
| D · Ứng dụng | Soạn QA có trích dẫn từ văn bản chính thức và huấn luyện SFT. Bước đánh giá theo đề bài là so sánh mô hình gốc, SFT và SFT+DPO trên cùng tập test độc lập. | [Quy trình dữ liệu](docs/data/README.md) · [Script huấn luyện SFT](scripts/train_d3_sft.py) |

## Kết quả SFT thử nghiệm

Trên Tesla T4, nhóm so bốn cấu hình QLoRA cho Qwen2.5-1.5B-Instruct bằng `release-01` (**18 QA train, 6 QA validation**). Cấu hình được chọn trong phép so là **rank 16, alpha 32, learning rate `1e-4`, 2 epoch**. Năm lượt huấn luyện độc lập (seed 41–45) đạt **PPL validation 3,0983 ± 0,0088** (trung bình ± SD mẫu). Tập validation này cũng dùng để chọn cấu hình; kết quả không phải đánh giá trên `USER_TEST`.

Ở lượt pilot ban đầu (rank 8, seed 41), resume từ epoch 1 tái lập NLL/PPL epoch 2. Khi hỏi thử adapter **của lượt ban đầu**, mô hình trả sai thời hạn xác nhận thông tin hộ tịch và không từ chối câu hỏi về thị thực Nhật Bản. Không suy từ PPL ra độ đúng. Xem [nhật ký D.3](docs/progress/project-context.md#d3--kết-quả-pilot-do-nhóm-chạy-trên-kaggle).

[Bản chốt ứng viên D.2 b05](docs/data/README.md#tập-chính-d2--bản-chốt-ứng-viên-b05) có **798 QA có trích dẫn** (792 train, 6 validation), đã bao gồm 24 QA pilot. D.2 **chưa đạt yêu cầu đề**: ít nhất 2.000 QA có trích dẫn, ít nhất 20% kiểm thủ công và tập test riêng từ khảo sát người thật. Chỉ pilot đã phát hành cho SFT.

### D.3 — chuẩn bị SFT trên Kaggle

- **Chọn cấu hình pilot và chạy lặp:** dùng [notebook tinh chỉnh QLoRA](notebooks/09_d3_sft_qlora_kaggle.ipynb), gói mã từ `python scripts/package_d3_kaggle.py` và dataset Private **D3-Release release-01**. Giữ `MODE='pilot-study'`, `INSTALL_PACKAGES=False`, `RUN_TRAIN=False` khi kiểm CPU. Sau `release-valid` (18 train + 6 validation), bật một T4 và `RUN_TRAIN=True`; chỉ bật `INSTALL_PACKAGES` khi thiếu phiên bản và được phép tải. Lưu version riêng tư rồi lấy `d3-pilot-study-release-01/pilot-study.json`. Lượt đơn hoặc resume dùng `MODE='single'`. Không đưa b05 vào notebook.
- **Hỏi thử mà không huấn luyện lại:** mở [notebook suy luận SFT](notebooks/10_d3_sft_inference_kaggle.ipynb). `CODE_DIR` trỏ tới gói mã chứa `src/`; `RUN_DIR` trỏ tới thư mục kết quả chứa `run_manifest.json`, `summary.json` và `best_adapter/`. Chạy tuần tự rồi nhập câu hỏi vào `question(...)`.

Dữ liệu phát hành nội bộ và checkpoint không đi kèm bản clone. Quyền dùng `release-01` trên Kaggle Private không áp dụng cho các bộ ứng viên tập chính. Phiếu đã điền, văn bản đồng ý và dữ liệu khảo sát không đưa lên Git; xem [quy trình bảo vệ dữ liệu](docs/data/privacy-workflow.md).

### D.4 — từ hai phiếu chấm đến DPO

[D.4 trên Kaggle Private](docs/data/d4-dpo.md#thí-điểm-dpo-tối-đa-24-cặp-trên-kaggle-private): v1 và v2 giữ 0/24 ở mỗi lượt; v3 giữ **16/24** (14 train, 2 validation) bằng chấm tự động. Bước D.4 thoát mã 1; chưa xác nhận có mô hình DPO hoàn tất và không tính các cặp này vào chỉ tiêu chấm độc lập.

### D.5 — so sánh minh họa Base và SFT pilot

Lượt Kaggle đã so sánh Base và SFT trên 8 câu cố định. Base bị cắt 2/8 đáp án, SFT bị cắt 4/8; chưa thấy SFT tốt hơn nhất quán. Chi tiết và ví dụ lỗi ở [mục D.5](docs/report/sections/05-phan-d.tex).

Chạy `python scripts/package_d5_kaggle.py` để tạo `.cache/d3-kaggle/D5-base-vs-sft-demo.ipynb`. Import vào Kaggle Private, gắn duy nhất output SFT pilot rank 8, seed 41, epoch 2, chọn T4 và Run All. Notebook suy luận và đối chiếu dấu hiệu có sẵn trên 8 câu cố định; lưu `summary.json`, `predictions.jsonl` và `cases.json`. Không dùng `USER_TEST`, không có SFT+DPO hoặc người chấm; kết quả không phải D.5 theo đề.

### Demo tự động D.4/D.5 trên một notebook

Chạy `python scripts/package_d5_kaggle.py --full-demo`, import `.cache/d3-kaggle/D-demo-tu-dong.ipynb` vào Kaggle Private, gắn **D3-Release `release-01`** và **output SFT rank 8 seed 41** rồi Run All trên một T4. Có thể gắn thêm output D.4 v2 để tái dùng đáp án. Notebook tự sinh/chấm cặp, chạy DPO nếu đủ cặp, so sánh mô hình có thật và xuất `d-auto-demo/demo-report.md` cùng `demo-summary.json`. Nếu D.4 không huấn luyện thành công, báo lý do và chỉ so Base/SFT. Đây không phải đánh giá có người chấm hoặc `USER_TEST`.

## Tài liệu

- [Đề cương](docs/proposal/proposal.md) và [tài liệu tham khảo](references/README.md): phạm vi nghiên cứu, đề gốc và các bài báo nền tảng.
- [Sổ kiểm nguồn](docs/data/source-audit.md) và [hướng dẫn gán nhãn](docs/data/annotation-guide.md): căn cứ cho đáp án, tiêu chí kiểm QA và chấm cặp ưu tiên.
- [Tiến độ và bàn giao](docs/progress/project-context.md) và [kế hoạch phối hợp](docs/progress/team-execution-plan.md): quyết định, bằng chứng và phân công của nhóm.
