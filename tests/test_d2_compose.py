"""Composition follows immutable review boundaries, without opening official snapshots."""
import argparse
import json
import tempfile
import unittest
from pathlib import Path

from scripts.prepare_d2_qa import compose, compose_ledger, sha


class ComposeTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        self.args = argparse.Namespace(spec=root / 'spec.json', output=root / 'result.json')
        self.base = {'dataset_version': 'previous', 'family_splits': {'birth': 'train', 'review': 'validation', 'reserved': 'holdout'},
                     'items': [{'key': 'old', 'procedure_family_id': 'birth', 'record_version': '1'},
                               {'key': 'validation-item', 'procedure_family_id': 'review', 'record_version': '1'}]}
        self.spec = {'dataset_version': 'next', 'base_recipes': 'base.json', 'additions': ['extra.json'],
                     'new_train_families': ['marriage'], 'exclude_as_redundant': {'duplicate': 'retained'}}
        self.extra = [{'key': 'duplicate', 'procedure_family_id': 'birth', 'record_version': '1'},
                      {'key': 'retained', 'procedure_family_id': 'birth', 'record_version': '1'}]

    def write_inputs(self):
        for file, value in [('spec.json', self.spec), ('base.json', self.base), ('extra.json', self.extra)]:
            self.args.spec.with_name(file).write_text(json.dumps(value), encoding='utf-8')

    def test_append_without_revisions_inherits_existing_split_and_ignores_redundant_row(self):
        self.write_inputs()
        compose(self.args)
        result = json.loads(self.args.output.read_bytes())
        self.assertEqual(result['family_splits'], {'birth': 'train', 'review': 'validation', 'reserved': 'holdout', 'marriage': 'train'})
        self.assertEqual(result['items'], [*self.base['items'], self.extra[1]])
        with self.assertRaises(FileExistsError):
            compose(self.args)
        self.assertEqual(json.loads(self.args.output.read_bytes()), result)

    def test_defers_a_new_recipe_without_changing_the_base(self):
        self.spec["deferred"] = {"out_of_scope": ["not-in-this-version"]}
        self.extra.append({"key": "not-in-this-version", "procedure_family_id": "marriage", "record_version": "1"})
        self.write_inputs()
        compose(self.args)
        result = json.loads(self.args.output.read_bytes())
        self.assertEqual(result["items"], [*self.base["items"], self.extra[1]])

    def test_cannot_fill_train_from_holdout(self):
        self.extra[1]['procedure_family_id'] = 'reserved'
        self.write_inputs()
        with self.assertRaisesRegex(ValueError, 'không thuộc train'):
            compose(self.args)
        self.assertFalse(self.args.output.exists())

    def test_cannot_exclude_into_nonexistent_retained_recipe(self):
        self.spec['exclude_as_redundant']['duplicate'] = 'absent'
        self.write_inputs()
        with self.assertRaisesRegex(ValueError, 'recipe được giữ'):
            compose(self.args)
        self.assertFalse(self.args.output.exists())


class ComposeLedgerTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        self.parent = root / "parent.json"
        self.args = argparse.Namespace(supplement=root / "supplement.json", output=root / "next.json")
        self.baseline = {
            "audit_version": "original",
            "procedure_families": [
                {"id": "birth", "d1_evidence_ids": ["prior"]},
                {"id": "reserve", "d1_evidence_ids": ["prior"]},
            ],
            "d1_review": {"evidence": [{"evidence_id": "prior", "url": "https://example.org/prior"}]},
        }
        self.raw = json.dumps(self.baseline).encode()
        self.parent.write_bytes(self.raw)
        self.supplement = {
            "audit_version": "new", "base_ledger": self.parent.name, "base_sha256": sha(self.raw),
            "scope_note": "Chỉ thêm nguồn cho khai sinh",
            "evidence": [{"evidence_id": "new", "url": "https://example.org/new"}],
            "family_evidence": {"birth": ["new"]},
        }

    def write_supplement(self):
        self.args.supplement.write_text(json.dumps(self.supplement), encoding="utf-8")

    def test_links_new_evidence_only_to_named_family(self):
        self.write_supplement()
        compose_ledger(self.args)
        ledger = json.loads(self.args.output.read_bytes())
        self.assertEqual(ledger["procedure_families"], [
            {"id": "birth", "d1_evidence_ids": ["prior", "new"]},
            self.baseline["procedure_families"][1],
        ])
        self.assertEqual(self.parent.read_bytes(), self.raw)

    def test_rejects_wrong_parent_or_reused_evidence_id(self):
        self.parent.write_bytes(self.raw + b"\n")
        self.write_supplement()
        with self.assertRaisesRegex(ValueError, "Hash sổ D.1 gốc"):
            compose_ledger(self.args)
        self.parent.write_bytes(self.raw)
        self.supplement["evidence"][0]["evidence_id"] = "prior"
        self.write_supplement()
        with self.assertRaisesRegex(ValueError, "trùng ID"):
            compose_ledger(self.args)
        self.assertFalse(self.args.output.exists())


if __name__ == '__main__':
    unittest.main()
