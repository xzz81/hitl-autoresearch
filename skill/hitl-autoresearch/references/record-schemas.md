# Record Schemas

Use the JSON schemas in `references/schemas/` as the machine-readable contract.

## Protocol Example

```json
{
  "experiment_id": "E001",
  "hypothesis_id": "H001",
  "parent_experiment_id": null,
  "decision_id": "D001",
  "decision_action": "ablate",
  "lane": "exploratory",
  "hypothesis": "The intervention improves the primary metric because ...",
  "mechanism": "...",
  "prediction": "Primary metric improves by at least the minimum effect while guards pass.",
  "falsifier": "The paired-seed effect is below the minimum effect or a guard fails.",
  "single_change": "Enable intervention X only.",
  "baseline_run_id": "BASELINE-001",
  "code_commit": "abcdef1",
  "config_hash": "sha256:...",
  "data_hash": "sha256:...",
  "evaluator_id": "project-evaluator",
  "seeds": [1, 2, 3],
  "command": ["python3", "train.py", "--config", "configs/e001.yaml"],
  "abort_rules": ["NaN loss", "guard precheck fails"],
  "budget": {"gpu_hours": 3.0, "wall_hours": 2.0}
}
```

## Result Example

```json
{
  "experiment_id": "E001",
  "status": "completed",
  "conclusion": "supported",
  "interpretation": "The effect is consistent across approved search seeds.",
  "next_step": "Test the mechanism with an ablation.",
  "analysis_path": "research/experiments/E001/analysis.md",
  "artifacts": ["runs/E001/metrics.json", "runs/E001/config.yaml"],
  "host": "host-a",
  "triggers": [],
  "cost": {"gpu_hours": 2.8}
}
```

Metrics do not appear in the result input. They come from the evaluator receipt.

The initial protocol sets `decision_id` and `decision_action` to `null` unless it is already authorized by a recorded decision. After an autonomous checkpoint, every new protocol binds both fields to the latest recorded decision. `decision_action` must exactly equal that decision's `selected_action`. Every protocol declares non-negative projected `gpu_hours` and `wall_hours`.

Budget admission uses completed actual cost plus the declared reservations of every recorded protocol that does not yet have a result, plus the new protocol's reservation. A result reconciles its reservation with actual cost. Record a terminal failure/invalid result rather than deleting a pending protocol to release its reservation. A failed-Claude decision authorizes exactly one child protocol; that reservation cannot exceed its GPU or wall fallback cap, and no sibling may reuse the decision.

## Approved Autonomy Policy

The human-approved charter freezes the uninterrupted-streak policy and exact Ask Claude adapter provenance. The object follows `references/schemas/autonomy-policy.schema.json`:

```json
{
  "human_review_after_continuous_hours": 12.0,
  "human_review_requires_unbroken_streak": true,
  "activity_heartbeat_max_gap_minutes": 15.0,
  "require_verified_literature_for_internal_decisions": true,
  "require_ask_claude_attempt": true,
  "claude_failure_mode": "conservative_fallback",
  "claude_failure_max_wall_hours": 2.0,
  "ask_claude_adapter_path": "/absolute/path/to/ask_claude.py",
  "ask_claude_adapter_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
}
```

The adapter path may be outside the repository. Its exact resolved path and current SHA-256 must match the approved pair; changing either requires a new human approval.

## Continuity Heartbeat

The streak is ledger- or witness-derived rather than supplied in a JSON input. While concrete work is active, call:

```bash
python3 researchctl.py activity heartbeat \
  --project <repo-root> \
  --goal-id <goal-id> \
  --kind experiment \
  --note "Monitoring the registered E001 run and checking its loss and guard logs." \
  --evidence runs/E001/train.log
```

Repeat `--goal-id` whenever the sprint start bound a Codex Goal; omit it only for an unbound sprint. Emit at least every 10 minutes. The maximum accepted gap is 15 minutes. A larger gap resets the streak to zero; later intervals cannot recover old streak time. Each evidence path must resolve to an existing file inside the project. The event stores its path, size, and prefix SHA-256, allowing append-only growth while detecting mutation or truncation.

## Continuity Attestation And Certificate

`eval-contract.json` configures `continuity_attestation`. Local mode needs no service and emits an unauthenticated audit certificate. External mode requires `attestor_id`, `attestor_version`, `required_scope: "work-observed"`, commands containing `{request}` and `{receipt}`, and a pinned verifier executable hash.

The request and receipt contracts are in `continuity-attestation-request.schema.json` and `continuity-attestation-receipt.schema.json`. Requests bind the project/sprint/Goal, sequence, predecessor, frozen charter/evaluator, ledger head, work description, and evidence manifest. Receipts bind the request hash, external observation time, witness scope, predecessor, external record ID, and signature. The pinned verifier must return the SHA-256 of the exact request and receipt bytes it authenticated; `researchctl` parses those preloaded bytes and rejects either path changing during verification.

At the first qualifying endpoint, `researchctl` writes a record conforming to `continuity-certificate.schema.json`. It freezes the exact streak start/end and event hashes, accepted gaps, hashed evidence manifests, external receipt hashes when enabled, prior reset history, and the ledger head before certification. Its claim boundary states whether witness timing and work scope are authenticated and always states that Goal/actor identity and scientific quality are not. `continuity verify --json` replays the active or latest certified sprint; `continuity verify --sprint-id <id> --json` replays a historical sprint against its frozen charter and evaluator snapshots.

## Receipt Example

```json
{
  "receipt_id": "RCPT-E001",
  "experiment_id": "E001",
  "evaluator_id": "project-evaluator",
  "evaluator_version": "1",
  "charter_hash": "...",
  "eval_contract_hash": "...",
  "lane": "exploratory",
  "metrics": {
    "primary_metric": {"values": [0.71, 0.72, 0.70]},
    "guard_metric": {"values": [0.91, 0.90, 0.91]}
  },
  "cost": {"gpu_hours": 2.8},
  "artifact_manifest_hash": "sha256:...",
  "issued_at": "2026-07-13T00:00:00+00:00",
  "verification": {"mode": "development-untrusted"}
}
```

## Autonomous Decision Example

```json
{
  "decision_id": "D001",
  "context_hash": "<from status --json>",
  "reasons": ["evidence_batch_ready"],
  "question": "Which experiment best separates the two mechanisms?",
  "literature_claim_ids": ["C001"],
  "literature_search_summary": "Primary-source search and protocol comparison ...",
  "codex_preliminary_view": "Codex initially favors an ablation because ...",
  "claude_assessment": "Claude independently argues that ...",
  "strongest_counterargument": "The apparent gain may instead reflect ...",
  "synthesis": "After checking Claude's claims, Codex selects ...",
  "evidence_limitations": "The literature differs from this project in ...",
  "selected_action": "ablate",
  "next_experiment": "Run the paired-seed ablation while preserving ...",
  "consultation": {
    "receipt_path": "research/decisions/evidence/D001-claude-receipt.json"
  }
}
```

Create the referenced receipt only through the bundled adapter:

```bash
python3 "$SKILL_DIR/scripts/consult_claude.py" \
  --root <repo-root> \
  --prompt-file /tmp/D001-claude-prompt.md \
  --output <repo-root>/research/decisions/evidence/D001-claude-receipt.json \
  --adapter <approved-absolute-adapter-path> \
  --decision-id D001 \
  --context-hash <autonomy_decision_context_hash> \
  --ledger-head-hash <evidence_ledger_head_hash> \
  --result-event-hash <each-autonomy_decision_result_event_hashes-entry> \
  --model claude-fable-5 \
  --effort max
```

Repeat `--result-event-hash` once for every `autonomy_decision_result_event_hashes` value from `status --json`. Put the decision ID, context hash, evidence-ledger head hash, and every triggering result-event hash in the temporary prompt before invocation. `researchctl` verifies those bindings plus the decision context, verified source snapshots, receipt file, approved adapter path/hash, one-use state, action class, and current sprint. A receipt becomes stale when its bound context or evidence head changes and cannot be consumed by a second decision. Record the decision without any intervening ledger event, including a heartbeat; otherwise regenerate the receipt. The control plane derives provider, status, model, effort, response, and failure class from the receipt; do not duplicate those as agent-authored consultation inputs.

If the receipt status is `failed`, add positive `fallback_max_gpu_hours` and `fallback_max_wall_hours` values to the decision. The decision must cite at least two verified claims with distinct `source_id` values and independently hashed snapshots, and `selected_action` must be only `ablate`, `replicate`, or `debug`. It authorizes one child protocol only. That child binds the same `decision_id` and `decision_action`, declares only projected GPU and wall budget, and cannot exceed either fallback cap. Record the child result and obtain a new decision before any sibling or follow-up protocol.

## Ask Claude Receipt

The receipt schema is `references/schemas/claude-consultation-receipt.schema.json`. It records the bound decision ID, decision context hash, evidence-ledger head hash, triggering result-event hashes, requested model and effort, actual primary and auxiliary models, approved adapter and prompt hashes, exit status, sanitized response or classified failure, diagnostics hashes, and creation time. `consult_claude.py` writes a receipt even for classified failures; keep that receipt and delete the temporary prompt. Local one-use and hash checks are tamper-evident policy controls, not authenticated proof against the unrestricted process itself.

For a confirmatory receipt, each metric also includes `seed_values` keyed by every approved confirm seed. The receipt additionally binds `baseline_run_id`, `protocol_hash`, and `statistical_rule_hash`, while `verification.gates_passed` must be `true` and authenticated by the external verifier.

## Claim Example

```json
{
  "claim_id": "C001",
  "claim": "Method X reports improvement Y under setting Z.",
  "source_id": "doi:10.xxxx/example",
  "url": "https://doi.org/10.xxxx/example",
  "locator": "Section 4, Table 2",
  "relation": "support",
  "source_type": "primary",
  "verification_status": "verified",
  "evidence": "Short paraphrase of the directly supporting passage.",
  "source_snapshot_path": "research/literature/sources/C001-source.json"
}
```

A `verified` claim input requires an existing immutable source snapshot. `researchctl` resolves it inside the project, computes its SHA-256, and stores both `source_snapshot_path` and `source_snapshot_sha256` in the normalized claim and ledger. The snapshot preserves enough source identity, retrieval metadata, locator context, and relevant content to re-check the paraphrase without trusting chat memory. Two sources are independent only when their source identities and snapshot hashes are distinct.
