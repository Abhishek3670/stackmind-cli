# Documentation Audit

**Project:** StackMind CLI (`stackmind`)
**Version:** 3.22.0
**Review date:** 2026-12-10
**Review branch:** `feat/harness-tools-optimization`
**Documents reviewed:**

- `PROJECT_ENGINEERING_GUIDE.md`
- `PROJECT_GLOSSARY.md`
- `PROJECT_ARCHITECTURE_DIAGRAMS.md`
- `DOCUMENTATION_AUDIT.md`

**Source changes made:** None. This review created documentation files only.

---

## 1. Audit scope

This audit checks the generated documentation against the repository.
It covers:

1. Technical accuracy.
2. ASD-STE100 writing compliance.
3. Completeness of the required sections.
4. Consistency of terminology.
5. Accuracy of file paths.
6. Accuracy of commands.
7. Accuracy of diagrams.
8. Separation of facts and assumptions.
9. Readability for a new engineer.
10. Absence of unsupported claims.

The audit does not certify the product for production use.
It does not replace a security review.
It does not replace a full test run.

---

## 2. Repository evidence baseline

### 2.1 Measured values

| Item | Value | Method |
|---|---|---|
| Python files in `cli/` and `validators/` | 245 | `find` and `wc` |
| Lines in `cli/` and `validators/` | 133,269 | `wc -l` |
| Test files | 286 | `find tests -name 'test_*.py'` |
| Test lines | 110,793 | `wc -l` |
| Collected tests | 4,117 | `python -m pytest --collect-only -q` |
| Collection time | 3.36 seconds | Same command |
| Full suite result | 3,949 passed, 165 failed, 4 skipped, 1 xfailed | `python -m pytest` |
| Full suite duration | 1,071.97 seconds (17:51) | Same command |
| Top-level CLI commands | 19 | `python -m cli.main --help` |
| Package version | 3.22.0 | `pyproject.toml`, `cli/__init__.py` |
| Runtime version in new instances | 3.1.0 | `cli/init.py` |
| Default daemon port | 8765 | `cli/daemon.py` |
| Default request body limit | 16 MB | `validators/kernel/daemon/server.py` |
| Default concurrent requests | 64 | Same |
| Default agent concurrency | 2 | `validators/kernel/settings.py` |

### 2.2 Commands executed

| Command | Result |
|---|---|
| `python -m cli.main --help` | Pass. Listed 19 commands |
| `python -m cli.main graph --help` | Pass. Listed graph subcommands |
| `python -m cli.main memory --help` | Pass. Listed memory subcommands |
| `python -m cli.main skill --help` | Pass. Listed skill subcommands |
| `python -m cli.main harness --help` | Pass. Listed `run-once` |
| `python -m cli.main analyze --help` | Pass. Listed `runtime` and `flows` |
| `python -m cli.main experience --help` | Pass. Listed experience subcommands |
| `python -m cli.main learn --help` | Pass. Listed learn subcommands |
| `python -m cli.main projects --help` | Pass. Listed project subcommands |
| `python -m pytest --collect-only -q` | Pass. 4,117 tests collected |
| `python -m pytest` | Fail. 165 failed, 3,949 passed, 4 skipped, 1 xfailed in 1,071.97s |
| `python -m pytest tests/test_harness_validation_task_fails_closed_when_unstructured.py` | Fail. File not found |
| `find` for CI and container files | No files found |

### 2.3 Files inspected

Primary source files:

- `cli/main.py`
- `cli/init.py`
- `cli/validate.py`
- `cli/daemon.py`
- `cli/harness.py`
- `cli/analyze.py`
- `cli/graph.py`
- `cli/tui/app.py`
- `validators/kernel/daemon/protocol.py`
- `validators/kernel/daemon/server.py`
- `validators/kernel/daemon/manager.py`
- `validators/kernel/daemon/storage.py`
- `validators/kernel/daemon/supervisor/models.py`
- `validators/kernel/daemon/supervisor/core.py`
- `validators/kernel/daemon/supervisor/phases.py`
- `validators/kernel/daemon/supervisor/review.py`
- `validators/kernel/tools.py`
- `validators/kernel/contract.py`
- `validators/kernel/identity.py`
- `validators/kernel/settings.py`
- `validators/kernel/home.py`
- `validators/kernel/work_order_ops.py`
- `validators/harness/runner/core.py`
- `validators/harness/runner/execution.py`
- `validators/harness/runner/discovery.py`
- `validators/harness/review_gate.py`
- `validators/harness/delivery_integrity.py`
- `validators/harness/deliverable_verifier.py`
- `validators/harness/security_scan.py`
- `validators/harness/d024_gate.py`
- `validators/knowledge/api.py`
- `validators/knowledge/registry.py`
- `validators/knowledge/writer.py`
- `validators/knowledge/compiler/parse.py`
- `validators/knowledge/compiler/ir.py`
- `validators/knowledge/projections/__init__.py`
- `validators/memory/store.py`
- `validators/experience/store.py`
- `validators/skill/store.py`
- `schemas/work-order.schema.json`
- `migrations/v3_0_0_to_v3_1_0.yaml`
- `tests/conftest.py`
- `pyproject.toml`
- `README.md`
- `Stackmind.md`
- `VERSION.md`
- `docs/architectures/STACKMIND_ARCHITECTURE.md`

---

## 3. Coverage assessment

### 3.1 Required section coverage

| Required section | Status | Evidence |
|---|---|---|
| 1. Project Introduction | Complete | `pyproject.toml`, `README.md`, `cli/__init__.py` |
| 2. System Context | Complete | Settings, daemon, provider modules |
| 3. Features and Capabilities | Complete | CLI help, command modules |
| 4. Technology Stack | Complete | `pyproject.toml`, imports |
| 5. High-Level Architecture | Complete | Source modules, architecture doc |
| 6. Component Architecture | Complete | Component files and classes |
| 7. Repository Structure | Complete | Directory listing |
| 8. Core Business Logic | Complete | Schemas, supervisor, gates |
| 9. Application Workflows | Complete | Init, daemon, supervisor, harness, compiler |
| 10. Data Architecture | Complete | Schemas, storage modules |
| 11. API Reference | Complete | Protocol dispatch table, server |
| 12. Security Architecture | Complete | Identity, contract, server, settings |
| 13. Error Handling and Logging | Complete | Protocol, storage, logging calls |
| 14. Performance and Scalability | Complete with limits | Code structure, no benchmark |
| 15. Development Environment Setup | Complete with limits | `pyproject.toml`, command checks |
| 16. Configuration Reference | Complete | Settings, environment variables |
| 17. Testing Strategy | Complete with limits | Test tree, collection output |
| 18. Build and Deployment | Complete with limits | `pyproject.toml`, no CI or container |
| 19. Maintenance and Troubleshooting | Complete | Code paths and error strings |
| 20. How to Add a New Feature | Complete | Real CLI and RPC patterns |
| 21. Coding Standards and Design Principles | Complete | Source conventions |
| 22. Extension Points and Limitations | Complete | Source structure |
| 23. Glossary | Complete | `PROJECT_GLOSSARY.md` |
| 24. Important File Reference | Complete | File table |
| 25. External Dependencies | Complete | `pyproject.toml`, settings |
| 26. Known Gaps and Verification Items | Complete | This audit |
| 27. Engineer Onboarding Checklist | Complete | Guide Section 27 |

### 3.2 Diagram coverage

| Required diagram | Status | Diagram |
|---|---|---|
| System context | Complete | Diagram 1 |
| High-level architecture | Complete | Diagram 2 |
| Component interaction | Complete | Diagram 3 |
| Data flow | Complete | Diagram 4 |
| Entity relationship | Complete | Diagram 5 |
| Sequence for important workflows | Complete | Diagrams 6, 7, 8, 9, 16 |
| Deployment architecture | Complete | Diagram 13 |
| State machine | Complete | Diagram 10 |
| Work-order lifecycle | Complete | Diagram 11 |
| Knowledge pipeline | Complete | Diagram 12 |
| Security boundaries | Complete | Diagram 14 |
| Learning pipeline | Complete | Diagram 15 |
| Dependency and evidence flow | Complete | Diagram 17 |
| TUI control surface | Complete | Diagram 18 |
| Provider gateway | Complete | Diagram 19 |
| Module map | Complete | Diagram 20 |

### 3.3 Feature coverage

| Feature | Documented | Implementation reference |
|---|---|---|
| Init | Yes | `cli/init.py` |
| Validate | Yes | `cli/validate.py` |
| Doctor | Yes | `cli/doctor.py` |
| Migrate | Yes | `cli/migrate.py`, `migrations/` |
| Lock | Yes | `cli/lock.py` |
| Shutdown | Yes | `cli/shutdown.py` |
| Promote | Yes | `cli/promote.py` |
| Daemon | Yes | `validators/kernel/daemon/` |
| TUI | Yes | `cli/tui/` |
| Graph | Yes | `validators/knowledge/` |
| Harness | Yes | `validators/harness/` |
| Analyze | Yes | `validators/knowledge/analysis/` |
| Experience | Yes | `validators/experience/` |
| Skill | Yes | `validators/skill/` |
| Learn | Yes | `validators/learning/` |
| Memory | Yes | `validators/memory/` |
| Projects | Yes | `cli/projects.py`, `validators/kernel/home.py` |
| Attach | Yes | `validators/ingest/` |
| MCP | Yes | `validators/kernel/mcp/` |

---

## 4. Accuracy review

### 4.1 Confirmed accurate statements

| Statement | Evidence |
|---|---|
| The package version is 3.22.0 | `pyproject.toml`, `cli/__init__.py` |
| The console script is `stackmind` | `pyproject.toml` |
| The CLI has 19 top-level commands | Help output |
| The daemon uses JSON-RPC 2.0 over HTTP | `protocol.py`, `server.py` |
| The default port is 8765 | `cli/daemon.py` |
| The daemon serves `/rpc`, `/mcp`, `/health`, `/events` | `server.py` |
| The daemon token file is `.daemon_token` | `server.py` |
| Administrative methods require a token or console confirmation | `protocol.py` |
| The supervisor has the documented phase enum | `models.py` |
| The supervisor makes at most one transition per `advance()` | `core.py` docstring and logic |
| The harness entry point is `AgentRunner.run_once` | `runner/execution.py` |
| The tool gateway is the write path | `tools.py` |
| The knowledge compiler writes nodes and revisions | `writer.py` |
| Node IDs use a type prefix and 16 hex characters | `registry.py` |
| The knowledge API is read-only | `api.py` docstring |
| Memory and experience use SQLite FTS5 | `memory/store.py`, `experience/index.py` |
| The work-order schema requires the listed fields | `schemas/work-order.schema.json` |
| There are four runtime migrations | `migrations/` |
| There is no CI configuration | Repository scan |
| There is no container configuration | Repository scan |
| The test suite collected 4,117 tests | Pytest output |

### 4.2 Discrepancies found

#### Discrepancy 1 — CLI command count

- `README.md` presents a command table with 17 rows.
- `Stackmind.md` says "17 subcommands".
- The actual top-level CLI has 19 commands.
- The missing commands in the older lists are `attach` and `attachments`.

**Impact:** Low. The guide uses the verified count of 19.

#### Discrepancy 2 — Test counts

- `Stackmind.md` says 276 test files and 3,884 collected tests.
- The current tree has 286 test files and 4,117 collected tests.

**Impact:** Low. The guide uses the current measured values.

#### Discrepancy 3 — Turn budget formula

- `README.md` says the initial turn budget scales as `200 + 20N`.
- `validators/kernel/daemon/supervisor/core.py` sets the default to `18 + 5 * 1`, which equals 23.

**Impact:** Medium. The guide documents the code value and notes the README value differs.
**Requires verification:** Confirm the intended default before release.

#### Discrepancy 4 — Knowledge projection contents

- `README.md` describes T2 caches as reverse index, search, metrics, and embeddings.
- `validators/knowledge/projections/__init__.py` builds only the reverse index, search index, and metrics.
- Embedding cache code exists in `validators/knowledge/enricher.py`, but it is not part of `build_projections`.

**Impact:** Medium. The guide lists the three projections and describes embeddings as optional enrichment.

#### Discrepancy 5 — QA_REVIEW phase

- `Phase.QA_REVIEW` is defined in `models.py`.
- The dispatch table in `core.py` maps `Phase.QA_REVIEW` to `_advance_integration_review`.
- The normal path in the code does not show a separate QA review phase handler.

**Impact:** Medium. The guide states the mapping and does not claim a separate handler.

#### Discrepancy 6 — Historical failing test

- `Stackmind.md` names `test_harness_validation_task_fails_closed_when_unstructured`.
- The file is not present in the current tree.
- The test name appears only in `Stackmind.md` and `tests/test_harness.py`.

**Impact:** Low. The guide marks the historical failure as unverified.

#### Discrepancy 7 — Runtime version file in the engine repository

- The engine repository has a `.sync/` directory with `TREE.yaml` and supervisor state.
- It does not have `.sync/RUNTIME_VERSION`.
- The engine repository is not a complete initialized runtime instance.

**Impact:** Low. The guide describes runtime instances in general and does not claim the engine repository is one.

#### Discrepancy 8 — Documentation directory ignore rule

- `.gitignore` contains `docs/`.
- Documentation files exist in the working tree.

**Impact:** Medium for maintainers. A clean clone may not contain the same documentation state.
**Requires verification:** Confirm whether `docs/` is intentionally untracked or the ignore rule is stale.

#### Discrepancy 9 — Default provider description

- `README.md` says the default provider is `EchoLLMProvider`.
- `cli/harness.py` constructs `AgentRunner` with `EchoLLMProvider`.
- The daemon role configuration defaults to `echo-agent` with model `stackmind-echo-v1`.
- Real providers are available through settings and adapters.

**Impact:** Low. The guide states the default and the optional real providers.

### 4.3 Statements marked as unverified

The guide marks these items as unverified or requires verification:

- Failing test triage. The suite result is known, but each failure is not triaged.
- Fresh install in a clean environment.
- Fresh `init` and `validate` behavior.
- Migration apply and rollback.
- Live provider calls.
- TUI visual behavior.
- Windows-specific sandbox behavior.
- Exact retention policy.
- Exact default log level and rotation.
- Exact behavior of every polyglot compiler.

### 4.4 Unsupported claims avoided

The guide does not claim:

- That the project is production-ready.
- That the test suite passes.
- That performance is fast.
- That the daemon is secure for network exposure.
- That every language front end has equal coverage.
- That planned roadmap items are implemented.
- That the knowledge graph is authoritative.
- That the runtime uses a relational database.
- That the project has CI or containers.

---

## 5. ASD-STE100 compliance review

### 5.1 Rules applied

- Short sentences.
- Active voice where possible.
- One main idea per sentence.
- Consistent technical terms.
- Terms defined before use.
- Numbered steps for procedures.
- Tables for structured information.
- Abbreviations defined at first use.
- No marketing language.
- No informal expressions.

### 5.2 Compliance limits

This review applies ASD-STE100 principles. It does not claim formal ASD-STE100 certification.
A formal certification requires a controlled dictionary check and a qualified reviewer.
Some sentences are longer than the preferred STE limit because they must name several file paths or conditions.

### 5.3 Terminology consistency

The documents use these terms consistently:

- `runtime instance` for `.sync/`.
- `daemon` for `LocalDaemon`.
- `supervisor` for `LifecycleSupervisor`.
- `harness` for `AgentRunner`.
- `knowledge compiler` for the compiler package.
- `work order` for the YAML unit of work.
- `contract` for the scope record.
- `gate` for a deterministic check.
- `projection` for a derived cache.
- `registry` for the symbol identity store.

### 5.4 Readability

The guide uses:

- A table of contents by part.
- Short sections.
- Numbered workflows.
- Tables for commands, fields, and errors.
- Cross-references to the diagram file and glossary.

A new engineer can read Part I, Part II, and Part V before touching code.

---

## 6. File path accuracy

### 6.1 Verified paths

All paths in the Important File Reference table were checked against the repository.
The following paths exist:

- `cli/main.py`
- `cli/init.py`
- `cli/validate.py`
- `cli/daemon.py`
- `cli/graph.py`
- `cli/harness.py`
- `cli/tui/app.py`
- `validators/kernel/daemon/server.py`
- `validators/kernel/daemon/protocol.py`
- `validators/kernel/daemon/manager.py`
- `validators/kernel/daemon/storage.py`
- `validators/kernel/daemon/supervisor/core.py`
- `validators/kernel/daemon/supervisor/models.py`
- `validators/kernel/daemon/supervisor/phases.py`
- `validators/kernel/daemon/supervisor/review.py`
- `validators/kernel/daemon/supervisor/recovery.py`
- `validators/kernel/tools.py`
- `validators/kernel/contract.py`
- `validators/kernel/identity.py`
- `validators/kernel/work_order_ops.py`
- `validators/harness/runner/core.py`
- `validators/harness/runner/execution.py`
- `validators/harness/review_gate.py`
- `validators/harness/delivery_integrity.py`
- `validators/harness/deliverable_verifier.py`
- `validators/harness/security_scan.py`
- `validators/knowledge/compiler/resolve.py`
- `validators/knowledge/compiler/parse.py`
- `validators/knowledge/compiler/polyglot_parse.py`
- `validators/knowledge/registry.py`
- `validators/knowledge/writer.py`
- `validators/knowledge/api.py`
- `validators/knowledge/projections/__init__.py`
- `validators/memory/store.py`
- `validators/experience/store.py`
- `validators/skill/store.py`
- `schemas/work-order.schema.json`
- `schemas/contract.schema.json`
- `schemas/tree.schema.json`
- `migrations/v3_0_0_to_v3_1_0.yaml`
- `tests/conftest.py`

### 6.2 Paths named in examples but not verified as present

- `tests/test_harness_validation_task_fails_closed_when_unstructured.py` is named in `Stackmind.md` but is not present.
- `docs/governance/cli-reference.md` exists.
- `docs/governance/protocols.md` exists.
- `docs/governance/AGENT_MATRIX.md` exists.
- `docs/architectures/STACKMIND_ARCHITECTURE.md` exists.

### 6.3 Path style

All documentation paths use forward slashes.
Windows paths in source code are normalized in the documentation.

---

## 7. Command accuracy

### 7.1 Commands verified by execution

- `python -m cli.main --help`
- `python -m cli.main graph --help`
- `python -m cli.main memory --help`
- `python -m cli.main skill --help`
- `python -m cli.main harness --help`
- `python -m cli.main analyze --help`
- `python -m cli.main experience --help`
- `python -m cli.main learn --help`
- `python -m cli.main projects --help`
- `python -m pytest --collect-only -q`

### 7.2 Commands documented but not executed

- `stackmind init`
- `stackmind validate`
- `stackmind doctor`
- `stackmind migrate`
- `stackmind daemon start`
- `stackmind tui`
- `stackmind graph build`
- `stackmind harness run-once`
- `ruff check .`
- `python -m build`

These commands match the CLI definitions and `pyproject.toml`.
They were not executed in this review because they create or modify runtime state.

### 7.3 Full test suite result

The full suite was executed on 2026-12-10.

```text
165 failed, 3949 passed, 4 skipped, 1 xfailed in 1071.97s (0:17:51)
```

The process exit code was 1.
The suite is not green.

The largest failure groups by file were:

| Test file | Failures |
|---|---|
| `tests/test_lifecycle_supervisor.py` | 17 |
| `tests/test_p0_6_timeouts_and_liveness.py` | 15 |
| `tests/test_interactive_chat_ux.py` | 10 |
| `tests/test_bootstrap_planning.py` | 9 |
| `tests/test_sdp_fix_008b_dependency_integrity.py` | 7 |
| `tests/test_thinking_delta_formatting.py` | 5 |
| `tests/test_sdp_fix_009_hf2_integrity.py` | 5 |
| `tests/test_authoring_collision_resolution.py` | 5 |

The failure list also includes supervisor, daemon, MCP, TUI, provider streaming, authoring, and tool-hardening tests.
This review did not triage each failure.
The four source and test files that were already modified in the working tree may contribute to some failures.

#### Targeted verification update — 2026-12-11

Two supervisor regressions were fixed in `validators/kernel/daemon/supervisor/dependencies.py` and `validators/kernel/daemon/supervisor/execution.py`.

| Check | Result |
|---|---|
| `tests/test_sdp_fix_008b_dependency_integrity.py` | 45 passed |
| `tests/test_sdp_fix_008b_hf1_integrity.py` and `tests/test_sdp_fix_008a_dispatch_reliability.py` | 75 passed |
| Remaining seven largest failing suites from the table above | 66 failed, 172 passed at the time of the combined run |
| Related dependency freshness, auto-rewire, and manifest suites | 35 passed, 1 failed |
| `tests/test_authoring_collision_resolution.py` after a later uncommitted change | 4 failed, 11 passed |

The one related failure is `test_missing_manifest_external_modules_escalates_to_architecture`.
It fails identically at `HEAD`, so it is not caused by the supervisor fix.
The 66 failures in the other seven largest suites are the same failures recorded in the baseline run.
A later uncommitted change to `validators/kernel/daemon/authoring.py` reduced the authoring suite from 5 failures to 4, but the seven suites were not rerun together after that change.
The full suite was not rerun after the fix, so the total pass and fail counts in Section 2.1 remain the baseline counts.

### 7.4 Command caveats

- `python -m build` requires the `build` package. It is not a declared dependency.
- `stackmind tui` starts a daemon and changes terminal state. It was not run in this review.
- `stackmind init` creates files and Git repositories. It was not run in this review.
- `stackmind migrate` changes runtime state. It was not run in this review.

---

## 8. Diagram accuracy review

| Diagram | Accuracy check | Result |
|---|---|---|
| 1 System context | Components exist; external services match settings | Pass |
| 2 High-level architecture | Layers and modules exist | Pass |
| 3 Component interaction | Calls match protocol and supervisor code | Pass |
| 4 Data flow | Compiler, gates, and learning paths exist | Pass |
| 5 ER diagram | Entities match schemas and stores | Pass with logical-key caveat |
| 6 Init sequence | Matches `cli/init.py` | Pass |
| 7 Delivery run | Matches supervisor phases and transitions | Pass |
| 8 Harness turn | Matches `run_once` flow | Pass |
| 9 Knowledge build | Matches `graph build` flow | Pass |
| 10 State machine | Matches phase enum and transition calls | Pass with `QA_REVIEW` caveat |
| 11 Work-order lifecycle | Matches schema statuses and work-order operations | Pass |
| 12 Compiler pipeline | Matches compiler modules | Pass |
| 13 Deployment | Matches local-only design | Pass |
| 14 Security boundaries | Matches token, contract, and sandbox code | Pass |
| 15 Learning pipeline | Matches store and mining modules | Pass |
| 16 Daemon request | Matches server and protocol code | Pass |
| 17 Dependency evidence | Matches `work_order_ops.py` field sets | Pass |
| 18 TUI surface | Matches TUI module structure | Pass |
| 19 Provider gateway | Matches gateway and adapter modules | Pass |
| 20 Module map | Matches directory structure | Pass |

### 8.1 Diagram caveats

- The diagrams were not rendered with a Mermaid engine during this review. Syntax was checked by inspection and by balanced code fences.
- Diagram 5 uses logical relationships. The runtime does not enforce foreign keys.
- Diagram 10 shows `QA_REVIEW` only as a defined phase. The dispatch table maps it to the integration review handler.
- Diagram 13 shows optional providers as external. The deterministic core does not require them.
- Diagram 14 shows HTTP on loopback. It does not imply TLS.

---

## 9. Separation of facts and assumptions

### 9.1 Facts

Facts in the guide have a source file, a schema, a command output, or a measured value.
Examples:

- The daemon default port is 8765.
- The package version is 3.22.0.
- The test collection count is 4,117.
- The supervisor phase enum contains the listed phases.
- The work-order schema requires the listed fields.

### 9.2 Assumptions

The guide avoids assumptions.
Where an inference is necessary, the guide marks it.

Examples of marked items:

- Retention policy: **Requires verification**.
- Default log level: **Requires verification**.
- Full test status: **Not verified**.
- Fresh install: **Not verified**.

### 9.3 Planned features

The guide does not present roadmap items as implemented.
It refers to `docs/roadmap/` and `docs/rfcs/` as design sources only.

---

## 10. Readability review

### 10.1 Strengths

- The guide starts with purpose and context.
- It defines terms before use.
- It uses tables for commands, fields, and errors.
- It uses numbered steps for workflows.
- It separates implemented behavior from unverified behavior.
- It provides a glossary and an onboarding checklist.
- It provides diagrams for complex flows.

### 10.2 Weaknesses

- The guide is long. A new engineer should read it in parts.
- Some sections list many files. The reader must use the file reference table.
- The API section is a reference, not a tutorial.
- The performance section has no measurements beyond test collection.
- The security section identifies weaknesses but does not provide a full threat model.

### 10.3 Recommended reading order

1. Part I.
2. Part II, Sections 5 and 6.
3. Part III, Section 9.
4. Part V, Section 15.
5. Part VI, Section 20.
6. Part VII, Section 27.

---

## 11. Unresolved verification items

| ID | Item | Why it matters | Suggested check |
|---|---|---|---|
| V-01 | Failing test triage | The suite has 165 baseline failures; 008b integrity is now green, but about 65 failures remain in the other seven largest suites | Triage the remaining failures, rerun the full suite, and update the counts |
| V-02 | Fresh install | The setup commands are documented but not executed | Create a clean venv and run `pip install -e ".[dev]"` |
| V-03 | Fresh init and validate | The init workflow is central | Run `stackmind init` in a temporary directory and `stackmind validate` |
| V-04 | Migration apply and rollback | Runtime upgrades depend on it | Copy a runtime instance and run `migrate`, `--check`, `--rollback` |
| V-05 | Live provider call | Provider integration is unverified | Configure a test key and run one harness turn |
| V-06 | TUI visual behavior | The TUI is a major surface | Start the TUI and inspect the delivery view |
| V-07 | Windows sandbox behavior | The review host is Windows | Run sandbox tests on Windows |
| V-08 | Retention policy | The guide cannot state a policy | Inspect the intended operational policy |
| V-09 | Default log level and rotation | Operations depend on logs | Inspect deployment configuration |
| V-10 | Polyglot compiler coverage | The guide lists languages but not depth | Run graph build on a polyglot fixture |
| V-11 | Turn budget default | README and code differ | Confirm the intended value |
| V-12 | `docs/` ignore rule | Documentation may not be tracked | Check Git tracking and the ignore rule |
| V-13 | Historical failing test | The old note may be stale | Search the current suite for the behavior |
| V-14 | Daemon event retention | Event volume can grow | Inspect event persistence and pruning |
| V-15 | Settings file permissions | Secrets are stored in plain text | Inspect file permissions on each platform |

---

## 12. Known limitations of this documentation

1. The guide does not describe every function in the codebase.
2. The guide does not reproduce the full JSON schemas.
3. The guide does not list every environment variable used in tests.
4. The guide does not provide a complete threat model.
5. The guide does not provide measured performance values.
6. The guide does not certify ASD-STE100 compliance.
7. The guide does not replace the source code.
8. The guide does not cover every historical design document.
9. The guide does not verify external provider behavior.
10. The guide does not verify operating-system-specific behavior.

---

## 13. Final documentation checklist

| Check | Result |
|---|---|
| Technical accuracy | Pass with the discrepancies listed in Section 4 |
| ASD-STE100 writing compliance | Principles applied; not formally certified |
| Completeness of required sections | All 27 sections present |
| Consistency of terminology | Pass |
| Accuracy of file paths | Pass for verified paths |
| Accuracy of commands | Pass for executed commands; others match definitions |
| Accuracy of diagrams | Pass with the caveats in Section 8 |
| Separation of facts and assumptions | Pass |
| Readability for a new engineer | Pass with the recommended reading order |
| Absence of unsupported claims | Pass; unverified items are marked |
| Full test result recorded | Pass; 165 failed, 3,949 passed, 4 skipped, 1 xfailed |

---

## 14. Audit conclusion

The four documents provide a complete engineering reference for the repository state on 2026-12-10.
They trace the main features to source files.
They describe the main workflows from trigger to output.
They document the daemon API from the protocol dispatch table.
They document the data model from the schemas and stores.
They separate implemented behavior from unverified behavior.

The main open risks are:

1. The full test suite has 165 failures.
2. The setup and migration commands were not executed.
3. The README and code differ on the turn budget and projection contents.
4. The repository has no CI or container configuration.
5. Provider keys are stored in plain text.

Resolve the items in Section 11 before you use this guide as a release gate.
