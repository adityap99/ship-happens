# Ship Happens — System Architecture

---

## Overview

Ship Happens is a closed-loop autonomous verification system. Its job is to take a failure signal from a real user and, without human intervention, produce a verified fix ready to ship.

The system has six stages, each producing a structured artifact consumed by the next. Nothing freeform passes between stages. Every handoff is a well-defined data contract.

The orchestration and agent layer is built entirely on **LangGraph**. Every decision-making component — reproduction, diagnosis, repair — is a typed LangGraph `StateGraph` whose nodes are tools, LLM calls, or conditional routers. The top-level pipeline is a LangGraph supervisor that composes these subgraphs and owns the escalation path. **LangSmith** instruments every graph, every node, every LLM call, and every tool invocation — giving full end-to-end observability across the entire loop.

```
PRODUCTION (read-only signal source)
        │
        │  Failure Envelope
        ▼
┌─────────────────────────────────────────────────────────────┐
│                    INGESTION LAYER                          │
│  validate → scrub PII → deduplicate → prioritize → queue   │
└─────────────────────────┬───────────────────────────────────┘
                          │
                          │  WorkflowState (typed dict)
                          ▼
┌─────────────────────────────────────────────────────────────┐
│          LANGGRAPH SUPERVISOR GRAPH                         │
│                                                             │
│  ┌─────────────┐   ┌──────────────────────────────┐   ┌─────────┐  │
│  │ REPRODUCTION│──▶│      DIAGNOSIS SUBGRAPH      │──▶│  REPAIR │  │
│  │  SUBGRAPH   │   │  ┌──────┐ ┌────────┐ ┌──────┐│   │ SUBGRAPH│  │
│  └──────┬──────┘   │  │ DOM  │ │NETWORK │ │ CODE ││   └────┬────┘  │
│         │          │  │agent │ │ agent  │ │ agent││        │       │
│         │          │  └──┬───┘ └───┬────┘ └──┬───┘│        │       │
│         │          │     └─────────┴──────────┘   │        │       │
│         │          │           [synthesize]        │        │       │
│         │          └──────────────┬───────────────┘        │       │
│         │                         │                         │       │
│    confidence                 confidence                confidence    │
│      gate                       gate                     gate       │
│         │                         │                         │       │
│           ┌──────▼──────────────────────────▼──────┐        │
│           │      HUMAN INTERRUPT NODE               │        │
│           │  (LangGraph interrupt() + resume())     │        │
│           └─────────────────────────────────────────┘        │
└──────────────────────────┬──────────────────────────────────┘
                           │
                           │  (every node, edge, LLM call, tool call)
                           │  traced to LangSmith
                           ▼
              ┌────────────────────────┐
              │    INTEGRATION LAYER   │
              │  PR │ Dashboard │ Slack │
              └────────────────────────┘
```

---

## Stage 0 — Signal Capture (Production)

The SDK runs inside the production application. It is the only component that touches production, and it is read-only — it observes and transmits; it never modifies anything.

### What it captures

The SDK maintains a rolling ring buffer of recent events. It does not stream continuously. On failure detection, it flushes the buffer as a **Failure Envelope** — a single structured payload containing everything that happened in the window leading up to the failure.

The buffer captures:

- **DOM state**: Initial full-page snapshot (DOM tree + computed styles), followed by incremental mutations tracked via MutationObserver. Two snapshots are preserved at all times — state at session start, and state at the moment of failure.
- **Interaction sequence**: Every user action with millisecond timestamps — clicks, inputs, navigation events, scroll position, focus/blur.
- **Network log**: Every XHR and fetch call — URL, method, request headers and body, response status, response headers and body, timing breakdown (DNS, connection, TTFB, download).
- **Console log**: All console levels with timestamps and stack traces.
- **JS errors**: window.onerror, unhandledrejection, and any framework-level error boundaries (React, Vue, etc.).
- **Session metadata**: Session ID, anonymous user ID, browser and version, OS, viewport dimensions, device pixel ratio, app version, deployment hash.

### Failure detection

The SDK defines failure as any of:
- Uncaught JavaScript exception
- Unhandled promise rejection
- Network response with 5xx status
- Explicit `ShipHappens.capture()` call from the application (for silent failures — validation errors, empty state bugs, etc.)

### Privacy-first design

PII scrubbing happens in the browser before any data leaves the user's machine. This is non-negotiable. The scrubber:
- Masks all form inputs by default; specific fields opt out explicitly
- Applies regex rules to JSON request/response bodies (card numbers, tokens, SSNs)
- Strips cookies and auth headers from network logs
- Allows server-side additional scrubbing at ingestion

### Performance constraints

The SDK must not affect application performance or reliability. It uses `requestIdleCallback` for buffer processing, `navigator.sendBeacon` for reliable transmission on page unload, and compresses the payload (gzip, ~85% reduction). The target is under 10KB gzipped.

---

## Stage 1 — Ingestion

### Failure Envelope schema

```
FailureEnvelope {
  id:                string          // unique ID for this failure instance
  sessionId:         string          // anonymized session identifier
  timestamp:         ISO 8601        // when failure occurred
  appVersion:        string          // deployed app version
  deploymentHash:    string          // exact commit
  browser:           { name, version, engine }
  viewport:          { width, height, devicePixelRatio }
  url:               string          // page URL at time of failure

  domSnapshot: {
    initial:         SerializedDOM   // full DOM at session start
    atFailure:       SerializedDOM   // full DOM at moment of failure
  }

  interactionSequence: [
    { type, target, value, timestamp, boundingRect }
  ]

  networkLog: [
    { url, method, requestHeaders, requestBody,
      status, responseHeaders, responseBody,
      timing: { dns, connect, ttfb, download } }
  ]

  consoleLog: [
    { level, message, stackTrace, timestamp }
  ]

  error: {
    message:         string
    stackTrace:      string          // minified
    sourceMapsRef:   string          // URL to source map bundle
  }
}
```

### Processing pipeline

Failure envelopes arrive at an edge function (low latency, geographically close to users). The pipeline:

1. **Schema validation** — reject malformed envelopes immediately
2. **Server-side PII sweep** — second pass scrubbing as defense-in-depth
3. **Deduplication** — hash of `(error message + top stack frame + page URL)`, checked against a 24-hour dedup window; duplicate envelopes increment a count on the canonical record rather than creating a new workflow
4. **Prioritization scoring** — combination of: unique users affected, failure frequency, page/feature classification (checkout pages score higher than settings pages)
5. **Storage** — raw envelope persisted to object store; metadata written to database
6. **Queue** — priority-scored job emitted to the workflow engine

---

## Stage 2 — Orchestration (LangGraph Supervisor Graph)

Each failure envelope becomes a single durable LangGraph workflow instance. The supervisor graph is the top-level `StateGraph` that owns the full lifecycle of a failure — from envelope receipt through to a verified fix or a human escalation.

### Why LangGraph here

The supervisor is not a simple pipeline. It needs to: compose three complex subgraphs, make routing decisions based on typed state rather than free text, checkpoint after every node execution so a process restart doesn't lose work, and pause execution mid-graph to insert a human decision before resuming. These are exactly the capabilities LangGraph was built for.

### Supervisor state schema

```python
class WorkflowState(TypedDict):
    # Input
    envelope_id:        str
    failure_envelope:   FailureEnvelope

    # Populated by subgraphs in sequence
    test_case:          Optional[TestCase]
    diagnosis:          Optional[DiagnosisDocument]
    fix_proposal:       Optional[FixProposal]

    # Tier 3 memory fast-path
    memory_hit:         Optional[MemoryEntry]     # set by [ingest] if fingerprint matches;
                                                  # supervisor fast-paths to repair_subgraph
                                                  # with historical diff as starting point

    # Control
    stage:              Literal["reproducing", "diagnosing", "repairing", "resolved", "escalated"]
    confidence:         float
    escalation_reason:  Optional[str]
    human_feedback:     Optional[HumanFeedback]   # populated after interrupt/resume
```

### Graph structure

```
START
  │
  ▼
[ingest]──────────────────────────────────────────────────────────┐
  │    load FailureEnvelope; query Tier 3 memory by fingerprint     │
  │    if exact match found: set memory_hit, fast-path to Repair    │
  │                                                                  │
  ├──(memory_hit)──────────────────────────────────────────────────▶│
  │                                                                  │
  ▼                                                                  │
[reproduce_subgraph]                                                 │
  │                                                                  │
  ├──(confidence < threshold)──▶ [escalate] ──▶ END                 │
  │                                                                  │
  ▼                                                                  │
[diagnose_subgraph]                                                  │
  │                                                                  │
  ├──(confidence < threshold)──▶ [escalate] ──▶ END                 │
  │                                                                  │
  ▼                               ┌───────────────────────────────┘
[repair_subgraph] ◀───────────────┘  (fast-path from memory_hit
  │                                   injects historical diff as
  ├──(confidence < threshold)──▶ [escalate] ──▶ END     starting point)
  │
  ▼
[integrate]       → write MemoryEntry to Tier 3 store (only on verified resolution)
  │                 promote TestCase to the permanent test suite (committed as a
  │                 regression test — this failure can never silently recur)
  │                 write to LangSmith dataset
  │                 create PR or trigger auto-merge
  │                 send notifications
  ▼
END

[escalate]: interrupt() ← human reviews context ────────────────────┘
            resume() with human_feedback → routes back into
            the graph at the stage where it paused
```

### Confidence gating

Every subgraph returns a `confidence` float on its output state. The supervisor's conditional edge function reads this score and routes either forward to the next subgraph, or to the `[escalate]` node.

The `[escalate]` node uses LangGraph's `interrupt()` primitive — it halts graph execution, serializes the full `WorkflowState` to the checkpointer, and surfaces the complete context package to the engineer. When the human provides feedback via the dashboard, the supervisor calls `resume()` with a `HumanFeedback` payload, and execution continues from the exact node that was interrupted. Nothing is replayed; nothing is lost.

This is the most important escalation design principle: **escalate with everything, not with nothing.** The engineer picks up exactly where the system stopped.

### Checkpointing

LangGraph's built-in checkpointer (backed by Postgres) writes state after every node execution. A process crash or container restart does not lose workflow progress — the graph resumes from the last completed node.

### Workflow states

```
QUEUED → REPRODUCING → DIAGNOSING → REPAIRING → RESOLVED
               ↘            ↘           ↘
            ESCALATED (human interrupt — resumes on feedback)
```

---

## Stage 3 — Reproduction Engine (LangGraph Subgraph)

The Reproduction Engine is a self-contained LangGraph `StateGraph` that the supervisor invokes as a subgraph. Its job: take a Failure Envelope and make the same failure occur deterministically in an isolated sandbox. No test ever runs against the production system.

### Why LangGraph here

Reproduction is not a linear script. It has conditional retry loops (three fidelity levels, each triggered only if the previous level failed), a parallel fan-out step (adjacent surface exploration), and its own escalation path. These conditional branches and loops map directly onto LangGraph nodes and conditional edges — this is what the framework is designed for.

### Subgraph state schema

```python
class ReproductionState(TypedDict):
    envelope:           FailureEnvelope
    sandbox_id:         str
    fidelity_level:     int           # 1 (exact) | 2 (relaxed timing) | 3 (pattern match)
    attempt_count:      int
    failure_reproduced: bool
    test_case:          Optional[TestCase]
    adjacent_cases:     List[TestCase]
    confidence:         float
    messages:           List[BaseMessage]   # tool call history (ReAct loop)
```

### Graph structure

```
START
  │
  ▼
[initialize_sandbox]    → spin up Docker + headless Chromium at captured browser version
  │
  ▼
[inject_network_mocks]  → load networkLog from envelope into Playwright route() intercepts
  │
  ▼
[replay_interactions]   → execute interactionSequence at scaled timestamps
  │
  ▼
[check_failure]         → assert that the captured error condition occurred
  │
  ├──(reproduced = true)──────────────────────────────────────────┐
  │                                                                │
  ├──(reproduced = false, level < 3)──▶ [adjust_fidelity]        │
  │                                          │                    │
  │                                          ▼                    │
  │                                    [replay_interactions] ◀────┘
  │                                                          (loop)
  ├──(reproduced = false, level = 3, attempts exhausted)
  │         │
  │         ▼
  │    [escalate] ──▶ returns to supervisor with confidence = 0.0
  │
  ▼ (reproduced = true)
[explore_adjacent]      → Send() fan-out: parallel variations (inputs, viewports, timing)
  │                       each variation runs [replay_interactions] + [check_failure]
  │                       results collected as adjacent_cases[]
  ▼
END  → returns ReproductionState to supervisor
```

### The ReAct loop inside `[check_failure]`

`[check_failure]` is itself a ReAct agent node. It calls the `run_playwright_test` tool, reads the result, and decides whether the failure matched the expected condition. If the test threw the wrong error (e.g., a timeout rather than the expected JS exception), it updates `messages` with an observation and loops once more with a modified assertion — before deciding whether to report success or drop to the next fidelity level. This gives the node judgment rather than rigid pass/fail logic.

### Fidelity levels

| Level | Network responses | Timing | Body matching |
|-------|------------------|--------|---------------|
| 1 — Exact | Recorded verbatim | Recorded delays | Hash-exact |
| 2 — Relaxed timing | Recorded verbatim | Compressed (20ms flat) | Hash-exact |
| 3 — Pattern match | Recorded verbatim | Compressed | Structure-matched (dynamic fields ignored) |
| Escalate | — | — | — |

### Adjacent surface exploration with `Send()`

After a successful reproduction, LangGraph's `Send()` API dispatches N parallel branches of `[replay_interactions]` + `[check_failure]`, each with a modified parameter set — different input values, viewport sizes, and interaction timings. These run concurrently, and their results are aggregated back into `adjacent_cases[]` using LangGraph's reducer pattern. This is the architectural move that lets the system find failures no real user has hit yet.

### Environment

A fresh Docker container is spun up per reproduction attempt, pre-loaded with headless Chromium at the version matching the captured browser. Same viewport, same device pixel ratio, same base URL. The sandbox is fully network-isolated — all HTTP goes through the Playwright mock layer. Unmatched requests are blocked by default. The container is destroyed after the subgraph returns.

### Output — TestCase

```python
@dataclass
class TestCase:
    id:                 str
    envelope_ref:       str
    playwright_script:  str          # executable test file
    network_fixtures:   List[NetworkFixture]
    failure_assertion:  str
    reproduced:         bool
    confidence:         float        # 0.0–1.0
    screenshot:         str          # base64 at moment of failure
    playwright_trace:   str          # path to trace file
    adjacent_cases:     List[TestCase]
```

---

## Stage 4 — Diagnosis Engine (LangGraph Multi-Agent Subgraph)

The Diagnosis Engine is the most structurally complex part of the system. It is a LangGraph `StateGraph` that dispatches three specialist agents in parallel — each investigating a different signal surface independently — then reconciles their findings through a synthesis agent before producing a structured `DiagnosisDocument`. No single agent sees the full picture; the root cause emerges from the reconciliation.

### Why parallel agents here, not a single ReAct loop

A single well-prompted ReAct agent with access to all three tools would reach the same `DiagnosisDocument`. This is worth stating honestly upfront. The parallel multi-agent design is a deliberate architectural choice, not a strict functional requirement. Here is the reasoning for it:

**Speed.** If each specialist takes ~10 seconds of tool calls and LLM reasoning, a sequential agent takes ~30 seconds; three parallel specialists take ~10. Diagnosis is on the critical path of the loop — every failure waits for it. At the scale this system operates (every production failure, continuously), that 3x reduction in diagnosis latency compounds directly into loop throughput. This is the most concrete and least debatable reason.

**Context isolation.** Each specialist receives only the signal slice relevant to its investigation — the DOM agent never sees network logs; the code agent never sees DOM state. This does two things: it keeps each agent's context window smaller and cheaper, and it prevents cross-signal contamination where seeing a network failure first causes the DOM analysis to be framed as a consequence rather than investigated independently. A single agent sees everything at once and has no mechanism to enforce this separation.

**Model routing.** Parallel specialists make it possible to route each agent to the model best suited for its task — a smaller, cheaper model for DOM structural diffing, a more capable reasoning model for code path analysis. A single agent is committed to one model for all three signal surfaces regardless of the complexity mismatch.

**Anchoring prevention.** A sequential agent that analyzes signals in order anchors on the first one it sees. If it processes the DOM diff first and identifies a UI state anomaly, it will interpret the subsequent network analysis through that lens. This is real but partially mitigable with careful prompting — it is the weakest of the four reasons and not sufficient on its own.

The multi-agent design adds coordination complexity (the reducer pattern, the synthesis step, separate LangSmith traces per specialist). For an MVP, a single ReAct agent is the right starting point — the architecture converges to the same output and the parallel structure can be introduced once the loop is validated and latency becomes a measurable constraint.

This is the only stage in the system where this pattern is justified. The other subgraphs (Reproduction, Repair) have hard sequential dependencies at every step and gain nothing from parallelization.

### Subgraph state schema

```python
class DiagnosisState(TypedDict):
    # Inputs
    test_case:              TestCase
    envelope:               FailureEnvelope

    # Populated in parallel by three specialist agents
    dom_findings:           Optional[DOMFindings]
    network_findings:       Optional[NetworkFindings]
    code_findings:          Optional[CodeFindings]

    # Populated by synthesis agent
    synthesis:              Optional[SynthesisResult]
    hypothesis_attempts:    int
    validation_results:     List[ValidationResult]

    # Final output
    diagnosis:              Optional[DiagnosisDocument]
    confidence:             float
```

### The three specialist agents

Each specialist is its own LangGraph `StateGraph` invoked as a nested subgraph via `Send()`. They share no state during execution. Each receives only the slice of the failure envelope relevant to its signal surface and returns a typed findings object.

**DOM Agent**
- Tools: `diff_dom_snapshots(initial, at_failure)`, `classify_dom_change(diff)`
- Investigates: what structural and visual changes occurred between session start and failure; which elements appeared, disappeared, or changed state; whether any changes are anomalous relative to the interaction sequence
- Returns: `DOMFindings { changed_elements, anomalous_changes, last_stable_state, confidence }`

**Network Agent**
- Tools: `analyze_network_waterfall(network_log)`, `parse_response_body(response)`, `classify_failure_type(status, body)`
- Investigates: which request failed and when; the response body of the failing request; whether the failure was a root cause or a downstream symptom of an earlier request; timing relationships between requests
- Returns: `NetworkFindings { failing_request, failure_type, response_body, causal_chain, confidence }`

**Code Agent**
- Tools: `analyze_stack_trace(trace, source_maps_ref)`, `fetch_source_file(path, line_range, deployment_hash)`, `trace_call_graph(function, depth)`
- Investigates: the source-mapped stack frames; the code path that led to the error; the specific condition or assumption in the code that broke; direct dependencies of the affected component
- Returns: `CodeFindings { affected_file, affected_function, failing_condition, code_snippet, dependency_chain, confidence }`

### Graph structure

```
START
  │
  ▼
[prepare_contexts]     → slice the FailureEnvelope into three separate input contexts
  │                      (DOM context, network context, code context)
  │
  ├── Send() ──▶ [dom_agent_subgraph]      → DOMFindings
  ├── Send() ──▶ [network_agent_subgraph]  → NetworkFindings
  └── Send() ──▶ [code_agent_subgraph]     → CodeFindings
                         │
                         │  (LangGraph join: waits for all three, reducer merges findings
                         │   into DiagnosisState before next node fires)
                         ▼
               [synthesize]
               LLM call: given DOMFindings + NetworkFindings + CodeFindings,
               identify agreements, surface conflicts, resolve causality direction,
               and produce a single coherent root cause hypothesis
                         │
                         ▼
               [validate_hypothesis]   → tool: run_test_variation() × 2–3 variations
                         │
                         ├──(confirms hypothesis, confidence ≥ threshold)
                         │        │
                         │        ▼
                         │  [produce_diagnosis] ──▶ END
                         │
                         ├──(disconfirms, attempts < max)
                         │        │
                         │        ▼
                         │  [refine]    → LLM call: given which variation failed and why,
                         │               revise the synthesis — not the individual findings
                         │               (the findings are fixed; the reconciliation is revised)
                         │        │
                         │        └──▶ [validate_hypothesis]  (loop)
                         │
                         └──(attempts exhausted, confidence < threshold) ──▶ [escalate]
```

### How the reducer works

LangGraph's `Send()` dispatches each specialist subgraph as an independent branch. The state fields `dom_findings`, `network_findings`, and `code_findings` each have a reducer function that accepts the specialist's return value and writes it into the shared `DiagnosisState`. The `[synthesize]` node only fires once all three reducers have written — LangGraph handles the join automatically without any explicit synchronization logic.

This is the architectural reason to use `Send()` here rather than sequential tool calls: LangGraph manages the fan-out and join, the agents run in true parallel, and the state contract between specialists and the synthesizer is enforced by the reducer type signatures.

### What the synthesis step actually does

`[synthesize]` receives all three findings simultaneously. Its prompt instructs it to:

1. **Identify agreements** — where do all three agents point at the same component or event? That intersection is high-confidence.
2. **Surface conflicts** — if the DOM agent says rendering anomaly and the network agent says API contract failure, what does the timeline say? Timestamps in both findings resolve causality direction.
3. **Build the evidence chain** — trace from the user's first action in the interaction sequence, through the network event, to the code execution path that terminated in the error. This chain is the output, not just the conclusion.
4. **Produce a hypothesis** — a single, falsifiable statement: "The form submit handler calls `processOrder()` with `user.address` which is `undefined` when the user skips the address step, because the address step completion is not validated before enabling the submit button."

The hypothesis is *testable*. That is what makes `[validate_hypothesis]` meaningful — it runs a variation with the address step skipped, and confirms whether that exact condition triggers the same error.

### Why revisions target synthesis, not individual findings

When `[validate_hypothesis]` disconfirms the hypothesis, `[refine]` does not re-run the specialist agents. Their findings are observations, not interpretations — the DOM changed in a specific way, a specific network call failed, a specific stack frame is the top of the trace. Those facts don't change. What gets revised is the *reconciliation*: the synthesis agent reconsiders how the three findings connect, given the evidence from the failed validation run.

This is the important structural distinction. Re-running specialists would be expensive and redundant. Revising the synthesis with new validation evidence is cheap and targeted.

### Output — DiagnosisDocument

```python
@dataclass
class DiagnosisDocument:
    id:                  str
    test_case_ref:       str

    affected_component:  AffectedComponent   # filePath, functionName, lineNumber, codeSnippet
    failure_condition:   str                 # human-readable, precise

    root_cause: RootCause
        # classification: NULL_REFERENCE | API_CONTRACT_MISMATCH |
        #                 RACE_CONDITION | MISSING_ERROR_HANDLER |
        #                 STATE_CORRUPTION | NETWORK_DEPENDENCY_FAILURE | ...
        # explanation:    str
        # confidence:     float
        # evidence_chain: List[Evidence]     # { signal, observation } — traceable
        #                                    # from user action to terminal error
        # specialist_findings: {             # preserved for human review on escalation
        #     dom:      DOMFindings,
        #     network:  NetworkFindings,
        #     code:     CodeFindings
        # }

    adjacent_risks:      List[AdjacentRisk]  # { description, test_case, severity }
    repair_constraints:  List[str]           # what must not change
```

---

## Stage 5 — Repair Engine (LangGraph Subgraph)

The Repair Engine is a LangGraph `StateGraph` that constructs a self-contained Repair Brief from the `DiagnosisDocument`, passes it to a coding agent for fix generation, applies the resulting diff to an ephemeral codebase copy, and verifies it against the reproduction harness. The verification is a closed loop inside the graph — the agent retries with updated context if the test fails.

### Why LangGraph here

The repair-verify loop has exactly the structure LangGraph is built for: generate → test → conditionally retry with feedback. Each retry gives the coding agent the previous diff, the test failure output, and the trace — so it reasons over accumulated failure context, not a blank slate. The bounded retry loop with conditional exit maps directly to LangGraph conditional edges.

### Subgraph state schema

```python
class RepairState(TypedDict):
    diagnosis:              DiagnosisDocument
    source_files:           Dict[str, str]      # filepath → content at deployment hash
    repair_brief:           str                 # assembled context for the coding agent
    memory_context:         Optional[List[MemoryEntry]]  # top-K similar fix patterns from
                                                          # Tier 3, injected by [construct_brief]
    current_diff:           Optional[List[DiffHunk]]
    repair_attempts:        int
    verification_results:   Optional[VerificationResult]
    fix_proposal:           Optional[FixProposal]
    messages:               List[BaseMessage]   # repair attempt history
    confidence:             float
```

### Graph structure

```
START
  │
  ▼
[construct_brief]         → query Tier 3 memory: top-K similar fix patterns by root cause
  │                          class + component; assemble repair_brief from DiagnosisDocument
  │                          + source files + memory_context (historical precedents)
  ▼
[generate_fix]            → LLM call (coding agent): given brief + messages history,
  │                          produce a structured diff
  ▼
[apply_diff]              → tool: apply diff to ephemeral codebase copy (Docker)
  │
  ▼
[run_reproduction_test]   → tool: run the Playwright TestCase against patched code
  │
  ├──(PASS)───────────────────────────────────────────────────────────────┐
  │                                                                        │
  ├──(FAIL, attempts < N)                                                  │
  │         │                                                              │
  │         ▼                                                              │
  │  [analyze_test_failure]  → append failure output + trace to messages  │
  │         │                  LLM call: what went wrong with the fix?     │
  │         └──────────────────▶ [generate_fix]   (loop, max N=3)         │
  │                                                                        │
  ├──(FAIL, attempts = N) ──▶ [escalate] ──▶ END                          │
  │                                                                        │
  │                          ┌─────────────────────────────────────────────┘
  │                          ▼
  │                   [run_adjacent_tests]  → tool: run adjacent_cases[] from TestCase
  │                          │
  │                          ▼
  │                   [run_regression_tests] → tool: run existing test suite scoped to
  │                          │                 affected component + changed file paths
  │                          │
  │                          ├──(all pass) ──▶ [produce_fix_proposal] ──▶ END
  │                          │
  │                          └──(any fail) ──▶ flag in fix_proposal, surface for review
  │
  └── (auto-merge gate checked in [produce_fix_proposal])
```

### `[analyze_test_failure]` — the feedback loop node

When a repair attempt fails verification, `[analyze_test_failure]` does not simply re-run the same prompt. It:
1. Runs the failing test with `--trace` to capture the Playwright trace
2. Appends the structured failure output (which assertion failed, what the DOM looked like at failure, which network call was involved) to `messages`
3. Makes a targeted LLM call: "Given the previous diff and this test failure, what was wrong with the fix?" — producing an observation
4. Appends the observation to `messages`

The next call to `[generate_fix]` receives the full `messages` history: original brief, first diff, test failure, analysis, and the observation. This is the mechanism that makes the retry loop smarter rather than random.

### Output — FixProposal

```python
@dataclass
class FixProposal:
    id:                   str
    diagnosis_ref:        str

    diff:                 List[DiffHunk]   # { filePath, startLine, endLine, before, after, explanation }

    verification_status:  VerificationStatus
        # reproduction_test: PASS | FAIL
        # adjacent_tests:    List[{ testId, status }]
        # regression_tests:  List[{ scope, passed, failed }]

    confidence:           float
    auto_merge_eligible:  bool   # confidence ≥ threshold AND path not critical
                                 # AND no adjacent test failures
```

### Auto-merge eligibility

Fixes are flagged eligible for auto-merge based on:
- Verification confidence above a high threshold (configurable, default 0.95)
- The affected paths are not classified as critical (auth, payments, data mutations)
- No adjacent test failures

Eligible fixes ship directly as a merge to the main branch. Ineligible fixes surface as pull requests for human review, with the full `DiagnosisDocument`, reproduction trace, and verification results attached.

---

## Agent Memory Architecture

The system uses three tiers of memory. Two are already implicit in the design; the third is the one that makes the system improve over time.

### Tier 1 — Working memory (in-context, per run)

The `messages` field in `DiagnosisState` and `RepairState`. The accumulated tool call history within a single workflow run — each agent reads what it and previous nodes produced in the same execution. Cleared when the run ends. Already in the design; nothing additional required.

### Tier 2 — Episodic memory (run-scoped, durable)

LangGraph's checkpointed `WorkflowState` persisted to Postgres. Survives process restarts; enables `interrupt()`/`resume()` for human escalation. Scoped to a single workflow instance and retired when the run resolves. Already in the design; nothing additional required.

### Tier 3 — Semantic long-term memory (cross-run, persistent)

This is the tier that needs explicit design. Without it, the system treats every failure as novel — even a `NULL_REFERENCE` in the checkout form it has diagnosed and fixed seventeen times. Semantic memory gives each agent access to relevant historical resolutions, making the loop progressively faster and more accurate as volume accumulates.

**What it stores.** After each workflow resolves successfully, the following are written to the memory store:

```python
MemoryEntry {
    error_fingerprint:    str              # hash(error_message + top_stack_frame + page_url)
    root_cause_class:     str              # from DiagnosisDocument.root_cause.classification
    affected_component:   str             # filePath + functionName
    diagnosis_summary:    str             # embedding-indexed for similarity search
    fix_pattern:          str             # embedding-indexed: what kind of fix worked
    fix_diff:             List[DiffHunk]  # the actual verified diff
    repair_attempts:      int             # how many tries it took
    human_accepted:       bool            # whether a human approved or auto-merged
    fidelity_level_used:  int             # which reproduction fidelity level succeeded
}
```

**Where each agent reads from it.**

| Agent | Query | What it uses the result for |
|-------|-------|-----------------------------|
| Supervisor (`[ingest]`) | Exact `error_fingerprint` match | Fast-path: if a verified fix exists for this exact fingerprint, skip directly to Repair with the historical fix as the starting diff |
| Reproduction Engine (`[initialize_sandbox]`) | `error_fingerprint` | Skip straight to the fidelity level that worked historically — avoid guaranteed-to-fail attempts |
| Diagnosis synthesis (`[synthesize]`) | Top-K similar `diagnosis_summary` by embedding distance | Inject as few-shot examples: "here is how similar failures were diagnosed" — grounds synthesis in what actually worked |
| Repair Engine (`[construct_brief]`) | Top-K similar `fix_pattern` by root cause class + component | Inject concrete historical repair patterns into the brief so the coding agent has precedent, not just problem description |

**Implementation.** A vector store (pgvector on the same Postgres instance) handles the embedding-based similarity queries. The exact fingerprint lookup is a standard indexed query. Writes happen in the supervisor's `[integrate]` node after a fix is verified, so the memory store only contains entries with confirmed resolution quality.

**Why this is the only tier that needs explicit design.** Tiers 1 and 2 are structural properties of LangGraph's state and checkpointing — they exist without effort. Tier 3 requires a deliberate write path, a query interface at specific agent nodes, and a quality gate (only write on verified resolution). Without it the system is stateless across runs. With it, the system's accuracy and speed on repeat failure patterns improves monotonically with volume.

**What is deferred.** Tier 4 — procedural memory (learned routing heuristics, model-per-classification tuning) — is valid but premature. It requires enough resolved failures to avoid overfitting and belongs in a later iteration.

---

## Observability — LangSmith

LangSmith is the observability and evaluation layer for the entire agent system. Every LangGraph graph — the supervisor and all three subgraphs — is instrumented with LangSmith tracing automatically via the LangChain callback system. No additional instrumentation code is required; the SDK wraps every node execution, every LLM call, and every tool invocation.

### What LangSmith captures

**Traces.** Every workflow instance produces a hierarchical trace in LangSmith: the supervisor graph at the top level, with each subgraph as a nested span, each node as a child span, each LLM call and tool invocation as leaf spans. The trace shows exactly what happened, in what order, how long each step took, and what inputs and outputs were at every node. A failure in the Diagnosis subgraph at 2am is fully reconstructible from the trace alone, with no log archaeology.

**Latency breakdown.** Node-level timing is tracked across all three subgraphs. LangSmith surfaces P50/P95/P99 latency per node, which allows identifying where the loop is slow — whether it's the sandbox spin-up time in Reproduction, the source-map resolution in Diagnosis, or the diff application in Repair.

**Token usage and cost.** Every LLM call records model, token counts (input/output), and cost. The Diagnosis agent and Repair agent are the two heaviest consumers. LangSmith surfaces cost per workflow run and cost trends over time, enabling model selection decisions (e.g., routing simpler repairs to a cheaper model).

**Tool call history.** The `messages` list in DiagnosisState and RepairState — the full ReAct scratchpad — is recorded in LangSmith. This means you can replay the exact reasoning chain the agent used, see which tool calls produced which observations, and understand why the agent chose the hypothesis it did.

### Evaluation pipeline

LangSmith's evaluation framework is used to measure the quality of each agent stage, not just its runtime behavior.

**Diagnosis evaluator.** For each `DiagnosisDocument` produced, LangSmith runs an automated evaluator that checks: (1) is the `affected_component.filePath` a real file in the codebase, (2) does the `evidence_chain` contain at least one entry from each signal type (DOM, network, console), (3) does the `root_cause.classification` match the error type in the original envelope. These are deterministic checks — no LLM needed for the evaluator.

**Repair evaluator.** For each `FixProposal`, LangSmith records whether the reproduction test passed after the fix, how many repair attempts were needed, and whether any adjacent tests failed. These become the primary quality metrics for the Repair subgraph.

**Regression tracking.** LangSmith tracks evaluator scores over time per graph version. If a prompt change to the Diagnosis agent causes a drop in `evidence_chain` completeness, it shows up immediately in the evaluation dashboard.

### Datasets and ground truth

Every failure that goes through the full loop — capture through verified fix — is stored as a LangSmith dataset entry: the `FailureEnvelope` as input, the `DiagnosisDocument` and `FixProposal` as reference outputs. Over time this becomes a ground truth corpus for:
- Regression testing prompt changes against real past failures
- Few-shot examples injected into the Diagnosis agent's context for similar root cause classifications
- Benchmarking new model versions against the current model on the same failures

### Human feedback integration

The Annotation Queue in LangSmith is the mechanism for the human review path. When a fix is surfaced as a PR (rather than auto-merged), the engineer's accept/reject/modify decision is recorded as structured feedback against the trace for that run. LangSmith surfaces this feedback aggregated by:
- Root cause classification (which bug types have low repair acceptance rates)
- Affected path category (auth bugs, UI bugs, API contract bugs)
- Repair agent attempt count (are multi-attempt repairs less reliable)

This feedback drives continuous improvement of the repair brief construction in `[construct_brief]` and the prompt used in `[generate_fix]`.

### LangSmith project structure

| Project | Contents |
|---------|----------|
| `ship-happens/reproduction` | All Reproduction subgraph traces |
| `ship-happens/diagnosis` | All Diagnosis subgraph traces + evaluator runs |
| `ship-happens/repair` | All Repair subgraph traces + verification results |
| `ship-happens/supervisor` | Top-level supervisor traces linking all three |
| `ship-happens/datasets` | Ground truth corpus of resolved failures |
| `ship-happens/evals` | Evaluator definitions and score history |

The supervisor project is the entry point for debugging any specific failure — its trace links to the corresponding subgraph traces via run ID.

---

## Integration Layer

### Developer-facing surfaces

**Dashboard** — real-time view of the failure queue, workflow status per failure, fix proposals awaiting review, historical resolution rate and loop latency.

**Pull Requests** — fixes surfaced as PRs against the main branch. The PR body contains the full Diagnosis Document, a link to the reproduction trace, the test case added to the test suite, and the verification results. A human reviewer sees exactly what the system did and why.

**Notifications** — configurable routing: Slack for escalations (with full context), email digest for daily summary.

### Feedback loop

Every human decision feeds back into the system:
- **Accepted fix** → positive signal on diagnosis and repair quality
- **Rejected fix** → negative signal + rejection reason → used to improve repair brief construction
- **Modified fix** → the human's modification stored as a ground truth example for future similar repairs

---

## Storage Architecture

| Store | Contents | Retention |
|-------|----------|-----------|
| Object store (S3) | Raw failure envelopes, Playwright traces, screenshots | 90 days |
| Relational DB (Postgres) | Failure metadata, workflow state (LangGraph checkpointer), fix proposals | Indefinite |
| Test case store | Generated Playwright scripts + fixtures; promoted to permanent test suite on verified resolution | Indefinite |
| pgvector (same Postgres instance) | Tier 3 semantic memory: repair patterns, root cause classifications, diagnosis embeddings | Indefinite |
| Ephemeral | Docker containers, sandboxed codebases | Destroyed post-run |

---

## Backend Extension Path

The mechanism is identical. The signal surface and reproduction environment change.

### Signal surface

| Frontend | Backend |
|----------|---------|
| DOM snapshots | Distributed trace (OpenTelemetry spans) |
| Console logs | Structured application logs |
| Browser network log | Server-side request/response log |
| JS stack trace | Service stack trace |
| User interaction sequence | API call sequence |

### Reproduction environment

| Frontend | Backend |
|----------|---------|
| Headless Chromium (Docker) | API test harness (Docker) |
| Playwright network mocking | HTTP replay (recorded request/response pairs) |
| DOM state restoration | Database fixture or service mock |
| Browser context | Service environment with mocked dependencies |

### What stays the same

The Ingestion Layer, Orchestration Engine, Diagnosis Engine, and Repair Engine are signal-agnostic. The only difference is the tools available to the Diagnosis Agent — it gains access to trace span analysis and log correlation tools instead of DOM diffing and browser network analysis.

The sequence: validate the loop on frontend. Extend signal surface to backend. Same architecture serves both.

---

## Design Decisions and Tradeoffs

**LangGraph as the orchestration layer, not a general workflow engine.** A generic workflow engine like Temporal handles durability and retries well but has no concept of an LLM, a tool call, or a ReAct loop. LangGraph is purpose-built for stateful agent graphs — its typed `StateGraph`, conditional edges, `interrupt()`/`resume()` for human-in-the-loop, `Send()` for parallel fan-out, and built-in checkpointing are all features this system uses directly and specifically. Using Temporal would require rebuilding those primitives on top of it.

**Three separate subgraphs, not one monolithic graph.** Reproduction, Diagnosis, and Repair are composed as independent `StateGraph` instances called by the supervisor. This means each can be developed, tested, evaluated, and versioned independently. A prompt change to the Diagnosis agent does not touch the Reproduction or Repair graphs. LangSmith traces them in separate projects for the same reason.

**Parallel specialist agents inside Diagnosis, not a single ReAct loop.** Diagnosis is the only stage where parallel agents are genuinely load-bearing, not architectural gold-plating. The three signal surfaces — DOM, network, code — have no sequential dependency during investigation. Running them in parallel via `Send()` cuts diagnosis time by the latency of the slowest of three rather than the sum of all three. More importantly, parallel independence prevents the single-agent anchoring problem: a sequential agent that sees the DOM diff first will frame its network and code analysis through that lens. Specialists produce independent observations; the synthesis agent reconciles them. The root cause emerges from their relationship, not from one agent's linear traversal of all three signals.

**Revisions target synthesis, not individual findings.** When hypothesis validation fails, `[refine]` does not re-run the specialist agents. Their findings are observations — facts about what the signals contained. What gets revised is the reconciliation: how those facts connect. This keeps the refinement loop cheap and targeted.

**LangSmith evaluation over manual QA of agent outputs.** Agent outputs — DiagnosisDocuments, FixProposals — cannot be QA'd manually at scale. LangSmith evaluators check structural correctness deterministically, and the human feedback loop surfaces qualitative signal (accept/reject) that is aggregated into evaluator score trends. This is how the system improves without manual review of every run.

**Ring buffer, not continuous stream.** The SDK does not stream events in real time. It buffers and transmits only on failure. This keeps SDK overhead negligible and avoids transmitting the vast majority of sessions where nothing goes wrong.

**Structured outputs at every stage.** Every inter-stage handoff is a typed Python dataclass, not free text. This is the architectural property that makes the loop automatable. Free text between stages would require another agent just to parse what the previous agent said — and would break LangGraph's typed state passing.

**`messages` accumulation over prompt reconstruction.** The Diagnosis and Repair agents carry their full tool call history in the `messages` field of their state. Each retry loop appends to this history rather than reconstructing context from scratch. The result is that the agent reasons over a progressively richer evidence base, not the same context repeated N times.

**Confidence gating over silent failure.** The system never silently fails. If it cannot reproduce, or cannot diagnose with sufficient confidence, it escalates immediately with the full context package via LangGraph's `interrupt()`. A confident wrong answer is worse than an honest escalation.

**Immutable failure envelopes.** Once stored, a failure envelope is never modified. All downstream artifacts — test cases, diagnoses, fixes — are linked to the envelope by reference. This makes every decision in the system auditable and reversible.

**Ephemeral sandboxes.** Every reproduction, diagnosis, and repair run executes in a container that is destroyed afterward. There is no shared state between runs. This eliminates an entire class of flaky test failures caused by leftover environment state.

**Source map requirement.** Diagnosis quality degrades significantly without source maps. Source maps should be uploaded to a private store at deploy time and made available to the diagnosis agent by deployment hash. This is a first-class infrastructure requirement, not an optional enhancement.
