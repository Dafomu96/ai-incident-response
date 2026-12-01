# AI Incident Response System

> Personal project: 5 LangGraph agents that triage, diagnose and propose remediations for infrastructure incidents. RAG over runbooks, Human-in-the-Loop via Slack, tracing with LangSmith. The tools fall back to mock data when no Prometheus, Loki, GitHub or Kubernetes endpoint is configured.

---

## Table of Contents

1. [Motivation](#1-motivation)
2. [Architecture](#2-architecture)
3. [The 5 Agents](#3-the-5-agents)
4. [Technical Stack](#4-technical-stack)
5. [Architecture Decision Records (ADRs)](#5-architecture-decision-records-adrs)
6. [Evaluation Results](#6-evaluation-results)
7. [Repository Structure](#7-repository-structure)
8. [Setup](#8-setup)
9. [Usage](#9-usage)
10. [Observability](#10-observability)
11. [Roadmap](#11-roadmap)

---

## 1. Motivation

Finding the root cause of a serious incident can take an on-call engineer a long time, and every minute of downtime costs money and affects users. The manual process has three structural problems:

**Context fragmentation.** Logs are in Loki, metrics in Prometheus, recent commits in GitHub, and pod status in Kubernetes. The on-call SRE must correlate these sources manually under pressure.

**Non-persistent knowledge.** Runbooks and historical postmortems exist but are not consulted systematically. Each incident is resolved from scratch without leveraging accumulated knowledge.

**High-risk decisions without full context.** The engineer approving a rollback at 3am does not always have access to the complete diagnosis that led to that recommendation.

This system addresses all three: it collects context in parallel, automatically queries the historical knowledge base, and presents high-risk decisions with all the context needed for an informed approval.

---

## 2. Architecture

### Full flow

```
Prometheus/PagerDuty Alert
         |
         v
+-----------------+
|  Agent 1        |  Groq Llama 3.3 70B -- P1/P2/P3 classification
|  Monitor &      |  Target latency: <500ms
|  Triage         |
+--------+--------+
         | [P1/P2: escalate] ----------- [P3 trivial: auto-resolve]
         v
+-----------------+
|  Agent 2        |  asyncio.gather -- parallel collection
|  Data           |  Loki (logs) + Prometheus (metrics) +
|  Collector      |  GitHub API (commits) + K8s API (pods)
+--------+--------+
         |
         v
+-----------------+
|  Agent 3        |  Groq Llama 3.3 70B (Claude Sonnet planned)
|  Diagnostic     |  RAG over runbooks + historical postmortems
|  Reasoner  -----+--[low confidence]--> Agent 2 (retry, wider window)
|  (Core)         |  Chain-of-thought + Pydantic structured output
+--------+--------+
         | [confidence >= threshold]
         v
+-----------------+
|  Agent 4        |  Classifies actions by risk (LOW/HIGH)
|  Remediation    |  LOW: auto-executable
|  Planner        |  HIGH: generates HITLRequest for Slack approval
+--------+--------+
         |
    +----+----+
    |         |
    v         v
 [HIGH]    [LOW / auto]
 HITL       Auto
 Slack -->  execution
 approval   |
    +--------+
         |
         v
+-----------------+
|  Agent 5        |  Generates structured postmortem
|  Postmortem     |  Ingests into ChromaDB <-- Learning loop
|  Writer         |
+-----------------+
```

### LangGraph graph properties

**Persistent state.** `IncidentState` (typed TypedDict) is persisted at each node via checkpointing: `MemorySaver` in development, `SqliteSaver` on disk with `ENVIRONMENT=production`. With the SQLite checkpointer, an incident paused waiting for approval survives a restart and resumes from the same step.

**Remediation safeguards (enforced in code).** Execution is simulated: the execution node logs each command instead of calling the cluster. Everything around it is real:
- **Risk policy** (`graph/policy.py`): the LLM proposes LOW/HIGH labels, but a deterministic allowlist decides. Only a short list of reversible commands can run without approval, anything unknown is HIGH, destructive commands are BLOCKED and never run. The LLM can make an action stricter, never looser.
- **Real approval pause**: HIGH actions send a Slack request (`hitl_node`) and the graph stops in `await_approval` with LangGraph `interrupt()`. It resumes only with `Command(resume=...)` carrying a human decision, and fails closed: no decision, no execution. Sending and waiting are separate nodes, so resuming never re-sends the Slack message.
- **No duplicate actions** (`graph/action_ledger.py`): each action is claimed in a SQLite ledger keyed by `(alert_id, action_id)` before it runs. A retry or checkpoint replay finds the claim and skips it; an action interrupted mid-execution is flagged for a manual check instead of being re-run.
- **Slack callback**: request signature verified (`SLACK_SIGNING_SECRET`, mandatory in production), approver allowlist (`SLACK_APPROVER_IDS`), and one decision per incident, so a double click can't resume the graph twice.

**Native cyclic loop.** If the Diagnostic Reasoner determines it needs more data (`requires_more_data=True`), the graph automatically returns to the Data Collector with an expanded time window. Maximum 2 retries to prevent infinite loops.

**Conditional edges.** Three explicit decision points in the graph: escalate or auto-resolve (after triage), re-diagnose or plan (after diagnosis), HITL or execute (after planning).

**Error recovery.** Dedicated `error` node that captures exceptions, logs them to LangSmith, and prevents the graph from entering an inconsistent state.

---

## 3. The 5 Agents

### Agent 1 -- Monitor & Triage (`agents/monitor_triage.py`)

**Role:** System entry point. First contact with the alert.

**Model:** Groq Llama 3.3 70B -- chosen for latency (<500ms), not reasoning capability.

**Responsibilities:** receives `IncidentAlert` from Prometheus or PagerDuty, classifies severity P1/P2/P3, extracts affected components and time window, decides whether to escalate to the full graph.

**Output:** `IncidentReport` -- severity, affected components, escalation flag, classification reasoning.

---

### Agent 2 -- Data Collector (`agents/data_collector.py`)

**Role:** Investigator. Collects full context in parallel.

**Model:** No LLM -- direct tool-calling to APIs only.

**Responsibilities:** Loki logs (last N hours), Prometheus metrics (error rate, p99 latency, CPU, memory), GitHub commits and PRs, Kubernetes pod status.

**Parallelism:** `asyncio.gather` -- all 4 sources queried simultaneously. All tools have automatic mock fallback when URL/token is not configured.

---

### Agent 3 -- Diagnostic Reasoner (`agents/diagnostic_reasoner.py`)

**Role:** Core of the project. The most complex agent in the system.

**Model:** Groq Llama 3.3 70B. Claude Sonnet is the planned upgrade (not tested yet).

**Responsibilities:** reasons over the full collected context, queries the RAG knowledge base of runbooks and historical postmortems, generates root cause hypotheses ordered by probability with evidence, sets `requires_more_data=True` if confidence is low.

**Output:** `DiagnosisResult` with hypotheses, `overall_confidence`, full `reasoning_chain`.

---

### Agent 4 -- Remediation Planner (`agents/remediation_planner.py`)

**Role:** Translates the diagnosis into concrete actions.

**Model:** Groq Llama 3.3 70B. Claude Sonnet is the planned upgrade (not tested yet).

**Permission matrix (enforced by `graph/policy.py`, not by the LLM):**
- **LOW (auto-executable):** `kubectl rollout restart deployment/...`, `kubectl scale deployment/... --replicas=1..10`
- **HIGH (requires approval):** rollback and any command not on the LOW allowlist
- **BLOCKED (never executed):** deleting namespaces/PVCs/deployments/secrets, `DROP`/`TRUNCATE`, `rm -rf`, `FLUSHALL`

**Output:** `RemediationPlan` with the policy applied + one `HITLRequest` covering every HIGH action.

---

### Agent 5 -- Postmortem Writer (`agents/postmortem_writer.py`)

**Role:** Closes the loop. Generates the postmortem and feeds back into the system.

**Model:** Groq Llama 3.3 70B. Claude Sonnet is the planned upgrade (not tested yet).

**Key differentiator:** ingests the generated postmortem into ChromaDB so future diagnoses benefit from accumulated knowledge. Closed learning loop.

**Output:** `PostmortemDraft` + automatic ingestion into the RAG knowledge base.

---

## 4. Technical Stack

### Agent orchestration

| Component | Technology | Decision |
|---|---|---|
| Agent framework | LangGraph | Cyclic state, checkpointing, conditional edges |
| Graph state | Typed TypedDict | Static typing, mypy compatible |
| Checkpointing dev | MemorySaver | In-memory, no dependencies |
| Checkpointing prod | SqliteSaver | Persistence across restarts |

### LLM Models

| Agent | Model used today | Planned (not tested yet) | Criterion |
|---|---|---|---|
| Agent 1 (Triage) | Groq Llama 3.3 70B | Groq Llama 3.3 70B | Latency <500ms |
| Agents 3/4/5 | Groq Llama 3.3 70B | Claude Sonnet | Deep reasoning |
| RAG contextualization | Groq Llama 3.3 70B | Claude Haiku | Minimum cost per chunk |
| Global fallback | none | GPT-4o | Resilience |

### RAG -- Knowledge Base

| Component | Technology | Decision |
|---|---|---|
| Vector store | ChromaDB | Local persistence, easy setup |
| Embeddings | sentence-transformers (all-MiniLM-L6-v2) | Open source, no per-call cost |
| Chunking | RecursiveCharacterTextSplitter | 512 tokens, 50 overlap |
| Contextualization | Contextual Retrieval (Anthropic) | +50-100 context tokens per chunk |
| Reranking | Cohere Rerank v3 | Improved retrieval precision (optional) |

### Schemas and validation

All implemented with **Pydantic v2** -- strict validation, native JSON Schema, retry logic on parsing errors: `IncidentAlert`, `IncidentReport`, `DiagnosisResult`, `RemediationPlan`, `HITLRequest`, `PostmortemDraft`.

### Infrastructure

| Component | Technology |
|---|---|
| API backend | FastAPI + WebSockets |
| Containerization | Docker + docker-compose |
| CI/CD | GitHub Actions |
| Observability | LangSmith |
| HITL | Slack bot with interactive buttons |

---

## 5. Architecture Decision Records (ADRs)

### ADR-001 -- LangGraph over crewAI

**Context:** LangGraph, crewAI and AutoGen were evaluated as orchestration frameworks.

**Decision:** LangGraph.

**Reasons:** Incidents have complex, non-linear state. The Diagnostic Reasoner may need to return to the Data Collector if diagnosis confidence is low. crewAI is optimized for linear pipelines with fixed roles and does not natively support conditional loops. LangGraph provides exactly the pattern this system needs: cyclic graph with typed state, checkpointing for fault recovery, and conditional edges for explicit, testable decision logic.

**Trade-off:** More verbose code and steeper learning curve than crewAI. Acceptable in exchange for granular flow control.

---

### ADR-002 -- Three models with task-specific criteria

**Context:** A single model could be used for all agents.

**Decision:** Different models per task type.

**Reasons:** Agent 1 needs latency below 500ms -- Groq with Llama 3.3 70B responds in ~300ms. Agents 3, 4 and 5 need deep reasoning and reliable structured outputs, so the plan is Claude Sonnet for them, Claude Haiku for RAG chunk contextualization (hundreds of small calls) and GPT-4o as global fallback. Today everything runs on Groq; the other models are not wired in or tested yet.

**Trade-off:** Higher operational complexity (multiple API keys). Offset by cost-latency-quality optimization per task.

---

### ADR-003 -- Contextual Retrieval over classic RAG

**Context:** Classic RAG (chunk -> embedding -> retrieval) was initially implemented.

**Decision:** Contextual Retrieval (Anthropic, September 2024).

**Reasons:** Operational runbooks lose meaning when split into 512-token chunks. Contextual Retrieval adds 50-100 LLM-generated context tokens to each chunk before embedding. Anthropic reports 35% fewer failed retrievals with contextual embeddings, 49% when contextual BM25 is added and 67% with reranking on top. This project combines the same three pieces (BM25, dense embeddings and a Cohere reranker), but I have not measured the gain on its own data.

**Trade-off:** Additional ingestion cost (one-time per document, not per retrieval). Offset by improved diagnostic precision.

---

### ADR-004 -- HITL by action risk, not incident severity

**Context:** Whether to implement HITL for all incidents or only some.

**Decision:** Permission matrix by action type, independent of incident severity.

**Reasons:** Severity describes incident impact. Action risk describes remediation impact. They are orthogonal dimensions. A reversible action (restart pod) is safe to auto-execute even in a P1. A destructive action (rollback deployment) requires human approval even in a P2.

**Trade-off:** Agent 4's LOW/HIGH classification may be wrong in edge cases. That's why the label is not trusted: `graph/policy.py` re-classifies every command against an allowlist in code, so a mislabelled action can only end up stricter. The cost is that new safe commands must be added to the allowlist explicitly.

---

### ADR-005 -- Custom evaluation over RAGAS

**Context:** RAGAS is the standard framework for RAG system evaluation.

**Decision:** Direct evaluation against ground truth with LangSmith and custom metrics.

**Reasons:** RAGAS has dependency conflicts with LangGraph 0.2+ in Python 3.11 and adds LLM cost per evaluation. Direct evaluation against 8 test incidents, each with a known root cause, severity and correct actions, says more about this system than abstract faithfulness metrics.

---

## 6. Evaluation Results

Evaluation over **8 test incidents** written for this project, each with a known root cause, severity and correct actions. Model: Groq Llama 3.3 70B. With 8 cases one incident is 12.5 points, so read these numbers as a first measurement, not a benchmark.

| Metric | Result | Production target |
|---|---|---|
| Severity accuracy | 62% | >85% |
| Top-1 diagnostic accuracy | 38% | >70% |
| Top-3 diagnostic accuracy | 62% | >90% |
| Avg keyword score | 23% | >50% |
| Avg confidence | 84% | -- |
| HITL trigger rate | 100% | -- |
| Postmortem rate | 100% | -- |
| Avg diagnosis attempts | 1.0 | -- |
| Time-to-diagnose (avg) | ~7s | <30s |

**Analysis:** The system correctly diagnoses incidents with clear signals in logs and commits (DB connection pool, N+1 queries, Elasticsearch). It struggles with infrastructure incidents without code signals (expired SSL, full disk). Next step: run the same 8 incidents with Claude Sonnet to see whether a stronger model closes the gap (not tested yet).

`evals/results_latest.json` holds whatever the last run evaluated; right now that is a single-incident run (`--incident hist-001`). `python -m evals.run_evals` regenerates it over all 8.

**Harness fixes, not yet re-measured.** Reviewing the evaluation showed it was penalising the system for bugs in the harness itself:
- Mock data was keyed by service, so hist-008 (expired SSL certificate on payment-service) received the connection-pool evidence of hist-001 and could not be diagnosed correctly by any model. Each incident now carries its own evidence (logs, metrics, commits, pod status) in the dataset.
- Every incident received the same generic Kubernetes mock, which reported `postgres-primary-0 NotReady` and memory pressure, pushing all diagnoses towards the database. Pod status is now per incident.
- Top-1/top-3 counted a diagnosis as correct only if it contained the literal keywords. Scoring now also accepts equivalent wording (`KEYWORD_SYNONYMS` in `evals/metrics.py`, whole words only), and the strict literal metric is still reported alongside it.
- Groq calls now retry with backoff on rate limits (`GROQ_MAX_RETRIES`, default 6), so a 429 on the free tier doesn't drop an incident from the run.

The table above predates these fixes. Note also that the evidence is synthetic and fairly explicit (alert descriptions and commit notes hint at the cause), so the 8 incidents work as a smoke test of the pipeline rather than a realistic benchmark.

---

## 7. Repository Structure

```
ai-incident-response/
|-- agents/                     # The 5 LangGraph agents
|   |-- monitor_triage.py       # Agent 1: P1/P2/P3 classification with Groq
|   |-- data_collector.py       # Agent 2: parallel collection with asyncio
|   |-- diagnostic_reasoner.py  # Agent 3: RAG + chain-of-thought (core)
|   |-- remediation_planner.py  # Agent 4: remediation plan + HITL trigger
|   `-- postmortem_writer.py    # Agent 5: postmortem + RAG ingestion
|
|-- graph/                      # LangGraph orchestration
|   |-- state.py                # IncidentState -- typed TypedDict
|   |-- workflow.py             # StateGraph + conditional edges + approval pause
|   |-- policy.py               # Deterministic risk policy (LOW / HIGH / BLOCKED)
|   |-- action_ledger.py        # Idempotency ledger: no action runs twice
|   `-- checkpointer.py         # MemorySaver (dev) / SqliteSaver (prod)
|
|-- tools/                      # Tool-calling to external APIs
|   |-- prometheus.py           # Historical metrics (service-specific mock)
|   |-- loki.py                 # Logs for last N hours (service-specific mock)
|   |-- github_api.py           # Recent commits and PRs (service-specific mock)
|   |-- kubernetes_api.py       # Pod status (with mock)
|   `-- slack_hitl.py           # Slack bot HITL with Approve/Reject buttons
|
|-- rag/                        # RAG pipeline with Contextual Retrieval
|   |-- ingestion.py            # Chunking + contextualization + embedding
|   |-- retriever.py            # Dense search + optional Cohere reranker
|   |-- chroma_store.py         # ChromaDB singleton
|   `-- seed_runbooks.py        # 5 example runbooks for initial ingestion
|
|-- schemas/                    # Pydantic v2 -- typed structured outputs
|   |-- incident.py             # IncidentAlert + IncidentReport
|   |-- diagnosis.py            # DiagnosisResult + RootCauseHypothesis
|   |-- remediation.py          # RemediationPlan + HITLRequest
|   `-- postmortem.py           # PostmortemDraft + to_rag_document()
|
|-- evals/                      # Evaluation with LangSmith + ground truth
|   |-- datasets/
|   |   `-- historical_incidents.json   # 8 test incidents with known root causes
|   |-- run_evals.py            # Evaluation runner
|   |-- metrics.py              # Top-1/3 accuracy, keyword score, severity accuracy
|   `-- results_latest.json     # Output of the last run (overwritten each time)
|
|-- api/                        # FastAPI backend
|   `-- main.py                 # REST + WebSocket + /slack/actions callback
|
|-- frontend/                   # React + Vite dashboard
|   `-- src/App.jsx             # Live pipeline log, HITL queue, eval metrics
|
|-- infra/                      # Infrastructure
|   |-- Dockerfile
|   `-- docker-compose.yml
|
|-- .github/workflows/
|   `-- ci.yml                  # Tests + lint + Docker build on each push
|
|-- docs/                       # Architecture Decision Records
|   |-- ADR-001-langgraph.md
|   |-- ADR-002-models.md
|   |-- ADR-003-contextual-retrieval.md
|   |-- ADR-004-hitl.md
|   `-- ADR-005-evaluation.md
|
|-- tests/                      # 127 tests -- schemas, routing, tools, HITL, safeguards, eval harness, API
|   |-- test_schemas.py
|   |-- test_state.py
|   |-- test_tools_mock.py
|   |-- test_hitl.py
|   `-- test_data_collector.py
|
|-- demo.py                     # Single-command demo script
|-- run_incident.py             # End-to-end test script
|-- pyproject.toml
|-- .env.example
`-- README.md
```

---

## 8. Setup

### Requirements

- Python 3.11+
- Docker Desktop (for containerized execution)
- Node.js 18+ (for frontend dashboard)

### Installation

```bash
# 1. Clone the repository
git clone https://github.com/Dafomu96/ai-incident-response.git
cd ai-incident-response

# 2. Virtual environment and dependencies
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pip install langchain-text-splitters python-multipart

# 3. Environment variables
cp .env.example .env
# Edit .env -- minimum: GROQ_API_KEY

# 4. Seed runbooks into ChromaDB
python -m rag.seed_runbooks

# 5. Run the demo
python demo.py
```

### Minimum environment variables for development

```bash
GROQ_API_KEY=gsk_...              # Required -- all agents
LANGSMITH_API_KEY=lsv2_pt_...     # Recommended -- observability
LANGCHAIN_TRACING_V2=true
LANGCHAIN_ENDPOINT=https://eu.api.smith.langchain.com
LANGCHAIN_PROJECT=ai-incident-response
SLACK_BOT_TOKEN=xoxb-...          # Optional -- real HITL
SLACK_HITL_CHANNEL=#incident-approvals
SLACK_SIGNING_SECRET=...          # Verifies /slack/actions (required in production)
SLACK_APPROVER_IDS=U012AB,U034CD  # Optional -- who can approve (empty = anyone in the channel)
```

> All external tools (Prometheus, Loki, GitHub, K8s) have automatic service-specific mocks when URL/token is not configured. The system runs end-to-end with only `GROQ_API_KEY`.

### Docker

```bash
docker-compose -f infra/docker-compose.yml up --build
# API available at http://localhost:8000
```

### Frontend dashboard

```bash
cd frontend
npm install
npm run dev
# Dashboard at http://localhost:3000
```

---

## 9. Usage

### Single-command demo

```bash
python demo.py
```

Runs the full pipeline with a sample P2 incident, shows all 5 agents executing, sends HITL to Slack if applicable, and displays results with colored output.

### End-to-end test

```python
from schemas.incident import IncidentAlert
from graph.workflow import compile_graph

alert = IncidentAlert(
    alert_id="inc-001",
    service="payment-service",
    metric="http_request_duration_seconds_p99",
    value=2.34,
    threshold=0.5,
    description="P99 latency spike -- possible DB connection pool exhaustion",
    labels={"env": "production", "region": "eu-west-1"},
)

graph = compile_graph()
result = graph.invoke(
    {"alert": alert, "diagnosis_attempts": 0, "resolved": False, "messages": []},
    config={"configurable": {"thread_id": alert.alert_id}},
)

print(result["incident_report"].severity)            # P2
print(result["diagnosis"].top_hypothesis.hypothesis) # root cause
print(result["diagnosis"].overall_confidence)        # 0.90
print(result["remediation_plan"].requires_approval)  # HIGH risk actions
```

### REST API

```bash
# Trigger incident
curl -X POST http://localhost:8000/incident \
  -H "Content-Type: application/json" \
  -d '{"alert_id": "inc-001", "service": "payment-service",
       "metric": "error_rate", "value": 0.45, "threshold": 0.05,
       "description": "Critical error rate spike"}'

# Get incident status
curl http://localhost:8000/incident/inc-001

# Health check
curl http://localhost:8000/health
```

### Evaluation

```bash
# Evaluate single incident
python -m evals.run_evals --incident hist-001

# Evaluate all 8 incidents
python -m evals.run_evals

# Results saved to evals/results_latest.json
```

### Tests

```bash
pytest tests/ -v           # 127 tests
pytest tests/ --cov=.      # with coverage
```

---

## 10. Observability

### LangSmith

Every graph execution generates a full trace with input/output per node, token usage per agent, latency, and errors. Set `LANGCHAIN_TRACING_V2=true` and `LANGSMITH_API_KEY` to enable.

Typical trace metrics:

- Total: ~5.5s, ~5.1K tokens
- monitor_triage: 0.82s, 643 tokens
- diagnostic_reasoner: 1.77s, 2.3K tokens
- remediation_planner: 1.02s, 879 tokens
- postmortem_writer: 1.51s, 1.3K tokens

### HITL -- Slack bot

When Agent 4 generates a HIGH risk action, the bot sends to `#incident-approvals`:

- Action description and risk level
- Diagnosis summary with confidence score
- Exact command to execute
- **Approve** / **Reject** buttons
- Auto-escalation after 10 minutes with no response
- If several actions are HIGH, all of them are listed: the approval covers exactly those actions

The graph stays paused until the decision arrives. `/slack/actions` verifies the Slack signature, checks the approver against `SLACK_APPROVER_IDS`, records one decision per incident and resumes the graph in the background.

---

## 11. Roadmap

### Week 1 -- Core skeleton [DONE]
- [x] Repository structure and Pydantic v2 schemas
- [x] `IncidentState` TypedDict and `StateGraph` with conditional edges
- [x] All 5 agents with main logic
- [x] Service-specific mock tools
- [x] RAG pipeline (Contextual Retrieval)
- [x] 71 tests passing

### Week 2 -- Real integrations [DONE]
- [x] ChromaDB with 5 seeded runbooks
- [x] End-to-end test with real Groq
- [x] HITL with real Slack bot -- Approve/Reject buttons working
- [x] Learning loop: postmortem -> ChromaDB verified
- [x] FastAPI with REST and WebSocket endpoints

### Week 3 -- Evaluation + CI/CD + Docker [DONE]
- [x] LangSmith integrated -- full traces per execution
- [x] Dataset of 8 historical incidents with ground truth
- [x] Evaluation runner with custom metrics
- [x] GitHub Actions CI/CD
- [x] Docker working end-to-end

### Week 5 -- Enforced safeguards [DONE]
- [x] Real approval pause with LangGraph `interrupt()`, resumed from the Slack callback
- [x] Deterministic risk policy in code (LOW / HIGH / BLOCKED)
- [x] Idempotency ledger so retries and checkpoint replays never repeat an action
- [x] SQLite checkpointer wired in for production
- [x] Slack signature verification and approver allowlist
- [x] 106 tests passing

### Week 6 -- Evaluation harness fixes [DONE]
- [x] Per-incident evidence in the eval dataset (no more shared service mocks)
- [x] Per-incident pod status instead of one generic Kubernetes mock
- [x] Scoring that accepts equivalent wording, with the strict metric kept alongside
- [x] Groq retries with backoff on rate limits
- [x] 127 tests passing
- [ ] Re-run the 8 incidents with the fixed harness

### Week 4 -- Frontend + Documentation [DONE]
- [x] React + Vite dashboard with live pipeline log
- [x] HITL queue with Approve/Reject from dashboard
- [x] Evaluation metrics tab
- [x] 5 complete ADRs in `/docs/`
- [x] Railway deployment configured

---

## Project Summary

**For recruiters:** AI-powered incident response system that automates the diagnosis and remediation of production infrastructure outages. 5 specialized AI agents work together to detect, investigate, diagnose, remediate, and document incidents automatically (remediation execution is simulated). High-risk actions pause the pipeline until a human approves them via a Slack bot, and a policy in code blocks destructive commands. Produces a first diagnosis in about 7 seconds. On 8 test incidents the correct root cause is the top hypothesis in 3 and among the top 3 in 5. Personal project with 127 automated tests; runs with Docker.

**For technical interviewers:** 5 LangGraph agents with cyclic state and conditional edges -- the Diagnostic Reasoner loops back to the Data Collector when confidence is low. RAG over runbooks with Contextual Retrieval (Anthropic's technique; the gain is not measured here). Pydantic v2 structured outputs, LangSmith tracing, Slack HITL with a real `interrupt()` pause, a deterministic risk policy and an idempotency ledger. Top-3 diagnostic accuracy of 62% (5 of 8 test incidents) with Groq; Claude Sonnet is the next model to test.

---

## Author

**David Font Munoz** -- AI/ML Engineer
[GitHub](https://github.com/Dafomu96) · [GitLab](https://gitlab.com/Dafomu96) · [LinkedIn](https://www.linkedin.com/in/davidfontmunoz/)

---

*Weeks 1-4 completed.*
