"""Một lượt D.4/D.5 minh họa; không chứa USER_TEST hay nhãn người chấm."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import train_d3_sft as sft

_GROUP_LABELS = {"in_scope": "Trong phạm vi", "insufficient": "Thiếu điều kiện", "out_of_scope": "Ngoài phạm vi"}
_STATUS = {
    "trained": "Đã huấn luyện DPO pilot với nhãn tự động.",
    "no_admissible_pairs": "Không còn cặp ở ít nhất một split; không huấn luyện DPO.",
    "stage_failed": "Lượt D.4 lỗi; xem mã thoát và log. Không đưa DPO vào so sánh.",
}


def _read(path):
    return json.loads(path.read_bytes())


def _report(result):
    d4, d5 = result["d4"], result["d5"]
    lines = ["# Demo tự động — trợ lý thủ tục hành chính", "",
             "Không dùng khảo sát người thật, không có người chấm, không phải nghiệm thu D.4/D.5.",
             "", "## D.4 — cặp ưu tiên", "", _STATUS[d4["status"]]]
    if d4["exit_code"]:
        lines.append(f"Mã thoát D.4: `{d4['exit_code']}`.")
    if label := d4["label_summary"]:
        for split, counts in label["counts"].items():
            lines.append(f"- {split}: giữ {counts['accepted']}/{counts['attempted']} cặp (nguồn nhãn: `{label['label_source']}`).")
    if training := d4.get("training_summary"):
        lines.append(f"- DPO: {training['completed_epochs']} epoch; chọn epoch {training['best_epoch']} theo loss validation.")
        for row in d4["training_metrics"]:
            lines.append(f"  - Epoch {row['epoch']}: DPO loss validation {row['validation_dpo_loss']:.6g}; margin {row['validation_reward_margin']:.6g}.")
    if audit := d4.get("a4_audit"):
        lines.append(f"- Sai khác A.4: loss {audit['loss_absolute_difference']:.3g}; gradient tối đa {audit['gradient_max_absolute_difference']:.3g}.")
    lines.extend(["", "## D.5 — tín hiệu trên 8 câu minh họa", "",
                  "| Mô hình | Nhóm câu | Khớp dấu hiệu | Có tên nguồn | Cờ rà số | Rỗng | Bị cắt |",
                  "|---|---|---:|---:|---:|---:|---:|"])
    for model in d5["models"]:
        for group, caption in _GROUP_LABELS.items():
            row = d5["counts"][model][group]
            ratios = [f"{row[key + '_hits']}/{row[key + '_assessed']}" if row[key + '_assessed'] else "—"
                      for key in ("expected_markers", "named_source_marker", "number_review_flag")]
            lines.append(f"| {model} | {caption} | {' | '.join(ratios)} | {row['empty']} | {row['truncated']} |")
    lines.extend(["", "Các chỉ số là tín hiệu văn bản trên bộ câu cố định; không phải độ chính xác pháp lý, tỷ lệ bịa, hay tỷ lệ thắng của người chấm.", ""])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("pilot-release", "sft-run", "output"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--candidate-run", type=Path, help="Output D.4 v2 đã lưu để tái dùng đáp án, không tái dùng nhãn.")
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    d4_dir, d5_dir = args.output / "d4", args.output / "d5"
    d4_cmd = [sys.executable, str(ROOT / "scripts/d4_synthetic.py"), "run", "--pilot-only",
              "--pilot-release", str(args.pilot_release), "--sft-run", str(args.sft_run), "--output", str(d4_dir)]
    if args.candidate_run:
        d4_cmd += ["--candidate-run", str(args.candidate_run)]
    d5_cmd = [sys.executable, str(ROOT / "scripts/evaluate_d5_demo.py"), "--sft-run", str(args.sft_run), "--output", str(d5_dir)]
    if args.check_only:
        for cmd in (d4_cmd, d5_cmd):
            subprocess.run([*cmd, "--check-only"], check=True)
        return
    args.output.mkdir(parents=True, exist_ok=False)
    code = subprocess.run(d4_cmd, check=False).returncode
    label_path = d4_dir / "label-summary.json"
    labels = _read(label_path) if label_path.is_file() else None
    d4 = {"exit_code": code, "label_summary": labels}
    if code:
        d4["status"] = "stage_failed"
        print(f"D.4 lỗi (mã {code}); tiếp tục so sánh Base/SFT, không báo đã huấn luyện DPO.", flush=True)
    elif labels["dpo_input_ready"]:
        trained = d4_dir / "synthetic-dpo"
        d4.update(status="trained", a4_audit=_read(trained / "a4_objective_audit.json"),
                  training_summary=_read(trained / "summary.json"),
                  training_metrics=[json.loads(line) for line in (trained / "metrics.jsonl").read_bytes().splitlines()])
        d5_cmd += ["--dpo-run", str(trained)]
    else:
        d4["status"] = "no_admissible_pairs"
    subprocess.run(d5_cmd, check=True)
    result = {"scope": "automated_demo_not_course_evaluation", "used_user_test": False, "human_ratings": 0,
              "d4": d4, "d5": _read(d5_dir / "summary.json")}
    sft._atomic_json(args.output / "demo-summary.json", result)
    report = _report(result)
    (args.output / "demo-report.md").write_text(report, encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
