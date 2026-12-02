"""Kiểm từ hiện vật tổng hợp; các số fixture không phải số đo huấn luyện."""
import hashlib
import json
import math
from pathlib import Path
from statistics import stdev
import tempfile
import unittest

from scripts import run_d3_pilot_study as study
from scripts import train_d3_sft as sft


class PilotStudyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = {name: sft._sha256_file(study.ROOT / name) for name in (
            "scripts/train_d3_sft.py", "src/d3_data.py",
        )}

    def write_run(self, path, trial, seed, values, *, runtime="T4", save_checkpoint=False):
        path.mkdir(parents=True)
        manifest = {
            "model": {"id": sft.MODEL_ID, "revision": sft.MODEL_REVISION},
            "format_version": sft.FORMAT_VERSION,
            "config": sft._run_config(trial.config(seed, len(values))),
            "release": {"manifest_sha256": study.PILOT_SHA256},
            "source": self.source,
            "tokenizer": {"chat_template_sha256": "fixture-template"},
            "runtime": {"gpu": runtime},
        }
        summary = {"requested_epochs": len(values), "completed_epochs": len(values),
                   "stopped_early": False, "seed": seed}
        rows = [{"epoch": i, "validation_tokens": 30, "validation_nll": value,
                 "validation_ppl": math.exp(value)} for i, value in enumerate(values, 1)]
        (path / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (path / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
        (path / "metrics.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        if save_checkpoint:
            epoch = len(values)
            chk = path / "checkpoints" / f"epoch-{epoch:04d}"
            (chk / "adapter").mkdir(parents=True)
            (chk / "adapter" / "adapter_config.json").write_text("{}", encoding="utf-8")
            (chk / "training_state.pt").write_bytes(b"checkpoint fixture")
            digest = hashlib.sha256(sft._stable_json(sft._run_identity(manifest))).hexdigest()
            proof = sft._checkpoint_manifest(chk, epoch, digest, rows[-1])
            (chk / "checkpoint_manifest.json").write_text(json.dumps(proof), encoding="utf-8")
        return manifest

    def test_selects_on_screen_and_aggregates_same_epoch_for_all_five_seeds(self):
        # alpha8 wins at epoch 2. In every repeat, the earlier epoch happens to score better.
        for trial, nll in zip(study.TRIALS, ((1.6, 1.4), (1.8, 1.5), (1.7, 0.9), (1.2, 1.1)), strict=True):
            self.write_run(self.root / "screen" / trial.name, trial, study.SCREEN_SEED, nll)
        scores = (1.2, 1.3, 1.4, 1.5, 1.6)
        for seed, nll in zip(study.REPEAT_SEEDS, scores, strict=True):
            self.write_run(self.root / "repeat" / f"seed-{seed}", study.TRIALS[2], seed,
                           (0.8, nll), save_checkpoint=True)
        result = study.run_study(self.root / "unused-release", self.root)
        evidence = json.loads((self.root / "pilot-study.json").read_bytes())
        self.assertEqual(result["selection"]["configuration"]["name"], "alpha8")
        self.assertEqual(result["repeat"]["epoch"], 2)
        self.assertEqual([row["validation_nll"] for row in evidence["repeat"]["per_seed"]], list(scores))
        self.assertAlmostEqual(evidence["repeat"]["validation_nll"]["sample_sd"], stdev(scores))
        self.assertEqual(evidence["representative_adapter"], "repeat/seed-41/checkpoints/epoch-0002/adapter")

    def test_cannot_reuse_a_run_from_another_release(self):
        trial = study.TRIALS[0]
        run = self.root / "run"
        manifest = self.write_run(run, trial, 41, (2.0, 1.0))
        manifest["release"]["manifest_sha256"] = "0" * 64
        (run / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "không khớp cấu hình, nguồn hoặc release"):
            study.load_completed_run(run, trial.config(41, 2), self.source)

    def test_rejects_mixed_runtime_before_selecting(self):
        for trial in study.TRIALS[:2]:
            runtime = "T4" if trial.name == "baseline" else "P100"
            self.write_run(self.root / "screen" / trial.name, trial, study.SCREEN_SEED, (1.5, 1.0), runtime=runtime)
        with self.assertRaisesRegex(ValueError, "Khác tokenizer, môi trường hoặc số token"):
            study.run_study(self.root / "unused-release", self.root)
        self.assertFalse((self.root / "selection.json").exists())


if __name__ == "__main__":
    unittest.main()
