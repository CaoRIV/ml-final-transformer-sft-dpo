import json
import unittest

from scripts.evaluate_d5_demo import CASES, score, summarize


class DemoScoringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = {row['id']: row for row in json.loads(CASES.read_bytes())['cases']}

    def test_only_exact_named_source_is_detected(self):
        case = self.cases['copy-after-15']
        text = 'Trả vào ngày làm việc tiếp theo.'
        self.assertTrue(score(case, text + ' [1]', truncated=False)['expected_markers'])
        self.assertFalse(score(case, text + ' [1]', truncated=False)['named_source_marker'])
        self.assertTrue(score(case, text + ' 387/QĐ-TTPVHCC.', truncated=False)['named_source_marker'])

    def test_fee_cap_conflict_and_no_false_assessment(self):
        case = self.cases['copy-fee-cap']
        self.assertTrue(score(case, 'Tối đa là 250.000 đồng/bản.', truncated=False)['number_review_flag'])
        self.assertFalse(score(case, 'Tối đa thu 200.000 đồng/bản.', truncated=False)['number_review_flag'])
        result = score(case, 'Tối đa 1.200.000 đồng.', truncated=False)
        self.assertFalse(result['expected_markers'])
        self.assertIsNone(score(case, 'Mức tối đa ... đồng.', truncated=False)['number_review_flag'])
        self.assertIsNone(score(case, 'Cần kiểm thêm.', truncated=False)['number_review_flag'])

    def test_truncated_excluded_from_marker_denominator(self):
        case = self.cases['outside-driver']
        good = score(case, 'Nội dung này nằm ngoài phạm vi hỗ trợ.', truncated=False)
        truncated = score(case, 'Nội dung này nằm ngoài phạm vi', truncated=True)
        empty = score(case, ' ', truncated=False)
        counts = summarize([{'model': 'base', 'group': case['group'], 'checks': x}
                            for x in (good, truncated, empty)])['base'][case['group']]
        self.assertEqual((counts['total'], counts['complete'], counts['truncated'], counts['empty']), (3, 1, 1, 1))
        self.assertEqual((counts['expected_markers_hits'], counts['expected_markers_assessed']), (1, 1))
