# Additional experiments

Experiments run on top of the pipeline's outputs, kept outside `data_pipeline/`.
Scripts here only **read** from `data_pipeline/`: cleaned benchmark files, target
splits and model checkpoints. They import `lidpipe` only for its label mapping and
metrics, so scores are computed exactly as in the paper. They never write into
`data_pipeline/` and never change pipeline code, configs, manifests or stage state.

## `original_sinhala_benchmark.py`

When stage 02 builds the hybrid eval sets, it **replaces** each benchmark's own
Sinhala rows with our target test split. The replaced rows are FLORES+ devtest
`sin_Sinh` (1,012) and WiLI-2018 `sin` (500); CommonLID has none. The paper therefore
never shows how the fine-tuned models handle the benchmarks' contemporary Sinhala.
This script scores them on those original rows. It addresses reviewer comments
BQqe-W1, sCoZ-W1 and pqve-W3 (see `data_pipeline/docs/REVIEWS_GROUPED_5402.md`).

Evaluation sets per benchmark, extracted from `data_pipeline/datasets/hybrid_benchmark/<b>/clean.jsonl`
using stage 02's own selection rule (scored labels only, ambiguous texts dropped).
The extracted counts are checked against stage 02's manifest:

| set | contents | reported |
|---|---|---|
| `sinhala_only` | the benchmark's own `sin_Sinh` rows | Sinhala recall; false-positive rate into `pli_Sinh`, `san_Sinh`, or any other label (Wilson 95% CI) |
| `original_11` | the benchmark as published, restricted to the 11 scored labels: its own Sinhala rows plus the same replay-language rows as the hybrid set, with no target test rows | `sin_Sinh` precision, recall and F1; macro F1 (bootstrap 95% CI, same settings as the pipeline) |

The script also reports any exact-text overlap between these rows and the target
train/validation/test splits, as a leakage check.

Models (seed 42, the checkpoints chosen in stage 07):

- target-only and rehearsal: NLLB-218, GlotLID-v3, OpenLID-v3, LID-176, ConLID (`data_pipeline/models/0{2,3}_*_sota/`)
- XLM-R rehearsal: the LoRA adapter in `data_pipeline/models/finetuned/xlm-roberta-base-langid`.
  No target-only XLM-R checkpoint is saved (that folder is empty), so XLM-R target-only is skipped.
- `--with-zero-shot`: the pretrained bases, as a reference
- `--with-baselines`: from-scratch baselines (target-only baselines run on `sinhala_only` only, because they know just the 3 target labels; rehearsal baselines run on both sets)

### Run

From the repository root:

```bash
data_pipeline/.venv/bin/python additional_experiments/original_sinhala_benchmark.py                   # fine-tuned models
data_pipeline/.venv/bin/python additional_experiments/original_sinhala_benchmark.py --with-zero-shot --with-baselines
data_pipeline/.venv/bin/python additional_experiments/original_sinhala_benchmark.py --models xlmr --phases rehearsal
data_pipeline/.venv/bin/python additional_experiments/original_sinhala_benchmark.py --smoke           # 50 rows per set
```

The first run downloads any pretrained base that isn't cached yet. XLM-R needs the
papluca base, and the zero-shot reference models need theirs.

### Outputs

- `data/<benchmark>/{sinhala_only,original_11}.jsonl`: the extracted eval sets
- `results/original_sinhala/report.md`: the tables to read first
- `results/original_sinhala/summary.csv`: one row per model × phase × benchmark × set
- `results/original_sinhala/<phase>/<model>/<benchmark>/<set>/`: `predictions.csv` (with text), `confusion.csv`, `summary.json` (all rows and unflagged rows), and `per_label.csv` for `original_11`
- `--smoke` writes to `results/original_sinhala_smoke/` instead
