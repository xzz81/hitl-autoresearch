---
name: hitl-autoresearch
description: Run a rigorous human-in-the-loop autonomous research sprint until one uninterrupted, evidenced 12-hour streak is certified. Uses a human-approved charter, hashed-evidence heartbeats, optional external work-witness receipts, verified literature snapshots, Ask Claude receipts, evaluator receipts, and Codex Goal continuity. Use when the user asks to initialize, execute, resume, prove, or review sustained autoresearch. Do not use for a one-off experiment or discussion-only task.
license: MIT
---

# HITL Autoresearch

Treat the long-lived campaign and the current Codex Goal as different objects:

- Project documents are the durable research truth.
- One Codex Goal completes one uninterrupted 12-hour autonomy streak. A heartbeat gap beyond the approved cap resets the streak to zero.
- Human review occurs between Goals.

Read `references/goal-integration.md` before operating a Goal, `references/evaluator-contract.md` before accepting experiment metrics, and `references/record-schemas.md` before writing protocol, result, evaluator receipt, claim, autonomous decision, or Claude consultation receipt records. External evaluator, continuity, and human-authorization modes require the human-approved SHA-256 of a direct verifier executable; never place an interpreter or generic no-op command in that slot. Verifiers must return the exact-byte SHA-256 digest object defined in the evaluator contract; a zero exit code alone is never sufficient.

## Locate The Control Plane

Set `SKILL_DIR` to the directory containing this file. Invoke:

```bash
python3 "$SKILL_DIR/scripts/researchctl.py" <command> --project <repo-root>
```

Never assume the current directory is the intended repository. Establish the exact root and read its nearest `AGENTS.md` before initialization or execution.

## Initialize

Initialize only when the user asks to set up autoresearch in the repository:

```bash
python3 "$SKILL_DIR/scripts/researchctl.py" init --project <repo-root>
```

Then help draft `research/brief.md`, `research/research-charter.json`, and `research/eval-contract.json`. Do not launch experiments while the charter is `draft`.

The human owns these charter fields:

- `mission`, `research_question`, and `direction`;
- primary, guard, and reporting metrics;
- thresholds and success/stop rules;
- data splits, evaluator, and confirmatory protocol;
- budget, the uninterrupted 12-hour/heartbeat policy, continuity proof mode, the exact Ask Claude adapter path and SHA-256 pin, forbidden actions, and conclusion.

You may propose a patch to these fields. Apply it only after explicit human approval. Record approval with `charter approve`; never infer approval from silence.

## Goal Integration

At every Goal turn:

1. Use `get_goal` when available.
2. Do not call `create_goal` unless the user explicitly asks to create a Goal.
3. Run `validate --strict` and `status --json`.
4. Read the approved charter, eval contract, their immutable approval snapshots, brief, findings, latest finalized review, decisions, and live repository evidence. Resolve `ask_claude_adapter_path` exactly as approved and verify its current SHA-256 against `ask_claude_adapter_sha256`; the path may be outside the repository.
5. Confirm the active Goal is bounded to one uninterrupted 12-hour sprint and its scheduled review.

Do not map research GPU/time budget to Codex `token_budget`. Set a goal token budget only when the user explicitly requests one.

Do not complete the Goal at a routine metric, run-count, GPU, failure, or direction checkpoint. Resolve those checkpoints autonomously and continue the same Goal. Generate and finalize one review packet only after one streak reaches 43,200 seconds and a continuity certificate exists. A reset keeps the same Goal active and starts a fresh streak; disconnected intervals never combine.

## Start Or Resume A Sprint

Start only when status reports `ready_for_sprint`:

```bash
python3 "$SKILL_DIR/scripts/researchctl.py" sprint start --project <repo-root> --lane exploratory --goal-id <goal-id>
```

Pass the active Goal identifier when the Goal API exposes one; otherwise omit `--goal-id`. Use `--lane confirmatory` only after a human `confirm` decision. On resume, inspect live processes, generated configs, logs, artifacts, and the ledger before changing state.

## Maintain The Uninterrupted Streak

While concrete autonomous work is active, record an evidenced heartbeat at least every 10 minutes:

```bash
python3 "$SKILL_DIR/scripts/researchctl.py" activity heartbeat \
  --project <repo-root> \
  --goal-id <goal-id> \
  --kind <research|literature|experiment|analysis|monitoring> \
  --note "<concrete ongoing work, at least one full sentence>" \
  --evidence <live-log-or-artifact-path>
```

The approved charter configures `activity_heartbeat_max_gap_minutes` with a maximum of 15 minutes. Consecutive valid heartbeats no more than that far apart extend the current streak. A larger gap ends it completely; the next heartbeat anchors a fresh streak at zero. Use a 10-minute cadence to leave scheduling tolerance.

When the sprint was started with a Goal ID, repeat that exact `--goal-id` on every heartbeat; omit it only for an explicitly unbound sprint. Every `--evidence` value must name an existing project-local file. The control plane records its current size and prefix SHA-256: append-only logs may grow, but changing or truncating an already witnessed prefix invalidates the chain. Heartbeat only work checkable against a live log, source snapshot, config, result, analysis artifact, or bounded monitor output. Re-check `continuous_streak_hours`, `continuity_break_count`, and `hours_until_human_review` after each heartbeat.

`local-tamper-evident` mode produces an unauthenticated audit certificate. In `external-authenticated` mode, sprint start and every heartbeat automatically call the human-approved attestor and pinned verifier. Only the external receipt's `observed_at` advances the streak. External mode authenticates witness timing and the `work-observed` scope; it does not authenticate Goal/actor identity or establish scientific quality or genuine reasoning.

## Autonomous Inner Loop

Within the approved scope:

1. Refresh literature when needed, preserve immutable source snapshots, and record claim-level evidence bound to each snapshot and hash.
2. Maintain several mechanism-distinct hypotheses rather than one linear idea.
3. Pick the highest-information experiment affordable within the sprint.
4. Before admitting a protocol, include its GPU/wall budget and account for actual spend plus every outstanding protocol reservation. Do not overbook pending work merely because its result is not yet recorded.
5. Write a falsifiable protocol before execution.
6. Change one attributable factor per node unless the protocol explicitly defines a bundled intervention.
7. Reproduce the baseline and run sanity checks before interpreting gains.
8. Execute in the repository's real environment and preserve exact configs, logs, seeds, artifacts, host, and code identity.
9. Accept primary metrics only from evaluator receipts.
10. Record successful, negative, invalid, crashed, OOM, and inconclusive runs. Recording a result reconciles the protocol's reserved budget with actual cost; never delete an outstanding protocol to free budget.
11. Update `research/findings.md` from recorded evidence, not chat memory.
12. Re-check `status --json` after every meaningful result.

Record a protocol before running:

```bash
python3 "$SKILL_DIR/scripts/researchctl.py" protocol record --project <repo-root> --file <protocol.json>
```

Record the result and evaluator receipt after execution:

```bash
python3 "$SKILL_DIR/scripts/researchctl.py" result record --project <repo-root> --file <result.json> --receipt <receipt.json>
```

Never rewrite a recorded protocol or result. Create a child experiment instead.

## Pre-Review Decision

When status reports `autonomy_decision_required`, do not ask the human and do not prepare a review. Instead:

1. Formulate the exact decision question and strongest competing explanations.
2. Search current primary literature or authoritative documentation. Save an immutable, sanitized source snapshot and SHA-256 for every cited verified claim, then record it with `claim record`.
3. Build the Ask Claude prompt in the OS temporary directory using the live project state, verified claims, competing options, Codex's preliminary view, and requested challenge. Never include secrets.
4. Invoke the bundled receipt-producing adapter. Use Fable 5 and max effort unless the user specified another model or effort:

```bash
python3 "$SKILL_DIR/scripts/consult_claude.py" \
  --root <repo-root> \
  --prompt-file <temporary-prompt.md> \
  --output <repo-root>/research/decisions/evidence/<decision-id>-claude-receipt.json \
  --adapter <approved-absolute-adapter-path> \
  --decision-id <decision-id> \
  --context-hash <autonomy_decision_context_hash> \
  --ledger-head-hash <evidence_ledger_head_hash> \
  --result-event-hash <each-autonomy_decision_result_event_hashes-entry> \
  --model claude-fable-5 \
  --effort max
```

Repeat `--result-event-hash` once per `autonomy_decision_result_event_hashes` value reported by `status --json`.

5. Include the decision ID, context hash, evidence-ledger head hash, and every triggering result-event hash verbatim in the prompt. Keep the generated receipt even when the adapter exits nonzero, then delete the temporary prompt. The receipt hashes the prompt and pinned adapter, records the sanitized response or classified failure, and binds all of those values. Record the decision immediately without another ledger mutation, including a heartbeat, in between; otherwise the receipt is stale and must be regenerated. Do not substitute a hand-written transcript or user-authored status/model fields.
6. Verify Claude's project claims against live files and evidence. Claude is not an evaluator and does not own the decision.
7. Write a Codex synthesis that states agreement, disagreement, strongest counterargument, evidence limitations, selected reversible action, and next falsifiable experiment. Set `consultation` to exactly the generated receipt input, for example `{"receipt_path": "research/decisions/evidence/D001-claude-receipt.json"}`.
8. Record the decision, then continue the same sprint:

```bash
python3 "$SKILL_DIR/scripts/researchctl.py" decision record --project <repo-root> --file <decision.json>
```

The decision must cite verified claim IDs backed by immutable source snapshots and match the context and evidence-ledger head hashes reported by `status --json`. A receipt is current only while those bindings remain unchanged and may be consumed exactly once by one decision. The first protocol may use null decision bindings. Every protocol after a decision must set both `decision_id` and `decision_action` to the latest recorded decision and include a projected budget covering GPU and wall time.

If `consult_claude.py` records a classified non-retryable failure such as `error_max_turns`, do not turn it into human review. A fallback decision requires two distinct source IDs with independently verified snapshots, explicit counterargument and uncertainty analysis, `selected_action` equal to only `ablate`, `replicate`, or `debug`, and positive bounded `fallback_max_gpu_hours` and `fallback_max_wall_hours`. It authorizes exactly one child protocol, which must bind that exact decision and action, fit within both fallback caps, and reserve its full projected budget. After that child is recorded, do not create a sibling from the same failed-Claude decision; record its result and obtain a new checkpoint decision for further work. Fallback may not continue/deepen without a concrete probe, broaden scope, scale, enter confirmation, alter budget/evaluator, or conclude.

A missing adapter or mismatch against the approved adapter path/SHA-256 is a frozen-provenance integrity boundary, not a Claude service/model failure. Do not use conservative fallback or silently choose another adapter; stop and require human reapproval of any changed pin.

## Scheduled Review

Routine human review occurs only after one uninterrupted streak reaches at least 43,200 seconds and its certificate is validated. The final qualifying heartbeat normally creates the certificate within the same locked command; a crash between writes is recoverable at `continuity_certificate_ready` with `continuity certify`. Replay the active or latest certified sprint with `continuity verify --json`, or a historical one with `continuity verify --sprint-id <id> --json`. If status reports `settling_after_streak`, launch nothing new and record a completed or terminal failure result for every outstanding protocol. Prepare the packet only at `scheduled_review_required`:

```bash
python3 "$SKILL_DIR/scripts/researchctl.py" review prepare --project <repo-root> --reason <reason>
```

Fill every `AI_FILL` section with:

- supported, refuted, and inconclusive hypotheses;
- strongest interpretation and strongest alternative explanation;
- integrity, leakage, and metric risks;
- positive, negative, invalid, and failed evidence;
- 2-4 bounded next-direction options with cost and expected information gain;
- one recommendation and the exact human decision required.

Inspect the generated audit tables before presenting the review. They include the continuity certificate path/hash and proof mode, streak resets, hashed heartbeat evidence, source snapshot and Claude receipt hashes, outstanding reservations, and unresolved scientific signals; the ledger remains the authoritative backing record.

Then finalize:

```bash
python3 "$SKILL_DIR/scripts/researchctl.py" review finalize --project <repo-root> --review <review-id>
```

An explicit, authorized `human_request` may review earlier. In external human-authorization mode, pass its signed artifact to `review prepare --authorization`; policy-only mode cannot authenticate the requester. Hard integrity, authorization, forbidden-action, or exhausted/projected-budget conditions report `exceptional_boundary`, not scheduled completion. Settle recorded protocols where integrity permits, then prepare an exceptional packet. Routine scientific uncertainty, metric thresholds, guard conflicts, repeated failures, pivots, and scale-up questions use verified source snapshots plus a Claude receipt before the uninterrupted streak completes.

Normal scheduled review is not a blocked Goal. The sprint Goal is complete after the certified 12-hour packet and ledger validate. This does not mean the research campaign succeeded.

## Human Decision

Run `review decide` only after an explicit human decision. Never choose on the human's behalf.

In `policy-only` authorization mode this is an operating rule, not actor authentication. If the eval contract requires external human authorization, obtain the human-signed artifact and pass `--authorization`; never generate or approve that artifact yourself.

Decisions:

- `continue` or `deepen`: next exploratory sprint within the same charter;
- `broaden`: add hypotheses within approved directions;
- `revise-charter`: human edits and re-approves a new charter version;
- `confirm`: next sprint uses the confirmatory lane;
- `conclude`: close only after trusted confirmatory evidence passes all primary and guard gates;
- `stop`: close without claiming success.

## Completion Invariants

- Never optimize through a pending review gate.
- Never add time from opposite sides of a heartbeat gap beyond the cap; reset the streak to zero.
- Treat local certificates as tamper-evident and unauthenticated. External work-observed receipts authenticate witness timing and scope only; Goal/actor identity, serious reasoning, and scientific quality remain unauthenticated.
- Never let more than 10 minutes pass between intended heartbeats while work is active; the configured acceptance cap is 15 minutes.
- Never convert a pre-certificate scientific decision checkpoint into routine human review.
- Never treat Claude as authoritative evidence or let it change the charter.
- Never accept a hand-written consultation summary in place of a receipt from `consult_claude.py`.
- Never accept a receipt whose approved adapter path/hash, decision ID, context hash, or evidence-ledger head binding differs, or one already consumed by another decision.
- Never launch a post-decision protocol whose `decision_id`, `decision_action`, or budget does not match its decision authorization.
- Never ignore outstanding protocol reservations when checking budget, or launch more than one child from a failed-Claude decision.
- Never change human-owned fields during a sprint.
- Never use exploratory results as confirmatory evidence.
- Never use an unverified claim for novelty, SOTA, or a numeric conclusion.
- Never use LLM review scores as the authoritative research metric.
- Never hide failed or negative runs.
- Never call `update_goal(complete)` because the budget is low or many experiments ran.
- Never leave required jobs running when declaring the sprint Goal complete.
- Use `update_goal(blocked)` only under the platform's repeated-hard-blocker rule, not to simulate HITL pause.
