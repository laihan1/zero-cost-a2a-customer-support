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
| `status`, `termination` | `complete` after all selected cases are recorded and execution finalization and environment restoration succeed. An interrupted classification run remains `partial` even if every selected case has a row. Termination is `interrupted` or `unexpected_runner_error` only when the corresponding terminal row is present. Otherwise it is `null`. |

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
scoring. See the [current runner hardening record](#phase-55231-runner-hardening)
and the [remaining model comparison steps](../ROADMAP.md#phase-552-and-subsequent-benchmarking).

## Accepted offline verification

This is the historical Phase 5.5.2.1 verification record. The latest counts
are in [Accepted Windows offline verification](#accepted-windows-offline-verification).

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

## Phase 5.5.2.3.1 Runner Hardening

Implemented and technically accepted within the Windows offline verification
scope. The runner validates and fingerprints one captured UTF-8 dataset
snapshot. It normalizes CRLF and CR to LF for the fingerprint, matching the
scorer and preserving the approved Dataset v1 digest and original case contents.

Observable external cancellation takes precedence over the classification
deadline. HTTP operation timeouts and classification deadlines retain their
existing error categories. Recorded rows determine the attempted count and
termination. If recording is interrupted, the runner makes one recovery attempt
for an available outcome when its row is absent. It keeps the recorded dataset
prefix without duplicating rows. An interrupted classification run stays
`partial` and scores as `diagnostic_only` even when all selected cases have rows.

Two blocking defects were reproduced before correction and verified with
targeted offline regression tests:

- An interruption at case append could lose a recoverable outcome or leave
  termination metadata that the scorer rejected. Bounded row recovery and
  reconciliation from recorded rows correct both paths.
- Runner finalization could replace the original classification exception. The
  runner now captures the primary exception before finalization. Secondary
  finalization, restoration, and persistence failures are reported while the
  primary exception remains observable.

Environment restoration and result persistence are attempted independently.
Restoration preserves the original values and presence or absence of
`LLM_ENABLED` and `LLM_MODEL` where possible. The runner serializes valid JSON,
writes it to a securely created temporary file in the destination directory,
and closes the file before exclusive publication. Publication preserves existing
destinations. The Windows branch was verified, and the implemented POSIX branch
awaits testing on a POSIX host.

### Accepted Windows offline verification

These results are from implementation acceptance on Python 3.13.15. The
documentation closeout used file integrity checks and dataset validation.

| Check | Accepted result | Pytest time |
| --- | ---: | ---: |
| Runner | 53 passed | 0.71 s |
| Dataset | 43 passed | 0.39 s |
| Scorer | 95 passed | 0.20 s |
| Existing offline regression | 322 passed | 6.38 s |
| Distinct offline tests | 513 passed | |
| Full collection | 552 collected | 0.44 s |
| Service-dependent collection | 39 excluded from execution | 0.13 s |
| Dataset validator | All 200 cases passed | |

The 513 distinct passes comprise the previous 482-test baseline, 21 initial
hardening tests, and 10 targeted correction tests. All 31 additions are runner
tests. The four test batches are disjoint. The regression batch excludes the
three separately executed benchmark suites and the five service-dependent
files listed below. On Windows the offline batch ran outside the filesystem
sandbox to allow asyncio to create its local socket pair. LLM tests used
simulated inference.

```powershell
$env:LLM_ENABLED='false'
$excluded=@('integration','product_agent','refund_agent','structured_integration','supervisor_integration')
$benchmark=@('benchmark_runner','benchmark_dataset','benchmark_scoring')
foreach ($suite in $benchmark) {
  Write-Output "Suite: test_$suite.py"
  .\.venv\Scripts\python.exe -B -m pytest "tests/test_$suite.py" -q -p no:cacheprovider
  if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
$ignore=($excluded + $benchmark) | ForEach-Object { "--ignore=tests/test_$_.py" }
Write-Output "Existing offline regression"
.\.venv\Scripts\python.exe -B -m pytest tests/ -q -p no:cacheprovider @ignore
if ($LASTEXITCODE) { exit $LASTEXITCODE }
Write-Output "Full test collection"
.\.venv\Scripts\python.exe -B -m pytest tests/ --collect-only -q -p no:cacheprovider | Select-Object -Last 2
if ($LASTEXITCODE) { exit $LASTEXITCODE }
Write-Output "Service-dependent test collection"
$serviceTests=$excluded | ForEach-Object { "tests/test_$_.py" }
.\.venv\Scripts\python.exe -B -m pytest @serviceTests --collect-only -q -p no:cacheprovider | Select-Object -Last 2
if ($LASTEXITCODE) { exit $LASTEXITCODE }
.\.venv\Scripts\python.exe -B -m benchmarks.validate_dataset
```

The service-dependent files are `tests/test_integration.py`,
`tests/test_product_agent.py`, `tests/test_refund_agent.py`,
`tests/test_structured_integration.py`, and `tests/test_supervisor_integration.py`.

### Accepted runner limitations

- Cooperative cancellation depends on the classification dependency returning
  control. A dependency that clears cancellation state may prevent detection.
  Cancellation and cleanup can extend latency beyond the classification
  deadline. Client cancellation does not establish that Ollama stopped generating.
- Case-record recovery is bounded. Forced termination, repeated interruption,
  or power loss can prevent a result from being saved. The temporary-file
  identity check and deletion are separate operations. Exclusive publication
  does not guarantee crash durability. POSIX publication remains unverified.
- The following phase verified live runner feasibility. Formal benchmark results remain pending.
  The LLM CLI limit remains 199 cases. Follow the
  [roadmap prerequisites](../ROADMAP.md#phase-552-and-subsequent-benchmarking)
  before full-dataset LLM evaluation.


## Phase 5.5.2.3.2 Live LLM Runner Verification

The user technically accepted both candidates on December 2, 2026, at commit
`6b990adba6ea0f877ae5e3a4a059f7e38ad78b60`. Documentation closeout is complete
and Git closeout is pending. The preceding Windows offline baseline was
513 distinct tests passed, 39 service-dependent exclusions and 552 collected.
Documentation closeout reran the offline validator for all 200 Dataset v1 cases.

### Environment and configuration

Windows 11 Pro, Ryzen 5 7500F, approximately 31.6 GiB visible system RAM,
AMD Radeon RX 7600 XT with 16,368 MiB dedicated VRAM, driver
`32.0.32029.2010`, Python 3.13.15, and Ollama CLI and server 0.40.19.

| Exact tag | Format | Quantization | Size (bytes) | Model digest |
| --- | --- | --- | ---: | --- |
| `qwen3:4b` | GGUF | Q4_K_M | 2,497,293,931 | `359d7dd4bcdab3d86b87d73ac27966f4dbb9f5efdfcc75d34a8764a09474fae7` |
| `qwen3:8b-q4_K_M` | GGUF | Q4_K_M | 5,225,388,164 | `500a1f067a9f782620b40bee6f7b0c89e17ae61f686b92c24933e4ca4b2b8b41` |

The approved 8B pull took 146.52 seconds, including digest verification and
manifest writing. The Ollama server model store was
`C:\Users\zhenhan\.ollama\models`. C: had 40.70 GiB free before the pull
and 35.19 GiB afterward. The installed 4B digest was unchanged.

Both runs applied process-local settings. `LLM_MODEL` used the exact tag above.

```text
LLM_ENABLED=true
LLM_BASE_URL=http://localhost:11434
LLM_TIMEOUT=15
LLM_TEMPERATURE=0
LLM_NUM_CTX=2048
LLM_NUM_PREDICT=64
LLM_THINK=false
LLM_KEEP_ALIVE=10m
```

The HTTP client applied a 15-second operation timeout. The runner separately
applied a cooperative 15-second classification deadline.

### Probe and runner results

The probes used the existing classifier through the runner deadline path.
Only the customer message was passed to classification. The candidate was
non-resident before Cold and was confirmed resident before each Warm probe.
Cold measures end-to-end classification including model loading. Pure model
loading time was not independently measured.

| Probe | Customer message | Expected | 4B prediction | 4B (ms) | 8B prediction | 8B (ms) |
| --- | --- | --- | --- | ---: | --- | ---: |
| Cold | Could you tell me when the parcel I already bought will reach my building? | order | order | 6299.19 | order | 6453.79 |
| Warm 1 | Please refund the payment for the lamp I sent back this morning. | refund | refund | 682.03 | refund | 693.90 |
| Warm 2 | Is the copper-colored travel mug available in a larger size? | product | product | 691.78 | product | 731.01 |
| Warm 3 | Can I reach your support team on a public holiday? | support | support | 687.56 | support | 779.35 |

The existing LLM runner selected and attempted the first five Dataset v1 cases
for each model. The runner and scorer both exited successfully in each run.

| Case | Expected | 4B prediction | 4B (ms) | 8B prediction | 8B (ms) |
| --- | --- | --- | ---: | --- | ---: |
| intent-001 | order | order | 731.67 | order | 707.80 |
| intent-002 | order | order | 686.48 | order | 714.67 |
| intent-003 | order | order | 736.47 | order | 736.47 |
| intent-004 | order | order | 777.72 | order | 707.08 |
| intent-005 | order | order | 690.25 | order | 809.83 |

| Measurement | 4B | 8B |
| --- | ---: | ---: |
| Warm mean (ms) | 687.12 | 734.75 |
| Warm median (ms) | 687.56 | 731.01 |
| Runner mean (ms) | 724.52 | 735.17 |
| Runner median (ms) | 731.67 | 714.67 |
| Runner p95 (ms) | 777.72 | 809.83 |
| Verification wall time (s) | 26.76 | 28.62 |

The 4B wall time excludes preflight and the 8B wall time excludes download.
Each run recorded nine classification requests and nine corresponding HTTP
200 responses. All four probes were correct, and all five runner predictions
were valid and correct. Timeouts, retries, and keyword fallbacks were zero.
Both raw runs record `status=complete`, `dataset_coverage=subset`, and
`termination=null`. Both scores record `diagnostic_only` with
`dataset_subset`. Source filenames and hashes, dataset fingerprints,
case counts, and latency summaries reconciled with the raw files.

### GPU and resource evidence

Both live runs logged the ROCm HIP backend on the RX 7600 XT and
`offloaded 37/37 layers to GPU`. The loaded context was 2,048.

| Measurement | 4B | 8B |
| --- | ---: | ---: |
| Ollama-reported `size_vram` (bytes) | 2,876,160,081 | 5,282,505,686 |
| Adapter dedicated baseline / sampled peak (GiB) | 2.54 / 5.40 | 3.44 / 8.71 |
| Adapter shared baseline / sampled peak (MiB) | 344 / 448 | 452 / 570 |
| System available RAM baseline / sampled minimum (MiB) | 16,639 / 13,741 | 16,094 / 10,916 |
| System CPU sampled range (%) | 24.4–57.1 | 20.4–68.9 |
| Approximate sampling interval (s) | 2.4 | 1.04 in the stable segment |
| Inference child sampled peak working set (GiB) | Unverified | 4.86 |
| Inference child sampled peak private memory (GiB) | Unverified | 4.94 |

Adapter-wide measurements include unrelated processes. Ollama `size_vram`
reports model allocation. Sampled peaks may miss brief excursions, and the
runs used different baselines and sampling intervals. GPU Engine utilization
and shared GPU memory capacity were not independently verified. The 4B
process sampling did not include the inference child. The 8B sampling
identified `llama-server.exe` as a child of the Ollama server. The user
accepted these non-blocking resource limitations for technical feasibility.
The formal comparison requires a consistent resource monitoring method.

### Preliminary comparison

The 8B warm mean was 47.63 ms higher, the runner mean was 10.65 ms higher,
and Ollama reported approximately 1.84 times the VRAM allocation. These are
small-sample diagnostic observations. Eighteen requests covered the same
nine messages across both models. The five Dataset v1 cases all expect
`order`. Full-dataset accuracy, statistically established performance
differences and final model selection remain open.

### Diagnostic artifact provenance

All six files below are local and Git-ignored under `benchmarks/results/`.
Each raw file represents a subset run and each corresponding scorer output
has `diagnostic_only` eligibility. The scorer records the source filename and
raw SHA-256. The files were hash-checked before and after documentation
closeout.

| Run | File | SHA-256 |
| --- | --- | --- |
| Keyword, no model, raw | `intent-keyword-2ff3a6bbe0a54485b0cbd39dba7fe75e.json` | `eda74d233b0f14d15902e85e24b7952c95e76e669d3bfc74697b27d9c1ee9faa` |
| Keyword, no model, score | `score-v1-eda74d233b0f14d15902e85e24b7952c95e76e669d3bfc74697b27d9c1ee9faa.json` | `34cb1f0a399dba84c967fa4f0374fa99be9be8648dbca6f59f93f8c2398977d6` |
| `qwen3:4b` raw | `intent-llm-9779d2ff3c244bf2ae26deb51cd3922a.json` | `9d0b727ca3865c30e623c8f93b35cc7f8c06ee909435d46693c1961d610b0236` |
| `qwen3:4b` score | `score-v1-9d0b727ca3865c30e623c8f93b35cc7f8c06ee909435d46693c1961d610b0236.json` | `0dc7a15931ba6551a9b3601047b8cdcbab1d15eca282c1a316e8169fc5b838f8` |
| `qwen3:8b-q4_K_M` raw | `intent-llm-f67723ba6b3e4fe6964fbebd71beb0f1.json` | `82ec33c48a871df12fc59f7d13e448fe3344e821184fe736fdc1db3bd18b0e26` |
| `qwen3:8b-q4_K_M` score | `score-v1-82ec33c48a871df12fc59f7d13e448fe3344e821184fe736fdc1db3bd18b0e26.json` | `8cee7d528f56872421d377988f44b92b9a82ad9f55b8773acc72e2221d5bf286` |

The approved Dataset v1 SHA-256 remains
`f10f766b376f2c3fc6d9d92da201e4f75361cb949638fc39275e0e231d053f75`.
The [roadmap approval gates](../ROADMAP.md#phase-552-and-subsequent-benchmarking)
apply before full-dataset LLM evaluation. The CLI limit remains 199 cases.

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

## Phase 5.5.2.3.3 Formal Comparison Protocol

Checkpoints A–E have offline technical acceptance under the frozen [Formal Comparison Protocol v1.0](FORMAL_COMPARISON_PROTOCOL.md). The accepted Windows baseline is **831 tests passed, 870 collected, and 39 service-dependent exclusions**. Phase 5.5.2.3.4 Full Dataset Benchmark remains pending.

| Checkpoint | Accepted scope |
|---|---|
| A | Frozen protocol for the keyword baseline, two Qwen3 candidates, Dataset v1, run order, safety controls, and selection rules |
| B | Guarded formal runner, case permits, and runner outcome and exit evidence |
| C | Authenticated loopback transport, Windows monitoring, persistent attempt claims, manifests, and hardware calibration |
| D | Evidence validation, scorer reconciliation, deterministic comparison and model selection, and comparison CLI |
| E | Stop-latch and full monitoring-window fixes, calibration binding, evidence producer and reader integration, and cross-slot ordering |

The isolated integration exercised all 1,000 classifications across the five formal-format slots, including 200 keyword cases. The 818 mock LLM requests comprised 800 classifications, six cold probes, and 12 warm-ups. The existing scorer and comparison reader consumed the producer's artifacts. Synthetic output has origin `isolated_offline_verification` and `formal_recommendation=null`. Execution authorization and post-execution evidence verification are separate checks. Missing completion evidence or unconfirmed drain blocks warm-up. The reader compares the first warm-up start with the verified completion time of the preceding slot and rejects overlap.

The approved desktop calibration fingerprint is `647e26c470d7d9153190d34043a4a30efc0255a1749571dbd5fd97def658bff9`. The approved thresholds are CPU median at most 22%, dedicated VRAM fluctuation at most 256 MiB, and valid coverage of at least 95% for applicable mandatory measurements. The CPU threshold reflects measured non-inference stability on this desktop. The distinct runtime stop and post-run model-selection thresholds remain as specified in the frozen protocol.

Formal execution remains disabled. The diagnostic LLM CLI limit remains 199 cases. Before formal execution, verify current hardware, driver, power scheme, counter mappings, and calibration applicability. Confirm live Ollama inference child attribution, backend and GPU offload, and reliable completion or cancellation evidence for each timed-out request. Stop the attempt when request-specific drain cannot be confirmed within 30 seconds. Verify independent authorization and evidence verification arrangements, approve the execution commit, and obtain separate explicit execution authorization. Writer-exit reconciliation was exercised offline. End-to-end cross-process session resumption remains unverified.

### Phase 5.5.2.3.4.2 Preflight implementation

The isolated session serves the existing authenticated runner channel and stops the session on an incomplete exchange. Attempt authorization is checked against the exact context before independent verification and checked again for expiration after verification. Formal evidence verification binds the slot, attempt, commit, authorization, index and artifact hashes. Formal LLM evidence also reconciles the Ollama versions, model identity, monitored processes, calibrated GPU mapping, ROCm HIP and 37/37 offload. The producer still supports only isolated evidence. The standalone formal CLI remains locked and the diagnostic limit stays at 199.

The coordinator stops on unresolved timeouts and issues no subsequent permits. Live evidence collection, independent authorization and evidence authority provisioning, and request-specific Ollama completion or cancellation attribution remain pending. Live diagnostics and formal execution require separate approval.

### Phase 5.5.2.3.4.2c Windows trust boundary acceptance

Accepted on 2026-12-03 for infrastructure and disposable probes. Evidence ID: acl-0c55c22cd68d4780a00699165e67e3cd. Runner effective-access checks passed. Authority confirmed native exit code 0, report presence, the success marker, and 12 matching path, owner, ACL and hash records. Authority captured PID 19276, parent PID 27596, creation time 14:21:58 Asia/Kuala_Lumpur, and two valid GPU dedicated-memory samples. Local evidence remains outside Git in the protected before/after CLIXML snapshots and the raw Runner report named by the evidence ID.

### Phase 5.5.2.3.4.2d integration plan

1. Add a local Authority adapter for issuance, protected consumption, and independent review. Bind expiring grants to the approved commit, frozen fingerprints, session, schedule, scope and exact slot/attempt context. Consume each grant atomically in Authority-owned SQLite before launch. Protect the database, journal/WAL/SHM and parent. Retain consumption on crash and require fresh approval for replacements.
2. Integrate the protected Windows launcher with formal_session.py, formal_attempt_store.py and the existing coordinator, authenticated loopback, sampler and permit protocols. Runner writes raw artifacts only within the benchmark tree. It cannot write authorization, consumption, trusted runtime or final records. Preserve the 30-second drain ceiling and terminal stop with no further permits or warm-ups on unresolved drain. Keep the public formal CLI locked and diagnostic limit at 199.
3. Collect launcher, process and monitoring evidence under Authority control, reconcile writer exit, and seal snapshots and hashes under protected storage. Wire the independent review into compare_intent_runs.py. Verify provenance, commit, session, scope, attempt, exact index and artifact hashes, and cross-slot order. Missing corroboration or drift withholds formal acceptance.
4. Stage the approved checkout and runtime under the trusted tree. With both accounts, verify resolved paths, owners, parent ACLs and redirection for the launcher/config, verifier, Git and imported project modules, base Python executable/DLLs/stdlib, virtual environment and pyvenv.cfg, site-packages/.pth/native extensions, PowerShell and sampler helpers, and Ollama executable, model storage and independent logs. Check working directory, PATH, PYTHONPATH, user site, DLL/module search and temp paths for Runner-writable inputs. Record the deployed paths. Personal-profile development installations remain outside the accepted deployment.
5. Run targeted offline tests for malformed/expired/mismatched grants, concurrent replay, crash after consumption, bad peers, PID reuse or missing monitor evidence, artifact substitution, unverified provenance, cross-slot overlap and terminal drain with zero further requests. Require actual deployed ACL checks and independent offline review, plus unchanged fingerprints and the default lock. Live Ollama attribution, ROCm HIP, GPU offload and request-specific drain remain separate. No formal readiness claim is made.

Integration implementation and live diagnostics remain pending separate approval.

#### Phase 5.5.2.3.4.2d offline increment

The Authority ledger stores exact, expiring execution grants in SQLite. Consumption uses a serialized transaction and a committed record survives caller exit. The ledger provides separate review bindings and checks the fingerprint of the protected Authority observation at review time and again at read time. An isolated producer test uses the real consumption callback. The comparison reader binds incomplete-attempt completion reviews to their slot. Review records require a consumed grant and human corroboration of the protected observations. The ledger does not collect those observations.

The desktop still reports the approved RX 7600 XT and driver. The workspace virtual environment resolves to a Python base and standard library in the Authority personal profile. Ollama and the benchmark source also resolve outside the dedicated trusted tree. These observations identify development paths and do not establish deployed runtime isolation. The protected launcher, formal producer, independent runtime collector, and two-account verification of the deployed dependencies remain pending. Preserve the standalone formal lock and the 199-case diagnostic limit. No live inference or formal requests were issued.

Offline verification: 105 targeted tests passed. The full offline suite passed 843 tests, with 882 collected and the same 39 service-dependent exclusions.

#### Phase 5.5.2.3.4.2d isolated launch, sealing, and staged runtime

The isolated launcher commits one launch admission against an exact, consumed, unexpired Authority grant before starting the fixed synthetic worker. The worker installs MockTransport before opening the control channel. The Authority reads the launched child's OS PID, parent PID, creation time, and resolved executable while the peer waits. It records exit and detached monitoring samples and compares a hash-checked protected copy of the evidence tree. Fixture observations and recommendations cannot be promoted to formal reviews. The existing public formal CLI remains locked.

The offline runtime is staged under the dedicated trusted tree at offline-2d. Its interpreter, Python DLL, isolated path configuration, packaged imports, verifier and native modules resolved under the trusted runtime or Windows system tree during the Authority probe. The Runner proof requires an interactive credential for the existing non-administrator account and the staged verify-runtime-acl.ps1. Directory ACL listings and the Authority run do not substitute for that account check. The production formal-origin producer, credentialed launch and independently attributed live collector remain pending.

Authority observed valid CPU and available-RAM counters and two enumerated GPU adapter counters. The exact frozen dedicated-VRAM counter for LUID 0x00000000_0x02C562E6 returned no data. Retain the frozen record and withhold deployment acceptance for formal runs until the current GPU instance and counter mapping are independently reconciled and approved. No inference was issued.

Final offline recheck: 7 targeted Authority and isolated end-to-end tests passed. The full offline run passed 844 tests, with 883 collected and 39 service-dependent exclusions.

#### Deployed Runner ACL acceptance and current adapter reconciliation

The retained two-account offline runtime proof acl-runtime-cdb929498c1445eba9e5f9a3c8582a76 confirms effective Runner rights, 250 matching resolved Python inputs, 50 matching native modules, and 285 unchanged Authority snapshot entries. The Authority before/after CLIXML and JSON stay in protected; the Runner JSON and token report stay in raw. This supersedes the earlier pending Runner ACL item for the tested offline image.

A no-inference DXGI enumeration identified the RX 7600 XT by vendor 1002, device 7480, subsystem E4851DA2 and 17118203904 dedicated bytes. Its current LUID is 0x00000000_0x00010E17. The other current instance belongs to Microsoft Basic Render Driver. Both PDH instances reported valid status. The AMD identity agrees with the frozen calibration, whose LUID 0x00000000_0x02C562E6 has no current PDH sample. The reason the Windows runtime identifier changed was not independently established. Preserve the original calibration and stop formal sampler admission until there is a separately approved mapping decision.

The Authority-side sampler admission helper checks the observed LUID, exact paths, monitor identity and sampler hash before starting the existing PowerShell sampler. Mapping drift latches a monitoring failure before any process is spawned. Tests use a simulated launcher. The accepted deployed offline image was preserved. The formal-origin producer and cross-account benchmark worker launch remain pending; the ACL evidence covers resolved runtime inputs rather than that execution path.

Sampler admission verification: 2 targeted tests passed. Full offline regression: 846 passed, 885 collected, and 39 service-dependent exclusions.

#### GPU mapping applicability proposal and offline formal evidence seal

The Authority-only record gpu-mapping-8168b9c6160b40b6a4e08a85b83bd00c is stored outside Git. The applicability.json SHA-256 is 22634fe0fc90678acbf8cf049982d62d4922e9e865547535109bb28bec41f72c. The record pins the frozen calibration and hashes its DXGI, host/PCI and PDH observations. It binds host, boot, driver, PCI identity, exact counter paths and UTC observation timestamps. The current RX 7600 XT LUID is 0x00000000_0x00010E17. The cause of the difference from the frozen LUID is unverified. The proposal expires after 24 hours or on boot, hardware, driver, mapping or evidence drift.

Protocol v1.0 permits preparing and independently reviewing mapping evidence before formal results. It does not specify replacing the adapter identity in a frozen calibration with a detached record. The admitted sampler and formal verifier still require the frozen mapping. A separately approved supplement would need to bind the exact mapping-record digest and scope to authorization, monitoring, session evidence and comparison verification, while preserving the original protocol and calibration fingerprints, thresholds and other gates. No replacement mapping was activated.

The formal evidence sealing API now requires the independent expected index digest and a matching protected session review before copying evidence. It copies and hash-checks referenced artifacts and runs the comparison verifier against the protected copy with the Authority ledger. It publishes the final seal only after complete independent verification. A simulated evidence bundle exercises this path, including missing review and tampering. This is a verification path and cannot launch a benchmark. The accepted deployed offline runtime was preserved. The production formal-origin producer and credentialed cross-account worker transport remain pending.

Verification: 10 targeted tests passed. Full offline regression: 854 passed, 893 collected and 39 service-dependent exclusions.

#### GPU Mapping Applicability Supplement 1.0

The user approved exactly one mapping supplement. The Authority-only supplement.json SHA-256 is 1e99303a161b4130ce21f8cf8970646dca3b364e22761bf851fee81d721a04e8. Its separate approval.json SHA-256 is 2fe8cdb66d528907056c7e6e3b9754848eee6469410f21b715142ffe5c5fb689. Both records are under protected/gpu-mapping-supplement-v1 and bind the unchanged proposal 22634fe0fc90678acbf8cf049982d62d4922e9e865547535109bb28bec41f72c and the frozen calibration. The Authority runtime revalidated the retained DXGI/PDH observations and independently queried current CIM host boot and PCI/driver evidence. The authorized scope is counter mapping only. No inference or formal execution is authorized. Expiry, reboot, identity or data drift all require reevaluation and separate approval.

The ledger binds both mapping fingerprints to exact issuance, consumption, one-time sampler admission and post-execution review. Sampler setup rechecks protected approval and current identity, then includes the binding in its protected configuration. The formal index producer binds the approved draft to a consumed session grant. The comparator requires an independent mapping verifier for mapped indexes, validates monitoring against the separately approved mapping and carries both fingerprints into every independent evidence review. The formal seal uses the protected verifier; the public benchmark CLI remains hard-locked.

The updated offline runtime under trusted/offline-2d-supplement passed the two-account ACL and actual runtime input audit. Accepted evidence ID: acl-runtime-38eb4e57acc54245b2a829a257bce8e0. The Authority and non-administrator Runner inventories match for 254 input paths and 50 native modules. The protected Authority before/after snapshots match on all 289 path, owner, ACL and hash records. Authority snapshots and the Authority JSON remain in protected. Runner JSON, token and handshake files remain in raw. This audit covers the deployed offline verifier runtime.

On 2026-12-04, the updated runtime passed the retained dual-account audit `acl-runtime-651a648df04149e7a5650057972e6099`. The two inventories match on 255 resolved paths and 50 native modules. All 290 protected before and after snapshots match. Retained Authority observation `x-08a5e5c9ec8f476582a941a537d1f7b8` binds the local Runner SID and loopback PID 15756 to the native process creation time and protected Python executable. The native exit code was 1 as expected after the coordinator denied dispatch. The ledger confirms consumption before admission and process creation. Replay and subsequent permits were denied. The raw result and receipt contain zero attempted cases. Acceptance covers the cross-account simulated worker.

The independent collector owns the admitted sampler and periodically revalidates the approved GPU mapping. The coordinator withholds permits after missing or invalid measurements, process identity drift, mapping drift, or interruption. The Authority seals the collector observations separately. A supplemented formal comparison requires a separate Authority continuity review bound to the exact monitoring artifact and index.

Supplement integration verification: 121 targeted tests passed. Full offline regression: 859 passed, 898 collected, and 39 service-dependent exclusions.

### Phase 5.5.2.3.4.2d Final Runtime Acceptance

Accepted on 2026-12-04 within the isolated Windows verification scope. Dual-account audit `acl-runtime-73d4648336a24817aefa976d0011b734` matched 256 resolved runtime input paths and 50 native modules. Independent review matched all 291 before and after path, owner, ACL and hash snapshots against the current deployment. The Runner token was non-administrative. The ledger, sampler configuration and Authority seals were protected. Runner output remained under the raw root.

Protected observation `m-ee05228ce9fe447fb328b38ee80a0a08` contains six consecutive CPU, available-RAM and dedicated-VRAM sampling slots and eight approved GPU mapping checks. The verified listener PID was 12124 and no inference child was present. The sampler interruption produced native exit code 1 and latched `monitoring_failure`. Runner PID 31712 matched the local account SID, native creation time, protected executable and authenticated loopback peer. The worker exited with native code 1. The coordinator issued one simulated permit, denied dispatch and denied the subsequent permit. The raw receipt and protected seals agree on the stop, and the raw result contains zero attempted cases.

The protocol, dataset, calibration, GPU mapping proposal, supplement and approval fingerprints all match. With `LLM_ENABLED=false`, Pytest collected 912 tests. The offline run passed 873 tests with zero failures, errors or skips and excluded 39 service-dependent tests. No inference or formal benchmark requests were made. All 818 formal requests and all diagnostic inferences remain unauthorized. The formal CLI remains locked and the diagnostic ceiling is 199 cases.

This isolated acceptance left live preflight and formal execution open. The Phase 5.5.2.3.4.3 record below records the subsequent preflight acceptance scope. Formal execution still requires an independent readiness decision, an approved execution commit, separate execution authorization, and post-execution evidence review.

### Phase 5.5.2.3.4.3 Revised Acceptance

**COMPLETE — REVISED ACCEPTANCE SCOPE; LIVE TIMEOUT DRAIN NOT VERIFIED.**

On 2026-12-05, the user explicitly removed successful live Ollama timeout drain from the additional Phase .3 closure criteria. Both live model normal completions and isolated drain safety controls were verified. The latest live drain diagnostic completed normally before its diagnostic deadline. Follow-up zero-inference measurements characterized partial attribution and idle metadata latency, with active-inference timing still unknown. The six frozen fingerprints and Formal Comparison Protocol v1.0 remain unchanged.

| Revised criterion | Verified evidence |
| --- | --- |
| 4B live normal completion | `live-model-diagnostics-79e5432376234749ba6746b6a62e59d6`, result SHA-256 `87a86b036e957e4a8b17f46afeabecda39507b28313eca94c78fad96e2fd35e6`. HTTP 200, `done=true`, `done_reason=stop`, intent `order`, cold latency 5.564958 s. |
| 8B live normal completion | `live-model-diagnostics-d3935e48d7094f098fe9b4ba1e74578f`, result SHA-256 `ee46926c20ebc74eab4467bab22442a0dbe272d61c2b4d2c804c7a078ca0ee23`. HTTP 200, `done=true`, `done_reason=stop`, intent `order`, cold latency 6.559841 s. |
| Independent Authority and single-use grants | Each of the six dispatched diagnostics reconciled to one consumed chat grant and one consumed monitoring grant. The 8B grant binds the protected 4B predecessor. The earlier blocked 8B chat grant remains revoked and unconsumed. |
| Protected runtime and Runner ACL | `acl-runtime-3f3ec410484f4a3db6c1bf511538acd9`. Authority and non-admin Runner inventories matched on 258 inputs and 50 native modules. All 293 snapshots and 10 affected deployment hashes were checked. |
| Process attribution and continuous monitoring | Both accepted live seals bind listener and runner native identity, ROCm HIP, 37/37 GPU offload and actual context 2048. The 4B seal has 8 valid formal slots and 7 of 8 eligible supplements. The 8B seal has 9 valid formal slots and 9 eligible supplements. Completion-boundary ages were approximately 0.395323 s and 0.454064 s. Both Authority samplers exited normally with native code 0. |
| Original upstream drain in isolation | The Windows loopback fixture retained the original exchange after the caller deadline and verified the terminal response and native fixture runner. The drain seal SHA-256 is `c96e92aa48f99a9da151037104df782d5f047e606dadc3a0a6c4cc79da5945ca`. |
| Timeout result preservation | The same fixture retained a separate `client_timeout` record after confirming drain and produced no successful classification seal. |
| Subsequent dispatch denial | The fixture ledger retained the session dispatch stop. A subsequent grant remained unconsumed and could not authorize a replacement dispatch. |
| 30-second deadline enforcement | Offline boundary cases accept verification at exactly 30 seconds and reject late response or late verification. |
| Fail-closed behavior | Offline cases reject incomplete or malformed responses, replacement request identifiers, ambiguous attribution, connection loss and monitoring interruption. Unconfirmed drain retains `server_drain_unconfirmed`. |
| Full offline regression and documentation review | 1,042 collected, 1,003 passed, zero failed, zero skipped, and 39 service-dependent exclusions. The run used `LLM_ENABLED=false` and excluded only the five service-dependent files listed above. |

The six retained actual diagnostic sessions were independently reconciled with their Authority ledgers and available evidence. The three earlier 4B attempts retained their completion rejection, generation-limit rejection and monitoring freshness rejection. The two accepted normal-completion records are identified above. The sixth session, `live-model-diagnostics-4d6657f7e490465c98b77c9b4315f21a`, completed normally in 4.429335 s before the early deadline. Its result SHA-256 is `e8d95ee67ec0b978876bd485a97cb75d2bd8be47b5183d293c473b0ce142f6a3`. It remains a normal completion and provides no live timeout drain acceptance.

#### Residual risks and mandatory stop

- Live diagnostic-induced timeout drain is **NOT LIVE-VERIFIED**.
- Naturally occurring 15-second production timeout drain is **NOT LIVE-VERIFIED**.
- Active-inference `/api/ps` timing is unverified. The zero-inference measurement measured idle metadata and partial attribution. See protected record `trigger-feasibility-cb3aefd639604fb788962bf320effbc3`.
- Actual inference process termination remains disabled. Isolated fixture success establishes the tested isolation behavior only. Live Ollama drain success remains unverified.
- When request-specific drain cannot be independently confirmed within 30 seconds during future execution, enforce `server_drain_unconfirmed`, stop the affected attempt, preserve available evidence, and deny subsequent dispatch or warm-up. The scope adjustment applies to Phase .3 closure only.

Phase 5.5.2.3.4.4 assessed these residual risks in the [readiness acceptance record](#phase-552344-formal-benchmark-readiness-acceptance). The formal CLI remains hard-locked, the diagnostic ceiling remains 199, and all 818 formal requests remain unauthorized. Any additional diagnostic or formal execution requires separate explicit authorization.

### Phase 5.5.2.3.4.1 Protected Execution Integration

The protected session coordinates the frozen sequence and uses the existing Authority ledger, sampler, Runner transport, scorer and independent archive review. The Authority operator supplies native preflight, residency, backend and monitoring observations and handles separately authorized model management. The session owns probe inference and the formal worker owns case inference. The public CLI remains locked.

The final offline baseline for the validated implementation is 1,067 collected, 1,028 passed, and 39 service-dependent exclusions, with zero failures or skips. It includes the production Authority monitoring and Runner Git preflight fixes.

The attempt journal commits dispatch before the permission reply. A lost reply leaves a potentially dispatched request and stops progression. Without approved request-specific completion evidence, the coordinator stops with server_drain_unconfirmed inside the 30-second ceiling. Live timeout drain and process termination remain outside this acceptance.

The formal session builds an `AuthorityOperator` from its approved service settings. It checks the listener and resident model using GET-only metadata, binds the startup log to the native child PID, parent, creation time and approved executable, and admits the real sampler before applying unloaded and resident baselines. The formal sampler checks both CIM and native process image paths before publishing child memory. The watchdog rechecks mapping and process identity. Unavailable or stale observations stop progression. The Authority still supplies the per-attempt grant and explicit model preparation callback, and an independent current mapping observation. The operator issues no grants and sends no model control requests.

The approved runtime must bind `ollama_executable`, `inference_executable`, their `_sha256` fields, `ollama_log`, `ollama_cli`, `sampler_path`, `sampler_sha256`, and `adapter_luid` in its service settings. The preparation callback is invoked only at an authorized unloaded boundary. It must confirm no prior request is outstanding and provide a separately authorized model transition where one is necessary. The session itself supplies probe text and records the dispatch and outcome. Do not supply live preparation or issue real grants during verification.

### Phase 5.5.2.3.4.2 Synthetic Cross-Account Deployment Check

ACL evidence `acl-runtime-4436ede9e62d4c7eab949794a481da33` and the corresponding synthetic deployment exercise were accepted for the earlier candidate. The [readiness acceptance record](#phase-552344-formal-benchmark-readiness-acceptance) records revalidation of the committed protected deployment.

After approval, run from the reviewed repository root as the Authority. Use a fresh staged copy and preserve the historical runtime. The local Runner password is entered only at the prompts. The fixture uses a disposable Authority ledger and copies the synthetic evidence to distinct raw and protected directories.

```powershell
$ErrorActionPreference = 'Stop'
$source = 'C:\A2A-Benchmark\trusted\offline-2d-supplement'
$stage = Join-Path (Split-Path $source) ('phase-4-2-' + [guid]::NewGuid().ToString('N'))
Copy-Item -LiteralPath $source -Destination $stage -Recurse
$files = @(git ls-files -- benchmarks) + @(git ls-files --others --exclude-standard -- benchmarks)
foreach ($file in $files) {
    if ($file -notlike 'benchmarks/windows_acl/*' -and $file -match '\.(py|ps1|json|md)$') {
        Copy-Item -LiteralPath $file -Destination (Join-Path "$stage\app" $file)
    }
}
Copy-Item -LiteralPath 'benchmarks\windows_acl\verify-runtime-acl.ps1',
    'benchmarks\windows_acl\verify-runtime-runner.ps1', 'benchmarks\windows_acl\verify_runtime.py' -Destination $stage
[Security.Principal.WindowsIdentity]::GetCurrent().User.Value |
    Set-Content -LiteralPath "$stage\authority.sid" -Encoding ascii
& "$stage\verify-runtime-acl.ps1"
Get-Acl -LiteralPath $stage, "$stage\authority.sid", "$stage\app\benchmarks\formal_fixture_worker.py"
Get-FileHash -LiteralPath "$stage\authority.sid", "$stage\app\benchmarks\formal_fixture_worker.py"

$env:A2A_VERIFY_CROSS_ACCOUNT = '1'
$env:A2A_SYNTHETIC_RUNTIME = $stage
$env:LLM_ENABLED = 'false'
try {
    & .\.venv\Scripts\python.exe -B -m pytest -s -q -p no:cacheprovider tests/test_formal_session.py::test_complete_isolated_session
    if ($LASTEXITCODE -ne 0) { throw 'Synthetic cross-account verification failed.' }
} finally {
    Remove-Item Env:A2A_VERIFY_CROSS_ACCOUNT, Env:A2A_SYNTHETIC_RUNTIME
}
```

Review the two-account ACL inventory, 818 synthetic calls, four authenticated native zero-exit Runner records, isolated recommendation status, and formal archive rejection after relabeling. Retain the scratch evidence for review. The staged account must be able to query the Authority's native TCP peer token. A failure stops the fixture before inference. This exercise does not approve an execution commit, authorize formal inference or revalidate the current GPU mapping.

#### Protected checkout preparation after commit approval

Use a fresh candidate directory. Run the following from the repository as the Authority only after the exact execution commit has been approved. The commands copy already installed dependencies, create a clean local checkout, and rerun the Windows ACL check. They leave the historical deployment and evidence in place.

The checkout must preserve the protocol's LF bytes and the locked synthetic worker's CRLF bytes. The two path-specific Git attributes enforce this independently of the local checkout defaults.

```powershell
$ErrorActionPreference = 'Stop'
$repo = (Get-Location).Path
$commit = Read-Host 'Approved 40-character execution commit'
if ($commit -notmatch '^[0-9a-f]{40}$') { throw 'An approved commit is required.' }
$seed = 'C:\A2A-Benchmark\trusted\offline-2d-supplement'
$stage = Join-Path (Split-Path $seed) ('phase-4-2-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $stage | Out-Null
Get-ChildItem -LiteralPath $seed | Where-Object Name -ne 'app' |
    Copy-Item -Destination $stage -Recurse
$gitSource = Split-Path (Split-Path (Get-Command git.exe).Source)
Copy-Item -LiteralPath $gitSource -Destination "$stage\git" -Recurse
$git = "$stage\git\cmd\git.exe"
& $git clone --no-local --no-checkout --template= "$repo" "$stage\app"
if ($LASTEXITCODE -ne 0) { throw 'Protected clone failed.' }
& $git -C "$stage\app" checkout --detach $commit
if ($LASTEXITCODE -ne 0 -or (& $git -C "$stage\app" rev-parse HEAD) -ne $commit) { throw 'Commit verification failed.' }
$dirty = & $git -C "$stage\app" status --porcelain --untracked-files=normal
if ($LASTEXITCODE -ne 0 -or $dirty) { throw 'Protected checkout must be clean.' }
Copy-Item -LiteralPath "$stage\app\benchmarks\windows_acl\verify-runtime-acl.ps1",
    "$stage\app\benchmarks\windows_acl\verify-runtime-runner.ps1",
    "$stage\app\benchmarks\windows_acl\verify_runtime.py" -Destination $stage
[Security.Principal.WindowsIdentity]::GetCurrent().User.Value |
    Set-Content -LiteralPath "$stage\authority.sid" -Encoding ascii
Get-FileHash -LiteralPath $git, "$stage\python.exe", "$stage\authority.sid",
    "$stage\app\benchmarks\formal_worker.py", "$stage\app\benchmarks\sample_formal_resources.ps1"
& "$stage\verify-runtime-acl.ps1"
```

Recheck the Git executable, its loaded dependencies and the staged checkout with both accounts. Bind their reviewed fingerprints and the sampler's protected copy to the run approval. Recheck the sampler's native child observations, fail-closed dispatch, protected handoff and synthetic evidence rejection on the changed deployment with zero inference. Separately confirm a current approved mapping and the exact 818-request scope before formal execution.

### Phase 5.5.2.3.4.4 Formal Benchmark Readiness Acceptance

**ACCEPTED — READY for independent execution approval. Formal execution is NOT APPROVED. Authorization remains 0/818.** The validated implementation commit is `b1775b2cc5284aeac0536deb84250d6e2db13b3d` on `feature/phase-5-local-llm`. The subsequent documentation-only commit records this acceptance. Any execution approval must identify the exact clean revision to deploy.

| Batch | Accepted evidence | Result |
| --- | --- | --- |
| 1. Protected checkout | `phase-4-2-8557e4a58e0b41809669157330c53cf2` | Clean detached checkout at the validated commit. All six frozen fingerprints, the locked fixture hash and reviewed Git and Python dependency hashes matched. |
| 2. Effective ACLs | `acl-runtime-35e2c264b643429ebd3db2cee7755e55`, `runner-git-acl-a7cda37625334679bc773ba35865155f` | Authority and non-administrator Runner matched on 262 inputs and 50 native modules. All 297 ACL snapshots and 293 file hashes matched. Effective Runner write restrictions passed on 251 paths. |
| 3. Production Runner Git preflight | `runner-preflight-6dce4f74f8474321880b14231a2de259` | The protected production worker verified the clean checkout and sent an authenticated hello. The Authority refused the handshake as planned. Native exit was 2, with zero dispatch permits, no ledger use and no benchmark publication. |
| 4. Zero-inference cross-account verification | `phase-4-2-757d8caee41c4307bbf449bd5b5f5237` | The fixture completed 1,000 classifications and 818 mock requests in the frozen schedule. All four native Runner exits were 0. The journal preserved single-in-flight ordering. All 77 sealed files matched the raw evidence. Comparison returned `isolated_offline` with no formal recommendation, and the formal verifier rejected relabeled synthetic evidence. |

The production Authority monitoring batch passed 23 tests with synthetic observations. These covered child identity binding, baselines, monitoring admission and fail-closed dispatch. The cross-account schedule used the deployed synthetic worker. Revalidation issued zero real Ollama requests and used zero real authorizations. Historical diagnostic inference remains 6/199, and the public formal CLI remains locked.

Phase 5.5.2.3.4.3 retains its revised scope. Live diagnostic-induced timeout drain, natural 15-second timeout drain and active-inference `/api/ps` timing remain unverified. Actual inference process termination remains disabled. If a specific request's drain cannot be confirmed within 30 seconds, latch `server_drain_unconfirmed`, preserve the affected evidence, and deny subsequent dispatch and warm-up.

Before formal execution, independently approve the exact execution commit and verify a clean protected deployment, current calibration and valid GPU mapping. Check the mapping's expiry, boot, hardware, driver and counter identity. Obtain separate renewal approval if required. Confirm native inference child attribution, ROCm HIP, 37/37 offload and context 2048 before the first formal case. Explicitly authorize all 818 requests before using a formal execution grant.

### Single-Developer Acceptance Scope

The Project Owner approved implementation of a separate local workflow. Actual
inference still requires explicit authorization. Its publication designation is
**Single-Developer Local LLM Benchmark — Protocol v1.0 Measurement Design, Without Independent Human Review**.
Report measured scores, latency, resources and evidence gaps under that
designation. Local packages always carry `formal_recommendation=null`. Do not
publish them as independently accepted formal comparisons or model selections.

The Project Owner and Windows Authority operator are one person. ChatGPT and
Codex provide AI-assisted technical review and verification. They do not supply
independent human review or independently authenticated authorization. A local
administrator can bypass the entrypoint and alter locally controlled evidence.
Console decisions are self-attested Owner decisions. Hashes bind their contents
and provide reproducibility evidence. The Restricted Runner cannot write the
Authority ledger, runtime, approvals or protected package.

The private entrypoint reuses the protected native schedule and per-case
controls. On session grant consumption it atomically registers the session and
adds its ID to the existing formal-review exclusion registry. Both formal review
and archive checks consult that protected registry, regardless of report labels.
Internal raw files use the existing engine's format. They only establish local
completion after protected native observations and dispatch accounting reconcile.
Synthetic fixtures remain isolated and cannot establish actual local inference.

#### Authority commands

After Step 2 validates an exact clean protected commit, run under its Authority
account with its protected Python. First review the deterministic plan. Only
after separate execution clearance may the Owner invoke `run` with that digest.
The Owner types the displayed confirmation for the session and for each of the
five exact preflight-bound attempts. The console allows 120 seconds per decision
including the immediate recheck. It requests the Runner password interactively,
with no echo fallback. On refusal, timeout or drift the session stops without
refreshing the approved snapshot or retrying.

```powershell
& "$Runtime\python.exe" -I -B -m benchmarks.formal_authority_entrypoint plan --config $Config
& "$Runtime\python.exe" -I -B -m benchmarks.formal_authority_entrypoint run --config $Config --plan-sha256 $ReviewedPlanSha256
```

The config is an Authority-owned JSON file under the protected root. Supply
`runtime`, `ledger`, `ledger_sha256`, an existing empty dedicated `results`
directory under raw, `execution_commit`, `session_id`, `authorization_id`,
`expires_at_utc`, `calibration`, `python`, `dependencies`, `runtime_hashes`,
`mapping_proposal`, `mapping_approval` and the three `mapping_*_sha256` values
(`proposal`, `supplement`, `approval`). Use canonical absolute paths.
`runtime_hashes` maps the audited relative runtime paths to SHA-256.
`service_settings` carries the previously described service and sampler fields
plus `ollama_listener` (native identity, executable and creation FILETIME),
`ollama_model_store` and its `ollama_model_store_identity` (`device`, `inode`).
Bind the actual Authority-owned startup log. Step 2 must stage and verify those
values and the exact isolated Python paths.

Reserve seven hours of remaining validity for the start. No model management
commands are permitted by this entrypoint. The Owner keeps all other Ollama
clients disconnected, and the workflow waits at most eleven minutes for verified
natural nonresidency after a completed request. It sends only metadata GETs
during preparation. The frozen schedule, 818-request ceiling, live monitoring,
30-second fail-closed drain boundary and resource limits continue to apply.
Diagnostic-induced and natural 15-second timeout drain, active-inference
`/api/ps` timing and full-session cross-process resumption remain unverified.
Actual inference-process termination stays disabled.

Consolidated roadmap:

1. Implement and review the local acceptance scope and private Authority entrypoint.
2. Verify the complete isolated 818-request mock workflow, dual-account deployment
   and exact execution commit without inference.
3. Separately authorize a bounded live run, confirm live gates and publish its
   local evidence package or the preserved incomplete prefix.
