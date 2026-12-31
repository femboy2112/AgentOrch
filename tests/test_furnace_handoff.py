"""Check that a Furnace proposal cannot expand or replay an operator grant."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agy_orchestrator.execution import furnace
from agy_orchestrator.execution.furnace_handoff import (
    MAX_PROPOSAL_BYTES,
    Grant,
    operation_id,
    prepare_handoff,
    submission_binding,
)


class HandoffTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.state = self.root / "private"
        self.state.mkdir(mode=0o700)
        op = furnace.Operation.load({
            "schema": 1,
            "client_checkout": str(self.root / "client"),
            "repo": str(self.root / "repo"),
            "state_dir": str(self.state),
            "commit": "a" * 40,
            "job_id": operation_id("owner", "campaign", "task", "verify", 1),
            "recipe": "python-unittest",
            "params": {"testdir": "tests"},
            "wall_seconds": 60,
            "required_outputs": [],
        })
        self.grant = Grant(op, "campaign", "task", "verify", 1, "owner", "a" * 16, "fixture", "c" * 64,
                           "d" * 64, 10)
        self.path = self.state / "handoffs" / f"{op.job_id}.json"

    def prepare(self, raw=None, *, grant=None, principal="owner", now=9):
        grant = self.grant if grant is None else grant
        raw = furnace.encode(grant.proposal_fields()) if raw is None else raw
        with patch.object(furnace, "ToadRemote", side_effect=AssertionError("remote construction")):
            return prepare_handoff(raw, grant, principal=principal, now=now)

    def test_same_operation_returns_the_original_durable_handoff(self):
        first = self.prepare()
        initial_inode = self.path.stat().st_ino
        reordered = json.dumps(self.grant.proposal_fields(), indent=2).encode()
        self.assertEqual(first, self.prepare(reordered))
        self.assertEqual(self.path.stat().st_ino, initial_inode)
        self.assertEqual(first["status"], "prepared")
        self.assertEqual(furnace.decode(self.path.read_bytes()), first)
        self.assertNotIn(str(self.root).encode(), self.path.read_bytes())
        self.assertFalse((self.state / f"{self.grant.operation.job_id}.json").exists())

    def test_rejects_scope_changes_and_malformed_or_oversized_payloads(self):
        fields = self.grant.proposal_fields()
        changes = (
            {"schema": True}, {"recipe": "smoke-c"}, {"wall_seconds": 61},
            {"params": {"testdir": "../other"}}, {"grant_sha256": "0" * 64},
            {"operation_id": "0" * 32}, {"source_sha256": "0" * 64}, {"commit": "0" * 40},
            {"required_outputs": ["build/smoke"]}, {"command": "arbitrary"},
        )
        raw = [furnace.encode({**fields, **change}) for change in changes]
        raw.extend((b'{"schema":1,"schema":1}', b'{"schema":NaN}', b'{',
                    bytes([255]), b" " * (MAX_PROPOSAL_BYTES + 1)))
        for payload in raw:
            with self.subTest(payload=payload[:50]), self.assertRaises(furnace.FurnaceError):
                self.prepare(payload)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_requires_current_independent_authority_even_for_a_replay(self):
        first = self.prepare()
        with self.assertRaisesRegex(furnace.FurnaceError, "expired_handoff_grant"):
            self.prepare(now=10)
        with self.assertRaisesRegex(furnace.FurnaceError, "wrong_handoff_principal"):
            self.prepare(principal="co-tenant")
        self.assertEqual(furnace.decode(self.path.read_bytes()), first)

    def test_adapter_binding_comes_from_the_approved_record(self):
        binding = submission_binding(furnace.encode(self.grant.proposal_fields()), self.grant,
                                     principal="owner", now=9)
        self.assertEqual(binding.principal, self.grant.furnace_principal)
        self.assertEqual(binding.archive_sha256, self.grant.source_sha256)
        self.assertEqual(binding.expires_at, self.grant.expires_at)
        self.assertEqual(binding.handoff_sha256,
                         furnace.decode(self.path.read_bytes())["proposal_sha256"])

    def test_cannot_bind_a_new_id_to_the_same_attempt(self):
        operation = replace(self.grant.operation, job_id="0" * 32)
        with self.assertRaisesRegex(furnace.FurnaceError, "operation_id_does_not_match_attempt"):
            replace(self.grant, operation=operation)
        self.assertNotEqual(self.grant.operation.job_id,
                            operation_id("owner", "campaign", "task", "verify", 2))

    def test_rejects_same_operation_id_with_a_different_grant(self):
        first = self.prepare()
        renewed = replace(self.grant, expires_at=20)
        changed = replace(self.grant, verifier_sha256="0" * 64)
        for grant in (renewed, changed):
            with self.subTest(grant=grant), self.assertRaisesRegex(
                furnace.FurnaceError, "handoff_identity_collision",
            ):
                self.prepare(grant=grant)
        self.assertEqual(furnace.decode(self.path.read_bytes()), first)

    def test_interrupted_record_leaves_no_apparent_handoff(self):
        with patch("agy_orchestrator.execution.furnace_handoff.save_record",
                   side_effect=OSError("storage write failed")):
            with self.assertRaises(OSError):
                self.prepare()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.prepare()["status"], "prepared")
