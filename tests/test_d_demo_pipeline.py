from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts import d4_synthetic, evaluate_d5_demo as evaluate, run_d_kaggle_demo as demo, train_d3_sft as sft
from src import d4_dpo


class DemoAdapterTests(unittest.TestCase):
    def test_requires_complete_matching_checkpoint_and_weights(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            best = root / 'best_adapter'
            checkpoint = root / 'checkpoints/epoch-0001'
            source = checkpoint / 'adapter'
            proof = {'model': {'id': sft.MODEL_ID, 'revision': sft.MODEL_REVISION},
                     'run_manifest_sha256': 'a' * 64, 'best_adapter_weights_sha256': 'b' * 64,
                     'adapter_config_sha256': 'c' * 64, 'selected_epoch': 2, 'tokenizer_chat_template_sha256': 'd' * 64}
            manifest = {'format_version': 1, 'model': proof['model'], 'config': {}, 'source': {},
                        'release': {'manifest_sha256': evaluate.generation.PILOT_SHA, 'trainer_manifest_sha256': 'e' * 64},
                        'tokenizer': {'chat_template_sha256': proof['tokenizer_chat_template_sha256']},
                        'synthetic_experiment': {'label_source': d4_synthetic.STATUS, 'human_ratings': 0, 'dpo_input_ready': True},
                        'sft': {**proof, 'best_adapter_config_sha256': proof['adapter_config_sha256']}}
            sft._atomic_json(root / 'run_manifest.json', manifest)
            sft._atomic_json(root / 'summary.json', {'completed_epochs': 1, 'stopped_early': True, 'best_epoch': 1})
            sft._atomic_json(best / 'selection.json', {'epoch': 1})
            with self.assertRaisesRegex(ValueError, 'chưa hoàn tất'):
                evaluate._dpo_checkpoint(root, proof)
            sft._atomic_json(root / 'summary.json', {'completed_epochs': 2, 'stopped_early': False, 'best_epoch': 1})
            for folder in (source, best):
                sft._atomic_json(folder / 'adapter_config.json', {'base_model_name_or_path': sft.MODEL_ID})
                (folder / 'adapter_model.safetensors').write_bytes(b'test fixture, not weights')
            (checkpoint / 'training_state.pt').write_bytes(b'test state')
            identity = sha256(sft._stable_json(d4_dpo._run_identity(manifest))).hexdigest()
            sft._atomic_json(checkpoint / 'checkpoint_manifest.json', d4_dpo._checkpoint_manifest(checkpoint, 1, identity, {}))
            result, metadata = evaluate._dpo_checkpoint(root, proof)
            self.assertEqual(result, best)
            self.assertEqual(metadata['selected_epoch'], 1)
            with self.assertRaisesRegex(ValueError, 'không khớp đầu vào SFT'):
                evaluate._dpo_checkpoint(root, {**proof, 'selected_epoch': 1})
            (best / 'adapter_model.safetensors').write_bytes(b'changed fixture')
            with self.assertRaisesRegex(ValueError, 'không khớp checkpoint'):
                evaluate._dpo_checkpoint(root, proof)

    def test_report_keeps_unavailable_model_out_of_comparison(self):
        result = {'d4': {'status': 'no_admissible_pairs', 'exit_code': 0, 'label_summary': None},
                  'd5': {'models': list(evaluate.MODELS), 'counts': evaluate.summarize([])}}
        text = demo._report(result)
        self.assertIn('không huấn luyện DPO', text)
        self.assertIn('| base |', text)
        self.assertNotIn('| sft_dpo_pilot |', text)
