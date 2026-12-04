# D.4 · Sinh cặp, chấm độc lập và huấn luyện DPO

## Thí điểm DPO tối đa 24 cặp trên Kaggle Private

**Kết quả Kaggle:** v1 và v2 cùng thử 18 train + 6 validation, giữ 0/24 ở mỗi lượt. V3 giữ **14/18 train và 2/6 validation** với nhãn tự động nhưng bước D.4 thoát mã 1. Tóm tắt không có traceback và không xác nhận huấn luyện DPO hoàn tất.

Chọn `MODE='synthetic-pilot'` trong notebook 11. Đây là minh chứng nội bộ, **không tính vào 500 cặp của đề**. Dùng `release-01`: **18 câu train, 6 câu validation**; mỗi câu có hai đáp án do cùng checkpoint SFT sinh chỉ từ câu hỏi.

Bản v3 chấm từng đáp án riêng theo F1 từ đơn/cặp từ liên tiếp với đáp án tham chiếu (trọng số `0.6/0.4`), trừ `0.25` nếu thấy số kèm đơn vị không có trong tham chiếu. Điểm khớp của đáp án thắng phải ≥ `0.20` và hơn đáp án còn lại ≥ `0.05`. Cặp rỗng, bị cắt, trùng, hòa hoặc khớp quá thấp không được dùng. Quy tắc này không xét vị trí A/B. Trần sinh là **384 token mỗi đáp án**, không vượt ngữ cảnh SFT. Output mới: `d4-synthetic-v3-pilot-release-01-s41`.

1. Tạo gói mã mới bằng `python scripts/package_d3_kaggle.py --d4-code`. Import [notebook 11](../../notebooks/11_d4_preference_data_and_dpo_kaggle.ipynb) và gắn ba input Private: gói **D4-code** mới, **D3-Release release-01** đã có, và **output lần SFT pilot seed 41** đã lưu. `SFT_RUN` là thư mục chứa `run_manifest.json`, `summary.json`, `best_adapter/` và `checkpoints/`; không trỏ tới thư mục adapter con. Dùng lượt rank 8 đã lưu và đã thử resume nếu muốn dùng ngay; không cần chạy lại SFT. Không gắn b03/b05, phiếu hay dữ liệu khảo sát.
2. Đặt `MODE='synthetic-pilot'`, `RUN_GPU=False`, `INSTALL_PACKAGES=False`; để `RELEASE_DIR=None`, `MANIFEST_SHA256=''`. `CODE_DIR`, `PILOT_RELEASE` và `SFT_RUN` được tự tìm nếu mỗi loại có đúng một kết quả; nếu không, dán *Copy path* vào ô tương ứng. Chạy tới `synthetic-input-valid`, `18 train`, `6 validation`; log có rank và epoch SFT để xác nhận đúng checkpoint.
   Nếu có output v2, gắn thêm dưới dạng Private và đặt `CANDIDATE_RUN` tới thư mục gốc chứa `experiment.json` và `decisions/`; với một thư mục v2 có tên mặc định notebook tự tìm được. Chỉ tái dùng hai đáp án sau khi khớp release, checkpoint, seed và hash văn bản; không tái dùng nhãn A/B cũ. Nếu không gắn output v2, notebook sinh lại.
3. Chọn một T4, đặt `RUN_GPU=True` và chạy lại từ đầu. Chỉ bật `INSTALL_PACKAGES` khi notebook báo thiếu đúng phiên bản và nhóm cho phép tải. Lượt DPO dùng hai epoch, β = 0,1, LR = `1e-5`; chỉ bắt đầu nếu cả train và validation có ít nhất một cặp giữ lại.
4. Save Version ở chế độ Private. Lấy `label-summary.json` và, nếu đã huấn luyện, thêm `synthetic-dpo/metrics.jsonl`, `synthetic-dpo/a4_objective_audit.json`, `synthetic-dpo/summary.json`. Minh chứng theo thứ tự: **số cặp thử/giữ/loại** theo split → **đối chiếu loss và gradient A.4** trên minibatch thí điểm → **DPO loss và margin validation** nếu có. Nếu một split rỗng, notebook lưu đầy đủ kết quả sinh/chấm với `dpo_input_ready=false` và kết thúc bình thường, không huấn luyện DPO.

`synthetic_reference_scored` là nhãn yếu dựa trên mức khớp tham chiếu, không có phiếu người thật. Hai đáp án có thể cùng sai; điểm cao không xác minh đúng pháp lý, đọc hiểu phủ định hay chất lượng trích dẫn. Prompt train đã dùng trong SFT, và 6 câu validation đã dùng chọn epoch SFT; không phải `USER_TEST`. Các chỉ số DPO chỉ phản ánh nhãn tự động, không dùng làm kết quả D.5.

## Mở rộng thí nghiệm nhãn mô hình nếu được cấp quyền

Chế độ `synthetic` dùng gói cuốn chiếu riêng; giữ nguyên quy tắc chấm, lọc và ghi nguồn nhãn như thí điểm.

1. Chuẩn bị tại máy nhóm. Gói đầu vào riêng chứa đáp án tham chiếu của đúng 73 câu train b03 đã lọc và 6 câu validation của pilot. Quyền dùng pilot trên Kaggle chỉ áp dụng cho release-01. Dùng gói mới trên môi trường được phép xử lý các QA này.

   ```powershell
   python scripts/d4_synthetic.py prepare --rolling .cache/d4-review/rolling-the-hung-73 --candidate data/review/d2/d2-official-main-b03 --pilot-release data/review/d2/d2-official-seed-v2-release-01 --output .cache/d4-synthetic-73
   python scripts/package_d3_kaggle.py --d4-code
   ```

2. Trong notebook 11, đặt `RELEASE_DIR` tới thư mục chứa `prompts.jsonl` và `manifest.json` vừa tạo, `MANIFEST_SHA256` bằng hash lệnh prepare in ra. Đặt `PILOT_RELEASE` tới release-01 tối giản, `CODE_DIR` tới gói mã mới và `SFT_RUN` tới output D.3 seed 41 có adapter cùng checkpoint epoch được chọn. Chạy toàn bộ notebook với `RUN_GPU=True` trên một T4. Hai epoch, β = 0,1 và LR = 1e-5 là cấu hình thử nghiệm cố định.
3. Kết quả từng câu nằm trong `decisions/`. Khi bị ngắt lúc sinh hoặc chấm, chạy lại với cùng output để tiếp tục từ câu kế. Xem `label-summary.json` để biết số cặp thực giữ ở từng split. Khi cả hai split còn cặp, script tự chạy DPO và lưu adapter, metrics cùng checkpoint trong `synthetic-dpo/`. Có thể dùng `RESUME` trỏ tới checkpoint epoch để nối lại huấn luyện.
4. Nhãn và manifest ghi `synthetic_reference_scored`, số phiếu người thật bằng 0. Báo riêng kết quả này với tiêu chí D.4 và D.5 của đề. Sáu câu validation đã dùng chọn epoch SFT. Đánh giá trên các câu này chỉ là validation nội bộ.

## Quy trình khi có hai người chấm độc lập

Chế độ `rolling` sinh dần các cặp từ câu b03 đã rà cho người chấm. Phiếu QA D.2 và phiếu so sánh D.4 là hai loại phiếu riêng.

| Bước | Đầu vào | Đầu ra / nơi chạy |
|---|---|---|
| Hiệu chuẩn | SFT `release-01`, adapter đã chọn | 10 cặp; Kaggle → mỗi người một CSV, không tính quota |
| Sinh lô chính | Release D.2 `main_sft_ready` có quyền dùng trên nền tảng; một adapter SFT cố định | Hai CSV trắng và provenance riêng; Kaggle |
| Khóa nhãn | Provenance, hai phiếu đã chấm riêng và đúng release D.2 | Ma trận đồng thuận, κ, các bất đồng cần xử lý; máy Hà |
| Phát hành | Khóa nhãn xác thực, quyết định phân xử của người thật | Tập `chosen/rejected` đã lọc; cần ≥500 train hợp lệ và validation riêng |
| Huấn luyện | Tập preference đã phát hành, adapter SFT tập chính tương ứng seed | Adapter DPO, chỉ số validation, checkpoint, phép đối chiếu A.4; Kaggle |

## Giao lô đầu cho Thế và Hưng

1. **Trên máy Hà**, tạo gói tối giản (không ghi đè):

   ```powershell
   python scripts/prepare_d4_rolling.py --reviews D:/Download/phieu-ra-the-reason-codes.csv --templates data/review/d2/d2-official-main-b03/offline-review-b03/phieu-ra-the.csv --output .cache/d4-review/rolling-the
   (Get-FileHash .cache/d4-review/rolling-the/manifest.json).Hash.ToLower()
   python scripts/package_d3_kaggle.py --d4-code
   ```

   Bản lọc không mang phiếu gốc, ghi chú, đáp án mẫu hay `USER_TEST`. Nếu sau này có phiếu của Hưng, xuất thành **gói riêng** với template `phieu-ra-hung.csv`; không thêm lại những câu đã giao từ cùng phiếu.
2. Nhóm xác nhận được phép dùng **đúng gói mới này** trên Kaggle Private trước khi đưa hai file `manifest.json`, `train.jsonl` lên. Dùng [notebook 11](../../notebooks/11_d4_preference_data_and_dpo_kaggle.ipynb) mới và ZIP mã mới: `MODE='rolling'`, `CODE_DIR` trỏ tới thư mục mã, `RELEASE_DIR` trỏ tới gói hai file, `MANIFEST_SHA256` bằng hash trên, `PILOT_RELEASE` trỏ tới D3-Release ba file, `SFT_RUN` trỏ tới output SFT pilot có `best_adapter/`. Chạy `RUN_GPU=False` để xem số câu thật từng lô, sau đó bật T4 và `RUN_GPU=True`.
3. Mỗi 20 câu, notebook xuất **một thư mục hoàn chỉnh**. Ngay khi có `lot-001`, lưu SHA provenance đã in rồi giao `phieu-01.csv` cho Thế và `phieu-02.csv` cho Hưng. Cả hai chấm hết cùng lô, độc lập, theo §3. Giữ nguyên thư mục và tên lô để không nhầm phiếu. Khi gián đoạn, giữ các lô đã xuất; đặt `FIRST_CHUNK` tới lô kế, không đổi seed, input, adapter hoặc `CHUNK_SIZE`.
4. Khóa từng lô bằng lệnh `lock` ở §3 (`--d2-release` là thư mục **hai file** của đợt đó), đọc kết quả đồng thuận trước khi phân xử. Nếu đến hạn vẫn thiếu dữ liệu, bàn giao số cặp đã sinh, số có đủ hai nhãn, số loại và đồng thuận trên đúng số đã khóa; không ghi là đủ 500.
5. Khi có D.2 chính, sinh thêm câu train + validation trong `generate`, điền `PRIOR_ROLLING` bằng các thư mục đầu vào đã dùng để tránh chấm trùng. Sau khi phân xử, dùng `python scripts/prepare_d4_preferences.py combine --help`: truyền `--d2-release`, `--d2-manifest-sha256`, `--output` và lặp `--batch THƯ_MỤC_KHÓA SHA_KHÓA CSV_PHÂN_XỬ` cho từng lô (ít nhất một cuốn chiếu và một lô chính). Chỉ gộp khi nội dung câu, đáp án mẫu, dẫn nguồn và split không đổi, cùng checkpoint/cấu hình sinh; nếu thiếu quota hoặc chưa có validation thì không xuất tập train DPO.

## 1. Chạy được ngay: 10 cặp hiệu chuẩn

Dùng [notebook 10](../../notebooks/10_d3_sft_inference_kaggle.ipynb) trong phiên Private có T4. Giữ `CODE_DIR` và `RUN_DIR` như lúc hỏi thử; gắn thêm dataset **D3-Release release-01**, đặt `PAIR_RELEASE_INPUT` bằng *Copy path* của thư mục chứa `manifest.json`, `train.jsonl`, `validation.jsonl`; đặt `PREPARE_OFFLINE_REVIEW=True` rồi chạy tuần tự. Giữ cả version và output riêng tư.

Trong `d3-offline-review-10/`, giữ `batch-provenance.private.json` và hai phiếu trắng nguyên bản cho Hà. Mỗi người nhận **một** bản sao CSV và chấm **tất cả** cặp: `phieu-01.csv` cho Thế, `phieu-02.csv` cho Hưng. Không gửi ánh xạ bí mật hoặc phiếu đã điền của người kia. Ghi SHA-256 provenance **trước khi phát phiếu**, chẳng hạn `(Get-FileHash $provenance -Algorithm SHA256).Hash.ToLower()` trong PowerShell. Lô này dùng được ở bước khóa nhãn để đo đồng thuận, không dùng ở bước phát hành.

## 2. Sinh lô chính (chỉ khi đủ đầu vào)

1. Tạo gói **chỉ chứa mã** bằng `python scripts/package_d3_kaggle.py --d4-code`. Import [notebook 11](../../notebooks/11_d4_preference_data_and_dpo_kaggle.ipynb); gắn bản đã giải nén của ZIP `d4-code-…` mà lệnh vừa in. `CODE_DIR` là thư mục chứa `scripts/`, `src/` và `requirements-d3.txt`.
2. Đặt `MODE='generate'`. `SFT_RUN` là thư mục output D.3 chứa manifest, `summary.json`, `best_adapter/` và checkpoint epoch được chọn. Ưu tiên dùng checkpoint trên tập chính; nếu nhóm chọn pilot làm **nguồn sinh**, ghi rõ giới hạn đó. Không thay adapter giữa lô. `RELEASE_DIR` và `MANIFEST_SHA256` phải là **release D.2 chính đã được phép**, không phải thư mục b03 ứng viên; `PILOT_RELEASE` là release-01 tối giản. Mỗi release gắn đúng ba tệp, không gắn snapshot nguồn hoặc `USER_TEST`.
3. Giữ `RUN_GPU=False` khi kiểm hash, nguồn, split và số prompt. Sau khi đạt, bật GPU, đặt `RUN_GPU=True`. Chỉ bật `INSTALL_PACKAGES` nếu thiếu đúng phiên bản và nhóm cho phép tải. Notebook dùng lại [các pin D.3](../../requirements-d3.txt), không tự nâng PyTorch.
4. Công cụ lấy các prompt khác nhau từ train và validation D.2 đã khóa theo họ; loại toàn bộ prompt train pilot (tránh tái dùng 10 prompt hiệu chuẩn). Mỗi prompt sinh hai đáp án từ cùng adapter với seed riêng; lưu cấu hình và dấu hiệu bị cắt. Không chọn lại đáp án sau khi thấy nhãn. Mặc định lấy 700 prompt train thô và tối đa 50 validation, **không bảo đảm còn 500 train sau khi loại hòa/lỗi**. `--train-count` và `--validation-count` điều khiển quy mô thực; không nhân bản prompt để bù thiếu.
5. Lưu version Private và SHA provenance mà script in. Kiểm quyền và rà an toàn trước khi chia sẻ; nếu phát hiện PII hoặc không thể cho người chấm xem một cặp an toàn thì giữ riêng, không gửi hoặc sửa trực tiếp phiếu đã phát. Dữ liệu người thật, phiếu chấm và bản đồ A/B không vào Git. Quyền của release-01 không cấp quyền upload tập chính.

## 3. Hai phiếu độc lập → đồng thuận trước phân xử (CPU)

Dùng [rubric §4–7](annotation-guide.md#4-rubric-lựa-chọn-preference-dpo). Giữ nguyên cột do hệ thống sinh. Mỗi người điền mã riêng (`RV_THE` hoặc `RV_HUNG`), nhãn `A`, `B`, `tie` hoặc `invalid`, mã lý do (phân cách bằng dấu phẩy nếu nhiều mã), lý do ngắn, `blocking_issue` (`none` khi không có), giờ bắt đầu/nộp ISO-8601 có múi giờ và xác nhận **`Tôi chưa xem nhãn/lý do của rater khác cho cặp này.`**. Không mặc định tie là B, không chọn A/B khi không thể so sánh công bằng. Khóa từng phiếu trước khi trao đổi.

Các lệnh sau chạy ở **thư mục gốc repo trên máy điều phối**. Ví dụ PowerShell dùng ổ riêng `D:\D4-private`; thay đường dẫn bằng hiện vật thật. Để đo lô hiệu chuẩn, `$d2` là release-01. Để khóa lô chính, `$d2` là release chính đã dùng sinh cặp. Không lấy SHA từ bản provenance đã sửa sau khi chấm.

```powershell
$root = 'D:\D4-private'
$batch = Join-Path $root 'batch'
$d2 = Join-Path $root 'd2-release'
$locked = Join-Path $root 'locked'
$batchHash = Read-Host 'SHA-256 provenance đã lưu trước khi phát phiếu'
python scripts/prepare_d4_preferences.py lock --provenance "$batch/batch-provenance.private.json" --provenance-sha256 $batchHash --d2-release $d2 --sheets "$root/returned/phieu-01.csv" "$root/returned/phieu-02.csv" --output $locked
```

Giữ nguyên toàn bộ thư mục khóa và lưu SHA manifest khóa mà lệnh in. Đọc **ma trận nhãn sau khi quy A/B về cùng candidate**, mẫu số có đủ hai nhãn hợp lệ, tỷ lệ đồng thuận quan sát và Cohen’s κ; `invalid` được báo riêng. κ không xác định nếu không có dữ liệu hợp lệ hoặc nếu mức đồng thuận kỳ vọng bằng 1. Không lấy kết quả sau phân xử để báo đồng thuận.

## 4. Phân xử và phát hành (CPU, chỉ dành cho lô chính)

Hà sao chép `disputes.private.csv` thành một file mới ngoài thư mục khóa. Đọc nguồn, hai lý do gốc và ánh xạ của cặp trước khi nhập `candidate_0`, `candidate_1` hoặc `exclude`, mã người phân xử, thời điểm và lý do. Không sửa phiếu gốc. Khi không có tranh chấp cần phân xử, giữ file có header nhưng không điền dòng. Cặp hòa nhất trí hoặc có lỗi chặn không thể đổi thành cặp train chỉ để đủ số.

```powershell
$lockHash = Read-Host 'SHA-256 manifest đã lưu lúc khóa nhãn'
python scripts/prepare_d4_preferences.py release --lock-dir $locked --lock-manifest-sha256 $lockHash --adjudications "$root/disputes-filled.private.csv" --output "$root/dpo-release"
```

Chỉ dùng bản có `manifest.json` ghi `status=dpo_ready`, có tối thiểu 500 cặp train với lựa chọn rõ ràng và validation khác họ. Khi bị chặn, báo count thật, kiểm lý do; không tự tạo phiếu/nhãn để vượt cổng. Giữ hồ sơ audit ở máy điều phối. Khi được nhóm cho phép, **chỉ chuyển** `manifest.json`, `train.jsonl`, `validation.jsonl` của release cho máy huấn luyện Private, không chuyển phiếu, lý do hoặc provenance ánh xạ.

## 5. DPO và cầu nối A.4 trên Kaggle

Trong notebook 11, đổi `MODE='train'`, `RELEASE_DIR` sang release **DPO**, ghim SHA-256 của manifest **DPO**. `SFT_RUN` lúc này bắt buộc là lượt **SFT tập chính** của seed đang chạy, cùng phiên bản dữ liệu D.2. Nguồn sinh preference có thể khác checkpoint này; nhưng policy lúc khởi tạo và reference đóng băng phải cùng bắt đầu từ **chính adapter SFT của seed đó**, không lấy model gốc làm reference. Đặt `SEED`, `BETA>0`, `EPOCHS` và `OUTPUT` phù hợp. Kiểm CPU trước, chỉ bật GPU sau đó.

Kiểm đầu vào thành công sẽ in `dpo-release-valid`. Sau mỗi epoch, xem `metrics.jsonl` (validation DPO loss, margin và tỷ lệ policy xếp `chosen` trên `rejected` theo reward tương đối); đây **không phải** tỷ lệ thắng do người chấm ở D.5. Đọc `a4_objective_audit.json` cho phép kiểm toán học và `best_adapter/selection.json` cho epoch được chọn.

DPO dùng tổng log-prob token **phần trả lời** sau causal shift, không lấy trung bình như PPL. Lưu kết quả đối chiếu objective A.4 và gradient trên minibatch từ dữ liệu thật, cấu hình/seed, peak VRAM, metrics, adapter đã chọn và checkpoint epoch. **Save Version** ở chế độ Private. Kiểm resume ở phiên mới từ checkpoint DPO sau epoch 1 của lịch ≥2 epoch; đối chiếu phần còn lại với run liên tục. Chỉ chọn β và epoch bằng validation. Với cấu hình đã khóa, làm 5 lượt độc lập theo kế hoạch (seed 41–45, mỗi seed dùng SFT tương ứng), báo trung bình và SD mẫu. Nếu không đủ nhãn/GPU thì ghi rõ số thực hiện. Đánh giá chất lượng trả lời trên `USER_TEST` thuộc D.5, không suy ra từ loss DPO.
