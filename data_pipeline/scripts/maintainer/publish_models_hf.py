"""Publish the fine-tuned checkpoints chosen in stage 07 to Hugging Face, one
model repo per (model, regime), with a generated model card. Maintainers only;
nothing here is part of the pipeline run, and no pipeline file is modified.

    # 1. check what would be uploaded (no network, nothing uploaded)
    uv run python scripts/maintainer/publish_models_hf.py --namespace <hf-user-or-org>
    # 2. upload
    HF_UPLOAD_TOKEN=<write token> uv run python scripts/maintainer/publish_models_hf.py \
        --namespace <hf-user-or-org> --upload

Uploads, per repo `<namespace>/<model>-sinhala-script-lid-<regime>`:
  - every file of models/<phase>/<model>/seed<seed>/best/ (weights unchanged),
    at the repo root, so `lidpipe.models.load(<model>, <downloaded dir>)` loads it;
  - training/chosen.json and training/selection_log.csv (hyperparameter selection);
  - README.md: base model, labels, selection, scores from
    datasets/benchmark_results/<phase>/<model>/*/summary.json, usage.

Anonymity (default; --no-anonymous turns the checks off):
  - local paths are rewritten (base checkpoints -> their Hugging Face repo id,
    anything else under a home directory -> `~`), and training-state files
    (training_args.bin, optimizer/scheduler/rng state) are never uploaded;
  - every text file is scanned before upload for forbidden terms: /home/, your
    OS username, the words of `git config user.name`, plus --forbid terms;
    any hit aborts;
  - the card cites "Anonymous" and links only --code-url.

Token: only --token or HF_UPLOAD_TOKEN is used, never HF_TOKEN from .env or a
cached `hf auth login`, so an upload cannot land on your personal account by
accident. The script prints the account it authenticated as before uploading.
"""
import argparse
import getpass
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from lidpipe import config, paths  # noqa: E402
from lidpipe.labels import REPLAY, TARGET  # noqa: E402

PHASES = {  # cli name -> (models dir, results dir, repo suffix, description)
    'target_only': ('02_target_only_sota', '02_target_only', 'target-only',
                    'target-only adaptation (Sinhala, Pali and Sanskrit training data only)'),
    'rehearsal': ('03_global_rehearsal_sota', '03_multilingual_rehearsal', 'rehearsal',
                  'multilingual rehearsal (target data mixed with the 8 replay languages from OpenLID-v2)'),
}
MODELS = {  # pipeline name -> (repo slug, display name, lock key, base licence fallback)
    'nllb_lid218': ('nllb-lid218', 'NLLB LID-218', 'nllb_lid218', 'cc-by-nc-4.0'),
    'glotlid_v3': ('glotlid-v3', 'GlotLID v3', 'glotlid_v3', 'apache-2.0'),
    'openlid_v3': ('openlid-v3', 'OpenLID-v3', 'openlid_v3', 'other'),
    'lid176': ('fasttext-lid176', 'fastText LID-176', 'lid176', 'cc-by-sa-3.0'),
    'conlid': ('conlid', 'ConLID', 'conlid', 'other'),
    'xlmr': ('xlmr-langid', 'XLM-R (papluca language detection)', 'xlmr_lid', 'mit'),
}
EVAL_SETS = [('target_test', 'Target test (Sinhala/Pali/Sanskrit)'), ('flores_plus', 'FLORES+ hybrid'),
             ('commonlid', 'CommonLID hybrid'), ('wili_2018', 'WiLI-2018 hybrid')]
TEXT_SUFFIXES = {'.json', '.txt', '.md', '.csv', '.yaml', '.yml', '.model'}
NEVER_UPLOAD = re.compile(r'^(training_args\.bin|optimizer\.pt|scheduler\.pt|rng_state.*\.pth|trainer_state\.json'
                          r'|README\.md)$')
HOME_PATH = re.compile(r'(/home/|/Users/|[A-Za-z]:\\\\?Users\\\\?)[^/\\"\s]+')


# ---------------------------------------------------------------- helpers

def force_ipv4():
    """Resolve hosts to IPv4 only. On networks with a broken IPv6 route to the
    Hub, API calls otherwise hang without an error."""
    import socket
    original = socket.getaddrinfo

    def ipv4_first(*args, **kwargs):
        results = original(*args, **kwargs)
        return [r for r in results if r[0] == socket.AF_INET] or results
    socket.getaddrinfo = ipv4_first


def base_repo(model):
    lock = config.locks()[MODELS[model][2]]
    if lock['kind'] == 'url':
        return None, lock['url']
    return lock['repo_id'], lock.get('revision')


def scrub(text, model, with_revision=False):
    """Replace local base-checkpoint paths with the base repo id, then any
    remaining home-directory path prefix with `~`. Files that a loader reads
    (e.g. XLM-R's lidpipe_labels.json `base`, PEFT's adapter_config.json) get the
    bare repo id, which `from_pretrained` accepts; the selection record keeps
    `repo@revision`."""
    repo, ref = base_repo(model)
    def base_path(m):
        if not repo:
            return ref
        return f'{repo}@{ref}' if with_revision else repo
    # A JSON string value that is a local path into a HF cache or pretrained dir -> base id.
    text = re.sub(r'"(?:/|[A-Za-z]:\\\\)[^"]*(?:huggingface[^"]*|models[/\\\\]+pretrained[^"]*)"',
                  lambda m: json.dumps(base_path(m)), text)
    return HOME_PATH.sub('~', text)


def forbidden_terms(extra):
    terms = {'/home/', '/Users/'}
    try:
        # Generic account names (e.g. Windows "USER") are ordinary words found in
        # tokenizer vocabularies and identify nobody; home paths are scrubbed anyway.
        user = getpass.getuser()
        if user.lower() not in {'user', 'admin', 'administrator', 'owner', 'root', 'pc'}:
            terms.add(user)
    except Exception:
        pass
    try:
        name = subprocess.run(['git', 'config', 'user.name'], capture_output=True, text=True).stdout
        terms.update(w for w in re.split(r'\W+', name) if len(w) >= 3)
    except Exception:
        pass
    terms.update(t.strip() for t in extra.split(',') if t.strip())
    return sorted(t for t in terms if t)


def scan(name, text, terms):
    low = text.lower()
    return [t for t in terms if t.lower() in low]


def fmt_ci(s, key):
    v, ci = s.get(key), s.get(f'{key}_ci95')
    if v is None:
        return 'n/a'
    return f'{v:.4f} [{ci[0]:.4f}, {ci[1]:.4f}]' if ci else f'{v:.4f}'


# ---------------------------------------------------------------- card

def card(model, phase, chosen, scores, anonymous, code_url, licence):
    slug, display, _, _ = MODELS[model]
    _, _, suffix, phase_text = PHASES[phase]
    repo, ref = base_repo(model)
    base_line = f'[`{repo}`](https://huggingface.co/{repo}) (revision `{ref}`)' if repo else f'[{display}]({ref})'
    c = chosen['chosen']
    hp = chosen.get('hyperparameter', 'lr')
    rows = '\n'.join(f'| {title} | {s["n"]} | {fmt_ci(s, "accuracy")} | {fmt_ci(s, "macro_all")} | '
                     f'{fmt_ci(s, "macro_target3")} | {fmt_ci(s, "macro_replay8")} |'
                     for key, title in EVAL_SETS if (s := scores.get(key)))
    if model in ('nllb_lid218', 'glotlid_v3', 'openlid_v3'):
        usage = f'''```python
import fasttext
from huggingface_hub import hf_hub_download

model = fasttext.load_model(hf_hub_download("{{repo_id}}", "model.bin"))
labels, probs = model.predict("නමෝ තස්ස භගවතෝ අරහතෝ සම්මාසම්බුද්ධස්ස")
print(labels[0].removeprefix("__label__"), float(probs[0]))   # e.g. pli_Sinh
```'''
    else:
        usage = ''
    usage += f'''

With the code release (any model family), using the same loader as the paper's evaluation:

```python
from huggingface_hub import snapshot_download
from lidpipe.models import load          # data_pipeline/ in the code repository

model = load("{model}", snapshot_download("{{repo_id}}"))
labels, confidences = model.predict(["නමෝ තස්ස භගවතෝ අරහතෝ සම්මාසම්බුද්ධස්ස"])
```

Inputs should be normalised as in the paper (`lidpipe.text.normalise`: NFC, invisible
characters removed except ZWJ/ZWNJ, whitespace collapsed).'''
    code = f'Code: {code_url}' if code_url else 'Code: released with the paper.'
    authors = 'Anonymous' if anonymous else 'TODO'
    return f'''---
license: {licence}
language: [si, pi, sa, en, ta, hi, bn, ar, fr, de]
library_name: {'fasttext' if model in ('nllb_lid218', 'glotlid_v3', 'openlid_v3') else ('peft' if model == 'xlmr' else 'pytorch')}
pipeline_tag: text-classification
tags: [language-identification, sinhala, pali, sanskrit, sinhala-script]
{f'base_model: {repo}' if repo else ''}
---

# {display}: Sinhala-script LID ({suffix})

{display} fine-tuned to separate **Sinhala, Pali and Sanskrit written in Sinhala
script** (`{"`, `".join(TARGET)}`), which the base model labels as Sinhala.
Training regime: {phase_text}. The model keeps the base model's original output
labels; labels it lacked were added.

{code}

## Base model

{base_line}. This checkpoint inherits the base model's licence (`{licence}`).

## Training and selection

| | |
|---|---|
| Regime | {phase} |
| Seed | {chosen.get("seed")} |
| Selected {hp} | {c.get("lr", c.get(hp))} (grid {chosen.get("grid")}) |
| Selected epoch | {c.get("epoch")} of max {chosen.get("max_epochs")} |
| Selection metric | `{chosen.get("selection_metric")}` on validation = {c.get(chosen.get("selection_metric"), float("nan")):.4f} |
| Training / validation rows | {chosen.get("train_rows")} / {chosen.get("validation_rows")} |
| Rule | {chosen.get("rule")} |

The full grid is in `training/selection_log.csv`.

## Evaluation

Scored labels: target `{"`, `".join(TARGET)}`; replay `{"`, `".join(REPLAY)}`.
Hybrid sets use each benchmark's own rows for the replay labels, with its
Sinhala-script rows replaced by the target test split. Predictions are
unrestricted. Values are point estimates with bootstrap 95% CIs.

| Eval set | n | Accuracy | Macro-F1 (11) | Macro-F1 (target 3) | Macro-F1 (replay 8) |
|---|---|---|---|---|---|
{rows or "| (no results found) | | | | | |"}

## Usage

{usage}

## Citation

```bibtex
@misc{{sinhala_script_lid,
  title  = {{A Benchmark for Sinhala-Script Language Identification: Sinhala, Pali, and Sanskrit}},
  author = {{{authors}}},
  year   = {{2026}}
}}
```
'''


# ---------------------------------------------------------------- main

def collect(model, phase, seed, anonymous, terms, code_url, licence_of):
    models_dir, results_dir, suffix, _ = PHASES[phase]
    d = paths.MODELS / models_dir / model / f'seed{seed}'
    best = d / 'best'
    if not (d / 'chosen.json').exists() or not best.is_dir():
        return None, f'no checkpoint at {d}'
    chosen = json.loads(scrub((d / 'chosen.json').read_text(encoding='utf-8'), model, with_revision=True))
    scores = {}
    for key, _ in EVAL_SETS:
        p = paths.RESULTS / results_dir / model / key / 'summary.json'
        if p.exists():
            scores[key] = json.loads(p.read_text(encoding='utf-8'))['all_rows']
    files, problems = [], []   # (path_in_repo, local Path or bytes)
    for f in sorted(best.rglob('*')):
        if not f.is_file():
            continue
        rel = f.relative_to(best).as_posix()
        if NEVER_UPLOAD.match(f.name):
            continue
        if f.suffix in TEXT_SUFFIXES:
            text = f.read_text(encoding='utf-8')
            text = scrub(text, model) if anonymous else text
            files.append((rel, text.encode('utf-8')))
        else:
            files.append((rel, f))
    files.append(('training/chosen.json', (json.dumps(chosen, indent=2, ensure_ascii=False) + '\n').encode()))
    if (d / 'selection_log.csv').exists():
        files.append(('training/selection_log.csv', (d / 'selection_log.csv').read_bytes()))
    files.append(('README.md', None))  # filled once the repo id is known
    if anonymous:
        for rel, data in files:
            if isinstance(data, bytes) and (hits := scan(rel, data.decode('utf-8', 'replace'), terms)):
                problems.append(f'{rel}: contains {hits}')
    return {'model': model, 'phase': phase, 'suffix': suffix, 'chosen': chosen, 'scores': scores,
            'files': files, 'problems': problems,
            'size': sum(p.stat().st_size for _, p in files if isinstance(p, Path))}, None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--namespace', required=True, help='Hugging Face user or organisation to publish under')
    ap.add_argument('--models', default=','.join(MODELS), help='comma-separated subset of ' + ','.join(MODELS))
    ap.add_argument('--phases', default='target_only,rehearsal')
    ap.add_argument('--seed', type=int, default=config.pipeline()['seeds'][0])
    ap.add_argument('--upload', action='store_true', help='actually upload (default: dry run)')
    ap.add_argument('--private', action='store_true', help='create repos private (reviewers cannot open them)')
    ap.add_argument('--token', default=None, help='write token of the publishing account (or HF_UPLOAD_TOKEN)')
    ap.add_argument('--code-url', default='', help='code link for the cards, e.g. the anonymous mirror URL')
    ap.add_argument('--forbid', default='', help='extra comma-separated terms that must not appear in uploaded text')
    ap.add_argument('--no-anonymous', dest='anonymous', action='store_false')
    ap.add_argument('--allow-ipv6', action='store_true',
                    help='also connect over IPv6 (default: IPv4 only, see force_ipv4)')
    args = ap.parse_args()
    if not args.allow_ipv6:
        force_ipv4()

    terms = forbidden_terms(args.forbid) if args.anonymous else []
    if args.anonymous:
        print(f'anonymity scan terms: {terms}')
    if args.anonymous and any(t.lower() in args.namespace.lower() for t in terms if not t.startswith('/')):
        raise SystemExit(f'namespace {args.namespace!r} contains a forbidden term')

    api = None
    licences = {}
    if args.upload:
        from huggingface_hub import HfApi
        token = args.token or os.environ.get('HF_UPLOAD_TOKEN')
        if not token:
            raise SystemExit('pass --token or set HF_UPLOAD_TOKEN (HF_TOKEN and cached logins are ignored on purpose)')
        api = HfApi(token=token)
        who = api.whoami()
        orgs = [o['name'] for o in who.get('orgs', [])]
        print(f'authenticated as {who["name"]!r} (orgs: {orgs})')
        if args.namespace not in [who['name'], *orgs]:
            raise SystemExit(f'this token cannot write to {args.namespace!r}')
        if args.anonymous and (hits := scan('account', f'{who["name"]} {who.get("fullname", "")}', terms)):
            raise SystemExit(f'the authenticated account looks personal ({hits}); use the anonymous account')
        for m in MODELS:
            repo, _ = base_repo(m)
            try:
                licences[m] = (api.model_info(repo).card_data or {}).get('license') if repo else None
            except Exception:
                licences[m] = None

    plan, skipped = [], []
    for phase in args.phases.split(','):
        for model in args.models.split(','):
            if model not in MODELS or phase not in PHASES:
                raise SystemExit(f'unknown model/phase {model}/{phase}')
            item, why = collect(model, phase, args.seed, args.anonymous, terms, args.code_url, licences)
            if item is None:
                skipped.append(f'{model}/{phase}: {why}')
                continue
            item['repo_id'] = f'{args.namespace}/{MODELS[model][0]}-sinhala-script-lid-{item["suffix"]}'
            licence = licences.get(model) or MODELS[model][3]
            text = card(model, phase, item['chosen'], item['scores'], args.anonymous, args.code_url, licence)
            text = text.replace('{repo_id}', item['repo_id'])
            if args.anonymous and (hits := scan('README.md', text, terms)):
                item['problems'].append(f'README.md: contains {hits}')
            item['files'] = [(r, text.encode() if r == 'README.md' else d) for r, d in item['files']]
            plan.append(item)

    print('\nplan:')
    for it in plan:
        print(f'  {it["repo_id"]}  ({len(it["files"])} files, {it["size"] / 2**30:.2f} GB of weights)')
        for rel, data in it['files']:
            print(f'      {rel}  <- {data if isinstance(data, Path) else "generated/scrubbed"}')
    for s in skipped:
        print(f'  SKIP {s}')
    problems = [f'{it["repo_id"]}: {p}' for it in plan for p in it['problems']]
    if problems:
        print('\nANONYMITY PROBLEMS (nothing uploaded):\n  ' + '\n  '.join(problems))
        raise SystemExit(1)
    if not args.upload:
        print('\ndry run: nothing uploaded. Add --upload (with HF_UPLOAD_TOKEN) to publish.')
        return

    from huggingface_hub import CommitOperationAdd
    for it in plan:
        print(f'\n== {it["repo_id"]}', flush=True)
        api.create_repo(it['repo_id'], repo_type='model', private=args.private, exist_ok=True)
        ops = [CommitOperationAdd(path_in_repo=r, path_or_fileobj=str(d) if isinstance(d, Path) else d)
               for r, d in it['files']]
        api.create_commit(it['repo_id'], operations=ops, repo_type='model',
                          commit_message=f'Add {it["model"]} ({it["phase"]}, seed {args.seed})')
        print(f'   https://huggingface.co/{it["repo_id"]}', flush=True)
    print('\ndone. Open each link in a private window to check the card and files.')


if __name__ == '__main__':
    main()
