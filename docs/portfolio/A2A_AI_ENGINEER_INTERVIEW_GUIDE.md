# A2A AI Engineer Interview Guide

## Resume Bullet Points

- Built five Python services using A2A, JSON-RPC, and Agent Card discovery to route customer inquiries from a Supervisor to Support, Order, Refund, and Product agents.
- Integrated local Ollama intent classification with structured output validation, a cooperative deadline, and deterministic keyword fallback for supported failures.
- Evaluated intent routing against a 200-case benchmark, analyzed classification errors, and identified systematic fallback bias to guide future improvements.
- Validated synthetic benchmark accounting and artifact integrity, reconciling 1,000 dispatches with 1,000 outcomes and verifying 34 indexed references against recorded sizes and SHA-256 hashes.

## 30-Second Introduction

I built a Python customer support prototype with five A2A agents. A Supervisor routes requests to Support, Order, Refund, or Product. It can use a local Ollama model to classify intent, with keyword routing when the model is disabled or hits a supported failure. My main takeaway was that keeping the system responsive and routing accurately are separate problems. The keyword baseline scored 42% on 200 cases, and most errors went to Support.

## Two-Minute Interview Explanation

I built this project to explore how a customer support system can use a local language model to understand requests while keeping business decisions predictable. The application has five independently launched Python services. A Supervisor validates each request and routes it to Support, Order, Refund, or Product. The services advertise their interfaces through Agent Cards and communicate using A2A over JSON-RPC.

A refund inquiry shows how the services work together. The Supervisor selects Refund and forwards the original message. Refund extracts the order ID and asks Order for its status. Order looks it up in mock records and returns structured data. Refund validates that response and applies its own policy to give a preliminary answer. The flow ends there, before any transaction.

When local LLM routing is enabled, the Supervisor asks Ollama for one of four intent labels and validates the response before routing. If the model is unavailable or the classification deadline expires, the Supervisor can fall back to deterministic keyword rules. Specialist communication failures have a separate error path.

I evaluated the keyword rules on 200 approved cases. They got 84 correct, for 42% accuracy and 39.38% macro-F1. Of the 116 errors, 99 routed a non-Support request to Support. That gives me a concrete place to investigate. I separately used a fixed-response mock to verify benchmark accounting and artifact integrity. Live model checks were limited, and full-dataset LLM performance remains unmeasured. The main lesson was to evaluate routing quality, failure handling, and evidence integrity separately, because each answers a different engineering question.

## Five Technical Interview Q&A

1. **Why use multiple A2A agents instead of one chatbot?**  
   I wanted each service to own a clear responsibility. Order owns order facts, Refund owns refund policy, and the Supervisor owns routing. A2A gives independently launched services a shared discovery and message contract. The tradeoff is more startup coordination and more network failure paths. The Refund-to-Order lookup is the clearest example of where that separation pays off.

2. **How does local LLM routing and deterministic fallback work?**  
   The Supervisor validates the input, then asks local Ollama for a structured label from four allowed intents when LLM routing is enabled. The client checks completion metadata, and the classifier independently validates the JSON and rejects duplicate keys. Disabled mode goes directly to keywords. Supported failures, including backend unavailability and confirmed expiry of the cooperative classification deadline, trigger keyword fallback. Unexpected errors and external cancellation propagate.

3. **How are Supervisor, Refund, and Order connected?**  
   The Supervisor forwards the original inquiry to Refund over A2A. Refund extracts the order ID, calls Order, and uses the validated structured status to apply its deterministic policy. If the Supervisor cannot reach Refund, it returns `AGENT_UNAVAILABLE`. If Refund cannot reach Order, the dependency failure is `ORDER_AGENT_UNAVAILABLE`. The result is a preliminary policy response based on mock order records.

4. **How did you evaluate routing, and what did the results reveal?**  
   The keyword-only evaluation used 200 approved Dataset v1 cases, 50 per intent. It produced 84 correct and 116 incorrect predictions, for **42.00% accuracy** and **39.38% macro-F1**. Of those errors, **99** were non-Support cases predicted as Support. That makes the Support default and keyword coverage worth investigating. The aggregate alone cannot explain each error. The fixed-`order` mock separately exercised workflow and accounting. Full-dataset LLM accuracy, model comparisons, and cross-model latency remain unmeasured.

5. **How did you address reliability, evidence integrity, and security limitations?**  
   At the application layer, controlled HTTP tests covered failures, deadlines, cancellation, and concurrency. Limited historical live checks observed fallback and recovery on the same Supervisor process. In the benchmark harness, historical Windows evidence covered scoped launch, peer authentication, refusal, exit, and ACL checks. The evidence review matched 77 archived files to their raw counterparts and verified 34 indexed references by size and SHA-256. Durable inference containment, live timeout drain, and whole-session cross-process resumption remain unverified.

## Five-Step No-Execution Demo Walkthrough

This walkthrough takes about **five minutes** and uses existing documents and source files.

| Step | What to show | What to say | Repository reference | Time |
|---|---|---|---|---:|
| 1. Architecture | The existing Mermaid diagram. Trace the customer-facing path and point out the separate benchmark harness. | “The Supervisor chooses the route. Each specialist owns its own facts or rules.” | [Case study · Mermaid Architecture Diagram](A2A_AI_ENGINEER_CASE_STUDY.md#mermaid-architecture-diagram) | 45 sec |
| 2. Routing | The enabled, disabled, and recoverable-failure paths, then the structured intent validation. | “Ollama returns an intent label. The Supervisor validates it before choosing a specialist, and expected failures can take the keyword path.” | [`supervisor_logic.py`](../../agents/supervisor_agent/supervisor_logic.py) · [`intent_classifier.py`](../../shared/intent_classifier.py) | 60 sec |
| 3. Refund-to-Order | The existing walkthrough and the Refund client call. | “Refund owns the policy, while Order owns the status. The reply is a preliminary decision based on mock records.” | [Case study · Representative Refund Request Walkthrough](A2A_AI_ENGINEER_CASE_STUDY.md#representative-refund-request-walkthrough) · [`a2a_client.py`](../../agents/refund_agent/a2a_client.py) | 60 sec |
| 4. Measured baseline | The OFFLINE-001 results table and Support error count. | “The keyword rules got 84 of 200 correct. The 99 non-Support cases routed to Support gave me a more specific debugging target than overall accuracy alone.” | [Case study · §7](A2A_AI_ENGINEER_CASE_STUDY.md#7-measured-results-and-error-analysis) · [`score_intents.py`](../../benchmarks/score_intents.py) | 60 sec |
| 5. Evidence and limits | The protocol-to-evidence ledger, integrity checks, and exceptions. | “We reconciled 1,000 dispatches and 1,000 outcomes. The 818 scheduled synthetic requests are supported by 800 worker calls, six cold-probe records, and 12 warm-up records. No unified 818-entry transport log was verified. The fixture always returns `order`, so this tells us about workflow and accounting.” | [OFFLINE-002 · §§3–7](../../benchmarks/OFFLINE_002_MOCK_EVIDENCE_REPORT.md#3-protocol-to-evidence-ledger) and [§10](../../benchmarks/OFFLINE_002_MOCK_EVIDENCE_REPORT.md#10-exception-register) | 75 sec |

## Claim-to-Source Summary

| Claim | Evidence and scope |
|---|---|
| Five A2A services, discovery, and structured replies | **Implemented.** [Case study §§2–3](A2A_AI_ENGINEER_CASE_STUDY.md#2-architecture-and-technology-stack), [`main.py`](../../agents/supervisor_agent/main.py), [`agent_discovery.py`](../../shared/agent_discovery.py), [`a2a_client.py`](../../shared/a2a_client.py) |
| Ollama classification, keyword fallback, and Refund-to-Order behavior | **Implemented.** [Case study §§4–5](A2A_AI_ENGINEER_CASE_STUDY.md#4-local-llm-integration-and-deterministic-fallback), [`intent_classifier.py`](../../shared/intent_classifier.py), [`llm_client.py`](../../shared/llm_client.py), [`supervisor_logic.py`](../../agents/supervisor_agent/supervisor_logic.py), [Supervisor executor](../../agents/supervisor_agent/agent_executor.py), [Refund executor](../../agents/refund_agent/agent_executor.py), [Refund client](../../agents/refund_agent/a2a_client.py), [`refund_logic.py`](../../agents/refund_agent/refund_logic.py) |
| 200-case keyword results and error counts | **Measured and previously accepted.** [Case study §§6–7](A2A_AI_ENGINEER_CASE_STUDY.md#6-evaluation-methodology) records the approved aggregates and the Raw, Score, Errors, and Manifest evidence chain. [`intent_cases_v1.json`](../../benchmarks/data/intent_cases_v1.json) and [`score_intents.py`](../../benchmarks/score_intents.py) establish the dataset and method. |
| Mock counts, integrity checks, and Windows observations | **Synthetic workflow and scoped historical native evidence.** [OFFLINE-002 §§3–7](../../benchmarks/OFFLINE_002_MOCK_EVIDENCE_REPORT.md#3-protocol-to-evidence-ledger) and [§10](../../benchmarks/OFFLINE_002_MOCK_EVIDENCE_REPORT.md#10-exception-register), [`formal_fixture_worker.py`](../../benchmarks/formal_fixture_worker.py). The historical native checks apply to their recorded runs. |
| Limited live diagnostics, paid API cost, and future measurements | **Historical and bounded.** [`README.md`](../../README.md), [Case study §4](A2A_AI_ENGINEER_CASE_STUDY.md#4-local-llm-integration-and-deterministic-fallback), and [§§9–10](A2A_AI_ENGINEER_CASE_STUDY.md#9-engineering-tradeoffs) record the limited live checks, RM0 additional paid API expenditure, and unmeasured full-dataset LLM outcomes. |

## Remaining Interview Risks and Recommended Wording

| Risk | Recommended wording |
|---|---|
| Overstating model quality or speed | “I measured the keyword baseline on 200 approved cases. The local model had limited historical live checks. Full-dataset LLM accuracy, model comparisons, and cross-model latency remain unmeasured.” |
| Treating synthetic activity as inference | “The fixed-response mock validated benchmark accounting and evidence handling. The request count comes from worker-call records and separate probe records.” |
| Overstating Windows isolation | “The historical checks covered scoped launch, peer authentication, refusal, exit, and ACL behavior. Durable independent inference prevention remains unresolved, and Step 2B.3.3 is blocked and deferred.” |
| Overstating refunds or deployment | “The prototype gives preliminary refund guidance from mock order data. Authentication, persistent storage, public deployment, and customer outcomes are outside the demonstrated scope.” |
| Interpreting RM0 as total cost | “The reviewed local workflow incurred RM0 in additional paid API expenditure. Hardware, electricity, setup, and engineering time still count.” |

Formal Benchmark remains **LOCKED**, actual inference authorization is **0/818**, the diagnostic ceiling is **199**, the formal ceiling is **818**, and `formal_recommendation=null`.
