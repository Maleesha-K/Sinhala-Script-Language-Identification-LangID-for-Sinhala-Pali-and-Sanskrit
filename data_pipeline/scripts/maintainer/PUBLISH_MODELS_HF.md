# Publishing the fine-tuned models to Hugging Face

`publish_models_hf.py` uploads the checkpoints chosen in pipeline stage 07 to
Hugging Face, one public model repo per model and regime. It only reads
pipeline outputs; it changes no pipeline file and is not part of a pipeline run.

## What gets published

For each available checkpoint `models/<phase>/<model>/seed<seed>/best/`:

| Repo | `<namespace>/<model>-sinhala-script-lid-<target-only \| rehearsal>` |
|---|---|
| Weights | every file in `best/`, unchanged, at the repo root |
| Selection records | `training/chosen.json`, `training/selection_log.csv` |
| Model card | `README.md`, generated: base model, revision and licence; selected lr and epoch; scores with 95% CIs on the target test and the FLORES+, CommonLID and WiLI-2018 hybrid sets (from `datasets/benchmark_results/<phase>/<model>/*/summary.json`); usage |

| Model (`--models`) | Repo slug | Files in `best/` | Size |
|---|---|---|---|
| `nllb_lid218` | `nllb-lid218` | `model.bin` | 1.1 GB |
| `glotlid_v3` | `glotlid-v3` | `model.bin` | 1.6 GB |
| `openlid_v3` | `openlid-v3` | `model.bin` | 1.2 GB |
| `lid176` | `fasttext-lid176` | `config.json`, `vocab.json`, `weights.pt` | 126 MB |
| `conlid` | `conlid` | `config.json`, `vocab.json`, `labels.json`, `model.safetensors` | 1.1 GB |
| `xlmr` | `xlmr-langid` | LoRA adapter, extended head, tokenizer, `lidpipe_labels.json` | |

Models without a checkpoint are listed as `SKIP` and left out. XLM-R is only
trained with `run_pipeline.py --only 07 --models xlmr`. Both regimes for all
models come to about 10–14 GB.

A published checkpoint loads with the same code as the paper's evaluation:

```python
from huggingface_hub import snapshot_download
from lidpipe.models import load

model = load("nllb_lid218", snapshot_download("<namespace>/nllb-lid218-sinhala-script-lid-rehearsal"))
labels, confidences = model.predict(["නමෝ තස්ස භගවතෝ අරහතෝ සම්මාසම්බුද්ධස්ස"])
```

## Before you start

1. **Run the pipeline through stage 08,** so that the checkpoints and the
   evaluation summaries used for the model cards exist.
2. **Choose the account.**
   - **For double-blind review,** create a separate Hugging Face account with a
     neutral username (e.g. `sinhala-script-lid-anon`) and a fresh email address.
     Your personal account, or an organisation you belong to, reveals the authors:
     the owner is part of every repo URL, and organisation member lists are public.
   - **After acceptance,** publish to the project organisation instead, or move
     the repos there.
3. **Create a write token** for that account: Settings → Access Tokens → New
   token, type **Write**.

## Step 1: dry run (nothing is uploaded)

From `data_pipeline/`:

```bash
uv run python scripts/maintainer/publish_models_hf.py \
    --namespace <account-or-org> \
    --code-url https://anonymous.4open.science/r/<repo-id> \
    --forbid "<co-author names>,<university>,<lab>"
```

This prints the plan: every repo, every file and where it comes from, and the
weight size. It then runs the anonymity scan over all text that would be
uploaded. Any match is listed under `ANONYMITY PROBLEMS`, and the run stops.

## Step 2: upload

```bash
HF_UPLOAD_TOKEN=<write token> uv run python scripts/maintainer/publish_models_hf.py \
    --namespace <account-or-org> \
    --code-url https://anonymous.4open.science/r/<repo-id> \
    --forbid "<co-author names>,<university>,<lab>" \
    --upload
```

The script prints the account it authenticated as. It stops if that account
cannot write to `--namespace`, or if the account's name matches a forbidden
term. Each repo is created if needed and its files are uploaded in a single
commit. Re-running the command updates the repos in place.

## Step 3: check

Open every printed link in a private browser window and check that:

- the model card shows no names, university or personal links;
- the files are the weights, `training/` and `README.md`, and nothing else;
- the scores in the card match the paper's tables.

## Options

| Option | Default | Meaning |
|---|---|---|
| `--namespace` | (required) | Hugging Face user or organisation to publish under |
| `--models` | all six | comma-separated subset, e.g. `nllb_lid218,lid176` |
| `--phases` | `target_only,rehearsal` | regimes to publish |
| `--seed` | first seed in `config/pipeline.yaml` | which `seed<N>` checkpoint |
| `--upload` | off | actually upload (otherwise dry run) |
| `--token` | `HF_UPLOAD_TOKEN` | write token of the publishing account |
| `--code-url` | none | code link shown in the cards (e.g. the anonymous mirror) |
| `--forbid` | none | extra comma-separated terms that must not appear in uploaded text |
| `--private` | off | create private repos; reviewers cannot open these |
| `--no-anonymous` | off | turn off path scrubbing and the anonymity scan (for the camera-ready release) |
| `--allow-ipv6` | off | also connect over IPv6. By default the script uses IPv4 only, because on networks with a broken IPv6 route to the Hub, API calls hang without an error |

## Anonymity safeguards

- **Token isolation.** Only `--token` or `HF_UPLOAD_TOKEN` is used. `HF_TOKEN`
  from `.env` and any cached `hf auth login` are ignored on purpose, so an
  upload cannot land on a personal account by accident.
- **Path scrubbing.** In the uploaded JSON files, local base-checkpoint paths
  (e.g. in `chosen.json`) are replaced with the base model's Hugging Face repo
  id and revision. Any other home-directory path is shortened to `~`.
- **Excluded files.** Training-state files such as `training_args.bin`,
  optimizer, scheduler and RNG state, and any `README.md` inside `best/` are
  never uploaded.
- **Forbidden-term scan.** Before anything is uploaded, every text file and
  model card is scanned for `/home/`, `/Users/`, your OS username, the words of
  `git config user.name` and the `--forbid` terms. The automatic terms only
  cover the person running the script, so always pass co-author names, the
  university and the lab with `--forbid`.
- **Binary files are not scanned.** Weights are uploaded unchanged.

## Licences

Each checkpoint inherits its base model's licence. When uploading, the licence
is read from the base model's card on Hugging Face. If that fails, the script
falls back to: NLLB `cc-by-nc-4.0`, GlotLID `apache-2.0`, LID-176
`cc-by-sa-3.0`, XLM-R (papluca) `mit`, and `other` for OpenLID-v3 and ConLID.
Check the licence field of each published card.
