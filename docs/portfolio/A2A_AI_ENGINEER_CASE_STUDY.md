# Building and Validating a Local-First A2A Customer Support System

## 1. Project Overview and Engineering Problem

Customer support routing involves interpreting a request, identifying the service that owns the relevant facts, and returning a response consistent with its business rules. This Python prototype assigns intent routing to a Supervisor and factual queries and policy decisions to specialist services. A local model can select the route when enabled. Deterministic keyword rules provide a route when inference is disabled or encounters a supported failure. The evaluation workflow was designed to measure routing errors and validate the benchmark pipeline before spending inference budget. [README.md](../../README.md) · [Supervisor routing](../../agents/supervisor_agent/supervisor_logic.py)

**Verification Scope Note.** Source inspection confirms which software paths are implemented. Existing tests using mocked HTTP or other controlled dependencies establish behavior for those test conditions. Historical live diagnostics and native Windows observations apply to their recorded runs. Synthetic benchmark evidence supports workflow and artifact-integrity claims. Planned, blocked, and unmeasured work is marked separately. **IMPLEMENTED AND VERIFIED** in the claim table refers to the named source and supporting evidence within the stated scope. Full production validation, current live retesting, and end-to-end inference containment sit outside that label.

## 2. Architecture and Technology Stack

The application comprises five independently launched Python services using the A2A SDK and Starlette. Each exposes an Agent Card and a JSON-RPC endpoint. A shared registry identifies the services, discovery reads their advertised interfaces, and an A2A client sends requests and validates structured replies. The Supervisor is the customer-facing entry point for the illustrated flow. Ollama is a local HTTP dependency used by its intent classifier. [Supervisor service](../../agents/supervisor_agent/main.py) · [Agent registry](../../shared/agent_registry.py) · [Agent discovery](../../shared/agent_discovery.py) · [A2A client](../../shared/a2a_client.py)

The Windows benchmark harness operates separately. Its Authority manages admission and evidence, while a restricted Runner executes the benchmark worker and exchanges control messages over authenticated loopback. The customer request path has no dependency on that harness. [Windows launcher](../../benchmarks/formal_windows_runner.py) · [Benchmark transport](../../benchmarks/formal_transport.py) · [OFFLINE-002 report](../../benchmarks/OFFLINE_002_MOCK_EVIDENCE_REPORT.md)

## 3. Agent Responsibilities and Communication

| Agent | Responsibility | Implementation evidence |
|---|---|---|
| **Supervisor** | Validates input, selects a specialist, forwards the original message, and returns the specialist’s structured response or an availability error. | [`agent_executor.py`](../../agents/supervisor_agent/agent_executor.py) |
| **Support** | Handles general support and FAQ responses. | [`support_logic.py`](../../agents/support_agent/support_logic.py) |
| **Order** | Looks up order details and status in mock records and returns structured data or an order-not-found response. | [`order_logic.py`](../../agents/order_agent/order_logic.py) |
| **Refund** | Answers refund policy inquiries, queries Order through A2A when an ID is present, and applies deterministic rules to the returned status. | [Refund executor](../../agents/refund_agent/agent_executor.py) · [Order lookup](../../agents/refund_agent/a2a_client.py) · [Refund rules](../../agents/refund_agent/refund_logic.py) |
| **Product** | Answers catalog, price, stock, and recommendation queries using mock product data. | [`product_logic.py`](../../agents/product_agent/product_logic.py) |

The shared response contract supports text and structured data, including error codes. During a Refund-to-Order lookup, Refund reads the status from a validated Data Part and uses it as input to its own policy decision. This makes the service collaboration inspectable and gives each failure a clear owner. [Response schema](../../shared/response_schema.py) · [A2A client](../../shared/a2a_client.py)

## 4. Local LLM Integration and Deterministic Fallback

With LLM routing enabled, the classifier sends separate system and customer messages to Ollama and requests JSON constrained to the four intent labels. The client checks completion metadata, and the parser independently validates the result and rejects duplicate keys. The Supervisor uses the resulting intent to select a specialist. Business facts and policy decisions are evaluated by the specialist’s deterministic code. [Intent classifier](../../shared/intent_classifier.py) · [LLM client](../../shared/llm_client.py) · [Supervisor executor](../../agents/supervisor_agent/agent_executor.py)

The Supervisor applies a cooperative classification deadline. Approved failures, including service unavailability and confirmed deadline expiry, trigger keyword fallback for the request. Disabled mode goes straight to keywords. Unexpected errors and external cancellation propagate. Specialist communication has a separate error boundary in the executor. Existing pipeline tests exercise recoverable failures, late responses, cancellation, and concurrency with controlled HTTP outcomes. Historical live checks separately observed outage fallback and recovery on the same Supervisor process under the documented conditions. [Routing logic](../../agents/supervisor_agent/supervisor_logic.py) · [Pipeline tests](../../tests/test_supervisor_llm_pipeline.py) · [Historical live checks](../../README.md)

## 5. End-to-End Refund Request Walkthrough

A refund inquiry containing an order ID illustrates the service boundary. The Supervisor validates the request and routes it to Refund if the enabled classifier returns a valid `refund` intent or the keyword rules select Refund. The Refund Agent extracts the ID and asks Order for its status. Order reads its mock records, and Refund applies the policy to the returned status to produce a preliminary response.

The flow has two separate availability errors. `AGENT_UNAVAILABLE` covers the Supervisor’s failure to reach the selected specialist. `ORDER_AGENT_UNAVAILABLE` covers Refund’s failure to verify the order through its dependency. The walkthrough is an architectural illustration. It assumes no specific customer record, generated model response, or refund outcome. [Supervisor executor](../../agents/supervisor_agent/agent_executor.py) · [Refund executor](../../agents/refund_agent/agent_executor.py) · [Refund tests](../../tests/test_refund_agent.py)

## 6. Evaluation Methodology

Dataset v1 contains **200 approved cases**, with 50 per intent, spanning explicit requests, paraphrases, ambiguous or multi-intent requests, multilingual inputs, and prompt-injection-style inputs. The evaluation binds results to the approved dataset fingerprint. The scorer validates stored predictions and reports overall accuracy, macro-F1, a confusion matrix, and grouped metrics. The case IDs and group labels make aggregate errors traceable to individual examples. [Dataset v1](../../benchmarks/data/intent_cases_v1.json) · [Dataset validator](../../benchmarks/validate_dataset.py) · [Scorer](../../benchmarks/score_intents.py)

The frozen comparison protocol defines a separate future full-dataset LLM experiment. OFFLINE-002 exercised the schedule with synthetic evidence to check dispatch accounting, outcomes, and producer-to-reader artifact handling. The keyword slot contributes classification dispatches, while only the LLM-format slots and their probes contribute to the synthetic request total. [Formal Comparison Protocol](../../benchmarks/FORMAL_COMPARISON_PROTOCOL.md) · [OFFLINE-002 ledger](../../benchmarks/OFFLINE_002_MOCK_EVIDENCE_REPORT.md#3-protocol-to-evidence-ledger)

## 7. Measured Results and Error Analysis

The **previously reconciled and accepted OFFLINE-001 keyword-only evaluation** produced the following results. This revision uses its approved aggregates.

| Measure | OFFLINE-001 result |
|---|---:|
| Dataset cases | 200 |
| Correct predictions | 84 |
| Incorrect predictions | 116 |
| Accuracy | **42.00%** |
| Macro-F1 | **39.38%** |
| Non-Support cases misclassified as Support | **99 of 116 total errors** |

The accepted evidence chain comprises the original **Raw predictions**, the **Score report** tied to the raw result, the **116-record Errors report**, and the **recovery and provenance Manifest**. The classifier and scorer sources define the method. The recorded artifacts establish the measured result. This draft makes no claim about GitHub availability of those artifacts. The concentration of errors in Support makes the default route worth investigating. The aggregate counts cannot establish the cause of every individual error. [Keyword rules](../../agents/supervisor_agent/supervisor_logic.py) · [Scoring method](../../benchmarks/score_intents.py)

OFFLINE-002 recorded **1,000 classification dispatches**, **1,000 corresponding outcomes**, and **818 scheduled synthetic requests**. The request total is split-source evidence: **800 MockTransport worker-call records + 6 cold-probe records + 12 warm-up probe records**. A unified 818-entry transport log has not been verified. The fixture returns a fixed `order` classification. These results characterize benchmark workflow and accounting, and provide no model accuracy estimate. [Synthetic fixture](../../benchmarks/formal_fixture_worker.py) · [OFFLINE-002 report](../../benchmarks/OFFLINE_002_MOCK_EVIDENCE_REPORT.md)

## 8. Reliability, Security, and Evidence Integrity

The OFFLINE-002 inventory verified **77/77** archived files against their raw counterparts and **34/34** direct index references against recorded sizes and SHA-256 values. The historical deployment commit, fixture/planning context commit, and portfolio review commit identify different roles. The exact authorization linkage between the two historical commits remains unverified. [OFFLINE-002 provenance and integrity](../../benchmarks/OFFLINE_002_MOCK_EVIDENCE_REPORT.md)

Historical Windows evidence supports bounded claims about launch, peer authentication, refusal, exit, and ACL checks. A separate path-compatibility exercise preserved a failed JSON-versus-LOG path-length assertion and verified the corrected matrix in a fresh attempt. That example illustrates a debugging practice useful beyond this project: retain the failed evidence, isolate the assumption that broke, and verify the correction independently. Full inference containment remains unverified. [Native observations and failure cases](../../benchmarks/OFFLINE_002_MOCK_EVIDENCE_REPORT.md#5-native-windows-observations)

## 9. Engineering Tradeoffs

The reviewed local workflow incurred **RM0 in additional paid API expenditure**. Hardware, electricity, setup, and engineering time remain part of the project cost. The deterministic route preserves service continuity for the covered inference failures. Its measured accuracy and Support-heavy error pattern show the quality tradeoff associated with simple keyword coverage.

Separate service boundaries make the source of an order fact and the owner of a refund rule clear. They also require discovery, independent startup, timeouts, and explicit error handling across service calls. Refund’s lookup illustrates why that complexity can be justified: it keeps order facts in the service that owns them. [README.md](../../README.md) · [Agent discovery](../../shared/agent_discovery.py) · [Refund-to-Order client](../../agents/refund_agent/a2a_client.py)

## 10. Limitations and Future Work

Full-dataset LLM accuracy has not been measured. Cross-model latency, resource, and quality comparisons remain unverified. Historical live diagnostics cover limited cases in their recorded environments. Durable independent inference prevention for **Step 2B.3.3 remains BLOCKED / DEFERRED**. Live timeout drain and whole-session cross-process resumption also remain unverified. [README.md](../../README.md) · [OFFLINE-002 limitations](../../benchmarks/OFFLINE_002_MOCK_EVIDENCE_REPORT.md#7-limitations-and-unverified-claims)

The prototype uses mock business records and preliminary refund rules. Real-world customer deployment and adoption metrics are unavailable. Persistent storage, authentication, and public deployment remain future work. A reproducible keyword-mode demonstration is the next proposed portfolio asset, paired with the measured baseline and its error analysis. [ROADMAP.md](../../ROADMAP.md) · [Refund rules](../../agents/refund_agent/refund_logic.py)

## Mermaid Architecture Diagram

```mermaid
flowchart LR
    subgraph APP["Customer-facing A2A application"]
        C["Customer"] -->|"A2A JSON-RPC inquiry"| S["Supervisor<br/>Validate input and resolve intent"]
        S -->|"LLM routing enabled"| L["Intent classifier<br/>Local Ollama HTTP dependency"]
        L -->|"Validated intent label"| R["Supervisor<br/>Route original message"]
        L -->|"Approved recoverable failure or deadline"| K["Deterministic keyword rules"]
        S -->|"LLM routing disabled"| K
        K -->|"Keyword intent label"| R

        R -->|"A2A"| SU["Support Agent<br/>FAQ and support logic"]
        R -->|"A2A"| O["Order Agent<br/>Deterministic order lookup"]
        R -->|"A2A"| F["Refund Agent<br/>Deterministic refund policy"]
        R -->|"A2A"| P["Product Agent<br/>Catalog and recommendation rules"]

        F -->|"A2A order-status request"| O
        O -->|"Structured order status"| F

        SU --> RESP["Supervisor response<br/>Native A2A Text and Data Parts"]
        O --> RESP
        F --> RESP
        P --> RESP
        RESP --> C
    end

    subgraph BENCH["Separate Windows benchmark harness"]
        A["Authority<br/>Admission and verification"]
        W["Restricted Runner<br/>Benchmark worker"]
        E["Benchmark evidence<br/>Raw results and reconciled artifacts"]
        A <-->|"Authenticated loopback control"| W
        W -->|"Write raw results"| E
        A -->|"Verify and reconcile evidence"| E
    end
```

The diagram was reviewed against the routing and Refund-to-Order call sites. It uses standard Mermaid flowchart syntax. GitHub rendering was not exercised in this review. [Supervisor executor](../../agents/supervisor_agent/agent_executor.py) · [Refund-to-Order client](../../agents/refund_agent/a2a_client.py) · [OFFLINE-002 native observations](../../benchmarks/OFFLINE_002_MOCK_EVIDENCE_REPORT.md#5-native-windows-observations)

## Representative Refund Request Walkthrough

**Architectural illustration.** Assume a refund inquiry with a syntactically valid order ID.

1. The Supervisor validates the input and uses the enabled classification path or the applicable keyword rules to select Refund.
2. The Supervisor sends the original message to Refund through A2A. Refund extracts the ID and sends an A2A order-status request to Order.
3. Order returns a structured result. Refund applies its status-based policy or selects the appropriate missing-order or dependency-failure response.
4. Refund returns its structured preliminary result to the Supervisor, which passes the response back as native A2A parts.

[Supervisor routing](../../agents/supervisor_agent/supervisor_logic.py) · [Refund executor](../../agents/refund_agent/agent_executor.py) · [Refund-to-Order client](../../agents/refund_agent/a2a_client.py) · [Refund policy](../../agents/refund_agent/refund_logic.py)

## Claim-to-Source Verification Table

| Claim | Classification | Repository-relative source or approved evidence | Verification scope and limitation |
|---|---|---|---|
| Five A2A services with independent specialist routing | **IMPLEMENTED AND VERIFIED** | `agents/*/main.py`, `agents/supervisor_agent/agent_executor.py`, `shared/a2a_client.py` | Source confirms the service interfaces and message flow. Existing service and client tests cover scoped behavior. |
| Refund queries Order and owns the policy decision | **IMPLEMENTED AND VERIFIED** | `agents/refund_agent/agent_executor.py`, `agents/refund_agent/a2a_client.py`, `agents/refund_agent/refund_logic.py` | Source and existing tests cover preliminary status-driven decisions over mock records. Delivery-date enforcement and actual refunds are outside that scope. |
| Local structured classification and keyword fallback | **IMPLEMENTED AND VERIFIED** | `shared/intent_classifier.py`, `shared/llm_client.py`, `agents/supervisor_agent/supervisor_logic.py` | Source confirms output validation and fallback behavior. General model accuracy and server-side cancellation remain unverified. |
| Timeout, cancellation, failure, and concurrency cases | **SYNTHETIC / MOCK** | `tests/test_supervisor_llm_pipeline.py` | Existing tests cover application behavior with controlled HTTP inputs. |
| Live routing, outage fallback, and same-process recovery | **HISTORICALLY ACCEPTED** | `README.md` | Limited historical cases under recorded environments. Current live retesting and full-dataset comparisons remain outside this evidence. |
| OFFLINE-001 measured keyword baseline | **IMPLEMENTED AND VERIFIED** | `benchmarks/data/intent_cases_v1.json`, `agents/supervisor_agent/supervisor_logic.py`, `benchmarks/score_intents.py` and the accepted OFFLINE-001 evidence chain | Source defines the method. The accepted Raw, Score, Errors, and Manifest support the reported aggregate for the original evaluation. |
| OFFLINE-002 workflow accounting | **SYNTHETIC / MOCK** | `benchmarks/OFFLINE_002_MOCK_EVIDENCE_REPORT.md`, `benchmarks/formal_fixture_worker.py` | Split-source counts and scoped artifact checks for a fixed-response fixture. Model accuracy and latency are outside scope. |
| Native Windows launch, peer, exit, and ACL evidence | **HISTORICALLY ACCEPTED** | `benchmarks/formal_windows_runner.py`, `benchmarks/formal_transport.py`, `benchmarks/OFFLINE_002_MOCK_EVIDENCE_REPORT.md` | Acceptance applies to the recorded deployments and checks. Full inference containment remains unverified. |
| Full-dataset LLM results and durable inference prevention | **BLOCKED / UNVERIFIED** | `benchmarks/FORMAL_COMPARISON_PROTOCOL.md`, `benchmarks/OFFLINE_002_MOCK_EVIDENCE_REPORT.md` | The protocol defines future measurements. Step 2B.3.3 remains deferred. |
| Persistent storage, authentication, and public deployment | **PLANNED** | `ROADMAP.md` | Proposed work. Real-world deployment and adoption metrics are unavailable. |

## Remaining Material Exceptions and Publication Risks

- Preserve all six OFFLINE-002 exceptions when citing the historical results. In particular, the exact dual-commit authorization linkage remains unresolved. Journal ordering and certain rejection evidence rely on historical reporting. The supplementary package has no independently verified acceptance assignment, and the inventory did not include fresh effective ACL testing. [OFFLINE-002 Exception Register](../../benchmarks/OFFLINE_002_MOCK_EVIDENCE_REPORT.md#10-exception-register)
- Public result descriptions should identify the OFFLINE-001 measurements as deterministic keyword results, OFFLINE-002 as synthetic workflow evidence, and historical live diagnostics by their bounded scope. Full-dataset LLM measurements and customer outcomes remain unavailable.
- The draft uses approved aggregates and repository-relative references. Owner review is still required before archival or publication.

## Benchmark Authorization Boundary

Formal Benchmark remains **LOCKED**, actual LLM inference authorization **0/818**, diagnostic ceiling **199**, formal ceiling **818**, and `formal_recommendation=null`.
