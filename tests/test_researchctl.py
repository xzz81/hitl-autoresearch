import json
import hashlib
import datetime as dt
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PACKAGE_ROOT / "skill" / "hitl-autoresearch" / "scripts" / "researchctl.py"
CONSULT_SCRIPT = PACKAGE_ROOT / "skill" / "hitl-autoresearch" / "scripts" / "consult_claude.py"


class ResearchCtlTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)
        self.cli("init", "--project", str(self.project))

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *args, ok=True):
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=str(PACKAGE_ROOT),
            capture_output=True,
            text=True,
        )
        if ok and completed.returncode != 0:
            self.fail("command failed: {}\nstdout:\n{}\nstderr:\n{}".format(args, completed.stdout, completed.stderr))
        if not ok and completed.returncode == 0:
            self.fail("command unexpectedly passed: {}\nstdout:\n{}".format(args, completed.stdout))
        return completed

    def read_json(self, relative):
        return json.loads((self.project / relative).read_text(encoding="utf-8"))

    def write_json(self, relative, value):
        path = self.project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return path

    @staticmethod
    def canonical_hash(value):
        payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def file_hash(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def approve_fixture(
        self,
        every_valid_runs=1,
        external=False,
        protected=False,
        max_valid_runs=20,
        external_continuity=False,
        external_human_authorization=False,
    ):
        self.approved_adapter = self.project / "research-tools" / "approved-ask-claude.py"
        self.approved_adapter.parent.mkdir(parents=True, exist_ok=True)
        self.approved_adapter.write_text(
            "import json, pathlib, sys\n"
            "def arg(name): return sys.argv[sys.argv.index(name) + 1]\n"
            "prompt = pathlib.Path(arg('--prompt-file')).read_text(encoding='utf-8')\n"
            "if 'FORCE_MAX_TURNS' in prompt:\n"
            "    print('Claude Code reached the maximum agent turns', file=sys.stderr)\n"
            "    sys.exit(28)\n"
            "model, effort = arg('--model'), arg('--effort')\n"
            "print('Claude recommends a bounded mechanism ablation and identifies evaluator noise as the main alternative.')\n"
            "print('[ask-claude metadata] ' + json.dumps({"
            "'requested_model': model, 'requested_effort': effort, "
            "'primary_models': [model], 'models_used': [model, 'claude-haiku-4-5'], "
            "'attempts': 1}), file=sys.stderr)\n",
            encoding="utf-8",
        )
        charter = self.read_json("research/research-charter.json")
        charter.update(
            {
                "status": "approved",
                "human_owners": ["Test Researcher"],
                "mission": "Test a reproducible research workflow.",
                "research_question": "Does intervention X improve metric P without hurting G?",
            }
        )
        charter["direction"]["prioritize"] = ["controlled intervention X"]
        charter["metrics"][0].update(
            {"search_threshold": 0.70, "confirm_threshold": 0.72, "minimum_effect": 0.02}
        )
        charter["metrics"][1]["failure_threshold"] = 0.90
        charter["baseline"] = {
            "run_id": "BASELINE-001",
            "code_commit": "abcdef1",
            "config_hash": "sha256:baseline-config",
        }
        charter["evaluation"] = {
            "evaluator_id": "test-evaluator",
            "search_split_id": "search-v1",
            "search_split_hash": "sha256:search",
            "confirm_split_id": "confirm-v1",
            "confirm_split_hash": "sha256:confirm",
            "search_seeds": [1, 2, 3],
            "confirm_seeds": [101, 102, 103],
            "statistical_rule": "Report paired-seed mean, standard deviation, and bootstrap CI.",
        }
        charter["review_gates"]["internal_decision_every_valid_runs"] = every_valid_runs
        charter["budget"]["max_valid_runs"] = max_valid_runs
        charter["autonomy_policy"]["ask_claude_adapter_path"] = str(
            self.approved_adapter.relative_to(self.project)
        )
        charter["autonomy_policy"]["ask_claude_adapter_sha256"] = self.file_hash(
            self.approved_adapter
        )
        self.write_json("research/research-charter.json", charter)
        contract = self.read_json("research/eval-contract.json")
        contract.update(
            {
                "evaluator_id": "test-evaluator",
                "submission_schema": {"description": "JSON predictions"},
            }
        )
        if external:
            contract["mode"] = "external"
            self.receipt_verifier = (
                self.project / "research-tools" / "evaluator-receipt-verify"
            )
            self.receipt_verifier.parent.mkdir(parents=True, exist_ok=True)
            self.receipt_verifier.write_text(
                "#!/usr/bin/env python3\n"
                "import hashlib, json, pathlib, sys\n"
                "def arg(name): return sys.argv[sys.argv.index(name) + 1]\n"
                "data = pathlib.Path(arg('--receipt')).read_bytes()\n"
                "print(json.dumps({'receipt_sha256': hashlib.sha256(data).hexdigest()}))\n",
                encoding="utf-8",
            )
            self.receipt_verifier.chmod(0o755)
            contract["receipt_verifier_command"] = [
                str(self.receipt_verifier),
                "--receipt",
                "{receipt}",
            ]
            contract["receipt_verifier_sha256"] = self.file_hash(
                self.receipt_verifier
            )
        if protected:
            evaluator = self.project / "scripts" / "evaluate.py"
            evaluator.parent.mkdir(parents=True, exist_ok=True)
            evaluator.write_text("print('fixed evaluator')\n", encoding="utf-8")
            contract["protected_paths"] = ["scripts/evaluate.py"]
        if external_human_authorization:
            self.human_authorization = self.project / "research-tools" / "human-authorization.json"
            self.human_authorization.parent.mkdir(parents=True, exist_ok=True)
            self.human_authorization.write_text('{"approved": true}\n', encoding="utf-8")
            self.human_authorization_verifier = (
                self.project / "research-tools" / "human-authorization-verify"
            )
            self.human_authorization_verifier.write_text(
                "#!/usr/bin/env python3\n"
                "import hashlib, json, pathlib, sys\n"
                "data = pathlib.Path(sys.argv[1]).read_bytes()\n"
                "assert sys.argv[2] and sys.argv[3]\n"
                "print(json.dumps({'authorization_sha256': hashlib.sha256(data).hexdigest()}))\n",
                encoding="utf-8",
            )
            self.human_authorization_verifier.chmod(0o755)
            contract["human_authorization"] = {
                "mode": "external",
                "verifier_command": [
                    str(self.human_authorization_verifier),
                    "{authorization}",
                    "{action}",
                    "{target}",
                ],
                "verifier_sha256": self.file_hash(
                    self.human_authorization_verifier
                ),
                "notes": "Test-only external human authorization.",
            }
        if external_continuity:
            witness_dir = self.project / "research-tools"
            witness_dir.mkdir(parents=True, exist_ok=True)
            self.continuity_attestor = witness_dir / "continuity-attest"
            self.continuity_verifier = witness_dir / "continuity-verify"
            self.continuity_attestor.write_text(
                "#!/usr/bin/env python3\n"
                "import datetime as dt, hashlib, json, pathlib, sys\n"
                "def arg(name): return sys.argv[sys.argv.index(name) + 1]\n"
                "request_path = pathlib.Path(arg('--request'))\n"
                "receipt_path = pathlib.Path(arg('--receipt'))\n"
                "request = json.loads(request_path.read_text(encoding='utf-8'))\n"
                "observed = dt.datetime.fromisoformat(request['created_at'])\n"
                "receipt = {\n"
                "  'schema_version': 1, 'type': 'continuity-attestation',\n"
                "  'attestation_id': 'ATT-%s-%06d' % (request['sprint_id'], request['sequence']),\n"
                "  'attestor_id': 'test-work-witness', 'attestor_version': '1',\n"
                "  'scope': 'work-observed', 'project_id': request['project_id'],\n"
                "  'sprint_id': request['sprint_id'], 'goal_id': request.get('goal_id'),\n"
                "  'phase': request['phase'], 'sequence': request['sequence'],\n"
                "  'charter_hash': request['charter_hash'],\n"
                "  'eval_contract_hash': request['eval_contract_hash'],\n"
                "  'request_sha256': hashlib.sha256(request_path.read_bytes()).hexdigest(),\n"
                "  'previous_receipt_sha256': request.get('previous_receipt_sha256'),\n"
                "  'evidence_manifest_sha256': hashlib.sha256(json.dumps(request.get('evidence_manifest') or [], sort_keys=True, separators=(',', ':')).encode()).hexdigest(),\n"
                "  'observed_at': observed.replace(microsecond=0).isoformat(),\n"
                "  'external_record_id': 'remote-%s-%06d' % (request['sprint_id'], request['sequence']),\n"
                "  'signature': 'test-signature'\n"
                "}\n"
                "receipt_path.parent.mkdir(parents=True, exist_ok=True)\n"
                "receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + '\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            self.continuity_verifier.write_text(
                "#!/usr/bin/env python3\n"
                "import hashlib, json, pathlib, sys\n"
                "def arg(name): return sys.argv[sys.argv.index(name) + 1]\n"
                "request_path = pathlib.Path(arg('--request'))\n"
                "receipt_path = pathlib.Path(arg('--receipt'))\n"
                "request_data = request_path.read_bytes()\n"
                "receipt_data = receipt_path.read_bytes()\n"
                "marker = request_path.parents[3] / 'research-tools' / 'swap-continuity-receipt.json'\n"
                "if marker.is_file(): receipt_path.write_bytes(marker.read_bytes())\n"
                "print(json.dumps({\n"
                "  'request_sha256': hashlib.sha256(request_data).hexdigest(),\n"
                "  'receipt_sha256': hashlib.sha256(receipt_data).hexdigest()\n"
                "}))\n",
                encoding="utf-8",
            )
            self.continuity_attestor.chmod(0o755)
            self.continuity_verifier.chmod(0o755)
            contract["continuity_attestation"] = {
                "mode": "external-authenticated",
                "attestor_id": "test-work-witness",
                "attestor_version": "1",
                "required_scope": "work-observed",
                "attest_command": [
                    str(self.continuity_attestor),
                    "--request",
                    "{request}",
                    "--receipt",
                    "{receipt}",
                ],
                "verifier_command": [
                    str(self.continuity_verifier),
                    "--request",
                    "{request}",
                    "--receipt",
                    "{receipt}",
                ],
                "verifier_sha256": self.file_hash(self.continuity_verifier),
                "notes": "Test-only external work witness.",
            }
        self.write_json("research/eval-contract.json", contract)
        self.cli("validate", "--project", str(self.project), "--strict")
        approve_args = [
            "charter",
            "approve",
            "--project",
            str(self.project),
            "--note",
            "Explicitly approved by test human",
        ]
        if external_human_authorization:
            approve_args.extend(["--authorization", str(self.human_authorization)])
        self.cli(*approve_args)

    def start_exploratory(
        self,
        every_valid_runs=1,
        external=False,
        protected=False,
        max_valid_runs=20,
        external_continuity=False,
        external_human_authorization=False,
    ):
        self.approve_fixture(
            every_valid_runs=every_valid_runs,
            external=external,
            protected=protected,
            max_valid_runs=max_valid_runs,
            external_continuity=external_continuity,
            external_human_authorization=external_human_authorization,
        )
        self.cli("sprint", "start", "--project", str(self.project), "--lane", "exploratory")

    def protocol_fixture(
        self,
        experiment_id="E001",
        decision_id=None,
        decision_action=None,
        gpu_hours=2.0,
        wall_hours=1.0,
    ):
        protocol = {
            "experiment_id": experiment_id,
            "hypothesis_id": "H001",
            "parent_experiment_id": None,
            "decision_id": decision_id,
            "decision_action": decision_action,
            "lane": "exploratory",
            "hypothesis": "Intervention X improves P.",
            "mechanism": "X changes the relevant representation.",
            "prediction": "P exceeds 0.70 while G remains at least 0.90.",
            "falsifier": "P remains below 0.70 or G drops below 0.90.",
            "single_change": "Enable intervention X only.",
            "baseline_run_id": "BASELINE-001",
            "code_commit": "bcdefa2",
            "config_hash": "sha256:e001-config",
            "data_hash": "sha256:data-v1",
            "evaluator_id": "test-evaluator",
            "seeds": [1, 2, 3],
            "command": ["python3", "train.py", "--config", "e001.json"],
            "abort_rules": ["NaN loss"],
            "budget": {"gpu_hours": gpu_hours, "wall_hours": wall_hours},
        }
        return self.write_json("inputs/{}-protocol.json".format(experiment_id), protocol)

    def inject_heartbeat_offsets(self, total_timeline_minutes, offsets_minutes):
        ledger = self.project / "research" / "ledger" / "events.jsonl"
        events = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line]
        active_sprint_id = next(
            event["payload"]["sprint_id"] for event in reversed(events) if event["event_type"] == "sprint_started"
        )
        events = [
            event
            for event in events
            if not (
                event["event_type"] == "activity_heartbeat"
                and event["payload"].get("sprint_id") == active_sprint_id
            )
        ]
        evidence = self.project / "research" / "continuity" / "test-heartbeat-evidence.log"
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text("verified fixture evidence\n", encoding="utf-8")
        evidence_relative = str(evidence.relative_to(self.project))
        evidence_size = evidence.stat().st_size
        evidence_manifest = [
            {
                "path": evidence_relative,
                "size_bytes": evidence_size,
                "prefix_sha256": self.file_hash(evidence),
            }
        ]
        started = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=total_timeline_minutes)
        ).replace(microsecond=0)
        insert_at = None
        for index, event in reversed(list(enumerate(events))):
            if event["event_type"] == "sprint_started":
                event["payload"]["started_at"] = started.isoformat()
                event["timestamp"] = started.isoformat()
                insert_at = index + 1
                break
        heartbeats = []
        for offset_minutes in offsets_minutes:
            observed = started + dt.timedelta(minutes=offset_minutes)
            heartbeats.append(
                {
                    "timestamp": observed.isoformat(),
                    "event_type": "activity_heartbeat",
                    "payload": {
                        "sprint_id": active_sprint_id,
                        "kind": "monitoring",
                        "note": "Test heartbeat representing verified ongoing autonomous work.",
                        "evidence": [evidence_relative],
                        "evidence_manifest": evidence_manifest,
                    },
                }
            )
        events[insert_at:insert_at] = heartbeats
        previous = "GENESIS"
        for index, event in enumerate(events, 1):
            event["seq"] = index
            event["prev_hash"] = previous
            event.pop("event_hash", None)
            event["event_hash"] = self.canonical_hash(event)
            previous = event["event_hash"]
        ledger.write_text(
            "".join(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n" for event in events),
            encoding="utf-8",
        )

    def simulate_continuous_hours(self, hours, certify=None):
        total_minutes = hours * 60.0
        offsets = [10 * step for step in range(1, int(total_minutes // 10) + 1)]
        self.inject_heartbeat_offsets(total_minutes, offsets)
        if certify is None:
            certify = bool(offsets and offsets[-1] >= 12 * 60)
        if certify:
            self.cli("continuity", "certify", "--project", str(self.project))

    def simulate_active_hours(self, hours):
        self.simulate_continuous_hours(hours)

    def append_external_continuous_heartbeats(self, interval_count=72):
        ledger = self.project / "research" / "ledger" / "events.jsonl"
        events = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line]
        start_event = next(
            event for event in reversed(events) if event["event_type"] == "sprint_started"
        )
        start_payload = start_event["payload"]
        historical_start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=12)).replace(
            microsecond=0
        )
        start_request_path = self.project / start_payload["continuity_request_path"]
        start_request = json.loads(start_request_path.read_text(encoding="utf-8"))
        start_request["created_at"] = historical_start.isoformat()
        start_request_path.write_text(
            json.dumps(start_request, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        start_receipt_path = self.project / start_payload["continuity_receipt_path"]
        start_receipt = json.loads(start_receipt_path.read_text(encoding="utf-8"))
        start_receipt["observed_at"] = historical_start.isoformat()
        start_receipt["request_sha256"] = self.file_hash(start_request_path)
        start_receipt_path.write_text(
            json.dumps(start_receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        start_payload["continuity_request_hash"] = self.file_hash(start_request_path)
        start_payload["continuity_receipt_hash"] = self.file_hash(start_receipt_path)
        start_payload["continuity_observed_at"] = historical_start.isoformat()
        previous = "GENESIS"
        for index, event in enumerate(events, 1):
            event["seq"] = index
            event["prev_hash"] = previous
            event.pop("event_hash", None)
            event["event_hash"] = self.canonical_hash(event)
            previous = event["event_hash"]
        observed_start = dt.datetime.fromisoformat(start_receipt["observed_at"])
        charter = self.read_json("research/research-charter.json")
        evidence = self.project / "research" / "continuity" / "external-evidence.log"
        evidence.write_text("externally witnessed research progress\n", encoding="utf-8")
        evidence_relative = str(evidence.relative_to(self.project))
        manifest = [
            {
                "path": evidence_relative,
                "size_bytes": evidence.stat().st_size,
                "prefix_sha256": self.file_hash(evidence),
            }
        ]
        previous_receipt_hash = start_payload["continuity_receipt_hash"]
        previous_event_hash = events[-1]["event_hash"]
        for sequence in range(1, interval_count + 1):
            observed = observed_start + dt.timedelta(minutes=10 * sequence)
            observed_text = observed.isoformat()
            stem = "{}-{:06d}-heartbeat".format(start_payload["sprint_id"], sequence)
            request_relative = "research/continuity/requests/{}.json".format(stem)
            receipt_relative = "research/continuity/receipts/{}.json".format(stem)
            request = {
                "schema_version": 1,
                "type": "continuity-attestation-request",
                "nonce": "test-nonce-{:06d}".format(sequence),
                "phase": "heartbeat",
                "project_id": charter["project_id"],
                "sprint_id": start_payload["sprint_id"],
                "goal_id": start_payload.get("goal_id"),
                "sequence": sequence,
                "charter_hash": start_payload["charter_hash"],
                "eval_contract_hash": start_payload["eval_contract_hash"],
                "pre_ledger_head_hash": previous_event_hash,
                "previous_receipt_sha256": previous_receipt_hash,
                "kind": "monitoring",
                "note": "Externally witnessed fixture heartbeat for uninterrupted research.",
                "evidence_manifest": manifest,
                "created_at": observed_text,
            }
            request_path = self.write_json(request_relative, request)
            receipt = {
                "schema_version": 1,
                "type": "continuity-attestation",
                "attestation_id": "ATT-{}-{:06d}".format(start_payload["sprint_id"], sequence),
                "attestor_id": "test-work-witness",
                "attestor_version": "1",
                "scope": "work-observed",
                "project_id": charter["project_id"],
                "sprint_id": start_payload["sprint_id"],
                "goal_id": start_payload.get("goal_id"),
                "phase": "heartbeat",
                "sequence": sequence,
                "charter_hash": start_payload["charter_hash"],
                "eval_contract_hash": start_payload["eval_contract_hash"],
                "request_sha256": self.file_hash(request_path),
                "previous_receipt_sha256": previous_receipt_hash,
                "evidence_manifest_sha256": self.canonical_hash(manifest),
                "observed_at": observed_text,
                "external_record_id": "remote-{}-{:06d}".format(
                    start_payload["sprint_id"], sequence
                ),
                "signature": "test-signature-{:06d}".format(sequence),
            }
            receipt_path = self.write_json(receipt_relative, receipt)
            payload = {
                "sprint_id": start_payload["sprint_id"],
                "kind": "monitoring",
                "note": "Externally witnessed fixture heartbeat for uninterrupted research.",
                "evidence": [evidence_relative],
                "evidence_manifest": manifest,
                "continuity_request_path": request_relative,
                "continuity_request_hash": self.file_hash(request_path),
                "continuity_receipt_path": receipt_relative,
                "continuity_receipt_hash": self.file_hash(receipt_path),
                "continuity_observed_at": observed_text,
                "continuity_sequence": sequence,
                "continuity_attestation_id": receipt["attestation_id"],
                "continuity_external_record_id": receipt["external_record_id"],
            }
            unsigned = {
                "seq": len(events) + 1,
                "timestamp": observed_text,
                "event_type": "activity_heartbeat",
                "payload": payload,
                "prev_hash": previous_event_hash,
            }
            event = dict(unsigned)
            event["event_hash"] = self.canonical_hash(unsigned)
            events.append(event)
            previous_event_hash = event["event_hash"]
            previous_receipt_hash = payload["continuity_receipt_hash"]
        ledger.write_text(
            "".join(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n" for event in events),
            encoding="utf-8",
        )

    def age_wall_clock_without_activity(self, hours):
        ledger = self.project / "research" / "ledger" / "events.jsonl"
        events = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line]
        started = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).replace(microsecond=0).isoformat()
        for event in reversed(events):
            if event["event_type"] == "sprint_started":
                event["payload"]["started_at"] = started
                event["timestamp"] = started
                break
        previous = "GENESIS"
        for index, event in enumerate(events, 1):
            event["seq"] = index
            event["prev_hash"] = previous
            event.pop("event_hash", None)
            event["event_hash"] = self.canonical_hash(event)
            previous = event["event_hash"]
        ledger.write_text(
            "".join(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n" for event in events),
            encoding="utf-8",
        )

    def record_success(self):
        protocol_path = self.protocol_fixture()
        self.cli("protocol", "record", "--project", str(self.project), "--file", str(protocol_path))
        analysis = self.project / "inputs" / "E001-analysis.md"
        analysis.write_text("# Analysis\n\nObserved a consistent exploratory improvement.\n", encoding="utf-8")
        artifact = self.project / "runs" / "E001" / "metrics.json"
        artifact.parent.mkdir(parents=True)
        artifact.write_text('{"ok": true}\n', encoding="utf-8")
        result = {
            "experiment_id": "E001",
            "status": "completed",
            "conclusion": "supported",
            "interpretation": "Exploratory seeds show the predicted direction.",
            "next_step": "Use literature and Ask Claude to choose the next in-charter experiment.",
            "analysis_path": str(analysis.relative_to(self.project)),
            "artifacts": [str(artifact.relative_to(self.project))],
            "host": "test-host",
            "triggers": [],
            "cost": {"gpu_hours": 1.5},
        }
        result_path = self.write_json("inputs/E001-result.json", result)
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        receipt = {
            "receipt_id": "RCPT-E001",
            "experiment_id": "E001",
            "evaluator_id": "test-evaluator",
            "evaluator_version": "1",
            "charter_hash": status["charter_hash"],
            "eval_contract_hash": status["eval_contract_hash"],
            "lane": "exploratory",
            "metrics": {
                "primary_metric": {"values": [0.71, 0.72, 0.70]},
                "guard_metric": {"values": [0.91, 0.90, 0.91]},
            },
            "cost": {"gpu_hours": 1.5},
            "artifact_manifest_hash": self.canonical_hash(
                [{"path": str(artifact.relative_to(self.project)), "sha256": self.file_hash(artifact), "exists": True}]
            ),
            "issued_at": "2026-07-13T00:00:00+00:00",
            "verification": {"mode": "development-untrusted"},
        }
        receipt_path = self.write_json("inputs/E001-receipt.json", receipt)
        self.cli(
            "result",
            "record",
            "--project",
            str(self.project),
            "--file",
            str(result_path),
            "--receipt",
            str(receipt_path),
        )

    def record_terminal_failure(self, experiment_id, status="crash"):
        result = {
            "experiment_id": experiment_id,
            "status": status,
            "conclusion": "invalid",
            "interpretation": "The registered run terminated without trustworthy evaluator metrics.",
            "next_step": "Retain the failure as evidence and settle the sprint before review.",
            "host": "test-host",
            "triggers": [],
            "cost": {"gpu_hours": 0.1},
        }
        path = self.write_json("inputs/{}-failure.json".format(experiment_id), result)
        self.cli("result", "record", "--project", str(self.project), "--file", str(path))

    def record_verified_claim(self, claim_id, source_id):
        snapshot = self.project / "research" / "literature" / "sources" / "{}.md".format(
            claim_id
        )
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_text(
            "# Source snapshot {}\n\nVerified bibliographic metadata, protocol notes, and the relevant source-grounded paraphrase.\n".format(
                claim_id
            ),
            encoding="utf-8",
        )
        claim = {
            "claim_id": claim_id,
            "claim": "A controlled prior study reports evidence relevant to intervention X.",
            "source_id": source_id,
            "url": "https://example.org/{}".format(claim_id.lower()),
            "locator": "Section 4 and Table 2",
            "relation": "background",
            "source_type": "primary",
            "verification_status": "verified",
            "evidence": "The source reports controlled paired-seed evidence and describes the evaluation protocol.",
            "source_snapshot_path": str(snapshot.relative_to(self.project)),
        }
        path = self.write_json("inputs/{}-claim.json".format(claim_id), claim)
        self.cli("claim", "record", "--project", str(self.project), "--file", str(path))

    def record_autonomy_decision(self, failed=False, selected_action="ablate"):
        self.record_verified_claim("CLM-A", "doi:10.0000/source-a")
        claim_ids = ["CLM-A"]
        if failed:
            self.record_verified_claim("CLM-B", "doi:10.0000/source-b")
            claim_ids.append("CLM-B")
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        decision_id = status["expected_autonomy_decision_id"]
        prompt = self.project / "inputs" / "{}-prompt.md".format(decision_id)
        binding_lines = [
            "Decision: {}".format(decision_id),
            "Context: {}".format(status["autonomy_decision_context_hash"]),
            "Ledger head: {}".format(status["evidence_ledger_head_hash"]),
        ] + [
            "Trigger result: {}".format(value)
            for value in status["autonomy_decision_result_event_hashes"]
        ]
        if failed:
            binding_lines.append("FORCE_MAX_TURNS")
        prompt.write_text(
            "Review the exact pending research decision and challenge the proposed reversible experiment.\n"
            + "\n".join(binding_lines)
            + "\n",
            encoding="utf-8",
        )
        receipt_path = (
            self.project / "research" / "decisions" / "evidence" / "{}-claude.json".format(decision_id)
        )
        command = [
            sys.executable,
            str(CONSULT_SCRIPT),
            "--root",
            str(self.project),
            "--prompt-file",
            str(prompt),
            "--output",
            str(receipt_path),
            "--adapter",
            str(self.approved_adapter),
            "--decision-id",
            decision_id,
            "--context-hash",
            status["autonomy_decision_context_hash"],
            "--ledger-head-hash",
            status["evidence_ledger_head_hash"],
        ]
        for result_hash in status["autonomy_decision_result_event_hashes"]:
            command.extend(["--result-event-hash", result_hash])
        consultation_run = subprocess.run(
            command,
            cwd=str(PACKAGE_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(28 if failed else 0, consultation_run.returncode, consultation_run.stderr)
        decision = {
            "decision_id": decision_id,
            "context_hash": status["autonomy_decision_context_hash"],
            "reasons": status["autonomy_decision_triggers"],
            "question": "Which reversible experiment best distinguishes the leading mechanism from its strongest alternative?",
            "literature_claim_ids": claim_ids,
            "literature_search_summary": "The search checked primary controlled studies and compared their protocols with the live project setting.",
            "codex_preliminary_view": "Codex favors a mechanism ablation because it offers high information gain without changing the approved charter.",
            "claude_assessment": "Claude independently challenged the causal claim; on failure this field records the classified failure and bounded fallback.",
            "strongest_counterargument": "The observed improvement may be evaluator noise or an interaction unrelated to the proposed mechanism.",
            "synthesis": "The evidence supports a reversible ablation while preserving the baseline, evaluator, seeds, and human-owned scope.",
            "evidence_limitations": "Available studies use adjacent settings, so transfer to this exact dataset remains an inference requiring direct testing.",
            "selected_action": selected_action,
            "next_experiment": "Run one paired-seed mechanism ablation against the frozen baseline and record all guard metrics.",
            "consultation": {"receipt_path": str(receipt_path.relative_to(self.project))},
        }
        if failed:
            decision["fallback_max_gpu_hours"] = 2.0
            decision["fallback_max_wall_hours"] = 1.0
        path = self.write_json("inputs/{}-decision.json".format(decision_id), decision)
        return self.cli("decision", "record", "--project", str(self.project), "--file", str(path), ok=not (failed and selected_action == "scale"))

    def test_init_is_idempotent_without_overwrite(self):
        charter_path = self.project / "research" / "research-charter.json"
        before = charter_path.read_bytes()
        completed = self.cli("init", "--project", str(self.project))
        self.assertIn("already initialized", completed.stdout)
        self.assertEqual(before, charter_path.read_bytes())

    def test_strict_validation_rejects_draft(self):
        completed = self.cli("validate", "--project", str(self.project), "--strict", ok=False)
        self.assertIn("charter.status must be approved", completed.stderr)

    def test_bounded_sprint_review_lifecycle(self):
        self.start_exploratory(every_valid_runs=1)
        self.record_success()
        before_window = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("autonomy_decision_required", before_window["campaign_status"])
        self.assertEqual([], before_window["review_triggers"])
        self.simulate_active_hours(12.1)
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("scheduled_review_required", status["campaign_status"])
        self.assertIn("uninterrupted_window_elapsed", status["review_triggers"])
        second = self.protocol_fixture("E002")
        completed = self.cli(
            "protocol", "record", "--project", str(self.project), "--file", str(second), ok=False
        )
        self.assertIn("Human review required", completed.stderr)
        self.cli(
            "review", "prepare", "--project", str(self.project), "--reason", "uninterrupted_window_elapsed"
        )
        draft_status = json.loads(
            self.cli("status", "--project", str(self.project), "--json").stdout
        )
        self.assertEqual("review_draft", draft_status["campaign_status"])
        self.assertEqual("scheduled", draft_status["review_class"])
        self.assertEqual(
            ["uninterrupted_window_elapsed"], draft_status["review_triggers"]
        )
        packet = self.project / "research" / "reviews" / "R001.md"
        content = packet.read_text(encoding="utf-8").replace(
            "AI_FILL:", "Completed evidence-bounded analysis:"
        )
        packet.write_text(content, encoding="utf-8")
        self.cli("review", "finalize", "--project", str(self.project), "--review", "R001")
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("human_review", status["campaign_status"])
        self.assertEqual("scheduled", status["review_class"])
        self.assertEqual(["uninterrupted_window_elapsed"], status["review_triggers"])
        self.cli(
            "review",
            "decide",
            "--project",
            str(self.project),
            "--review",
            "R001",
            "--decision",
            "continue",
            "--note",
            "Continue within approved direction",
        )
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("ready_for_sprint", status["campaign_status"])
        self.assertEqual("exploratory", status["next_lane"])
        self.cli("validate", "--project", str(self.project), "--strict")
        historical = json.loads(
            self.cli("continuity", "verify", "--project", str(self.project), "--json").stdout
        )
        self.assertTrue(historical["historical_replay"])
        self.assertEqual("S001", historical["sprint_id"])
        self.assertTrue(historical["certificate_valid"])

        # A later witness-mode change must not reinterpret the frozen proof mode
        # or stop semantic verification of the completed sprint.
        self.approve_fixture(every_valid_runs=1, external_continuity=True)
        historical = json.loads(
            self.cli(
                "continuity",
                "verify",
                "--project",
                str(self.project),
                "--sprint-id",
                "S001",
                "--json",
            ).stdout
        )
        self.assertEqual("local-tamper-evident", historical["evidence_level"])
        self.assertTrue(historical["certificate_valid"])

    def test_literature_and_claude_decision_clears_pre_12h_checkpoint(self):
        self.start_exploratory(every_valid_runs=1)
        self.record_success()
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("autonomy_decision_required", status["campaign_status"])
        self.assertEqual([], status["review_triggers"])
        self.record_autonomy_decision()
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("sprint_active", status["campaign_status"])
        self.assertEqual(1, status["autonomy_decision_count"])
        second = self.protocol_fixture("E002", decision_id="D001", decision_action="ablate")
        self.cli("protocol", "record", "--project", str(self.project), "--file", str(second))
        self.simulate_active_hours(12.1)
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("settling_after_streak", status["campaign_status"])
        self.assertEqual(1, status["outstanding_protocol_count"])
        blocked = self.cli(
            "review",
            "prepare",
            "--project",
            str(self.project),
            "--reason",
            "uninterrupted_window_elapsed",
            ok=False,
        )
        self.assertIn("outstanding protocols: E002", blocked.stderr)
        self.record_terminal_failure("E002")
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("scheduled_review_required", status["campaign_status"])
        self.cli(
            "review", "prepare", "--project", str(self.project), "--reason", "uninterrupted_window_elapsed"
        )
        packet = (self.project / "research" / "reviews" / "R001.md").read_text(encoding="utf-8")
        self.assertIn("D001", packet)
        self.assertIn("CLM-A", packet)
        self.assertIn("claude-fable-5", packet)
        self.assertIn("research/decisions/evidence/D001-claude.json", packet)
        self.assertIn("research/literature/sources/CLM-A.md", packet)
        self.assertIn("## Uninterrupted Streak Accounting", packet)
        self.assertIn("research/continuity/certificates/K001.json", packet)
        self.assertIn("## Outstanding Protocol Reservations", packet)
        self.assertIn("E002", packet)
        self.assertIn("| E002 |", packet)

    def test_claude_failure_allows_only_conservative_evidence_backed_fallback(self):
        self.start_exploratory(every_valid_runs=1)
        self.record_success()
        self.record_autonomy_decision(failed=True, selected_action="debug")
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("sprint_active", status["campaign_status"])
        self.assertEqual(1, status["claude_consultation_failure_count"])

    def test_claude_failure_rejects_risky_scale_fallback(self):
        self.start_exploratory(every_valid_runs=1)
        self.record_success()
        completed = self.record_autonomy_decision(failed=True, selected_action="scale")
        self.assertIn("must choose ablate, replicate, or debug", completed.stderr)

    def test_failed_claude_protocol_is_bound_to_action_and_budget(self):
        self.start_exploratory(every_valid_runs=1)
        self.record_success()
        self.record_autonomy_decision(failed=True, selected_action="debug")
        wrong_action = self.protocol_fixture(
            "E002", decision_id="D001", decision_action="ablate", gpu_hours=1.0
        )
        completed = self.cli(
            "protocol", "record", "--project", str(self.project), "--file", str(wrong_action), ok=False
        )
        self.assertIn("decision_action must match", completed.stderr)
        over_budget = self.protocol_fixture(
            "E003", decision_id="D001", decision_action="debug", gpu_hours=2.1
        )
        completed = self.cli(
            "protocol", "record", "--project", str(self.project), "--file", str(over_budget), ok=False
        )
        self.assertIn("fallback limit", completed.stderr)
        bounded = self.protocol_fixture(
            "E004", decision_id="D001", decision_action="debug", gpu_hours=2.0
        )
        self.cli("protocol", "record", "--project", str(self.project), "--file", str(bounded))
        second_child = self.protocol_fixture(
            "E005", decision_id="D001", decision_action="debug", gpu_hours=0.5
        )
        completed = self.cli(
            "protocol", "record", "--project", str(self.project), "--file", str(second_child), ok=False
        )
        self.assertIn("exactly one bounded child protocol", completed.stderr)

    def test_pending_protocols_reserve_global_gpu_budget(self):
        self.start_exploratory(every_valid_runs=5)
        first = self.protocol_fixture("E001", gpu_hours=30.0)
        self.cli("protocol", "record", "--project", str(self.project), "--file", str(first))
        second = self.protocol_fixture("E002", gpu_hours=11.0)
        completed = self.cli(
            "protocol", "record", "--project", str(self.project), "--file", str(second), ok=False
        )
        self.assertIn("approved GPU-hour budget", completed.stderr)

    def test_failed_claude_fallback_caps_wall_budget(self):
        self.start_exploratory(every_valid_runs=1)
        self.record_success()
        self.record_autonomy_decision(failed=True, selected_action="debug")
        protocol = self.protocol_fixture(
            "E002",
            decision_id="D001",
            decision_action="debug",
            gpu_hours=1.0,
            wall_hours=1.1,
        )
        completed = self.cli(
            "protocol", "record", "--project", str(self.project), "--file", str(protocol), ok=False
        )
        self.assertIn("wall budget exceeds the failed-Claude fallback limit", completed.stderr)

    def test_failed_claude_child_result_requires_a_fresh_decision(self):
        self.start_exploratory(every_valid_runs=1)
        self.record_success()
        self.record_autonomy_decision(failed=True, selected_action="debug")
        protocol = self.protocol_fixture(
            "E002", decision_id="D001", decision_action="debug", gpu_hours=1.0
        )
        self.cli("protocol", "record", "--project", str(self.project), "--file", str(protocol))
        result = {
            "experiment_id": "E002",
            "status": "crash",
            "conclusion": "invalid",
            "interpretation": "The single authorized diagnostic crashed before evaluator output.",
            "next_step": "Use a fresh evidence-bound decision before any further protocol.",
            "host": "test-host",
            "triggers": [],
            "cost": {"gpu_hours": 0.2},
        }
        result_path = self.write_json("inputs/E002-fallback-result.json", result)
        self.cli("result", "record", "--project", str(self.project), "--file", str(result_path))
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("autonomy_decision_required", status["campaign_status"])
        self.assertIn("fallback_result_ready", status["autonomy_decision_triggers"])

    def test_consult_wrapper_writes_adapter_bound_receipt(self):
        decision_id = "D001"
        context_hash = "a" * 64
        ledger_hash = "b" * 64
        result_hash = "c" * 64
        prompt = self.project / "inputs" / "consult-prompt.md"
        prompt.parent.mkdir(parents=True, exist_ok=True)
        prompt.write_text(
            "Review this bounded research decision without editing files.\n{}\n{}\n{}\n{}\n".format(
                decision_id, context_hash, ledger_hash, result_hash
            ),
            encoding="utf-8",
        )
        adapter = self.project / "inputs" / "fake-ask-claude.py"
        adapter.write_text(
            "import json, sys\n"
            "print('Claude recommends a reversible ablation and an explicit falsification check before scaling.')\n"
            "print('[ask-claude metadata] ' + json.dumps({"
            "'requested_model': 'claude-fable-5', 'requested_effort': 'max', "
            "'primary_models': ['claude-fable-5'], "
            "'models_used': ['claude-fable-5', 'claude-haiku-4-5'], 'attempts': 1}), file=sys.stderr)\n",
            encoding="utf-8",
        )
        receipt = self.project / "research" / "decisions" / "evidence" / "wrapper.json"
        completed = subprocess.run(
            [
                sys.executable,
                str(CONSULT_SCRIPT),
                "--root",
                str(self.project),
                "--prompt-file",
                str(prompt),
                "--output",
                str(receipt),
                "--adapter",
                str(adapter),
                "--decision-id",
                decision_id,
                "--context-hash",
                context_hash,
                "--ledger-head-hash",
                ledger_hash,
                "--result-event-hash",
                result_hash,
            ],
            cwd=str(PACKAGE_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        value = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual("success", value["status"])
        self.assertEqual(self.file_hash(adapter), value["adapter_sha256"])
        self.assertEqual(self.file_hash(prompt), value["prompt_sha256"])
        self.assertEqual("claude-fable-5", value["adapter_reported_requested_model"])
        second = subprocess.run(
            [
                sys.executable,
                str(CONSULT_SCRIPT),
                "--root",
                str(self.project),
                "--prompt-file",
                str(prompt),
                "--output",
                str(receipt),
                "--adapter",
                str(adapter),
                "--decision-id",
                decision_id,
                "--context-hash",
                context_hash,
                "--ledger-head-hash",
                ledger_hash,
                "--result-event-hash",
                result_hash,
            ],
            cwd=str(PACKAGE_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(0, second.returncode)
        self.assertIn("already exists", second.stderr)

    def test_recorded_claude_receipt_tampering_is_detected(self):
        self.start_exploratory(every_valid_runs=1)
        self.record_success()
        self.record_autonomy_decision()
        receipt = self.project / "research" / "decisions" / "evidence" / "D001-claude.json"
        value = json.loads(receipt.read_text(encoding="utf-8"))
        value["response"] += " Tampered after decision recording."
        receipt.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        completed = self.cli("status", "--project", str(self.project), "--json", ok=False)
        self.assertIn("Recorded evidence integrity failure", completed.stderr)

    def test_claude_receipt_replay_after_new_result_is_rejected(self):
        self.start_exploratory(every_valid_runs=1)
        self.record_success()
        self.record_autonomy_decision()
        protocol = self.protocol_fixture("E002", decision_id="D001", decision_action="ablate")
        self.cli("protocol", "record", "--project", str(self.project), "--file", str(protocol))
        result = {
            "experiment_id": "E002",
            "status": "crash",
            "conclusion": "invalid",
            "interpretation": "The bounded child crashed before producing evaluator metrics.",
            "next_step": "Use the new failure evidence to select a different bounded diagnostic.",
            "host": "test-host",
            "triggers": ["pivot_proposed"],
            "cost": {"gpu_hours": 0.2},
        }
        result_path = self.write_json("inputs/E002-result.json", result)
        self.cli("result", "record", "--project", str(self.project), "--file", str(result_path))
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("D002", status["expected_autonomy_decision_id"])
        decision = {
            "decision_id": "D002",
            "context_hash": status["autonomy_decision_context_hash"],
            "reasons": status["autonomy_decision_triggers"],
            "question": "Which bounded diagnostic should follow the newly recorded child experiment crash?",
            "literature_claim_ids": ["CLM-A"],
            "literature_search_summary": "The current source snapshot was rechecked against the new crash and its live protocol context.",
            "codex_preliminary_view": "Codex favors a smaller diagnostic that isolates the crash without altering the approved scope.",
            "claude_assessment": "This intentionally points to the old consultation receipt to test that stale advice cannot be replayed.",
            "strongest_counterargument": "The crash may be transient infrastructure noise rather than evidence about the proposed mechanism.",
            "synthesis": "A fresh consultation is required because the old receipt predates and does not cover the E002 crash evidence.",
            "evidence_limitations": "The crash has no evaluator metrics and supports only a diagnostic, not a scientific conclusion.",
            "selected_action": "debug",
            "next_experiment": "Run one smaller diagnostic with the same evaluator and record the complete failure surface.",
            "consultation": {"receipt_path": "research/decisions/evidence/D001-claude.json"},
        }
        path = self.write_json("inputs/D002-replay.json", decision)
        completed = self.cli(
            "decision", "record", "--project", str(self.project), "--file", str(path), ok=False
        )
        self.assertIn("different decision_id", completed.stderr)

    def test_early_arbitrary_human_review_is_rejected(self):
        self.start_exploratory(every_valid_runs=5)
        completed = self.cli(
            "review", "prepare", "--project", str(self.project), "--reason", "periodic", ok=False
        )
        self.assertIn("not due before one certified uninterrupted 12-hour streak", completed.stderr)

    def test_early_human_review_requires_external_authorization_when_configured(self):
        self.start_exploratory(
            every_valid_runs=5, external_human_authorization=True
        )
        denied = self.cli(
            "review",
            "prepare",
            "--project",
            str(self.project),
            "--reason",
            "human_request",
            ok=False,
        )
        self.assertIn("requires an external human authorization artifact", denied.stderr)
        self.cli(
            "review",
            "prepare",
            "--project",
            str(self.project),
            "--reason",
            "human_request",
            "--authorization",
            str(self.human_authorization),
        )
        packet = self.project / "research" / "reviews" / "R001.md"
        self.assertIn("Review class: `human_requested`", packet.read_text(encoding="utf-8"))

    def test_contract_change_cannot_weaken_frozen_human_authorization(self):
        self.start_exploratory(
            every_valid_runs=5, external_human_authorization=True
        )
        contract = self.read_json("research/eval-contract.json")
        contract["human_authorization"] = {
            "mode": "policy-only",
            "verifier_command": [],
            "verifier_sha256": None,
            "notes": "Unapproved attempt to weaken the active sprint policy.",
        }
        self.write_json("research/eval-contract.json", contract)
        denied = self.cli(
            "review",
            "prepare",
            "--project",
            str(self.project),
            "--reason",
            "human_request",
            ok=False,
        )
        self.assertIn("requires an external human authorization artifact", denied.stderr)

    def test_twelve_active_hour_boundary_without_results(self):
        self.start_exploratory(every_valid_runs=5)
        self.simulate_active_hours(11.99)
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("sprint_active", status["campaign_status"])
        self.simulate_active_hours(12.01)
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("scheduled_review_required", status["campaign_status"])
        self.assertIn("uninterrupted_window_elapsed", status["review_triggers"])

    def test_disconnected_six_hour_streaks_never_trigger_review(self):
        self.start_exploratory(every_valid_runs=5)
        offsets = list(range(10, 361, 10)) + list(range(380, 741, 10))
        self.inject_heartbeat_offsets(740, offsets)
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("sprint_active", status["campaign_status"])
        self.assertAlmostEqual(12.0, status["total_credited_hours_diagnostic"], places=4)
        self.assertAlmostEqual(6.0, status["continuous_streak_hours"], places=4)
        self.assertEqual(1, status["continuity_break_count"])
        self.assertEqual([], status["review_triggers"])
        completed = self.cli(
            "continuity", "certify", "--project", str(self.project), ok=False
        )
        self.assertIn("No single uninterrupted 12-hour streak", completed.stderr)

    def test_heartbeat_gap_cap_is_inclusive_and_cap_plus_one_resets(self):
        self.start_exploratory(every_valid_runs=5)
        self.inject_heartbeat_offsets(15, [15])
        exact = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertAlmostEqual(0.25, exact["continuous_streak_hours"], places=4)
        self.assertEqual(0, exact["continuity_break_count"])
        self.inject_heartbeat_offsets(901 / 60.0, [901 / 60.0])
        over = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual(0.0, over["continuous_streak_hours"])
        self.assertEqual(1, over["continuity_break_count"])
        self.assertEqual("heartbeat_gap_exceeded", over["latest_continuity_break"]["reason"])

    def test_exact_uninterrupted_boundary_requires_full_43200_seconds(self):
        self.start_exploratory(every_valid_runs=5)
        almost = list(range(10, 711, 10)) + [719 + 59 / 60.0]
        self.inject_heartbeat_offsets(719 + 59 / 60.0, almost)
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("sprint_active", status["campaign_status"])
        self.assertFalse(status["qualifying_streak_ready"])
        self.simulate_continuous_hours(12.0)
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("scheduled_review_required", status["campaign_status"])
        self.assertTrue(status["qualifying_streak_ready"])
        certificate = self.read_json(status["continuity_certificate_path"])
        self.assertEqual(43200.0, certificate["qualifying_streak"]["credited_seconds"])

    def test_open_stale_gap_resets_current_streak_before_resume(self):
        self.start_exploratory(every_valid_runs=5)
        self.inject_heartbeat_offsets(120, list(range(10, 61, 10)))
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertFalse(status["continuity_in_progress"])
        self.assertEqual(0.0, status["continuous_streak_hours"])
        self.assertAlmostEqual(1.0, status["longest_streak_hours"], places=4)
        self.assertEqual(1, status["continuity_break_count"])
        self.assertAlmostEqual(12.0, status["hours_until_human_review"], places=4)

    def test_completed_streak_remains_review_ready_after_later_staleness(self):
        self.start_exploratory(every_valid_runs=5)
        self.inject_heartbeat_offsets(780, list(range(10, 721, 10)))
        self.cli("continuity", "certify", "--project", str(self.project))
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("scheduled_review_required", status["campaign_status"])
        self.assertFalse(status["continuity_in_progress"])
        self.assertEqual(0.0, status["continuous_streak_hours"])
        self.assertEqual(0.0, status["hours_until_human_review"])

    def test_non_monotonic_heartbeat_is_an_integrity_failure(self):
        self.start_exploratory(every_valid_runs=5)
        self.inject_heartbeat_offsets(10, [10, 5])
        completed = self.cli("status", "--project", str(self.project), "--json", ok=False)
        self.assertIn("non-monotonic", completed.stderr)

    def test_local_certificate_is_explicitly_unauthenticated_and_tamper_evident(self):
        self.start_exploratory(every_valid_runs=5)
        self.simulate_continuous_hours(12.0)
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        certificate_path = self.project / status["continuity_certificate_path"]
        certificate = json.loads(certificate_path.read_text(encoding="utf-8"))
        self.assertEqual("local-tamper-evident", certificate["proof_mode"])
        self.assertFalse(certificate["timing_authenticated"])
        self.assertFalse(certificate["work_scope_attested"])
        self.assertFalse(certificate["goal_identity_authenticated"])
        self.assertIn("does not authenticate timing", certificate["claim_boundary"])
        self.assertIn("Goal or actor identity", certificate["claim_boundary"])
        verified = json.loads(
            self.cli("continuity", "verify", "--project", str(self.project), "--json").stdout
        )
        self.assertTrue(verified["certificate_valid"])
        self.assertFalse(verified["timing_authenticated"])
        certificate["qualifying_streak"]["credited_seconds"] += 1
        certificate_path.write_text(json.dumps(certificate, indent=2) + "\n", encoding="utf-8")
        completed = self.cli("status", "--project", str(self.project), "--json", ok=False)
        self.assertIn("recorded file changed after append", completed.stderr)

    def test_heartbeat_evidence_prefix_tampering_is_detected(self):
        self.start_exploratory(every_valid_runs=5)
        evidence = self.project / "runs" / "live.log"
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text("AAAA\n", encoding="utf-8")
        self.cli(
            "activity",
            "heartbeat",
            "--project",
            str(self.project),
            "--kind",
            "monitoring",
            "--note",
            "Monitoring the registered run and checking its current progress.",
            "--evidence",
            str(evidence),
        )
        evidence.write_text("BBBB\n", encoding="utf-8")
        completed = self.cli("status", "--project", str(self.project), "--json", ok=False)
        self.assertIn("evidence prefix changed", completed.stderr)

    def test_missing_heartbeat_evidence_path_is_rejected(self):
        self.start_exploratory(every_valid_runs=5)
        completed = self.cli(
            "activity",
            "heartbeat",
            "--project",
            str(self.project),
            "--kind",
            "analysis",
            "--note",
            "Analyzing current results against the frozen metrics and guard rules.",
            "--evidence",
            "runs/missing.log",
            ok=False,
        )
        self.assertIn("Missing heartbeat evidence", completed.stderr)

    def test_goal_bound_sprint_requires_goal_id_on_every_heartbeat(self):
        self.approve_fixture(every_valid_runs=5)
        self.cli(
            "sprint",
            "start",
            "--project",
            str(self.project),
            "--lane",
            "exploratory",
            "--goal-id",
            "goal-test-001",
        )
        evidence = self.project / "runs" / "goal-bound.log"
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text("live goal-bound work\n", encoding="utf-8")
        missing = self.cli(
            "activity",
            "heartbeat",
            "--project",
            str(self.project),
            "--kind",
            "monitoring",
            "--note",
            "Monitoring work that is explicitly bound to the active Codex Goal.",
            "--evidence",
            str(evidence),
            ok=False,
        )
        self.assertIn("must repeat the active sprint Goal ID", missing.stderr)
        self.cli(
            "activity",
            "heartbeat",
            "--project",
            str(self.project),
            "--goal-id",
            "goal-test-001",
            "--kind",
            "monitoring",
            "--note",
            "Monitoring work that is explicitly bound to the active Codex Goal.",
            "--evidence",
            str(evidence),
        )
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertTrue(status["goal_bound"])
        self.assertFalse(status["continuity_goal_identity_authenticated"])

    def test_external_work_witness_produces_authenticated_certificate(self):
        self.start_exploratory(every_valid_runs=5, external_continuity=True)
        self.append_external_continuous_heartbeats()
        self.cli("continuity", "certify", "--project", str(self.project))
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("scheduled_review_required", status["campaign_status"])
        self.assertEqual("external-authenticated", status["continuity_evidence_level"])
        self.assertTrue(status["continuity_timing_authenticated"])
        self.assertTrue(status["continuity_work_scope_attested"])
        self.assertFalse(status["continuity_goal_identity_authenticated"])
        certificate = self.read_json(status["continuity_certificate_path"])
        self.assertTrue(certificate["timing_authenticated"])
        self.assertTrue(certificate["work_scope_attested"])
        self.assertFalse(certificate["goal_identity_authenticated"])
        self.assertIn("Goal and actor identity remain unauthenticated", certificate["claim_boundary"])
        self.assertEqual(73, len(certificate["qualifying_streak"]["attestation_receipt_hashes"]))
        verified = json.loads(
            self.cli("continuity", "verify", "--project", str(self.project), "--json").stdout
        )
        self.assertTrue(verified["certificate_valid"])
        self.assertTrue(verified["timing_authenticated"])

    def test_external_receipt_is_reverse_bound_to_heartbeat_payload(self):
        self.start_exploratory(every_valid_runs=5, external_continuity=True)
        self.append_external_continuous_heartbeats()
        ledger = self.project / "research" / "ledger" / "events.jsonl"
        events = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line]
        events[-1]["payload"]["note"] = "Locally substituted work description after external attestation."
        events[-1].pop("event_hash", None)
        events[-1]["event_hash"] = self.canonical_hash(events[-1])
        ledger.write_text(
            "".join(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n" for event in events),
            encoding="utf-8",
        )
        completed = self.cli(
            "continuity", "certify", "--project", str(self.project), ok=False
        )
        self.assertIn("request does not match event note", completed.stderr)

    def test_duplicate_sprint_start_cannot_reset_a_continuity_chain(self):
        self.start_exploratory(every_valid_runs=5)
        ledger = self.project / "research" / "ledger" / "events.jsonl"
        events = [
            json.loads(line)
            for line in ledger.read_text(encoding="utf-8").splitlines()
            if line
        ]
        duplicate = {
            "seq": len(events) + 1,
            "timestamp": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
            "event_type": "sprint_started",
            "payload": dict(events[-1]["payload"]),
            "prev_hash": events[-1]["event_hash"],
        }
        duplicate["event_hash"] = self.canonical_hash(duplicate)
        events.append(duplicate)
        ledger.write_text(
            "".join(
                json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n"
                for event in events
            ),
            encoding="utf-8",
        )
        completed = self.cli("status", "--project", str(self.project), "--json", ok=False)
        self.assertIn("more than one start for sprint S001", completed.stderr)

    def test_external_verifier_drift_blocks_start_without_ledger_mutation(self):
        self.approve_fixture(every_valid_runs=5, external_continuity=True)
        ledger = self.project / "research" / "ledger" / "events.jsonl"
        before = ledger.read_bytes()
        self.continuity_verifier.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.continuity_verifier.chmod(0o755)
        completed = self.cli(
            "sprint", "start", "--project", str(self.project), "--lane", "exploratory", ok=False
        )
        self.assertIn("verifier executable changed", completed.stderr)
        self.assertEqual(before, ledger.read_bytes())

    def test_frozen_snapshot_content_must_match_approved_semantic_hash(self):
        self.approve_fixture(every_valid_runs=5, external_continuity=True)
        ledger = self.project / "research" / "ledger" / "events.jsonl"
        events = [
            json.loads(line)
            for line in ledger.read_text(encoding="utf-8").splitlines()
            if line
        ]
        approval = next(
            event for event in events if event["event_type"] == "charter_approved"
        )
        original = self.read_json(approval["payload"]["charter_snapshot_path"])
        original["autonomy_policy"]["human_review_after_continuous_hours"] = 0.01
        substituted = self.write_json(
            "research/approvals/charters/substituted.json", original
        )
        approval["payload"]["charter_snapshot_path"] = str(
            substituted.relative_to(self.project)
        )
        approval["payload"]["charter_snapshot_hash"] = self.file_hash(substituted)
        previous = "GENESIS"
        for index, event in enumerate(events, 1):
            event["seq"] = index
            event["prev_hash"] = previous
            event.pop("event_hash", None)
            event["event_hash"] = self.canonical_hash(event)
            previous = event["event_hash"]
        ledger.write_text(
            "".join(
                json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n"
                for event in events
            ),
            encoding="utf-8",
        )
        before = ledger.read_bytes()
        completed = self.cli(
            "sprint", "start", "--project", str(self.project), "--lane", "exploratory", ok=False
        )
        self.assertIn("snapshot content does not match its frozen semantic hash", completed.stderr)
        self.assertEqual(before, ledger.read_bytes())

    def test_external_verifier_and_parser_must_use_the_same_bytes(self):
        self.approve_fixture(every_valid_runs=5, external_continuity=True)
        marker = self.project / "research-tools" / "swap-continuity-receipt.json"
        marker.write_text('{"substituted": true}\n', encoding="utf-8")
        ledger = self.project / "research" / "ledger" / "events.jsonl"
        before = ledger.read_bytes()
        completed = self.cli(
            "sprint", "start", "--project", str(self.project), "--lane", "exploratory", ok=False
        )
        self.assertIn("Continuity receipt changed during verification", completed.stderr)
        self.assertEqual(before, ledger.read_bytes())

    def test_external_modes_reject_interpreter_and_noop_verifiers(self):
        self.approve_fixture(every_valid_runs=5)
        verifier_script = self.project / "research-tools" / "mutable-verifier.py"
        verifier_script.write_text("raise SystemExit(0)\n", encoding="utf-8")
        for command in (
            [sys.executable, str(verifier_script), "{receipt}"],
            ["/usr/bin/true", "{receipt}"],
        ):
            with self.subTest(command=command[0]):
                contract = self.read_json("research/eval-contract.json")
                contract["mode"] = "external"
                contract["receipt_verifier_command"] = command
                contract["receipt_verifier_sha256"] = self.file_hash(
                    Path(command[0]).resolve()
                )
                self.write_json("research/eval-contract.json", contract)
                completed = self.cli(
                    "validate", "--project", str(self.project), "--strict", ok=False
                )
                self.assertIn(
                    "not an interpreter or generic command", completed.stderr
                )

    def test_external_evaluator_verifier_drift_is_an_integrity_failure(self):
        self.approve_fixture(every_valid_runs=5, external=True)
        self.receipt_verifier.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.receipt_verifier.chmod(0o755)
        completed = self.cli("status", "--project", str(self.project), "--json", ok=False)
        self.assertIn("external evaluator verifier executable changed", completed.stderr)

    def test_human_authorization_verifier_drift_is_an_integrity_failure(self):
        self.approve_fixture(
            every_valid_runs=5, external_human_authorization=True
        )
        self.human_authorization_verifier.write_text(
            "#!/bin/sh\nexit 0\n", encoding="utf-8"
        )
        self.human_authorization_verifier.chmod(0o755)
        completed = self.cli("status", "--project", str(self.project), "--json", ok=False)
        self.assertIn("human authorization verifier executable changed", completed.stderr)

    def test_orphaned_certificate_file_is_quarantined_and_recovered(self):
        self.start_exploratory(every_valid_runs=5)
        self.simulate_continuous_hours(12.0, certify=False)
        orphan = self.project / "research" / "continuity" / "certificates" / "K001.json"
        orphan.write_text('{"orphaned": true}\n', encoding="utf-8")
        self.cli("continuity", "certify", "--project", str(self.project))
        certificate = self.read_json("research/continuity/certificates/K001.json")
        self.assertEqual("K001", certificate["certificate_id"])
        quarantined = list(
            (self.project / ".research-runtime" / "orphaned-artifacts").glob("K001.json-*")
        )
        self.assertEqual(1, len(quarantined))

    def test_orphaned_external_start_artifacts_are_quarantined_and_recovered(self):
        self.approve_fixture(every_valid_runs=5, external_continuity=True)
        request = self.project / "research" / "continuity" / "requests" / "S001-000000-start.json"
        receipt = self.project / "research" / "continuity" / "receipts" / "S001-000000-start.json"
        request.write_text('{"orphaned": "request"}\n', encoding="utf-8")
        receipt.write_text('{"orphaned": "receipt"}\n', encoding="utf-8")
        self.cli("sprint", "start", "--project", str(self.project), "--lane", "exploratory")
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("sprint_active", status["campaign_status"])
        quarantined = list(
            (self.project / ".research-runtime" / "orphaned-artifacts").glob(
                "S001-000000-start.json-*"
            )
        )
        self.assertEqual(2, len(quarantined))

    def test_idle_wall_clock_does_not_count_as_active_autonomy(self):
        self.start_exploratory(every_valid_runs=5)
        self.age_wall_clock_without_activity(24.0)
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("sprint_active", status["campaign_status"])
        self.assertLess(status["continuous_streak_hours"], 0.01)

    def test_activity_heartbeat_requires_evidence(self):
        self.start_exploratory(every_valid_runs=5)
        completed = self.cli(
            "activity",
            "heartbeat",
            "--project",
            str(self.project),
            "--kind",
            "analysis",
            "--note",
            "Actively checking the latest experiment metrics and logs.",
            ok=False,
        )
        self.assertIn("requires at least one concrete evidence reference", completed.stderr)

    def test_total_run_budget_remains_an_immediate_hard_boundary(self):
        self.start_exploratory(every_valid_runs=5, max_valid_runs=1)
        self.record_success()
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("exceptional_boundary", status["campaign_status"])
        self.assertEqual("exceptional", status["review_class"])
        self.assertIn("valid_run_budget_exhausted", status["review_triggers"])

    def test_charter_change_during_sprint_blocks_new_protocol(self):
        self.start_exploratory(every_valid_runs=5)
        charter = self.read_json("research/research-charter.json")
        charter["mission"] = "Changed without a new human approval event."
        self.write_json("research/research-charter.json", charter)
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("charter_changed", status["campaign_status"])
        protocol = self.protocol_fixture()
        completed = self.cli(
            "protocol", "record", "--project", str(self.project), "--file", str(protocol), ok=False
        )
        self.assertIn("charter_changed", completed.stderr)
        self.cli("review", "prepare", "--project", str(self.project), "--reason", "human_request")
        packet = (self.project / "research" / "reviews" / "R001.md").read_text(encoding="utf-8")
        self.assertIn("Test a reproducible research workflow.", packet)
        self.assertNotIn("Changed without a new human approval event.", packet)

    def test_ledger_tampering_is_detected(self):
        ledger = self.project / "research" / "ledger" / "events.jsonl"
        text = ledger.read_text(encoding="utf-8")
        ledger.write_text(text.replace("project_initialized", "project_corrupted", 1), encoding="utf-8")
        completed = self.cli("validate", "--project", str(self.project), ok=False)
        self.assertIn("Ledger hash mismatch", completed.stderr)

    def test_recorded_protocol_tampering_blocks_state_transitions(self):
        self.start_exploratory(every_valid_runs=5)
        protocol = self.protocol_fixture()
        self.cli("protocol", "record", "--project", str(self.project), "--file", str(protocol))
        stored = self.read_json("research/experiments/E001/protocol.json")
        stored["lane"] = "confirmatory"
        self.write_json("research/experiments/E001/protocol.json", stored)
        completed = self.cli("status", "--project", str(self.project), "--json", ok=False)
        self.assertIn("Recorded evidence integrity failure", completed.stderr)

    def test_eval_contract_change_requires_reapproval(self):
        self.approve_fixture(every_valid_runs=5, external=True)
        contract = self.read_json("research/eval-contract.json")
        contract["evaluator_version"] = "tampered-version"
        self.write_json("research/eval-contract.json", contract)
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("eval_contract_changed", status["campaign_status"])
        completed = self.cli(
            "sprint", "start", "--project", str(self.project), "--lane", "exploratory", ok=False
        )
        self.assertIn("eval_contract_changed", completed.stderr)

    def test_changed_human_approved_claude_adapter_blocks_sprint(self):
        self.approve_fixture(every_valid_runs=5)
        self.approved_adapter.write_text(
            self.approved_adapter.read_text(encoding="utf-8") + "\n# changed after approval\n",
            encoding="utf-8",
        )
        completed = self.cli(
            "sprint", "start", "--project", str(self.project), "--lane", "exploratory", ok=False
        )
        self.assertIn("adapter hash does not match", completed.stderr)

    def test_consult_wrapper_rejects_unapproved_adapter_in_approved_project(self):
        self.approve_fixture(every_valid_runs=5)
        context_hash, ledger_hash, result_hash = "a" * 64, "b" * 64, "c" * 64
        prompt = self.project / "inputs" / "unapproved-adapter-prompt.md"
        prompt.parent.mkdir(parents=True, exist_ok=True)
        prompt.write_text(
            "D001\n{}\n{}\n{}\n".format(context_hash, ledger_hash, result_hash),
            encoding="utf-8",
        )
        unapproved = self.project / "inputs" / "unapproved.py"
        unapproved.write_text("print('should never run')\n", encoding="utf-8")
        receipt = self.project / "research" / "decisions" / "evidence" / "unapproved.json"
        completed = subprocess.run(
            [
                sys.executable,
                str(CONSULT_SCRIPT),
                "--root",
                str(self.project),
                "--prompt-file",
                str(prompt),
                "--output",
                str(receipt),
                "--adapter",
                str(unapproved),
                "--decision-id",
                "D001",
                "--context-hash",
                context_hash,
                "--ledger-head-hash",
                ledger_hash,
                "--result-event-hash",
                result_hash,
            ],
            cwd=str(PACKAGE_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(0, completed.returncode)
        self.assertIn("does not match the human-approved charter path", completed.stderr)
        self.assertFalse(receipt.exists())

    def test_finalized_review_tampering_blocks_human_decision(self):
        self.start_exploratory(every_valid_runs=1)
        self.record_success()
        self.cli("review", "prepare", "--project", str(self.project), "--reason", "human_request")
        packet = self.project / "research" / "reviews" / "R001.md"
        packet.write_text(
            packet.read_text(encoding="utf-8").replace("AI_FILL:", "Completed evidence analysis:"),
            encoding="utf-8",
        )
        self.cli("review", "finalize", "--project", str(self.project), "--review", "R001")
        packet.write_text(packet.read_text(encoding="utf-8") + "\nTampered after finalization.\n", encoding="utf-8")
        completed = self.cli(
            "review",
            "decide",
            "--project",
            str(self.project),
            "--review",
            "R001",
            "--decision",
            "continue",
            "--note",
            "Should be rejected",
            ok=False,
        )
        self.assertIn("Recorded evidence integrity failure", completed.stderr)

    def test_recorded_claim_tampering_is_detected(self):
        snapshot = self.project / "research" / "literature" / "sources" / "CLM-001.md"
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_text("# Source snapshot\n\nTable 2 and its protocol metadata.\n", encoding="utf-8")
        claim = {
            "claim_id": "CLM-001",
            "claim": "Method X improves the reported benchmark under protocol Y.",
            "source_id": "doi:10.0000/example",
            "url": "https://example.org/paper",
            "locator": "Table 2",
            "relation": "support",
            "source_type": "primary",
            "verification_status": "verified",
            "evidence": "Table 2 reports the paired result under protocol Y.",
            "source_snapshot_path": str(snapshot.relative_to(self.project)),
        }
        claim_path = self.write_json("inputs/claim.json", claim)
        self.cli("claim", "record", "--project", str(self.project), "--file", str(claim_path))
        claims = self.project / "research" / "literature" / "claims.jsonl"
        claims.write_text(claims.read_text(encoding="utf-8").replace("improves", "degrades"), encoding="utf-8")
        completed = self.cli("validate", "--project", str(self.project), ok=False)
        self.assertIn("recorded claim changed after append", completed.stderr)

    def test_recorded_source_snapshot_tampering_is_detected(self):
        self.record_verified_claim("CLM-SNAPSHOT", "doi:10.0000/snapshot")
        snapshot = self.project / "research" / "literature" / "sources" / "CLM-SNAPSHOT.md"
        snapshot.write_text(snapshot.read_text(encoding="utf-8") + "\nTampered.\n", encoding="utf-8")
        completed = self.cli("validate", "--project", str(self.project), ok=False)
        self.assertIn("recorded file changed after append", completed.stderr)

    def test_parallel_mutations_keep_ledger_consistent(self):
        claim_paths = []
        for index in (1, 2):
            claim_paths.append(
                self.write_json(
                    "inputs/claim-{}.json".format(index),
                    {
                        "claim_id": "CLM-{:03d}".format(index),
                        "claim": "Pending claim {}.".format(index),
                        "source_id": "source-{}".format(index),
                        "url": "https://example.org/{}".format(index),
                        "locator": "Section {}".format(index),
                        "relation": "background",
                        "source_type": "primary",
                        "verification_status": "pending",
                    },
                )
            )
        processes = [
            subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPT),
                    "claim",
                    "record",
                    "--project",
                    str(self.project),
                    "--file",
                    str(path),
                ],
                cwd=str(PACKAGE_ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for path in claim_paths
        ]
        for process in processes:
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(0, process.returncode, "stdout:\n{}\nstderr:\n{}".format(stdout, stderr))
        self.cli("validate", "--project", str(self.project))
        claims = (self.project / "research" / "literature" / "claims.jsonl").read_text(encoding="utf-8")
        self.assertEqual(2, len([line for line in claims.splitlines() if line]))

    def test_development_results_cannot_conclude(self):
        self.start_exploratory(every_valid_runs=1)
        self.record_success()
        self.cli("review", "prepare", "--project", str(self.project), "--reason", "human_request")
        packet = self.project / "research" / "reviews" / "R001.md"
        packet.write_text(
            packet.read_text(encoding="utf-8").replace("AI_FILL:", "Completed analysis:"),
            encoding="utf-8",
        )
        self.cli("review", "finalize", "--project", str(self.project), "--review", "R001")
        completed = self.cli(
            "review",
            "decide",
            "--project",
            str(self.project),
            "--review",
            "R001",
            "--decision",
            "conclude",
            "--note",
            "Try to conclude",
            ok=False,
        )
        self.assertIn("trusted confirmatory evidence", completed.stderr)

    def test_protected_evaluator_change_triggers_integrity_gate(self):
        self.start_exploratory(every_valid_runs=5, external=True, protected=True)
        evaluator = self.project / "scripts" / "evaluate.py"
        evaluator.write_text("print('tampered evaluator')\n", encoding="utf-8")
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("integrity_alert", status["campaign_status"])
        protocol = self.protocol_fixture()
        completed = self.cli(
            "protocol", "record", "--project", str(self.project), "--file", str(protocol), ok=False
        )
        self.assertIn("integrity_alert", completed.stderr)

    def test_external_confirmatory_evidence_can_conclude(self):
        self.start_exploratory(every_valid_runs=5, external=True)
        self.cli("review", "prepare", "--project", str(self.project), "--reason", "human_request")
        packet = self.project / "research" / "reviews" / "R001.md"
        packet.write_text(
            packet.read_text(encoding="utf-8").replace("AI_FILL:", "Completed analysis:"),
            encoding="utf-8",
        )
        self.cli("review", "finalize", "--project", str(self.project), "--review", "R001")
        self.cli(
            "review",
            "decide",
            "--project",
            str(self.project),
            "--review",
            "R001",
            "--decision",
            "confirm",
            "--note",
            "Human approved confirmatory evaluation",
        )
        self.cli("sprint", "start", "--project", str(self.project), "--lane", "confirmatory")
        protocol = {
            "experiment_id": "C001",
            "hypothesis_id": "H001",
            "parent_experiment_id": None,
            "decision_id": None,
            "decision_action": None,
            "lane": "confirmatory",
            "hypothesis": "Intervention X improves P.",
            "mechanism": "X changes the relevant representation.",
            "prediction": "P exceeds 0.72 while G remains at least 0.90.",
            "falsifier": "P remains below 0.72 or G drops below 0.90.",
            "single_change": "Confirm intervention X without adaptation.",
            "baseline_run_id": "BASELINE-001",
            "code_commit": "cdefab3",
            "config_hash": "sha256:c001-config",
            "data_hash": "sha256:data-v1",
            "evaluator_id": "test-evaluator",
            "seeds": [101, 102, 103],
            "command": ["python3", "train.py", "--config", "c001.json"],
            "abort_rules": ["NaN loss"],
            "budget": {"gpu_hours": 2.0, "wall_hours": 1.0},
        }
        protocol_path = self.write_json("inputs/C001-protocol.json", protocol)
        self.cli("protocol", "record", "--project", str(self.project), "--file", str(protocol_path))
        analysis = self.project / "inputs" / "C001-analysis.md"
        analysis.write_text("# Confirmatory Analysis\n\nAll gates pass.\n", encoding="utf-8")
        result = {
            "experiment_id": "C001",
            "status": "completed",
            "conclusion": "supported",
            "interpretation": "Trusted confirmatory metrics pass all gates.",
            "next_step": "Human may conclude.",
            "analysis_path": str(analysis.relative_to(self.project)),
            "artifacts": ["runs/C001/metrics.json"],
            "host": "test-host",
            "triggers": [],
            "cost": {"gpu_hours": 1.0},
        }
        result_path = self.write_json("inputs/C001-result.json", result)
        artifact = self.project / "runs" / "C001" / "metrics.json"
        artifact.parent.mkdir(parents=True)
        artifact.write_text('{"confirm": true}\n', encoding="utf-8")
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        receipt = {
            "receipt_id": "RCPT-C001",
            "experiment_id": "C001",
            "evaluator_id": "test-evaluator",
            "evaluator_version": "1",
            "charter_hash": status["charter_hash"],
            "eval_contract_hash": status["eval_contract_hash"],
            "lane": "confirmatory",
            "metrics": {
                "primary_metric": {
                    "values": [0.73, 0.74, 0.73],
                    "seed_values": {"101": 0.73, "102": 0.74, "103": 0.73},
                },
                "guard_metric": {
                    "values": [0.91, 0.92, 0.91],
                    "seed_values": {"101": 0.91, "102": 0.92, "103": 0.91},
                },
            },
            "cost": {"gpu_hours": 1.0},
            "artifact_manifest_hash": self.canonical_hash(
                [{"path": "runs/C001/metrics.json", "sha256": self.file_hash(artifact), "exists": True}]
            ),
            "baseline_run_id": "BASELINE-001",
            "protocol_hash": self.file_hash(protocol_path),
            "statistical_rule_hash": self.canonical_hash(
                "Report paired-seed mean, standard deviation, and bootstrap CI."
            ),
            "issued_at": "2026-07-13T00:00:00+00:00",
            "verification": {"mode": "external", "gates_passed": True},
        }
        receipt_path = self.write_json("inputs/C001-receipt.json", receipt)
        self.cli(
            "result",
            "record",
            "--project",
            str(self.project),
            "--file",
            str(result_path),
            "--receipt",
            str(receipt_path),
        )
        self.simulate_active_hours(12.1)
        self.cli(
            "review", "prepare", "--project", str(self.project), "--reason", "uninterrupted_window_elapsed"
        )
        packet = self.project / "research" / "reviews" / "R002.md"
        packet.write_text(
            packet.read_text(encoding="utf-8").replace("AI_FILL:", "Completed analysis:"),
            encoding="utf-8",
        )
        self.cli("review", "finalize", "--project", str(self.project), "--review", "R002")
        self.cli(
            "review",
            "decide",
            "--project",
            str(self.project),
            "--review",
            "R002",
            "--decision",
            "conclude",
            "--note",
            "Human accepts trusted confirmatory evidence",
        )
        status = json.loads(self.cli("status", "--project", str(self.project), "--json").stdout)
        self.assertEqual("closed", status["campaign_status"])


if __name__ == "__main__":
    unittest.main()
