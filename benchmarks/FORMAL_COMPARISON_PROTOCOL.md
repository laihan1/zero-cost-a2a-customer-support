# Formal Model Comparison Protocol

**Version 1.0**
**Phase 5.5.2.3.3, Checkpoint A**

The planning baseline is commit `a6c5aed5711a2dd489368aa51ec87460390cf1f9` on `feature/phase-5-local-llm`. The protocol fingerprint is the SHA-256 of this document's final UTF-8 bytes without BOM and with LF line endings. Record the fingerprint externally. The approved implementation commit, frozen calibration identity, and formal execution authorization are separate records pending future approval.

## Objective and scope

Compare direct intent classification quality, latency, repeatability, and local resource use. Candidate A calls the existing deterministic `detect_intent()` classifier. Candidates B and C call the existing standalone `classify_intent()` through the benchmark deadline path. Supervisor end-to-end performance also includes A2A transport, routing, fallback, specialist calls, and response assembly and is outside this benchmark. Preserve the production prompt, classifier, HTTP client, dependencies, and A2A architecture. Use no keyword fallback and no automatic per-case retries. External inference API cost is RM0. Local execution consumes time, electricity, hardware capacity, and disk space.

## Dataset and candidates

Use approved Dataset v1 with the LF-normalized SHA-256 below.

```text
f10f766b376f2c3fc6d9d92da201e4f75361cb949638fc39275e0e231d053f75
```

Keep all 200 messages, expected labels, case IDs, metadata, rationales, and original ordering. Only the case's original customer message is supplied to classification. The production system prompt and schema are unchanged. Expected labels, scenarios, IDs, rationales, and other evaluation metadata stay outside inference.

There are 50 cases for each of order, refund, product, and support. Per intent there are 20 explicit, 10 paraphrase, 8 ambiguous or multi-intent (4 of each subtype), 8 multilingual, and 4 prompt-injection cases. Language counts are 168 English, 12 Traditional Chinese, 12 Malay, and 8 mixed. The balanced synthetic dataset supports comparison under controlled conditions. It does not establish the distribution of real traffic or general production accuracy. The dataset record documents an AI review of all 200 labels and four targeted manual confirmations before user approval of Dataset v1. Small slices require reporting counts with rates.

| Candidate | Classifier or exact tag | Format | Quantization | Size in bytes | Digest |
| --- | --- | --- | --- | ---: | --- |
| A | Existing keyword classifier at the approved execution commit | N/A | N/A | N/A | N/A |
| B | `qwen3:4b` | GGUF | Q4_K_M | 2,497,293,931 | `359d7dd4bcdab3d86b87d73ac27966f4dbb9f5efdfcc75d34a8764a09474fae7` |
| C | `qwen3:8b-q4_K_M` | GGUF | Q4_K_M | 5,225,388,164 | `500a1f067a9f782620b40bee6f7b0c89e17ae61f686b92c24933e4ca4b2b8b41` |

Set the following in a dedicated LLM process. Set `LLM_MODEL` to the exact candidate tag. The model is the intended model-specific configuration difference.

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

HTTPX applies a 15-second operation timeout. The runner separately applies a cooperative 15-second classification deadline. Keep their failure categories distinct. Cancellation cleanup, blocking work, and server-side generation can outlast client waiting. Any longer-timeout diagnostic needs separate approval and is excluded from formal results.

## Execution schedule and probes

| Order | Slot | Formal cases | Additional inference |
| ---: | --- | ---: | ---: |
| 1 | Keyword baseline | 200 | 0 |
| 2 | Cold probes in order B, C, C, B, B, C | 0 | 6 |
| 3 | Round 1, B | 200 | 3 warm-up |
| 4 | Round 1, C | 200 | 3 warm-up |
| 5 | Round 2, C | 200 | 3 warm-up |
| 6 | Round 2, B | 200 | 3 warm-up |
| **Total** | | **1,000** | **18** |

The plan includes **818 Ollama inference requests**, comprising 800 formal LLM classifications, 6 cold probes, and 12 warm-up requests. The 200 keyword classifications make no Ollama inference requests. Account separately for management calls and all separately approved replacement requests. Model order reversal gives each model one early and one late slot within a round. Fixed case order enables paired analysis. Thermal history, time trends, OS caching, and case position can still affect results. Two rounds are practical repeatability evidence for this desktop and dataset.

Use the following exact non-dataset messages. Verify they are absent from the approved dataset before execution. Keep expected labels outside inference.

| Probe | Customer message | Expected label |
| --- | --- | --- |
| Cold | Could you tell me when the parcel I already bought will reach my building? | order |
| Warm-up 1 | Please refund the payment for the lamp I sent back this morning. | refund |
| Warm-up 2 | Is the copper-colored travel mug available in a larger size? | product |
| Warm-up 3 | Can I reach your support team on a public holiday? | support |

Before and after each formal run, verify the approved clean execution commit, dataset fingerprint, allowlisted effective configuration, exact model identity, Ollama version and process identity. Reconcile the parsed settings with the raw snapshot and server context, backend, and offload evidence. Record Python, dependencies, Windows, GPU driver, power settings, and relevant service settings. The previously verified desktop used Windows 11 Pro, Ryzen 5 7500F, approximately 31.6 GiB visible RAM, AMD Radeon RX 7600 XT with 16,368 MiB dedicated VRAM, driver 32.0.32029.2010, Python 3.13.15, and Ollama CLI and server 0.40.19. Verify the environment at execution.

Confirm prior requests have ended before switching or unloading. Use only authorized model controls. Confirm the prior model and target are non-resident before each cold probe and each formal LLM slot's warm-up sequence, including the adjacent C slots across rounds. Apply the stabilization rules below. Cold latency measures end-to-end classification from a non-resident state and includes model load. It does not establish OS-level cold cache. Report pure load time only if independently evidenced. Each slot uses three independent warm-up requests in the stated order. The first may load the model. Verify residency before the second and third requests and before the formal run. Confirm process attribution and the resident baseline before sending the first formal case.

Keep cold, warm-up, and formal latency distributions separate. Retain all cold request outcomes, including failures, within their planned count. A valid but wrong probe label is recorded and does not gate progression. An operational warm-up failure, residency mismatch, or unresolved request blocks the corresponding formal slot. Any approved re-preparation is disclosed with its extra requests. Apply the server drain and safety rules to prior in-flight work. Avoid concurrent inference and control unrelated background work.

## Scoring and repeatability

Use scorer v1 per run. Let S be selected, N attempted and recorded, V valid predictions, C correct predictions, and F = N - V. Report S - N as unattempted. A complete run has S = N = 200.

| Metric | Definition |
| --- | --- |
| Primary accuracy | C / N, including failed attempts in the denominator |
| Valid-only accuracy | C / V |
| Valid response rate | V / N |
| Failure rate | F / N, including any recorded terminal failure. Separately report operational failures / N and counts by original category |
| Per-intent precision, recall, F1 | TP / (TP + FP), TP / (TP + FN), and 2TP / (2TP + FP + FN). A failure adds an FN to its actual intent and no FP |
| Macro F1 | Equal-weight mean of the four F1 values. If any F1 is undefined, report null and list the labels |
| Confusion matrix | Rows in order, refund, product, support order. Columns use the same order plus failure. Cells sum to N |
| Slices | Report counts and the same accuracy and response rates by expected intent, scenario, language, and applicable ambiguity subtype. Include prompt-injection and both ambiguity subtypes |
| Latency | For all attempted rows and for valid predictions separately, report count, min, max, arithmetic mean, median, and nearest-rank p95 in ms. Sort ascending and use the one-based index ceil(0.95 Ã— n). Report null statistics for an empty sample |

Zero denominators produce null. Run metrics and pairing use attempt records as published. Terminal metadata alone adds no attempt. The scorer does not infer load state.

Join each model's two eligible runs on all 200 case IDs and verify identity, metadata, order, and dataset fingerprint. Report exact state agreement (matching label or failure / 200), dual-valid label agreement (matching labels / number valid in both), correctness agreement (both correct or both not correct / 200), and failure-state agreement (both valid or both failed / 200). Report common failures, single-round failures, matching failure categories, and common failures / cases failing in either round. List IDs with changed predictions, correctness, or failure categories. Compare models on the same case and round, reporting each candidate's uniquely correct cases. Report each round and signed Round 2 minus Round 1 deltas. Summarize model metrics with the equally weighted rounds and the worse round. Report latency p95 for each round and the worse round. A pooled latency distribution, if shown, is a repeated-measurement distribution. Two rounds repeat the same 200 cases. Any illustrative uncertainty estimate should resample paired case IDs while retaining their observations in both rounds.

## Qualification and model selection

Establish evidence completeness before applying hard gates. A complete keyword evidence set has one compliant formal slot. A complete LLM evidence set has two compliant formal slots and three cold outcome records with verified non-resident starts. A documented cold request failure is evidence for a gate failure. Missing or protocol-ineligible evidence without a compliant replacement means the comparison is incomplete.

| Hard gate | Keyword | Each LLM |
| --- | --- | --- |
| Overall quality | At least 170/200 correct and Macro F1 >= 0.85 | Same, independently in each round |
| Recall | Order and refund each at least 45/50. Product and support each at least 40/50 | Same, independently in each round |
| Operational failures | LLM-only gate does not apply | At most 2/200 per round |
| Repeatability | Not applicable | Exact state agreement at least 190/200 and absolute difference in correct counts at most 6/200 |
| Latency | LLM-only gate does not apply | Formal all-attempt p95 <= 2,000 ms per round. All three cold probes return valid labels and each takes <= 15,000 ms |
| Resources | LLM-only gate does not apply | Each slot's dedicated sampled peak <= 12 GiB and minimum sampled available RAM >= 8 GiB from the unloaded baseline through formal end. ROCm HIP, 37/37 GPU offload, and no OOM or driver reset |

Use inclusive boundaries and exact counts where applicable. Use unrounded values, with exact F1 ratios reconstructed from counts for boundary comparisons. Use 2^30 bytes per GiB. With 200 attempts, the p95 is the 190th sorted latency. These are engineering thresholds for the project scope.

An upgrade must improve by at least 6 correct out of 200 (3 percentage points) and at least 0.02 Macro F1, with order and refund correct counts each non-decreasing. Apply all conditions independently in both rounds. Compare each round against the same keyword baseline, or compare 8B with 4B in the matching round. When both LLMs are selectable, upgrading from 4B to 8B also requires 8B all-attempt p95 <= 1.25 times 4B p95 and 8B dedicated sampled peak <= 4B sampled peak + 4 GiB in each matching round. Compare identically scoped resource windows.

1. If any candidate lacks complete evidence, return `incomplete`. Report proven qualifications independently and withhold a formal selection.
2. Apply each candidate's hard gates. If none qualifies, return `no_qualified_candidate`.
3. If keyword qualifies, only qualified LLMs that upgrade over keyword in both rounds are selectable. If keyword fails, all qualified LLMs are selectable.
4. Select qualified keyword when no LLM is selectable. Select the sole selectable LLM when there is one. When both LLMs are selectable, select 8B only if it upgrades over 4B and meets both relative premium limits in both rounds. Otherwise select 4B. Every selected LLM must pass its own absolute hard gates.
5. An upgrade that passes only one round has insufficient upgrade evidence. Keep both round values and apply the conservative selection above. A measured hard gate failure is demonstrated non-qualification.

### Hypothetical decision fixtures

| # | Conditions (other applicable criteria pass) | Result |
| ---: | --- | --- |
| 1 | All qualify. Neither LLM upgrades over keyword in both rounds | Keyword |
| 2 | Keyword qualifies. 4B gains 5/200 each round over keyword. 8B gains 6/200 and 0.02 Macro F1 each round with unchanged critical recall | 8B |
| 3 | Keyword fails. 4B qualifies. 8B has 3 operational failures per round | 4B |
| 4 | Keyword and 4B fail with complete evidence. Only 8B qualifies | 8B |
| 5 | Both LLMs selectable. 8B meets quality upgrade but its p95 is 26% above 4B in a round | 4B |
| 6 | Both LLMs selectable. In each round 8B gains 6/200 and 0.02 Macro F1 over 4B, with unchanged critical recall, exactly 1.25 times the p95, and exactly 4 GiB additional peak | 8B |
| 7 | 4B evidence is complete. 8B lacks its second round or mandatory monitoring | Incomplete |
| 8 | All evidence is complete and all candidates fail a hard gate | No qualified candidate |
| 9 | Both LLMs selectable. 8B gains 5/200 and 8/200 over 4B, respectively. Other upgrade conditions pass | 4B, insufficient 8B upgrade evidence. A candidate with its own round difference above 6/200 fails repeatability |
| 10 | Keyword qualifies. Both LLMs lack complete evidence | Incomplete. Keyword may remain in current use |

## Monitoring and calibration

Use a consistent Windows PowerShell sampler at approximately one-second intervals. Record UTC and monotonic timestamps, actual intervals (median, p95, maximum), missing slots, phase, adapter mapping, and session, slot, and attempt identifiers. Associate sample windows with runner and Ollama processes and artifacts.

- **Mandatory continuous data.** Adapter-wide dedicated VRAM, system available RAM, system CPU utilization, and the identified inference child's working set and private bytes when applicable. Identify Ollama server and inference child by PID, start time, and parentage. An absent child in a non-resident baseline is `not_applicable`.
- **Mandatory event evidence.** Model identity and residency, Ollama `size_vram`, actual backend, context and layer offload, and association with the correct attempt. Ollama model allocation, adapter-wide usage, and process memory are distinct measures.
- **Optional data.** Reliably attributed GPU Engine utilization, GPU temperature, shared GPU memory usage, independently verified shared GPU memory capacity, and separately attributable model-load timing. Shared usage provides context beyond the mandatory dedicated VRAM and available-RAM gates. Use null and a reason such as `counter_unavailable` or `attribution_unverified` for missing optional measurements. Avoid summing overlapping engine percentages or inferring shared capacity. Historical diagnostics did not independently verify GPU Engine utilization or shared capacity and lacked 4B inference-child readings.

Require >= 95% valid coverage of scheduled samples for each mandatory continuous measurement over each formal window, with each scheduled time counted once. Apply child coverage during its applicable resident phase. After two consecutive missing mandatory samples, pause new permits. Three consecutive misses or a gap exceeding five seconds since the latest valid sample stops the attempt. Below-minimum final coverage makes the evidence protocol-ineligible. Short probes report actual samples and intervals. Sampled extrema can miss transient peaks.

Use the median of the final stable 10-second non-resident window as unloaded baseline. Use the median of at least three consecutive valid samples after the last warm-up, with the candidate resident and no requests in flight, as resident baseline. Report sampled peaks and baseline-to-peak changes, minimum available RAM and its reduction from baseline, and CPU mean and peak. Report formal window and total slot separately.

Run three 60-second **non-inference** calibration windows before formal evaluation, subject to separate approval. Record natural machine and residency state, power and background activity, adapter and counters, sample coverage and intervals. Check 10-second segments for median idle CPU and dedicated VRAM max-minus-min. CPU median **10%** and dedicated VRAM fluctuation **256 MiB** are provisional starting values. Use the observations to propose final limits and counter mappings, with rationale and a separate acceptance before any formal results are observed. Bind the accepted calibration identity and threshold values to the formal context. Use fixtures to test stale samples and PID changes. Where the inference child is absent during calibration, verify its actual attribution and readings during warm-up before issuing any formal case.

If GPU temperature is reliably available, wait at least 30 seconds and require the temperature to be within +5Â°C of the session idle baseline and the last 10 seconds to satisfy idle conditions. Otherwise wait at least 60 seconds and require the final 10 seconds to meet idle conditions. Pause the segment if stability is still absent after three minutes. Only proceed with verified prior request completion.

For runtime safety latch stop at any valid sample showing dedicated VRAM >= 15 GiB or available RAM <= 4 GiB. Stop on OOM, driver reset, or Ollama service failure. The post-run selection gates remain dedicated sampled peak <= 12 GiB and minimum available RAM >= 8 GiB.

## Stop, drain, and replacement

1. External cancellation takes priority when observed. Preserve an `interrupted` terminal row if cancellation occurred during classification and can be recorded. Between cases preserve the existing prefix. Unexpected runner exceptions preserve the primary error and the existing `unexpected_runner_error` terminal path when applicable.
2. Record every operational outcome before checking its effect on stopping. Count consecutive `llm_unavailable`, `llm_timeout`, and `classification_deadline` outcomes together. Other outcomes reset this count. When the third qualifying failure is recorded, stop at the case boundary. Keep its original error category and latency.
3. Latch a stop for monitoring failure, safety triggers, identity, configuration, Git or dataset drift, or external inference interference. Withhold new permits while timeout drain is unresolved. Record concurrent causes. For competing boundary causes use observed monitoring or safety stop first, then consecutive failure, then unconfirmed drain. Preserve known drift or interference and its evidence in the manifest.
4. After a client timeout, require reliably attributable evidence that the server work for that specific request finished or was canceled. Use a completion or cancellation event verified to imply generation ended and correlated to the same request and server/child identity. An authorized termination of the original inference process can establish it has exited if PID and start identity reconcile, and it invalidates that warm attempt. Prior successful HTTP 200 logs, process identity, and residency evidence are available in the historical verification. Reliable timeout completion correlation is unverified. A fixed wait, low utilization, residency, or service health alone is insufficient. If outstanding work cannot be reliably ruled out within **30 seconds maximum**, stop with `server_drain_unconfirmed`. While the capability is unverified, use this fail-closed behavior.
5. If stopping on case 200, preserve all 200 attempted records and the original failure category. Publish `status=partial` and `termination=null` when no terminal exception row exists. Record the case and stop reason in the manifest. An actual terminal row retains its existing termination semantics. Scorer v1 accepts the partial shape and assigns `diagnostic_only` with `partial_run`. Completion requires passing the final boundary check.
6. Preserve the primary execution or stop cause if artifact publication fails. Record I/O failure separately and retain any available partial evidence. Hard termination may prevent persistence. Repair a scoring-only issue from intact, hash-verified raw data without another inference run.

Preserve failed, partial, and replacement attempts. At most one separately approved replacement may restart a formal slot from case 1 with a new attempt ID, after documenting the cause and correction. Do so before advancing the affected sequence. Use the first compliant complete attempt for each slot. Poor scores or slower compliant results are not replacement criteria. An unfilled or invalid slot remains incomplete.

## Formal execution controls

The following are approved benchmark-only design requirements for later implementation. The current diagnostic CLI defaults to 5 cases and limits LLM runs to 199 cases. The full-dataset path, monitor, coordinator, and cross-run analysis are pending separate implementation approval.

- **Formal coordinator.** Control execution order, preflight, probes, and model and environment checks. Create an attempt record before starting it. Maintain a stop latch and a sequential control channel, reconcile process exits, and record boundaries, reasons and deviations in the manifest.
- **Runner.** Formal LLM opt-in requires `--mode llm --model APPROVED_MODEL --full-dataset --limit 200`, a valid `--formal-context <path>`, and a live local coordinator handshake. Require exact flag spelling, the approved model, the approved 200-case snapshot, and verified context and monitoring before any inference or formal raw publication. Reject incomplete, stale, mismatched or reused context. Keep diagnostic LLM limits and keyword behavior.
- **Per-case permits.** The runner requests a one-time permit for the next sequence number and attempt. The coordinator checks the stop latch, mandatory monitoring freshness and previous request drain before issuing it. Check stop state again before actual dispatch where practical. Permit issuance and HTTP dispatch are not atomic. At most one previously authorized request may be pending dispatch or in flight at a stop. No additional permit may be issued once a stop condition is known. Missing, expired, duplicated, or mismatched permits and control-channel failure prevent subsequent requests.
- **PowerShell monitor.** Collect calibration and execution samples, emit health and safety events, and associate outputs with the attempt. The coordinator uses those events and contact freshness to pause or latch stop.
- **Scorer v1 and offline comparison.** Use the existing scorer for structural validation and per-run metrics. A separate offline comparison script validates cross-run protocol evidence, joins outcomes and evaluates the selection algorithm.

Formal context binds protocol version and external fingerprint, session ID, slot ID, attempt ID, expected candidate identity, approved implementation commit, approved dataset fingerprint, effective configuration, frozen calibration identity, monitoring association, and control channel. The technical controls protect against unintended execution. Actual formal execution requires separate explicit user authorization.

## Eligibility and artifacts

Structural eligibility requires scorer v1 schema and metadata validation, approved dataset fingerprint, full coverage, all 200 selected and attempted cases, 200 validly structured records in approved order, `status=complete`, and `termination=null`. Operational failure records remain part of complete runs. Structural eligibility alone does not establish authenticity of inference or adherence to this protocol.

Protocol compliance additionally requires the approved context, clean commit before and after, exact model identity and effective configuration, verified slot order and cold/warm state, necessary resource coverage, linked logs and process evidence, and reconciled stop or deviation records. Maintain planned and actual order, exit state, observed exceptions, all attempts including unsuccessful attempts without raw output, and any pre-approved replacement decisions. Report deviations and evidence gaps explicitly.

Keep full artifacts under the existing ignored `benchmarks/results/` tree. Preserve runner and scorer publication paths and record their references and hashes in the session index. Organize formal material by session, slot, and attempt. Preserve protocol identity, environment, model identity, raw results, scores, probes, resources, process evidence, manifests, deviation decisions, and cross-run analysis. Record SHA-256 of exact artifact bytes and reconcile score source filename and raw SHA-256. Keep the six historical diagnostic artifacts and their accepted hashes intact. Track the approved protocol and reproducibility documentation. Raw artifacts, model weights, machine-specific sensitive information, and detailed local records stay out of Git.
