"""Fixtures chỉ dùng trong unit test: tách biệt với dữ liệu và nhãn nghiên cứu."""
import csv
import json
import tempfile
import unittest
from pathlib import Path

from scripts.generate_d4_pairs import publish_batch, rolling_groups, select_prompts


def row(key, text, split='train'):
    return dict(qa_id=key, question_text=text, split=split, citation_rendering='Nguồn: mục 2',
                citation_span_ids=['S'], record_version='1', procedure_family_id=split)


class GenerationTests(unittest.TestCase):
    def test_pilot_prompt_excluded_even_with_new_id_and_case(self):
        pilot = {'train': [row('old', 'Câu hỏi mẫu')]}
        splits = {'train': [row('new', '  CÂU HỎI   MẪU'), row('other', 'Câu thứ hai')],
                  'validation': [row('v', 'Câu validation', 'validation')]}
        self.assertEqual([r['qa_id'] for r in select_prompts(splits, pilot, 1, 1, 41)], ['other','v'])
        with self.assertRaisesRegex(ValueError, 'chỉ còn 1'):
            select_prompts(splits, pilot, 2, 1, 41)
        splits['validation'] = [row('v2', 'câu thứ HAI', 'validation')]
        with self.assertRaisesRegex(ValueError, 'Trùng prompt'):
            select_prompts(splits, pilot, 1, 1, 41)

    def test_resume_starts_at_next_whole_lot_without_reusing_prompts(self):
        rows = [row(str(i), f'Thủ tục {i}') for i in reversed(range(5))]
        pilot = {'train': []}
        lots = rolling_groups(rows, pilot, 2, 1)
        self.assertEqual([[r['qa_id'] for r in chunk] for _, chunk in lots], [['0','1'],['2','3'],['4']])
        self.assertEqual(rolling_groups(rows, pilot, 2, 2), lots[1:])
        for bad_rows, size, first in [(rows, 0, 1), (rows, 2, 4), (rows + [row('x',' Thủ tục 1 ')], 2, 1),
                                      ([row('v','Câu giữ lại','validation')], 2, 1)]:
            with self.assertRaises(ValueError):
                rolling_groups(bad_rows, pilot, size, first)

    def test_blinded_sheet_matches_per_rater_map_not_canonical_order(self):
        inputs = [row(str(i), f'Test {i}') for i in range(4)]
        def sample(question, seeds):
            return [{'text': f'=1+1 {question}'}, {'text': f'Khác: {question}'}]
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / 'batch'
            publish_batch(out, inputs, sample, {}, 43)
            pairs = json.loads((out/'batch-provenance.private.json').read_text(encoding='utf8'))['pairs']
            for j in range(2):
                with (out/f'phieu-0{j+1}.csv').open(encoding='utf-8-sig',newline='') as stream:
                    sheets = list(csv.DictReader(stream))
                self.assertEqual(len(sheets), len(pairs))
                self.assertEqual(sum(p['display_maps'][j]['A']=='candidate_0' for p in pairs),2)
                for r,p in zip(sheets,pairs,strict=True):
                    self.assertEqual(r['pair_code'],p['pair_code'])
                    for side in 'AB':
                        raw = p[p['display_maps'][j][side]]['text']
                        self.assertEqual(r['answer_'+side], ("'" if raw.startswith('=') else '')+raw)
                    self.assertFalse(r['label_raw'])
                    self.assertNotIn('display_maps',r)
            with self.assertRaises(FileExistsError):
                publish_batch(out, inputs, sample, {}, 43)
