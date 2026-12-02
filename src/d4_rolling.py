"""Validate the deliberately minimal, reviewer-approved D.4 rolling input."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_FIELDS = frozenset((
    "qa_id", "record_version", "question_text", "split", "procedure_family_id",
    "citation_rendering", "citation_span_ids", "d2_content_sha256",
))


class RollingLoadError(ValueError):
    """The rolling input is not a complete, untampered review-only package."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise RollingLoadError(message)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def content_sha(row: dict[str, Any]) -> str:
    """Pin research content, not the release name or D.2 review lifecycle flags."""
    _require(isinstance(row, dict), "D.2 candidate phải là object")
    content = {k: v for k, v in row.items() if k not in {"dataset_version", "label_status"}}
    if "claim_coverage" in content:
        content["claim_coverage"] = [{k: v for k, v in claim.items() if k != "status"}
                                     for claim in row["claim_coverage"]]
    return _sha256(_canonical_json(content))


def _load_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RollingLoadError(f"Không đọc được {label}: {error}") from error
    _require(isinstance(value, dict), f"{label} phải là JSON object")
    return value


def _read_train(path: Path) -> list[dict[str, Any]]:
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise RollingLoadError(f"Không đọc được train.jsonl: {error}") from error
    _require(text.endswith("\n") and bool(text), "train.jsonl phải không rỗng và kết thúc newline")
    rows: list[dict[str, Any]] = []
    for number, line in enumerate(text.splitlines(), 1):
        try:
            row = json.loads(line)
        except json.JSONDecodeError as error:
            raise RollingLoadError(f"train.jsonl dòng {number} không phải JSON") from error
        _require(isinstance(row, dict) and set(row) == _FIELDS, f"train.jsonl dòng {number} không đúng schema tối thiểu")
        for field in ("qa_id", "record_version", "question_text", "procedure_family_id", "citation_rendering"):
            _require(isinstance(row[field], str) and row[field].strip(), f"train.jsonl dòng {number}/{field} rỗng")
        _require(row["split"] == "train", f"train.jsonl dòng {number} không phải train")
        spans = row["citation_span_ids"]
        _require(isinstance(spans, list) and spans and all(isinstance(item, str) and item for item in spans)
                 and len(spans) == len(set(spans)), f"train.jsonl dòng {number}/citation_span_ids không hợp lệ")
        _require(isinstance(row["d2_content_sha256"], str) and _SHA256.fullmatch(row["d2_content_sha256"]) is not None,
                 f"train.jsonl dòng {number}/d2_content_sha256 không hợp lệ")
        rows.append(row)
    _require([row["qa_id"] for row in rows] == sorted(row["qa_id"] for row in rows), "train.jsonl phải sắp qa_id tăng dần")
    _require(len({row["qa_id"] for row in rows}) == len(rows), "train.jsonl có qa_id trùng")
    return rows


def load_rolling(path: Path) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    """Load an immutable review-only train slice; it is never a D.2/DPO release."""
    root = Path(path)
    manifest = _load_json(root / "manifest.json", "manifest.json")
    expected = {
        "format_version", "status", "rolling_review_only", "dataset_version", "family_splits",
        "offset", "limit", "eligible_train_rows", "selected_train_rows", "candidate_manifest_sha256",
        "source_spans_sha256", "assignment_manifest_sha256", "review_sheet_sha256", "template_sheet_sha256",
        "files",
    }
    _require(set(manifest) == expected, "manifest rolling có trường thiếu/thừa")
    _require(manifest["format_version"] == 1 and manifest["status"] == "rolling_review_only"
             and manifest["rolling_review_only"] is True, "manifest không phải rolling review-only")
    _require(manifest["dataset_version"] == "d2-official-main-b03", "rolling chỉ nhận D.2 b03")
    _require(isinstance(manifest["family_splits"], dict) and manifest["family_splits"]
             and all(isinstance(key, str) and value in {"train", "validation", "holdout"}
                     for key, value in manifest["family_splits"].items()), "family_splits không hợp lệ")
    _require(type(manifest["offset"]) is int and manifest["offset"] >= 0
             and (manifest["limit"] is None or type(manifest["limit"]) is int and manifest["limit"] > 0), "offset/limit không hợp lệ")
    _require(type(manifest["eligible_train_rows"]) is int and manifest["eligible_train_rows"] >= 0
             and type(manifest["selected_train_rows"]) is int and manifest["selected_train_rows"] > 0,
             "Số dòng rolling không hợp lệ")
    for field in ("candidate_manifest_sha256", "source_spans_sha256", "assignment_manifest_sha256",
                  "review_sheet_sha256", "template_sheet_sha256"):
        _require(isinstance(manifest[field], str) and _SHA256.fullmatch(manifest[field]) is not None,
                 f"manifest/{field} không phải SHA-256")
    files = manifest["files"]
    _require(isinstance(files, dict) and set(files) == {"train.jsonl"}
             and isinstance(files["train.jsonl"], str) and _SHA256.fullmatch(files["train.jsonl"]) is not None,
             "manifest/files không đúng")
    try:
        train_bytes = (root / "train.jsonl").read_bytes()
    except OSError as error:
        raise RollingLoadError(f"Không đọc được train.jsonl: {error}") from error
    _require(_sha256(train_bytes) == files["train.jsonl"], "train.jsonl không khớp SHA-256 manifest")
    _require({entry.name for entry in root.iterdir()} == {"manifest.json", "train.jsonl"},
             "Rolling output chỉ được có manifest.json và train.jsonl")
    train = _read_train(root / "train.jsonl")
    _require(len(train) == manifest["selected_train_rows"], "selected_train_rows không khớp train.jsonl")
    _require(manifest["offset"] + len(train) <= manifest["eligible_train_rows"], "slice rolling vượt eligible train")
    for row in train:
        _require(manifest["family_splits"].get(row["procedure_family_id"]) == "train",
                 "D.4 rolling có family ngoài train")
    return manifest, {"train": train, "validation": []}
