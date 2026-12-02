"""CPU-only unit gates for the D.4 trainer; no model download or CUDA required."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from src import d4_dpo


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _row(split: str, family: str, number: int = 0) -> dict:
    return {
        "pair_id": str(uuid4()), "qa_id": str(uuid4()), "procedure_family_id": family, "split": split,
        "prompt_text": f"Thủ tục này cần gì? Mã {number}", "chosen": "Nộp hồ sơ đúng hạn.", "rejected": "Không cần hồ sơ.",
    }


def _write_release(root: Path, *, train_count: int = 500, same_validation_family: bool = False) -> tuple[Path, str]:
    root.mkdir(parents=True, exist_ok=False)
    train = [_row("train", "family-train", number) for number in range(train_count)]
    validation = [_row("validation", "family-train" if same_validation_family else "family-validation", train_count)]
    files = {}
    for split, rows in (("train", train), ("validation", validation)):
        payload = b"".join(json.dumps(row, ensure_ascii=False, sort_keys=True).encode("utf-8") + b"\n" for row in rows)
        (root / f"{split}.jsonl").write_bytes(payload)
        files[f"{split}.jsonl"] = _sha(payload)
    d2_hash = "a" * 64
    generator_weights = "b" * 64
    manifest = {
        "status": "dpo_ready", "files": files, "release_manifest_sha256": d2_hash,
        "provenance": {
            "calibration_only": False, "not_counted_toward_dpo_500": False, "pair_version": "d4-main-v1",
            "release": {"manifest_sha256": d2_hash},
            "checkpoint": {"best_adapter_weights_sha256": generator_weights},
            "model": {"id": d4_dpo.MODEL_ID, "revision": d4_dpo.MODEL_REVISION},
            "tokenizer": {"chat_template_sha256": "c" * 64},
        },
    }
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root, d2_hash


def _write_sft(root: Path, d2_hash: str) -> Path:
    checkpoint_adapter = root / "checkpoints" / "epoch-0002" / "adapter"
    checkpoint_adapter.mkdir(parents=True)
    weights = b"independent frozen D3 reference"
    (checkpoint_adapter / "adapter_model.safetensors").write_bytes(weights)
    (checkpoint_adapter / "adapter_config.json").write_text("{}", encoding="utf-8")
    (checkpoint_adapter.parent / "training_state.pt").write_bytes(b"synthetic checkpoint state")
    run = {
        "format_version": 1, "model": {"id": d4_dpo.MODEL_ID, "revision": d4_dpo.MODEL_REVISION},
        "config": {"seed": 41},
        "release": {"manifest_sha256": d2_hash, "manifest": {"status": "main_sft_ready"}},
        "tokenizer": {"chat_template_sha256": "c" * 64},
        "source": {"src/d3_data.py": d4_dpo._sha256_file(d4_dpo._ROOT / "src" / "d3_data.py")},
    }
    (root / "run_manifest.json").write_text(json.dumps(run), encoding="utf-8")
    identity = hashlib.sha256(d4_dpo._stable_json(d4_dpo._d3_run_identity(run))).hexdigest()
    checkpoint = checkpoint_adapter.parent
    checkpoint_manifest = {
        "format_version": 1, "complete": True, "epoch": 2, "run_manifest_sha256": identity,
        "metrics": {}, "files": d4_dpo._tree_hashes(checkpoint),
    }
    (checkpoint / "checkpoint_manifest.json").write_text(json.dumps(checkpoint_manifest), encoding="utf-8")
    adapter = root / "best_adapter"
    adapter.mkdir()
    (adapter / "adapter_model.safetensors").write_bytes(weights)
    (adapter / "adapter_config.json").write_text("{}", encoding="utf-8")
    (adapter / "selection.json").write_text(json.dumps({"epoch": 2, "selected_checkpoint": "checkpoints/epoch-0002"}), encoding="utf-8")
    (root / "summary.json").write_text(json.dumps({"best_epoch": 2}), encoding="utf-8")
    return root


class ToyTokenizer:
    eos_token_id = 999

    def apply_chat_template(self, messages, *, tokenize, add_generation_prompt):
        assert tokenize is True
        prompt = "|".join(message["content"] for message in messages[:2])
        prefix = [11, *map(ord, prompt), 12]
        if add_generation_prompt:
            return prefix
        return [*prefix, *map(ord, messages[-1]["content"]), self.eos_token_id]


class BadPrefixTokenizer(ToyTokenizer):
    def apply_chat_template(self, messages, *, tokenize, add_generation_prompt):
        ids = super().apply_chat_template(messages, tokenize=tokenize, add_generation_prompt=add_generation_prompt)
        return ids if add_generation_prompt else [0, *ids]


class D4ReleaseAndEncodingTest(unittest.TestCase):
    def test_cpu_gate_accepts_separate_generator_and_reference_sft_weights(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            release, d2_hash = _write_release(root / "release")
            sft = _write_sft(root / "sft", d2_hash)
            report = d4_dpo.check_release(release, sft)
            self.assertEqual(report["split_pairs"], {"train": 500, "validation": 1})
            self.assertEqual(report["sft"]["best_adapter_weights_sha256"], _sha(b"independent frozen D3 reference"))

    def test_gate_rejects_family_leakage(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            release, _ = _write_release(root / "release", same_validation_family=True)
            with self.assertRaises(d4_dpo.DPOReleaseError):
                d4_dpo.validate_release(release)

    def test_pair_encoding_masks_prompt_and_refuses_prefix_mismatch_or_truncation(self):
        row = _row("train", "family")
        encoded = d4_dpo.encode_pair(row, ToyTokenizer(), max_length=10_000)
        self.assertEqual(encoded["chosen"]["prompt_ids"], encoded["rejected"]["prompt_ids"])
        self.assertTrue(all(token == -100 for token in encoded["chosen"]["labels"][:len(encoded["chosen"]["prompt_ids"])]))
        with self.assertRaises(d4_dpo.DPOReleaseError):
            d4_dpo.encode_pair(row, BadPrefixTokenizer(), max_length=10_000)
        with self.assertRaises(d4_dpo.DPOReleaseError):
            d4_dpo.encode_pair(row, ToyTokenizer(), max_length=2)


try:
    import torch
except ImportError:  # pragma: no cover - the non-torch gates above still run.
    torch = None


@unittest.skipIf(torch is None, "torch is unavailable")
class D4TorchMathAndResumeTest(unittest.TestCase):
    def test_response_logps_are_response_only_and_dpo_detaches_reference(self):
        logits = torch.zeros((2, 3, 2), dtype=torch.float32, requires_grad=True)
        labels = torch.tensor([[-100, 0, 1], [-100, 1, -100]])
        logps = d4_dpo.response_logps(torch, logits, labels)
        self.assertTrue(torch.allclose(logps, torch.tensor([-2.0, -1.0]) * torch.log(torch.tensor(2.0))))
        policy_chosen = torch.tensor([0.2], requires_grad=True)
        policy_rejected = torch.tensor([0.0], requires_grad=True)
        reference_chosen = torch.tensor([0.1], requires_grad=True)
        reference_rejected = torch.tensor([0.0], requires_grad=True)
        from src.dpo import dpo_loss
        loss = dpo_loss(policy_chosen, policy_rejected, reference_chosen, reference_rejected, beta=0.1)
        loss.backward()
        self.assertIsNone(reference_chosen.grad)
        self.assertIsNone(reference_rejected.grad)
        self.assertIsNotNone(policy_chosen.grad)

    def test_real_torch_adapter_copy_and_checkpoint_restore(self):
        class TwoAdapter(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.reference = torch.nn.Parameter(torch.tensor([3.0]), requires_grad=False)
                self.policy = torch.nn.Parameter(torch.tensor([3.0]))
                self.active = "default"

            def set_adapter(self, name):
                self.active = name

            def forward(self):
                return self.reference if self.active == "reference" else self.policy

            def save_pretrained(self, directory, **_kwargs):
                directory.mkdir(parents=True, exist_ok=True)
                (directory / "adapter_config.json").write_text("{}", encoding="utf-8")
                (directory / "adapter_model.safetensors").write_bytes(b"toy")

        model = TwoAdapter()
        model.set_adapter("reference")
        self.assertFalse(model().requires_grad)
        model.set_adapter("default")
        self.assertTrue(model().requires_grad)
        optimizer = torch.optim.AdamW([model.policy], lr=0.01)
        generator = torch.Generator().manual_seed(41)
        metrics = {"epoch": 1, "validation_dpo_loss": 0.5}
        get_state = lambda current, adapter_name: {"policy": current.policy.detach().clone()}
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "run"
            output.mkdir()
            checkpoint = d4_dpo._save_checkpoint(torch, model, optimizer, generator, get_state, output, 1, "f" * 64, metrics, metrics)
            model.policy.data.fill_(99.0)
            new_optimizer = torch.optim.AdamW([model.policy], lr=0.01)
            new_generator = torch.Generator().manual_seed(0)
            def restore(current, state, adapter_name):
                current.policy.data.copy_(state["policy"])
                return type("LoadResult", (), {"unexpected_keys": []})()
            epoch, best = d4_dpo._load_resume(torch, model, new_optimizer, new_generator, restore, checkpoint, "f" * 64)
            self.assertEqual(epoch, 1)
            self.assertEqual(best["validation_dpo_loss"], 0.5)
            self.assertTrue(torch.allclose(model.policy.detach(), torch.tensor([3.0])))


if __name__ == "__main__":
    unittest.main()
