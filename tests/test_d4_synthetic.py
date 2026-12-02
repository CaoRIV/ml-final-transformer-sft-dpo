from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import d4_synthetic as synthetic
from scripts.d4_synthetic import decide, select_references


class SyntheticPreferencesTest(unittest.TestCase):
    def test_accepts_only_consistent_swapped_decisions(self):
        self.assertEqual(decide("A", "B"), 0)
        self.assertEqual(decide("B", "A"), 1)
        for votes in [("A", "A"), ("B", "B"), ("T", "A"), ("A", ""), ("AA", "B")]:
            self.assertIsNone(decide(*votes))

    def test_rejects_reference_from_another_version(self):
        row = {"qa_id": "q", "split": "train", "answer_text": "v1"}
        rolling = [{**row, "d2_content_sha256": "0" * 64}]
        with self.assertRaisesRegex(ValueError, "phiên bản"):
            select_references(rolling, [row])

    def test_collect_writes_swapped_choice_and_reuses_finished_questions(self):
        rows = [{"qa_id": split, "split": split, "question_text": "Q"} for split in ("train", "validation")]
        sample = lambda question, seeds: [{"text": text, "hit_max_new_tokens": False} for text in ("left", "right")]
        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(output=Path(tmp) / "result", manifest_sha256="a"*64, seed=41, sft_run=Path(tmp))
            with patch.object(synthetic.generation, "load_sampling_model", return_value=(None, None)), \
                    patch.object(synthetic.generation, "make_sampler", return_value=sample), \
                    patch.object(synthetic, "make_judge", return_value=lambda row, a, b: "A" if a == "right" else "B"):
                splits, counts = synthetic.collect(args, rows, {}, {}, {})
            self.assertEqual(splits["train"][0]["chosen"], "right")
            self.assertEqual(splits["validation"][0]["label_source"], synthetic.STATUS)
            self.assertEqual(counts["train"]["accepted"], 1)
            with patch.object(synthetic.generation, "load_sampling_model", side_effect=AssertionError):
                self.assertEqual(synthetic.collect(args, rows, {}, {}, {}), (splits, counts))

    def test_duplicate_and_truncated_skip_judging(self):
        def judge(*args):
            self.fail("Cặp lỗi bị đưa đi chấm")
        row = {"qa_id": "q", "split": "train"}
        first = {"text": "abc", "hit_max_new_tokens": False}
        for second in [first, {"text": "abc x", "hit_max_new_tokens": True}]:
            self.assertIsNone(synthetic.label(row, [first, second], judge)["winner"])
