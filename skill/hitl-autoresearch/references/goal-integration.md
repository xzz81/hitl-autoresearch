# Codex Goal Integration

## Principle

The project stores the campaign. A Codex Goal executes one sprint until a single evidenced autonomy streak remains unbroken for 12 hours. A heartbeat gap beyond the cap resets that streak to zero; time from separate streaks never combines.

This mapping avoids three Goal limitations:

- Goal objectives cannot be edited in place.
- Goals cannot be paused by `update_goal` while waiting for human review.
- An unfinished Goal cannot be replaced with a new direction.

## Recommended Goal Objective

```text
Use $hitl-autoresearch to complete one uninterrupted 12-hour autonomy streak under the approved charter. Emit hashed-evidence heartbeats every 10 minutes; a gap beyond 15 minutes resets the streak to zero. Repeat the bound Goal ID on every heartbeat. Resolve interim decisions with verified literature snapshots and a one-use consult_claude.py receipt bound to the current decision, context, evidence head, and approved adapter pin. Reserve outstanding protocol budgets, then finalize one human review packet only after a continuity certificate exists. Treat local certificates as unauthenticated audit records; external work-observed receipts authenticate witness timing and scope, not Goal identity or research quality. Do not change human-owned goals, directions, metrics, splits, evaluator, forbidden actions, or budget.
```

## Goal Status Rules

- `complete`: one uninterrupted 12-hour streak is certified, all runs and autonomous decisions are recorded, the review packet is finalized, and no required process remains running.
- `blocked`: only after the same hard blocker persists for the platform-required repeated turns and no meaningful compliant work remains.
- A pre-certificate scientific checkpoint: use verified source snapshots plus an actual `consult_claude.py` receipt and continue the same Goal; it is neither review nor `blocked`.
- Scheduled human review: the normal successful certified 12-hour sprint outcome, not `blocked`.
- `exceptional_boundary`: a safety, integrity, authorization, forbidden-action, or budget boundary; it is not evidence that the 12-hour Goal completed.
- Campaign conclusion: requires an explicit human `conclude` decision plus trusted confirmatory evidence.

Before approval, status is `needs_charter_approval`. The main progression is `ready_for_sprint` -> `sprint_active` -> `autonomy_decision_required` as needed -> `continuity_certificate_ready` only after recoverable partial certification -> `settling_after_streak` when registered runs remain -> `scheduled_review_required` -> `review_draft` -> `human_review`. `exceptional_boundary` is separate. `integrity_alert`, `charter_changed`, and `eval_contract_changed` freeze the active sprint; `closed` ends the campaign.

## Resume Rules

On every continuation:

1. Read the active Goal.
2. Validate the ledger hash chain plus charter and evaluator-contract bindings.
3. Inspect live jobs and artifacts before trusting stored state.
4. Resume an existing run when possible rather than duplicate it.
5. Stop immediately if the charter hash, evaluator identity, or protected paths changed.
6. Read `continuous_streak_hours`, `continuity_break_count`, and `hours_until_human_review`; never infer continuity from wall-clock age or diagnostic total time.
7. While verified work remains active, emit a hashed-evidence heartbeat every 10 minutes. A gap beyond 15 minutes ends the old streak and starts the next one at zero.
8. Verify the exact human-approved `ask_claude_adapter_path` and `ask_claude_adapter_sha256`, even when that path is outside the repository.
9. Include outstanding protocol budget reservations, not only completed-run cost, before starting more work.

Routine metrics, guards, run/GPU cadence, failures, and direction questions do not end the Goal. When status reports `autonomy_decision_required`, snapshot and verify the cited sources, generate a Claude receipt through the pinned adapter, and bind it to the intended decision ID, context hash, evidence-ledger head, and triggering result hashes. Pass only `{"receipt_path": "..."}`. A failed receipt permits only `ablate`, `replicate`, or `debug` with two independent verified sources and bounded GPU/wall caps, and it authorizes one child protocol. Only a validated uninterrupted-streak certificate, an explicit human request, or a hard integrity/authorization/forbidden/budget boundary creates human review.

The local ledger and certificate are tamper-evident operating records, not authenticated proof, because the unrestricted agent can write within the same boundary. External mode must use a separately administered `work-observed` attestor, signed receipt chain, and pinned verifier that Codex cannot rewrite or impersonate. It authenticates witness timing and scope only; Goal/actor identity, scientific quality, and genuine reasoning remain unauthenticated.

When the Goal API exposes an identifier, pass it to `sprint start --goal-id <id>` and repeat the exact ID on every `activity heartbeat --goal-id <id>`. This catches accidental cross-Goal continuation, but external work witnesses do not authenticate Goal identity. The project campaign remains the durable truth even when an older Goal record is unavailable.
