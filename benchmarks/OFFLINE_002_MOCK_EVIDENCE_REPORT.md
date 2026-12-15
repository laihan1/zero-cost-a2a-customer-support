# OFFLINE-002 Mock Evidence Report

## 1. Executive Summary

Historical Phase 5.5.2.3.4.4 Batch 4 recorded **1,000 classification dispatches and 1,000 corresponding outcomes**. The **818 scheduled synthetic requests** are supported by two evidence sources: **800 MockTransport worker-call records** and **18 producer probe records** (six cold and twelve warm-up). No single unified 818-entry transport log has been verified. The fixture returns a fixed `order` classification. Its outputs provide evidence about the benchmark workflow.

During OFFLINE-002.1, Codex verified 77 archived files against their raw counterparts and 34 direct index references against recorded sizes and SHA-256 values. Four native exit receipts record code `0` for workers serving synthetic responses. Separate native records cover production preflight refusal, first-dispatch refusal, and Windows path compatibility. Full-dataset LLM performance remains unmeasured.

## 2. Scope and Evidence Provenance

| Identity | Role and evidence |
| --- | --- |
| `b1775b2cc5284aeac0536deb84250d6e2db13b3d` | Historical Batch 4 deployment checkout. Codex verified the retained checkout HEAD in OFFLINE-002.1. |
| `a6c5aed5711a2dd489368aa51ec87460390cf1f9` | Historical fixture context and Protocol v1.0 planning baseline. Observed in the index and native exit contexts. Exact dual-commit authorization linkage remains unverified. |
| `cefdc14f16046bd7c6f65353ccb1b19489f797bb` | Current review commit on `feature/phase-5-local-llm`. Codex verified it at archival preflight. |
| Primary evidence | Root `phase-4-2-757d8caee41c4307bbf449bd5b5f5237`, index `session-one-index.json`, package `s-wtw_uhcz`. Index SHA-256 `1f3c94714c50bd0ad48971187934c62706bf6eb357effd9366b3d7c5b8c73317`. Origin `isolated_offline_verification`. |
| Supplementary evidence | Root `phase-4-2-fb89f6f46b304f7c9e66562b382cf229`, package `s-m2sinwfg`, index SHA-256 `9737c81228e6839caa7a59776b6cf5aa8d66565e0c8dae1ae71c538767a612e9`. Excluded from primary totals. |

**OBSERVED** denotes a retained record. **VERIFIED** denotes a check by Codex at the named stage. **HISTORICALLY ACCEPTED** denotes a prior scoped decision. **REPORTED** denotes historical reporting alone. **NOT VERIFIED** marks an open evidence boundary. The protected-artifact checks are attributable to Codex during OFFLINE-002.1.

## 3. Protocol-to-Evidence Ledger

| Ordered segment | Dispatches | Outcomes | Synthetic request evidence |
| --- | ---: | ---: | --- |
| Keyword baseline | 200 | 200 | 0 |
| Cold sequence: 4B, 8B, 8B, 4B, 4B, 8B | 0 | 0 | 6 producer probe records |
| R1 4B → R1 8B → R2 8B → R2 4B | 800 | 800 | 4 × 200 MockTransport worker calls and 4 × 3 producer warm-up records |
| **Primary total** | **1,000** | **1,000** | **818 = 800 + 6 + 12** |

Codex **VERIFIED** the slot order, raw row counts, manifest totals, worker-call sequences, and probe records in OFFLINE-002.1. The 200 keyword dispatches generated no LLM requests. The [frozen protocol](FORMAL_COMPARISON_PROTOCOL.md) supplies the schedule. The [fixture](formal_fixture_worker.py) supplies the fixed synthetic response.

## 4. Integrity Verification

Codex **VERIFIED** in OFFLINE-002.1 that **77/77** archived files matched their raw counterparts by SHA-256 and **34/34** directly indexed references matched recorded size and SHA-256. These checks cover distinct scopes. Dataset v1 SHA-256 was `f10f766b376f2c3fc6d9d92da201e4f75361cb949638fc39275e0e231d053f75` and Protocol v1.0 SHA-256 was `804c46d64fbe80c6375e167f683d409a5d28228cc53f80e57ca0e595295e53eb`.

Single-in-flight journal ordering, the `isolated_offline` comparison result, and rejection of relabelled synthetic evidence remain **REPORTED / HISTORICALLY ACCEPTED**. The inventory did not independently revalidate those checks. [Historical readiness acceptance](README.md#phase-552344-formal-benchmark-readiness-acceptance)

## 5. Native Windows Observations

| Record | Observation and scope |
| --- | --- |
| Batch 4 synthetic workers | **OBSERVED** four native exits with code `0`. Windows processes ran the synthetic workflow. |
| `runner-preflight-6dce4f74f8474321880b14231a2de259` | **OBSERVED** controlled exit `2`. Authenticated hello and intentional refusal with zero permits were **HISTORICALLY ACCEPTED**. |
| Step 2B.2 `s2b2-a5` | **OBSERVED** controlled exit `1`. Peer authentication, first-dispatch refusal, and cleanup were **HISTORICALLY ACCEPTED** for the isolated native-control scope. Summary SHA-256 `e656ee869b3fe47bb8dfc2bcb56e657e377079b5a088dbe454691647928ef474`. |
| Effective Runner ACLs | **HISTORICALLY ACCEPTED** for the audited deployment. Fresh effective-access testing was **NOT VERIFIED** in OFFLINE-002.1. |

Full inference containment remains outside these observations.

## 6. Failure and Recovery Case Studies

- **Step 2B.3.2 Attempt 1, `s2b3p-7519f6` — OBSERVED.** The verifier used the JSON path-length expectation for a LOG file one UTF-16 unit shorter. The LOG file had already survived writing, copying, and reopening. The failure remains preserved. Summary SHA-256 `a7c4799b8e06febb74a6591c9881dc4e41922641ace0cf724b529e4dbb92aa64`.
- **Step 2B.3.2 Attempt 2, `s2b3p-c84e21` — OBSERVED / HISTORICALLY ACCEPTED.** A fresh attempt independently performed the Windows path matrix and reconciled **233 files**. Receipt SHA-256 `8f523d3fcc3fa8c48b1254872574eef92cbadd72b03447cdbef3e8b3782487e1`. Both scratch IDs are consumed.

## 7. Limitations and Unverified Claims

Step 2B.3.3 remains **BLOCKED / DEFERRED** pending durable independent inference prevention. Full-dataset LLM accuracy, latency, and model comparisons remain unmeasured. Live timeout drain and cross-process session resumption remain unverified. Limited historical live diagnostics remain separate from mock results.

Formal Benchmark is **LOCKED**. Actual inference authorization is **0/818**. The diagnostic ceiling is **199** and the formal ceiling is **818**. `formal_recommendation=null`.

## 8. AI Engineer Portfolio Summary

The benchmark infrastructure demonstrates frozen-schedule validation, dispatch and request accounting, hash-linked artifacts, native process observation, and preservation of failed evidence before verification on a fresh scratch ID. The reproducible engineering claim is workflow and evidence integrity within the reviewed scopes. Deterministic keyword measurements, synthetic workflow results, and limited live diagnostics should be presented as separate evidence.

## 9. Evidence Acceptance Recommendation

Review this report for archival acceptance within the mock workflow and evidence-integrity scope. Preserve all exceptions below. The evidence supports this report without a benchmark rerun. Broader provenance claims need retained binding records, and external publication or new execution requires separate Owner approval.

## 10. Exception Register

| ID | Severity and verification status | Effect and mitigation | Additional authorization |
| --- | --- | --- | --- |
| E-01 | High · NOT VERIFIED | Exact historical dual-commit authorization linkage remains open. Report the deployment, fixture, and review commits separately. | Required for access beyond the approved evidence scope. |
| E-02 | Medium · Split sources VERIFIED in OFFLINE-002.1 | No unified 818-entry log has been verified. Cite the 800 worker calls and 18 producer probe records separately. | Required for an instrumented rerun. |
| E-03 | Medium · REPORTED / HISTORICALLY ACCEPTED | Journal ordering and rejection evidence were not independently revalidated. Attribute those claims to historical acceptance. | Required for restricted access or replay. |
| E-04 | Medium · NOT VERIFIED | The supplementary package has no independently verified acceptance assignment. Retain its separate identity and exclude it from totals. | Required for separate acceptance. |
| E-05 | Medium · HISTORICALLY ACCEPTED | Effective ACLs were not freshly tested. Limit ACL claims to the audited deployment and historical scope. | Required for live retesting. |
| E-06 | High · BLOCKED / NOT VERIFIED | Step 2B.3.3 containment and full-dataset LLM outcomes remain unresolved. Keep the report within the mock workflow and bounded native observations. | Explicit Owner approval is required to reopen containment work or authorize inference. |
