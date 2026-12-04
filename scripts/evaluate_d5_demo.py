"""So sánh Base, SFT pilot và DPO pilot nếu có; không đọc USER_TEST."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import nullcontext
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from unicodedata import normalize

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import generate_d4_pairs as generation
from scripts import train_d3_sft as sft
from src.d3_data import SYSTEM_PROMPT

CASES = ROOT / "scripts/d5_demo_cases.json"
MODELS = ("base", "sft_pilot")
DPO_MODEL = "sft_dpo_pilot"
GROUPS = ("in_scope", "insufficient", "out_of_scope")
SCOPE = "illustrative_base_vs_sft_only"
DECODE = {"do_sample": False, "num_beams": 1, "max_new_tokens": 256}
CHECKS = ("expected_markers", "named_source_marker", "number_review_flag")
_SOURCE = re.compile(r"(?<!\d)387\s*/\s*qđ\s*[-–]\s*ttpvhcc\b")


def score(case, text, *, truncated):
    text = " ".join(normalize("NFC", text).casefold().split())
    if not text or truncated:
        return {"status": "empty" if not text else "truncated", "expected_markers": None,
                "named_source_marker": None, "number_review_flag": None}
    numbers = None
    if pattern := case.get("number_check"):
        numbers = [int(digits) for raw in re.findall(pattern, text) if (digits := re.sub(r"[., ]", "", raw))]
    return {"status": "complete", "expected_markers": all(re.search(p, text) for p in case["signals"]),
            "named_source_marker": bool(_SOURCE.search(text)) if case["group"] == "in_scope" else None,
            "number_review_flag": any(n not in case["allowed_numbers"] for n in numbers) if numbers else None}


def summarize(records, models=MODELS):
    keys = ("total", "complete", "empty", "truncated", *(f"{key}_{part}" for key in CHECKS for part in ("assessed", "hits")))
    counts = {name: {group: Counter(dict.fromkeys(keys, 0)) for group in GROUPS} for name in models}
    for row in records:
        c = counts[row["model"]][row["group"]]
        result = row["checks"]
        c["total"] += 1
        c[result["status"]] += 1
        for key in CHECKS:
            if result[key] is not None:
                c[key + "_assessed"] += 1
                c[key + "_hits"] += int(result[key])
    return counts


def check_checkpoint(run_dir):
    raw = json.loads((run_dir / "run_manifest.json").read_bytes())
    pilot = raw["release"]["manifest"]
    run, checkpoint = generation.checkpoint_info(run_dir, generation.PILOT_SHA, pilot, pilot)
    if (run["config"]["seed"], run["config"]["lora_rank"], checkpoint["selected_epoch"]) != (41, 8, 2):
        raise ValueError("Dùng output SFT pilot rank 8, seed 41, best epoch 2.")
    if pilot["family_splits"].get("chung-thuc-ban-sao") != "holdout":
        raise ValueError("Họ chứng thực bản sao không phải holdout của adapter này.")
    return run, checkpoint


def _dpo_checkpoint(dpo_run, sft_checkpoint):
    from scripts import d4_synthetic
    from src import d4_dpo

    manifest_path = dpo_run / "run_manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    summary = json.loads((dpo_run / "summary.json").read_bytes())
    adapter = dpo_run / "best_adapter"
    selection = json.loads((adapter / "selection.json").read_bytes())
    epoch = selection["epoch"]
    labels = manifest["synthetic_experiment"]
    if (manifest["model"] != sft_checkpoint["model"] or manifest["release"]["manifest_sha256"] != generation.PILOT_SHA
            or manifest["tokenizer"]["chat_template_sha256"] != sft_checkpoint["tokenizer_chat_template_sha256"]
            or any(manifest["sft"][key] != sft_checkpoint[key] for key in
                   ("run_manifest_sha256", "best_adapter_weights_sha256", "selected_epoch"))
            or manifest["sft"]["best_adapter_config_sha256"] != sft_checkpoint["adapter_config_sha256"]
            or labels["label_source"] != d4_synthetic.STATUS or labels["human_ratings"] != 0
            or labels["dpo_input_ready"] is not True or summary["completed_epochs"] != 2
            or summary["stopped_early"] or epoch != summary["best_epoch"] or epoch not in (1, 2)):
        raise ValueError("DPO pilot chưa hoàn tất hoặc không khớp đầu vào SFT của demo.")
    path = dpo_run / "checkpoints" / f"epoch-{epoch:04d}"
    identity = sha256(sft._stable_json(d4_dpo._run_identity(manifest))).hexdigest()
    proof = d4_dpo._verify_checkpoint(path, identity)
    weights = sft._sha256_file(adapter / "adapter_model.safetensors")
    if (proof["epoch"] != epoch or proof["files"]["adapter/adapter_model.safetensors"] != weights
            or proof["files"]["adapter/adapter_config.json"] != sft._sha256_file(adapter / "adapter_config.json")):
        raise ValueError("Best adapter DPO không khớp checkpoint đã chọn.")
    return adapter, {"run_manifest_sha256": sft._sha256_file(manifest_path), "adapter_weights_sha256": weights,
                     "selected_epoch": epoch, "completed_epochs": summary["completed_epochs"]}


def generate_records(cases, run_dir, run, dpo_adapter=None):
    import torch
    from transformers import GenerationConfig

    model, tokenizer = generation.load_sampling_model(run_dir, run)
    models = MODELS
    if dpo_adapter is not None:
        model.load_adapter(str(dpo_adapter), adapter_name="dpo_demo", is_trainable=False, local_files_only=True)
        models = (*MODELS, DPO_MODEL)
    eos, pad = tokenizer.eos_token_id, tokenizer.pad_token_id
    records = []
    with torch.inference_mode():
        for case in cases:
            messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": case["question"]}]
            ids = tokenizer.apply_chat_template(messages, tokenize=True, add_generation_prompt=True, return_tensors="pt").to(model.device)
            width = ids.shape[1]
            budget = min(DECODE["max_new_tokens"], run["config"]["max_length"] - width)
            if budget <= 0:
                raise ValueError(f"Câu {case['id']} không còn ngân sách sinh.")
            config = GenerationConfig(**(DECODE | {"max_new_tokens": budget}), eos_token_id=eos, pad_token_id=pad)
            mask = torch.ones_like(ids)
            for name in models:
                if dpo_adapter is not None and name != "base":
                    model.set_adapter("dpo_demo" if name == DPO_MODEL else "default")
                with model.disable_adapter() if name == "base" else nullcontext():
                    result = model.generate(input_ids=ids, attention_mask=mask, generation_config=config)
                tail = result[0, width:]
                text = tokenizer.decode(tail, skip_special_tokens=True).strip()
                tokens = tail.numel()
                truncated = tokens == budget and tail[-1].item() != eos
                records.append({"id": case["id"], "group": case["group"], "model": name, "answer": text,
                                "token_count": tokens, "budget": budget, "checks": score(case, text, truncated=truncated)})
            print(f"{case['id']}: xong {', '.join(models)}", flush=True)
    return records, {"torch": str(torch.__version__), "cuda": torch.version.cuda, "gpu": torch.cuda.get_device_name(0),
                     "packages": sft.REQUIRED_VERSIONS, "quantization": "NF4 double quantization, FP16 compute"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sft-run", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--dpo-run", type=Path, help="Output DPO pilot đã hoàn tất của đúng adapter SFT.")
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    case_bytes = CASES.read_bytes()
    suite = json.loads(case_bytes)
    run, checkpoint = check_checkpoint(args.sft_run)
    adapter, dpo = _dpo_checkpoint(args.dpo_run, checkpoint) if args.dpo_run else (None, None)
    models = (*MODELS, DPO_MODEL) if dpo is not None else MODELS
    proof = {"scope": "illustrative_base_vs_sft_vs_dpo" if dpo is not None else SCOPE,
             "case_version": suite["version"], "cases_sha256": sft._sha256_file(CASES),
             "script_sha256": sft._sha256_file(Path(__file__)), "checkpoint": checkpoint, "decoding": DECODE,
             "used_user_test": False, "human_ratings": 0, "used_dpo": dpo is not None, "models": models}
    if dpo is not None:
        proof["dpo_checkpoint"] = dpo
    cases = suite["cases"]
    if args.check_only:
        print(json.dumps({"check": "d5-demo-input-valid", "cases": len(cases), **proof}, ensure_ascii=False))
        return
    if args.output.exists():
        raise FileExistsError(f"Không ghi đè kết quả: {args.output}. Chọn OUTPUT mới.")
    records, runtime = generate_records(cases, args.sft_run, run, adapter)
    summary = {**proof, "runtime": runtime, "counts": summarize(records, models)}
    def publish(directory):
        (directory / "cases.json").write_bytes(case_bytes)
        (directory / "predictions.jsonl").write_bytes(b"".join(map(sft._stable_json, records)))
        sft._atomic_json(directory / "summary.json", summary)
    sft._atomic_directory(args.output, publish)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
