from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import d4_synthetic as synthetic
from scripts.d4_synthetic import select_references


class SyntheticPreferencesTest(unittest.TestCase):
    def test_rejects_reference_from_another_version(self):
        row = {"qa_id": "q", "split": "train", "answer_text": "v1"}
        rolling = [{**row, "d2_content_sha256": "0" * 64}]
        with self.assertRaisesRegex(ValueError, "phiên bản"):
            select_references(rolling, [row])

    def test_collect_prefers_answer_matching_reference_and_resumes_without_sampling(self):
        rows = [{"qa_id": split, "split": split, "question_text": "Q", "answer_text": "Nộp giấy tờ trong 03 ngày."}
                for split in ("train", "validation")]
        correct = "Nộp giấy tờ trong 3 ngày."
        sample = lambda question, seeds: [{"text": text, "hit_max_new_tokens": False}
                                          for text in ("Nộp giấy tờ trong 30 ngày.", correct)]
        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(output=Path(tmp) / "result", manifest_sha256="a"*64, seed=41, sft_run=Path(tmp))
            with patch.object(synthetic.generation, "load_sampling_model", return_value=(None, None)), \
                    patch.object(synthetic.generation, "make_sampler", return_value=sample):
                splits, counts = synthetic.collect(args, rows, {}, {}, {})
            self.assertEqual(splits["train"][0]["chosen"], correct)
            self.assertEqual(splits["validation"][0]["label_source"], synthetic.STATUS)
            self.assertEqual(counts["train"]["accepted"], 1)
            with patch.object(synthetic.generation, "load_sampling_model", side_effect=AssertionError):
                self.assertEqual(synthetic.collect(args, rows, {}, {}, {}), (splits, counts))

    def test_duplicate_truncated_and_empty_are_rejected(self):
        row = {"qa_id": "q", "split": "train"}
        first = {"text": "abc", "hit_max_new_tokens": False}
        for second, reason in [(first, "duplicate"),
                               ({"text": "abc x", "hit_max_new_tokens": True}, "truncated"),
                               ({"text": " ", "hit_max_new_tokens": False}, "empty")]:
            result = synthetic.label(row, [first, second])
            self.assertIsNone(result["winner"])
            self.assertEqual(result["reason"], reason)

    def test_reference_score_is_position_invariant_and_does_not_break_ties(self):
        row = {"qa_id": "q", "split": "validation", "answer_text": "Thời hạn là 03 ngày làm việc [1]."}
        def candidate(text):
            return {"text": text, "hit_max_new_tokens": False}
        good = candidate("Thời hạn là 3 ngày làm việc [2].")
        bad = candidate("Thời hạn là 30 ngày làm việc [1].")
        forward = synthetic.label(row, [good, bad])
        reverse = synthetic.label(row, [bad, good])
        self.assertEqual((forward["winner"], reverse["winner"]), (0, 1))
        self.assertEqual(forward["scores"], reverse["scores"][::-1])
        self.assertEqual(forward["scores"][1]["unsupported_quantities"], ["30 ngày làm việc"])
        self.assertEqual(synthetic.label(row, [good, candidate("Thời hạn là 03 ngày làm việc.")])["reason"], "score_tie")
        self.assertEqual(synthetic.label(row, [candidate("Thời hạn"), candidate("Hoàn toàn ngoài lề")])["reason"],
                         "accepted")
        self.assertEqual(synthetic.label(row, [candidate("ngày"), candidate("ngoài lề")])["reason"],
                         "low_reference_alignment")
