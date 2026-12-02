"""Synthetic rolling-lock tests; no fixture is a human preference label."""
from __future__ import annotations

import csv
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from scripts import prepare_d4_preferences as d4
from src.d4_rolling import content_sha


class RollingLockTest(unittest.TestCase):
    def _qa(self, number: int) -> dict:
        question = f"Câu hỏi rolling tổng hợp {number}?"
        return {
            "qa_id": str(uuid4()), "record_version": "1", "dataset_version": "d2-official-main-b03",
            "split": "train", "scope_group": "hanoi-ho-tich-chung-thuc", "procedure_family_id": f"rolling-{number}",
            "question_text": question, "question_origin": "authoring", "language": "vi",
            "answer_text": f"Trả lời tổng hợp {number}. [Tài liệu, Mục {number}]",
            "citation_span_ids": [f"SPAN-{number}"], "citation_rendering": f"Tài liệu, Mục {number}: https://example.test/{number}",
            "source_version_ids": ["source-v1"],
            "claim_coverage": [{"claim_text": f"Trả lời tổng hợp {number}.", "source_span_id": f"SPAN-{number}", "status": "human_reviewed"}],
            "label_status": "approved", "provenance": {"method": "curated_claim_recipe", "recipe_key": f"rolling-{number}", "author_type": "human"},
        }

    def _pair(self, number: int, qa: dict) -> dict:
        def candidate(text: str) -> dict:
            return {"candidate_id": str(uuid4()), "text": text, "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                    "seed": number, "generated_tokens": 4, "ended_with_eos": True, "hit_max_new_tokens": False}
        return {
            "pair_id": str(uuid4()), "pair_code": f"R{number:04d}", "pair_version": d4.PAIR_VERSION,
            "status": "pending", "not_counted_toward_dpo_500": False, "qa_id": qa["qa_id"],
            "qa_record_version": qa["record_version"], "split": "train", "procedure_family_id": qa["procedure_family_id"],
            "prompt_text": qa["question_text"], "source_locator": qa["citation_rendering"], "source_span_ids": qa["citation_span_ids"],
            "d2_content_sha256": content_sha(qa), "candidate_0": candidate(f"candidate zero {number}"),
            "candidate_1": candidate(f"candidate one {number}"), "display_maps": [],
        }

    def _rolling_batch(self, root: Path, *, tamper_content_sha: bool = False) -> tuple[Path, Path, Path, Path, str, dict]:
        d2 = root / "rolling-d2"
        d2.mkdir()
        (d2 / "manifest.json").write_bytes(d4.canonical_json({"placeholder": "pinned only"}))
        qas = [self._qa(1), self._qa(2)]
        pairs = [self._pair(number, qa) for number, qa in enumerate(qas, 1)]
        for index, pair in enumerate(pairs):
            first = "candidate_0" if index == 0 else "candidate_1"
            pair["display_maps"] = [{"A": first, "B": "candidate_1" if first == "candidate_0" else "candidate_0"}] * 2
        if tamper_content_sha:
            pairs[0]["d2_content_sha256"] = "0" * 64
        checkpoint_hashes = {name: "a" * 64 for name in ("run_manifest_sha256", "best_adapter_weights_sha256", "adapter_config_sha256", "sft_release_manifest_sha256", "tokenizer_chat_template_sha256", "d3_data_sha256")}
        provenance = {
            "format_version": 1, "generated_at_utc": "2026-12-01T10:00:00+00:00", "purpose": "rolling independent review",
            "calibration_only": False, "not_dpo": False, "not_sft": True, "rolling_review_only": True,
            "rubric_version": d4.RUBRIC_VERSION, "generator_sha256": "b" * 64,
            "checkpoint": {**checkpoint_hashes, "selected_epoch": 1, "model": {"id": "Qwen/Qwen2.5-1.5B-Instruct", "revision": "989aa7980e4cf806f80c7fef2b1adb7bc71aa306"}},
            "generation_config": {"draws_per_prompt": 2, "do_sample": True, "num_beams": 1, "max_new_tokens_per_candidate": 10, "temperature": 0.7, "top_p": 0.9, "seed": 7},
            "release": {"manifest_sha256": d4.sha_file(d2 / "manifest.json"), "dataset_version": "d2-official-main-b03", "selected_split": "train", "excluded": ["holdout", "USER_TEST", "calibration"], "excluded_pilot_train_manifest_sha256": d4.PILOT_RELEASE_SHA},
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
            with path.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=d4.SHEET_FIELDS)
                writer.writeheader()
                for pair in pairs:
                    row = d4._expected_sheet_row(pair, pair["display_maps"][index], main=True)
                    row.update({"rater_id": "RaterOne" if index == 0 else "RaterTwo", "label_raw": "A", "reason_codes": "supported_claims", "reason_text": "synthetic rationale", "blocking_issue": "none", "attestation": d4.ATTESTATION, "started_at": "2026-12-01T10:00:00+00:00", "submitted_at": "2026-12-01T10:01:00+00:00"})
                    writer.writerow(row)
            sheets.append(path)
        manifest = {"status": "rolling_review_only", "dataset_version": "d2-official-main-b03"}
        rolling_rows = [{
            "qa_id": qa["qa_id"], "record_version": qa["record_version"], "question_text": qa["question_text"],
            "split": qa["split"], "procedure_family_id": qa["procedure_family_id"], "citation_rendering": qa["citation_rendering"],
            "citation_span_ids": qa["citation_span_ids"], "d2_content_sha256": content_sha(qa),
        } for qa in qas]
        return d2, provenance_path, sheets[0], sheets[1], d4.sha_file(provenance_path), (manifest, {"train": rolling_rows, "validation": []})

    def test_rolling_lock_uses_loader_preserves_content_pin_and_cannot_release_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            d2, provenance, first, second, provenance_sha, loaded = self._rolling_batch(root)
            lock = root / "lock"
            with patch("src.d4_rolling.load_rolling", return_value=loaded) as loader:
                self.assertEqual(d4.main(["lock", "--provenance", str(provenance), "--provenance-sha256", provenance_sha,
                                          "--d2-release", str(d2), "--sheets", str(first), str(second), "--output", str(lock)]), 0)
            loader.assert_called_once_with(d2)
            labels = json.loads((lock / "label-lock.private.json").read_text(encoding="utf-8"))
            self.assertTrue(labels["rolling_review_only"])
            self.assertEqual(labels["pairs"][0]["d2_content_sha256"], loaded[1]["train"][0]["d2_content_sha256"])
            adjudications = root / "adjudications.csv"
            adjudications.write_text("pair_id,adjudication_label,adjudicator_id,adjudicated_at,adjudication_reason\n", encoding="utf-8")
            self.assertEqual(d4.main(["release", "--lock-dir", str(lock), "--lock-manifest-sha256", d4.sha_file(lock / "lock-manifest.private.json"), "--adjudications", str(adjudications), "--output", str(root / "forbidden")]), 2)

    def test_rolling_lock_rejects_pair_with_wrong_content_pin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            d2, provenance, first, second, provenance_sha, loaded = self._rolling_batch(root, tamper_content_sha=True)
            with patch("src.d4_rolling.load_rolling", return_value=loaded):
                self.assertEqual(d4.main(["lock", "--provenance", str(provenance), "--provenance-sha256", provenance_sha,
                                          "--d2-release", str(d2), "--sheets", str(first), str(second), "--output", str(root / "lock")]), 2)


if __name__ == "__main__":
    unittest.main()
