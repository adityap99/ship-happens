# Ship Happens — Project Plan

---

## 1. Tech Stack

### Core Agent Layer
| Component | Choice | Reason |
|-----------|--------|--------|
| Agent orchestration | **LangGraph** (Python) | Purpose-built for stateful agent graphs; `StateGraph`, `Send()`, `interrupt()/resume()`, Postgres checkpointer all used directly |
| Observability + eval | **LangSmith** | Automatic tracing via LangChain callbacks; evaluator framework; annotation queues for human feedback |
| LLM — diagnosis | **Claude 3.5 Sonnet** (Anthropic) | Best-in-class at multi-signal reasoning and structured JSON output |
| LLM — repair (coding) | **Claude 3.5 Sonnet** (Anthropic) | Strong code generation + diff production; configurable to swap model per cost/quality tradeoff |
| LLM — synthesis | Claude 3.5 Sonnet | Same model; separate prompt and context |

### Reproduction Engine
| Component | Choice | Reason |
|-----------|--------|--------|
| Browser automation | **Playwright** (Python) | First-class network interception via `route()`, trace capture, screenshot API |
| Sandbox isolation | **Docker** | Fresh container per run; hermetic; destroyed post-run |
| Browser image | `mcr.microsoft.com/playwright` | Official image with pinned Chromium versions |

### Backend
| Component | Choice | Reason |
|-----------|--------|--------|
| Language | **Python 3.12** | LangGraph/LangChain ecosystem is Python-native |
| API framework | **FastAPI** | Async, typed, fast to scaffold ingestion endpoints |
| Database | **PostgreSQL 16** | LangGraph checkpointer, relational metadata, pgvector all on one instance |
| Vector search | **pgvector** (Postgres extension) | Tier 3 semantic memory; avoids a separate vector DB |
| Queue | **PostgreSQL** (via `pgmq` or `asyncpg` polling) | Keeps infrastructure footprint low for MVP; swap to Redis/SQS later |
| ORM / migrations | **SQLAlchemy** + **Alembic** | Standard Python ORM stack |
| Object storage | **S3** (MinIO for local dev) | Envelopes, traces, screenshots |

### SDK (Browser)
| Component | Choice | Reason |
|-----------|--------|--------|
| Language | **TypeScript** | Type-safe, standard for browser instrumentation |
| DOM snapshot | **rrweb** (or lightweight subset) | Battle-tested DOM recording; well-understood serialization format |
| Build | **tsup** | Zero-config bundler; produces ESM + CJS + IIFE outputs |
| Distribution | `<script>` tag or npm package | Both; IIFE for quick integration, npm for framework users |

### Infrastructure
| Component | Choice |
|-----------|--------|
| Local dev | **Docker Compose** (all services) |
| CI | **GitHub Actions** |
| Container registry | GitHub Container Registry (GHCR) |
| Secret management | `.env` (local), GitHub Actions secrets (CI) |

### Dashboard (Phase 3+)
| Component | Choice |
|-----------|--------|
| Framework | **Next.js** (App Router) |
| Styling | **Tailwind CSS** |
| Data fetching | Server Components + SWR for live queue updates |

---

## 2. Development Principles

### Test/evaluation-driven development

Every phase ships with its pass criteria defined *before* implementation begins. Nothing is considered done until the criteria pass.

**Three tiers of verification:**

**Tier A — Unit tests** (fast, no LLM)
Each LangGraph node is tested in isolation with mock inputs. Structural correctness: does the node produce the right output shape? Does the conditional edge route correctly? Tests use `pytest`, run in CI on every push. No LLM calls.

**Tier B — Integration tests** (subgraph-level, real LLM optional)
Each subgraph is tested end-to-end with pre-recorded `FailureEnvelope` fixtures. The subgraph runs against a seeded demo app in Docker. Pass criteria: does the subgraph produce the correct artifact type with acceptable confidence? These can run with real LLM or with a cheaper model; they run in CI on PRs.

**Tier C — Eval harness** (LangSmith, quality measurement)
Pre-recorded failure fixtures with known root causes and known verified fixes. Each run produces a `DiagnosisDocument` and `FixProposal` that are compared against the reference via LangSmith evaluators. Eval scores are the definition of quality improvement. Evals run on every phase completion and on any prompt change.

**Ground truth corpus** — every resolved failure becomes a fixture in the eval harness. The corpus grows with the system.

### Guiding constraints
- **No live production traffic in any test.** All tests run against the demo app in Docker.
- **Structured outputs everywhere.** Every inter-node handoff uses a typed dataclass. If a test can't assert on a field, the contract is underspecified.
- **Evals before prompt changes.** Any change to a prompt is justified by an eval run showing improvement on the harness.
- **One working loop beats three incomplete ones.** Complete the current phase before starting the next.

---

## 3. Phases

---

### Phase 0 — MVP: The Golden Path
**Goal:** A single end-to-end loop that can be demo'd. A failure in the demo app is captured, reproduced, diagnosed, and a fix diff is produced and verified. Every stage works; none needs to be perfect.

**What this phase deliberately omits:** parallel agents, Tier 3 memory, fidelity fallback, adjacent exploration, LangSmith evaluators, dashboard, PR integration, deduplication. Those come later.

#### What ships

**Demo app**
- A small React app with one seeded bug (e.g., checkout form crashes with `TypeError: Cannot read properties of undefined` when user skips the address step and submits)
- The bug is real code, not a contrived stub

**SDK (minimal)**
- Captures: uncaught JS exceptions and unhandled rejections only
- Captures: current URL, error message, stack trace, timestamp
- Transmits: `POST /ingest` on failure — no batching, no ring buffer, no DOM snapshots yet
- No PII scrubbing in Phase 0 (demo app has no real PII)

**Ingestion**
- FastAPI endpoint: receives payload, validates schema, writes to Postgres, enqueues
- No deduplication, no prioritization

**LangGraph Supervisor (linear)**
- `WorkflowState` with `envelope_id`, `failure_envelope`, `test_case`, `diagnosis`, `fix_proposal`, `stage`, `confidence`
- Graph: `[ingest]` → `[reproduce_subgraph]` → `[diagnose_subgraph]` → `[repair_subgraph]` → `[integrate]`
- No memory fast-path, no confidence gating yet (all confidence = 1.0 pass-through)
- Postgres checkpointer enabled from day one

**Reproduction subgraph (single fidelity)**
- Spins up demo app in Docker
- Replays the captured interaction sequence using Playwright
- Network mocking: stubs the API calls recorded in the envelope at exact responses
- Single fidelity level (Level 1 — exact); no fallback
- Produces `TestCase` with `playwright_script`, `network_fixtures`, `failure_assertion`, `reproduced: bool`

**Diagnosis subgraph (single agent)**
- Single ReAct agent (not parallel) — this is the honest MVP choice
- Tools: `analyze_stack_trace`, `fetch_source_file` (reads from repo at captured `deploymentHash`)
- Produces `DiagnosisDocument` with `affected_component`, `failure_condition`, `root_cause`
- DOM and network findings are stub/empty in Phase 0

**Repair subgraph**
- Constructs repair brief from `DiagnosisDocument` + source file
- Single LLM call to generate a diff
- Applies diff to ephemeral codebase copy
- Runs the `TestCase` Playwright script against patched code
- One retry on failure (no `[analyze_test_failure]` yet — just re-prompt with "the fix failed, try again")
- Produces `FixProposal` with `diff`, `verification_status.reproduction_test`

**Integration (minimal)**
- Prints diff to stdout + saves to `fix_proposals` table
- No PR, no dashboard, no Slack

**Infrastructure**
- `docker-compose.yml`: demo app, Postgres, MinIO, the Python worker
- `make run` starts everything; `make demo` triggers the seeded failure

#### Definition of done (Phase 0)
- [ ] `make demo` executes the full loop end-to-end without human intervention
- [ ] `TestCase` has `reproduced: True` for the seeded failure
- [ ] `DiagnosisDocument.root_cause.classification` matches `NULL_REFERENCE`
- [ ] `FixProposal.verification_status.reproduction_test` is `PASS`
- [ ] The produced diff, applied to the demo app, makes the test pass
- [ ] Postgres checkpointer state is inspectable mid-run
- [ ] LangSmith trace shows the full supervisor → subgraph → node → LLM hierarchy
- [ ] All unit tests pass (nodes tested in isolation with mock inputs)
- [ ] Total loop latency (wall clock, demo app) under 3 minutes

---

### Phase 1 — Capture Fidelity
**Goal:** The SDK captures everything the architecture specifies. The ingestion layer is production-grade.

#### What ships
- **SDK**: DOM snapshots (initial + at failure via rrweb), interaction sequence, full network log (XHR/fetch interception), console log, JS errors with raw stack trace, session metadata (browser, viewport, appVersion, deploymentHash)
- **SDK**: ring buffer — events buffered in memory, flushed only on failure via `navigator.sendBeacon`
- **SDK**: client-side PII scrub (configurable field list; default scrubs common patterns from network payloads and DOM text nodes)
- **SDK**: `ShipHappens.capture()` manual trigger API
- **SDK**: performance budget enforced — `requestIdleCallback` for non-critical work; bundle size CI gate (<10KB gzipped)
- **Ingestion**: server-side PII sweep after receipt
- **Ingestion**: deduplication (hash of `error.message + top_stack_frame + page_url`, 24hr window — same failure from 1000 users enqueues once)
- **Ingestion**: priority scoring (new error class scores higher than repeat)
- **Source map infrastructure**: upload-at-deploy script; retrieval by `deploymentHash`; Diagnosis `fetch_source_file` tool now resolves via source maps

#### Definition of done
- [ ] `FailureEnvelope` schema fully populated from a real browser session (not mocked)
- [ ] SDK bundle size CI gate passes
- [ ] 1000 identical failures from the same session → exactly 1 enqueued workflow
- [ ] Source map round-trip: minified stack trace → original file + line number in `DiagnosisDocument`
- [ ] PII scrub unit tests: 20 known-PII fixtures → confirmed absent from stored envelope
- [ ] Integration test: full loop on Phase 0 demo app still passes with the real SDK replacing the mock envelope

---

### Phase 2 — Reproduction Reliability
**Goal:** The reproduction engine handles the full range of real-world fidelity challenges and surfaces adjacent risks.

#### What ships
- **Three fidelity levels** (exact → relaxed timing → pattern match) with automatic fallback
- **ReAct loop inside `[check_failure]`**: agent reads test result and can modify assertion once before dropping fidelity level
- **Adjacent surface exploration**: `Send()` fan-out dispatches N parallel variations (different inputs, viewports, interaction timings); results reduced into `adjacent_cases[]`
- **Reproduction `[initialize_sandbox]`** reads Tier 3 memory by fingerprint → skips to the fidelity level that worked historically (even before Tier 3 is populated, the read path is wired)
- **Escalation path**: if Level 3 fails, `interrupt()` with full context

#### Definition of done
- [ ] Fidelity fallback test: Level 1 artificially fails → Level 2 engages → `TestCase.confidence` reflects level used
- [ ] Adjacent exploration: 3+ `adjacent_cases` produced for the seeded failure with different viewport/input combinations
- [ ] Sandbox isolation verified: no outbound network request escapes the mock layer (test with a mock that asserts no unmatched requests)
- [ ] Parallel fan-out latency: adjacent exploration wall-clock time is within 20% of single-variation time (demonstrating parallelism)
- [ ] `ReproductionState.fidelity_level` is recorded and consistent with the fidelity table in the architecture

---

### Phase 3 — Diagnosis Quality
**Goal:** Parallel specialist agents. LangSmith evaluators running. Diagnosis quality is measurable.

#### What ships
- **Three specialist agents** (DOM, Network, Code) dispatched in parallel via `Send()` with independent contexts
- **DOM Agent** tools: `diff_dom_snapshots`, `classify_dom_change`
- **Network Agent** tools: `analyze_network_waterfall`, `parse_response_body`, `classify_failure_type`
- **Code Agent** tools: `analyze_stack_trace`, `fetch_source_file`, `trace_call_graph`
- **Synthesis agent**: reconciles three `*Findings` structs, produces falsifiable hypothesis, runs `[validate_hypothesis]` (2–3 Playwright variations), loops via `[refine]` (synthesis only, not re-running specialists)
- **`DiagnosisState`** fully populated including `dom_findings`, `network_findings`, `code_findings`
- **LangSmith evaluators** (Tier C):
  - `affected_component.filePath` is a real file in the codebase
  - `evidence_chain` contains at least one entry per signal type
  - `root_cause.classification` matches expected for known fixture
- **Eval harness**: first 5 resolved failures from Phase 0/1/2 added as LangSmith dataset fixtures with reference `DiagnosisDocument`

**Dashboard (first cut)**
- Read-only: failure queue, workflow status per failure, diagnosis results per run
- Next.js, no authentication yet

#### Definition of done
- [ ] All three LangSmith evaluators pass on all 5 harness fixtures
- [ ] Parallel specialist latency: ≤ `max(dom_latency, network_latency, code_latency)` + 15% overhead — confirmed in LangSmith trace
- [ ] `[refine]` loop demonstrated: at least one harness fixture where first hypothesis fails validation and synthesis revises to a passing hypothesis
- [ ] `specialist_findings` preserved in `DiagnosisDocument.root_cause` (human reviewable on escalation)
- [ ] Dashboard renders live workflow status

---

### Phase 4 — Repair Quality
**Goal:** The repair loop is reliable. Regression tests run. Auto-merge eligibility is real.

#### What ships
- **`[analyze_test_failure]`**: structured failure node — runs test with `--trace`, appends failure output + LLM observation to `messages` before retry
- **`[run_regression_tests]`**: scoped to affected component + changed file paths (existing test suite subset, not full suite)
- **`FixProposal.verification_status.regression_tests`** populated
- **`[construct_brief]`** reads Tier 3 memory: top-K similar `fix_pattern` by root cause class + component (wired, even if store is mostly empty at this point)
- **Auto-merge**: eligibility gate enforced — `confidence ≥ 0.95 AND path ∉ {auth, payments, data mutations} AND no adjacent test failures AND no regression test failures`
- **PR integration**: ineligible fixes surface as GitHub PRs with full `DiagnosisDocument` + trace link + test case + verification results in body
- **LangSmith repair evaluators**:
  - Reproduction test pass rate per fix proposal
  - Attempt count distribution
  - Adjacent test failure rate

#### Definition of done
- [ ] Multi-attempt repair demonstrated: a fixture where attempt 1 fails, `[analyze_test_failure]` runs, attempt 2 passes — confirmed in LangSmith trace with distinct `messages` states
- [ ] Regression test step runs without false positives on the demo app
- [ ] Auto-merge gate rejects a high-confidence fix touching a mocked "auth" path
- [ ] GitHub PR created with all required body fields populated
- [ ] LangSmith repair evaluator scores baselined across harness fixtures

---

### Phase 5 — Memory and Continuous Improvement
**Goal:** The system improves with volume. Repeat failures are faster. The loop compounds.

#### What ships
- **Tier 3 `[integrate]` write path**: `MemoryEntry` written after every verified resolution (human-accepted or auto-merged)
  - Embedding indexed: `diagnosis_summary`, `fix_pattern`
  - Exact indexed: `error_fingerprint`
  - Quality gate: only written on confirmed resolution
- **All four Tier 3 read points active**:
  - `Supervisor [ingest]`: fingerprint match → fast-path to Repair with historical diff
  - `Reproduction [initialize_sandbox]`: skip to historically successful fidelity level
  - `Diagnosis [synthesize]`: top-K similar diagnoses as few-shot examples
  - `Repair [construct_brief]`: top-K similar fix patterns as repair precedents
- **LangSmith datasets**: every resolved failure added as ground truth entry (envelope → DiagnosisDocument + FixProposal)
- **Human feedback loop**: accepted/rejected/modified fix decisions recorded against LangSmith trace; aggregated by root cause class, path category, attempt count
- **Annotation queue**: LangSmith annotation queue wired to the dashboard review flow
- **TestCase promotion**: confirmed fixes' `TestCase` committed to the repository's test suite

#### Definition of done
- [ ] Second occurrence of the same seeded failure completes in < 30% of first-occurrence wall-clock time (fingerprint fast-path)
- [ ] Tier 3 store populated with ≥ 10 entries; top-K query returns semantically relevant results for a new similar failure
- [ ] LangSmith dataset has ≥ 10 ground truth entries; eval scores run against them
- [ ] Human reject → reason stored → observable in LangSmith aggregation
- [ ] Generated `TestCase` committed to the repo's test suite — `git log` shows the commit

---

### Phase 6 — Production Hardening
**Goal:** The system is deployable, monitored, and maintainable by someone other than the person who built it.

#### What ships
- **Authentication**: API key auth on ingestion endpoint; OAuth for dashboard
- **Rate limiting**: ingestion endpoint throttled per `appVersion`
- **Full dashboard**: failure queue, workflow status, fix proposal review, loop latency metrics, memory store browser
- **Notifications**: Slack webhook for escalations (with full context link); configurable routing
- **Deployment**: Kubernetes manifests or a `railway.toml` / `fly.toml` for one-command cloud deploy
- **Runbook**: how to add a new failure fixture to the eval harness, how to roll back a bad auto-merge, how to tune the confidence threshold
- **Load test**: 100 concurrent failure envelopes processed without queue backup

#### Definition of done
- [ ] Full loop runs on cloud deploy without local dependencies
- [ ] Rate limiter test: 1001 requests/minute from same origin → 1000 accepted, 1 rejected with 429
- [ ] Escalation Slack message received within 30 seconds of `interrupt()` firing
- [ ] All Phase 0–5 eval harness fixtures still pass (regression)
- [ ] Another engineer can run `make demo` from a clean clone with only the README

---

## Appendix — Eval Harness Fixtures

The eval harness grows with the project. Each fixture is a tuple:

```
(FailureEnvelope, expected_DiagnosisDocument, expected_FixProposal)
```

**Seeded fixtures (Phase 0)**
| ID | Bug | Expected classification |
|----|-----|------------------------|
| `fix-001` | Checkout: `user.address` is `undefined` on submit when address step skipped | `NULL_REFERENCE` |

**Add new fixtures at the end of every phase.** At least 2 new fixtures per phase. Fixtures come from:
- Seeded bugs in the demo app (early phases)
- Real resolved failures (Phase 3+)
- Edge cases that caused a regression (Phase 4+)

The harness is the system's memory of what it has gotten right. Never delete a fixture.
