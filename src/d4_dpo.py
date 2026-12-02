"""D.4 preference-release gates and single-base-model QLoRA DPO trainer.

The GPU path deliberately keeps one quantized base model and two small LoRA adapters:
``reference`` is the frozen D.3 SFT adapter and ``default`` is its trainable copy.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import random
import shutil
import sys
import unicodedata
from typing import Any, Iterable, Mapping
from uuid import UUID

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src.d3_data import encode_qa
from scripts.train_d3_sft import (
    MODEL_ID,
    MODEL_REVISION,
    REQUIRED_VERSIONS,
    _atomic_directory,
    _atomic_json,
    _run_identity as _d3_run_identity,
    _rng_state,
    _restore_rng,
    _runtime_identity,
    _set_seeds,
    _sha256_file,
    _stable_json,
    _tree_hashes,
    _verify_checkpoint as _verify_d3_checkpoint,
)

FORMAT_VERSION = 1
_SHA256_HEX = set("0123456789abcdef")


class DPOReleaseError(ValueError):
    """The release is not a closed, trainable D.4 preference release."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise DPOReleaseError(message)


def _json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise DPOReleaseError(f"Không đọc được {label}: {error}") from error
    _require(isinstance(value, dict), f"{label} phải là JSON object")
    return value


def _sha256(value: Any, label: str) -> str:
    _require(isinstance(value, str) and len(value) == 64 and set(value) <= _SHA256_HEX, f"{label} phải là SHA-256 hex")
    return value


def _text(value: Any, label: str) -> str:
    _require(isinstance(value, str) and value.strip(), f"{label} phải là văn bản không rỗng")
    return value

def _normalized_prompt(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).split()).casefold()


def _uuid(value: Any, label: str) -> str:
    value = _text(value, label)
    try:
        UUID(value)
    except ValueError as error:
        raise DPOReleaseError(f"{label} phải là UUID") from error
    return value


def _parse_jsonl(path: Path, split: str) -> list[dict[str, Any]]:
    try:
        data = path.read_bytes()
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise DPOReleaseError(f"Không đọc được {split}.jsonl UTF-8: {error}") from error
    _require(text.endswith("\n"), f"{split}.jsonl phải kết thúc bằng newline")
    lines = text.splitlines()
    _require(bool(lines), f"{split}.jsonl rỗng")
    rows: list[dict[str, Any]] = []
    for number, line in enumerate(lines, 1):
        try:
            row = json.loads(line)
        except json.JSONDecodeError as error:
            raise DPOReleaseError(f"{split}.jsonl dòng {number} không phải JSON: {error}") from error
        _require(isinstance(row, dict), f"{split}.jsonl dòng {number} phải là object")
        rows.append(row)
    return rows


def _release_provenance(manifest: Mapping[str, Any]) -> Mapping[str, Any]:
    provenance = manifest.get("provenance", manifest)
    _require(isinstance(provenance, Mapping), "provenance release phải là object")
    return provenance

def _provenance_tokenizer(provenance: Mapping[str, Any], checkpoint: Mapping[str, Any]) -> Mapping[str, Any]:
    tokenizer = provenance.get("tokenizer", checkpoint.get("tokenizer"))
    if tokenizer is None and "tokenizer_chat_template_sha256" in checkpoint:
        tokenizer = {"chat_template_sha256": checkpoint["tokenizer_chat_template_sha256"]}
    _require(isinstance(tokenizer, Mapping), "Release thiếu tokenizer provenance")
    return tokenizer


def _validate_provenance(manifest: Mapping[str, Any]) -> None:
    provenance = _release_provenance(manifest)
    _require(provenance.get("calibration_only") is False, "Release DPO không được là calibration_only")
    _require(provenance.get("not_counted_toward_dpo_500") is False, "Release DPO không được loại khỏi quota 500")
    _require(provenance.get("pair_version") == "d4-main-v1", "pair_version phải là d4-main-v1")
    checkpoint = provenance.get("checkpoint")
    _require(isinstance(checkpoint, Mapping), "Release thiếu checkpoint provenance")
    _sha256(checkpoint.get("best_adapter_weights_sha256"), "checkpoint/best_adapter_weights_sha256")
    model = provenance.get("model", checkpoint.get("model"))
    _require(isinstance(model, Mapping) and model.get("id") == MODEL_ID and model.get("revision") == MODEL_REVISION,
             "Provenance model không phải D.3 SFT model đã chốt")
    tokenizer = _provenance_tokenizer(provenance, checkpoint)
    _sha256(tokenizer.get("chat_template_sha256", tokenizer.get("tokenizer_chat_template_sha256")),
            "tokenizer/chat_template_sha256")
    release = provenance.get("release", manifest.get("release"))
    _require(isinstance(release, Mapping), "Release thiếu D.2 release provenance")
    _sha256(release.get("manifest_sha256", manifest.get("release_manifest_sha256")), "release/manifest_sha256")


def validate_release(release: Path) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    """Verify the minimal DPO trainer release before importing any ML dependency."""
    root = Path(release)
    _require(root.is_dir() and not root.is_symlink(), "--release phải là thư mục release thật")
    manifest = _json_object(root / "manifest.json", "manifest.json")
    _require(manifest.get("status") == "dpo_ready", "manifest/status phải là dpo_ready")
    files = manifest.get("files")
    _require(isinstance(files, dict) and set(files) == {"train.jsonl", "validation.jsonl"},
             "manifest/files chỉ được chứa train.jsonl và validation.jsonl")
    release_hash = _sha256(manifest.get("release_manifest_sha256"), "release_manifest_sha256")
    _validate_provenance(manifest)
    provenance = _release_provenance(manifest)
    provenance_release = provenance.get("release", manifest.get("release"))
    _require(provenance_release.get("manifest_sha256", manifest.get("release_manifest_sha256")) == release_hash,
             "D.2 release hash ở provenance không khớp release_manifest_sha256")

    splits: dict[str, list[dict[str, Any]]] = {}
    pair_ids: set[str] = set()
    qa_ids: set[str] = set()
    normalized_prompts: set[str] = set()
    family_splits: dict[str, str] = {}
    for split in ("train", "validation"):
        digest = _sha256(files.get(f"{split}.jsonl"), f"files/{split}.jsonl")
        payload_path = root / f"{split}.jsonl"
        _require(payload_path.is_file() and not payload_path.is_symlink(), f"Thiếu {split}.jsonl")
        _require(_sha256_file(payload_path) == digest, f"{split}.jsonl không khớp SHA-256 manifest")
        rows = _parse_jsonl(payload_path, split)
        for number, row in enumerate(rows, 1):
            label = f"{split}/{number}"
            _require(set(row) == {"pair_id", "qa_id", "procedure_family_id", "split", "prompt_text", "chosen", "rejected"},
                     f"{label} không đúng schema trainer DPO")
            pair_id = _uuid(row.get("pair_id"), f"{label}/pair_id")
            _require(pair_id not in pair_ids, f"pair_id lặp giữa các split: {pair_id}")
            pair_ids.add(pair_id)
            qa_id = _uuid(row.get("qa_id"), f"{label}/qa_id")
            _require(qa_id not in qa_ids, f"qa_id lặp hoặc rò rỉ train/validation: {qa_id}")
            qa_ids.add(qa_id)
            family = _text(row.get("procedure_family_id"), f"{label}/procedure_family_id")
            _require(row.get("split") == split, f"{label}/split không khớp file")
            prompt = _text(row.get("prompt_text"), f"{label}/prompt_text")
            normalized_prompt = _normalized_prompt(prompt)
            _require(normalized_prompt not in normalized_prompts, f"prompt trùng chuẩn hóa hoặc rò rỉ train/validation: {label}")
            normalized_prompts.add(normalized_prompt)
            chosen = _text(row.get("chosen"), f"{label}/chosen")
            rejected = _text(row.get("rejected"), f"{label}/rejected")
            _require(chosen != rejected, f"{label} chosen và rejected không được trùng")
            if family in family_splits:
                _require(family_splits[family] == split, f"procedure_family_id rò rỉ qua split: {family}")
            else:
                family_splits[family] = split
        splits[split] = rows
    _require(len(splits["train"]) >= 500, "DPO train cần tối thiểu 500 pair")
    _require(bool(splits["validation"]), "DPO validation không được rỗng")
    return manifest, splits


def _sft_identity(sft: Path, release_manifest: Mapping[str, Any], expected_seed: int) -> dict[str, Any]:
    root = Path(sft)
    _require(root.is_dir() and not root.is_symlink(), "--sft-run phải là thư mục D.3 run thật")
    run_path = root / "run_manifest.json"
    run = _json_object(run_path, "D.3 run_manifest.json")
    _require(run.get("model") == {"id": MODEL_ID, "revision": MODEL_REVISION}, "D.3 model identity không khớp D.4")
    config = run.get("config")
    _require(isinstance(config, Mapping) and config.get("seed") == expected_seed,
             "D.3 SFT seed phải bằng --seed DPO, kể cả --check-only")
    release = run.get("release")
    _require(isinstance(release, Mapping), "D.3 run manifest thiếu release")
    _require(release.get("manifest_sha256") == release_manifest.get("release_manifest_sha256"),
             "D.3 SFT reference và DPO release không cùng D.2 release")
    d2_manifest = release.get("manifest")
    _require(isinstance(d2_manifest, Mapping) and d2_manifest.get("status") == "main_sft_ready",
             "D.3 SFT reference phải dùng D.2 main_sft_ready")
    tokenizer = run.get("tokenizer")
    _require(isinstance(tokenizer, Mapping), "D.3 run manifest thiếu tokenizer")
    chat_hash = _sha256(tokenizer.get("chat_template_sha256"), "D.3 tokenizer/chat_template_sha256")
    source = run.get("source")
    _require(isinstance(source, Mapping) and source.get("src/d3_data.py") == _sha256_file(_ROOT / "src" / "d3_data.py"),
             "D.3 prompt source src/d3_data.py không khớp")
    adapter = root / "best_adapter"
    weights, adapter_config = adapter / "adapter_model.safetensors", adapter / "adapter_config.json"
    _require(adapter.is_dir() and weights.is_file() and adapter_config.is_file(),
             "D.3 thiếu best_adapter adapter config hoặc safetensors weights")
    selection = _json_object(adapter / "selection.json", "D.3 best_adapter/selection.json")
    summary = _json_object(root / "summary.json", "D.3 summary.json")
    epoch = selection.get("epoch")
    _require(isinstance(epoch, int) and epoch >= 1 and summary.get("best_epoch") == epoch,
             "D.3 selection/summary không cùng best epoch")
    selected = selection.get("selected_checkpoint")
    _require(isinstance(selected, str) and selected, "D.3 selection thiếu selected_checkpoint")
    selected_path = Path(selected)
    selected_checkpoint = selected_path if selected_path.is_absolute() else root / selected_path
    _require(selected_checkpoint.name == f"epoch-{epoch:04d}", "D.3 selection không trỏ best epoch")
    d3_identity_hash = hashlib.sha256(_stable_json(_d3_run_identity(run))).hexdigest()
    try:
        checkpoint_manifest = _verify_d3_checkpoint(selected_checkpoint, d3_identity_hash)
    except ValueError as error:
        raise DPOReleaseError(f"D.3 best checkpoint không hợp lệ: {error}") from error
    _require(checkpoint_manifest.get("epoch") == epoch, "D.3 checkpoint epoch không khớp selection")
    checkpoint_adapter = selected_checkpoint / "adapter"
    _require(_sha256_file(weights) == _sha256_file(checkpoint_adapter / "adapter_model.safetensors")
             and _sha256_file(adapter_config) == _sha256_file(checkpoint_adapter / "adapter_config.json"),
             "D.3 best_adapter không khớp checkpoint đã chọn")
    # Pair provenance identifies the generator checkpoint.  The frozen DPO
    # reference is independently allowed to be another SFT run on this D.2 release.
    provenance = _release_provenance(release_manifest)
    generator_checkpoint = provenance["checkpoint"]
    pair_model = provenance.get("model", generator_checkpoint.get("model"))
    _require(pair_model == run["model"], "Provenance model không khớp D.3 run")
    pair_tokenizer = _provenance_tokenizer(provenance, generator_checkpoint)
    pair_hash = pair_tokenizer.get("chat_template_sha256", pair_tokenizer.get("tokenizer_chat_template_sha256"))
    _require(pair_hash == chat_hash, "Provenance tokenizer không khớp D.3 run")
    return {
        "run": run, "adapter": adapter, "adapter_weights_sha256": _sha256_file(weights),
        "adapter_config_sha256": _sha256_file(adapter_config), "chat_template_sha256": chat_hash, "selected_epoch": epoch,
    }


def check_release(release: Path, sft: Path, seed: int = 41) -> dict[str, Any]:
    manifest, splits = validate_release(release)
    sft_identity = _sft_identity(sft, manifest, seed)
    return {
        "check": "dpo-release-valid",
        "release": str(Path(release).resolve()),
        "release_manifest_sha256": manifest["release_manifest_sha256"],
        "split_pairs": {name: len(rows) for name, rows in splits.items()},
        "sft": {
            "run": str(Path(sft).resolve()), "best_adapter_weights_sha256": sft_identity["adapter_weights_sha256"],
            "best_adapter_config_sha256": sft_identity["adapter_config_sha256"], "selected_epoch": sft_identity["selected_epoch"],
        },
        "model": {"id": MODEL_ID, "revision": MODEL_REVISION},
        "training_dependencies_not_imported": True,
    }


def encode_pair(row: Mapping[str, Any], tokenizer: Any, max_length: int) -> dict[str, dict[str, list[int]]]:
    """Encode both responses with the D.3 prompt renderer and assistant mask."""
    _require(type(max_length) is int and max_length > 1, "max_length phải là integer >= 2")
    prompt = _text(row.get("prompt_text"), "pair/prompt_text")
    chosen = _text(row.get("chosen"), "pair/chosen")
    rejected = _text(row.get("rejected"), "pair/rejected")

    def response(text: str, label: str) -> dict[str, list[int]]:
        try:
            item = encode_qa({"question_text": prompt, "answer_text": text}, tokenizer, max_length)
        except ValueError as error:
            raise DPOReleaseError(f"Không mã hóa {label} theo D.3 prompt/mask contract: {error}") from error
        labels = item["labels"]
        prompt_length = next((index for index, token in enumerate(labels) if token != -100), None)
        _require(prompt_length is not None and prompt_length > 0 and any(token != -100 for token in labels[1:]),
                 f"{label} không có response token sau causal shift")
        return {**item, "prompt_ids": item["input_ids"][:prompt_length]}

    encoded = {"chosen": response(chosen, "chosen"), "rejected": response(rejected, "rejected")}
    _require(encoded["chosen"]["prompt_ids"] == encoded["rejected"]["prompt_ids"], "chosen/rejected không cùng encoded prompt")
    return encoded


def encode_pairs(rows: Iterable[Mapping[str, Any]], tokenizer: Any, max_length: int) -> list[dict[str, Any]]:
    return [{"pair_id": row["pair_id"], **encode_pair(row, tokenizer, max_length)} for row in rows]


def paired_batches(torch, rows: list[dict[str, Any]], batch_size: int, pad_token_id: int, *, shuffle: bool, generator=None):
    indexes = list(range(len(rows)))
    if shuffle:
        order = torch.randperm(len(indexes), generator=generator).tolist()
        indexes = [indexes[index] for index in order]
    for start in range(0, len(indexes), batch_size):
        selected = [rows[index] for index in indexes[start:start + batch_size]]
        sequences = [entry[name] for name in ("chosen", "rejected") for entry in selected]
        width = max(len(sequence["input_ids"]) for sequence in sequences)
        input_ids = torch.full((len(sequences), width), pad_token_id, dtype=torch.long)
        attention_mask = torch.zeros((len(sequences), width), dtype=torch.long)
        labels = torch.full((len(sequences), width), -100, dtype=torch.long)
        for index, sequence in enumerate(sequences):
            length = len(sequence["input_ids"])
            input_ids[index, :length] = torch.tensor(sequence["input_ids"], dtype=torch.long)
            attention_mask[index, :length] = torch.tensor(sequence["attention_mask"], dtype=torch.long)
            labels[index, :length] = torch.tensor(sequence["labels"], dtype=torch.long)
        yield {
            "input_ids": input_ids, "attention_mask": attention_mask, "labels": labels,
            "pair_count": len(selected), "pair_ids": [entry["pair_id"] for entry in selected],
        }


def response_logps(torch, logits, labels):
    """Summed causal log probabilities of response tokens only, one value per row."""
    if logits.ndim != 3 or labels.ndim != 2 or tuple(logits.shape[:2]) != tuple(labels.shape):
        raise ValueError("logits/labels không cùng batch và sequence shape")
    targets = labels[:, 1:]
    mask = targets.ne(-100)
    if not bool(mask.any(dim=1).all().item()):
        raise ValueError("Một response không có token sau causal shift")
    positions = mask.nonzero(as_tuple=False)
    selected_logits = logits[:, :-1, :][positions[:, 0], positions[:, 1]].float()
    selected_targets = targets[positions[:, 0], positions[:, 1]]
    selected_logps = torch.log_softmax(selected_logits, dim=-1).gather(-1, selected_targets.unsqueeze(-1)).squeeze(-1)
    totals = torch.zeros(logits.size(0), device=logits.device, dtype=selected_logps.dtype)
    return totals.scatter_add(0, positions[:, 0], selected_logps)


def split_pair_logps(values):
    if values.ndim != 1 or values.numel() == 0 or values.numel() % 2:
        raise ValueError("Cần 2B summed logps cho chosen/rejected")
    midpoint = values.numel() // 2
    return values[:midpoint], values[midpoint:]




def dpo_metrics(torch, policy_chosen, policy_rejected, reference_chosen, reference_rejected, beta: float) -> dict[str, float]:
    chosen_reward = beta * (policy_chosen - reference_chosen)
    rejected_reward = beta * (policy_rejected - reference_rejected)
    margin = chosen_reward - rejected_reward
    return {
        "dpo_loss": float((-torch.nn.functional.logsigmoid(margin)).mean().item()),
        "chosen_reward": float(chosen_reward.mean().item()),
        "rejected_reward": float(rejected_reward.mean().item()),
        "reward_margin": float(margin.mean().item()),
        "reward_accuracy": float((margin > 0).float().mean().item()),
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True, type=Path, help="Thư mục D.4 dpo_ready chỉ có train/validation pair")
    parser.add_argument("--sft-run", required=True, type=Path, help="D.3 run chứa run_manifest.json và best_adapter/")
    parser.add_argument("--output", type=Path, help="Thư mục artifact DPO mới hoặc run đang resume")
    parser.add_argument("--seed", type=int, default=41)
    parser.add_argument("--beta", type=float, default=0.1)
    parser.add_argument("--lr", type=float, default=1e-5)
    parser.add_argument("--epochs", type=int, default=2)
    parser.add_argument("--max-length", type=int, default=1024)
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--resume", type=Path, help="checkpoint epoch-* hoặc output DPO trước đó")
    parser.add_argument("--stop-after-epoch", type=int, help="Dừng có chủ ý sau epoch để kiểm resume")
    parser.add_argument("--check-only", action="store_true", help="Chỉ kiểm release/SFT; không import torch/HF hay tải model")
    args = parser.parse_args()
    if args.output is None and not args.check_only:
        parser.error("--output là bắt buộc khi không dùng --check-only")
    if args.epochs <= 0 or args.max_length <= 1 or args.batch_size <= 0:
        parser.error("epochs, max-length và batch-size phải dương; max-length >= 2")
    if args.stop_after_epoch is not None and not 1 <= args.stop_after_epoch <= args.epochs:
        parser.error("stop-after-epoch phải nằm trong [1, epochs]")
    if not math.isfinite(args.beta) or args.beta <= 0 or not math.isfinite(args.lr) or args.lr <= 0:
        parser.error("beta và lr phải hữu hạn, dương")
    return args


def _require_training_dependencies():
    mismatches: list[str] = []
    for package, expected in REQUIRED_VERSIONS.items():
        try:
            actual = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            mismatches.append(f"{package} chưa cài (cần {expected})")
        else:
            if actual != expected:
                mismatches.append(f"{package}={actual} (cần {expected})")
    if mismatches:
        raise RuntimeError("D.4 cần package phiên bản đã chốt: " + "; ".join(mismatches))
    import torch
    from peft import PeftModel, get_peft_model_state_dict, prepare_model_for_kbit_training, set_peft_model_state_dict
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
    return torch, PeftModel, get_peft_model_state_dict, prepare_model_for_kbit_training, set_peft_model_state_dict, AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig


def _run_config(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "seed": args.seed, "beta": args.beta, "learning_rate": args.lr, "epochs": args.epochs,
        "max_length": args.max_length, "batch_size": args.batch_size, "precision": "fp16-autocast-no-grad-scaler",
        "quantization": {"load_in_4bit": True, "type": "nf4", "double_quant": True, "compute_dtype": "float16"},
        "reference": "frozen D3 best_adapter in PEFT adapter 'reference'", "policy": "trainable byte-identical D3 best_adapter copy in PEFT adapter 'default'",
    }


def _make_manifest(args: argparse.Namespace, release: Path, release_manifest: Mapping[str, Any], sft: Path,
                   sft_identity: Mapping[str, Any], tokenizer, torch) -> dict[str, Any]:
    template = getattr(tokenizer, "chat_template", None)
    if not isinstance(template, str) or not template:
        raise ValueError("Tokenizer phải có chat_template cố định")
    template_hash = hashlib.sha256(template.encode("utf-8")).hexdigest()
    if template_hash != sft_identity["chat_template_sha256"]:
        raise ValueError("Tokenizer tải về không khớp chat template D.3")
    return {
        "format_version": FORMAT_VERSION, "model": {"id": MODEL_ID, "revision": MODEL_REVISION}, "config": _run_config(args),
        "release": {"path": str(release.resolve()), "manifest_sha256": release_manifest["release_manifest_sha256"], "trainer_manifest_sha256": _sha256_file(release / "manifest.json")},
        "sft": {
            "path": str(sft.resolve()), "run_manifest_sha256": _sha256_file(sft / "run_manifest.json"),
            "best_adapter_weights_sha256": sft_identity["adapter_weights_sha256"],
            "best_adapter_config_sha256": sft_identity["adapter_config_sha256"], "selected_epoch": sft_identity["selected_epoch"],
        },
        "tokenizer": {"name_or_path": tokenizer.name_or_path, "vocab_size": tokenizer.vocab_size, "pad_token": tokenizer.pad_token, "pad_token_id": tokenizer.pad_token_id, "eos_token": tokenizer.eos_token, "eos_token_id": tokenizer.eos_token_id, "padding_side": tokenizer.padding_side, "truncation_side": tokenizer.truncation_side, "chat_template_sha256": template_hash},
        "source": {"scripts/train_d4_dpo.py": _sha256_file(_ROOT / "scripts" / "train_d4_dpo.py"), "src/d4_dpo.py": _sha256_file(Path(__file__)), "src/dpo.py": _sha256_file(_ROOT / "src" / "dpo.py"), "src/d3_data.py": _sha256_file(_ROOT / "src" / "d3_data.py")},
        "runtime": _runtime_identity(torch),
    }


def _run_identity(manifest: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "format_version": manifest["format_version"], "model": manifest["model"], "config": manifest["config"],
        "release_manifest_sha256": manifest["release"]["manifest_sha256"],
        "trainer_manifest_sha256": manifest["release"]["trainer_manifest_sha256"],
        "sft": {
            "run_manifest_sha256": manifest["sft"]["run_manifest_sha256"],
            "best_adapter_weights_sha256": manifest["sft"]["best_adapter_weights_sha256"],
            "best_adapter_config_sha256": manifest["sft"]["best_adapter_config_sha256"],
            "selected_epoch": manifest["sft"]["selected_epoch"],
        },
        "tokenizer": {key: value for key, value in manifest["tokenizer"].items() if key != "name_or_path"},
        "source": manifest["source"],
    }


def _prepare_run(output: Path, manifest: Mapping[str, Any], resume: Path | None) -> str:
    incoming = _stable_json(_run_identity(manifest))
    run_manifest = output / "run_manifest.json"
    if output.exists():
        if not output.is_dir():
            raise FileExistsError(f"--output không phải thư mục: {output}")
        if not resume:
            raise FileExistsError("--output đã tồn tại; dùng thư mục mới hoặc --resume")
        existing = _json_object(run_manifest, "run_manifest resume")
        if _stable_json(_run_identity(existing)) != incoming:
            raise ValueError("Cấu hình/release/SFT/tokenizer/source của resume không khớp run identity")
    else:
        output.mkdir(parents=True, exist_ok=False)
        _atomic_json(run_manifest, manifest)
    return hashlib.sha256(incoming).hexdigest()


def _checkpoint_manifest(directory: Path, epoch: int, run_identity_hash: str, metrics: Mapping[str, Any]) -> dict[str, Any]:
    return {"format_version": FORMAT_VERSION, "complete": True, "epoch": epoch, "run_manifest_sha256": run_identity_hash, "metrics": dict(metrics), "files": _tree_hashes(directory)}


def _save_checkpoint(torch, model, optimizer, shuffle_generator, get_peft_model_state_dict, output: Path, epoch: int,
                     run_identity_hash: str, metrics: Mapping[str, Any], best_record: Mapping[str, Any]) -> Path:
    checkpoint = output / "checkpoints" / f"epoch-{epoch:04d}"
    def populate(directory: Path) -> None:
        adapter = directory / "adapter"
        model.save_pretrained(adapter, safe_serialization=True, selected_adapters=["default"], save_embedding_layers=False)
        state = {"format_version": FORMAT_VERSION, "epoch": epoch,
                 "policy_adapter_state": {name: tensor.detach().cpu() for name, tensor in get_peft_model_state_dict(model, adapter_name="default").items()},
                 "optimizer_state": optimizer.state_dict(), "rng_state": _rng_state(torch), "shuffle_generator_state": shuffle_generator.get_state(),
                 "metrics": dict(metrics), "best_record": copy.deepcopy(dict(best_record))}
        torch.save(state, directory / "training_state.pt")
        _atomic_json(directory / "checkpoint_manifest.json", _checkpoint_manifest(directory, epoch, run_identity_hash, metrics))
    _atomic_directory(checkpoint, populate)
    return checkpoint


def _verify_checkpoint(path: Path, expected_run_identity_hash: str) -> dict[str, Any]:
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"Checkpoint không hợp lệ: {path}")
    manifest = _json_object(path / "checkpoint_manifest.json", "checkpoint_manifest.json")
    if manifest.get("format_version") != FORMAT_VERSION or manifest.get("complete") is not True or manifest.get("run_manifest_sha256") != expected_run_identity_hash:
        raise ValueError("Checkpoint không khớp run identity hoặc chưa hoàn tất")
    expected = manifest.get("files")
    if not isinstance(expected, dict) or "training_state.pt" not in expected or "adapter/adapter_config.json" not in expected:
        raise ValueError("Checkpoint manifest thiếu training state/adapter")
    actual = _tree_hashes(path)
    actual.pop("checkpoint_manifest.json", None)
    if actual != expected:
        raise ValueError(f"Checksum checkpoint không khớp: {path}")
    return manifest


def _find_resume_checkpoint(path: Path, expected_run_identity_hash: str) -> Path:
    if path.name.startswith("epoch-"):
        _verify_checkpoint(path, expected_run_identity_hash)
        return path
    candidates = sorted((path / "checkpoints").glob("epoch-*"), reverse=True)
    failures: list[str] = []
    for candidate in candidates:
        try:
            _verify_checkpoint(candidate, expected_run_identity_hash)
            return candidate
        except ValueError as error:
            failures.append(str(error))
    suffix = f" ({failures[0]})" if failures else ""
    raise ValueError(f"Không tìm thấy checkpoint hoàn tất có thể resume dưới {path}{suffix}")


def _load_resume(torch, model, optimizer, shuffle_generator, set_peft_model_state_dict, checkpoint: Path, expected_run_identity_hash: str):
    _verify_checkpoint(checkpoint, expected_run_identity_hash)
    state = torch.load(checkpoint / "training_state.pt", map_location="cpu", weights_only=True)
    if not isinstance(state, dict) or state.get("format_version") != FORMAT_VERSION:
        raise ValueError("training_state checkpoint không hợp lệ")
    epoch, best = state.get("epoch"), state.get("best_record")
    if not isinstance(epoch, int) or epoch < 1 or not isinstance(best, dict) or not isinstance(best.get("epoch"), int) or not isinstance(best.get("validation_dpo_loss"), (int, float)):
        raise ValueError("training_state thiếu epoch/best validation record")
    policy = state.get("policy_adapter_state")
    generator_state = state.get("shuffle_generator_state")
    if not isinstance(policy, dict) or generator_state is None:
        raise ValueError("training_state thiếu policy/shuffle state")
    result = set_peft_model_state_dict(model, policy, adapter_name="default")
    if getattr(result, "unexpected_keys", []):
        raise ValueError(f"Policy checkpoint có key lạ: {result.unexpected_keys}")
    optimizer.load_state_dict(state.get("optimizer_state"))
    _restore_rng(torch, state.get("rng_state"))
    shuffle_generator.set_state(generator_state.cpu())
    return epoch, copy.deepcopy(best)


def _save_best_adapter(model, output: Path, checkpoint: Path, epoch: int, metrics: Mapping[str, Any]) -> None:
    target = output / "best_adapter"
    if target.exists():
        backup = output / ".best_adapter.previous"
        if backup.exists():
            shutil.rmtree(backup)
        os.replace(target, backup)
    else:
        backup = None
    try:
        def populate(directory: Path) -> None:
            model.save_pretrained(directory, safe_serialization=True, selected_adapters=["default"], save_embedding_layers=False)
            _atomic_json(directory / "selection.json", {"selected_checkpoint": str(checkpoint.relative_to(output)), "epoch": epoch,
                          "criterion": "minimum validation DPO loss", "metrics": dict(metrics)})
        _atomic_directory(target, populate)
    except BaseException:
        if backup is not None and backup.exists():
            os.replace(backup, target)
        raise
    else:
        if backup is not None:
            shutil.rmtree(backup)


def _copy_prior_best_adapter(output: Path, resume_checkpoint: Path, best_record: Mapping[str, Any], expected_run_identity_hash: str) -> None:
    epoch = best_record.get("epoch")
    if not isinstance(epoch, int) or epoch < 1:
        raise ValueError("Checkpoint không có best epoch")
    source = resume_checkpoint.parent / f"epoch-{epoch:04d}"
    _verify_checkpoint(source, expected_run_identity_hash)
    target = output / "best_adapter"
    if target.exists():
        raise FileExistsError(f"best_adapter đã tồn tại: {target}")
    def populate(directory: Path) -> None:
        shutil.copytree(source / "adapter", directory, dirs_exist_ok=True)
        _atomic_json(directory / "selection.json", {"selected_checkpoint": str(source.resolve()), "epoch": epoch,
                      "criterion": "minimum validation DPO loss", "metrics": dict(best_record), "copied_from_read_only_resume": True})
    _atomic_directory(target, populate)


def _write_metrics(output: Path, row: Mapping[str, Any]) -> None:
    with (output / "metrics.jsonl").open("a", encoding="utf-8", newline="\n") as destination:
        destination.write(_stable_json(dict(row)).decode("utf-8"))
        destination.flush()
        os.fsync(destination.fileno())


def _forward_logps(torch, model, batch: Mapping[str, Any], *, adapter: str, grad: bool):
    model.set_adapter(adapter)
    model.train(mode=grad)
    context = torch.enable_grad() if grad else torch.inference_mode()
    with context:
        with torch.autocast(device_type="cuda", dtype=torch.float16):
            logits = model(input_ids=batch["input_ids"], attention_mask=batch["attention_mask"], use_cache=False).logits
        return response_logps(torch, logits, batch["labels"])


def _first_minibatch_audit(torch, model, batch: Mapping[str, Any], beta: float, output: Path) -> None:
    """Compare A.4 against an independent two-class cross-entropy DPO objective."""
    from src.dpo import dpo_loss as a4_dpo_loss
    cpu_rng, cuda_rng, python_rng = torch.get_rng_state(), torch.cuda.get_rng_state_all(), random.getstate()
    try:
        reference = _forward_logps(torch, model, batch, adapter="reference", grad=False)
        ref_chosen, ref_rejected = split_pair_logps(reference)
        model.zero_grad(set_to_none=True)
        policy = _forward_logps(torch, model, batch, adapter="default", grad=True)
        policy_chosen, policy_rejected = split_pair_logps(policy)
        a4 = a4_dpo_loss(policy_chosen, policy_rejected, ref_chosen, ref_rejected, beta=beta)
        a4.backward()
        a4_grads = {name: parameter.grad.detach().float().cpu().clone() for name, parameter in model.named_parameters() if parameter.requires_grad and parameter.grad is not None}
        model.zero_grad(set_to_none=True)
        policy = _forward_logps(torch, model, batch, adapter="default", grad=True)
        policy_chosen, policy_rejected = split_pair_logps(policy)
        class_logits = torch.stack((beta * (policy_chosen - ref_chosen.detach()), beta * (policy_rejected - ref_rejected.detach())), dim=1)
        independent = torch.nn.functional.cross_entropy(class_logits, torch.zeros(class_logits.size(0), dtype=torch.long, device=class_logits.device))
        independent.backward()
        independent_grads = {name: parameter.grad.detach().float().cpu() for name, parameter in model.named_parameters() if parameter.requires_grad and parameter.grad is not None}
        _require(bool(a4_grads) and set(a4_grads) == set(independent_grads), "Audit A.4 không thu được cùng tập LoRA gradients")
        max_difference = max(float((a4_grads[name] - independent_grads[name]).abs().max().item()) for name in a4_grads)
        loss_difference = abs(float(a4.detach().item()) - float(independent.detach().item()))
        _require(loss_difference <= 1e-6 and max_difference <= 1e-5, "A.4 loss/gradient không khớp cross-entropy PyTorch độc lập")
        pair_count = int(batch["pair_count"])
        response_masks = batch["labels"][:, 1:].ne(-100)
        chosen_mask, rejected_mask = response_masks[:pair_count], response_masks[pair_count:]
        margin = beta * ((policy_chosen - policy_rejected) - (ref_chosen - ref_rejected))
        _atomic_json(output / "a4_objective_audit.json", {
            "format_version": FORMAT_VERSION, "source": "real first DPO minibatch before optimizer step", "beta": beta,
            "pair_ids": list(batch["pair_ids"]), "pairs": pair_count,
            "response_token_counts": {"chosen": chosen_mask.sum(dim=1).tolist(), "rejected": rejected_mask.sum(dim=1).tolist()},
            "response_mask_sha256": hashlib.sha256(_stable_json({"chosen": chosen_mask.to(dtype=torch.uint8).tolist(), "rejected": rejected_mask.to(dtype=torch.uint8).tolist()})).hexdigest(),
            "a4_loss": float(a4.detach().item()), "independent_cross_entropy_loss": float(independent.detach().item()),
            "loss_absolute_difference": loss_difference, "gradient_max_absolute_difference": max_difference,
            "trainable_gradient_tensors": len(a4_grads), "a4_source_sha256": _sha256_file(_ROOT / "src" / "dpo.py"),
            "logps": {"policy_chosen": policy_chosen.detach().float().cpu().tolist(), "policy_rejected": policy_rejected.detach().float().cpu().tolist(), "reference_chosen": ref_chosen.detach().float().cpu().tolist(), "reference_rejected": ref_rejected.detach().float().cpu().tolist()},
            "reward_margins": margin.detach().float().cpu().tolist(),
        })
    finally:
        model.zero_grad(set_to_none=True)
        random.setstate(python_rng)
        torch.set_rng_state(cpu_rng)
        torch.cuda.set_rng_state_all(cuda_rng)
        model.set_adapter("default")
        model.train()


def _validation_metrics(torch, model, rows, batch_size: int, pad_token_id: int, beta: float) -> dict[str, float | int]:
    totals = {"dpo_loss": 0.0, "chosen_reward": 0.0, "rejected_reward": 0.0, "reward_margin": 0.0, "reward_accuracy": 0.0}
    pairs = 0
    for batch in paired_batches(torch, rows, batch_size, pad_token_id, shuffle=False):
        batch = {name: value.to("cuda", non_blocking=True) if name not in {"pair_count", "pair_ids"} else value for name, value in batch.items()}
        reference = _forward_logps(torch, model, batch, adapter="reference", grad=False)
        policy = _forward_logps(torch, model, batch, adapter="default", grad=False)
        metrics = dpo_metrics(torch, *split_pair_logps(policy), *split_pair_logps(reference), beta)
        count = batch["pair_count"]
        pairs += count
        for key in totals:
            totals[key] += metrics[key] * count
    if pairs == 0:
        raise ValueError("Validation DPO không có pair")
    model.set_adapter("default")
    model.train()
    return {"validation_pairs": pairs, **{f"validation_{key}": value / pairs for key, value in totals.items()}}


def main() -> None:
    args = _parse_args()
    try:
        if args.check_only:
            print(json.dumps(check_release(args.release, args.sft_run, args.seed), ensure_ascii=False, sort_keys=True))
            return
        release_manifest, splits = validate_release(args.release)
        sft_identity = _sft_identity(args.sft_run, release_manifest, args.seed)
    except (OSError, ValueError, RuntimeError, DPOReleaseError) as error:
        raise SystemExit(f"D4 DPO lỗi: {error}") from error
    train_pairs(args, release_manifest, splits, sft_identity)


def train_pairs(args, release_manifest, splits, sft_identity):
    """Run the shared optimizer on pairs prepared by the calling entry point."""
    try:
        torch, PeftModel, get_peft_model_state_dict, prepare_model_for_kbit_training, set_peft_model_state_dict, AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig = _require_training_dependencies()
        from src.dpo import dpo_loss as a4_dpo_loss
        if not torch.cuda.is_available() or torch.cuda.device_count() != 1:
            raise RuntimeError("D.4 QLoRA yêu cầu chính xác một CUDA GPU")
        if torch.cuda.get_device_capability(0) < (6, 0):
            raise RuntimeError("GPU D.4 cần compute capability >= 6.0")
        _set_seeds(torch, args.seed)
        torch.cuda.reset_peak_memory_stats(0)
        tokenizer = AutoTokenizer.from_pretrained(MODEL_ID, revision=MODEL_REVISION, trust_remote_code=False, use_fast=True)
        tokenizer.padding_side = "right"
        if tokenizer.pad_token_id is None:
            if tokenizer.eos_token_id is None:
                raise ValueError("Tokenizer không có pad_token hoặc eos_token")
            tokenizer.pad_token = tokenizer.eos_token
        train_rows = encode_pairs(splits["train"], tokenizer, args.max_length)
        validation_rows = encode_pairs(splits["validation"], tokenizer, args.max_length)
        run_manifest = _make_manifest(args, args.release, release_manifest, args.sft_run, sft_identity, tokenizer, torch)
        if "synthetic_experiment" in release_manifest:
            run_manifest["synthetic_experiment"] = release_manifest["synthetic_experiment"]
        run_identity_hash = _prepare_run(args.output, run_manifest, args.resume)
        quantization = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=torch.float16)
        base = AutoModelForCausalLM.from_pretrained(MODEL_ID, revision=MODEL_REVISION, trust_remote_code=False, quantization_config=quantization,
                                                    torch_dtype=torch.float16, device_map={"": 0}, low_cpu_mem_usage=True, use_safetensors=True)
        base.config.use_cache = False
        base = prepare_model_for_kbit_training(base, use_gradient_checkpointing=True)
        # PEFT's documented multi-adapter API holds two adapters over one base; no duplicate full model graph.
        model = PeftModel.from_pretrained(base, sft_identity["adapter"], adapter_name="reference", is_trainable=False)
        model.load_adapter(sft_identity["adapter"], adapter_name="default", is_trainable=True)
        model.set_adapter("default")
        for name, parameter in model.named_parameters():
            if ".reference." in name:
                parameter.requires_grad_(False)
        trainable = [parameter for parameter in model.parameters() if parameter.requires_grad]
        if not trainable:
            raise RuntimeError("Không tìm thấy trainable policy LoRA parameter")
        optimizer = torch.optim.AdamW(trainable, lr=args.lr)
        generator = torch.Generator(device="cpu")
        generator.manual_seed(args.seed)
        start_epoch, best_record = 1, None
        if args.resume:
            checkpoint = _find_resume_checkpoint(args.resume, run_identity_hash)
            completed, best_record = _load_resume(torch, model, optimizer, generator, set_peft_model_state_dict, checkpoint, run_identity_hash)
            start_epoch = completed + 1
            source_run = checkpoint.parents[1]
            if args.output.resolve() != source_run.resolve():
                _copy_prior_best_adapter(args.output, checkpoint, best_record, run_identity_hash)
                _atomic_json(args.output / "resumed_from.json", {"checkpoint": str(checkpoint.resolve()), "source_run": str(source_run.resolve()), "best_epoch_before_resume": best_record["epoch"]})
        audit_batch = next(paired_batches(torch, train_rows, args.batch_size, tokenizer.pad_token_id, shuffle=False))
        audit_batch = {name: value.to("cuda", non_blocking=True) if name not in {"pair_count", "pair_ids"} else value for name, value in audit_batch.items()}
        _first_minibatch_audit(torch, model, audit_batch, args.beta, args.output)
        last_completed = start_epoch - 1
        for epoch in range(start_epoch, args.epochs + 1):
            total_loss, pair_count = 0.0, 0
            for batch in paired_batches(torch, train_rows, args.batch_size, tokenizer.pad_token_id, shuffle=True, generator=generator):
                batch = {name: value.to("cuda", non_blocking=True) if name not in {"pair_count", "pair_ids"} else value for name, value in batch.items()}
                optimizer.zero_grad(set_to_none=True)
                reference = _forward_logps(torch, model, batch, adapter="reference", grad=False)
                policy = _forward_logps(torch, model, batch, adapter="default", grad=True)
                loss = a4_dpo_loss(*split_pair_logps(policy), *split_pair_logps(reference), beta=args.beta)
                if not torch.isfinite(loss):
                    raise FloatingPointError(f"DPO loss không hữu hạn ở epoch {epoch}")
                loss.backward()
                optimizer.step()
                total_loss += float(loss.detach().item()) * batch["pair_count"]
                pair_count += batch["pair_count"]
            if pair_count == 0:
                raise ValueError("Train DPO không có pair")
            validation = _validation_metrics(torch, model, validation_rows, args.batch_size, tokenizer.pad_token_id, args.beta)
            metrics = {"epoch": epoch, "train_pairs": pair_count, "train_dpo_loss": total_loss / pair_count, **validation,
                       "peak_vram_bytes": int(torch.cuda.max_memory_allocated(0)), "peak_vram_reserved_bytes": int(torch.cuda.max_memory_reserved(0))}
            is_best = best_record is None or validation["validation_dpo_loss"] < best_record["validation_dpo_loss"]
            if is_best:
                best_record = copy.deepcopy(metrics)
            checkpoint = _save_checkpoint(torch, model, optimizer, generator, get_peft_model_state_dict, args.output, epoch, run_identity_hash, metrics, best_record)
            if is_best:
                _save_best_adapter(model, args.output, checkpoint, epoch, metrics)
            _write_metrics(args.output, {**metrics, "checkpoint": str(checkpoint.relative_to(args.output)), "is_best": is_best})
            print(json.dumps({"epoch": epoch, **validation, "is_best": is_best}, ensure_ascii=False), flush=True)
            last_completed = epoch
            if args.stop_after_epoch == epoch:
                break
        _atomic_json(args.output / "summary.json", {"run_manifest": "run_manifest.json", "metrics": "metrics.jsonl", "best_adapter": "best_adapter", "a4_objective_audit": "a4_objective_audit.json", "selection_metric": "minimum validation DPO loss", "requested_epochs": args.epochs, "completed_epochs": last_completed, "stopped_early": last_completed < args.epochs, "best_epoch": None if best_record is None else best_record["epoch"], "seed": args.seed})
    except (OSError, ValueError, RuntimeError, FloatingPointError, DPOReleaseError) as error:
        raise SystemExit(f"D4 DPO lỗi: {error}") from error


__all__ = ["DPOReleaseError", "MODEL_ID", "MODEL_REVISION", "check_release", "dpo_metrics", "encode_pair", "encode_pairs", "main", "paired_batches", "response_logps", "split_pair_logps", "validate_release"]
