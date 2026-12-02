"""Lock independently completed D.4 preference sheets, measure agreement, and release only audited DPO pairs.

This CPU-only tool never creates ratings, adjudications, or DPO examples from calibration.
All inputs and its lock output are private operational artifacts; only the final trainer
release is suitable for a trainer directory.
"""
from __future__ import annotations

import argparse
import csv
import io
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unicodedata
from typing import Any
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.d3_data import ReleaseLoadError, load_release

PILOT_RELEASE_SHA = "73771db3ea89245114009d7bc0488966f83382606db16c2573545480ff97af74"
PAIR_VERSION = "d4-main-v1"
RUBRIC_VERSION = "dpo-preference-rubric-v1"
SHEET_FIELDS = (
    "pair_code", "pair_version", "rubric_version", "prompt_text", "source_locator",
    "answer_A", "answer_B", "rater_id", "label_raw", "reason_codes", "reason_text",
    "blocking_issue", "attestation", "started_at", "submitted_at",
)
LOCK_VERSION = 1
ATTESTATION = "Tôi chưa xem nhãn/lý do của rater khác cho cặp này."
RAW_LABELS = frozenset(("A", "B", "tie", "invalid"))
NORMALIZED = frozenset(("candidate_0", "candidate_1", "tie", "invalid"))
BLOCKING = frozenset(("none", "source", "privacy", "generation", "display", "provenance", "other"))
REASON_CODES = frozenset((
    "supported_claims", "unsupported_claim", "missing_required_condition", "wrong_locality_or_version",
    "citation_mismatch", "citation_missing", "appropriate_refusal", "incorrect_refusal", "scope_violation",
    "privacy_risk", "duplicate_candidates", "generation_truncation", "source_unavailable", "display_error",
    "equivalent_substance",
))
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
ROLE_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{1,63}\Z")


def fail(message: str) -> None:
    raise ValueError(message)


def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_json(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def normalize_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).split())


def sheet_text(value: str) -> str:
    """Render a generated main-batch field safely for spreadsheet display.

    The apostrophe is deliberately part of the supplied sheet value and therefore is
    checked at lock time. Calibration keeps the historical notebook's raw rendering.
    """
    if not isinstance(value, str):
        fail("sheet_text chỉ nhận văn bản")
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value


def require_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        fail(f"{label} phải là văn bản không rỗng")
    return value


def require_sha(value: Any, label: str) -> str:
    if not isinstance(value, str) or SHA256.fullmatch(value) is None:
        fail(f"{label} phải là SHA-256 hex")
    return value


def require_uuid(value: Any, label: str) -> str:
    require_text(value, label)
    try:
        parsed = UUID(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{label} phải là UUID") from error
    if str(parsed) != value:
        fail(f"{label} phải là UUID canonical")
    return value


def parse_time(value: Any, label: str) -> datetime:
    text = require_text(value, label)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"{label} phải là ISO-8601") from error
    if parsed.tzinfo is None:
        fail(f"{label} phải có timezone")
    return parsed


def read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        document = json.loads(path.read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Không đọc được {label}: {error}") from error
    if not isinstance(document, dict):
        fail(f"{label} phải là JSON object")
    return document


def _candidate(value: Any, label: str) -> dict[str, Any]:
    required = {"candidate_id", "text", "text_sha256", "seed", "generated_tokens", "ended_with_eos", "hit_max_new_tokens"}
    if not isinstance(value, dict) or set(value) != required:
        fail(f"{label} sai schema candidate notebook 10")
    require_uuid(value["candidate_id"], f"{label}/candidate_id")
    text = value["text"]
    if not isinstance(text, str):
        fail(f"{label}/text phải là văn bản, có thể rỗng để rater đánh invalid")
    if sha_bytes(text.encode("utf-8")) != require_sha(value["text_sha256"], f"{label}/text_sha256"):
        fail(f"{label}/text_sha256 không khớp text")
    if type(value["seed"]) is not int or value["seed"] < 0:
        fail(f"{label}/seed không hợp lệ")
    if type(value["generated_tokens"]) is not int or value["generated_tokens"] < 0:
        fail(f"{label}/generated_tokens không hợp lệ")
    if type(value["ended_with_eos"]) is not bool or type(value["hit_max_new_tokens"]) is not bool:
        fail(f"{label} thiếu cờ termination")
    return value


def _map(value: Any, label: str) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != {"A", "B"} or set(value.values()) != {"candidate_0", "candidate_1"}:
        fail(f"{label} phải là ánh xạ A/B đầy đủ")
    return value

def _read_calibration_provenance(provenance: dict[str, Any], d2_release: Path) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """Accept notebook 10 calibration only to produce agreement, never a DPO release."""
    root_fields = {
        "format_version", "generated_at_utc", "calibration_only", "not_sft", "not_dpo", "purpose", "release",
        "checkpoint", "generation_config", "display_randomization", "sheets", "pairs",
    }
    if set(provenance) != root_fields or provenance["format_version"] != 1 or provenance["calibration_only"] is not True:
        fail("calibration provenance không đúng schema notebook 10")
    if provenance["not_sft"] is not True or provenance["not_dpo"] is not True:
        fail("calibration phải có not_sft/not_dpo=true")
    parse_time(provenance["generated_at_utc"], "calibration/generated_at_utc")
    release = provenance["release"]
    release_fields = {"manifest_sha256", "dataset_version", "allowed_files", "selected_split", "excluded"}
    if not isinstance(release, dict) or set(release) != release_fields:
        fail("calibration/release sai schema notebook 10")
    if require_sha(release["manifest_sha256"], "calibration/release/manifest_sha256") != sha_file(d2_release / "manifest.json"):
        fail("calibration không trỏ đúng D.2 release")
    if release["manifest_sha256"] != PILOT_RELEASE_SHA:
        fail("calibration phải giữ hash release-01 pilot đã khóa")
    try:
        d2_manifest, d2_splits = load_release(d2_release)
    except ReleaseLoadError as error:
        raise ValueError(f"calibration D.2 không qua load_release: {error}") from error
    if d2_manifest.get("status") != "pilot_sft_ready" or release["dataset_version"] != d2_manifest.get("dataset_version"):
        fail("calibration phải dùng D.2 pilot_sft_ready đúng dataset_version")
    released_qa = {row["qa_id"]: row for rows in d2_splits.values() for row in rows}
    if sorted(release["allowed_files"]) != ["manifest.json", "train.jsonl", "validation.jsonl"] or release["selected_split"] != "train":
        fail("calibration phải giữ release selection notebook 10")
    checkpoint_fields = {"run_manifest_sha256", "best_adapter_weights_sha256", "selected_epoch", "model", "tokenizer_chat_template_sha256", "d3_data_sha256"}
    checkpoint = provenance["checkpoint"]
    if not isinstance(checkpoint, dict) or set(checkpoint) != checkpoint_fields:
        fail("calibration/checkpoint sai schema notebook 10")
    for field in ("run_manifest_sha256", "best_adapter_weights_sha256", "tokenizer_chat_template_sha256", "d3_data_sha256"):
        require_sha(checkpoint[field], f"calibration/checkpoint/{field}")
    generation = provenance["generation_config"]
    if not isinstance(generation, dict) or generation.get("draws_per_prompt") != 2 or generation.get("do_sample") is not True or generation.get("num_beams") != 1:
        fail("calibration/generation_config không đúng hai candidates notebook 10")
    randomization = provenance["display_randomization"]
    if not isinstance(randomization, dict) or randomization.get("balanced_per_sheet") is not True or randomization.get("sheet_identities_are_not_recorded") is not True:
        fail("calibration/display_randomization không hợp lệ")
    sheets = provenance["sheets"]
    if not isinstance(sheets, dict) or set(sheets) != {"phieu-01.csv", "phieu-02.csv"}:
        fail("calibration/sheets không đúng hai phiếu notebook 10")
    for name, sheet in sheets.items():
        if not isinstance(sheet, dict) or set(sheet) != {"sha256", "contains_seeds_or_identity"}:
            fail(f"calibration/sheets/{name} sai schema")
        require_sha(sheet["sha256"], f"calibration/sheets/{name}/sha256")
        if sheet["contains_seeds_or_identity"] is not False:
            fail(f"calibration/sheets/{name} lộ identity/seed")
    pairs = provenance["pairs"]
    fields = {"pair_id", "pair_code", "pair_version", "split", "status", "not_counted_toward_dpo_500", "qa_id", "qa_record_version", "procedure_family_id", "prompt_text", "source_locator", "candidate_0", "candidate_1", "display_maps"}
    if not isinstance(pairs, list) or not pairs:
        fail("calibration/pairs rỗng")
    seen_pairs, seen_codes, seen_qa, seen_candidates = set(), set(), set(), set()
    for number, pair in enumerate(pairs, 1):
        label = f"calibration/pairs[{number}]"
        if not isinstance(pair, dict) or set(pair) != fields:
            fail(f"{label} sai schema notebook 10")
        for value, seen, name in ((require_uuid(pair["pair_id"], f"{label}/pair_id"), seen_pairs, "pair_id"),
                                  (require_text(pair["pair_code"], f"{label}/pair_code"), seen_codes, "pair_code"),
                                  (require_uuid(pair["qa_id"], f"{label}/qa_id"), seen_qa, "qa_id")):
            if value in seen:
                fail(f"calibration {name} trùng")
            seen.add(value)
        if pair["status"] != "pending" or pair["split"] != "train" or pair["not_counted_toward_dpo_500"] is not True:
            fail(f"{label} không phải calibration pending ngoài quota")
        require_text(pair["procedure_family_id"], f"{label}/procedure_family_id")
        require_text(pair["prompt_text"], f"{label}/prompt_text")
        require_text(pair["source_locator"], f"{label}/source_locator")
        qa = released_qa.get(pair["qa_id"])
        if qa is None or any((
            qa["split"] != pair["split"], qa["record_version"] != pair["qa_record_version"],
            qa["procedure_family_id"] != pair["procedure_family_id"], qa["question_text"] != pair["prompt_text"],
            qa["citation_rendering"] != pair["source_locator"],
        )):
            fail(f"{label} không khớp QA release-01 pilot")
        for candidate_name in ("candidate_0", "candidate_1"):
            candidate = _candidate(pair[candidate_name], f"{label}/{candidate_name}")
            if candidate["candidate_id"] in seen_candidates:
                fail("calibration candidate_id trùng")
            seen_candidates.add(candidate["candidate_id"])
        if not isinstance(pair["display_maps"], list) or len(pair["display_maps"]) != 2:
            fail(f"{label}/display_maps không đủ hai rater")
        _map(pair["display_maps"][0], f"{label}/display_maps[0]")
        _map(pair["display_maps"][1], f"{label}/display_maps[1]")
    for sheet_index in range(2):
        if sum(pair["display_maps"][sheet_index]["A"] == "candidate_0" for pair in pairs) != len(pairs) // 2:
            fail("calibration display_maps không cân bằng")
    return provenance, pairs, True


def _read_rolling_provenance(provenance: dict[str, Any], d2_release: Path) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """Validate the review-only D.4 batch against its deliberately minimal D.2 input."""
    from src.d4_rolling import load_rolling

    try:
        d2_manifest, d2_splits = load_rolling(d2_release)
    except (OSError, ValueError) as error:
        raise ValueError(f"D.2 rolling release không qua load_rolling: {error}") from error
    required = {
        "format_version", "generated_at_utc", "calibration_only", "not_sft", "not_dpo", "purpose", "rubric_version",
        "release", "checkpoint", "generation_config", "generator_sha256", "display_randomization", "sheets", "pairs",
        "rolling_review_only",
    }
    if set(provenance) != required or provenance["rolling_review_only"] is not True:
        fail("rolling provenance không đúng schema review-only")
    if provenance["format_version"] != 1 or provenance["calibration_only"] is not False or provenance["not_sft"] is not True or provenance["not_dpo"] is not False:
        fail("rolling provenance không đúng trạng thái D.4")
    parse_time(provenance["generated_at_utc"], "rolling/generated_at_utc")
    if provenance["rubric_version"] != RUBRIC_VERSION:
        fail("rolling provenance không đúng rubric")
    release = provenance["release"]
    release_fields = {"manifest_sha256", "dataset_version", "selected_split", "excluded", "excluded_pilot_train_manifest_sha256"}
    if not isinstance(release, dict) or set(release) != release_fields:
        fail("rolling/release sai schema")
    if require_sha(release["manifest_sha256"], "rolling/release/manifest_sha256") != sha_file(d2_release / "manifest.json"):
        fail("rolling provenance không trỏ đúng D.2 rolling")
    if (release["dataset_version"] != d2_manifest.get("dataset_version") or release["selected_split"] != "train"
            or release["excluded"] != ["holdout", "USER_TEST", "calibration"]
            or release["excluded_pilot_train_manifest_sha256"] != PILOT_RELEASE_SHA):
        fail("rolling provenance phải chọn đúng D.2 rolling train")
    checkpoint = provenance["checkpoint"]
    checkpoint_fields = {
        "run_manifest_sha256", "best_adapter_weights_sha256", "adapter_config_sha256", "selected_epoch", "model",
        "sft_release_manifest_sha256", "tokenizer_chat_template_sha256", "d3_data_sha256",
    }
    if not isinstance(checkpoint, dict) or set(checkpoint) != checkpoint_fields:
        fail("rolling/checkpoint sai schema")
    for field in ("run_manifest_sha256", "best_adapter_weights_sha256", "adapter_config_sha256",
                  "sft_release_manifest_sha256", "tokenizer_chat_template_sha256", "d3_data_sha256"):
        require_sha(checkpoint[field], f"rolling/checkpoint/{field}")
    if type(checkpoint["selected_epoch"]) is not int or checkpoint["selected_epoch"] < 1 or not isinstance(checkpoint["model"], dict):
        fail("rolling/checkpoint thiếu epoch/model hợp lệ")
    generation = provenance["generation_config"]
    if not isinstance(generation, dict) or set(generation) != {
        "draws_per_prompt", "do_sample", "temperature", "top_p", "max_new_tokens_per_candidate", "num_beams", "seed",
    } or generation["draws_per_prompt"] != 2 or generation["do_sample"] is not True or generation["num_beams"] != 1 or type(generation["seed"]) is not int:
        fail("rolling/generation_config không đúng hai sampled candidates")
    randomization = provenance["display_randomization"]
    if not isinstance(randomization, dict) or set(randomization) != {"permutation_seed", "balanced_per_sheet", "sheet_identities_are_not_recorded"}:
        fail("rolling/display_randomization sai schema")
    if type(randomization["permutation_seed"]) is not int or randomization["balanced_per_sheet"] is not True or randomization["sheet_identities_are_not_recorded"] is not True:
        fail("rolling/display_randomization không hợp lệ")
    sheets = provenance["sheets"]
    if not isinstance(sheets, dict) or set(sheets) != {"phieu-01.csv", "phieu-02.csv"}:
        fail("rolling/sheets phải đúng hai phiếu")
    for name, entry in sheets.items():
        if not isinstance(entry, dict) or set(entry) != {"sha256", "contains_seeds_or_identity"}:
            fail(f"rolling/sheets/{name} sai schema")
        require_sha(entry["sha256"], f"rolling/sheets/{name}/sha256")
        if entry["contains_seeds_or_identity"] is not False:
            fail(f"rolling/sheets/{name} không hợp lệ")
    released_qa = {row["qa_id"]: row for row in d2_splits["train"]}
    fields = {
        "pair_id", "pair_code", "pair_version", "split", "status", "not_counted_toward_dpo_500", "qa_id",
        "qa_record_version", "procedure_family_id", "prompt_text", "source_locator", "source_span_ids",
        "candidate_0", "candidate_1", "display_maps", "d2_content_sha256",
    }
    pairs = provenance["pairs"]
    if not isinstance(pairs, list) or not pairs:
        fail("rolling/pairs phải là danh sách không rỗng")
    ids, codes, qa_ids, candidates, prompts = set(), set(), set(), set(), set()
    for number, pair in enumerate(pairs, 1):
        label = f"rolling/pairs[{number}]"
        if not isinstance(pair, dict) or set(pair) != fields:
            fail(f"{label} sai schema")
        pair_id, code, qa_id = require_uuid(pair["pair_id"], f"{label}/pair_id"), require_text(pair["pair_code"], f"{label}/pair_code"), require_uuid(pair["qa_id"], f"{label}/qa_id")
        if pair_id in ids or code in codes or qa_id in qa_ids:
            fail("rolling pair_id/pair_code/qa_id trùng")
        ids.add(pair_id); codes.add(code); qa_ids.add(qa_id)
        if pair["pair_version"] != PAIR_VERSION or pair["status"] != "pending" or pair["split"] != "train" or pair["not_counted_toward_dpo_500"] is not False:
            fail(f"{label} không phải rolling pair đủ điều kiện review")
        prompt = require_text(pair["prompt_text"], f"{label}/prompt_text")
        signature = normalize_text(prompt).casefold()
        if signature in prompts:
            fail("rolling prompt trùng/near-identical")
        prompts.add(signature)
        if not isinstance(pair["source_span_ids"], list) or not pair["source_span_ids"] or len(pair["source_span_ids"]) != len(set(pair["source_span_ids"])):
            fail(f"{label}/source_span_ids không hợp lệ")
        qa = released_qa.get(qa_id)
        if qa is None or any((
            qa["record_version"] != pair["qa_record_version"], qa["procedure_family_id"] != pair["procedure_family_id"],
            qa["question_text"] != prompt, qa["citation_rendering"] != pair["source_locator"],
            qa["citation_span_ids"] != pair["source_span_ids"], qa["d2_content_sha256"] != require_sha(pair["d2_content_sha256"], f"{label}/d2_content_sha256"),
        )):
            fail(f"{label} không khớp QA D.2 rolling đã khóa")
        for name in ("candidate_0", "candidate_1"):
            candidate = _candidate(pair[name], f"{label}/{name}")
            if candidate["candidate_id"] in candidates:
                fail("rolling candidate_id trùng")
            candidates.add(candidate["candidate_id"])
        if not isinstance(pair["display_maps"], list) or len(pair["display_maps"]) != 2:
            fail(f"{label}/display_maps phải có đúng hai map")
        _map(pair["display_maps"][0], f"{label}/display_maps[0]")
        _map(pair["display_maps"][1], f"{label}/display_maps[1]")
    for sheet_index in range(2):
        if sum(pair["display_maps"][sheet_index]["A"] == "candidate_0" for pair in pairs) != len(pairs) // 2:
            fail("rolling display_maps không cân bằng A/B")
    return provenance, pairs, False


def _read_provenance(path: Path, d2_release: Path) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    provenance = read_json(path, "provenance")
    if provenance.get("rolling_review_only") is True:
        return _read_rolling_provenance(provenance, d2_release)
    if provenance.get("calibration_only") is True:
        return _read_calibration_provenance(provenance, d2_release)
    try:
        d2_manifest, d2_splits = load_release(d2_release)
    except ReleaseLoadError as error:
        raise ValueError(f"D.2 release không qua load_release: {error}") from error
    if d2_manifest.get("status") != "main_sft_ready":
        fail("D.4 main chỉ nhận D.2 main_sft_ready")
    released_qa = {row["qa_id"]: row for rows in d2_splits.values() for row in rows}
    required = {
        "format_version", "generated_at_utc", "calibration_only", "not_sft", "not_dpo", "purpose", "rubric_version",
        "release", "checkpoint", "generation_config", "generator_sha256", "display_randomization", "sheets", "pairs",
    }
    if set(provenance) != required:
        fail("provenance không đúng root schema notebook 10")
    if provenance["format_version"] != 1 or type(provenance["calibration_only"]) is not bool:
        fail("format_version/calibration_only provenance không hợp lệ")
    parse_time(provenance["generated_at_utc"], "provenance/generated_at_utc")
    if provenance["not_sft"] is not True or type(provenance["not_dpo"]) is not bool:
        fail("provenance phải đánh dấu not_sft và not_dpo boolean")
    require_text(provenance["purpose"], "provenance/purpose")
    release = provenance["release"]
    expected_release_fields = {
        "manifest_sha256", "dataset_version", "selected_split", "excluded", "excluded_pilot_train_manifest_sha256",
    }
    if not isinstance(release, dict) or set(release) != expected_release_fields:
        fail("provenance/release sai schema main D.4")
    if require_sha(release["manifest_sha256"], "provenance/release/manifest_sha256") != sha_file(d2_release / "manifest.json"):
        fail("provenance không trỏ đúng D.2 release được cung cấp")
    if {item.name for item in d2_release.iterdir()} != {"manifest.json", "train.jsonl", "validation.jsonl"}:
        fail("--d2-release phải là D.2 release tối giản đúng ba file")
    d2_manifest = read_json(d2_release / "manifest.json", "D.2 manifest")
    if release["dataset_version"] != d2_manifest.get("dataset_version"):
        fail("provenance/release/dataset_version không khớp D.2 manifest")
    require_sha(release["excluded_pilot_train_manifest_sha256"], "provenance/release/excluded_pilot_train_manifest_sha256")
    checkpoint = provenance["checkpoint"]
    checkpoint_fields = {
        "run_manifest_sha256", "best_adapter_weights_sha256", "adapter_config_sha256", "selected_epoch", "model",
        "sft_release_manifest_sha256", "tokenizer_chat_template_sha256", "d3_data_sha256",
    }
    if not isinstance(checkpoint, dict) or set(checkpoint) != checkpoint_fields:
        fail("provenance/checkpoint sai schema main D.4")
    for field in ("run_manifest_sha256", "best_adapter_weights_sha256", "adapter_config_sha256",
                  "sft_release_manifest_sha256", "tokenizer_chat_template_sha256", "d3_data_sha256"):
        require_sha(checkpoint[field], f"provenance/checkpoint/{field}")
    if type(checkpoint["selected_epoch"]) is not int or checkpoint["selected_epoch"] < 1 or not isinstance(checkpoint["model"], dict):
        fail("provenance/checkpoint thiếu epoch/model hợp lệ")
    generation = provenance["generation_config"]
    if not isinstance(generation, dict) or set(generation) != {
        "draws_per_prompt", "do_sample", "temperature", "top_p", "max_new_tokens_per_candidate", "num_beams", "seed",
    }:
        fail("provenance/generation_config sai schema main D.4")
    if generation["draws_per_prompt"] != 2 or generation["do_sample"] is not True or generation["num_beams"] != 1 or type(generation["seed"]) is not int:
        fail("provenance phải là đúng hai sampled candidates")
    randomization = provenance["display_randomization"]
    if not isinstance(randomization, dict) or set(randomization) != {"permutation_seed", "balanced_per_sheet", "sheet_identities_are_not_recorded"}:
        fail("provenance/display_randomization sai schema notebook 10")
    if type(randomization["permutation_seed"]) is not int or randomization["balanced_per_sheet"] is not True or randomization["sheet_identities_are_not_recorded"] is not True:
        fail("provenance/display_randomization không hợp lệ")
    sheets = provenance["sheets"]
    if not isinstance(sheets, dict) or set(sheets) != {"phieu-01.csv", "phieu-02.csv"}:
        fail("provenance/sheets phải đúng phieu-01.csv và phieu-02.csv")
    for name, entry in sheets.items():
        if not isinstance(entry, dict) or set(entry) != {"sha256", "contains_seeds_or_identity"}:
            fail(f"provenance/sheets/{name} sai schema")
        require_sha(entry["sha256"], f"provenance/sheets/{name}/sha256")
        if entry["contains_seeds_or_identity"] is not False:
            fail(f"provenance/sheets/{name} không được có seed/identity")
    pairs = provenance["pairs"]
    if not isinstance(pairs, list) or not pairs:
        fail("provenance/pairs phải là danh sách không rỗng")
    calibration = provenance["calibration_only"]
    if calibration:
        fail("Lô D.4 main phải calibration_only=false; notebook 10 dùng luồng agreement riêng")
    if (provenance["not_dpo"] is not False or "calibration" in provenance["purpose"].casefold()
            or provenance["rubric_version"] != RUBRIC_VERSION
            or release["selected_split"] != "train+validation"
            or release["excluded"] != ["holdout", "USER_TEST", "calibration"]):
        fail("main phải có D.4 provenance train+validation, excluded holdout/USER_TEST/calibration")
    require_sha(provenance["generator_sha256"], "provenance/generator_sha256")
    expected_pair_fields = {
        "pair_id", "pair_code", "pair_version", "split", "status", "not_counted_toward_dpo_500", "qa_id",
        "qa_record_version", "procedure_family_id", "prompt_text", "source_locator", "source_span_ids",
        "candidate_0", "candidate_1", "display_maps",
    }
    ids: set[str] = set()
    qa_ids: set[str] = set()
    candidate_ids: set[str] = set()
    prompts: set[str] = set()
    family_split: dict[str, str] = {}
    pair_codes: set[str] = set()
    for number, pair in enumerate(pairs, 1):
        label = f"pairs[{number}]"
        if not isinstance(pair, dict) or set(pair) != expected_pair_fields:
            fail(f"{label} sai schema pair main D.4")
        if (not isinstance(pair["source_span_ids"], list) or not pair["source_span_ids"]
                or not all(isinstance(item, str) and item for item in pair["source_span_ids"])
                or len(pair["source_span_ids"]) != len(set(pair["source_span_ids"]))):
            fail(f"{label}/source_span_ids không hợp lệ")
        pair_id = require_uuid(pair["pair_id"], f"{label}/pair_id")
        if pair_id in ids:
            fail("pair_id trùng trong provenance")
        ids.add(pair_id)
        code = require_text(pair["pair_code"], f"{label}/pair_code")
        if code in pair_codes:
            fail("pair_code trùng trong provenance")
        pair_codes.add(code)
        if pair["status"] != "pending":
            fail(f"{label}/status phải pending trước lock")
        require_uuid(pair["qa_id"], f"{label}/qa_id")
        if pair["qa_id"] in qa_ids:
            fail("qa_id xuất hiện nhiều hơn một pair")
        qa_ids.add(pair["qa_id"])
        require_text(pair["qa_record_version"], f"{label}/qa_record_version")
        family = require_text(pair["procedure_family_id"], f"{label}/procedure_family_id")
        prompt = require_text(pair["prompt_text"], f"{label}/prompt_text")
        signature = normalize_text(prompt).casefold()
        if signature in prompts:
            fail("prompt trùng/near-identical normalization trong batch")
        prompts.add(signature)
        if pair["split"] not in {"train", "validation"}:
            fail(f"{label}/split phải train hoặc validation")
        if family_split.setdefault(family, pair["split"]) != pair["split"]:
            fail("procedure_family_id bị rò giữa train và validation")
        require_text(pair["source_locator"], f"{label}/source_locator")
        qa = released_qa.get(pair["qa_id"])
        if qa is None or any((
            qa["split"] != pair["split"],
            qa["record_version"] != pair["qa_record_version"],
            qa["procedure_family_id"] != pair["procedure_family_id"],
            qa["question_text"] != pair["prompt_text"],
            qa["citation_rendering"] != pair["source_locator"],
            qa["citation_span_ids"] != pair["source_span_ids"],
        )):
            fail(f"{label} không khớp QA D.2 release đã khóa")
        c0, c1 = _candidate(pair["candidate_0"], f"{label}/candidate_0"), _candidate(pair["candidate_1"], f"{label}/candidate_1")
        for candidate in (c0, c1):
            if candidate["candidate_id"] in candidate_ids:
                fail("candidate_id trùng trong batch")
            candidate_ids.add(candidate["candidate_id"])
        maps = pair["display_maps"]
        if not isinstance(maps, list) or len(maps) != 2:
            fail(f"{label}/display_maps phải có đúng hai map")
        _map(maps[0], f"{label}/display_maps[0]")
        _map(maps[1], f"{label}/display_maps[1]")
        if pair["pair_version"] != PAIR_VERSION or pair["not_counted_toward_dpo_500"] is not False:
            fail(f"{label} không phải main D.4 {PAIR_VERSION}")
    for sheet_index in range(2):
        if sum(pair["display_maps"][sheet_index]["A"] == "candidate_0" for pair in pairs) != len(pairs) // 2:
            fail("display_maps không cân bằng A/B như provenance đã công bố")
    if not any(pair["split"] == "validation" for pair in pairs):
        fail("main batch phải có validation để kiểm release")
    return provenance, pairs, calibration


def _expected_sheet_row(pair: dict[str, Any], display_map: dict[str, str], *, main: bool) -> dict[str, str]:
    candidates = {"candidate_0": pair["candidate_0"]["text"], "candidate_1": pair["candidate_1"]["text"]}
    render = sheet_text if main else (lambda value: value)
    return {
        "pair_code": pair["pair_code"], "pair_version": pair["pair_version"], "rubric_version": RUBRIC_VERSION,
        "prompt_text": render(pair["prompt_text"]), "source_locator": render(pair["source_locator"]),
        "answer_A": render(candidates[display_map["A"]]), "answer_B": render(candidates[display_map["B"]]),
    }

def _blank_sheet_bytes(pairs: list[dict[str, Any]], sheet_index: int, *, main: bool) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=SHEET_FIELDS)
    writer.writeheader()
    for pair in pairs:
        writer.writerow({**_expected_sheet_row(pair, pair["display_maps"][sheet_index], main=main),
                         "rater_id": "", "label_raw": "", "reason_codes": "", "reason_text": "",
                         "blocking_issue": "", "attestation": "", "started_at": "", "submitted_at": ""})
    return b"\xef\xbb\xbf" + stream.getvalue().encode("utf-8")


def _read_sheet(path: Path, pairs: list[dict[str, Any]], sheet_index: int, *, main: bool) -> tuple[str, dict[str, dict[str, Any]]]:
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if tuple(reader.fieldnames or ()) != SHEET_FIELDS:
                fail(f"{path.name} không đúng header phiếu notebook 10")
            rows = list(reader)
    except OSError as error:
        raise ValueError(f"Không đọc được phiếu {path}: {error}") from error
    if len(rows) != len(pairs):
        fail(f"{path.name} có số dòng khác provenance")
    by_code = {pair["pair_code"]: pair for pair in pairs}
    if len(by_code) != len(pairs):
        fail("pair_code provenance không duy nhất")
    seen: set[str] = set()
    rater_id: str | None = None
    submissions: dict[str, dict[str, Any]] = {}
    for line, row in enumerate(rows, 2):
        if set(row) != set(SHEET_FIELDS) or any(value is None for value in row.values()):
            fail(f"{path.name}:{line} sai số cột")
        code = row["pair_code"]
        if code not in by_code or code in seen:
            fail(f"{path.name}:{line} pair_code lạ/trùng")
        seen.add(code)
        pair = by_code[code]
        expected = _expected_sheet_row(pair, pair["display_maps"][sheet_index], main=main)
        for field, value in expected.items():
            if row[field] != value:
                fail(f"{path.name}:{line} sửa field bất biến {field}")
        current_rater = require_text(row["rater_id"], f"{path.name}:{line}/rater_id")
        if ROLE_ID.fullmatch(current_rater) is None:
            fail(f"{path.name}:{line}/rater_id không hợp lệ")
        if rater_id is None:
            rater_id = current_rater
        elif rater_id != current_rater:
            fail(f"{path.name} phải có đúng một rater_id")
        raw = row["label_raw"]
        if raw not in RAW_LABELS:
            fail(f"{path.name}:{line}/label_raw phải A, B, tie hoặc invalid")
        reasons = [value.strip() for value in row["reason_codes"].split(",") if value.strip()]
        if not reasons or any(reason not in REASON_CODES for reason in reasons) or not row["reason_text"].strip():
            fail(f"{path.name}:{line} thiếu/sai reason_codes hoặc reason_text rubric thực tế")
        if row["blocking_issue"] not in BLOCKING:
            fail(f"{path.name}:{line}/blocking_issue không hợp lệ")
        if row["attestation"] != ATTESTATION:
            fail(f"{path.name}:{line}/attestation không đúng xác nhận độc lập")
        started = parse_time(row["started_at"], f"{path.name}:{line}/started_at")
        submitted = parse_time(row["submitted_at"], f"{path.name}:{line}/submitted_at")
        if submitted <= started:
            fail(f"{path.name}:{line} submitted_at phải sau started_at")
        display = pair["display_maps"][sheet_index]
        normalized = display[raw] if raw in {"A", "B"} else raw
        submissions[code] = {
            "rater_id": current_rater, "label_raw": raw, "label_normalized": normalized,
            "reason_codes": reasons, "reason_text": row["reason_text"], "blocking_issue": row["blocking_issue"],
            "attestation": row["attestation"], "started_at": row["started_at"], "submitted_at": row["submitted_at"],
        }
    if seen != set(by_code):
        fail(f"{path.name} thiếu pair")
    return rater_id or "", submissions


def _agreement(records: list[dict[str, Any]]) -> dict[str, Any]:
    categories = ("candidate_0", "candidate_1", "tie")
    matrix = {left: {right: 0 for right in categories} for left in categories}
    valid: list[tuple[str, str]] = []
    invalid_or_missing = 0
    for record in records:
        left, right = record["rater_1"]["label_normalized"], record["rater_2"]["label_normalized"]
        if left in categories and right in categories:
            matrix[left][right] += 1
            valid.append((left, right))
        else:
            invalid_or_missing += 1
    n = len(valid)
    observed = sum(left == right for left, right in valid) / n if n else None
    if n:
        left_counts, right_counts = Counter(left for left, _ in valid), Counter(right for _, right in valid)
        expected = sum(left_counts[key] * right_counts[key] for key in categories) / (n * n)
        kappa: float | str = "undefined (p_e = 1)" if expected == 1 else (observed - expected) / (1 - expected)
    else:
        expected, kappa = None, "undefined (N_valid_both = 0)"
    ties = sum("tie" in (record["rater_1"]["label_normalized"], record["rater_2"]["label_normalized"]) for record in records)
    disagreements = sum(record["independent_agreement"] == "disagree" for record in records)
    return {
        "N_total": len(records), "N_valid_both": n, "N_invalid_or_missing": invalid_or_missing,
        "normalized_matrix_3x3": matrix, "p_o": observed, "p_e": expected, "kappa": kappa,
        "tie_count": ties, "tie_rate": ties / len(records) if records else 0.0,
        "invalid_count": invalid_or_missing, "invalid_rate": invalid_or_missing / len(records) if records else 0.0,
        "pre_adjudication_disagreement_count": disagreements,
        "pre_adjudication_disagreement_rate": disagreements / len(records) if records else 0.0,
    }


def _pair_lock_rows(pairs: list[dict[str, Any]], first: dict[str, dict[str, Any]], second: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    locked: list[dict[str, Any]] = []
    for pair in pairs:
        left, right = first[pair["pair_code"]], second[pair["pair_code"]]
        a, b = left["label_normalized"], right["label_normalized"]
        if a == b == "candidate_0" or a == b == "candidate_1":
            agreement = "agree_winner"
        elif a == b == "tie":
            agreement = "agree_tie"
        elif a == b == "invalid":
            agreement = "agree_invalid"
        else:
            agreement = "disagree"
        record = {
            "pair_id": pair["pair_id"], "pair_code": pair["pair_code"], "pair_version": pair["pair_version"],
            "qa_id": pair["qa_id"], "qa_record_version": pair["qa_record_version"],
            "procedure_family_id": pair["procedure_family_id"], "split": pair["split"],
            "prompt_text": pair["prompt_text"], "source_locator": pair["source_locator"],
            "source_span_ids": pair.get("source_span_ids"), "candidate_0": pair["candidate_0"], "candidate_1": pair["candidate_1"],
            "rater_1": left, "rater_2": right, "independent_agreement": agreement,
        }
        if "d2_content_sha256" in pair:
            record["d2_content_sha256"] = pair["d2_content_sha256"]
        locked.append(record)
    return locked


def _write_json(path: Path, value: Any) -> None:
    path.write_bytes(canonical_json(value))


def _write_disputes(path: Path, records: list[dict[str, Any]]) -> None:
    fields = ("pair_id", "adjudication_label", "adjudicator_id", "adjudicated_at", "adjudication_reason")
    with path.open("x", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        for record in records:
            if record["independent_agreement"] == "disagree" and "invalid" not in {
                record["rater_1"]["label_normalized"], record["rater_2"]["label_normalized"],
            }:
                writer.writerow({"pair_id": record["pair_id"], "adjudication_label": "", "adjudicator_id": "",
                                 "adjudicated_at": "", "adjudication_reason": ""})


def lock(args: argparse.Namespace) -> int:
    provenance_path = args.provenance.resolve()
    if sha_file(provenance_path) != require_sha(args.provenance_sha256, "--provenance-sha256"):
        fail("provenance SHA-256 không khớp giá trị đã ghi từ generation")
    d2_release = args.d2_release.resolve()
    if not (d2_release / "manifest.json").is_file():
        fail("--d2-release phải có manifest.json")
    provenance, pairs, calibration = _read_provenance(provenance_path, d2_release)
    supplied = [path.resolve() for path in args.sheets]
    if {path.name for path in supplied} != {"phieu-01.csv", "phieu-02.csv"} or len(supplied) != 2:
        fail("--sheets phải là đúng phieu-01.csv và phieu-02.csv")
    named = {path.name: path for path in supplied}
    for index, name in enumerate(("phieu-01.csv", "phieu-02.csv")):
        if sha_bytes(_blank_sheet_bytes(pairs, index, main=not calibration)) != provenance["sheets"][name]["sha256"]:
            fail(f"provenance/sheets/{name}/sha256 không khớp phiếu trống đã phát")
    first_id, first = _read_sheet(named["phieu-01.csv"], pairs, 0, main=not calibration)
    second_id, second = _read_sheet(named["phieu-02.csv"], pairs, 1, main=not calibration)
    if first_id == second_id:
        fail("hai phiếu phải do hai rater_id khác nhau hoàn thành")
    records = _pair_lock_rows(pairs, first, second)
    rolling = provenance.get("rolling_review_only") is True
    agreement = _agreement(records)
    output = args.output.resolve()
    if output.exists():
        fail("--output lock đã tồn tại; không ghi đè nhãn đã khóa")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.tmp-", dir=output.parent))
    try:
        provenance_copy = staging / "batch-provenance.private.json"
        shutil.copyfile(provenance_path, provenance_copy)
        locked_sheets = staging / "locked-sheets"
        locked_sheets.mkdir()
        for name in ("phieu-01.csv", "phieu-02.csv"):
            shutil.copyfile(named[name], locked_sheets / name)
        labels = {"lock_format_version": LOCK_VERSION, "calibration_only": calibration, "rolling_review_only": rolling,
                  "rater_ids": [first_id, second_id], "pairs": records}
        labels_path = staging / "label-lock.private.json"
        agreement_path = staging / "agreement-pre-adjudication.private.json"
        disputes_path = staging / "disputes.private.csv"
        _write_json(labels_path, labels)
        _write_json(agreement_path, agreement)
        _write_disputes(disputes_path, records)
        manifest = {
            "lock_format_version": LOCK_VERSION, "calibration_only": calibration, "rolling_review_only": rolling,
            "release_manifest_sha256": provenance["release"]["manifest_sha256"],
            "provenance_sha256": sha_file(provenance_copy),
            "locked_sheet_sha256": {name: sha_file(locked_sheets / name) for name in ("phieu-01.csv", "phieu-02.csv")},
            "label_lock_sha256": sha_file(labels_path), "agreement_sha256": sha_file(agreement_path),
            "disputes_template_sha256": sha_file(disputes_path),
        }
        manifest_path = staging / "lock-manifest.private.json"
        _write_json(manifest_path, manifest)
        os.replace(staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    print(json.dumps({"status": "locked", "calibration_only": calibration, "agreement": agreement, "lock_manifest_sha256": sha_file(output / "lock-manifest.private.json")}, ensure_ascii=False))
    return 0


def _read_verified_lock(lock_dir: Path, expected_manifest_sha: str) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    manifest_path = lock_dir / "lock-manifest.private.json"
    if sha_file(manifest_path) != require_sha(expected_manifest_sha, "--lock-manifest-sha256"):
        fail("lock-manifest SHA-256 không khớp giá trị đã ghi ngoài lock")
    manifest = read_json(manifest_path, "lock manifest")
    required = {
        "lock_format_version", "calibration_only", "rolling_review_only", "release_manifest_sha256", "provenance_sha256",
        "locked_sheet_sha256", "label_lock_sha256", "agreement_sha256", "disputes_template_sha256",
    }
    if set(manifest) != required or manifest["lock_format_version"] != LOCK_VERSION or type(manifest["rolling_review_only"]) is not bool:
        fail("lock manifest sai schema")
    if sha_file(lock_dir / "batch-provenance.private.json") != require_sha(manifest["provenance_sha256"], "lock/provenance_sha256"):
        fail("provenance trong lock đã bị thay thế")
    for name in ("phieu-01.csv", "phieu-02.csv"):
        if manifest["locked_sheet_sha256"].get(name) != sha_file(lock_dir / "locked-sheets" / name):
            fail(f"phiếu đã khóa {name} bị thay thế")
    labels_path = lock_dir / "label-lock.private.json"
    agreement_path = lock_dir / "agreement-pre-adjudication.private.json"
    disputes_path = lock_dir / "disputes.private.csv"
    if sha_file(labels_path) != manifest["label_lock_sha256"] or sha_file(agreement_path) != manifest["agreement_sha256"] or sha_file(disputes_path) != manifest["disputes_template_sha256"]:
        fail("hiện vật lock đã bị thay đổi")
    provenance = read_json(lock_dir / "batch-provenance.private.json", "locked provenance")
    labels = read_json(labels_path, "label lock")
    agreement = read_json(agreement_path, "agreement")
    if labels.get("lock_format_version") != LOCK_VERSION or labels.get("rolling_review_only") is not manifest["rolling_review_only"] or not isinstance(labels.get("pairs"), list):
        fail("label lock sai schema")
    records = labels["pairs"]
    if not all(isinstance(record, dict) for record in records):
        fail("label lock pairs phải là object")
    pairs = provenance.get("pairs")
    if not isinstance(pairs, list):
        fail("locked provenance không có pairs")
    pair_by_id = {pair.get("pair_id"): pair for pair in pairs if isinstance(pair, dict)}
    if len(pair_by_id) != len(pairs) or {record.get("pair_id") for record in records} != set(pair_by_id):
        fail("label lock không khớp đúng pairs provenance")
    first_id, first = _read_sheet(lock_dir / "locked-sheets" / "phieu-01.csv", pairs, 0, main=not manifest["calibration_only"])
    second_id, second = _read_sheet(lock_dir / "locked-sheets" / "phieu-02.csv", pairs, 1, main=not manifest["calibration_only"])
    if labels.get("rater_ids") != [first_id, second_id]:
        fail("label lock không khớp rater đã khóa")
    fields = ("pair_id", "pair_code", "pair_version", "qa_id", "qa_record_version", "procedure_family_id", "split",
              "prompt_text", "source_locator", "source_span_ids", "candidate_0", "candidate_1")
    for record in records:
        pair = pair_by_id[record["pair_id"]]
        if any(record.get(field) != pair.get(field) for field in fields) or record.get("rater_1") != first.get(pair["pair_code"]) or record.get("rater_2") != second.get(pair["pair_code"]):
            fail("label lock pair/rater không khớp hiện vật provenance và phiếu")
        if ("d2_content_sha256" in pair) != ("d2_content_sha256" in record) or "d2_content_sha256" in pair and record["d2_content_sha256"] != pair["d2_content_sha256"]:
            fail("label lock d2_content_sha256 không khớp provenance")
    if _agreement(records) != agreement:
        fail("agreement lock không khớp raw normalized labels")
    return manifest, provenance, records, agreement


def _read_adjudications(path: Path, records: list[dict[str, Any]], rater_ids: set[str]) -> dict[str, dict[str, str]]:
    fields = ("pair_id", "adjudication_label", "adjudicator_id", "adjudicated_at", "adjudication_reason")
    record_by_id = {record["pair_id"]: record for record in records}
    disputes = {pair_id for pair_id, record in record_by_id.items() if record["independent_agreement"] == "disagree"
                and "invalid" not in (record["rater_1"]["label_normalized"], record["rater_2"]["label_normalized"])}
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if tuple(reader.fieldnames or ()) != fields:
                fail("adjudications CSV phải đúng header công bố")
            rows = list(reader)
    except OSError as error:
        raise ValueError(f"Không đọc được adjudications: {error}") from error
    result: dict[str, dict[str, str]] = {}
    for line, row in enumerate(rows, 2):
        if set(row) != set(fields) or row["pair_id"] not in disputes or row["pair_id"] in result:
            fail(f"adjudications:{line} không trỏ đúng một dispute hợp lệ")
        if row["adjudication_label"] not in {"candidate_0", "candidate_1", "exclude"}:
            fail(f"adjudications:{line}/adjudication_label không hợp lệ")
        adjudicator = require_text(row["adjudicator_id"], f"adjudications:{line}/adjudicator_id")
        if ROLE_ID.fullmatch(adjudicator) is None or adjudicator in rater_ids:
            fail(f"adjudications:{line} phải do adjudicator khác hai rater")
        adjudicated_at = parse_time(row["adjudicated_at"], f"adjudications:{line}/adjudicated_at")
        record = record_by_id[row["pair_id"]]
        if adjudicated_at < parse_time(record["rater_1"]["submitted_at"], "rater_1/submitted_at") or adjudicated_at < parse_time(record["rater_2"]["submitted_at"], "rater_2/submitted_at"):
            fail(f"adjudications:{line} có thời điểm trước khi hai nhãn bị khóa")
        require_text(row["adjudication_reason"], f"adjudications:{line}/adjudication_reason")
        result[row["pair_id"]] = row
    if set(result) != disputes:
        fail("thiếu/ngoài adjudication cho disagreements winner/tie hoặc winner/winner")
    return result


def release(args: argparse.Namespace) -> int:
    lock_dir = args.lock_dir.resolve()
    manifest, provenance, records, agreement = _read_verified_lock(lock_dir, args.lock_manifest_sha256)
    if manifest["calibration_only"] is True or provenance.get("calibration_only") is True:
        fail("calibration chỉ dùng agreement; tuyệt đối không release DPO")
    if manifest["rolling_review_only"] is True or provenance.get("rolling_review_only") is True:
        fail("rolling review-only không được release riêng; dùng combine với D.2 main cuối cùng")
    if provenance.get("release", {}).get("manifest_sha256") != manifest["release_manifest_sha256"]:
        fail("release hash provenance/lock không khớp")
    rater_ids = {record["rater_1"]["rater_id"] for record in records} | {record["rater_2"]["rater_id"] for record in records}
    if len(rater_ids) != 2:
        fail("label lock không còn hai rater distinct")
    adjudications_path = args.adjudications.resolve()
    adjudications = _read_adjudications(adjudications_path, records, rater_ids)
    adjudications_sha256 = sha_file(adjudications_path)
    trainer_rows, counts = _combined_rows(records, adjudications)
    report = {"status": "dpo_ready" if counts["train"] >= 500 and counts["validation"] > 0 else "quota_not_met", "counts": {"train": counts["train"], "validation": counts["validation"], "excluded": counts["excluded"], "unsafe_or_tie": counts["unsafe_or_tie"]}, "pre_adjudication_agreement": agreement}
    if report["status"] != "dpo_ready":
        print(json.dumps(report, ensure_ascii=False))
        return 2
    output = args.output.resolve()
    if output.exists():
        fail("--output trainer release đã tồn tại; không ghi đè")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.tmp-", dir=output.parent))
    try:
        file_hashes: dict[str, str] = {}
        for split in ("train", "validation"):
            path = staging / f"{split}.jsonl"
            path.write_bytes(b"".join(canonical_json(row) for row in trainer_rows[split]))
            file_hashes[path.name] = sha_file(path)
        trainer_provenance = {
            "calibration_only": False, "not_counted_toward_dpo_500": False, "pair_version": PAIR_VERSION,
            "checkpoint": provenance["checkpoint"], "model": provenance["checkpoint"]["model"],
            "tokenizer": {"chat_template_sha256": provenance["checkpoint"]["tokenizer_chat_template_sha256"]},
            "release": {"manifest_sha256": manifest["release_manifest_sha256"]},
        }
        release_manifest = {
            "status": "dpo_ready", "files": file_hashes, "release_manifest_sha256": manifest["release_manifest_sha256"],
            "counts": {"train": counts["train"], "validation": counts["validation"]},
            "source_lock_manifest_sha256": args.lock_manifest_sha256, "adjudications_sha256": adjudications_sha256,
            "provenance": trainer_provenance,
        }
        _write_json(staging / "manifest.json", release_manifest)
        os.replace(staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    print(json.dumps(report, ensure_ascii=False))
    return 0


def _combined_rows(records: list[dict[str, Any]], adjudications: dict[str, dict[str, str]]) -> tuple[dict[str, list[dict[str, str]]], Counter]:
    rows: dict[str, list[dict[str, str]]] = {"train": [], "validation": []}
    counts = Counter()
    for record in records:
        first, second = record["rater_1"]["label_normalized"], record["rater_2"]["label_normalized"]
        winner: str | None = first if record["independent_agreement"] == "agree_winner" else None
        if record["independent_agreement"] == "disagree" and "invalid" not in {first, second}:
            decision = adjudications[record["pair_id"]]["adjudication_label"]
            winner = decision if decision != "exclude" else None
        if (not record["candidate_0"]["text"].strip() or not record["candidate_1"]["text"].strip()
                or record["candidate_0"]["text"] == record["candidate_1"]["text"]
                or record["candidate_0"]["hit_max_new_tokens"] or record["candidate_1"]["hit_max_new_tokens"]
                or record["rater_1"]["blocking_issue"] != "none" or record["rater_2"]["blocking_issue"] != "none"):
            counts["unsafe_or_tie"] += 1
            continue
        if winner not in {"candidate_0", "candidate_1"}:
            counts["excluded"] += 1
            continue
        chosen, rejected = record[winner]["text"], record["candidate_1" if winner == "candidate_0" else "candidate_0"]["text"]
        if not chosen.strip() or not rejected.strip() or chosen == rejected:
            counts["unsafe_or_tie"] += 1
            continue
        split = record["split"]
        rows[split].append({
            "pair_id": record["pair_id"], "qa_id": record["qa_id"], "procedure_family_id": record["procedure_family_id"],
            "split": split, "prompt_text": record["prompt_text"], "chosen": chosen, "rejected": rejected,
        })
        counts[split] += 1
    return rows, counts


def _verify_final_record(record: dict[str, Any], qa: dict[str, Any], *, rolling: bool) -> None:
    fields = ("qa_id", "qa_record_version", "procedure_family_id", "split", "prompt_text", "source_locator", "source_span_ids")
    if any(field not in record for field in fields) or any((
        record["qa_id"] != qa["qa_id"], record["qa_record_version"] != qa["record_version"],
        record["procedure_family_id"] != qa["procedure_family_id"], record["split"] != qa["split"],
        record["prompt_text"] != qa["question_text"], record["source_locator"] != qa["citation_rendering"],
        record["source_span_ids"] != qa["citation_span_ids"],
    )):
        fail("lock pair không còn khớp QA main cuối cùng đã approved")
    if rolling:
        from src.d4_rolling import content_sha
        if require_sha(record.get("d2_content_sha256"), "rolling pair/d2_content_sha256") != content_sha(qa):
            fail("rolling pair đã thay đổi nội dung QA trong D.2 main cuối cùng")


def combine(args: argparse.Namespace) -> int:
    d2_release = args.d2_release.resolve()
    expected_d2_sha = require_sha(args.d2_manifest_sha256, "--d2-manifest-sha256")
    if sha_file(d2_release / "manifest.json") != expected_d2_sha:
        fail("--d2-manifest-sha256 không khớp D.2 main cuối cùng")
    try:
        d2_manifest, d2_splits = load_release(d2_release)
    except ReleaseLoadError as error:
        raise ValueError(f"D.2 main cuối cùng không qua load_release: {error}") from error
    if d2_manifest.get("status") != "main_sft_ready":
        fail("combine chỉ nhận D.2 main_sft_ready cuối cùng")
    qa_by_id = {row["qa_id"]: row for rows in d2_splits.values() for row in rows}
    all_records: list[dict[str, Any]] = []
    all_adjudications: dict[str, dict[str, str]] = {}
    sources: list[dict[str, Any]] = []
    reference_config: bytes | None = None
    rolling_locks = ordinary_locks = 0
    seen_locks, pair_ids, qa_ids, prompts, family_splits = set(), set(), set(), set(), {}
    for batch in args.batch:
        lock_dir, lock_sha, adjudications_path = Path(batch[0]).resolve(), batch[1], Path(batch[2]).resolve()
        key = (str(lock_dir), require_sha(lock_sha, "--batch LOCK_SHA"))
        if key in seen_locks:
            fail("--batch không được lặp lock")
        seen_locks.add(key)
        manifest, provenance, records, _agreement_per_lock = _read_verified_lock(lock_dir, lock_sha)
        rolling = manifest["rolling_review_only"]
        if manifest["calibration_only"] is True or provenance.get("calibration_only") is True or provenance.get("rolling_review_only", False) is not rolling:
            fail("--batch chỉ nhận lock D.4 main hoặc rolling nhất quán")
        config = canonical_json({"rubric_version": provenance.get("rubric_version"), "checkpoint": provenance.get("checkpoint"), "generation_config": provenance.get("generation_config")})
        if reference_config is None:
            reference_config = config
        elif config != reference_config:
            fail("mọi --batch phải cùng adapter, rubric và generation config")
        if rolling:
            rolling_locks += 1
            if provenance.get("release", {}).get("selected_split") != "train":
                fail("rolling lock không chỉ từ train")
        else:
            ordinary_locks += 1
            if manifest["release_manifest_sha256"] != expected_d2_sha or provenance.get("release", {}).get("manifest_sha256") != expected_d2_sha:
                fail("main lock phải pin đúng D.2 main cuối cùng")
        rater_ids = {record["rater_1"]["rater_id"] for record in records} | {record["rater_2"]["rater_id"] for record in records}
        if len(rater_ids) != 2:
            fail("mỗi lock phải có hai rater distinct")
        adjudications = _read_adjudications(adjudications_path, records, rater_ids)
        for record in records:
            qa = qa_by_id.get(record.get("qa_id"))
            if qa is None:
                fail("lock pair không còn QA trong D.2 main cuối cùng")
            _verify_final_record(record, qa, rolling=rolling)
            pair_id, qa_id, prompt = record["pair_id"], record["qa_id"], normalize_text(record["prompt_text"]).casefold()
            if pair_id in pair_ids or qa_id in qa_ids or prompt in prompts:
                fail("pair_id, qa_id hoặc prompt bị lặp giữa các lock")
            pair_ids.add(pair_id); qa_ids.add(qa_id); prompts.add(prompt)
            family = record["procedure_family_id"]
            if family in family_splits and family_splits[family] != record["split"]:
                fail("procedure_family_id rò giữa train và validation")
            family_splits[family] = record["split"]
        all_records.extend(records)
        all_adjudications.update(adjudications)
        sources.append({
            "lock_manifest_sha256": lock_sha,
            "release_manifest_sha256": manifest["release_manifest_sha256"],
            "provenance_sha256": manifest["provenance_sha256"], "label_lock_sha256": manifest["label_lock_sha256"],
            "agreement_sha256": manifest["agreement_sha256"], "adjudications_sha256": sha_file(adjudications_path),
            "rolling_review_only": rolling,
        })
    if not rolling_locks or not ordinary_locks:
        fail("combine cần ít nhất một rolling lock và một main lock")
    trainer_rows, counts = _combined_rows(all_records, all_adjudications)
    agreement = _agreement(all_records)
    report = {
        "status": "dpo_ready" if counts["train"] >= 500 and counts["validation"] > 0 else "quota_not_met",
        "counts": {"train": counts["train"], "validation": counts["validation"], "excluded": counts["excluded"], "unsafe_or_tie": counts["unsafe_or_tie"]},
        "pre_adjudication_agreement": agreement,
    }
    if report["status"] != "dpo_ready":
        print(json.dumps(report, ensure_ascii=False))
        return 2
    output = args.output.resolve()
    if output.exists():
        fail("--output trainer release đã tồn tại; không ghi đè")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.tmp-", dir=output.parent))
    try:
        hashes = {}
        for split in ("train", "validation"):
            path = staging / f"{split}.jsonl"
            path.write_bytes(b"".join(canonical_json(row) for row in trainer_rows[split]))
            hashes[path.name] = sha_file(path)
        checkpoint = read_json((Path(args.batch[0][0]).resolve() / "batch-provenance.private.json"), "first locked provenance")["checkpoint"]
        trainer_provenance = {
            "calibration_only": False, "not_counted_toward_dpo_500": False, "pair_version": PAIR_VERSION,
            "checkpoint": checkpoint, "model": checkpoint["model"],
            "tokenizer": {"chat_template_sha256": checkpoint["tokenizer_chat_template_sha256"]},
            "release": {"manifest_sha256": expected_d2_sha},
            "pre_adjudication_agreement": agreement,
        }
        _write_json(staging / "manifest.json", {
            "status": "dpo_ready", "files": hashes, "release_manifest_sha256": expected_d2_sha,
            "counts": {"train": counts["train"], "validation": counts["validation"]},
            "source_locks": sources, "provenance": trainer_provenance,
        })
        os.replace(staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    print(json.dumps(report, ensure_ascii=False))
    return 0


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    lock_parser = commands.add_parser("lock", help="Khóa hai phiếu người chấm và báo agreement trước adjudication")
    lock_parser.add_argument("--provenance", required=True, type=Path)
    lock_parser.add_argument("--provenance-sha256", required=True, help="SHA provenance in khi generation, lưu ngoài batch")
    lock_parser.add_argument("--d2-release", required=True, type=Path, help="D.2 release đúng manifest hash provenance")
    lock_parser.add_argument("--sheets", required=True, type=Path, nargs=2, metavar=("PHIEU_01", "PHIEU_02"))
    lock_parser.add_argument("--output", required=True, type=Path, help="thư mục private mới, không được tồn tại")
    lock_parser.set_defaults(handler=lock)
    release_parser = commands.add_parser("release", help="Xuất trainer DPO sau adjudication human được ghi riêng")
    release_parser.add_argument("--lock-dir", required=True, type=Path)
    release_parser.add_argument("--lock-manifest-sha256", required=True, help="SHA in khi lock, được lưu ngoài lock")
    release_parser.add_argument("--adjudications", required=True, type=Path, help="CSV human chỉ cho disagreement hợp lệ")
    release_parser.add_argument("--output", required=True, type=Path, help="thư mục trainer release mới")
    release_parser.set_defaults(handler=release)
    combine_parser = commands.add_parser("combine", help="Gộp nhiều rolling lock với main lock sau khi D.2 main đã chốt")
    combine_parser.add_argument("--d2-release", required=True, type=Path, help="D.2 main_sft_ready cuối cùng")
    combine_parser.add_argument("--d2-manifest-sha256", required=True, help="SHA-256 manifest D.2 main lưu ngoài release")
    combine_parser.add_argument("--batch", required=True, action="append", nargs=3, metavar=("LOCK_DIR", "LOCK_SHA256", "ADJUDICATIONS"),
                                help="lặp một lần cho mỗi rolling/main lock và CSV adjudication tương ứng")
    combine_parser.add_argument("--output", required=True, type=Path, help="thư mục trainer release mới")
    combine_parser.set_defaults(handler=combine)
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.handler(args)
    except (OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
