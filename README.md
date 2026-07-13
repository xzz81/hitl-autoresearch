# HITL Autoresearch for Codex

`hitl-autoresearch` is a portable control plane and Codex skill for human-steered autonomous research.

The long-lived research campaign lives in tracked project documents. Each Codex Goal must complete one uninterrupted, evidenced 12-hour autonomous-research streak. Any heartbeat gap beyond the approved cap resets the streak to zero; disconnected intervals can never be added together. Interim decisions use verified literature snapshots and an Ask Claude receipt before one human review packet is produced.

## Responsibility Split

- Human: mission, high-level direction, primary and guard metrics, thresholds, budget, reviews after a certified uninterrupted 12-hour streak, charter-level pivots, and conclusion.
- Codex Goal: execution until one sprint proves one uninterrupted 12-hour streak.
- `$hitl-autoresearch`: research discipline, experiment loop, evidence handling, and Goal integration.
- `researchctl`: deterministic project state, append-only ledger, review gates, and integrity checks.
- External evaluator: authoritative metrics and hidden evaluation boundary.

## Install

The directory `skill/hitl-autoresearch/` is a complete Codex skill. Install it under:

```text
${CODEX_HOME:-~/.codex}/skills/hitl-autoresearch/
```

The skill invokes its bundled `scripts/researchctl.py`; no separate CLI installation is required. The repository-level `researchctl` wrapper is provided for direct shell use.

Requirements: Python 3.9 or later on a POSIX host (macOS/Linux), standard library only.

## Project Setup

From a research repository:

```bash
export SKILL_DIR="${CODEX_HOME:-$HOME/.codex}/skills/hitl-autoresearch"
export RESEARCHCTL="$SKILL_DIR/scripts/researchctl.py"
python3 "$RESEARCHCTL" init --project .
```

This creates:

```text
research/
├── brief.md
├── research-charter.json
├── eval-contract.json
├── charters/                  # immutable approved snapshots
├── eval-contracts/            # immutable approved snapshots
├── findings.md
├── literature/claims.jsonl
├── literature/sources/        # immutable verified source snapshots
├── decisions/                 # literature + Ask Claude synthesis and receipts
├── experiments/
├── continuity/               # requests, witness receipts, and streak certificates
├── reviews/
└── ledger/events.jsonl
```

Large generated artifacts remain outside `research/` in the repository's ignored runtime/output directories. The ledger records their paths and hashes.

## Human Approval

1. Edit `research/brief.md` and `research/research-charter.json`.
2. Configure `research/eval-contract.json`.
3. Pin the exact Ask Claude adapter provenance in `autonomy_policy`: its resolved path may be outside the repository, but `ask_claude_adapter_path` and the file's SHA-256 must be reviewed and frozen together.
4. Set the charter status to `approved` only after the human accepts the goal, metrics, thresholds, directions, budget, autonomy policy, and adapter pin.
5. Record explicit approval:

```bash
python3 "$RESEARCHCTL" charter approve --project . --note "Approved after human review"
```

The skill must never run this command unless the user explicitly approves the current charter.

## Start a Codex Goal

Generate the recommended objective:

```bash
python3 "$RESEARCHCTL" goal-prompt --project .
```

The objective follows this form:

```text
Use $hitl-autoresearch to complete one uninterrupted 12-hour autonomy streak under the approved project charter. Record hashed-evidence heartbeats at least every 10 minutes. A gap beyond the approved cap resets the streak to zero; never add disconnected intervals. Resolve interim decisions with verified literature source snapshots and a one-use receipt from consult_claude.py through the approved adapter path/hash, bound to the current decision, context, and evidence-ledger head. Reserve pending protocol budgets, then finalize one human review packet only after a continuity certificate exists. Treat local certificates as unauthenticated audit evidence; claim authenticated witness timing and work-observed scope only with external receipts, and never claim Goal identity or research quality from them. Do not change human-owned goals, directions, metrics, splits, evaluator, forbidden actions, or budget.
```

One Goal equals one uninterrupted 12-hour sprint, not the whole research campaign. A reset keeps the same Goal active and begins a fresh streak. Human review normally happens once between Goals.

## Sprint Lifecycle

```bash
python3 "$RESEARCHCTL" sprint start --project . --lane exploratory --goal-id <goal-id>
python3 "$RESEARCHCTL" activity heartbeat --project . --goal-id <goal-id> --kind literature \
  --note "Reviewing the two candidate mechanisms against the frozen charter." \
  --evidence research/literature/sources/C001.json
python3 "$RESEARCHCTL" protocol record --project . --file protocol.json
python3 "$RESEARCHCTL" result record --project . --file result.json --receipt evaluator-receipt.json
# At an interim checkpoint, first create an actual Ask Claude receipt:
python3 "$SKILL_DIR/scripts/consult_claude.py" \
  --root . --prompt-file /tmp/D001-claude-prompt.md \
  --output research/decisions/evidence/D001-claude-receipt.json \
  --adapter <approved-ask-claude-adapter-path> \
  --decision-id D001 \
  --context-hash <autonomy_decision_context_hash> \
  --ledger-head-hash <evidence_ledger_head_hash> \
  --result-event-hash <each-autonomy_decision_result_event_hashes-entry>
# decision.json contains consultation: {"receipt_path": "research/decisions/evidence/D001-claude-receipt.json"}
python3 "$RESEARCHCTL" decision record --project . --file decision.json
# The final qualifying heartbeat automatically materializes K001. To replay it explicitly:
python3 "$RESEARCHCTL" continuity verify --project . --json
# A completed sprint remains replay-verifiable after review or later contract revisions:
python3 "$RESEARCHCTL" continuity verify --project . --sprint-id S001 --json
# After one certified uninterrupted 12-hour streak:
python3 "$RESEARCHCTL" review prepare --project . --reason uninterrupted_window_elapsed
# Codex fills the AI analysis placeholders in the packet.
python3 "$RESEARCHCTL" review finalize --project . --review R001
# Only after the human decides:
python3 "$RESEARCHCTL" review decide --project . --review R001 --decision continue --note "Deepen H2"
```

Repeat `--result-event-hash` once for every value in `status --json` field `autonomy_decision_result_event_hashes`. The temporary prompt must contain the same decision ID and every context/evidence hash.

Supported human decisions: `continue`, `deepen`, `broaden`, `revise-charter`, `confirm`, `conclude`, and `stop`.

## Twelve-Hour Autonomy Policy

The approved charter fixes the review window and heartbeat tolerance:

```json
"autonomy_policy": {
  "human_review_after_continuous_hours": 12.0,
  "human_review_requires_unbroken_streak": true,
  "activity_heartbeat_max_gap_minutes": 15.0,
  "require_verified_literature_for_internal_decisions": true,
  "require_ask_claude_attempt": true,
  "claude_failure_mode": "conservative_fallback",
  "claude_failure_max_wall_hours": 2.0,
  "ask_claude_adapter_path": "/absolute/path/to/ask_claude.py",
  "ask_claude_adapter_sha256": "<64 lowercase hex characters>"
}
```

- The review clock is one uninterrupted 12-hour streak, not accumulated active time and not mere wall time.
- While meaningful research, a live experiment, analysis, or evidenced monitoring is active, record a heartbeat at least every 10 minutes. The maximum accepted gap is 15 minutes. A larger gap immediately ends the prior streak; the next heartbeat anchors a new streak at zero.
- Every heartbeat names concrete work and at least one existing project-local evidence file. `researchctl` freezes its size and prefix SHA-256, so append-only logs may grow but already witnessed bytes cannot change. Do not heartbeat merely to advance the clock.
- Routine run-count, GPU, metric, guard, failure, pivot, and scale-up checkpoints do not ask the human before the uninterrupted streak completes.
- They produce `autonomy_decision_required`. Codex records immutable source snapshots and verified claims, calls the bundled `consult_claude.py` through the human-approved adapter path/hash, points `decision.json` to the resulting `{receipt_path}`, synthesizes the final in-charter decision, and continues.
- A Claude receipt binds `decision_id`, the current decision context hash, the current evidence-ledger head hash, and every triggering result-event hash. Put those exact bindings in the prompt as well. The receipt is current only for that checkpoint and may be consumed by one decision record once. A hand-written transcript or receipt reused after the ledger advances is rejected by policy and validation.
- Record the decision immediately after receipt creation. Any intervening ledger mutation, including a heartbeat, makes the receipt stale and requires a fresh consultation receipt.
- A successful Claude receipt records the requested model and effort, primary model, all models used, prompt and pinned-adapter hashes, sanitized response, and exit status.
- A missing adapter or path/hash mismatch is a frozen-provenance integrity boundary, not an ordinary Claude failure fallback. Stop and obtain human reapproval rather than silently selecting another adapter.
- A classified Claude failure is not a human gate. Conservative fallback is limited to `ablate`, `replicate`, or `debug`; it requires two independent verified source snapshots plus positive `fallback_max_gpu_hours` and `fallback_max_wall_hours`. That failed-Claude decision authorizes exactly one child protocol within both caps; a later protocol needs a new decision and receipt.
- The first heartbeat that makes one streak reach at least 43,200 seconds records a machine-readable continuity certificate within the same locked command. A crash between the heartbeat and certificate writes leaves the recoverable `continuity_certificate_ready` state; run `continuity certify`. Existing protocols then enter `settling_after_streak`; record every result before status becomes `scheduled_review_required`.
- Integrity/authorization changes, forbidden actions, and exhausted or projected-to-exceed budgets remain immediate hard boundaries.

The default `local-tamper-evident` certificate is an audit record inside the same unrestricted agent boundary. It reveals inconsistent later edits but cannot authenticate the actor or prevent fabricated local timestamps. `external-authenticated` mode invokes a separately administered work-observed attestor and a human-pinned verifier for every start/heartbeat receipt; its signed sequence and external timestamps drive the streak. Even that proves witnessed continuity, not scientific quality or genuine reasoning.

| Mode | Witness timing | Work-observed scope | Goal/actor identity | Scientific quality/reasoning |
| --- | --- | --- | --- | --- |
| `local-tamper-evident` | No | No | No | No |
| `external-authenticated` | Yes | Yes | No | No |

Configure external continuity in `eval-contract.json` with `continuity_attestation.mode`, the approved attestor identity/version/scope, `attest_command`, `verifier_command`, and the verifier executable SHA-256. The private key and authoritative log must remain outside the Codex-writable boundary. Both commands receive `{request}` and `{receipt}` placeholders; the verifier must be a direct absolute executable whose hash is frozen by human approval. It must print exact-byte digests as `{"request_sha256":"...","receipt_sha256":"..."}`; verification fails if either path changes while the verifier runs.

## External Evaluator Boundary

`development` mode accepts evaluator receipts but marks them untrusted. Untrusted results can guide exploratory work, but cannot justify confirmatory success or conclusion.

`external` mode calls a direct verifier executable whose SHA-256 is frozen in the approved contract. Interpreter launchers such as `python verifier.py` and generic commands such as `/usr/bin/true` are rejected; make the verifier script itself executable and pin that file. The verifier, hidden labels, evaluator implementation, signing keys, and authoritative logs must live outside the unrestricted Codex process. The evaluator verifier must return `{"receipt_sha256":"..."}` for the exact bytes authenticated. The same direct-executable pin and `{"authorization_sha256":"..."}` output are required for enforced human authorization. See `skill/hitl-autoresearch/references/evaluator-contract.md`.

Human approval defaults to `policy-only`: the skill is instructed not to approve or decide without an explicit user message, but the local CLI cannot authenticate who typed a command. For enforced HITL authority, configure `human_authorization.mode` as `external`; `charter approve`, early `review prepare --reason human_request`, and `review decide` will then require a separately verified authorization artifact.

## Core Invariants

- Human-owned charter fields cannot change during a sprint.
- The entire evaluator contract is hashed, approved, snapshotted, and frozen with the sprint.
- A changed charter hash immediately blocks new experiments.
- Protocols are recorded before results and are immutable after recording.
- Primary metrics come from evaluator receipts, never agent-written prose.
- Confirmatory receipts bind every approved seed, the protocol, baseline, statistical rule, and artifact manifest.
- Exploratory and confirmatory lanes stay separate.
- Failed, invalid, negative, and inconclusive runs remain visible.
- The Ask Claude adapter's resolved path and SHA-256 are human-approved and frozen; consultation receipts are checkpoint-bound and one-use.
- Pre-review decision checkpoints block only until verified literature snapshots, an actual Claude receipt, and Codex synthesis are recorded.
- A post-decision protocol binds both `decision_id` and `decision_action` and declares its projected GPU and wall-time budget. Budget admission includes actual spend plus reservations from every recorded protocol without a result, so concurrent or outstanding work cannot silently overbook the charter. A result reconciles its reservation with actual cost.
- A failed-consultation decision authorizes one child protocol only; it cannot exceed its GPU or wall fallback cap or be reused for siblings.
- Scheduled review blocks new protocols after one certified uninterrupted 12-hour streak until a finalized packet receives a human decision.
- `conclude` requires trusted confirmatory evidence and an explicit human decision.

## Verification

```bash
python3 -m unittest discover -s tests -v
python3 "$RESEARCHCTL" validate --project /path/to/project --strict
python3 "$RESEARCHCTL" status --project /path/to/project --json
```

Version 3 replaces accumulated active time with an unbroken streak, adds hashed evidence manifests, continuity certificates, and optional external work-witness receipts. Existing version 1 or 2 projects must update the charter and evaluator contract deliberately and receive fresh human approval; the tool never silently rewrites human-owned policy.
