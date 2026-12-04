"""Thí nghiệm DPO với hai đáp án SFT và nhãn so điểm theo đáp án tham chiếu."""
from __future__ import annotations

import argparse
from collections import Counter
import gc
import hashlib
import json
from itertools import pairwise
from pathlib import Path
import re
import sys
from unicodedata import normalize

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import generate_d4_pairs as generation
from scripts import train_d3_sft as sft
from src import d4_dpo
from src.d3_data import load_release
from src.d4_rolling import content_sha, load_rolling


STATUS = "synthetic_reference_scored"
JUDGE = "reference_token_f1_quantity_penalty"
SCORING = {"unigram_weight": 0.6, "unsupported_quantity_penalty": 0.25, "min_alignment": 0.20, "min_gap": 0.05}
FIELDS = ("qa_id", "split", "procedure_family_id", "question_text", "answer_text", "citation_rendering")
_CITATION = re.compile(r"\[\d+\]|https?://\S+")
_TOKEN = re.compile(r"[^\W_]+")
_QUANTITY = re.compile(r"(?<!\w)(\d+(?:[.,]\d+)*)\s*(ngày làm việc|ngày|giờ|phút|tuần|tháng|năm|đồng|%)(?!\w)")


def _number_key(value):
    parts = re.split(r"[.,]", value)
    if len(parts) > 1 and parts[0].lstrip("0") and all(len(part) == 3 for part in parts[1:]):
        return "".join(parts).lstrip("0")
    head, dot, tail = value.replace(",", ".").partition(".")
    return f"{head.lstrip('0') or '0'}{dot}{tail}"


def _features(text):
    quantities = set()

    def record(match):
        key = f"{_number_key(match[1])} {match[2]}"
        quantities.add(key)
        return key

    text = _CITATION.sub(" ", normalize("NFC", text).casefold())
    tokens = _TOKEN.findall(_QUANTITY.sub(record, text))
    return Counter(tokens), Counter(pairwise(tokens)), quantities


def _f1(left, right):
    size = left.total() + right.total()
    return 2 * sum(min(count, right[key]) for key, count in left.items()) / size if size else 0.0


def _score(reference, answer):
    unigrams, bigrams, quantities = _features(answer)
    weight = SCORING["unigram_weight"]
    alignment = weight * _f1(unigrams, reference[0]) + (1 - weight) * _f1(bigrams, reference[1])
    unsupported = sorted(quantities - reference[2])
    return {"alignment": alignment, "unsupported_quantities": unsupported,
            "score": alignment - (SCORING["unsupported_quantity_penalty"] if unsupported else 0)}


def select_references(rolling, candidates):
    by_id = {r["qa_id"]: r for r in candidates}
    rows = []
    for item in rolling:
        row = by_id.get(item["qa_id"])
        if row is None or item["d2_content_sha256"] != content_sha(row):
            raise ValueError(f"Sai phiên bản đáp án tham chiếu {item['qa_id']}")
        if any(row[k] != item[k] for k in ("question_text", "record_version", "split",
                                            "procedure_family_id", "citation_rendering", "citation_span_ids")):
            raise ValueError("Câu hỏi và nguồn trong gói rolling khác bản đã rà.")
        rows.append(row)
    return rows


def json_lines(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def validate_prompts(rows):
    seen_ids, seen_questions, families = set(), set(), {}
    for row in rows:
        if set(row) != set(FIELDS) or any(not isinstance(v, str) or not v.strip() for v in row.values()):
            raise ValueError("Sai schema câu hỏi thí nghiệm.")
        split, family = row["split"], row["procedure_family_id"]
        question = generation.text_key(row["question_text"])
        if (split not in {"train", "validation"} or row["qa_id"] in seen_ids or question in seen_questions
                or families.setdefault(family, split) != split):
            raise ValueError("Câu trùng hoặc họ thủ tục lẫn split.")
        seen_ids.add(row["qa_id"])
        seen_questions.add(question)
    counts = Counter(r["split"] for r in rows)
    if set(counts) != {"train", "validation"}:
        raise ValueError("Cần có cả train và validation.")
    return dict(counts)


def prepare(args):
    rolling, splits = load_rolling(args.rolling)
    if sft._sha256_file(args.pilot_release / "manifest.json") != generation.PILOT_SHA:
        raise ValueError("Sai pilot release-01.")
    _, pilot = load_release(args.pilot_release)
    generation.rolling_groups(splits["train"], pilot, len(splits["train"]), 1)
    train = select_references(splits["train"], json_lines(args.candidate / "qa.jsonl"))
    rows = [{k: row[k] for k in FIELDS} for row in [*train, *pilot["validation"]]]
    counts = validate_prompts(rows)

    def write(directory):
        path = directory / "prompts.jsonl"
        path.write_bytes(b"".join(sft._stable_json(row) for row in rows))
        sft._atomic_json(directory / "manifest.json", {
            "status": "synthetic_input", "counts": counts, "data_version": rolling["dataset_version"],
            "rolling_sha256": sft._sha256_file(args.rolling / "manifest.json"),
            "pilot_sha256": generation.PILOT_SHA, "prompts_sha256": sft._sha256_file(path),
        })
    sft._atomic_directory(args.output, write)
    print(counts, sft._sha256_file(args.output / "manifest.json"))


def label(row, candidates):
    a, b = candidates
    scores = []
    winner = None
    if any(not c["text"].strip() for c in candidates):
        reason = "empty"
    elif any(c["hit_max_new_tokens"] for c in candidates):
        reason = "truncated"
    elif generation.text_key(a["text"]) == generation.text_key(b["text"]):
        reason = "duplicate"
    else:
        reference = _features(row["answer_text"])
        scores = [_score(reference, candidate["text"]) for candidate in candidates]
        gap = scores[0]["score"] - scores[1]["score"]
        best = int(gap < 0)
        if abs(gap) < SCORING["min_gap"]:
            reason = "score_tie"
        elif scores[best]["alignment"] < SCORING["min_alignment"]:
            reason = "low_reference_alignment"
        else:
            winner, reason = best, "accepted"
    return {"qa_id": row["qa_id"], "split": row["split"], "label_source": STATUS,
            "candidates": candidates, "scores": scores, "winner": winner, "reason": reason}


def _previous_candidates(path, rows, checkpoint, config, seed, manifest_sha256):
    experiment = json.loads((path / "experiment.json").read_bytes())
    expected = {"status": "synthetic_model_judged", "seed": seed, "manifest_sha256": manifest_sha256,
                "checkpoint": checkpoint, "generation_config": config}
    if any(experiment.get(key) != value for key, value in expected.items()):
        raise ValueError("Output v2 không khớp release, seed, checkpoint hoặc tham số sinh.")
    batches = []
    for index, row in enumerate(rows):
        result = json.loads((path / "decisions" / f"{index:04d}" / "decision.json").read_bytes())
        candidates = result["candidates"]
        if (result["qa_id"] != row["qa_id"] or result["split"] != row["split"] or len(candidates) != 2
                or any(item["seed"] != seed + 2 * index + offset
                       or item["text_sha256"] != hashlib.sha256(item["text"].encode()).hexdigest()
                       or type(item["hit_max_new_tokens"]) is not bool
                       for offset, item in enumerate(candidates))):
            raise ValueError(f"Đáp án v2 ở dòng {index + 1} sai mã câu, split, seed hoặc fingerprint.")
        batches.append(candidates)
    return batches


def collect(args, rows, run, checkpoint, config, previous=None):
    identity = {"status": STATUS, "human_ratings": 0, "manifest_sha256": args.manifest_sha256,
                "checkpoint": checkpoint, "generation_config": config, "seed": args.seed,
                "candidate_input_sha256": hashlib.sha256(sft._stable_json(previous)).hexdigest() if previous is not None else None,
                "source": {p.name: sft._sha256_file(p) for p in (Path(__file__), Path(generation.__file__))}}
    identity_file = args.output / "experiment.json"
    if args.output.exists():
        if not identity_file.exists() or json.loads(identity_file.read_bytes()) != identity:
            raise ValueError("Output khác cấu hình hoặc dữ liệu. Chọn thư mục mới.")
    else:
        sft._atomic_directory(args.output, lambda d: sft._atomic_json(d / "experiment.json", identity))
    sample = None
    splits = {"train": [], "validation": []}
    counts = {key: Counter() for key in splits}
    for index, row in enumerate(rows):
        output = args.output / "decisions" / f"{index:04d}"
        if not output.exists():
            if previous is not None:
                candidates = previous[index]
            else:
                if sample is None:
                    model, tokenizer = generation.load_sampling_model(args.sft_run, run)
                    sample = generation.make_sampler(model, tokenizer, run, config)
                seeds = [args.seed + 2 * index + offset for offset in (0, 1)]
                candidates = sample(row["question_text"], seeds)
            result = label(row, candidates)
            sft._atomic_directory(output, lambda d: sft._atomic_json(d / "decision.json", result))
        result = json.loads((output / "decision.json").read_bytes())
        if result["qa_id"] != row["qa_id"] or result["split"] != row["split"] or result["label_source"] != STATUS:
            raise ValueError("Quyết định đã lưu khác câu đầu vào.")
        counts[row["split"]][result["reason"]] += 1
        if result["winner"] is not None:
            w = result["winner"]
            splits[row["split"]].append({"pair_id": row["qa_id"], "prompt_text": row["question_text"],
                "chosen": result["candidates"][w]["text"], "rejected": result["candidates"][1-w]["text"],
                "label_source": STATUS})
        print(f"{index + 1}/{len(rows)} {row['split']} {result['reason']}", flush=True)
    return splits, counts


def _load_prompts(args, pilot_rows):
    if args.pilot_only:
        rows = [{key: row[key] for key in FIELDS} for split in ("train", "validation") for row in pilot_rows[split]]
        return rows, validate_prompts(rows), "sft_pilot_prompts"

    manifest = json.loads((args.release / "manifest.json").read_bytes())
    if (sft._sha256_file(args.release / "manifest.json") != args.manifest_sha256
            or manifest["status"] != "synthetic_input" or manifest["pilot_sha256"] != generation.PILOT_SHA
            or sft._sha256_file(args.release / "prompts.jsonl") != manifest["prompts_sha256"]):
        raise ValueError("Gói câu hỏi khác manifest đã chọn.")
    rows = json_lines(args.release / "prompts.jsonl")
    counts = validate_prompts(rows)
    if counts != manifest["counts"]:
        raise ValueError("Sai số lượng câu trong manifest.")
    expected_val = [{k: row[k] for k in FIELDS} for row in pilot_rows["validation"]]
    if [r for r in rows if r["split"] == "validation"] != expected_val:
        raise ValueError("Validation khác pilot đã ghim.")
    return rows, counts, "rolling_train_and_sft_pilot_validation"


def run_experiment(args):
    pilot, pilot_rows = generation.release_inputs(args.pilot_release, generation.PILOT_SHA)
    rows, prompt_counts, scope = _load_prompts(args, pilot_rows)
    run, checkpoint = generation.checkpoint_info(args.sft_run, generation.PILOT_SHA, pilot, pilot)
    if run["config"]["seed"] != args.seed:
        raise ValueError("Seed phải khớp checkpoint SFT pilot.")
    config = {"temperature": 0.7, "top_p": 0.9, "max_new_tokens_per_candidate": 384}
    previous = (_previous_candidates(args.candidate_run, rows, checkpoint, config, args.seed, args.manifest_sha256)
                if args.candidate_run else None)
    if args.check_only:
        print(json.dumps({"check": "synthetic-input-valid", "scope": scope, "prompts": prompt_counts,
                          "sft_selected_epoch": checkpoint["selected_epoch"],
                          "judge": JUDGE, "max_new_tokens_per_candidate": config["max_new_tokens_per_candidate"],
                          "reused_candidate_pairs": len(previous) if previous is not None else 0,
                          "sft_lora_rank": run["config"]["lora_rank"]}))
        return
    splits, counts = collect(args, rows, run, checkpoint, config, previous)
    dpo_input_ready = all(splits.values())
    summary = {
        "label_source": STATUS, "human_ratings": 0, "scope": scope,
        "counts": {split: {"attempted": n, "accepted": counts[split]["accepted"], **counts[split]}
                   for split, n in prompt_counts.items()},
        "judge": JUDGE, "scoring": SCORING, "generation_config": config, "seed": args.seed,
        "candidate_source": "reused_v2" if previous is not None else "sft_generated",
        "dpo_input_ready": dpo_input_ready,
    }
    sft._atomic_json(args.output / "label-summary.json", summary)
    if not dpo_input_ready:
        print("Một split không có cặp được chọn. Đã lưu quyết định và thống kê; dừng trước DPO.", flush=True)
        return
    pair_digest = hashlib.sha256(sft._stable_json(splits)).hexdigest()
    pair_dir = args.output / "synthetic-pairs"
    pair_manifest = {"status": STATUS, "release_manifest_sha256": generation.PILOT_SHA, "synthetic_experiment": summary,
                     "pairs_sha256": pair_digest, "input_sha256": args.manifest_sha256}
    def write_pairs(directory):
        sft._atomic_json(directory / "manifest.json", pair_manifest)
        for split, items in splits.items():
            (directory / f"{split}.jsonl").write_bytes(b"".join(map(sft._stable_json, items)))
    if not pair_dir.exists():
        sft._atomic_directory(pair_dir, write_pairs)
    elif (json.loads((pair_dir / "manifest.json").read_bytes()) != pair_manifest
          or any(json_lines(pair_dir / f"{k}.jsonl") != v for k, v in splits.items())):
        raise ValueError("Cặp đã xuất khác các quyết định hiện tại.")
    import torch
    gc.collect()
    torch.cuda.empty_cache()
    identity = {"adapter": args.sft_run / "best_adapter", "adapter_weights_sha256": checkpoint["best_adapter_weights_sha256"],
                "adapter_config_sha256": checkpoint["adapter_config_sha256"], "selected_epoch": checkpoint["selected_epoch"],
                "chat_template_sha256": checkpoint["tokenizer_chat_template_sha256"]}
    training = argparse.Namespace(release=pair_dir, sft_run=args.sft_run, output=args.output / "synthetic-dpo",
        seed=args.seed, epochs=2, beta=0.1, lr=1e-5, max_length=1024, batch_size=1, stop_after_epoch=None, resume=args.resume)
    d4_dpo.train_pairs(training, pair_manifest, splits, identity)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare")
    for key in ("rolling", "candidate", "pilot-release", "output"):
        prep.add_argument("--" + key, type=Path, required=True)
    run = sub.add_parser("run")
    inputs = run.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--pilot-only", action="store_true", help="Chỉ dùng 18 train + 6 validation từ release-01.")
    inputs.add_argument("--release", type=Path, help="Gói synthetic_input từ lô cuốn chiếu.")
    for key in ("pilot-release", "sft-run", "output"):
        run.add_argument("--" + key, type=Path, required=True)
    run.add_argument("--manifest-sha256")
    run.add_argument("--seed", type=int, default=41)
    run.add_argument("--resume", type=Path)
    run.add_argument("--candidate-run", type=Path, help="Tùy chọn: output v2 để chấm lại hai đáp án SFT mỗi câu.")
    run.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    if args.command == "run":
        if args.pilot_only:
            if args.manifest_sha256 is not None:
                parser.error("--pilot-only dùng hash release-01 đã ghim; không nhận --manifest-sha256.")
            args.manifest_sha256 = generation.PILOT_SHA
        elif not args.manifest_sha256:
            parser.error("--release cần --manifest-sha256 đã được nhóm cho phép.")
    (prepare if args.command == "prepare" else run_experiment)(args)


if __name__ == "__main__":
    main()
