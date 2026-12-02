"""Sinh cặp chính D.4 bằng adapter SFT thật; không đọc phiếu chấm hoặc USER_TEST."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import random
import secrets
import sys
import unicodedata
from datetime import datetime, timezone
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import train_d3_sft as sft
from scripts.prepare_d4_preferences import SHEET_FIELDS, sheet_text
from src.d3_data import SYSTEM_PROMPT, load_release
from src.d4_rolling import load_rolling

PILOT_SHA = '73771db3ea89245114009d7bc0488966f83382606db16c2573545480ff97af74'
RUBRIC = 'dpo-preference-rubric-v1'
VERSION = 'd4-main-v1'


def text_key(text):
    return ' '.join(unicodedata.normalize('NFC', text).casefold().split())


def select_prompts(splits, pilot, train_count, val_count, seed):
    """Giữ split D.2, không tái dùng prompt train của pilot (kể cả 10 câu hiệu chuẩn)."""
    if train_count <= 0 or val_count <= 0:
        raise ValueError('Số cặp cần dương ở cả hai split.')
    skip_ids = {r['qa_id'] for r in pilot['train']}
    skip_text = {text_key(r['question_text']) for r in pilot['train']}
    seen = set()
    selected = []
    for split, count in [('train', train_count), ('validation', val_count)]:
        rows = []
        for row in splits[split]:
            key = text_key(row['question_text'])
            if row['qa_id'] in skip_ids or key in skip_text:
                continue
            if key in seen:
                raise ValueError('Trùng prompt trong/giữa các split; rà lại release D.2.')
            seen.add(key)
            rows.append(row)
        if count > len(rows):
            raise ValueError(f'{split}: yêu cầu {count} prompt khác nhau nhưng chỉ còn {len(rows)} sau loại pilot.')
        rows.sort(key=lambda r: hashlib.sha256(f"{seed}:{r['qa_id']}".encode()).digest())
        selected.extend(rows[:count])
    return selected


def release_inputs(path, expected_sha):
    if {p.name for p in path.iterdir()} != {'manifest.json', 'train.jsonl', 'validation.jsonl'}:
        raise ValueError(f'{path}: chỉ gắn gói D.2 tối giản, không gắn kho hồ sơ/khảo sát.')
    if sft._sha256_file(path / 'manifest.json') != expected_sha:
        raise ValueError('SHA-256 manifest khác bản nhóm cho phép.')
    return load_release(path)


def checkpoint_info(run_dir, main_sha, pilot, main):
    def read(name):
        return json.loads((run_dir / name).read_text(encoding='utf-8'))
    run = read('run_manifest.json')
    selection = read('best_adapter/selection.json')
    epoch = selection['epoch']
    if type(epoch) is not int or epoch < 1 or read('summary.json')['best_epoch'] != epoch:
        raise ValueError('Không xác nhận được epoch được chọn của SFT.')
    ident = run['release']['manifest_sha256']
    if ident not in (PILOT_SHA, main_sha) or run['release']['manifest'] != (main if ident == main_sha else pilot):
        raise ValueError('Adapter phải từ release-01 hoặc đúng release chính được chỉ định.')
    if any(main['family_splits'].get(f) == 'validation' for f,s in run['release']['manifest']['family_splits'].items() if s == 'train'):
        raise ValueError('Họ thủ tục train của SFT sinh cặp đã lọt vào validation DPO.')
    model = {'id': sft.MODEL_ID, 'revision': sft.MODEL_REVISION}
    adapter = run_dir / 'best_adapter'
    prompt_sha = sft._sha256_file(ROOT / 'src/d3_data.py')
    if run['model'] != model or run['source']['src/d3_data.py'] != prompt_sha or read('best_adapter/adapter_config.json')['base_model_name_or_path'] != model['id']:
        raise ValueError('Sai revision model, adapter hoặc mã prompt SFT.')
    ck = read(f'checkpoints/epoch-{epoch:04d}/checkpoint_manifest.json')
    identity = hashlib.sha256(sft._stable_json(sft._run_identity(run))).hexdigest()
    if ck['complete'] is not True or ck['epoch'] != epoch or ck['run_manifest_sha256'] != identity:
        raise ValueError('Checkpoint epoch đã chọn không khớp run SFT.')
    hashes = {name: sft._sha256_file(adapter / name) for name in ('adapter_model.safetensors','adapter_config.json')}
    if any(ck['files']['adapter/' + name] != digest for name,digest in hashes.items()):
        raise ValueError('best_adapter không khớp checkpoint epoch đã chọn.')
    return run, {'run_manifest_sha256': sft._sha256_file(run_dir / 'run_manifest.json'),
                 'best_adapter_weights_sha256': hashes['adapter_model.safetensors'], 'adapter_config_sha256': hashes['adapter_config.json'],
                 'selected_epoch': epoch, 'model': model, 'sft_release_manifest_sha256': ident,
                 'tokenizer_chat_template_sha256': run['tokenizer']['chat_template_sha256'], 'd3_data_sha256': prompt_sha}


def load_sampling_model(run_dir, run):
    os.environ['HF_HUB_DISABLE_TELEMETRY'] = '1'
    sft._require_training_dependencies()
    import torch
    from transformers import AutoTokenizer, AutoModelForCausalLM, BitsAndBytesConfig
    from peft import PeftModel
    if not torch.cuda.is_available():
        raise RuntimeError('Cần GPU cho sinh cặp; dùng --check-only trên CPU.')
    model_args = {'revision': sft.MODEL_REVISION, 'trust_remote_code': False}
    tokenizer = AutoTokenizer.from_pretrained(sft.MODEL_ID, **model_args, use_fast=True)
    if hashlib.sha256(tokenizer.chat_template.encode()).hexdigest() != run['tokenizer']['chat_template_sha256']:
        raise ValueError('Chat template không khớp SFT.')
    quant = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type='nf4', bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=torch.float16)
    base = AutoModelForCausalLM.from_pretrained(sft.MODEL_ID, **model_args, dtype=torch.float16, use_safetensors=True, quantization_config=quant, device_map={'': 0})
    model = PeftModel.from_pretrained(base, str(run_dir / 'best_adapter'), is_trainable=False, local_files_only=True).eval()
    return model, tokenizer


def make_sampler(model, tokenizer, run, config):
    import torch

    @torch.inference_mode()
    def sample(question, seeds):
        ids = tokenizer.apply_chat_template([{'role':'system','content':SYSTEM_PROMPT},{'role':'user','content':question}], tokenize=True, add_generation_prompt=True, return_tensors='pt').to(model.device)
        budget = min(config['max_new_tokens_per_candidate'], run['config']['max_length'] - ids.shape[1])
        if budget < 1:
            raise ValueError('Prompt không còn chỗ cho đáp án; không tự cắt prompt.')
        candidates = []
        mask = torch.ones_like(ids)
        for seed in seeds:
            torch.manual_seed(seed)
            output = model.generate(input_ids=ids, attention_mask=mask, max_new_tokens=budget, do_sample=True, num_beams=1,
                                    temperature=config['temperature'], top_p=config['top_p'], eos_token_id=tokenizer.eos_token_id, pad_token_id=tokenizer.pad_token_id)
            tail = output[0, ids.shape[1]:]
            text = tokenizer.decode(tail, skip_special_tokens=True).strip()
            eos = bool(tail.numel() and tail[-1].item() == tokenizer.eos_token_id)
            candidates.append({'candidate_id':str(uuid4()), 'text':text, 'text_sha256':hashlib.sha256(text.encode()).hexdigest(),
                               'seed':seed, 'generated_tokens':int(tail.numel()), 'ended_with_eos':eos, 'hit_max_new_tokens':not eos and tail.numel() == budget})
        return candidates
    return sample


def load_sampler(run_dir, run, config):
    return make_sampler(*load_sampling_model(run_dir, run), run, config)


def rolling_groups(rows, pilot, size, first):
    if size <= 0 or first <= 0:
        raise ValueError('Kích thước và số thứ tự lô phải dương.')
    excluded_ids = {r['qa_id'] for r in pilot['train']}
    excluded_text = {text_key(r['question_text']) for r in pilot['train']}
    rows = sorted(rows, key=lambda r: r['qa_id'])
    for row in rows:
        key = text_key(row['question_text'])
        if row['split'] != 'train' or row['qa_id'] in excluded_ids or key in excluded_text:
            raise ValueError('Lô cuốn chiếu chứa câu pilot, câu trùng hoặc không thuộc train.')
        excluded_ids.add(row['qa_id'])
        excluded_text.add(key)
    start = (first - 1) * size
    if start >= len(rows):
        raise ValueError('Lô bắt đầu vượt quá số câu đủ điều kiện.')
    return [(i // size + 1, rows[i:i + size]) for i in range(start, len(rows), size)]


def publish_batch(out, rows, sample, provenance, seed):
    def populate(dest):
        flip_seed = secrets.randbits(63)
        maps = []
        for sheet in range(2):
            perm = sorted(range(len(rows)), key=lambda i: hashlib.sha256(f'{flip_seed}:{sheet}:{i}'.encode()).digest())
            maps.append(set(perm[:len(rows)//2]))
        pairs, sheets = [], [[], []]
        for i, row in enumerate(rows):
            rng = random.Random(f"{seed}:{row['qa_id']}")
            candidates = sample(row['question_text'], (rng.getrandbits(63), rng.getrandbits(63)))
            code = f'P{i+1:04d}'
            pair = {'pair_id':str(uuid4()), 'pair_code':code, 'pair_version':VERSION, 'status':'pending',
                    'not_counted_toward_dpo_500':False, 'qa_id':row['qa_id'], 'qa_record_version':row['record_version'],
                    'split':row['split'], 'procedure_family_id':row['procedure_family_id'], 'prompt_text':row['question_text'],
                    'source_locator':row['citation_rendering'], 'source_span_ids':row['citation_span_ids'],
                    'candidate_0':candidates[0], 'candidate_1':candidates[1], 'display_maps':[]}
            if provenance.get('rolling_review_only'):
                pair['d2_content_sha256'] = row['d2_content_sha256']
            for j, sheet_rows in enumerate(sheets):
                a = 0 if i in maps[j] else 1
                pair['display_maps'].append({'A':f'candidate_{a}','B':f'candidate_{1-a}'})
                sheet_rows.append({'pair_code':code, 'pair_version':VERSION, 'rubric_version':RUBRIC,
                                   'prompt_text':sheet_text(pair['prompt_text']), 'source_locator':sheet_text(pair['source_locator']),
                                   'answer_A':sheet_text(candidates[a]['text']), 'answer_B':sheet_text(candidates[1-a]['text'])})
            pairs.append(pair)
            if (i + 1) % 25 == 0:
                print(f'{i+1}/{len(rows)} cặp đã sinh', flush=True)
        files = {}
        for j, sheet_rows in enumerate(sheets, 1):
            path = dest / f'phieu-0{j}.csv'
            with path.open('x', encoding='utf-8-sig', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=SHEET_FIELDS)
                writer.writeheader()
                writer.writerows(sheet_rows)
            files[path.name] = {'sha256':sft._sha256_file(path), 'contains_seeds_or_identity':False}
        sft._atomic_json(dest/'batch-provenance.private.json', {**provenance, 'pairs':pairs, 'sheets':files,
                         'display_randomization':{'permutation_seed':flip_seed, 'balanced_per_sheet':True, 'sheet_identities_are_not_recorded':True}})
    if out.exists():
        raise FileExistsError(f'Không ghi đè {out}')
    sft._atomic_directory(out, populate)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('release','pilot-release','sft-run','output'):
        parser.add_argument('--'+arg, type=Path, required=True)
    parser.add_argument('--manifest-sha256', required=True, help='SHA manifest release chính đã được nhóm cho phép dùng')
    parser.add_argument('--train-count', type=int, help='Lô chính: mặc định 700')
    parser.add_argument('--rolling', action='store_true', help='Chỉ sinh từng lô chấm; không phát hành dữ liệu huấn luyện')
    parser.add_argument('--chunk-size', type=int, default=20)
    parser.add_argument('--first-chunk', type=int, default=1)
    parser.add_argument('--exclude-rolling', nargs='+', type=Path, default=[], help='Lô chính: bỏ qua các câu trong các gói cuốn chiếu này')
    parser.add_argument('--validation-count', type=int, help='Mặc định lấy tối đa 50 câu của split validation đã khóa')
    parser.add_argument('--seed', type=int, default=41)
    parser.add_argument('--check-only', action='store_true')
    args = parser.parse_args()
    pilot_manifest, pilot = release_inputs(args.pilot_release, PILOT_SHA)
    if args.rolling:
        if args.train_count is not None or args.validation_count is not None or args.exclude_rolling:
            parser.error('Cuốn chiếu chỉ dùng train trong gói đã chốt, không nhận tùy chọn split của lô chính.')
        if sft._sha256_file(args.release / 'manifest.json') != args.manifest_sha256:
            raise ValueError('Sai SHA-256 manifest cuốn chiếu.')
        main_manifest, splits = load_rolling(args.release)
        groups = [(args.output / f'lot-{n:03d}', rows) for n, rows in
                  rolling_groups(splits['train'], pilot, args.chunk_size, args.first_chunk)]
    else:
        main_manifest, splits = release_inputs(args.release, args.manifest_sha256)
        if main_manifest['status'] != 'main_sft_ready':
            raise ValueError('Lô chính cần main_sft_ready. Dùng chế độ rolling cho gói chấm cuốn chiếu.')
        skip = {'train': list(pilot['train'])}
        for prior in args.exclude_rolling:
            _, prior_splits = load_rolling(prior)
            skip['train'].extend(prior_splits['train'])
        train_count = args.train_count if args.train_count is not None else 700
        val_count = args.validation_count if args.validation_count is not None else min(50, len(splits['validation']))
        groups = [(args.output, select_prompts(splits, skip, train_count, val_count, args.seed))]
    run, checkpoint = checkpoint_info(args.sft_run, args.manifest_sha256, pilot_manifest, main_manifest)
    for output, rows in groups:
        if output.exists():
            raise FileExistsError(f'Đã có {output}; giữ phiếu gốc, không sinh lại các cặp đã phát.')
        print(f'{output.name}: {len(rows)} câu, train={sum(r["split"] == "train" for r in rows)}', flush=True)
    if args.check_only:
        print('Đầu vào hợp lệ; chưa sinh đáp án.')
        return
    config = {'draws_per_prompt':2, 'do_sample':True, 'num_beams':1, 'max_new_tokens_per_candidate':160, 'temperature':0.7, 'top_p':0.9, 'seed':args.seed}
    provenance = {'format_version':1, 'generated_at_utc':datetime.now(timezone.utc).isoformat(), 'purpose':'main DPO independent human review',
                  'calibration_only':False, 'not_dpo':False, 'not_sft':True, 'rubric_version':RUBRIC, 'checkpoint':checkpoint,
                  'generation_config':config, 'generator_sha256':sft._sha256_file(Path(__file__)),
                  'release':{'manifest_sha256':args.manifest_sha256, 'dataset_version':main_manifest['dataset_version'], 'selected_split':'train+validation',
                             'excluded':['holdout','USER_TEST','calibration'], 'excluded_pilot_train_manifest_sha256':PILOT_SHA}}
    if args.rolling:
        provenance['rolling_review_only'] = True
        provenance['purpose'] = 'rolling DPO independent human review; pending final D2 verification'
        provenance['release']['selected_split'] = 'train'
        args.output.mkdir(parents=True, exist_ok=True)
    sample = load_sampler(args.sft_run, run, config)
    for output, rows in groups:
        publish_batch(output, rows, sample, provenance, args.seed)
        print(f'{output}: sẵn sàng giao hai phiếu; SHA-256 provenance = {sft._sha256_file(output / "batch-provenance.private.json")}', flush=True)


if __name__ == '__main__':
    main()
