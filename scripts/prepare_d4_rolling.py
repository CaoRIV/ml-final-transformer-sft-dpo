"""Export completed, human-approved D.2 b03 train reviews for D.4 rolling only.

This is a local CPU-only exporter.  It never creates a review decision, uses a
primary answer in its output, or treats this review-only slice as a D.2 release.
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.d4_rolling import content_sha

B03 = ROOT / "data/review/d2/d2-official-main-b03"
PILOT = ROOT / "data/review/d2/d2-official-seed-v2-release-01"
DATASET_VERSION = "d2-official-main-b03"
ROLE_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{1,31}\Z")
REASON_CODES = frozenset((
    "supported_claims", "unsupported_claim", "missing_required_condition", "wrong_locality_or_version",
    "citation_mismatch", "citation_missing", "appropriate_refusal", "incorrect_refusal", "scope_violation",
    "privacy_risk", "duplicate_candidates", "generation_truncation", "source_unavailable", "display_error",
    "equivalent_substance",
))
REVIEW_FIELDS = (
    "assigned_reviewer_id", "assignment_scope", "is_official_sample", "official_sample_split",
    "official_submission_order", "qa_review_id", "qa_id", "qa_record_version", "dataset_version",
    "split", "sampling_stratum", "sampling_seed", "sampled_at", "source_version_ids",
    "required_span_ids", "reviewer_id", "reviewed_at", "citation_span_ids_checked",
    "content_correctness", "completeness", "citation_verifiability", "scope_and_refusal",
    "hallucination_flag", "privacy_flag", "duplicate_or_leakage_flag", "decision", "reason_codes",
    "review_note", "follow_up_batch_key", "question_text", "answer_text", "sources_for_review",
)
EDITABLE_FIELDS = frozenset((
    "reviewed_at", "citation_span_ids_checked", "content_correctness", "completeness",
    "citation_verifiability", "scope_and_refusal", "hallucination_flag", "privacy_flag",
    "duplicate_or_leakage_flag", "decision", "reason_codes", "review_note", "follow_up_batch_key",
))


def fail(message: str) -> None:
    raise ValueError(message)


def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def canonical_json(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def jsonl_bytes(rows: list[dict[str, Any]]) -> bytes:
    return b"".join(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n" for row in rows)


def _read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Không đọc được {label}: {error}") from error
    if not isinstance(value, dict):
        fail(f"{label} phải là JSON object")
    return value


def _read_jsonl(path: Path, label: str) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ValueError(f"Không đọc được {label}: {error}") from error
    if not text.endswith("\n"):
        fail(f"{label} phải kết thúc bằng newline")
    rows: list[dict[str, Any]] = []
    for line_number, line in enumerate(text.splitlines(), 1):
        try:
            row = json.loads(line)
        except json.JSONDecodeError as error:
            raise ValueError(f"{label}:{line_number} không phải JSON") from error
        if not isinstance(row, dict):
            fail(f"{label}:{line_number} phải là object")
        rows.append(row)
    return rows


def _read_csv(path: Path, label: str) -> list[dict[str, str]]:
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            if tuple(reader.fieldnames or ()) != REVIEW_FIELDS:
                fail(f"{label}: cột không đúng phiếu b03 đã giao")
            rows = list(reader)
    except OSError as error:
        raise ValueError(f"Không đọc được {label}: {error}") from error
    for line_number, row in enumerate(rows, 2):
        if set(row) != set(REVIEW_FIELDS) or any(value is None for value in row.values()):
            fail(f"{label}:{line_number} sai số cột")
    return rows


def _parse_time(value: str, label: str) -> datetime:
    if not value.strip():
        fail(f"{label} thiếu thời điểm")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"{label} không phải ISO-8601") from error
    if parsed.tzinfo is None:
        fail(f"{label} thiếu timezone")
    return parsed


def _reviewer_ok(row: dict[str, str], label: str) -> bool:
    reviewer = row["reviewer_id"].strip()
    assigned = row["assigned_reviewer_id"].strip()
    if ROLE_ID.fullmatch(reviewer) is None or reviewer != assigned:
        return False
    try:
        reviewed = _parse_time(row["reviewed_at"], f"{label}/reviewed_at")
        sampled = _parse_time(row["sampled_at"], f"{label}/sampled_at")
    except ValueError:
        return False
    return sampled <= reviewed <= datetime.now(timezone.utc)


def _candidate_rows(candidate: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    manifest = _read_json(candidate / "manifest.json", "candidate manifest")
    if manifest.get("dataset_version") != DATASET_VERSION or manifest.get("status") != "candidate_only" or manifest.get("stage") != "main":
        fail("--candidate phải là candidate_only main d2-official-main-b03")
    files = manifest.get("files")
    if not isinstance(files, dict) or not {"qa.jsonl", "source-spans.json"} <= set(files):
        fail("candidate manifest thiếu qa.jsonl/source-spans.json")
    for name in ("qa.jsonl", "source-spans.json"):
        digest = files[name]
        if not isinstance(digest, str) or sha_file(candidate / name) != digest:
            fail(f"candidate {name} không khớp SHA-256 manifest")
    rows = _read_jsonl(candidate / "qa.jsonl", "candidate qa.jsonl")
    qa = {row.get("qa_id"): row for row in rows}
    if len(qa) != len(rows) or None in qa:
        fail("candidate qa.jsonl có qa_id trùng/thiếu")
    try:
        spans_list = json.loads((candidate / "source-spans.json").read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Không đọc được candidate source-spans.json: {error}") from error
    if not isinstance(spans_list, list):
        fail("source-spans.json phải là list")
    spans = {entry.get("span_id"): entry for entry in spans_list if isinstance(entry, dict)}
    if len(spans) != len(spans_list) or None in spans:
        fail("source-spans.json có span_id trùng/thiếu")
    for row in rows:
        required = {"qa_id", "record_version", "dataset_version", "split", "procedure_family_id", "question_text", "answer_text", "citation_span_ids", "citation_rendering", "source_version_ids"}
        if not required <= set(row) or row["dataset_version"] != DATASET_VERSION:
            fail(f"candidate QA sai schema/version: {row.get('qa_id', '?')}")
        if any(span not in spans for span in row["citation_span_ids"]):
            fail(f"candidate QA có span không tồn tại: {row['qa_id']}")
        if sorted({spans[span].get("source_version_id") for span in row["citation_span_ids"]}) != sorted(row["source_version_ids"]):
            fail(f"candidate QA/source_version_ids không khớp source span: {row['qa_id']}")
    return manifest, qa, spans


def _source_rendering(row: dict[str, Any], spans: dict[str, dict[str, Any]]) -> str:
    return "\n\n".join(
        f"{span_id}: {spans[span_id]['document_number']} · {spans[span_id]['locator']} · {spans[span_id]['url']}\n{spans[span_id]['quoted_text']}"
        for span_id in row["citation_span_ids"]
    )


def _verify_assignment(template: Path, candidate: Path) -> tuple[dict[str, Any], list[dict[str, str]]]:
    assignment_path = template.parent / "assignment-manifest.json"
    package = _read_json(assignment_path, f"assignment manifest ({template.name})")
    if package.get("candidate_dataset_version") != DATASET_VERSION or tuple(package.get("sheet_columns", ())) != REVIEW_FIELDS:
        fail(f"{template.name}: không phải template offline b03")
    inputs = package.get("candidate_input_sha256")
    expected_inputs = {"manifest.json", "manual-review.csv", "nguon-ra-offline.csv", "qa.jsonl", "sample.json", "source-spans.json"}
    if not isinstance(inputs, dict) or set(inputs) != expected_inputs:
        fail(f"{template.name}: assignment manifest thiếu/sai candidate_input_sha256")
    for relative, digest in inputs.items():
        source = candidate / relative
        if not isinstance(digest, str) or not source.is_file() or sha_file(source) != digest:
            fail(f"{template.name}: input b03 đã đổi: {relative}")
    assignments = package.get("assignments")
    if not isinstance(assignments, dict):
        fail(f"{template.name}: assignments không hợp lệ")
    rows = _read_csv(template, f"template {template.name}")
    found: set[str] = set()
    for row in rows:
        qa_id = row["qa_id"]
        spec = assignments.get(qa_id)
        if not isinstance(spec, dict) or qa_id in found or spec.get("assigned_reviewer_id") != row["assigned_reviewer_id"]:
            fail(f"{template.name}: qa_id ngoài phân công/lặp: {qa_id}")
        readonly = spec.get("readonly")
        if not isinstance(readonly, dict) or any(row.get(field) != value for field, value in readonly.items()):
            fail(f"{template.name}: template không pristine tại {qa_id}")
        found.add(qa_id)
    owners = {row["assigned_reviewer_id"] for row in rows}
    if len(owners) != 1 or found != {key for key, spec in assignments.items() if spec["assigned_reviewer_id"] in owners}:
        fail(f"{template.name}: template thiếu QA được giao")
    return package, rows


def _approved(row: dict[str, str], label: str) -> bool:
    if row["decision"].strip() != "approved":
        return False
    if row["follow_up_batch_key"].strip():
        fail(f"{label}: approved không được có follow_up_batch_key")
    required = ("citation_span_ids_checked", "content_correctness", "completeness", "citation_verifiability", "scope_and_refusal", "reason_codes", "review_note")
    if any(not row[field].strip() for field in required):
        fail(f"{label}: approved thiếu trường bắt buộc")
    reason_codes = [item.strip() for item in row["reason_codes"].split(";") if item.strip()]
    if not reason_codes or len(reason_codes) != len(set(reason_codes)) or any(code not in REASON_CODES for code in reason_codes):
        fail(f"{label}: reason_codes không đúng mã chuẩn")
    checked = [item.strip() for item in row["citation_span_ids_checked"].split(";") if item.strip()]
    required_spans = [item.strip() for item in row["required_span_ids"].split(";") if item.strip()]
    return (
        set(checked) == set(required_spans) and len(checked) == len(required_spans)
        and row["content_correctness"] == row["citation_verifiability"] == "pass"
        and row["completeness"] in {"pass", "not_applicable"}
        and row["scope_and_refusal"] in {"pass", "not_applicable"}
        and all(row[field] == "false" for field in ("hallucination_flag", "privacy_flag", "duplicate_or_leakage_flag"))
        and _reviewer_ok(row, label)
    )

def _text_key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).casefold().split())



def _pilot_exclusions(pilot: Path) -> tuple[set[str], set[str]]:
    rows = _read_jsonl(pilot / "train.jsonl", "pilot train.jsonl")
    ids, questions = set(), set()
    for row in rows:
        qa_id, question = row.get("qa_id"), row.get("question_text")
        if not isinstance(qa_id, str) or not isinstance(question, str):
            fail("pilot train.jsonl thiếu qa_id/question_text")
        ids.add(qa_id)
        questions.add(_text_key(question))
    return ids, questions


def export(*, reviews: list[Path], templates: list[Path], output: Path, offset: int, limit: int | None,
           candidate: Path = B03, pilot_release: Path = PILOT) -> dict[str, Any]:
    if not reviews or len(reviews) != len(templates):
        fail("--reviews và --templates phải cùng số phiếu, ít nhất một")
    if offset < 0 or limit is not None and limit <= 0:
        fail("--offset phải >= 0 và --limit phải dương")
    candidate = candidate.resolve()
    candidate_manifest, candidates, spans = _candidate_rows(candidate)
    pilot_ids, pilot_questions = _pilot_exclusions(pilot_release.resolve())
    all_review_ids: set[str] = set()
    all_qa_ids: set[str] = set()
    accepted: list[dict[str, Any]] = []
    assignment_hashes, review_hashes, template_hashes = [], [], []
    for review_path, template_path in zip(reviews, templates, strict=True):
        review_path, template_path = review_path.resolve(), template_path.resolve()
        package, template_rows = _verify_assignment(template_path, candidate)
        review_rows = _read_csv(review_path, f"review {review_path.name}")
        by_qa = {row["qa_id"]: row for row in review_rows}
        template_by_qa = {row["qa_id"]: row for row in template_rows}
        if len(by_qa) != len(review_rows) or set(by_qa) != set(template_by_qa):
            fail(f"{review_path.name}: thiếu/lặp/ngoài QA được giao")
        for qa_id, row in by_qa.items():
            if qa_id in all_qa_ids or row["qa_review_id"] in all_review_ids:
                fail(f"QA/review ID trùng giữa các phiếu: {qa_id}")
            all_qa_ids.add(qa_id)
            all_review_ids.add(row["qa_review_id"])
            template = template_by_qa[qa_id]
            if any(row[field] != template[field] for field in REVIEW_FIELDS if field not in EDITABLE_FIELDS):
                fail(f"{review_path.name}: đã sửa cột chỉ đọc tại {qa_id}")
            candidate_row = candidates.get(qa_id)
            if candidate_row is None:
                fail(f"{review_path.name}: QA không có trong b03: {qa_id}")
            exact = {
                "qa_record_version": candidate_row["record_version"], "dataset_version": candidate_row["dataset_version"],
                "split": candidate_row["split"], "question_text": candidate_row["question_text"],
                "answer_text": candidate_row["answer_text"],
                "source_version_ids": ";".join(candidate_row["source_version_ids"]),
                "required_span_ids": ";".join(candidate_row["citation_span_ids"]),
                "sources_for_review": _source_rendering(candidate_row, spans),
            }
            for field in ("qa_record_version", "dataset_version", "split", "question_text", "answer_text", "source_version_ids", "required_span_ids", "sources_for_review"):
                if row[field] != exact[field]:
                    fail(f"{review_path.name}: QA/source không khớp b03 tại {qa_id}/{field}")
            if not _approved(row, f"{review_path.name}/{qa_id}"):
                continue
            question_key = _text_key(candidate_row["question_text"])
            if (candidate_row["split"] != "train"
                    or candidate_manifest["family_splits"].get(candidate_row["procedure_family_id"]) != "train"
                    or qa_id in pilot_ids or question_key in pilot_questions):
                continue
            accepted.append({
                "qa_id": qa_id, "record_version": candidate_row["record_version"],
                "question_text": candidate_row["question_text"], "split": "train",
                "procedure_family_id": candidate_row["procedure_family_id"],
                "citation_rendering": candidate_row["citation_rendering"],
                "citation_span_ids": candidate_row["citation_span_ids"], "d2_content_sha256": content_sha(candidate_row),
            })
        assignment_hashes.append(sha_file(template_path.parent / "assignment-manifest.json"))
        review_hashes.append(sha_file(review_path))
        template_hashes.append(sha_file(template_path))
    accepted.sort(key=lambda row: row["qa_id"])
    selected = accepted[offset:] if limit is None else accepted[offset:offset + limit]
    if not selected:
        fail("Không có QA train đã được review/approved trong slice yêu cầu")
    files = {"train.jsonl": jsonl_bytes(selected)}
    manifest = {
        "format_version": 1, "status": "rolling_review_only", "rolling_review_only": True,
        "dataset_version": DATASET_VERSION, "family_splits": candidate_manifest["family_splits"],
        "offset": offset, "limit": limit, "eligible_train_rows": len(accepted), "selected_train_rows": len(selected),
        "candidate_manifest_sha256": sha_file(candidate / "manifest.json"),
        "source_spans_sha256": sha_file(candidate / "source-spans.json"),
        "assignment_manifest_sha256": sha_bytes(canonical_json(sorted(assignment_hashes))),
        "review_sheet_sha256": sha_bytes(canonical_json(sorted(review_hashes))),
        "template_sheet_sha256": sha_bytes(canonical_json(sorted(template_hashes))),
        "files": {name: sha_bytes(data) for name, data in files.items()},
    }
    output = output.resolve()
    if output.exists():
        raise FileExistsError(f"--output đã tồn tại, không ghi đè: {output}")
    output.mkdir(parents=True)
    for name, data in files.items():
        (output / name).write_bytes(data)
    (output / "manifest.json").write_bytes(canonical_json(manifest))
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reviews", type=Path, nargs="+", required=True, help="CSV đã hoàn thành, không mạng")
    parser.add_argument("--templates", type=Path, nargs="+", required=True, help="CSV pristine được giao tương ứng")
    parser.add_argument("--output", type=Path, required=True, help="Thư mục mới chỉ chứa manifest.json và train.jsonl")
    parser.add_argument("--candidate", type=Path, default=B03)
    parser.add_argument("--pilot-release", type=Path, default=PILOT)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args(argv)
    try:
        manifest = export(reviews=args.reviews, templates=args.templates, output=args.output, offset=args.offset,
                          limit=args.limit, candidate=args.candidate, pilot_release=args.pilot_release)
    except (OSError, ValueError, FileExistsError) as error:
        print(f"D4 rolling: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"status": manifest["status"], "eligible_train_rows": manifest["eligible_train_rows"],
                      "selected_train_rows": manifest["selected_train_rows"], "manifest": str(args.output / "manifest.json")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
