# handoffstone

[![CI](https://github.com/yunusarda-sudo/handoffstone/actions/workflows/ci.yml/badge.svg)](https://github.com/yunusarda-sudo/handoffstone/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](https://github.com/yunusarda-sudo/handoffstone/blob/main/LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

> Portable, verifiable, decision-aware context handoffs for AI agents.

When work moves from one agent to another, a chat summary drops the parts that
matter: *why* a decision was made, *what evidence* backs it, and *how it
changed*. `handoffstone` carries those across the handoff as structured,
schema-checked records.

It ships two things:

- **`handoffstone`**: a stdlib-only Python library (no runtime dependencies,
  Python 3.10+). It stores decisions, constraints, supersession history,
  evidence locators and working state as local JSONL, and packages them as
  portable JSON or Markdown within a token budget.
- **`handoffstone-mcp`**: a local MCP server over stdio (JSON-RPC 2.0) that
  exposes `context_checkpoint`, `context_resume` and `context_handoff` to MCP
  hosts.

The package format is described by a JSON Schema contract at
[`schema/handoff.schema.json`](https://github.com/yunusarda-sudo/handoffstone/blob/main/schema/handoff.schema.json). Writes go through
guards that fail closed:

- `UnsafeContentError`: recognized secrets or sensitive content are rejected.
- `InvalidScopeError`: unsafe or mismatched project scopes are rejected.
- `VerificationError`: a record cannot be `VERIFIED` without usable, explicitly
  attested evidence.

There is no network access, API key, hosted service or database. State lives
under `~/.handoffstone`, or under `$HANDOFFSTONE_HOME` if set.

## Install

```bash
# From PyPI (includes the MCP server)
python -m pip install handoffstone

# From a clone, with the optional dev extra (jsonschema, used by the schema contract test)
python -m pip install -e '.[dev]'
```

## Entrypoints

| Entrypoint | What it is |
| --- | --- |
| `import handoffstone` | The core library. |
| `python3 handoffstone.py` | Runs the module's built-in smoke test against a throwaway temporary store. It takes no CLI subcommands. |
| `handoffstone-mcp` (`handoffstone_mcp:main`) | The JSON-RPC 2.0 stdio MCP server. Every tool call fails with `explicit_store_and_allowed_repo_root_required` unless both `HANDOFFSTONE_HOME` and `HANDOFFSTONE_ALLOWED_REPO_ROOT` are set to absolute paths. |

## Python API

```python
import handoffstone as hs

# Record a decision, with the alternative that was rejected
first = hs.capture_decision(
    project_scope="my-proj",
    agent="agent-alpha",
    title="Database choice",
    decision="Use SQLite with WAL",
    rationale="Local-first, zero ops overhead",
    alternatives=[{"option": "PostgreSQL", "reason_rejected": "Ops overhead unjustified"}],
)

# Record a constraint
hs.capture_constraint(
    project_scope="my-proj",
    agent="agent-alpha",
    constraint="Core library must stay stdlib-only",
    category="architecture",
    severity="critical",
)

# Replace the earlier decision; the old one is marked SUPERSEDED
hs.capture_decision(
    project_scope="my-proj",
    agent="agent-alpha",
    title="Database choice",
    decision="Use PostgreSQL",
    rationale="Concurrent multi-writer workloads required",
    supersedes=[first.id],
)

# Build a package and fit it to a token budget
decisions = hs.load_records("my-proj", hs.RecordKind.DECISION_RECORD)
package = hs.ContextPackage(
    decisions=[d for d in decisions if d.status != hs.VerificationStatus.SUPERSEDED],
    constraints=hs.load_records("my-proj", hs.RecordKind.CONSTRAINT_RECORD),
    supersession_history=hs.build_supersession_history(decisions),
    created_by="agent-alpha",
)
fitted = hs.fit_package_to_budget(package, max_tokens=2000, wire="compact")

print(fitted.to_json())       # canonical, schema-anchored JSON
print(fitted.to_wire_json())  # compact wire encoding of the same data
print(fitted.to_markdown())   # human-readable summary
```

`max_tokens` is a target, not a hard cap: if the core of the package (project
context and working state) does not fit on its own, the result can still be
over budget. `ContextPackage.from_json()` and `ContextPackage.from_wire_json()`
read packages back. Wire decoding rejects malformed input and unknown versions,
and still accepts the older full-JSON form.

## MCP server

Configure your MCP host to launch `handoffstone-mcp` with both environment
variables set to absolute paths. Example for a JSON-configured host such as
Claude Desktop or Cursor:

```json
{
  "mcpServers": {
    "handoffstone": {
      "command": "handoffstone-mcp",
      "env": {
        "HANDOFFSTONE_HOME": "/absolute/path/to/private/handoffstone-store",
        "HANDOFFSTONE_ALLOWED_REPO_ROOT": "/absolute/path/to/your/repos"
      }
    }
  }
}
```

If the host cannot find `handoffstone-mcp` on its `PATH`, use the absolute path
to the script in the environment where you installed it.

- `context_checkpoint` (writes): stores a checkpoint and optional decisions,
  tied to the Git repository root, branch, commit, index, tracked changes and
  untracked file contents.
- `context_resume` (read-only): returns context only when the project scope and
  Git state match. A changed worktree is reported as stale.
- `context_handoff` (writes): saves a validated context package for a target
  agent.

Limits: the server does not authenticate the MCP client and does not lock the
store across processes, so run only one writer per store. Evidence locators
show where a claim points; they do not prove the claim is true. Details are in
[docs/MCP.md](https://github.com/yunusarda-sudo/handoffstone/blob/main/docs/MCP.md).

## Tests

These are the checks CI runs on Python 3.10–3.14 (see
[`.github/workflows/ci.yml`](https://github.com/yunusarda-sudo/handoffstone/blob/main/.github/workflows/ci.yml)):

```bash
python test_handoffstone.py                    # core library
python -B -m unittest -v test_reliability      # P0 reliability regressions
python test_storage_security.py                # storage security regressions
python test_cross_client_fidelity.py           # cross-client transport fidelity
python test_mcp_bridge.py                      # MCP protocol and core integration
python test_mcp_protocol_unit.py               # MCP in-process protocol unit tests
python test_bench_handoffstone.py              # benchmark and negative controls
python handoffstone.py                         # built-in smoke test
python scripts/maintainer_pr_checklist.py --check   # stdlib-only imports, deps, negative controls
```

Two checks need extra setup:

- `python test_schema_contract.py` needs the optional `jsonschema` package
  (`pip install -e '.[dev]'`).
- `python test_mcp_packaged_entrypoint.py` checks an **installed** wheel. It
  looks for the `handoffstone-mcp` script in the active environment, so build
  and install the wheel first (`python -m build`, then
  `pip install dist/*.whl`).

## Benchmark

`bench_handoffstone.py` is an offline benchmark that compares the structured
handoff with a history-aware chat summary. Every method is filled to the same
token budget and averaged over five seeds.

`critical_fact_preservation` (higher is better). These numbers were recorded
for v0.1.0a3; re-run the benchmark to reproduce them:

| method | 1000 | 2000 | 4000 | 8000 | 16000 |
| --- | --- | --- | --- | --- | --- |
| `ts_compact` (full JSON) | 0.34 | 0.53 | 0.64 | 0.86 | 0.99 |
| `ts_compact_wire` | 0.47 | 0.73 | 0.96 | 0.99 | 0.99 |
| `ts_audit_wire` | 0.21 | 0.48 | 0.87 | 1.00 | 1.00 |
| `ts_current_wire` | 0.38 | 0.51 | 0.83 | 0.84 | 0.84 |
| `sum_terse` | 0.43 | 0.43 | 0.43 | 0.43 | 0.43 |
| `sum_verbose` | 0.45 | 0.57 | 0.57 | 0.57 | 0.57 |
| `sum_history` (strongest baseline) | 0.47 | 0.71 | 0.71 | 0.71 | 0.71 |

What the numbers show:

- **From 2,000 tokens up, the structured wire format scores higher.** At 2k the
  margin is small (0.73 vs 0.71). It widens at 4k and above (0.96 vs 0.71).
  The 2k result depends on fitting constraints before decisions, a change made
  in v0.1.0a3.
- **At 1,000 tokens it ties or loses.** `ts_compact_wire` ties the history-aware
  summary (0.47 vs 0.47). Every other structured variant scores lower than the
  summary there, because JSON keys and punctuation take tokens that prose does
  not need.
- **Both keep change history when there is room.** The summary does it by
  spending most of its text on history. The structured package also keeps
  constraints, evidence locators and conflict markers within the same budget.
- **Encoding size:** the compact wire encoding of the default scenario is about
  4.3k tokens, compared with about 11.3k for indented JSON.

```bash
python3 bench_handoffstone.py                      # equal-budget sweep (default)
python3 bench_handoffstone.py --budgets 2000,8000 --seeds 42,7,13
python3 bench_handoffstone.py --single             # one head-to-head report
python3 bench_handoffstone.py --profile            # where the tokens go
python3 bench_handoffstone.py --holdout            # unseen scenario shapes
```

Method and caveats are in the
[benchmark fairness review](https://github.com/yunusarda-sudo/handoffstone/blob/main/docs/BENCHMARK_FAIRNESS_REVIEW.md). Note that its
per-axis tables come from before the v0.1.0a3 constraint-ordering change.

## Status

`v0.1.0a4`, public alpha. APIs and the on-disk format may still change.
Automated tests cover the MCP stdio lifecycle. One manual cross-client trial,
Cursor Composer → Codex CLI, has been recorded in
[docs/cross-client-trial-results.md](https://github.com/yunusarda-sudo/handoffstone/blob/main/docs/cross-client-trial-results.md); the
Claude Code leg has not been run yet.
Live model-to-model trials are tracked in
[issue #1](https://github.com/yunusarda-sudo/handoffstone/issues/1).

Reliability guarantees, the exception API and compatibility notes are in
[docs/P0_RELIABILITY.md](https://github.com/yunusarda-sudo/handoffstone/blob/main/docs/P0_RELIABILITY.md).

## Documentation and project files

- [Documentation index](https://github.com/yunusarda-sudo/handoffstone/blob/main/docs/README.md)
- [MCP setup and security boundaries](https://github.com/yunusarda-sudo/handoffstone/blob/main/docs/MCP.md)
- [P0 reliability and compatibility](https://github.com/yunusarda-sudo/handoffstone/blob/main/docs/P0_RELIABILITY.md)
- [Benchmark fairness review](https://github.com/yunusarda-sudo/handoffstone/blob/main/docs/BENCHMARK_FAIRNESS_REVIEW.md)
- [Maintainer playbook](https://github.com/yunusarda-sudo/handoffstone/blob/main/docs/MAINTAINER_PLAYBOOK.md)
- [Changelog](https://github.com/yunusarda-sudo/handoffstone/blob/main/CHANGELOG.md)
- [Contributing](https://github.com/yunusarda-sudo/handoffstone/blob/main/CONTRIBUTING.md)
- [Security policy](https://github.com/yunusarda-sudo/handoffstone/blob/main/SECURITY.md)
- [Code of conduct](https://github.com/yunusarda-sudo/handoffstone/blob/main/CODE_OF_CONDUCT.md)

## License

Apache-2.0. See [LICENSE](https://github.com/yunusarda-sudo/handoffstone/blob/main/LICENSE).
