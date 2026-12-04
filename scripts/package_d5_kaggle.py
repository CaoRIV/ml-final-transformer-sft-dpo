"""Đóng notebook demo Kaggle; không truy cập Kaggle hoặc dữ liệu người."""
import argparse
from base64 import b64encode
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from textwrap import wrap
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / '.cache/d3-kaggle/D5-base-vs-sft-demo.ipynb'
FULL_OUTPUT = OUTPUT.with_name('D-demo-tu-dong.ipynb')
FILES = (
    'scripts/evaluate_d5_demo.py', 'scripts/d5_demo_cases.json', 'scripts/generate_d4_pairs.py',
    'scripts/prepare_d4_preferences.py', 'scripts/train_d3_sft.py', 'src/d3_data.py', 'src/d4_rolling.py',
    'requirements-d3.txt',
)
FULL_FILES = (*FILES, 'scripts/run_d_kaggle_demo.py', 'scripts/d4_synthetic.py',
              'scripts/train_d4_dpo.py', 'src/d4_dpo.py', 'src/dpo.py')

FULL_INTRO = '''# Phần D · Demo tự động từ SFT pilot đến D.4/D.5

**Kaggle Private → Add Input:** gắn **D3-Release `release-01`** và **output SFT pilot rank 8, seed 41, epoch 2** có `best_adapter/`. Có thể gắn thêm **output D.4 v2** để tái dùng câu trả lời, không tái dùng nhãn cũ. Không tải dataset mã, dữ liệu b03/b05, hồ sơ cá nhân hoặc `USER_TEST`.

Chọn một T4, bật Internet nếu cần tải model/gói công khai, rồi **Run All → Save Version Private**. D.4 tự tạo/chấm tối đa 24 cặp và chỉ huấn luyện DPO khi cả train và validation còn cặp hợp lệ. D.5 dùng cùng 8 câu minh họa cho Base, SFT và DPO pilot chỉ khi có checkpoint hoàn tất; nếu D.4 không huấn luyện được, vẫn so sánh Base/SFT và ghi lý do.

Lấy `d-auto-demo/demo-report.md` để trình bày, `demo-summary.json` để đối chiếu số và `d5/predictions.jsonl` để xem đáp án. Không có người chấm, không có khảo sát thật; đây không phải nghiệm thu D.4/D.5.
'''

INTRO = '''# D.5 · Minh họa Base và SFT pilot

Chạy suy luận trên 8 câu cố định do nhóm chuẩn bị, không dùng dữ liệu người. Hai mô hình dùng cùng prompt, revision và giải mã greedy. Quy tắc chỉ nhận diện tín hiệu văn bản, không thay kiểm định pháp lý, chấm mù hay D.5 chính thức.

**Kaggle Private:** Add Input → gắn duy nhất **output SFT pilot rank 8, seed 41, epoch 2**, rồi chọn một T4 và Run All. Không cần dataset mã, D3-Release, output D.4 hay huấn luyện. Bật Internet nếu cần tải mô hình và các gói công khai. Giữ version riêng tư.

Tải `d5-base-vs-sft-demo/summary.json`, `predictions.jsonl` và `cases.json`. `*_hits / *_assessed` là số tín hiệu tự động, không phải tỷ lệ đúng hay bịa. Output rỗng hoặc bị cắt không vào mẫu số marker và được đếm riêng.
'''

RUN = '''import hashlib, json, os, subprocess, sys, tempfile
from importlib import metadata
from pathlib import Path

FULL_DEMO = False
RUN_GPU = True
INSTALL_PACKAGES = True  # Chỉ cài pin thiếu sau dry-run; không thay PyTorch/CUDA.
SFT_RUN = None          # Tùy chọn: Copy path thư mục có run_manifest.json và best_adapter/.
OUTPUT = Path('/kaggle/working/d5-base-vs-sft-demo')
PILOT_RELEASE = None    # Chỉ demo toàn bộ: Copy path tới release-01 nếu không tự tìm thấy.
CANDIDATE_RUN = None    # Tùy chọn: output v2 chứa experiment.json và decisions/.
INPUT = Path('/kaggle/input')

if SFT_RUN is None:
    roots = []
    for manifest in INPUT.rglob('run_manifest.json'):
        if not (manifest.parent / 'best_adapter' / 'selection.json').is_file():
            continue
        data = json.loads(manifest.read_bytes())
        config = data.get('config', {})
        if config.get('seed') == 41 and config.get('lora_rank') == 8:
            roots.append(manifest.parent)
    if len(roots) != 1:
        raise ValueError(f'Tìm thấy {len(roots)} lượt rank 8 seed 41. Dùng Copy path và điền SFT_RUN.')
    SFT_RUN = roots[0]

env = dict(os.environ, HF_HUB_DISABLE_TELEMETRY='1', WANDB_DISABLED='true', CUDA_VISIBLE_DEVICES='0')
if FULL_DEMO:
    if PILOT_RELEASE is None:
        pilot_sha = '73771db3ea89245114009d7bc0488966f83382606db16c2573545480ff97af74'
        releases = [p.parent for p in INPUT.rglob('manifest.json')
                    if hashlib.sha256(p.read_bytes()).hexdigest() == pilot_sha]
        if len(releases) != 1:
            raise ValueError(f'Tìm thấy {len(releases)} release-01. Dùng Copy path và điền PILOT_RELEASE.')
        PILOT_RELEASE = releases[0]
    if CANDIDATE_RUN is None:
        previous = [p for p in INPUT.rglob('d4-synthetic-v2-pilot-release-01-s41')
                    if (p / 'experiment.json').is_file() and (p / 'decisions').is_dir()]
        if len(previous) > 1:
            raise ValueError('Có nhiều output D.4 v2. Dùng Copy path và điền CANDIDATE_RUN.')
        if previous:
            CANDIDATE_RUN = previous[0]
    script = 'run_d_kaggle_demo.py'
    extra = ['--pilot-release', str(PILOT_RELEASE)]
    if CANDIDATE_RUN:
        extra += ['--candidate-run', str(CANDIDATE_RUN)]
else:
    script, extra = 'evaluate_d5_demo.py', []
cmd = [sys.executable, str(CODE / 'scripts' / script), '--sft-run', str(SFT_RUN), '--output', str(OUTPUT), *extra]
subprocess.run(cmd + ['--check-only'], env=env, check=True)
if RUN_GPU:
    pins = [line for line in (CODE / 'requirements-d3.txt').read_text().splitlines() if line and not line.startswith('#')]
    def matches(pin):
        name, ver = pin.split('==')
        try:
            return metadata.version(name) == ver
        except metadata.PackageNotFoundError:
            return False
    if not all(map(matches, pins)):
        if not INSTALL_PACKAGES:
            raise RuntimeError('Thiếu gói đúng pin; bật INSTALL_PACKAGES nếu được phép tải.')
        with tempfile.TemporaryDirectory() as tmp:
            constraint, plan = Path(tmp) / 'torch.txt', Path(tmp) / 'pip.json'
            constraint.write_text('torch==' + metadata.version('torch'))
            pip = [sys.executable, '-m', 'pip', 'install', '-c', str(constraint), *pins]
            subprocess.run(pip + ['--dry-run', '--report', str(plan)], check=True)
            changes = [item['metadata']['name'].lower() for item in json.loads(plan.read_bytes())['install']]
            if any(name.startswith(('torch', 'triton', 'cuda', 'nvidia')) for name in changes):
                raise RuntimeError(f'Dừng để không thay stack GPU: {changes}')
            subprocess.run(pip, check=True)
    subprocess.run(cmd, env=env, check=True)
else:
    print('Chỉ kiểm đầu vào: chưa chạy suy luận GPU.')
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--full-demo', action='store_true')
    full = parser.parse_args().full_demo
    output = FULL_OUTPUT if full else OUTPUT
    intro = FULL_INTRO if full else INTRO
    run = (RUN.replace('FULL_DEMO = False', 'FULL_DEMO = True')
           .replace('/kaggle/working/d5-base-vs-sft-demo', '/kaggle/working/d-auto-demo')) if full else RUN
    buffer = BytesIO()
    with ZipFile(buffer, 'w') as bundle:
        for path in (FULL_FILES if full else FILES):
            bundle.writestr(ZipInfo(path), (ROOT / path).read_bytes(), compress_type=ZIP_DEFLATED)
    data = buffer.getvalue()
    encoded = '\n'.join(f'    {line!r}' for line in wrap(b64encode(data).decode('ascii'), 100))
    bootstrap = f'''# Mã dự án và câu minh họa đi kèm; không chứa checkpoint/dữ liệu khảo sát.
from base64 import b64decode
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

payload = b64decode(\n{encoded},\n    validate=True,\n)
if sha256(payload).hexdigest() != {sha256(data).hexdigest()!r}:
    raise ValueError('Gói mã không khớp SHA-256. Import lại notebook gốc.')
_bundle_dir = TemporaryDirectory(prefix='d5-kaggle-')
CODE = Path(_bundle_dir.name)
with ZipFile(BytesIO(payload)) as bundle:
    bundle.extractall(CODE)
del payload
'''
    cells = []
    for name, kind, source in (('intro', 'markdown', intro), ('bundle', 'code', bootstrap), ('run', 'code', run)):
        cell = {'id': name, 'cell_type': kind, 'metadata': {}, 'source': source.splitlines(keepends=True)}
        if kind == 'code':
            cell.update(execution_count=None, outputs=[])
        if name == 'bundle':
            cell['metadata']['jupyter'] = {'source_hidden': True}
        cells.append(cell)
    notebook = {'nbformat': 4, 'nbformat_minor': 5, 'cells': cells,
                'metadata': {'kernelspec': {'display_name': 'Python 3', 'language': 'python', 'name': 'python3'}}}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(notebook, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    print(output.relative_to(ROOT).as_posix())


if __name__ == '__main__':
    main()
