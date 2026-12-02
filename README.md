# Trợ lý hỏi đáp thủ tục hành chính tiếng Việt

Dự án nghiên cứu Transformer, tinh chỉnh có giám sát (SFT) và tối ưu theo cặp ưu tiên (DPO) cho bài toán hỏi đáp về **hộ tịch và chứng thực tại Hà Nội**. Mục tiêu là trả lời câu hỏi về hồ sơ, thời hạn và lệ phí dựa trên văn bản có thể kiểm chứng, đồng thời từ chối khi không đủ căn cứ.

**Trạng thái:** đã chạy SFT thử nghiệm với Qwen2.5-1.5B-Instruct trên Kaggle. Chưa huấn luyện DPO hoặc đánh giá trên câu hỏi khảo sát của người dùng. Bản thử nghiệm không thay thế hướng dẫn của cơ quan có thẩm quyền.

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

- **Chọn cấu hình pilot và chạy lặp:** dùng [notebook 09 mới](notebooks/09_d3_sft_kaggle.ipynb), gói mã mới từ `python scripts/package_d3_kaggle.py`, và dataset Private **D3-Release release-01** đã có. Giữ `MODE='pilot-study'`, `INSTALL_PACKAGES=False`, `RUN_TRAIN=False` khi kiểm CPU. Sau `release-valid` (18 train + 6 validation), bật một T4 và `RUN_TRAIN=True`; bật `INSTALL_PACKAGES` chỉ khi thiếu phiên bản và được phép tải. Save Version riêng tư rồi lấy `d3-pilot-study-release-01/pilot-study.json`. Lượt đơn hoặc resume cũ dùng `MODE='single'`. Không đưa b05 vào notebook.
- **Hỏi thử mà không huấn luyện lại:** mở [notebook suy luận](notebooks/10_d3_hoi_thu_kaggle.ipynb). `CODE_DIR` trỏ tới gói mã chứa `src/`; `RUN_DIR` trỏ tới thư mục kết quả chứa `run_manifest.json`, `summary.json` và `best_adapter/`. Chạy tuần tự rồi nhập câu hỏi vào `hoi(...)`.

Dữ liệu phát hành nội bộ và checkpoint không đi kèm bản clone. Quyền sử dụng `release-01` trên Kaggle Private không áp dụng cho b03. Phiếu đã điền, văn bản đồng ý và dữ liệu khảo sát không đưa lên Git; xem [quy trình bảo vệ dữ liệu](docs/data/privacy-workflow.md).

### D.4 — từ hai phiếu chấm đến DPO

Để minh chứng nhanh, dùng [D.4 pilot trên Kaggle Private](docs/data/d4-dpo.md#thí-điểm-dpo-tối-đa-24-cặp-trên-kaggle-private): tối đa 24 cặp trước lọc từ `release-01`, nhãn do SFT tự chấm, không tính vào chỉ tiêu 500. Quy trình chính vẫn yêu cầu hai phiếu độc lập cho mỗi cặp. Đã có mã, **chưa có kết quả DPO thực nghiệm**.

## Tài liệu

- [Đề cương](docs/proposal/proposal.md) và [tài liệu tham khảo](references/README.md): phạm vi nghiên cứu, đề gốc và các bài báo nền tảng.
- [Sổ kiểm nguồn](docs/data/source-audit.md) và [hướng dẫn gán nhãn](docs/data/annotation-guide.md): căn cứ cho đáp án, tiêu chí kiểm QA và chấm cặp ưu tiên.
- [Tiến độ và bàn giao](docs/progress/project-context.md) và [kế hoạch phối hợp](docs/progress/team-execution-plan.md): quyết định, bằng chứng và phân công của nhóm.
