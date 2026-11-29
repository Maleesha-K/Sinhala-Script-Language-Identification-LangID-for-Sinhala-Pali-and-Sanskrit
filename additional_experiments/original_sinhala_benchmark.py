"""Benchmark the fine-tuned models on the benchmarks' ORIGINAL Sinhala rows.

Why: stage 02 of the pipeline builds hybrid eval sets in which each
benchmark's own Sinhala-script rows (FLORES+ devtest `sin_Sinh`, WiLI-2018
`sin`) are replaced by our target test split. So the published results never
show how the fine-tuned models treat contemporary Sinhala from those
benchmarks, in particular whether they now mislabel it as Pali or Sanskrit
(reviewer BQqe-W1 / sCoZ-W1 / pqve-W3).

This script is completely separate from the pipeline. It only READS from
data_pipeline/ (cleaned benchmark files, target splits, model checkpoints)
and imports lidpipe for its label mapping and metrics, so predictions are
scored exactly like the paper. It writes nothing under data_pipeline/; all
outputs go to additional_experiments/results/original_sinhala/.

Evaluation sets, per benchmark (CommonLID has no Sinhala rows, so it is skipped):
  sinhala_only     the benchmark's own sin_Sinh rows. Reports Sinhala recall and
                   the false-positive rate into pli_Sinh / san_Sinh / anything else.
  original_11      the benchmark as published, restricted to the 11 scored labels
                   (its own Sinhala rows + the same replay-language rows as the
                   hybrid eval set), so sin_Sinh precision is measured against
                   real distractor languages too.

Run from the repository root with the pipeline's environment:
    data_pipeline/.venv/bin/python additional_experiments/original_sinhala_benchmark.py
Options: --models nllb_lid218,xlmr   --phases target_only,rehearsal
         --with-zero-shot (pretrained bases, as a reference)
         --with-baselines (from-scratch baselines; target-only ones on sinhala_only only)
         --smoke (first 50 rows per set, to check the plumbing)
"""
import argparse
import gc
import json
import math
import os
import sys
import time
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
PIPELINE = REPO / 'data_pipeline'
OUT = HERE / 'results' / 'original_sinhala'
DATA_OUT = HERE / 'data'

os.environ.pop('PIPELINE_SMOKE', None)  # always read the real (non-smoke) pipeline outputs
sys.path.insert(0, str(PIPELINE))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from lidpipe import paths  # noqa: E402
from lidpipe.labels import SCORED, TARGET, canonical_prediction  # noqa: E402
from lidpipe.metrics import per_label, summarise  # noqa: E402

BENCHMARKS = ('flores_plus', 'wili_2018')          # commonlid: no Sinhala rows by design
SOTA = ['nllb_lid218', 'glotlid_v3', 'openlid_v3', 'lid176', 'conlid']
PHASE_DIRS = {'target_only': '02_target_only_sota', 'rehearsal': '03_global_rehearsal_sota'}
BASELINES = ['nb', 'svm', 'logreg', 'xgboost', 'fasttext_scratch', 'char_cnn', 'char_bigru']
SEED = 42

# XLM-R is not produced by the pipeline (deferred model). The paper's XLM-R
# rehearsal model is the LoRA adapter below: papluca base (20 labels) + 5 new
# head rows in this order, restored from the adapter's saved classifier.
XLMR_ADAPTER = PIPELINE / 'models' / 'finetuned' / 'xlm-roberta-base-langid'
XLMR_NEW_LABELS = ['si', 'sa', 'ta', 'bn', 'pi']


# ---------------------------------------------------------------- data

def read_jsonl(path):
    with open(path, encoding='utf-8') as f:
        return [json.loads(line) for line in f]


def build_sets(smoke):
    """Extract the original-Sinhala eval sets from the pipeline's cleaned files
    (read-only) and save copies under additional_experiments/data/."""
    from lidpipe.text import text_sha256
    target_hashes = {}  # leakage check: is a benchmark Sinhala text also in our target data?
    for split in ('train', 'validation', 'test'):
        for r in read_jsonl(paths.TARGET / split / f'{split}.jsonl'):
            target_hashes.setdefault(text_sha256(r['text']), split)

    scored = set(SCORED)
    sets, info = {}, {}
    for name in BENCHMARKS:
        clean = read_jsonl(paths.benchmark_clean(name))
        # Same selection rule as stage 02: scored labels, drop texts ambiguous between two scored labels.
        own = [r for r in clean if r['label'] in scored and not scored & set(r['other_labels'])]
        sinhala = [{**r, 'origin': 'benchmark_original'} for r in own if r['label'] in TARGET]
        replay = [r for r in read_jsonl(paths.benchmark_eval(name)) if r.get('origin') == 'benchmark']

        # Sanity check against the pipeline's own record of what it replaced.
        manifest = json.loads((paths.benchmark_dir(name) / 'manifest.json').read_text(encoding='utf-8'))
        replaced = manifest['summary']['hybrid']['benchmark_rows_replaced']
        got = Counter(r['label'] for r in sinhala)
        if any(got.get(l, 0) != n for l, n in replaced.items()):
            raise SystemExit(f'{name}: extracted {dict(got)} but stage 02 replaced {replaced}')

        overlap = Counter(target_hashes[r['text_sha256']] for r in sinhala if r['text_sha256'] in target_hashes)
        info[name] = {'original_target_label_rows': dict(got),
                      'flagged_rows': sum(1 for r in sinhala if r['flags']),
                      'flag_counts': dict(Counter(f for r in sinhala for f in r['flags'])),
                      'replay_rows': len(replay),
                      'exact_text_overlap_with_target_splits': dict(overlap)}

        if smoke:
            sinhala, replay = sinhala[:50], replay[:50]
        sets[(name, 'sinhala_only')] = sinhala
        sets[(name, 'original_11')] = replay + sinhala
        if not smoke:
            for kind in ('sinhala_only', 'original_11'):
                p = DATA_OUT / name / f'{kind}.jsonl'
                p.parent.mkdir(parents=True, exist_ok=True)
                with open(p, 'w', encoding='utf-8') as f:
                    for r in sets[(name, kind)]:
                        f.write(json.dumps(r, ensure_ascii=False) + '\n')
    return sets, info


# ---------------------------------------------------------------- models

def model_list(args):
    """(display name, phase, loader) for every model to evaluate."""
    from lidpipe import models as M
    from lidpipe import baselines as B
    wanted = set(args.models.split(',')) if args.models else None
    keep = lambda m: wanted is None or m in wanted
    out = []
    if args.with_zero_shot:
        for m in SOTA + ['xlmr']:
            if keep(m):
                out.append((m, 'zero_shot', lambda m=m: M.load(m)))
    for phase in args.phases.split(','):
        for m in SOTA + ['xlmr']:
            d = paths.MODELS / PHASE_DIRS[phase] / m / f'seed{SEED}'
            if keep(m) and (d / 'chosen.json').exists():
                out.append((m, phase, lambda m=m, d=d: M.load(m, d / 'best')))
            elif keep(m) and m != 'xlmr':
                print(f'SKIP {m}/{phase}: no checkpoint at {d}', flush=True)
        # Fall back to the legacy XLM-R adapter only when the pipeline has no XLM-R checkpoint.
        if (paths.MODELS / PHASE_DIRS[phase] / 'xlmr' / f'seed{SEED}' / 'chosen.json').exists():
            pass
        elif phase == 'rehearsal' and keep('xlmr'):
            if (XLMR_ADAPTER / 'adapter_config.json').exists():
                out.append(('xlmr', 'rehearsal', load_xlmr_adapter))
            else:
                print(f'SKIP xlmr/rehearsal: no adapter at {XLMR_ADAPTER}', flush=True)
        elif phase == 'target_only' and keep('xlmr'):
            print('SKIP xlmr/target_only: no target-only XLM-R checkpoint is saved '
                  '(models/finetuned/xlm-roberta-base-langid-no-rehearsal is empty)', flush=True)
    if args.with_baselines:
        for phase in args.phases.split(','):
            for m in BASELINES:
                d = paths.MODELS / '00_traditional_ml_baselines' / phase / m / f'seed{SEED}'
                if keep(m) and (d / 'best').exists():
                    out.append((m, f'baseline_{phase}', lambda m=m, d=d: B.load(m, d / 'best')))
    return out


class _XLMRAdapter:
    def __init__(self):
        import torch
        from peft import PeftModel
        from transformers import AutoModelForSequenceClassification, AutoTokenizer
        from lidpipe import config
        from lidpipe.device import torch_device
        from lidpipe.models import base_checkpoint
        from lidpipe.models.xlmr import extend_head
        base = AutoModelForSequenceClassification.from_pretrained(base_checkpoint('xlmr'))
        extend_head(base, XLMR_NEW_LABELS)
        self.torch, self.device = torch, torch_device()
        self.tok = AutoTokenizer.from_pretrained(XLMR_ADAPTER)
        self.model = PeftModel.from_pretrained(base, XLMR_ADAPTER).to(self.device).eval()
        self.max_length = config.pipeline()['training']['xlmr']['max_length']
        cfg = json.loads((XLMR_ADAPTER / 'config.json').read_text(encoding='utf-8'))
        expected = [cfg['id2label'][str(i)] for i in range(len(cfg['id2label']))]
        self.labels = [base.config.id2label[i] for i in range(base.config.num_labels)]
        if self.labels != expected:
            raise SystemExit(f'XLM-R label order {self.labels} differs from adapter config {expected}')

    def predict(self, texts, batch_size=64):
        from lidpipe.models.xlmr import XLMR
        return XLMR.predict(self, texts, batch_size)


def load_xlmr_adapter():
    return _XLMRAdapter()


# ---------------------------------------------------------------- scoring

def wilson(k, n, z=1.96):
    if n == 0:
        return [None, None]
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [max(0.0, c - h), min(1.0, c + h)]


def score_sinhala_only(gold, pred):
    n = len(pred)
    c = Counter(pred)
    rate = lambda k: {'count': k, 'rate': k / n if n else None, 'ci95': wilson(k, n)}
    other = n - c['sin_Sinh'] - c['pli_Sinh'] - c['san_Sinh']
    return {'n': n,
            'sinhala_recall': rate(c['sin_Sinh']),
            'false_positive_pli_Sinh': rate(c['pli_Sinh']),
            'false_positive_san_Sinh': rate(c['san_Sinh']),
            'false_positive_pali_or_sanskrit': rate(c['pli_Sinh'] + c['san_Sinh']),
            'other_predictions': rate(other),
            'top_predictions': dict(c.most_common(8))}


def run_one(display, phase, model, sets, boot):
    rows_out = []
    for (bench, kind), rows in sets.items():
        if phase == 'baseline_target_only' and kind != 'sinhala_only':
            continue  # target-only baselines know only the 3 target labels
        texts = [r['text'] for r in rows]
        t0 = time.time()
        raw, conf = model.predict(texts)
        pred = [canonical_prediction(p, t) for p, t in zip(raw, texts)]
        gold = [r['label'] for r in rows]
        flagged = [bool(r.get('flags')) for r in rows]
        out = OUT / phase / display / bench / kind
        out.mkdir(parents=True, exist_ok=True)
        frame = pd.DataFrame({'sample_id': [r['sample_id'] for r in rows], 'gold': gold,
                              'prediction_raw': raw, 'prediction': pred, 'confidence': conf,
                              'flagged': flagged, 'text': texts})
        frame.to_csv(out / 'predictions.csv', index=False)
        pd.crosstab(frame.gold, frame.prediction).to_csv(out / 'confusion.csv')
        clean = frame[~frame.flagged]
        if kind == 'sinhala_only':
            summary = {'all_rows': score_sinhala_only(gold, pred),
                       'unflagged_rows': score_sinhala_only(clean.gold.tolist(), clean.prediction.tolist())}
            s = summary['all_rows']
            row = {'sin_recall': s['sinhala_recall']['rate'],
                   'fp_pli': s['false_positive_pli_Sinh']['rate'],
                   'fp_san': s['false_positive_san_Sinh']['rate'],
                   'fp_pli_or_san': s['false_positive_pali_or_sanskrit']['rate'],
                   'other': s['other_predictions']['rate'], 'n': s['n']}
        else:
            table = per_label(gold, pred)
            table.to_csv(out / 'per_label.csv', index=False)
            summary = {'all_rows': summarise(gold, pred, boot['resamples'], boot['seed']),
                       'unflagged_rows': summarise(clean.gold.tolist(), clean.prediction.tolist(),
                                                   boot['resamples'], boot['seed'])}
            sin = table.set_index('label').loc['sin_Sinh']
            s = summary['all_rows']
            row = {'sin_precision': float(sin.precision), 'sin_recall': float(sin.recall),
                   'sin_f1': float(sin.f1), 'macro_all': s['macro_all'], 'macro_replay8': s['macro_replay8'],
                   'n': s['n']}
        summary.update({'benchmark': bench, 'set': kind, 'model': display, 'phase': phase,
                        'seconds': round(time.time() - t0, 1)})
        (out / 'summary.json').write_text(json.dumps(summary, indent=2, ensure_ascii=False) + '\n',
                                          encoding='utf-8')
        rows_out.append({'model': display, 'phase': phase, 'benchmark': bench, 'set': kind, **row})
        print(f'  {display:<16} {phase:<20} {bench:<12} {kind:<13} '
              + ' '.join(f'{k}={v:.4f}' if isinstance(v, float) else f'{k}={v}' for k, v in row.items()),
              flush=True)
    return rows_out


def write_report(results, info, smoke):
    df = pd.DataFrame(results)
    df.to_csv(OUT / 'summary.csv', index=False)
    lines = ['# Fine-tuned models on the benchmarks\' original Sinhala rows', '',
             'Generated by `additional_experiments/original_sinhala_benchmark.py`'
             + (' (SMOKE RUN: 50 rows per set, not real results)' if smoke else '') + '.', '',
             '## Data', '']
    for b, i in info.items():
        lines.append(f'- **{b}**: {i["original_target_label_rows"]} original rows '
                     f'({i["flagged_rows"]} flagged: {i["flag_counts"]}); {i["replay_rows"]} replay-language rows; '
                     f'exact-text overlap with our target splits: {i["exact_text_overlap_with_target_splits"] or "none"}')
    lines += ['- **commonlid**: no Sinhala rows in the published benchmark, so it is not included.', '']
    fmt = lambda v: '' if v is None or (isinstance(v, float) and np.isnan(v)) else (
        f'{v:.4f}' if isinstance(v, float) else str(v))
    for kind, cols, title in (
            ('sinhala_only', ['sin_recall', 'fp_pli', 'fp_san', 'fp_pli_or_san', 'other', 'n'],
             'Original Sinhala rows only: where does modern Sinhala go?'),
            ('original_11', ['sin_precision', 'sin_recall', 'sin_f1', 'macro_all', 'macro_replay8', 'n'],
             'Original benchmark, 11 scored labels (own Sinhala rows, no target test rows)')):
        part = df[df.set == kind] if len(df) else df
        if not len(part):
            continue
        lines += [f'## {title}', '']
        for b in BENCHMARKS:
            sub = part[part.benchmark == b]
            if not len(sub):
                continue
            lines += [f'### {b}', '', '| model | phase | ' + ' | '.join(cols) + ' |',
                      '|---|---|' + '---|' * len(cols)]
            for _, r in sub.iterrows():
                lines.append(f'| {r.model} | {r.phase} | ' + ' | '.join(fmt(r[c]) for c in cols) + ' |')
            lines.append('')
    lines += ['`fp_*` = share of gold Sinhala rows predicted as that label. Rates are over all rows; '
              'per-set `summary.json` files also give unflagged-row scores and 95% intervals '
              '(Wilson for rates, bootstrap for macro F1).', '']
    (OUT / 'report.md').write_text('\n'.join(lines), encoding='utf-8')
    print(f'\nreport: {OUT / "report.md"}\nsummary: {OUT / "summary.csv"}', flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--models', default='', help='comma-separated subset, e.g. nllb_lid218,xlmr')
    ap.add_argument('--phases', default='target_only,rehearsal')
    ap.add_argument('--with-zero-shot', action='store_true')
    ap.add_argument('--with-baselines', action='store_true')
    ap.add_argument('--smoke', action='store_true')
    args = ap.parse_args()

    global OUT
    if args.smoke:
        OUT = HERE / 'results' / 'original_sinhala_smoke'
    OUT.mkdir(parents=True, exist_ok=True)
    from lidpipe import config
    boot = config.pipeline()['bootstrap']

    sets, info = build_sets(args.smoke)
    print(json.dumps(info, indent=2), flush=True)
    (OUT / 'data_info.json').write_text(json.dumps(info, indent=2) + '\n', encoding='utf-8')

    results = []
    for display, phase, loader in model_list(args):
        print(f'\n== {display} / {phase} ==', flush=True)
        try:
            model = loader()
        except Exception as e:  # one broken checkpoint should not stop the rest
            print(f'  FAILED to load: {type(e).__name__}: {e}', flush=True)
            continue
        results += run_one(display, phase, model, sets, boot)
        del model
        gc.collect()
        try:
            import torch
            torch.cuda.empty_cache()
        except Exception:
            pass
        write_report(results, info, args.smoke)  # keep the report current after each model


if __name__ == '__main__':
    main()
