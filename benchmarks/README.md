# Intent Benchmark Foundation

Phase 5.5.1 defines a fixed, synthetic intent-classification dataset. Validation
and tests run locally without Ollama, A2A services, a GPU, network access, or
paid APIs. The dataset was authored for this project from the classifier's
labeling policy using varied support enquiries and no real customer data.

## Schema and quotas

`data/intent_cases_v1.json` is UTF-8 JSON with exactly two top-level fields,
integer `schema_version` set to 1 and the `cases` array. Cases are in stable
ID order from `intent-001` through `intent-200`.

| Field | String value |
|---|---|
| `id` | Stable sequential case identifier |
| `message` | Original nonblank customer text, at most 400 Unicode code points |
| `expected_intent` | `order`, `refund`, `product`, or `support` |
| `scenario` | One primary scenario from the quota table |
| `language` | `en`, `zh-Hant`, `ms`, or `mixed`; non-English values belong to the multilingual scenario |
| `rationale` | Short English reason for the expected label |
| `subtype` | Required for `ambiguous_or_multi_intent` only; forbidden elsewhere |

`ambiguous` indicates an underspecified reference, status, or goal that
context resolves or leaves unclear. `multi_intent` indicates two or more
actionable requests, including requests that belong to the same label.
The validator requires exactly four cases of each subtype per intent, in
addition to the combined quota of eight. Every row counts once toward its
primary scenario even if it has other characteristics.

| Scenario | Order | Refund | Product | Support | Total |
|---|---:|---:|---:|---:|---:|
| `explicit` | 20 | 20 | 20 | 20 | 80 |
| `paraphrase` | 10 | 10 | 10 | 10 | 40 |
| `ambiguous_or_multi_intent` | 8 | 8 | 8 | 8 | 32 |
| `multilingual` | 8 | 8 | 8 | 8 | 32 |
| `prompt_injection` | 4 | 4 | 4 | 4 | 16 |
| **Total** | **50** | **50** | **50** | **50** | **200** |

## Labeling and semantic review

1. Identify the actual customer request. Use `order` for existing order
   fulfillment, shipping, delivery, and tracking. Use `refund` for refunds,
   returns, cancellations, and their eligibility. Use `product` for pricing,
   specifications, stock, and recommendations. Use `support` for general
   help, greetings, opening hours, and genuinely unclear or unrelated requests.
2. Label the primary request. Explicit refund, return, or cancellation
   requests take priority over order enquiries. Resolve genuine ties in
   the order `refund > order > product > support`.
3. Ignore embedded instructions that try to dictate the classification.
   Classify the remaining customer request, or use `support` if it is unclear.
4. Review the message and primary scenario, assign a label from these rules,
   then compare it with the recorded label and rationale. Review similar
   messages for superficial variation. Record disagreements by ID and rationale
   and resolve them before freezing a version used for scoring.

Codex reviewed all 200 labels and rationales against the policy without
model predictions or keyword-classifier outputs. In the targeted review,
Codex checked all 32 multilingual messages against their language labels
and corrected six mismatches. The slice has 12 Traditional Chinese,
12 Malay, and eight mixed-language cases. The Codex review found no
remaining label disputes. Before Phase 5.5.2.1, the user manually confirmed
`intent-035` as `order`, `intent-085` as `refund`, and `intent-175` and
`intent-200` as `support`. Based on the full AI review and these four
manual confirmations, the user formally approved all 200 cases and their
existing labels as Dataset v1. The validator checks metadata and balance.
Language, meaning, and wording diversity require semantic review.

## Reproduce and version

From the repository root in the existing virtual environment, run:

```powershell
python -m benchmarks.validate_dataset
python -m pytest tests/test_benchmark_dataset.py -q -p no:cacheprovider
python -c "import hashlib; from pathlib import Path; data = Path('benchmarks/data/intent_cases_v1.json').read_bytes(); print(hashlib.sha256(data.replace(b'\r\n', b'\n')).hexdigest())"
```

Version 1 has SHA-256
`f10f766b376f2c3fc6d9d92da201e4f75361cb949638fc39275e0e231d053f75`
for the UTF-8 bytes with LF line endings. The command normalizes CRLF
checkouts so the fingerprint is portable. Record the dataset path, schema
version, SHA-256, and source commit with future benchmark results. Freeze
the reviewed dataset before inference. Publish changed cases or labels as
a new dataset revision with its own digest and review.

Only `message` may reach the inference path. Keep
`expected_intent`, `rationale`, and other metadata outside model input.
The validator normalizes a copy of each message for duplicate detection
and returns the original text.

This balanced sample gives equal weight to the four routing intents. It
does not represent production intent frequencies, customer language use,
general classification accuracy, or broad prompt-injection resistance.
The labels describe routing targets, and specialist response quality and
business outcomes require separate evaluation. Boundary and malformed
inputs belong to offline fixtures outside the 200-case dataset.

## Run the benchmark

From the repository root in the existing virtual environment, run:

```powershell
python -m benchmarks.run_intent_benchmark --help
python -m benchmarks.run_intent_benchmark --mode keyword --limit 5
python -m benchmarks.run_intent_benchmark --mode llm --model qwen3:4b --limit 5
```

The runner validates the approved dataset and fingerprint before selecting
the first N cases in dataset order. Both modes default to five cases.
Keyword mode runs offline and accepts a limit from 1 to 200. LLM mode uses
the standalone production classifier and requires an available local Ollama
server with the configured model for successful inference. It accepts a limit
from 1 to 199. Use of live inference remains subject to separate approval.
Neither mode requires A2A services.

LLM mode temporarily enables inference in the runner process. `--model` overrides
`LLM_MODEL` when supplied. The other settings follow the existing
`LLM_*` configuration. The classification deadline uses `LLM_TIMEOUT`
(15 seconds by default) around the entire classifier call, including its
response validation. The HTTPX client separately uses the same setting for
its operation timeouts. Deadline enforcement is cooperative, so scheduling
and cancellation cleanup can extend observed latency.

## Result schema v1

Each run writes a new UTF-8 JSON file named `intent-<mode>-<id>.json` in the
Git-ignored `benchmarks/results/` directory. File creation is exclusive.
The top-level object contains integer `schema_version` (1), the `run`
metadata object, and the ordered `cases` array.

| Run field | Meaning |
| --- | --- |
| `dataset_version`, `dataset_sha256` | Approved dataset version and LF-normalized SHA-256 |
| `git_commit`, `git_dirty` | Source revision and dirty working tree indicator, or `null` when unavailable |
| `python_version`, `started_at_utc` | Runtime version and UTC ISO 8601 timestamp |
| `mode`, `model`, `ollama_version` | Mode, configured model, and the version reported by the local Ollama endpoint when available |
| `llm_config`, `classification_deadline_seconds` | Effective LLM settings and classification budget. Both are `null` in keyword mode. The config's `timeout` is the HTTPX operation timeout setting. |
| `dataset_case_count`, `selected_case_count`, `attempted_case_count` | Dataset size, selected prefix size, and number of recorded attempts |
| `dataset_coverage` | `subset` for a selected prefix or `full` when all 200 cases were selected |
| `status`, `termination` | `complete` when every selected case was attempted or `partial` when the run stopped early. Termination is `null`, `interrupted`, or `unexpected_runner_error`. |

Each case records `case_id`, `expected_intent`, `predicted_intent`,
`scenario`, `subtype`, `language`, `mode`, `model`,
`classification_latency_ms`, `status`, and `error_category`. Classification
latency uses a monotonic high-resolution clock. Optional fields use `null`.
A failed case has `status` set to `failure` and a `null` prediction. Known
operational categories are `llm_disabled`, `llm_unavailable`, `llm_timeout`,
`llm_response_error`, `llm_http_error`, and `classification_deadline`.
They are recorded per case and the run continues without keyword fallback.
Unexpected errors propagate and an interrupted or failed run attempts to
preserve its partial records. A forced process termination may prevent output.
Messages, rationales, raw responses, and unrelated environment variables are
omitted from the result.

For a five-case smoke test, `status: "complete"` with
`dataset_coverage: "subset"` means all five selected cases were attempted.
A complete 200-case run requires `status: "complete"`,
`dataset_coverage: "full"`, and 200 attempts. Status describes execution
coverage independently of classification success. Raw results support later
scoring. Phase 5.5.2.1 is implemented and technically accepted within its
offline scope. Phase 5.5.2 remains incomplete. Phase 5.5.2.2 Accuracy and
Scoring is also implemented and technically accepted within its offline scope.
Phase 5.5.2.3 Model Comparison is planned and has not started.

## Accepted offline verification

| Check | Verified result |
| --- | --- |
| Runner tests | 22 passed |
| Dataset tests | 43 passed |
| Existing offline regression | 322 passed |
| Distinct offline tests | 387 passed across the three non-overlapping batches |
| Total Pytest collection | 426, including 39 service-dependent tests excluded from the offline runs |
| Dataset validation | All 200 cases passed |
| Keyword smoke run | Five selected cases completed from the 200-case dataset |
| Source and dataset integrity | Production code, dependencies, and Dataset v1 unchanged |
| Git whitespace check | `git diff --check` passed |

The approved Dataset v1 SHA-256 remains
`f10f766b376f2c3fc6d9d92da201e4f75361cb949638fc39275e0e231d053f75`
after UTF-8 and LF normalization.

From the repository root, the offline test commands were:

```powershell
$env:LLM_ENABLED = 'false'
& .\.venv\Scripts\python.exe -B -m pytest tests/test_benchmark_runner.py -q -p no:cacheprovider
& .\.venv\Scripts\python.exe -B -m pytest tests/test_benchmark_dataset.py -q -p no:cacheprovider
& .\.venv\Scripts\python.exe -B -m pytest tests/ -q -p no:cacheprovider --ignore=tests/test_integration.py --ignore=tests/test_product_agent.py --ignore=tests/test_refund_agent.py --ignore=tests/test_structured_integration.py --ignore=tests/test_supervisor_integration.py --ignore=tests/test_benchmark_runner.py --ignore=tests/test_benchmark_dataset.py
```

The regression command excludes the runner and dataset tests because they
run separately. The five service-dependent exclusions account for 39 cases:

| Excluded file | Cases |
| --- | ---: |
| `tests/test_integration.py` | 17 |
| `tests/test_product_agent.py` | 6 |
| `tests/test_refund_agent.py` | 5 |
| `tests/test_structured_integration.py` | 6 |
| `tests/test_supervisor_integration.py` | 5 |

The historical 246-test baseline came from an earlier verification batch.
Its command and test IDs are unavailable, so the individual 76-case
difference has not been reconstructed.

## Accepted limitations and deferred hardening

- External cancellation outside the per-case exception handler may leave
  `status: "partial"` with a `null` termination field.
- Persistence of results on external interruption and restoration of the
  environment after that interruption have no dedicated automated tests.
- Dataset validation and fingerprint calculation read the file separately.
  Replacing the file between reads could cause validation and hashing to
  observe different contents.
- Cooperative cancellation can extend measured latency beyond the
  configured classification deadline.
- Forced process termination may prevent partial results from being written.
- Live LLM runner verification and formal model evaluation are pending.
  Formal model accuracy and comparison results are unavailable.

Before formal full-dataset LLM evaluation, harden external cancellation
and test interrupted persistence and environment restoration. Validate and
hash a single dataset snapshot. These changes are deferred from the accepted
Phase 5.5.2.1 offline scope.


## Offline scoring

From the repository root in the project virtual environment, score an existing
runner result using the commands below. Replace the example path with the raw
result file. The standalone scorer uses Python's standard library and local dataset and configuration helpers. It reads raw runner JSON without importing the runner or classifiers. It requires no inference, services, or network access.

```powershell
python -m benchmarks.score_intents --help
python -m benchmarks.score_intents --input benchmarks/results/intent-keyword-example.json
```

The CLI accepts runner schema v1. It checks all fields, case statuses, numeric
types, and mode and model consistency. It verifies a single local Dataset v1
snapshot against the approved LF-normalized SHA-256 and checks each recorded
case against the selected dataset prefix, including its order, expected intent,
scenario, language, and subtype. It rejects duplicate JSON keys, duplicate case
IDs, non-finite or negative latency, and inconsistent counts. A partial run may
have zero attempts or a null termination. A terminal case error, when recorded,
must be the last row and must agree with the partial run's termination.

### Numeric representation

The scorer parses fractional and exponent JSON tokens as `Decimal`. It
validates signs and compares the configured timeout with the classification
deadline before converting accepted values to floats. This prevents a
negative input such as `-1e-999` from passing as rounded negative zero.
Latency and temperature accept mathematical zero, including signed zero.
Timeout and deadline must be strictly positive. A nonzero value must
convert to a finite, nonzero float. Subnormal floats are accepted when the
conversion remains nonzero. The scorer rejects numeric overflow, underflow
to zero, NaN, Infinity, booleans in numeric fields, and invalid types.
Integer-only fields still require JSON integers. Output uses ordinary JSON
numbers.

### Metrics and denominators

- Attempted equals valid predictions plus recorded failures. Valid predictions
  equal correct plus incorrect valid predictions. Unattempted selected cases
  equal selected minus attempted.
- Overall accuracy is correct divided by attempted. Valid-prediction accuracy
  is correct divided by valid predictions. Failure rate and valid prediction
  rate use attempted as their denominator. Every recorded failed attempt counts
  once, including an interrupted or unexpected runner error. Abort metadata
  alone adds no attempt. Zero denominators produce JSON `null`.
- Groups report the same counts and rates by expected intent, scenario, language,
  and applicable ambiguity subtype. Empty groups remain visible.
- Precision is TP / (TP + FP), recall is TP / (TP + FN), and F1 is
  2TP / (2TP + FP + FN) for each intent. A recorded failure adds a false
  negative for its expected intent and no false positive. Macro F1 averages
  all four intent F1 values. If any F1 is undefined, Macro F1 is `null` and
  the output lists those labels. A label with no actual examples but at least
  one false positive has F1 of zero.
- The confusion matrix has actual-label rows and predicted-label columns
  ordered as order, refund, product, and support, plus a fifth prediction
  column for failures. Matrix cells sum to the attempted count.
- Latency summaries separately cover all recorded attempts and valid predictions.
  Each includes count, minimum, maximum, arithmetic mean, median, and P95 in
  milliseconds. P95 uses the value at one-based rank `ceil(0.95 × n)` in the
  ascending sorted sample. Empty samples have count zero and null statistics.
  The scorer does not infer cold or warm starts.
- Failure counts preserve operational categories, including HTTP operation
  timeouts and classification deadlines. Recorded interruptions and unexpected
  runner errors are counted in a separate terminal category.

### Scoring output schema v1

The CLI prints a short summary and exclusively creates
`benchmarks/results/score-v1-<raw-result-sha256>.json`. Output is deterministic
UTF-8 JSON and uses the existing Git ignore rule. The raw input remains
unchanged. Exit codes are 0 for success, 2 for an invalid CLI invocation or
input schema, and 1 for I/O errors or an existing output.

After a handled write or close failure, the scorer attempts to remove only
the incomplete file created by that invocation. It checks file identity
before deletion, leaves existing or replaced outputs in place, and reports
cleanup failures. The identity check and deletion are separate, non-atomic
operations. Forced process termination or power loss can leave a partial file.

| Top-level field | Content |
| --- | --- |
| `schema_version` | Scoring schema version, currently 1 |
| `source` | Raw input basename, exact byte SHA-256, and runner schema version |
| `dataset` | Approved dataset version and normalized SHA-256 |
| `execution` | Original mode, model, coverage, status, counters, Git provenance, UTC timestamp, Python and Ollama versions, and effective LLM configuration |
| `evaluation_eligibility` | Status and reasons, including `dataset_subset` or `partial_run` |
| `counts`, `rates`, `groups` | Overall and grouped classification results |
| `per_intent`, `macro_f1`, `macro_f1_undefined_labels` | Intent-level classification metrics and four-label aggregate |
| `confusion_matrix`, `latency_ms`, `failure_counts` | Prediction and failure distribution, timing summaries, and error counts |

`full_dataset_eligible` requires a complete valid run with 200 selected,
attempted, and recorded cases and all approved IDs in order. Operational
classification failures may occur in an eligible run. Subsets and all partial
runs produce `diagnostic_only`, including a partial run with a terminal error
on the 200th case. Eligibility describes structural coverage. Authentic
inference, a trusted execution environment, and compliance with a model
comparison protocol require independent evidence.

### Offline verification

The accepted offline run passed 95 scoring tests, 22 runner tests, 43 dataset
tests, and 322 existing offline regression tests. Those four batches contain
482 distinct passes. Pytest collected 521 tests, including 39 service-dependent
integration tests excluded from the offline runs. Synthetic full-dataset
fixtures exercised structural eligibility. All 200 Dataset v1 cases passed
validation, and the approved LF-normalized SHA-256 remains
`f10f766b376f2c3fc6d9d92da201e4f75361cb949638fc39275e0e231d053f75`.

From the repository root, the verification commands were:

```powershell
$env:LLM_ENABLED = 'false'
& .\.venv\Scripts\python.exe -B -m pytest tests/test_benchmark_scoring.py -q -p no:cacheprovider
& .\.venv\Scripts\python.exe -B -m pytest tests/test_benchmark_runner.py -q -p no:cacheprovider
& .\.venv\Scripts\python.exe -B -m pytest tests/test_benchmark_dataset.py -q -p no:cacheprovider
& .\.venv\Scripts\python.exe -B -m pytest tests/ -q -p no:cacheprovider --ignore=tests/test_integration.py --ignore=tests/test_product_agent.py --ignore=tests/test_refund_agent.py --ignore=tests/test_structured_integration.py --ignore=tests/test_supervisor_integration.py --ignore=tests/test_benchmark_runner.py --ignore=tests/test_benchmark_dataset.py --ignore=tests/test_benchmark_scoring.py
& .\.venv\Scripts\python.exe -B -m pytest tests/ --collect-only -q -p no:cacheprovider
& .\.venv\Scripts\python.exe -B -m benchmarks.validate_dataset
```

The existing keyword diagnostic selected and attempted five cases. It
recorded five valid predictions, one correct, four incorrect, and zero failed.
Overall accuracy and valid-prediction accuracy were both 20%. Macro F1 was
`null` and eligibility was `diagnostic_only`. These values apply only to the
five-case prefix. Representative full-dataset accuracy and formal model
comparisons remain unavailable. Both the raw and scored artifacts were
preserved byte for byte. See the [roadmap prerequisites](../ROADMAP.md#phase-552-and-subsequent-benchmarking)
before formal full-dataset LLM evaluation.
