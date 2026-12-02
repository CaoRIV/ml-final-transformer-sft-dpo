"""Chọn cấu hình pilot D.3 và đo độ biến thiên của cấu hình đã khóa."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
from statistics import mean, stdev
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import train_d3_sft as sft
from src.d3_data import load_release

PILOT_SHA256 = "73771db3ea89245114009d7bc0488966f83382606db16c2573545480ff97af74"
SCREEN_SEED, SCREEN_EPOCHS, MAX_LENGTH, BATCH_SIZE = 40, 2, 512, 1
REPEAT_SEEDS = (41, 42, 43, 44, 45)


@dataclass(frozen=True)
class Trial:
    name: str
    rank: int
    alpha: int
    lr: float

    def config(self, seed: int, epochs: int) -> argparse.Namespace:
        return argparse.Namespace(rank=self.rank, alpha=self.alpha, lr=self.lr, seed=seed,
                                  epochs=epochs, max_length=MAX_LENGTH, batch_size=BATCH_SIZE)


TRIALS = (
    Trial("baseline", 8, 16, 1e-4),
    Trial("rank16", 16, 32, 1e-4),  # Giữ alpha/r = 2 khi đổi rank.
    Trial("alpha8", 8, 8, 1e-4),
    Trial("lr-low", 8, 16, 5e-5),
)


def select_trial(curves: list[list[dict]]) -> tuple[Trial, int]:
    _, trial_index, epoch = min((row["validation_nll"], i, row["epoch"])
                                for i, curve in enumerate(curves) for row in curve)
    return TRIALS[trial_index], epoch


def fixed_epoch_summary(curves: dict[int, list[dict]], epoch: int) -> dict:
    rows = {seed: next(row for row in curves[seed] if row["epoch"] == epoch) for seed in REPEAT_SEEDS}
    fields = ("validation_nll", "validation_ppl")
    return {
        "epoch": epoch,
        "per_seed": [{"seed": seed, **{field: row[field] for field in fields}} for seed, row in rows.items()],
        **{field: {"mean": mean(row[field] for row in rows.values()),
                   "sample_sd": stdev(row[field] for row in rows.values())} for field in fields},
    }


def load_completed_run(output: Path, config: argparse.Namespace, source: dict) -> tuple[dict, list[dict]]:
    def read_json(name: str) -> dict:
        return json.loads((output / name).read_bytes())

    manifest = read_json("run_manifest.json")
    summary = read_json("summary.json")
    if (manifest["config"] != sft._run_config(config)
            or manifest["release"]["manifest_sha256"] != PILOT_SHA256
            or manifest["source"] != source
            or manifest["model"] != {"id": sft.MODEL_ID, "revision": sft.MODEL_REVISION}):
        raise ValueError(f"Lượt chạy không khớp cấu hình, nguồn hoặc release: {output}")
    expected_epochs = list(range(1, config.epochs + 1))
    rows = [json.loads(line) for line in (output / "metrics.jsonl").read_bytes().splitlines()]
    if (summary["requested_epochs"] != config.epochs or summary["completed_epochs"] != config.epochs
            or summary["stopped_early"] is not False or summary["seed"] != config.seed
            or [row["epoch"] for row in rows] != expected_epochs):
        raise ValueError(f"Lượt chạy chưa hoàn tất đúng seed và số epoch: {output}")
    for row in rows:
        nll, ppl = row["validation_nll"], row["validation_ppl"]
        if (row["validation_tokens"] <= 0 or not math.isfinite(nll) or not math.isfinite(ppl)
                or nll < 0 or ppl < 1 or not math.isclose(nll, math.log(ppl), rel_tol=1e-8, abs_tol=1e-10)):
            raise ValueError(f"NLL/PPL validation không hợp lệ: {output}")
    return manifest, rows


def run_study(release: Path, root: Path) -> dict:
    files = ("scripts/train_d3_sft.py", "src/d3_data.py")
    source = {name: sft._sha256_file(ROOT / name) for name in files}
    environment = dict(os.environ, HF_HUB_DISABLE_TELEMETRY="1", WANDB_DISABLED="true", CUDA_VISIBLE_DEVICES="0")
    identity = None

    def run(trial: Trial, seed: int, epochs: int, output: Path) -> tuple[dict, list[dict]]:
        nonlocal identity
        cfg = trial.config(seed, epochs)
        if not output.exists():
            print(f"{trial.name} · seed={seed} · epochs={epochs}", flush=True)
            subprocess.run([sys.executable, str(ROOT / files[0]), "--release", str(release), "--output", str(output),
                            "--rank", str(cfg.rank), "--alpha", str(cfg.alpha), "--lr", str(cfg.lr), "--seed", str(seed),
                            "--epochs", str(epochs), "--max-length", str(MAX_LENGTH), "--batch-size", str(BATCH_SIZE)],
                           env=environment, check=True)
        elif not (output / "summary.json").is_file():
            raise ValueError(f"Thư mục có lượt dở dang: {output}. Lưu hiện vật và đặt STUDY_OUTPUT mới.")
        manifest, rows = load_completed_run(output, cfg, source)
        run_identity = (manifest["tokenizer"], manifest["runtime"], rows[0]["validation_tokens"])
        if identity is None:
            identity = run_identity
        if run_identity != identity or any(row["validation_tokens"] != identity[2] for row in rows):
            raise ValueError(f"Khác tokenizer, môi trường hoặc số token validation giữa các lượt: {output}")
        return manifest, rows

    curves = [run(trial, SCREEN_SEED, SCREEN_EPOCHS, root / "screen" / trial.name)[1] for trial in TRIALS]
    winner, epoch = select_trial(curves)
    selection = {"configuration": vars(winner), "epoch": epoch,
                 "criterion": "minimum validation token-mean NLL; ties: trial order then earlier epoch"}
    report = {
        "scope": "sft_pilot_only", "release_manifest_sha256": PILOT_SHA256, "source": source,
        "runner_sha256": sft._sha256_file(Path(__file__)),
        "screen_seed": SCREEN_SEED, "screen": [{"configuration": vars(trial), "epochs": curve}
                                                for trial, curve in zip(TRIALS, curves, strict=True)],
        "selection": selection,
    }
    sft._atomic_json(root / "selection.json", report)
    repeats = {}
    for seed in REPEAT_SEEDS:
        output = root / "repeat" / f"seed-{seed}"
        # Cấu hình và epoch đã khóa; mỗi seed khởi tạo lại từ model nền.
        manifest, repeats[seed] = run(winner, seed, epoch, output)
        checkpoint = output / "checkpoints" / f"epoch-{epoch:04d}"
        run_hash = hashlib.sha256(sft._stable_json(sft._run_identity(manifest))).hexdigest()
        proof = sft._verify_checkpoint(checkpoint, run_hash)
        if proof["epoch"] != epoch or any(repeats[seed][-1][key] != proof["metrics"][key]
                                         for key in ("validation_nll", "validation_ppl", "validation_tokens")):
            raise ValueError(f"Chỉ số checkpoint và metrics.jsonl không khớp: {checkpoint}")
    report.update({
        "model": {"id": sft.MODEL_ID, "revision": sft.MODEL_REVISION},
        "tokenizer": identity[0], "runtime": identity[1], "validation_tokens": identity[2],
        "repeat": fixed_epoch_summary(repeats, epoch),
        "representative_seed": REPEAT_SEEDS[0],
        "representative_adapter": f"repeat/seed-{REPEAT_SEEDS[0]}/checkpoints/epoch-{epoch:04d}/adapter",
        "limitations": "Same six validation QA for selection and repeat; not USER_TEST or D.5.",
    })
    sft._atomic_json(root / "pilot-study.json", report)
    return {"status": "pilot-study-complete", "selection": selection, "repeat": report["repeat"],
            "report": str(root / "pilot-study.json")}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check-only", action="store_true", help="Chỉ kiểm release-01, không dùng GPU")
    args = parser.parse_args()
    if not args.check_only and args.output is None:
        parser.error("Huấn luyện cần --output")
    try:
        if sft._sha256_file(args.release / "manifest.json") != PILOT_SHA256:
            raise ValueError("Thí nghiệm chỉ nhận release-01 đã duyệt cho Kaggle Private; SHA-256 không khớp")
        manifest, splits = load_release(args.release)
        if args.check_only:
            result = {"check": "release-valid", "scope": "sft_pilot_only", "dataset_version": manifest["dataset_version"],
                      "manifest_sha256": PILOT_SHA256, "split_rows": {name: len(rows) for name, rows in splits.items()},
                      "screen_seed": SCREEN_SEED, "screen": [vars(trial) for trial in TRIALS],
                      "epochs_per_trial": SCREEN_EPOCHS, "repeat_seeds": REPEAT_SEEDS}
        else:
            result = run_study(args.release, args.output)
        print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"D.3 pilot: {error}") from error


if __name__ == "__main__":
    main()
