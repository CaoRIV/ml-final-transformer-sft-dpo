"""Synthetic unit tests only; fixture text is not a human rating or research data."""
from __future__ import annotations

import csv
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from src.d4_dpo import validate_release
from scripts import prepare_d4_preferences as d4


class D4PreferencesTest(unittest.TestCase):
    def _qa(self, number: int, split: str, family: str) -> dict:
        claim = f"Nội dung giả {number}."
        document, locator = "Tài liệu giả", "Điều 1"
        return {
            "qa_id": str(uuid4()), "record_version": "v1", "dataset_version": "fake-d2-v1", "split": split,
            "scope_group": "hanoi-ho-tich-chung-thuc", "procedure_family_id": family,
            "question_text": f"Câu hỏi giả {number}?", "question_origin": "authoring", "language": "vi",
            "answer_text": f"{claim} [{document}, {locator}]", "citation_span_ids": [f"FAKE-SPAN-{number}"],
            "citation_rendering": f"{document}, {locator}: https://example.test/{number}",
            "source_version_ids": ["fake-source-v1"],
            "claim_coverage": [{"claim_text": claim, "source_span_id": f"FAKE-SPAN-{number}", "status": "human_reviewed"}],
            "label_status": "approved",
            "provenance": {"method": "curated_claim_recipe", "recipe_key": f"fake-{number}", "author_type": "human"},
        }

    def _pair(self, number: int, qa: dict) -> dict:
        left, right = f"fake answer left {number}", f"fake answer right {number}"
        candidate = lambda text: {
            "candidate_id": str(uuid4()), "text": text, "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "seed": number, "generated_tokens": 4, "ended_with_eos": True, "hit_max_new_tokens": False,
        }
        return {
            "pair_id": str(uuid4()), "pair_code": f"P{number:04d}", "pair_version": d4.PAIR_VERSION,
            "status": "pending", "not_counted_toward_dpo_500": False, "qa_id": qa["qa_id"],
            "qa_record_version": qa["record_version"], "split": qa["split"], "procedure_family_id": qa["procedure_family_id"],
            "prompt_text": qa["question_text"], "source_locator": qa["citation_rendering"],
            "source_span_ids": qa["citation_span_ids"], "candidate_0": candidate(left), "candidate_1": candidate(right),
            "display_maps": [],
        }

    def _write_d2_release(self, release: Path) -> tuple[list[dict], list[dict]]:
        train = [self._qa(number, "train", "family-train") for number in range(1, 2001)]
        validation = [self._qa(3000, "validation", "family-validation")]
        files = {}
        for split, rows in (("train", train), ("validation", validation)):
            payload = b"".join(json.dumps(row, ensure_ascii=False, sort_keys=True).encode("utf-8") + b"\n" for row in rows)
            (release / f"{split}.jsonl").write_bytes(payload)
            files[f"{split}.jsonl"] = d4.sha_bytes(payload)
        files.update({"qa.jsonl": "d" * 64, "source-spans.json": "e" * 64, "overlap-qa.jsonl": "f" * 64})
        manifest = {
            "dataset_version": "fake-d2-v1", "stage": "main", "status": "main_sft_ready",
            "use_scope": "internal_research_training", "blockers": [], "candidate_manifest_sha256": "a" * 64,
            "manual_review_sha256": "b" * 64, "batch_audit_sha256": "c" * 64,
            "family_splits": {"family-train": "train", "family-validation": "validation", "family-holdout": "holdout"},
            "qa_per_split": {"train": len(train), "validation": len(validation)},
            "manual_review_per_split": {"train": len(train), "validation": len(validation)},
            "survey_status": "separate_evaluator_workflow", "files": files,
        }
        (release / "manifest.json").write_bytes(d4.canonical_json(manifest))
        return train, validation

    def _build(
        self, root: Path, train_count: int, validation_count: int, *, bad_attestation: bool = False,
        empty_first_candidate: bool = False,
    ) -> tuple[Path, Path, Path, Path, str]:
        release = root / "d2"
        release.mkdir()
        train_qa, validation_qa = self._write_d2_release(release)
        pairs = [*(self._pair(index + 1, qa) for index, qa in enumerate(train_qa[:train_count])),
                 *(self._pair(train_count + index + 1, qa) for index, qa in enumerate(validation_qa[:validation_count]))]
        for index, pair in enumerate(pairs):
            displayed_first = "candidate_0" if index < len(pairs) // 2 else "candidate_1"
            pair["display_maps"] = [{"A": displayed_first, "B": "candidate_1" if displayed_first == "candidate_0" else "candidate_0"}] * 2
        if empty_first_candidate:
            pairs[0]["candidate_0"]["text"] = ""
            pairs[0]["candidate_0"]["text_sha256"] = hashlib.sha256(b"").hexdigest()
        hashes = {name: "a" * 64 for name in (
            "run_manifest_sha256", "best_adapter_weights_sha256", "adapter_config_sha256",
            "sft_release_manifest_sha256", "tokenizer_chat_template_sha256", "d3_data_sha256",
        )}
        provenance = {
            "format_version": 1, "generated_at_utc": "2026-12-01T10:00:00+00:00",
            "purpose": "main DPO independent human review", "calibration_only": False,
            "not_dpo": False, "not_sft": True, "rubric_version": d4.RUBRIC_VERSION,
            "generator_sha256": "b" * 64, "checkpoint": {**hashes, "selected_epoch": 1,
                "model": {"id": "Qwen/Qwen2.5-1.5B-Instruct", "revision": "989aa7980e4cf806f80c7fef2b1adb7bc71aa306"}},
            "generation_config": {"draws_per_prompt": 2, "do_sample": True, "num_beams": 1,
                                  "max_new_tokens_per_candidate": 10, "temperature": 0.7, "top_p": 0.9, "seed": 7},
            "release": {"manifest_sha256": d4.sha_file(release / "manifest.json"), "dataset_version": "fake-d2-v1",
                        "selected_split": "train+validation", "excluded": ["holdout", "USER_TEST", "calibration"],
                        "excluded_pilot_train_manifest_sha256": "c" * 64},
            "display_randomization": {"permutation_seed": 9, "balanced_per_sheet": True, "sheet_identities_are_not_recorded": True},
            "sheets": {}, "pairs": pairs,
        }
        for index, name in enumerate(("phieu-01.csv", "phieu-02.csv")):
            provenance["sheets"][name] = {"sha256": d4.sha_bytes(d4._blank_sheet_bytes(pairs, index, main=True)), "contains_seeds_or_identity": False}
        provenance_path = root / "batch-provenance.private.json"
        provenance_path.write_bytes(d4.canonical_json(provenance))
        sheets = []
        for index, name in enumerate(("phieu-01.csv", "phieu-02.csv")):
            path = root / name
            with path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=d4.SHEET_FIELDS)
                writer.writeheader()
                for pair in pairs:
                    row = d4._expected_sheet_row(pair, pair["display_maps"][index], main=True)
                    row.update({"rater_id": "RaterOne" if index == 0 else "RaterTwo", "label_raw": "A",
                                "reason_codes": "supported_claims", "reason_text": "synthetic factual rationale",
                                "blocking_issue": "none", "attestation": "wrong" if bad_attestation else d4.ATTESTATION,
                                "started_at": "2026-12-01T10:00:00+00:00", "submitted_at": "2026-12-01T10:01:00+00:00"})
                    writer.writerow(row)
            sheets.append(path)
        return release, provenance_path, sheets[0], sheets[1], d4.sha_file(provenance_path)

    def test_releases_500_train_and_validation_with_trainer_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            release, provenance, sheet_one, sheet_two, provenance_sha = self._build(root, 500, 1)
            lock = root / "private-lock"
            self.assertEqual(d4.main(["lock", "--provenance", str(provenance), "--provenance-sha256", provenance_sha,
                                      "--d2-release", str(release), "--sheets", str(sheet_one), str(sheet_two), "--output", str(lock)]), 0)
            agreement = json.loads((lock / "agreement-pre-adjudication.private.json").read_text(encoding="utf-8"))
            self.assertEqual(agreement["kappa"], 1.0)
            adjudications = root / "adjudications.csv"
            adjudications.write_text("pair_id,adjudication_label,adjudicator_id,adjudicated_at,adjudication_reason\n", encoding="utf-8")
            trainer = root / "trainer"
            self.assertEqual(d4.main(["release", "--lock-dir", str(lock), "--lock-manifest-sha256", d4.sha_file(lock / "lock-manifest.private.json"),
                                      "--adjudications", str(adjudications), "--output", str(trainer)]), 0)
            manifest = json.loads((trainer / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "dpo_ready")
            self.assertEqual(set(manifest["files"]), {"train.jsonl", "validation.jsonl"})
            self.assertEqual(manifest["release_manifest_sha256"], d4.sha_file(release / "manifest.json"))
            self.assertEqual(manifest["adjudications_sha256"], d4.sha_file(adjudications))
            train = [json.loads(line) for line in (trainer / "train.jsonl").read_text(encoding="utf-8").splitlines()]
            validation = [json.loads(line) for line in (trainer / "validation.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual((len(train), len(validation)), (500, 1))
            self.assertEqual(set(train[0]), {"pair_id", "qa_id", "procedure_family_id", "split", "prompt_text", "chosen", "rejected"})
            checked_manifest, checked_splits = validate_release(trainer)
            self.assertEqual(checked_manifest["status"], "dpo_ready")
            self.assertEqual((len(checked_splits["train"]), len(checked_splits["validation"])), (500, 1))

    def test_refuses_missing_independence_attestation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            release, provenance, sheet_one, sheet_two, provenance_sha = self._build(root, 1, 1, bad_attestation=True)
            self.assertEqual(d4.main(["lock", "--provenance", str(provenance), "--provenance-sha256", provenance_sha,
                                      "--d2-release", str(release), "--sheets", str(sheet_one), str(sheet_two), "--output", str(root / "lock")]), 2)

    def test_empty_generated_candidate_can_lock_for_invalid_review(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            release, provenance, sheet_one, sheet_two, provenance_sha = self._build(
                root, 1, 1, empty_first_candidate=True,
            )
            self.assertEqual(d4.main(["lock", "--provenance", str(provenance), "--provenance-sha256", provenance_sha,
                                      "--d2-release", str(release), "--sheets", str(sheet_one), str(sheet_two),
                                      "--output", str(root / "lock")]), 0)

    def test_dispute_template_round_trips_to_documented_adjudication_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            release, provenance, sheet_one, sheet_two, provenance_sha = self._build(root, 1, 1)
            with sheet_two.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            rows[0]["label_raw"] = "B"
            with sheet_two.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=d4.SHEET_FIELDS)
                writer.writeheader()
                writer.writerows(rows)
            lock = root / "lock"
            self.assertEqual(d4.main(["lock", "--provenance", str(provenance), "--provenance-sha256", provenance_sha,
                                      "--d2-release", str(release), "--sheets", str(sheet_one), str(sheet_two),
                                      "--output", str(lock)]), 0)
            with (lock / "disputes.private.csv").open("r", encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                self.assertEqual(tuple(reader.fieldnames or ()), ("pair_id", "adjudication_label", "adjudicator_id", "adjudicated_at", "adjudication_reason"))
                disputes = list(reader)
            self.assertEqual(len(disputes), 1)
            disputes[0].update({"adjudication_label": "candidate_0", "adjudicator_id": "Adjudicator",
                                "adjudicated_at": "2026-12-01T10:02:00+00:00", "adjudication_reason": "synthetic adjudication"})
            adjudications = root / "adjudications.csv"
            with adjudications.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=tuple(disputes[0]))
                writer.writeheader()
                writer.writerows(disputes)
            self.assertEqual(d4.main(["release", "--lock-dir", str(lock), "--lock-manifest-sha256",
                                      d4.sha_file(lock / "lock-manifest.private.json"), "--adjudications", str(adjudications),
                                      "--output", str(root / "trainer")]), 2)

    def test_reports_undefined_kappa_when_expected_agreement_is_one(self):
        rating = {"label_normalized": "candidate_0"}
        report = d4._agreement([
            {"rater_1": rating, "rater_2": rating, "independent_agreement": "agree_winner"},
        ])
        self.assertEqual(report["kappa"], "undefined (p_e = 1)")

    def test_sheet_text_prefixes_formula_but_not_plain_text(self):
        self.assertEqual(d4.sheet_text(" =formula"), "' =formula")
        self.assertEqual(d4.sheet_text("fake text"), "fake text")


if __name__ == "__main__":
    unittest.main()
