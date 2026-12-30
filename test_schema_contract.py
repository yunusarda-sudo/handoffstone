"""Validate the published schema against real canonical package exports.

Run with: python -m pip install 'jsonschema>=4,<5>' && python test_schema_contract.py
The runtime library itself remains dependency-free.
"""
import copy
import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator
import handoffstone as hs
import handoffstone_mcp as mcp


class SchemaContractTests(unittest.TestCase):
    def test_checkpoint_input_schema_validates_shapes_and_rejects_invalid_limits(self):
        schema = next(t["inputSchema"] for t in mcp.TOOLS if t["name"] == "context_checkpoint")
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        decision = {"title": "Storage", "decision": "Use local files", "rationale": "Offline operation"}
        valid = {"project_scope": "demo", "repo_path": ".", "agent": "schema-test", "label": "pause",
                 "snapshot": {"active_task": "Test", "next_action": "Continue", "custom": {"step": 1}},
                 "decisions": [decision], "evidence": [{"kind": "memory", "locator": "observation"}]}
        validator.validate(valid)
        encoded = copy.deepcopy(valid)
        encoded["decisions"] = [json.dumps(decision)]
        validator.validate(encoded)
        invalid_values = [
            ("snapshot", {"active_task": "Test"}),
            ("snapshot", {"active_task": "Test", "next_action": "Continue", "_handoffstone_repo": {}}),
            ("decisions", [{"title": "Missing other required fields"}]),
            ("decisions", [{**decision, "title": " "}]),
            ("decisions", [{**decision, "title": "x" * 30001}]),
            ("decisions", [{**decision, "status": "verified"}]),
            ("decisions", [{**decision, "extra": "not stored"}]),
            ("decisions", [decision] * 21),
            ("decisions", [{**decision, "alternatives": [{"option": "Other"}] * 21}]),
            ("evidence", [{"kind": "unknown", "locator": "observation"}]),
            ("evidence", [{"kind": "memory"}]),
            ("evidence", valid["evidence"] * 31),
        ]
        for field, value in invalid_values:
            with self.subTest(field=field, value=value):
                candidate = {**valid, field: value}
                self.assertTrue(list(validator.iter_errors(candidate)))

    def test_canonical_context_package_with_conversation_evidence(self):
        evidence = hs.EvidenceReference(
            id="source-1",
            kind="conversation",
            locator="conversation-id",
            description="Source message",
        )
        project = hs.create_record(
            hs.RecordKind.PROJECT_CONTEXT,
            project_scope="demo",
            created_by="schema-test",
            name="demo",
        )
        decision = hs.create_record(
            hs.RecordKind.DECISION_RECORD,
            project_scope="demo",
            created_by="schema-test",
            title="SQLite",
            decision="Use SQLite",
            evidence=[evidence],
        )
        pkg = hs.ContextPackage(
            project_context=project, decisions=[decision], evidence=[evidence]
        )
        schema = json.loads(
            (Path(__file__).resolve().parent / "schema" / "handoff.schema.json").read_text(encoding="utf-8")
        )
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema).validate(pkg.to_dict())


if __name__ == "__main__":
    unittest.main()
