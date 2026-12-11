# StackMind Engineering Guide

**Document type:** Engineering reference
**Project:** StackMind CLI (`stackmind`)
**Package version:** 3.22.0
**Runtime protocol version:** 3.1.0
**Repository branch at review:** `feat/harness-tools-optimization`
**Review date:** 2026-12-10
**Language:** ASD-STE100 style. Short sentences. Active voice. One idea per sentence.

---

## How to use this document

Read Part I first. It explains the purpose of the project.
Read Part II and Part III before you change code.
Read Part V before you set up a development environment.
Read Part VI before you add a feature.
Part VII contains the glossary, the file reference, and the open verification items.

This guide uses the following terms in a strict sense:

- **Engine**: the Python package in this repository.
- **Runtime instance**: the `.sync/` directory inside a target project.
- **Agent**: a named role that executes work. The default names are `claude`, `codex`, `gemini`, `gemma`, and `local-llm`.
- **Work order**: a YAML record that defines one unit of work.
- **Contract**: a YAML record that limits the files and operations of one agent.
- **Daemon**: the local HTTP JSON-RPC server.
- **Supervisor**: the deterministic lifecycle state machine.
- **Harness**: the governed agent execution loop.
- **Knowledge compiler**: the deterministic source-to-graph compiler.

Evidence in this guide comes from source files, schemas, templates, migrations, and command output. The guide marks unsupported or unverified statements.

---

# Part I — Project Overview

## 1. Project Introduction

### 1.1 Project name

The project name is **StackMind CLI**. The Python distribution name is `stackmind`. The console command is `stackmind`.

Evidence:

- `pyproject.toml`: `name = "stackmind"`, `version = "3.22.0"`.
- `pyproject.toml`: `[project.scripts] stackmind = "cli.main:cli"`.
- `cli/__init__.py`: `__version__ = "3.22.0"`.

### 1.2 Project purpose

StackMind is a local, compiler-backed runtime for multi-agent software engineering.
It gives several AI agents one governed workspace.
It records work, decisions, reviews, and state as files.
It compiles project source into a queryable knowledge graph.
It runs agent turns through a harness that checks output before it accepts the output.

### 1.3 Business and technical problem

The project addresses four problems:

1. **Lost understanding.** An agent rebuilds knowledge of a repository in each session.
2. **Uncoordinated writes.** Several agents can overwrite the same files or claim the same work.
3. **Unverified output.** A model can report success without evidence.
4. **Weak audit trail.** A team cannot reconstruct why a change happened.

StackMind addresses these problems with a file-based runtime, a write lock, typed work orders, deterministic gates, and a knowledge compiler.

### 1.4 Main objectives

- Provide one command-line interface for project setup, validation, migration, and operation.
- Provide a local daemon for long-running sessions and event streaming.
- Provide a deterministic lifecycle from planning to release.
- Provide a knowledge graph that agents can query without reading the full repository.
- Provide verification gates that fail closed.
- Keep all state local and inspectable.

### 1.5 Intended users

- Software engineers who operate multi-agent delivery.
- Architects who define plans, work orders, and contracts.
- QA engineers who review evidence and verdicts.
- Maintainers who extend the runtime.
- Researchers who study agent coordination and verification.

### 1.6 Main capabilities

Implemented capabilities include:

- Project initialization with templates, schemas, and governance files.
- Four validation layers plus a knowledge validation layer.
- Runtime migration with YAML manifests.
- A local JSON-RPC daemon with HTTP and Server-Sent Events (SSE).
- A terminal user interface (TUI) that controls the daemon.
- A deterministic supervisor state machine.
- A governed harness with tool limits, contracts, and verification.
- A deterministic knowledge compiler with incremental update.
- Durable memory, experience records, and procedural skills.
- A work-order dependency model with revision and stale-evidence tracking.

### 1.7 Project scope

The engine is separate from the target project.
One engine installation serves many runtime instances.
The engine does not include a hosted service, a database server, or a cloud control plane.
The default daemon binds to `127.0.0.1`.

---

## 2. System Context

### 2.1 Position in the environment

StackMind runs on a developer workstation.
It operates on a target project directory.
It stores runtime state in `<project>/.sync/`.
It stores global settings and the project registry in `~/.stackmindcli/`.
It can call external model providers over HTTPS.
It can call a local Ollama server over HTTP.

### 2.2 External systems

| External system | Purpose | Evidence |
|---|---|---|
| Git | Source history, diff-based incremental compile, release operations | `validators/knowledge/compiler/incremental.py`, `validators/kernel/sync_git.py` |
| Model providers | Generate plans, code, reviews, and summaries | `validators/kernel/providers/gateway.py`, `validators/kernel/providers/adapter.py` |
| Ollama | Local model runtime | `validators/kernel/settings.py` default base URL `http://localhost:11434` |
| Anthropic API | Claude models | `validators/kernel/settings.py` |
| OpenAI API | GPT models | `validators/kernel/settings.py` |
| Google Gemini API | Gemini models | `validators/kernel/settings.py` |
| OpenRouter API | Aggregated models | `validators/kernel/settings.py` |
| Optional search APIs | Retrieval evidence | `SERPAPI_API_KEY`, `TAVILY_API_KEY`, `BRAVE_API_KEY` references |
| Operating system process controls | Sandbox, process reaping, console protection | `validators/kernel/sandbox.py`, `validators/kernel/process_reaper.py` |

### 2.3 Users and actors

| Actor | Responsibility |
|---|---|
| Human operator | Starts runs, approves plans, resumes blocked runs, reviews results |
| CEO role | Top authority in the documented governance model |
| `claude` (architecture) | Authors plans, work orders, contracts, and final reviews |
| `codex` (backend) | Implements backend deliverables |
| `gemini` (frontend) | Implements frontend deliverables |
| `gemma` (QA) | Authors tests and QA verdicts |
| `local-llm` (GitOps) | Handles release and repository operations |
| Daemon | Hosts sessions, operations, events, and the supervisor |
| Harness | Executes one governed agent turn |
| Knowledge compiler | Builds derived knowledge artifacts |

### 2.4 System boundaries

Inside the boundary:

- The `stackmind` CLI.
- The local daemon.
- The `.sync/` runtime instance.
- The knowledge store under `.sync/knowledge/`.
- The memory, experience, and skill stores under `.sync/`.

Outside the boundary:

- Model providers.
- Git remotes.
- The operating system.
- The target project source code, which the engine reads and modifies only through governed tools.

### 2.5 Dependency on external services

The core runtime works without a cloud service.
The default harness provider is `EchoLLMProvider`, which produces deterministic output.
Real model output requires provider configuration.
The knowledge compiler does not call a model.
AI enrichment is optional and separate from deterministic compilation.

---

## 3. Features and Capabilities

### 3.1 Implemented features

| Feature | Entry point | Main implementation |
|---|---|---|
| Project initialization | `stackmind init` | `cli/init.py` |
| Runtime validation | `stackmind validate` | `cli/validate.py` |
| Health and compatibility check | `stackmind doctor` | `cli/doctor.py` |
| Runtime migration | `stackmind migrate` | `cli/migrate.py`, `migrations/*.yaml` |
| Write lock | `stackmind lock` | `cli/lock.py` |
| Agent shutdown handoff | `stackmind shutdown` | `cli/shutdown.py` |
| Draft promotion | `stackmind promote` | `cli/promote.py` |
| Local daemon | `stackmind daemon` | `validators/kernel/daemon/` |
| Governed TUI | `stackmind tui` | `cli/tui/` |
| Knowledge graph | `stackmind graph` | `validators/knowledge/` |
| Governed harness turn | `stackmind harness run-once` | `validators/harness/runner/` |
| Runtime and flow analysis | `stackmind analyze` | `validators/knowledge/analysis/` |
| Experience records | `stackmind experience` | `validators/experience/` |
| Procedural skills | `stackmind skill` | `validators/skill/` |
| Pattern mining | `stackmind learn` | `validators/learning/` |
| Durable memory | `stackmind memory` | `validators/memory/` |
| Project registry | `stackmind projects` | `cli/projects.py`, `validators/kernel/home.py` |
| Attachment ingest | `stackmind attach`, `stackmind attachments` | `validators/ingest/` |

The CLI exposes 19 top-level commands. This count comes from `python -m cli.main --help`.

### 3.2 Main workflows

1. Initialize a runtime instance.
2. Start a daemon and create a session.
3. Submit a product goal.
4. Approve the plan.
5. Let the supervisor author and dispatch work orders.
6. Let workers execute governed turns.
7. Run QA and integration review.
8. Run final review.
9. Run GitOps and complete the run.
10. Build and query the knowledge graph.

### 3.3 Feature dependencies

- The TUI depends on the daemon.
- The daemon depends on the session manager and the supervisor.
- The supervisor depends on the harness, the work-order store, and the gates.
- The harness depends on the tool gateway, contracts, and the knowledge API.
- The knowledge API depends on compiled knowledge artifacts.
- Memory and skills depend on experience records.
- Experience records depend on verified work-order evidence.

### 3.4 Known limitations

- The default daemon is a single local process. It is not a distributed service.
- The daemon uses a threading HTTP server, not an asynchronous server.
- The runtime uses files and SQLite. It has no relational database server.
- The knowledge compiler has a Python front end and polyglot tree-sitter front ends. Coverage of each language is not equal.
- No CI pipeline is present in the repository.
- No container definition is present in the repository.
- The test suite is large. The full run has 165 failures in the current tree.
- Provider behavior depends on external services and credentials.

### 3.5 Planned features

The repository contains roadmaps and design documents under `docs/roadmap/` and `docs/rfcs/`.
This guide does not treat those documents as implemented behavior.
Planned items are listed only when a source file or a schema supports them.
Items that are not traceable to code are marked **Not identified** or **Requires verification**.

---

# Part II — Technical Architecture

## 4. Technology Stack

### 4.1 Languages

| Language | Use | Evidence |
|---|---|---|
| Python | Engine, CLI, daemon, harness, compiler | `cli/`, `validators/` |
| YAML | Runtime state, work orders, contracts, migrations | `schemas/`, `templates/`, `migrations/` |
| JSON | Schemas, knowledge nodes, daemon state, settings | `schemas/*.json`, `validators/knowledge/storage.py` |
| Markdown | Documentation, plans, protocol digest | `docs/`, `templates/` |
| HTML, CSS, JavaScript, TypeScript, Go, Rust, Java, C, C++ | Polyglot parsing targets | `validators/knowledge/compiler/polyglot_parse.py` |

### 4.2 Frameworks and libraries

| Library | Purpose | Evidence |
|---|---|---|
| `click` | CLI command structure | `pyproject.toml`, `cli/main.py` |
| `pyyaml` | YAML read and write | `pyproject.toml`, runtime modules |
| `jsonschema` | Schema validation | `pyproject.toml`, `cli/validate.py` |
| `rich` | Terminal output | `pyproject.toml`, CLI modules |
| `tree-sitter` and grammar packages | Polyglot parsing | `pyproject.toml`, `validators/knowledge/compiler/polyglot_parse.py` |
| `pytest` | Test runner | `pyproject.toml` dev extra |
| `pytest-cov` | Coverage tooling | `pyproject.toml` dev extra |
| `ruff` | Lint and format checks | `pyproject.toml` dev extra |
| `sentence-transformers` | Optional embeddings | `pyproject.toml` optional extra |
| `hatchling` | Build backend | `pyproject.toml` |

### 4.3 Databases and storage

| Store | Technology | Purpose |
|---|---|---|
| Runtime state | YAML and JSON files | Work orders, contracts, boot state, plans, reviews |
| Daemon state | JSON file with backup and pending files | Sessions, operations, events |
| Knowledge graph | Sharded JSON files | Nodes, revisions, registry |
| Knowledge cache | JSON files | Reverse index, search index, metrics |
| Memory index | SQLite with FTS5 | Full-text memory search |
| Experience index | SQLite with FTS5 | Full-text experience search |
| Skill store | JSON files | Versioned skill manifests and active pointers |

No PostgreSQL, MySQL, MongoDB, Redis, or vector database is used by the runtime.

### 4.4 Infrastructure

- Local workstation.
- Local loopback HTTP.
- Git repositories.
- Optional local Ollama server.
- Optional HTTPS access to model providers.

### 4.5 Development tools

- Python `>=3.10`.
- `pip` or `uv` for dependency installation.
- `pytest` for tests.
- `ruff` for lint.
- Git for version control.

### 4.6 External services

External services are optional for deterministic operation.
They are required for real model output.
See Section 25 for dependency behavior.

---

## 5. High-Level Architecture

### 5.1 Architectural style

StackMind uses a layered, local-first architecture with these properties:

- **File-backed state.** The runtime instance is the source of truth.
- **Deterministic core.** The supervisor and compiler do not depend on model output for control flow.
- **Governed execution.** Agent writes pass through a tool gateway and a contract.
- **Derived knowledge.** The graph is a projection that can be rebuilt.
- **Event-driven UI.** The TUI reads daemon events and does not own state.

### 5.2 Main layers

| Layer | Responsibility | Main modules |
|---|---|---|
| Presentation | CLI and TUI | `cli/`, `cli/tui/` |
| Protocol | JSON-RPC, HTTP, SSE, MCP | `validators/kernel/daemon/`, `validators/kernel/mcp/` |
| Orchestration | Sessions, operations, lifecycle | `validators/kernel/daemon/manager.py`, `validators/kernel/daemon/supervisor/` |
| Execution | Governed agent turns | `validators/harness/`, `validators/kernel/tools.py` |
| Governance | Contracts, policies, gates, work orders | `validators/kernel/contract.py`, `validators/harness/*_gate.py`, `validators/kernel/work_order_ops.py` |
| Knowledge | Compile, store, query | `validators/knowledge/` |
| Learning | Experience, memory, skills | `validators/experience/`, `validators/memory/`, `validators/skill/`, `validators/learning/` |
| Persistence | Durable file and SQLite writes | `validators/kernel/io.py`, `validators/kernel/daemon/storage.py` |

### 5.3 Major components

1. CLI.
2. Local daemon.
3. Session manager.
4. Lifecycle supervisor.
5. Harness runner.
6. Tool gateway.
7. Gate set.
8. Knowledge compiler.
9. Knowledge API.
10. Memory, experience, and skill stores.
11. TUI.
12. MCP adapter.

### 5.4 Component responsibilities

- The CLI parses commands and calls library code.
- The daemon exposes sessions, operations, plans, runs, events, and settings over JSON-RPC.
- The session manager owns session and operation records.
- The supervisor decides the next lifecycle action.
- The harness executes one turn and verifies the result.
- The tool gateway authorizes and journals each operation.
- The gates decide whether an artifact or a run can progress.
- The compiler builds the knowledge graph.
- The knowledge API answers queries.
- The learning stores persist verified experience and reusable procedures.
- The TUI presents state and sends commands.
- The MCP adapter exposes governed tools to MCP clients.

### 5.5 Communication between components

- CLI to daemon: HTTP POST to `/rpc`.
- TUI to daemon: HTTP POST to `/rpc` and SSE from `/events`.
- Daemon to supervisor: direct Python method calls.
- Supervisor to harness: `SessionManager.start_turn`.
- Harness to tools: `ToolGateway`.
- Harness to knowledge: `KnowledgeAPI`.
- Compiler to store: `KnowledgeWriter`.
- Runtime to disk: `durable_write_text` and `durable_write_yaml`.

### 5.6 Architecture diagram

See `PROJECT_ARCHITECTURE_DIAGRAMS.md`, Diagram 2.

---

## 6. Component Architecture

### 6.1 CLI

- **Purpose:** Provide the operator interface.
- **Responsibilities:** Parse commands, validate arguments, call library functions, print results.
- **Location:** `cli/`.
- **Inputs:** Command line arguments, environment variables, project path.
- **Outputs:** Terminal text, exit codes, file changes through library calls.
- **Dependencies:** `click`, `rich`, all engine subsystems.
- **Internal interactions:** Calls `cli/*.py` modules, which call `validators/*`.
- **Failure conditions:** Invalid arguments, missing project, failed validation, unavailable daemon.

Entry point: `cli/main.py`, function `cli()`.

### 6.2 Local daemon

- **Purpose:** Host long-running sessions and expose a local protocol.
- **Responsibilities:** Accept HTTP requests, dispatch JSON-RPC methods, stream events, persist state, enforce request limits.
- **Location:** `validators/kernel/daemon/`.
- **Inputs:** HTTP requests on `/rpc`, `/mcp`, `/health`, `/events`.
- **Outputs:** JSON responses, SSE events, daemon state files.
- **Dependencies:** `SessionManager`, `JsonRpcProtocol`, `DaemonStorage`.
- **Internal interactions:** Protocol calls the manager. The manager calls the supervisor and harness.
- **Failure conditions:** Port in use, invalid JSON, body too large, too many concurrent requests, missing session, policy denial, internal error.

Key files:

- `server.py`: `LocalDaemon`, `_DaemonHTTPServer`.
- `protocol.py`: `JsonRpcProtocol`.
- `manager.py`: `SessionManager`.
- `storage.py`: `DaemonStorage`.
- `events.py`: `EventDispatcher`.

### 6.3 Session manager

- **Purpose:** Own session, operation, plan, run, and event state.
- **Responsibilities:** Create sessions, start turns, track operations, enforce concurrency, persist state, publish events.
- **Location:** `validators/kernel/daemon/manager.py`.
- **Inputs:** Method parameters from the protocol.
- **Outputs:** Session and operation records, events, persisted JSON.
- **Dependencies:** `DaemonStorage`, `EventDispatcher`, harness runner factory, supervisor.
- **Internal interactions:** Starts turns, records approvals, routes QA verdicts, manages budgets.
- **Failure conditions:** Unknown session, active operation contention, budget exhaustion, persistence failure.

### 6.4 Lifecycle supervisor

- **Purpose:** Drive one delivery run through deterministic phases.
- **Responsibilities:** Evaluate state, dispatch work, enforce gates, handle retries, recover from failure, stop at human approval points.
- **Location:** `validators/kernel/daemon/supervisor/`.
- **Inputs:** `RunState`, operation records, work-order files, gate results.
- **Outputs:** Phase transitions, operations, persisted run state, terminal outcome.
- **Dependencies:** Session manager, harness, gates, work-order operations, state store.
- **Internal interactions:** Mixins implement phases, execution, review, recovery, GitOps, status, and controls.
- **Failure conditions:** Budget exhaustion, timeout, integrity violation, retry exhaustion, invalid dependency, unrecoverable gate failure.

Composition: `core.py`, class `LifecycleSupervisor`.
Phase handlers: `phases.py`, `review.py`, `recovery.py`, `gitops.py`.
State model: `models.py`, class `RunState`, enum `Phase`.

### 6.5 Harness runner

- **Purpose:** Execute one governed agent turn.
- **Responsibilities:** Discover a task, build context, call a provider, execute tool calls, verify output, write results, record evidence.
- **Location:** `validators/harness/runner/`.
- **Inputs:** Project path, agent name, provider, task or work-order ID, prompt.
- **Outputs:** `HarnessRunResult`, file writes, reports, verification evidence.
- **Dependencies:** Tool gateway, knowledge API, contracts, gates, provider adapter.
- **Internal interactions:** Mixins implement discovery, execution, commands, completion, verification, staging, reconciliation, prompts, and workspace rules.
- **Failure conditions:** No task, tool limit, loop safety violation, provider interruption, contract denial, verification failure.

Composition: `core.py`, class `AgentRunner` (alias `HarnessRunner`).
Execution loop: `execution.py`, method `run_once`.

### 6.6 Tool gateway

- **Purpose:** Authorize, execute, and journal tool operations.
- **Responsibilities:** Enforce policy and contract scope, validate paths, run commands in a sandbox, record operations, detect revision conflicts.
- **Location:** `validators/kernel/tools.py`.
- **Inputs:** Tool name, parameters, agent identity, contract, policy, workspace.
- **Outputs:** Tool result, journal record, file changes.
- **Dependencies:** `RuntimeBoundary`, `AgentContract`, `AuthorizationPolicy`, `ProcessSandbox`, `ScratchWorkspace`.
- **Internal interactions:** Called by the provider gateway and harness.
- **Failure conditions:** Policy denial, contract denial, path escape, revision conflict, command denial, sandbox failure.

### 6.7 Gate set

- **Purpose:** Decide whether an artifact or a run can progress.
- **Responsibilities:** Validate authoring, deliverables, QA evidence, integration, final acceptance, and release readiness.
- **Location:** `validators/harness/`.
- **Inputs:** Work orders, contracts, artifacts, verdicts, operation results, workspace state.
- **Outputs:** Pass or fail decisions with evidence.
- **Dependencies:** Schemas, hashing, work-order store, review store.
- **Internal interactions:** Called by the supervisor and harness.
- **Failure conditions:** Missing evidence, stale evidence, placeholder content, failed tests, contradictory findings, integrity violation.

Main gates:

- `authoring_gate.py`
- `authoring_readiness.py`
- `deliverable_verifier.py`
- `d024_gate.py`
- `d025_gate.py`
- `review_gate.py`
- `integration_gate.py`
- `delivery_integrity.py`
- `strict_runtime_gate.py`
- `security_scan.py`

### 6.8 Knowledge compiler

- **Purpose:** Convert source and runtime artifacts into a deterministic graph.
- **Responsibilities:** Discover files, parse, resolve symbols, extract relations, assign stable IDs, write nodes and revisions, build projections.
- **Location:** `validators/knowledge/compiler/`.
- **Inputs:** Project source, Git state, registry, compiler version.
- **Outputs:** `CompilerIR`, node files, revision files, projections.
- **Dependencies:** Python AST, tree-sitter, registry, writer.
- **Internal interactions:** Front ends augment parsed files. Resolve builds the IR. Writer persists it.
- **Failure conditions:** Parse diagnostics, registry lock failure, write failure, missing schema.

Entry point: `compile_project` in `validators/knowledge/compiler/resolve.py`.

### 6.9 Knowledge API

- **Purpose:** Provide read-only queries over compiled knowledge.
- **Responsibilities:** Query, search, callers, impact, explain, context assembly, contract filtering.
- **Location:** `validators/knowledge/api.py`.
- **Inputs:** Query text, symbol, filters, token budget, contract.
- **Outputs:** `KnowledgeResult`, `KnowledgeEnvelope`, `ContextBundle`.
- **Dependencies:** Registry, storage, projections, contract.
- **Internal interactions:** Reads node files and caches. Does not write knowledge.
- **Failure conditions:** Missing revision, stale graph, contract denial, invalid query.

### 6.10 Memory, experience, and skill stores

- **Purpose:** Persist verified learning.
- **Responsibilities:** Store records, index text, detect contradictions, decay confidence, version skills, verify skills.
- **Location:** `validators/memory/`, `validators/experience/`, `validators/skill/`, `validators/learning/`.
- **Inputs:** Verified work-order evidence, execution records, operator commands.
- **Outputs:** JSON records, SQLite indexes, skill manifests, retrieval results.
- **Dependencies:** SQLite FTS5, schemas, snapshot trust levels.
- **Internal interactions:** Experience feeds memory and pattern mining. Mining produces candidate skills. Skill verification promotes skills.
- **Failure conditions:** Schema failure, index corruption, failed verification, contradiction.

### 6.11 TUI

- **Purpose:** Provide a terminal control surface.
- **Responsibilities:** Render delivery state, accept commands, stream events, approve or reject plans, show operations and work orders.
- **Location:** `cli/tui/`.
- **Inputs:** Keyboard input, daemon events, daemon responses.
- **Outputs:** Terminal rendering, daemon RPC calls.
- **Dependencies:** Daemon client, terminal control, state model.
- **Internal interactions:** `app.py` composes `state.py`, `commands.py`, `layout.py`, `terminal.py`, `views.py`, `events.py`, `keyboard.py`.
- **Failure conditions:** Daemon offline, terminal resize, unsupported terminal, stream interruption.

### 6.12 MCP adapter

- **Purpose:** Expose governed tools to MCP clients.
- **Responsibilities:** Translate MCP requests, enforce tool registry, serve over stdio or daemon HTTP.
- **Location:** `validators/kernel/mcp/`.
- **Inputs:** MCP JSON-RPC requests.
- **Outputs:** MCP responses.
- **Dependencies:** `GovernedToolRegistry`, `McpProtocol`.
- **Internal interactions:** The daemon can mount the MCP protocol at `/mcp`.
- **Failure conditions:** Unknown tool, protocol mismatch, policy denial.

---

## 7. Repository Structure

| Path | Purpose | Important files |
|---|---|---|
| `cli/` | Command-line interface | `main.py`, `init.py`, `validate.py`, `daemon.py`, `graph.py`, `harness.py`, `memory.py`, `skill.py` |
| `cli/tui/` | Terminal user interface | `app.py`, `commands.py`, `state.py`, `layout.py`, `terminal.py`, `views.py`, `events.py` |
| `validators/kernel/` | Runtime kernel | `tools.py`, `contract.py`, `identity.py`, `sandbox.py`, `work_order_ops.py`, `settings.py`, `home.py` |
| `validators/kernel/daemon/` | Daemon and supervisor | `server.py`, `protocol.py`, `manager.py`, `storage.py`, `supervisor/` |
| `validators/harness/` | Harness and gates | `runner/`, `review_gate.py`, `integration_gate.py`, `delivery_integrity.py`, `d024_gate.py` |
| `validators/knowledge/` | Knowledge compiler and API | `compiler/`, `api.py`, `storage.py`, `writer.py`, `registry.py`, `projections/` |
| `validators/memory/` | Durable memory | `store.py`, `models.py`, `contradiction.py`, `decay.py`, `promotion.py` |
| `validators/experience/` | Experience records | `store.py`, `index.py`, `recorder.py`, `models.py` |
| `validators/skill/` | Procedural skills | `store.py`, `governor.py`, `selector.py`, `retriever.py`, `consumer.py` |
| `validators/learning/` | Pattern mining | `miner.py`, `cluster.py`, `distiller.py`, `normalizer.py` |
| `validators/verification/` | Verification pipeline | `pipeline.py`, `structural.py`, `replay.py`, `canary.py` |
| `validators/ingest/` | Attachment ingest | `store.py`, `parsers.py`, `models.py` |
| `schemas/` | JSON schemas | `work-order.schema.json`, `contract.schema.json`, `tree.schema.json`, `boot.schema.json` |
| `templates/` | Runtime templates | `templates/sync/`, `AGENTS.template.md`, `PLAN.template.md` |
| `migrations/` | Runtime migrations | `v1_0_0_to_v1_1_0.yaml` through `v3_0_0_to_v3_1_0.yaml` |
| `tests/` | Test suite | 286 `test_*.py` files |
| `docs/` | Design and governance documents | `architectures/`, `governance/`, `rfcs/`, `roadmap/` |
| `benchmarks/` | Benchmark script | `profile_calibration_benchmark.py` |
| `reports/` | Deep study | `STACKMIND_ORCHESTRATION_DEEP_STUDY.md` |

The repository root also contains `README.md`, `CHANGELOG.md`, `STACKMIND_BOOK.md`, `Stackmind.md`, `VERSION`, and `VERSION.md`.

`docs/` is listed in `.gitignore`, but documentation files exist in the working tree. Treat the working tree as the current documentation source.

---

# Part III — Application Behavior

## 8. Core Business Logic

### 8.1 Important entities

| Entity | Meaning | Storage |
|---|---|---|
| Project | A target repository with a runtime instance | Project directory |
| Runtime instance | The `.sync/` tree | `.sync/` |
| Agent | A named role | `.sync/runtime/TREE.yaml`, `.sync/agents/` |
| Work order | One unit of work | `.sync/work-orders/{ACTIVE,BLOCKED,COMPLETED}/WO-NNN.yaml` |
| Work-order index | Ledger of work orders | `.sync/work-orders/INDEX.yaml` |
| Contract | Scope and budget for an agent | `.sync/contracts/WO-NNN.yaml`, `.sync/agents/*.contract.yaml` |
| Plan | Approved delivery plan | `.sync/playbook/PLAN.md`, plan records |
| Session | A daemon conversation | Daemon state |
| Operation | One tracked execution | Daemon state |
| Run | One supervisor delivery lifecycle | `.sync/runtime/supervisor/run-*.yaml` |
| Review verdict | QA or architect decision | `.sync/reviews/` |
| Knowledge node | One compiled symbol or artifact | `.sync/knowledge/nodes/` |
| Memory record | Durable fact or preference | `.sync/memory/records/` |
| Experience record | Verified execution episode | `.sync/experience/records/` |
| Skill | Versioned procedure | `.sync/skills/` |

### 8.2 Business constraints

1. Only the architecture role may author plans, work orders, and contracts.
2. Only the QA role may author QA verdicts.
3. Only the architecture role may author final acceptance verdicts.
4. A worker may not approve its own work.
5. A work order must have a unique deliverable owner.
6. A work order may not be dispatched until its dependencies are satisfied.
7. A completed work order is immutable. A reopen must record provenance.
8. A revision must increase when an active work order changes.
9. A change to a code-affecting field invalidates dependent evidence.
10. A run may not complete without final acceptance and delivery integrity evidence.
11. A run stops when the turn budget reaches zero.
12. Canonical runtime writes are serialized by the runtime lock.

### 8.3 Validation rules

- JSON schemas validate work orders, contracts, boot files, trees, indexes, escalations, experiences, skills, memory records, and recovery decisions.
- `cli/validate.py` checks YAML syntax, structure, protocol compliance, boot integrity, and knowledge invariants.
- `validators/knowledge/validate.py` checks node identity, birth hashes, alias uniqueness, node bijection, and storage layout.
- The tool gateway checks path containment, contract scope, and operation policy.
- The harness checks deliverable content, placeholders, imports, syntax, and test evidence.

### 8.4 State transitions

Work-order states from `schemas/work-order.schema.json`:

`READY`, `PENDING`, `ACTIVE`, `BLOCKED`, `COMPLETE`, `COMPLETED`, `FAILED`, `CANCELLED`, `SUPERSEDED`.

Supervisor phases from `validators/kernel/daemon/supervisor/models.py`:

`INIT`, `PLANNING`, `AWAITING_APPROVAL`, `AUTHORING`, `AUTHORING_READINESS_GATE`, `ARCHITECT_REPAIR`, `DISPATCHING`, `EXECUTING`, `QA_REVIEW`, `ARCHITECT_RECOVERY_DECISION`, `INTEGRATION_REVIEW`, `FINAL_REVIEW`, `PRODUCT_READY`, `GITOPS`, `WAITING_FOR_HUMAN`, `COMPLETE`, `FAILED`, `BLOCKED`.

The normal path is:

`INIT → PLANNING → AWAITING_APPROVAL → AUTHORING → AUTHORING_READINESS_GATE → DISPATCHING → EXECUTING → INTEGRATION_REVIEW → FINAL_REVIEW → PRODUCT_READY → GITOPS → COMPLETE`.

`QA_REVIEW` is defined and mapped to the integration review handler in `core.py`.
`ARCHITECT_REPAIR` and `ARCHITECT_RECOVERY_DECISION` are repair paths.
`WAITING_FOR_HUMAN`, `BLOCKED`, and `FAILED` are stop states.

### 8.5 Calculations

- **Turn budget:** `start_run` sets `initial_budget` from `STACKMIND_TURN_BUDGET`. If the variable is absent, the code uses `18 + 5 * 1`, which equals 23. The run cap defaults to `max(initial_budget, 500)`.
- **Stage allocation:** planning gets `min(initial_budget, 4)`. Implementation gets `max(0, initial_budget - 8)`. Verification reserve gets `min(4, initial_budget)`.
- **Node identity:** `TYPE-first16(SHA256(path:qualified_name))`. The prefix comes from `KIND_PREFIXES` in `validators/knowledge/registry.py`.
- **Content hash:** SHA-256 over normalized bytes. Line endings are normalized to LF.
- **Evidence hash:** SHA-256 over canonical JSON evidence.
- **Context budget:** The knowledge API estimates tokens and truncates to the requested budget.

### 8.6 Decision logic

- The supervisor makes at most one transition per `advance()` call.
- Dependency evaluation returns `SATISFIED`, `WAITING`, or `INVALID`.
- Only `SATISFIED` work orders are dispatchable.
- `INVALID` dependencies route to authorized repair.
- A failed authoring operation routes to `ARCHITECT_REPAIR`. The supervisor does not synthesize replacement business work orders after an authoring failure.
- A QA `PASS` with contradictory findings can route to rework.
- A `COMPLETE` state is re-evaluated. A violation moves the run to `FAILED`.

### 8.7 Important exceptions

| Exception | Raised by | Meaning |
|---|---|---|
| `OperationContentionError` | Session manager | Another root operation is active |
| `BudgetExhaustedError` | Supervisor | Turn budget is zero |
| `RevisionConflictError` | Tool gateway | Work-order revision is stale |
| `ContractAccessDenied` | Contract layer | Path or operation is outside scope |
| `ContractExpiredError` | Contract layer | Contract is no longer valid |
| `LoopSafetyError` | Harness | Repeated tool loop detected |
| `ToolLimitExceededError` | Provider gateway | Tool call limit reached |
| `ProviderStreamInterruptedError` | Provider gateway | Model stream ended early |
| `D024ViolationError` | D024 gate | QA approval is missing or invalid |
| `StateIntegrityError` | State store | Persisted state failed integrity checks |
| `ReplayAttackError` | State store | Replayed state token detected |
| `DaemonRestartFailClosedError` | State store | Session key lost after restart |

---

## 9. Application Workflows

### 9.1 Workflow: Initialize a runtime instance

**Trigger:** Operator runs `stackmind init <path>`.

**Input:** Target path, optional name, optional agent list, optional `--no-git`.

**Validation:**

1. The target `.sync/` must not exist.
2. The templates directory must exist.
3. The rendered result must contain required files and directories.

**Processing steps:**

1. `cli/main.py` parses arguments.
2. `cli/init.py` resolves defaults.
3. The code computes the protocol digest hash.
4. The code builds the template context.
5. The code writes `.gitignore`.
6. The code creates `.sync/` from `templates/sync/`.
7. The code mirrors schemas into `.sync/schemas/`.
8. The code writes `PROTOCOL_DIGEST.hash`.
9. The code initializes Git repositories unless `--no-git` is set.
10. The code validates the result.
11. The code registers the project in `~/.stackmindcli/projects.json`.
12. The code seeds the authoritative plan when a plan file exists.

**Component interactions:** CLI → init → templates → validation → project registry.

**Database operations:** None. The workflow writes files.

**External calls:** `git init` and `git commit` when Git is available.

**Output:** A runtime instance and a success panel.

**Error conditions:** Existing `.sync/`, missing templates, validation errors, Git unavailable.

### 9.2 Workflow: Start a daemon and create a session

**Trigger:** Operator runs `stackmind daemon start` or `stackmind tui`.

**Input:** Port, workspace path.

**Validation:**

1. The port must not already serve a StackMind daemon.
2. The workspace must resolve.
3. The daemon state directory must be writable.

**Processing steps:**

1. `cli/daemon.py` checks health on the requested port.
2. `LocalDaemon` creates the state directory.
3. `LocalDaemon` loads or creates `.daemon_token`.
4. `LocalDaemon` creates `SessionManager` and `JsonRpcProtocol`.
5. `LocalDaemon` starts `_DaemonHTTPServer`.
6. The CLI writes `daemon.pid` with the process ID and port.
7. A client sends `session.create` to `/rpc`.
8. The manager creates a session record and persists state.

**Output:** A listening daemon and a session ID.

**Error conditions:** Port in use, permission failure, invalid request, state persistence failure.

### 9.3 Workflow: Submit a product goal and run the lifecycle

**Trigger:** Operator sends a prompt through the TUI or `session.turn`.

**Input:** Session ID, prompt, optional role, agent, work-order ID.

**Validation:**

1. The session must exist.
2. The session must not have an active conflicting operation.
3. The turn budget must be positive.
4. The agent and role must be known.

**Processing steps:**

1. `SessionManager.start_turn` creates an operation.
2. The manager selects the agent and provider.
3. The harness builds context from the knowledge API, memory, skills, and work orders.
4. The provider returns text and tool calls.
5. The tool gateway authorizes and executes each tool call.
6. The harness verifies the result.
7. The manager records the operation result and publishes events.
8. The supervisor reads the result and calls `advance()`.
9. `advance()` performs at most one transition.
10. The loop continues until a terminal state or a human wait state.

**Plan approval path:**

1. `PLANNING` dispatches the architecture agent.
2. The agent writes `PLAN.md`.
3. The supervisor validates the plan and enters `AWAITING_APPROVAL`.
4. The operator sends `plan.approve` or `plan.reject`.
5. Approval moves the run to `AUTHORING`.
6. Rejection moves the run to `FAILED` or a repair path.

**Authoring path:**

1. `AUTHORING` dispatches the architecture agent to write work orders and contracts.
2. The supervisor discovers authored work orders from disk.
3. `AUTHORING_READINESS_GATE` validates coverage, ownership, dependencies, and contracts.
4. A failed gate enters `ARCHITECT_REPAIR`.
5. A passed gate enters `DISPATCHING`.

**Execution path:**

1. `DISPATCHING` selects eligible work orders.
2. The supervisor enforces the concurrency cap.
3. The supervisor starts one turn per eligible work order.
4. `EXECUTING` monitors operations and QA flow.
5. Completed work orders move to the completed set.
6. Failed work orders route to recovery or repair.
7. When all work is complete, the run enters `INTEGRATION_REVIEW`.

**Review path:**

1. The architecture agent reviews the integrated product.
2. The integration gate evaluates deterministic evidence.
3. A failure routes findings back to workers for bounded rework.
4. A pass enters `FINAL_REVIEW`.
5. The architecture agent writes a final acceptance verdict.
6. A pass enters `PRODUCT_READY`.
7. `PRODUCT_READY` dispatches GitOps.
8. `GITOPS` performs release operations.
9. `COMPLETE` re-evaluates delivery integrity.
10. A violation moves the run to `FAILED`.

**Output:** A completed run, a blocked run, a failed run, or a human wait state.

**Error conditions:** Budget exhaustion, timeout, provider failure, gate failure, invalid dependency, integrity violation.

### 9.4 Workflow: Execute one harness turn

**Trigger:** `stackmind harness run-once <agent>` or a daemon turn.

**Input:** Agent, project path, optional work-order ID, optional prompt.

**Validation:**

1. The project must contain `.sync/`.
2. The agent must have protocol scaffolding.
3. The task must exist.
4. The contract must permit the requested writes.

**Processing steps:**

1. `AgentRunner.run_once` loads `TREE.yaml`.
2. The runner ensures protocol citizenship.
3. The runner discovers a work order or an inbox item.
4. The runner resolves the agent-specific deliverable.
5. The runner builds the prompt and context.
6. The runner calls the provider.
7. The runner parses tool calls.
8. The tool gateway authorizes and executes each call.
9. The runner stages the workspace.
10. The runner verifies the staged diff.
11. The runner writes the result back.
12. The runner records completion evidence.

**Output:** `HarnessRunResult` with status, persistence flag, task ID, report path, and metadata.

**Error conditions:** No task (`idle`), contract denial, tool limit, loop safety, provider interruption, verification failure.

### 9.5 Workflow: Build and query the knowledge graph

**Trigger:** `stackmind graph build`, `graph update`, or a knowledge query.

**Input:** Project path, agent name, optional changed paths.

**Validation:**

1. The project path must exist.
2. The registry must be readable.
3. The write lock must be available for writes.

**Processing steps:**

1. `compile_project` discovers source files.
2. The parser builds `ParsedFile` records.
3. Framework compilers augment the parsed files.
4. Resolution assigns stable node IDs through the registry.
5. The compiler builds `CompilerIR`.
6. `KnowledgeWriter` writes node files and a revision file.
7. The writer reconciles vanished nodes and detects renames.
8. `build_projections` writes the reverse index, search index, and metrics.
9. `enqueue_stale_nodes` queues optional AI enrichment.
10. A query reads the revision, nodes, and projections.

**Output:** A revision ID, node count, edge count, and projection counts.

**Error conditions:** Parse diagnostics, lock failure, write failure, missing schema, stale graph.

### 9.6 Workflow: Capture learning

**Trigger:** `stackmind experience capture`, `stackmind memory compile`, `stackmind learn mine`, or `stackmind skill promote`.

**Input:** Verified work orders, execution records, operator commands.

**Processing steps:**

1. The experience recorder captures a verified episode.
2. The experience store writes an immutable JSON record.
3. The experience index updates the SQLite FTS5 index.
4. Memory compilation extracts candidate memories.
5. Promotion policy decides whether a candidate becomes active.
6. Pattern mining clusters eligible episodes.
7. The distiller creates a candidate skill.
8. The skill verification pipeline runs structural, replay, and canary stages.
9. A passed skill can be promoted to active.

**Output:** Experience records, memory records, candidate skills, active skills.

**Error conditions:** Ineligible evidence, schema failure, failed verification, contradiction.

---

## 10. Data Architecture

### 10.1 Data model overview

StackMind does not use a relational database for runtime state.
It uses a file-based model with explicit schemas.
SQLite is used only for full-text indexes.

### 10.2 Runtime files

| Path | Format | Key | Purpose |
|---|---|---|---|
| `.sync/runtime/TREE.yaml` | YAML | `agents` | Agent status and work-order counts |
| `.sync/runtime/boot/<agent>.boot.yaml` | YAML | `agent` | Agent boot snapshot |
| `.sync/work-orders/INDEX.yaml` | YAML | `orders[].id` | Work-order ledger |
| `.sync/work-orders/ACTIVE/WO-NNN.yaml` | YAML | `id` | Active work |
| `.sync/work-orders/BLOCKED/WO-NNN.yaml` | YAML | `id` | Blocked work |
| `.sync/work-orders/COMPLETED/WO-NNN.yaml` | YAML | `id` | Completed work |
| `.sync/contracts/WO-NNN.yaml` | YAML | `work_order` | Agent scope and budget |
| `.sync/agents/<agent>.contract.yaml` | YAML | `agent_id` | Agent-level contract |
| `.sync/reviews/**` | JSON or YAML | verdict subject | QA and final review evidence |
| `.sync/runtime/supervisor/run-*.yaml` | YAML | `run_id` | Supervisor state |
| `.sync/runtime/supervisor/budget.json` | JSON | run | Budget projection |
| `.sync/runtime/daemon/daemon-state.json` | JSON | `sessions` | Daemon state |
| `.sync/knowledge/nodes/<kind>/<bucket>/<node>.json` | JSON | `node_id` | Knowledge node |
| `.sync/knowledge/revisions/<n>.json` | JSON | revision | Compile revision |
| `.sync/knowledge/registry/<bucket>/<node>.json` | JSON | `node_id` | Symbol identity |
| `.sync/memory/records/<id>.json` | JSON | `memory_id` | Memory record |
| `.sync/experience/records/<id>.json` | JSON | `experience_id` | Experience record |
| `.sync/skills/manifests/<name>/v<n>.json` | JSON | name and version | Skill version |
| `.sync/skills/active/<name>.json` | JSON | name | Active skill pointer |

### 10.3 Work-order schema

`schemas/work-order.schema.json` requires:

- `id` with pattern `^WO-[0-9]{3}$`.
- `type` from a fixed enum.
- `title`.
- `status` from a fixed enum.
- `priority` with pattern `^P[0-3]$`.
- `assigned_agents`.
- `dependencies`.

Important optional fields:

- `deliverable`: type, path, description.
- `deliverables`: array or object.
- `acceptance_criteria`.
- `test_plan`.
- `implementation_estimate`.
- `revision`.
- `plan_binding_hash`.
- `evidence_stale`.
- `revalidation_history`.
- `amendments`.
- `completion_history`.
- `reopened_from`.
- `milestone_id`.
- `scope`.
- `quality_gates`.

### 10.4 Relationships

- A work order has zero or one primary deliverable and zero or more additional deliverables.
- A work order has zero or more dependencies. Dependencies form a directed acyclic graph.
- A work order has zero or one contract.
- A contract has one agent and one work order.
- A run has one session and many operations.
- A session has many operations.
- An operation can have child operations.
- A knowledge revision has many nodes.
- A node has one registry record.
- A memory record can reference an experience record.
- A skill has many versions and one active pointer.

### 10.5 Primary keys and foreign keys

The file model uses logical keys, not database constraints.

| Entity | Primary key | Logical foreign keys |
|---|---|---|
| Work order | `id` | `dependencies[]`, `plan_ref`, `contract_ref` |
| Contract | `work_order` | `agent_id` |
| Operation | `operation_id` | `session_id`, `parent_operation_id`, `work_order_id` |
| Session | `session_id` | workspace |
| Run | `run_id` | `session_id` |
| Knowledge node | `node_id` | `path`, `qualified_name` |
| Registry record | `node_id` | `birth_key`, `aliases[]` |
| Memory record | `memory_id` | `project_id`, evidence references |
| Experience record | `experience_id` | `work_order_id`, `agent_id` |
| Skill | `name` and `version` | provenance references |

### 10.6 Indexes and constraints

- `INDEX.yaml` is the work-order ledger.
- The reverse index maps target nodes to inbound edges.
- The search index maps tokens to nodes.
- The metrics projection stores graph counts.
- SQLite FTS5 indexes memory and experience text.
- JSON schemas enforce required fields and enums.
- The registry enforces unique birth keys and aliases.
- The knowledge validator enforces node-to-registry bijection.

### 10.7 Data lifecycle

1. A work order is created in `ACTIVE`.
2. A completed work order moves to `COMPLETED`.
3. A blocked work order moves to `BLOCKED`.
4. A superseded or cancelled work order is archived with a reason.
5. A knowledge node is written on compile.
6. A vanished node is deleted or aliased after rename detection.
7. A memory record can decay, be superseded, or be soft-deleted.
8. A skill version is immutable. Promotion changes the active pointer.

### 10.8 Data ownership

- The architecture role owns plans, work orders, contracts, and final reviews.
- The QA role owns QA verdicts.
- Workers own their declared deliverables.
- The compiler owns knowledge artifacts.
- The runtime owns daemon state and supervisor state.
- The operator owns approvals and resumes.

### 10.9 Data retention

No automatic retention policy was identified for work orders, reviews, knowledge revisions, or daemon events.
The work-order journal has bounded in-memory and on-disk limits, but the JSONL audit is append-only.
Memory has decay and soft-delete behavior.
Skill versions are retained.

**Requires verification:** Confirm the intended retention period for `.sync/reviews/`, `.sync/runtime/daemon/`, and `.sync/knowledge/revisions/`.

---

## 11. API Reference

### 11.1 Transport

- Base URL: `http://127.0.0.1:<port>`.
- Default port: `8765`.
- RPC path: `/rpc`.
- MCP path: `/mcp`.
- Health path: `/health`.
- Event stream path: `/events`.
- Content type: `application/json`.
- Maximum request body: 16 MB by default.
- Maximum concurrent requests: 64 by default.
- Client socket timeout: 30 seconds by default.

### 11.2 Authentication

Administrative methods require one of these:

1. A bearer token that matches `.sync/runtime/daemon/.daemon_token`.
2. An interactive console confirmation.

The console confirmation fails closed in headless mode.
The token file is created with mode `0600` when the platform supports it.

Administrative methods:

- `run.resume`
- `run.re_attest`
- `run.approve`
- `run.reject`
- `session.pause`
- `session.cancel`

### 11.3 JSON-RPC methods

#### Health

| Method | Purpose | Parameters | Result |
|---|---|---|---|
| `health.version` | Report versions and capabilities | `protocol_version` optional | `package_version`, `protocol_version`, `capabilities` |

If `protocol_version` does not match, the server returns error `-32004`.

#### Sessions

| Method | Purpose | Parameters | Result |
|---|---|---|---|
| `session.create` | Create a session | Manager parameters | Session record |
| `session.get` | Get a session | `session_id` | Session record |
| `session.attach` | Attach to a session | `session_id` | Session record |
| `session.list` | List sessions | None | Session list |
| `session.history` | Get session history | `session_id` | History |
| `session.pause` | Pause a session | `session_id` | Updated session |
| `session.resume` | Resume a session | `session_id` | Updated session |
| `session.cancel` | Cancel a session | `session_id` | Updated session |
| `session.close` | Close a session | `session_id` | Updated session |
| `session.turn` | Start a turn | `session_id`, `prompt`, optional turn parameters | Operation record |
| `operation.turn` | Alias for `session.turn` | Same | Operation record |
| `session.approval` | Record an approval | `session_id`, `approved`, `reason` | Updated session |

#### Operations

| Method | Purpose | Parameters | Result |
|---|---|---|---|
| `operation.begin` | Begin an operation | `session_id`, `operation`, optional metadata | Operation record |
| `operation.get` | Get an operation | `operation_id` | Operation record |
| `operation.children` | List child operations | `operation_id` | Child list |
| `operation.list` | List operations | `session_id` optional | Operation list |
| `operation.cancel` | Cancel an operation | `operation_id`, `cascade` | Updated operation |

#### Plans

| Method | Purpose | Parameters | Result |
|---|---|---|---|
| `plan.propose` | Propose a plan | `session_id`, `plan_id`, `title`, `content` | Plan record |
| `plan.get` | Get a plan | `session_id`, `plan_id` optional | Plan record |
| `plan.approve` | Approve a plan | `session_id`, `plan_id`, `reason` | Plan record |
| `plan.reject` | Reject a plan | `session_id`, `plan_id`, `reason` | Plan record |

#### Runs

| Method | Purpose | Parameters | Result |
|---|---|---|---|
| `run.get` | Get the active run | `session_id` | Run record |
| `run.reviews` | Get run reviews | `session_id`, `run_id` optional | Review list |
| `run.approve` | Approve a run | `session_id`, `reason` | Run record |
| `run.reject` | Reject a run | `session_id`, `reason` | Run record |
| `run.resume` | Resume a run | `session_id`, `run_id` optional | Run record |
| `run.re_attest` | Re-attest a run | `session_id`, `human_signature`, `confirmed_budget`, `confirmed_counters` | Run record |

#### Work orders

| Method | Purpose | Parameters | Result |
|---|---|---|---|
| `work_order.execute` | Execute a work order | `session_id`, `work_order_id`, optional prompt | Operation record |

#### Backends and roles

| Method | Purpose | Parameters | Result |
|---|---|---|---|
| `backend.list` | List backends | None | Backend list |
| `role.list` | List roles | None | Role list |
| `role.configureBackend` | Configure a role backend | `role`, `backend`, `model`, `credentialRef` | Role configuration |

#### Settings

| Method | Purpose | Parameters | Result |
|---|---|---|---|
| `settings.get` | Get settings | `workspace` optional | Settings object |
| `settings.update` | Update settings | `settings`, `workspace` optional | Updated settings |

#### Events and agents

| Method | Purpose | Parameters | Result |
|---|---|---|---|
| `event.list` | List events | `session_id` optional, `after`, `limit` | Event list |
| `agent.list` | List agents | `sessionId` or `session_id`, `operationId` optional | Agent list |
| `agent.cancel` | Cancel an agent | `agentId` or `operationId`, optional `sessionId` | Cancellation result |
| `agent.inspect` | Inspect an agent | `agentId` or `operationId`, optional `sessionId`, `after` | Agent detail |

### 11.4 HTTP endpoints

| Method | Path | Purpose | Response |
|---|---|---|---|
| `GET` | `/health` | Health check | `{"status":"ok","sessions":N}` |
| `GET` | `/events` | SSE event stream | `text/event-stream` |
| `POST` | `/rpc` | JSON-RPC | JSON-RPC response |
| `POST` | `/mcp` | MCP JSON-RPC | MCP response |

### 11.5 HTTP status codes

| Code | Meaning |
|---|---|
| `200` | Success |
| `202` | Accepted with no response body |
| `400` | Invalid JSON, invalid Content-Length, or invalid query |
| `404` | Unknown path or MCP not configured |
| `411` | Missing Content-Length |
| `413` | Request body too large |
| `500` | Internal error |
| `503` | Too many concurrent requests |

### 11.6 JSON-RPC error codes

| Code | Meaning |
|---|---|
| `-32600` | Invalid request |
| `-32601` | Method not found |
| `-32602` | Invalid params |
| `-32603` | Internal error |
| `-32001` | Session not found |
| `-32002` | Operation not found, agent not found, contention, or budget exhausted |
| `-32003` | Policy denied |
| `-32004` | Protocol mismatch |
| `-32005` | Request cancelled |

### 11.7 Request example

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "health.version",
  "params": {"protocol_version": 1}
}
```

### 11.8 Response example

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "result": {
    "package_version": "3.22.0",
    "protocol_version": 1,
    "capabilities": [
      "session",
      "operation",
      "events",
      "cooperative_cancellation",
      "executionBackends",
      "subagents"
    ]
  }
}
```

### 11.9 CLI reference

| Command | Purpose |
|---|---|
| `stackmind init <path>` | Create a runtime instance |
| `stackmind validate [path]` | Validate runtime health |
| `stackmind doctor [path]` | Check compatibility and agent health |
| `stackmind migrate [path]` | Apply runtime migrations |
| `stackmind lock {acquire,release,status}` | Manage the write lock |
| `stackmind shutdown <agent>` | Validate handoff and stop an agent |
| `stackmind promote <agent>` | Promote a draft boot snapshot |
| `stackmind daemon {start,stop,status,restart}` | Manage the daemon |
| `stackmind tui` | Start the terminal interface |
| `stackmind graph <subcommand>` | Build and query knowledge |
| `stackmind harness run-once <agent>` | Run one governed turn |
| `stackmind analyze {runtime,flows}` | Run analysis providers |
| `stackmind experience <subcommand>` | Manage experience records |
| `stackmind skill <subcommand>` | Manage procedural skills |
| `stackmind learn <subcommand>` | Mine patterns and distill skills |
| `stackmind memory <subcommand>` | Manage durable memory |
| `stackmind projects <subcommand>` | Manage the project registry |
| `stackmind attach <file>` | Ingest an attachment |
| `stackmind attachments` | List attachments |

---

# Part IV — Security and Reliability

## 12. Security Architecture

### 12.1 Authentication

- The daemon binds to loopback by default.
- The daemon creates a random token at `.sync/runtime/daemon/.daemon_token`.
- Administrative methods require the token or a console confirmation.
- Headless mode rejects console confirmation.
- Model provider credentials come from settings or environment variables.

### 12.2 Authorization

- `AuthorizationPolicy` lists permitted operations.
- `AgentContract` lists allowed and denied paths.
- `ContractEvaluator` checks an operation against the contract.
- The architecture role can write only governance paths and selected root documents.
- Workers can write only their contract scope.
- QA can write review paths.
- The tool gateway rejects path escapes.

### 12.3 Role-based access control

The role map is:

| Agent | Role |
|---|---|
| `claude` | architecture |
| `codex` | backend |
| `gemini` | frontend |
| `gemma` | QA |
| `local-llm` | GitOps |

The supervisor uses this map for dispatch and review authority.

### 12.4 Input validation

- JSON-RPC validates the envelope and parameter types.
- JSON schemas validate runtime artifacts.
- The tool gateway validates paths and contract scope.
- The sandbox validates commands against a denylist.
- The daemon limits body size and concurrency.
- The knowledge validator checks identity invariants.

### 12.5 Data protection

- Runtime state is plain text YAML and JSON.
- Secrets in settings are stored as plain text in `settings.json`.
- The daemon token file uses mode `0600` when supported.
- The settings writer does not set restrictive permissions.
- The repository `.gitignore` excludes `.sync/` and `graphify-out/`.

**Confirmed weakness:** Provider API keys are stored in plain text in settings files. Protect the file with operating system permissions. Do not commit it.

### 12.6 Secret management

- Provider keys can come from environment variables: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `OPENROUTER_API_KEY`, `CUSTOM_API_KEY`.
- The settings loader reads keys from the environment when it creates default settings.
- The contract layer denies paths that match secret patterns.
- The security scanner detects hardcoded secret fallbacks and debug flags.

### 12.7 Network security

- The default bind address is `127.0.0.1`.
- The daemon uses HTTP, not HTTPS.
- Do not expose the daemon port to an untrusted network.
- The CLI health check bypasses system proxies.

### 12.8 Session management

- Sessions are persisted in daemon state.
- Operations are tracked with parent and child links.
- Cancellation is cooperative.
- A daemon restart requires human re-attestation for active runs.
- Session state includes a fail-closed integrity check.

### 12.9 Security-sensitive operations

- Work-order amendments.
- Contract changes.
- QA verdicts.
- Final acceptance.
- Git operations.
- Command execution.
- File writes outside the workspace.
- Secret access.

### 12.10 Missing or unverified controls

- No transport encryption.
- No user account system.
- No multi-user authorization.
- No audit log signing.
- No rate limit per client.
- No automatic secret redaction in all logs.
- No verified file permission policy for settings files.
- No verified sandbox behavior on every supported operating system.

Mark these as **Requires verification** before production use.

---

## 13. Error Handling and Logging

### 13.1 Error-handling strategy

- Fail closed at governance boundaries.
- Return typed errors.
- Persist state before and after consequential writes.
- Reconcile interrupted operations after restart.
- Keep the last valid daemon state as a backup.
- Stop a run at a human wait state when recovery is unsafe.

### 13.2 Exception management

- The JSON-RPC protocol maps exceptions to error codes.
- The supervisor maps operation failures to phases and retry budgets.
- The harness maps provider failures to result statuses.
- The tool gateway maps contract failures to denial results.
- The knowledge writer releases the lock in `finally`.

### 13.3 Logging configuration

- Modules use Python `logging`.
- The supervisor logger is `stackmind.supervisor`.
- The daemon writes request exceptions to `.sync/runtime/daemon/daemon.log`.
- The daemon suppresses request logs to avoid corrupting the TUI screen.
- No central logging configuration file was identified.

### 13.4 Log levels

The code uses standard Python levels: `DEBUG`, `INFO`, `WARNING`, `ERROR`, `EXCEPTION`.
The default level is set by the Python logging configuration, not by the project.

**Requires verification:** Confirm the intended default log level and log rotation policy.

### 13.5 Error reporting

- CLI commands print errors with `rich`.
- The daemon returns JSON-RPC errors.
- The TUI displays operation errors and blockers.
- The supervisor persists error text in `RunState.error`.
- Gates persist evidence with failure reasons.

### 13.6 Retry behavior

- The supervisor retries transient provider failures within a budget.
- The supervisor retries integration review within a limit.
- The supervisor retries GitOps within a limit.
- The harness retries lock acquisition.
- The provider gateway handles rate limits with backoff.
- The daemon does not retry a failed request automatically.

### 13.7 Failure recovery

- Daemon state loads from primary, pending, or backup files.
- The supervisor reconciles attempts after restart.
- Work-order operations reconcile pending journal records.
- A run that loses its session key requires human re-attestation.
- A `COMPLETE` run that fails integrity re-evaluation moves to `FAILED`.

---

## 14. Performance and Scalability

### 14.1 Performance-sensitive components

- Full knowledge compilation.
- Incremental knowledge update.
- Large work-order graphs.
- Provider streaming.
- Daemon request handling.
- TUI redraw.
- SQLite full-text search.

### 14.2 Database query patterns

- Knowledge queries read one revision and selected node files.
- Reverse lookups read the reverse-index projection.
- Search reads the search projection.
- Memory and experience search use SQLite FTS5.
- Work-order discovery scans bucket directories.
- The supervisor lists session operations on each advance.

### 14.3 Caching

- The knowledge API caches the loaded IR.
- The registry caches records and indexes.
- Embeddings use a content-hash cache.
- The TUI caches transcript state.
- The daemon keeps sessions and operations in memory.

### 14.4 Background processing

- The knowledge watcher polls for changes.
- The enrichment queue processes stale nodes.
- The daemon runs turn threads.
- The supervisor runs in the daemon process.
- No external job queue is used.

### 14.5 Concurrency

- The daemon uses `ThreadingHTTPServer`.
- A bounded semaphore limits concurrent requests.
- `AgentConcurrencyLimiter` limits concurrent agents.
- The default agent concurrency is 2.
- The write lock serializes canonical writes.
- The supervisor can dispatch sibling work orders in a batch.

### 14.6 Resource management

- The sandbox has a memory cap. The default is 4096 MB.
- The daemon limits request body size.
- The daemon limits concurrent requests.
- The harness limits tool calls per turn.
- The supervisor limits turns with a budget.
- The knowledge writer uses atomic replace.

### 14.7 Scaling strategy

The current design scales by:

- Adding projects, not by clustering the daemon.
- Using incremental compilation.
- Using local caches.
- Using bounded concurrency.

The design does not provide horizontal scaling of the daemon.
It does not provide a shared runtime across machines.

### 14.8 Known bottlenecks

- Full graph compilation reads and parses the whole source tree.
- Daemon state is a single JSON document. Each save rewrites the document.
- The supervisor polls operations.
- Large work-order sets increase directory scans.
- Provider latency dominates turn time.
- TUI redraw cost grows with transcript size.

### 14.9 Measured performance

No runtime benchmark was executed during this review.
The only measured value is test collection: `pytest --collect-only -q` collected 4,117 tests in 3.36 seconds on the review host.

Do not treat theoretical expectations as measurements.

---

# Part V — Engineering Operations

## 15. Development Environment Setup

### 15.1 Prerequisites

- Python 3.10 or newer.
- Git.
- A terminal.
- Optional: Ollama for local models.
- Optional: provider API keys.

The review host used Python 3.13.9 in `.venv` and Python 3.12.10 on the system path.

### 15.2 Obtain the source code

```bash
git clone https://github.com/Abhishek3670/stackmind.git
cd stackmind
```

### 15.3 Create a virtual environment

```bash
python -m venv .venv
source .venv/Scripts/activate
```

On Linux or macOS, use `source .venv/bin/activate`.

### 15.4 Install dependencies

```bash
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

For embeddings:

```bash
python -m pip install -e ".[dev,embeddings]"
```

### 15.5 Configure environment variables

Set only the variables that you need.

```bash
export ANTHROPIC_API_KEY="..."
export OPENAI_API_KEY="..."
export GEMINI_API_KEY="..."
export OLLAMA_HOST="http://localhost:11434"
```

Do not commit keys.

### 15.6 Configure the runtime

The CLI creates default settings in `~/.stackmindcli/settings.json`.
A workspace can have `.sync/settings.json`.
The settings panel in the TUI can update provider and role configuration.

### 15.7 Initialize a test project

```bash
stackmind init ./demo-project --name "Demo Project"
```

### 15.8 Validate the project

```bash
stackmind validate ./demo-project
stackmind doctor ./demo-project
```

### 15.9 Build the knowledge graph

```bash
stackmind graph build -p ./demo-project
stackmind graph stats -p ./demo-project
```

### 15.10 Start the daemon

```bash
stackmind daemon start -p 8765 -w ./demo-project
```

### 15.11 Verify startup

```bash
curl http://127.0.0.1:8765/health
```

Expected response:

```json
{"status": "ok", "sessions": 0}
```

### 15.12 Start the TUI

```bash
stackmind tui -w ./demo-project
```

The TUI prepares the project and starts a daemon when needed.
It stops the daemon it started when the TUI exits.

### 15.13 Run tests

```bash
python -m pytest
```

Collect only:

```bash
python -m pytest --collect-only -q
```

### 15.14 Run lint

```bash
ruff check .
```

### 15.15 Setup verification status

Verified during this review:

- `python -m cli.main --help` works.
- `python -m cli.main graph --help` works.
- `python -m cli.main memory --help` works.
- `python -m cli.main skill --help` works.
- `python -m pytest --collect-only -q` collects 4,117 tests.
- `python -m pytest` runs the full suite. The result is 3,949 passed, 165 failed, 4 skipped, and 1 xfailed.

Not verified during this review:

- A fresh `pip install -e .` in a clean environment.
- A fresh `stackmind init` and `stackmind validate` run.
- A live provider call.
- A migration apply and rollback.
- TUI visual behavior.

---

## 16. Configuration Reference

### 16.1 Configuration files

| File | Scope | Purpose |
|---|---|---|
| `~/.stackmindcli/settings.json` | Global | Providers, roles, execution profile |
| `~/.stackmindcli/setting.json` | Global | Alias of the global settings file |
| `~/.stackmindcli/projects.json` | Global | Project registry |
| `<project>/.sync/settings.json` | Project | Project settings |
| `<project>/.sync/setting.json` | Project | Alias |
| `<project>/settings.json` | Project | Root settings fallback |
| `<project>/.sync/RUNTIME_VERSION` | Project | Runtime protocol version |
| `<project>/.sync/runtime/TREE.yaml` | Project | Agent and work-order state |
| `<project>/.sync/work-orders/INDEX.yaml` | Project | Work-order ledger |
| `<project>/.sync/agents/*.contract.yaml` | Project | Agent contracts |
| `<project>/.sync/contracts/*.yaml` | Project | Work-order contracts |

### 16.2 Settings fields

| Field | Default | Meaning |
|---|---|---|
| `execution_profile` | `medium` | Execution profile |
| `govern_verbosity` | `tree` | Governance display mode |
| `laya_mode` | `active` | Recovery decision mode |
| `client_timeout` | `0` | Interactive turn deadline. Zero disables it |
| `provider_turn_timeout` | `0` | Provider turn timeout |
| `stream_idle_timeout` | `600` | Stream silence timeout in seconds |
| `max_concurrent_agents` | `2` | Concurrent agent limit |
| `providers` | Default provider set | Provider configuration |
| `roles` | Default role map | Role to provider and model map |

### 16.3 Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `STACKMIND_HOME` | `~/.stackmindcli` | Global home override |
| `STACKMIND_TURN_BUDGET` | `23` | Initial turn budget |
| `STACKMIND_RUN_BUDGET_CAP` | `max(initial, 500)` | Run budget cap |
| `STACKMIND_MAX_CONCURRENT_AGENTS` | `2` | Agent concurrency |
| `STACKMIND_MAX_REQUEST_BODY_SIZE` | `16777216` | Daemon body limit |
| `STACKMIND_MAX_CONCURRENT_REQUESTS` | `64` | Daemon request limit |
| `STACKMIND_CLIENT_SOCKET_TIMEOUT` | `30` | Client socket timeout |
| `STACKMIND_STRICT_GATES_MODE` | `shadow` | Strict runtime gate mode |
| `STACKMIND_SANDBOX_MEMORY_MB` | `4096` | Sandbox memory cap |
| `STACKMIND_ALLOW_GIT_PUSH` | unset | Permit Git push |
| `STACKMIND_MOUSE` | unset | TUI mouse control |
| `STACKMIND_ASCII_GLYPHS` | unset | ASCII-only TUI glyphs |
| `STACKMIND_NO_COLOR` | unset | Disable color |
| `STACKMIND_TUI_DIAGNOSTICS` | unset | TUI diagnostics |
| `SUPERVISOR_HEADLESS` | `0` | Headless supervisor mode |
| `CI` | `0` | CI mode fallback |
| `SUPERVISOR_TIMEOUT_<PHASE>` | Phase default | Phase timeout override |
| `SUPERVISOR_CI_WAIT_TIMEOUT` | `60` | Human wait timeout in headless mode |
| `SUPERVISOR_CI_RUN_TIMEOUT` | `1800` or derived | Total run timeout |
| `PROVIDER_TIMEOUT` | Provider default | Provider request timeout |
| `PROVIDER_TURN_TIMEOUT` | `0` | Provider turn timeout |
| `PROVIDER_STREAM_IDLE_TIMEOUT` | `600` | Stream idle timeout |
| `PROVIDER_STREAM_FIRST_CHUNK_TIMEOUT` | Provider default | First chunk timeout |
| `ANTHROPIC_API_KEY` | unset | Anthropic key |
| `OPENAI_API_KEY` | unset | OpenAI key |
| `GEMINI_API_KEY` | unset | Gemini key |
| `GOOGLE_API_KEY` | unset | Gemini fallback key |
| `OPENROUTER_API_KEY` | unset | OpenRouter key |
| `OLLAMA_HOST` | `http://localhost:11434` | Ollama endpoint |
| `CUSTOM_API_KEY` | unset | Custom provider key |
| `CUSTOM_BASE_URL` | `http://localhost:20128/v1` | Custom provider endpoint |
| `SERPAPI_API_KEY` | unset | Search provider |
| `TAVILY_API_KEY` | unset | Search provider |
| `BRAVE_API_KEY` | unset | Search provider |

### 16.4 Required and optional values

Required for deterministic local operation:

- Python.
- A writable project directory.
- A writable home directory.

Required for real model output:

- A provider configuration.
- A valid API key or a reachable Ollama server.
- A role mapping.

Optional:

- Embeddings.
- Search providers.
- MCP clients.
- Attachments.

### 16.5 Sensitive configuration

Sensitive values:

- Provider API keys.
- The daemon token.
- Custom provider credentials.
- Search API keys.

Do not print these values in logs, reports, or documentation.

### 16.6 Configuration dependencies

- `max_concurrent_agents` affects supervisor dispatch.
- `execution_profile` affects harness policy.
- `stream_idle_timeout` affects provider failure handling.
- `STACKMIND_STRICT_GATES_MODE` affects final acceptance.
- `STACKMIND_TURN_BUDGET` affects run length.
- Provider role mappings affect which model executes which role.

---

## 17. Testing Strategy

### 17.1 Test layout

- Tests are under `tests/`.
- `pyproject.toml` sets `testpaths = ["tests"]`.
- The suite has 286 `test_*.py` files.
- The suite collected 4,117 tests on 2026-12-10.
- Test code totals about 110,793 lines.

### 17.2 Unit tests

Unit tests cover:

- Work-order operations.
- Contracts and policies.
- Gates.
- Provider gateway behavior.
- Knowledge compilers.
- Memory, experience, and skills.
- TUI state and rendering helpers.
- CLI commands.

### 17.3 Integration tests

Integration-style tests exercise:

- Supervisor phase transitions.
- Authoring and repair flows.
- QA routing.
- Delivery integrity.
- Daemon protocol.
- Harness turns with fake providers.

### 17.4 End-to-end tests

The suite contains end-to-end style tests for delivery runs and TUI flows.
No browser-based end-to-end test framework was identified.

### 17.5 Test fixtures

- `tests/conftest.py` sets `OLLAMA_MODEL` to `gemma4:31b-cloud` by default.
- It resets Click stream caches after each test.
- It clears authoring session paths after each test.
- `tests/review_helpers.py` provides review helpers.

### 17.6 Mock services

- `EchoLLMProvider` provides deterministic model output.
- Tests use fake providers and temporary workspaces.
- Provider gateway tests use controlled responses.

### 17.7 Test database configuration

No test database server is required.
Memory and experience tests use temporary SQLite files.

### 17.8 Test execution commands

```bash
python -m pytest
python -m pytest tests/test_work_order_ops.py
python -m pytest -k "supervisor"
python -m pytest --collect-only -q
```

### 17.9 Coverage

`pytest-cov` is a development dependency.
No coverage configuration or published coverage value was identified.
No coverage run was executed during this review.

### 17.10 Test status

The full suite was executed on 2026-12-10.

```text
165 failed, 3949 passed, 4 skipped, 1 xfailed in 1071.97s (0:17:51)
```

The process exit code was 1.
The suite is not green.
The largest failure groups were in `tests/test_lifecycle_supervisor.py` (17), `tests/test_p0_6_timeouts_and_liveness.py` (15), `tests/test_interactive_chat_ux.py` (10), and `tests/test_bootstrap_planning.py` (9).

This review did not triage each failure.
Some failures may come from the four source and test files that were already modified in the working tree.

A targeted verification on 2026-12-11 confirmed that `tests/test_sdp_fix_008b_dependency_integrity.py` now passes all 45 tests after two supervisor fixes.
The adjacent integrity and dispatch suites also pass (75 tests).
The other seven largest failing suites had 66 failures in the combined run.
A later uncommitted change to `authoring.py` reduced the authoring suite from 5 failures to 4; the seven suites were not rerun together after that change.
The full suite was not rerun after the fix, so the total counts above remain the baseline counts.

A historical note in `Stackmind.md` reports one failing test, but the named file is not present in the current tree. Treat that old note as superseded by the current full-suite result.

---

## 18. Build and Deployment

### 18.1 Build process

The build backend is Hatchling.
The wheel includes these packages:

- `cli`
- `schemas`
- `templates`
- `migrations`
- `validators`

Build command:

```bash
python -m pip install build
python -m build
```

The `build` package is not listed in `pyproject.toml`. Install it separately or use your release tooling.

### 18.2 Container architecture

No Dockerfile, Compose file, or container configuration was identified.
The project is designed to run directly on a workstation.

### 18.3 Deployment process

1. Install the package in a virtual environment.
2. Initialize or adopt a project.
3. Validate the runtime.
4. Build the knowledge graph.
5. Start the daemon.
6. Start the TUI or send RPC requests.

### 18.4 Infrastructure requirements

- A workstation with Python 3.10 or newer.
- Local disk space for the project and `.sync/`.
- Loopback networking.
- Optional outbound HTTPS for providers.
- Optional Ollama for local models.

### 18.5 Database migration procedure

Runtime migrations are YAML manifests in `migrations/`.

```bash
stackmind migrate ./project --check
stackmind migrate ./project
stackmind migrate ./project --to 3.1.0
stackmind migrate ./project --rollback
```

The migration system updates `.sync/RUNTIME_VERSION` and creates or removes directories.
It does not migrate a relational database.

### 18.6 Environment-specific configuration

- Use `.sync/settings.json` for project-specific providers.
- Use `~/.stackmindcli/settings.json` for global defaults.
- Use environment variables for secrets.
- Use `STACKMIND_HOME` for an isolated home directory.

### 18.7 Health checks

- `GET /health` returns status and session count.
- `stackmind daemon status` reports process ID, port, URL, and sessions.
- `stackmind doctor` checks version and agent health.
- `stackmind validate` checks runtime layers.

### 18.8 Rollback procedure

1. Stop the daemon.
2. Stop active sessions.
3. Restore the previous package version.
4. Run `stackmind migrate --rollback` when the runtime version changed.
5. Restore the project from Git when file changes must be reverted.
6. Run `stackmind validate`.
7. Start the daemon and check `/health`.

Do not roll back a runtime instance while a run is active.

### 18.9 Post-deployment verification

1. `stackmind --version` reports the expected version.
2. `stackmind validate` passes.
3. `stackmind doctor` reports compatible versions.
4. `GET /health` returns `ok`.
5. A test session can be created.
6. A knowledge query returns a result.

---

## 19. Maintenance and Troubleshooting

| Symptom | Possible cause | Diagnostic steps | Corrective action | Verification |
|---|---|---|---|---|
| `Runtime already exists at .sync` | The project is already initialized | Check for `.sync/` | Use the existing runtime or choose a new path | `stackmind validate` |
| `Port 8765 is already served` | Another daemon is running | `stackmind daemon status` | Stop the other daemon or use another port | `GET /health` |
| TUI shows daemon offline | Daemon stopped or wrong URL | Check `daemon.pid`, port, and `/health` | Restart the daemon | TUI reconnects |
| `Global turn budget exhausted` | Run budget reached zero | Inspect `budget.json` and run state | Send `run.resume` or `:resume` | Run advances |
| `Protocol mismatch` | Client and daemon protocol versions differ | Call `health.version` | Use matching versions | Health call succeeds |
| `Policy denied` | Contract or policy blocks the operation | Inspect the contract and operation | Amend the contract through the authorized role | Operation succeeds |
| `Revision conflict` | Work order changed after read | Read the current revision | Retry with the current revision | Amendment applies |
| Validation fails on YAML | Corrupt or invalid file | Read the validation message and file | Repair the file or use `--fix` when safe | `stackmind validate` passes |
| Knowledge query returns stale data | Graph not rebuilt | `stackmind graph stats` | `stackmind graph update` or `graph build` | Query revision increases |
| Memory search returns nothing | Index missing or empty | `stackmind memory stats` | `stackmind memory rebuild-index` | Search returns hits |
| Skill is stale | Code drift or missing module | `stackmind skill audit` | `stackmind skill revalidate` | Skill returns to active |
| Provider stream stops | Network or provider timeout | Check daemon log and provider settings | Retry the turn or increase timeout | Turn completes |
| Daemon state is invalid | Corrupt primary state file | Check `daemon-state.json.bak` and `.pending` | Restore a valid state file | Daemon starts |
| Lock is malformed | Partial write or manual edit | `stackmind lock status` | Remove or repair the lock through the CLI | Lock status is clean |

Do not delete `.sync/` to solve a problem. It contains the runtime record.

---

# Part VI — Engineering Extension Guide

## 20. How to Add a New Feature

### 20.1 Choose the correct layer

| Change | Layer | Typical files |
|---|---|---|
| New operator command | CLI | `cli/<name>.py`, `cli/main.py` |
| New daemon method | Protocol and manager | `validators/kernel/daemon/protocol.py`, `manager.py` |
| New lifecycle rule | Supervisor | `validators/kernel/daemon/supervisor/` |
| New verification rule | Harness gate | `validators/harness/` |
| New tool | Tool gateway and provider definitions | `validators/kernel/tools.py`, `validators/kernel/providers/gateway.py` |
| New knowledge relation | Compiler | `validators/knowledge/compiler/` |
| New query | Knowledge API and CLI | `validators/knowledge/api.py`, `cli/graph.py` |
| New schema field | Schema and validators | `schemas/`, `cli/validate.py` |
| New learning record | Store and schema | `validators/experience/`, `validators/memory/`, `validators/skill/` |

### 20.2 Real example: add a CLI command group

The `memory` command group is a working example.

1. Create `cli/memory.py`.
2. Define a `click.group()` named `memory_group`.
3. Add subcommands with `@memory_group.command(...)`.
4. Import the group in `cli/main.py`.
5. Register it with `cli.add_command(memory_group)`.
6. Add tests under `tests/`.
7. Update `README.md` and `docs/governance/cli-reference.md`.

This pattern keeps the command isolated and avoids changes to existing commands.

### 20.3 Real example: add a daemon method

Use `settings.get` as the model.

1. Add the method name to `JsonRpcProtocol._dispatch`.
2. Validate required parameters.
3. Call a `SessionManager` method.
4. Return a JSON-serializable result.
5. Map expected exceptions to JSON-RPC error codes.
6. Add a protocol test.
7. Document the method in Section 11 of this guide.

Do not put business logic in `protocol.py`. Put it in the manager or a dedicated module.

### 20.4 Add validation

1. Add the rule to the correct gate or validator.
2. Return structured evidence.
3. Fail closed.
4. Add a positive test and a negative test.
5. Add the rule to the relevant schema when the rule is structural.

### 20.5 Modify a data model

1. Update the JSON schema in `schemas/`.
2. Update the loader and writer.
3. Update validation.
4. Update templates when the field is part of a new runtime.
5. Add a migration when existing runtime instances need the field.
6. Add tests for old and new records.

### 20.6 Create a migration

1. Copy an existing manifest in `migrations/`.
2. Set `from_version` and `to_version`.
3. Add `up` actions.
4. Add `down` actions.
5. Test `--check`, apply, and `--rollback`.
6. Update `RUNTIME_VERSION` expectations.

### 20.7 Add tests

- Put unit tests near the behavior they test.
- Use temporary directories for runtime state.
- Use `EchoLLMProvider` or a fake provider for model calls.
- Assert persisted files, not only return values.
- Assert failure behavior for gates.

### 20.8 Update documentation

Update these files when behavior changes:

- `README.md` for operator-visible changes.
- `docs/governance/cli-reference.md` for commands.
- `docs/governance/protocols.md` for governance rules.
- `CHANGELOG.md` for release notes.
- This guide for architecture or workflow changes.

### 20.9 Architectural constraints

- Do not bypass the tool gateway for writes.
- Do not let a worker approve its own work.
- Do not make the knowledge store authoritative.
- Do not add a cloud dependency to the deterministic core.
- Do not make a gate pass without evidence.
- Do not change a schema without a migration path.

---

## 21. Coding Standards and Design Principles

### 21.1 Naming conventions

- Modules use `snake_case`.
- Classes use `PascalCase`.
- Functions and variables use `snake_case`.
- Constants use `UPPER_SNAKE_CASE`.
- Private helpers start with `_`.
- Agent names are lowercase.
- Work-order IDs use `WO-NNN`.
- Requirement IDs use `R-NNN`.
- Node IDs use `TYPE-<16 hex chars>`.

### 21.2 Module organization

- `cli/` contains command surfaces.
- `validators/kernel/` contains runtime primitives.
- `validators/harness/` contains execution and gates.
- `validators/knowledge/` contains compiler and query code.
- Large classes are composed from mixins in focused modules.
- `core.py` assembles the public class.

### 21.3 Error-handling conventions

- Raise typed exceptions.
- Catch at a boundary and convert to a result or protocol error.
- Use `finally` for locks and temporary files.
- Persist evidence before a terminal decision.
- Fail closed.

### 21.4 Dependency management

- Runtime dependencies are declared in `pyproject.toml`.
- Optional dependencies use extras.
- The lock file is `uv.lock`.
- Do not add a dependency for a small standard-library task.
- Do not add a cloud service to the deterministic core.

### 21.5 Logging conventions

- Use module-level `logging.getLogger(__name__)`.
- Do not log secrets.
- Do not write to stdout from the daemon request path.
- Write daemon request exceptions to `daemon.log`.

### 21.6 Testing conventions

- Use `pytest`.
- Use temporary directories.
- Use fake providers.
- Test both success and failure.
- Test persisted state.
- Keep tests deterministic.

### 21.7 Architectural constraints

- The repository and `.sync/` are authoritative.
- Knowledge is derived.
- The supervisor makes at most one transition per `advance()`.
- The harness does not trust model claims.
- The tool gateway is the governed write path for agent operations.
- The write lock serializes canonical writes.
- The daemon is a local control plane, not a source of truth.

---

## 22. Extension Points and Limitations

### 22.1 Existing extension points

- CLI command groups.
- JSON-RPC methods.
- Supervisor phase handlers.
- Harness gates.
- Tool definitions.
- Compiler front ends.
- Knowledge projections.
- Provider adapters.
- Memory, experience, and skill stores.
- MCP tools.

### 22.2 Replaceable components

- Model provider.
- Embedding backend.
- Search provider.
- Execution profile.
- Recovery decision provider.
- Knowledge enrichment backend.

### 22.3 External dependencies

- Git.
- Model provider APIs.
- Ollama.
- Python runtime.
- Operating system process controls.

### 22.4 Architectural constraints

- Single local daemon.
- File-based state.
- No distributed lock.
- No multi-user identity.
- No transport encryption.
- No database server.
- No CI pipeline in the repository.

### 22.5 Technical debt

Observed technical debt:

- Very large modules: `validators/kernel/tools.py` (4,835 lines), `validators/kernel/daemon/manager.py` (4,791 lines), `cli/tui/commands.py` (4,078 lines).
- Mixed concerns in some modules.
- Documentation drift between `README.md`, `Stackmind.md`, and code.
- No CI enforcement.
- No measured coverage.
- Plain-text secret storage.
- Some historical test references no longer match the tree.

### 22.6 Areas that require refactoring

- Split the largest modules by responsibility.
- Add a single configuration reference generated from code.
- Add CI for lint, tests, and schema checks.
- Add a secret storage option.
- Add a retention policy for runtime artifacts.
- Add a compatibility test for migrations.

### 22.7 Risks of major changes

- Changing the work-order schema can break existing runtime instances.
- Changing node identity can break the knowledge graph.
- Changing supervisor phase order can break recovery.
- Changing contract scope can block active workers.
- Changing daemon state format can break restart recovery.
- Changing gate behavior can block releases.

Use migrations, compatibility tests, and staged rollout.

---

# Part VII — Reference

## 23. Glossary

See `PROJECT_GLOSSARY.md` for the full glossary.

Key terms:

- **Agent**: a named role that executes work.
- **Contract**: a scope and budget record for an agent.
- **Daemon**: the local JSON-RPC server.
- **Gate**: a deterministic check that must pass.
- **Harness**: the governed execution loop.
- **Knowledge compiler**: the deterministic source-to-graph compiler.
- **Node ID**: the stable identifier of a compiled symbol.
- **Operation**: one tracked execution in a session.
- **Projection**: a derived cache built from the knowledge graph.
- **Registry**: the canonical record of symbol identity.
- **Run**: one supervisor delivery lifecycle.
- **Runtime instance**: the `.sync/` directory.
- **Supervisor**: the lifecycle state machine.
- **Work order**: one unit of governed work.

## 24. Important File Reference

| File path | Purpose | Main responsibility | Related components |
|---|---|---|---|
| `cli/main.py` | CLI entry point | Parse commands and register groups | All CLI modules |
| `cli/init.py` | Project initialization | Render templates and validate output | Templates, schemas, project registry |
| `cli/validate.py` | Runtime validation | Run five validation layers | Schemas, knowledge validator |
| `cli/daemon.py` | Daemon commands | Start, stop, status, restart | `LocalDaemon` |
| `cli/graph.py` | Graph commands | Build, update, query | Compiler, knowledge API |
| `cli/harness.py` | Harness command | Run one turn | `AgentRunner` |
| `cli/tui/app.py` | TUI entry | Compose UI and daemon client | TUI modules |
| `validators/kernel/daemon/server.py` | HTTP server | Serve RPC, MCP, health, SSE | Protocol, manager |
| `validators/kernel/daemon/protocol.py` | JSON-RPC protocol | Dispatch methods and map errors | Manager |
| `validators/kernel/daemon/manager.py` | Session manager | Sessions, operations, turns | Supervisor, harness |
| `validators/kernel/daemon/storage.py` | Daemon persistence | Atomic state save and recovery | Manager |
| `validators/kernel/daemon/supervisor/core.py` | Supervisor composition | Assemble mixins and advance loop | Phase modules |
| `validators/kernel/daemon/supervisor/models.py` | Supervisor model | Phases, results, run state | All supervisor modules |
| `validators/kernel/daemon/supervisor/phases.py` | Phase handlers | INIT through PRODUCT_READY | Execution, review |
| `validators/kernel/daemon/supervisor/review.py` | Review handlers | Integration and final review | Gates |
| `validators/kernel/daemon/supervisor/recovery.py` | Recovery handlers | Repair and recovery decisions | Attempts, gates |
| `validators/kernel/tools.py` | Tool gateway | Authorize and execute tools | Contracts, sandbox |
| `validators/kernel/contract.py` | Contract model | Normalize and evaluate scope | Tool gateway |
| `validators/kernel/identity.py` | Identity and policy | Role policy and path rules | Tool gateway |
| `validators/kernel/work_order_ops.py` | Work-order operations | Dependency freshness and journal | Supervisor, tools |
| `validators/harness/runner/core.py` | Harness composition | Assemble runner mixins | Runner modules |
| `validators/harness/runner/execution.py` | Harness turn loop | `run_once` | Tools, provider |
| `validators/harness/review_gate.py` | QA and final gates | Verdict validation | Supervisor |
| `validators/harness/integration_gate.py` | Integration gate | Combined product checks | Supervisor |
| `validators/harness/delivery_integrity.py` | Delivery integrity | Release readiness evidence | Supervisor |
| `validators/harness/deliverable_verifier.py` | Deliverable checks | Content and syntax checks | Harness |
| `validators/harness/security_scan.py` | Security scan | Secret and debug findings | Gates |
| `validators/knowledge/compiler/resolve.py` | Compiler entry | Build IR | Parser, registry |
| `validators/knowledge/compiler/parse.py` | Python parser | Discover symbols and calls | IR |
| `validators/knowledge/compiler/polyglot_parse.py` | Polyglot parser | Parse non-Python files | IR |
| `validators/knowledge/registry.py` | Symbol registry | Stable identity | Compiler, API |
| `validators/knowledge/writer.py` | Knowledge writer | Persist nodes and revisions | Storage, lock |
| `validators/knowledge/api.py` | Knowledge API | Query and context | Registry, projections |
| `validators/knowledge/projections/__init__.py` | Projections | Build T2 caches | Storage |
| `validators/memory/store.py` | Memory store | Persist and search memory | SQLite FTS5 |
| `validators/experience/store.py` | Experience store | Persist experience | SQLite FTS5 |
| `validators/skill/store.py` | Skill store | Version and promote skills | Verification |
| `schemas/work-order.schema.json` | Work-order schema | Validate work orders | Validation, authoring |
| `schemas/contract.schema.json` | Contract schema | Validate contracts | Tool gateway |
| `schemas/tree.schema.json` | Tree schema | Validate runtime tree | Validation |
| `migrations/v3_0_0_to_v3_1_0.yaml` | Runtime migration | Add learning directories | Migration CLI |
| `tests/conftest.py` | Test configuration | Shared fixtures | All tests |

## 25. External Dependencies

| Dependency | Why required | How used | If unavailable |
|---|---|---|---|
| Python 3.10+ | Runtime | Executes all code | Project cannot run |
| Git | History and diff | Incremental compile, release, validation | Incremental update and release features degrade |
| `click` | CLI | Command parsing | CLI cannot start |
| `pyyaml` | YAML | Runtime state | Runtime cannot read or write state |
| `jsonschema` | Validation | Schema checks | Validation cannot run |
| `rich` | Output | Terminal rendering | CLI output fails |
| `tree-sitter` and grammars | Polyglot parsing | Non-Python graph nodes | Polyglot graph coverage is reduced |
| Anthropic API | Claude models | Architecture and review roles | Those roles cannot use Claude |
| OpenAI API | GPT models | Backend roles | Those roles cannot use GPT |
| Gemini API | Gemini models | Frontend roles | Those roles cannot use Gemini |
| Ollama | Local models | Local inference | Local model roles fail |
| OpenRouter | Aggregated models | Optional provider | Optional provider fails |
| Search APIs | Retrieval | Optional evidence | Retrieval falls back or skips |
| SQLite FTS5 | Search | Memory and experience search | Search features fail |
| Operating system process controls | Sandbox and reaping | Command isolation | Sandbox features degrade |

The deterministic core does not require a cloud service.

## 26. Known Gaps and Verification Items

### 26.1 Confirmed limitations

- No CI configuration in the repository.
- No container configuration in the repository.
- No relational database.
- No transport encryption for the daemon.
- No multi-user identity.
- Plain-text provider keys in settings files.
- Single local daemon.
- No measured runtime performance.
- No measured test coverage.
- Very large modules increase maintenance cost.

### 26.2 Missing documentation

- No single generated reference for all environment variables.
- No complete retention policy.
- No complete provider compatibility matrix.
- No complete migration compatibility matrix.
- No documented recovery procedure for every failure code.

### 26.3 Unverified implementation details

- Failing test triage. The full suite has 165 failures.
- Fresh install from a clean environment.
- Fresh `init` and `validate` behavior.
- Migration apply and rollback.
- Live provider calls.
- TUI visual behavior.
- Windows-specific sandbox behavior.
- Exact behavior of every polyglot compiler.
- Exact retention of daemon events.

### 26.4 Potential risks

- A schema change can break existing runtime instances.
- A node identity change can break the knowledge graph.
- A gate change can block releases.
- A daemon state format change can break restart recovery.
- A provider outage can stop a run.
- A leaked settings file can expose API keys.
- A large repository can make full compilation slow.

### 26.5 Recommended investigations

1. Triage and fix the 165 failing tests.
2. Add CI for lint, tests, and schema checks.
3. Measure full and incremental compile time on a large repository.
4. Measure daemon throughput and state save cost.
5. Verify migration apply and rollback on a copy of a real runtime.
6. Verify sandbox behavior on Windows, Linux, and macOS.
7. Add secret storage guidance or a secret backend.
8. Add a retention policy for reviews, events, and revisions.
9. Generate the environment variable reference from code.
10. Reconcile `README.md`, `Stackmind.md`, and code counts.

## 27. Engineer Onboarding Checklist

### 27.1 Project understanding

- [ ] Read Part I of this guide.
- [ ] Read `README.md`.
- [ ] Read `docs/architectures/STACKMIND_ARCHITECTURE.md`.
- [ ] Read `docs/governance/protocols.md`.
- [ ] Read `docs/governance/AGENT_MATRIX.md`.
- [ ] Read `PROJECT_GLOSSARY.md`.

### 27.2 Development setup

- [ ] Install Python 3.10 or newer.
- [ ] Create a virtual environment.
- [ ] Install `-e ".[dev]"`.
- [ ] Run `stackmind --version`.
- [ ] Run `python -m pytest --collect-only -q`.
- [ ] Run `ruff check .`.

### 27.3 Architecture understanding

- [ ] Trace `cli/main.py` to `cli/init.py`.
- [ ] Trace `LocalDaemon` to `SessionManager`.
- [ ] Trace `LifecycleSupervisor.advance`.
- [ ] Trace `AgentRunner.run_once`.
- [ ] Trace `ToolGateway` authorization.
- [ ] Trace `compile_project` to `write_knowledge`.
- [ ] Trace `KnowledgeAPI.context`.

### 27.4 Core workflows

- [ ] Initialize a demo project.
- [ ] Validate the demo project.
- [ ] Build the knowledge graph.
- [ ] Start the daemon and call `/health`.
- [ ] Create a session and send a turn.
- [ ] Approve a plan.
- [ ] Observe a work-order dispatch.
- [ ] Inspect a QA verdict.
- [ ] Inspect a final review verdict.

### 27.5 Testing

- [ ] Run one unit test file.
- [ ] Run one supervisor test file.
- [ ] Run one knowledge test file.
- [ ] Add a failing test for a small change.
- [ ] Make the test pass.
- [ ] Run the affected test file again.

### 27.6 Deployment

- [ ] Build a wheel.
- [ ] Install the wheel in a clean environment.
- [ ] Initialize a project with the installed package.
- [ ] Start the daemon.
- [ ] Verify `/health`.
- [ ] Stop the daemon.

### 27.7 Operational responsibilities

- [ ] Know how to read `daemon.log`.
- [ ] Know how to inspect `budget.json`.
- [ ] Know how to inspect a run state file.
- [ ] Know how to resume a blocked run.
- [ ] Know how to roll back a migration.
- [ ] Know how to rebuild the knowledge graph.
- [ ] Know how to rebuild the memory index.
- [ ] Know how to audit a skill.

---

## Appendix A — Evidence Map

| Claim area | Primary evidence |
|---|---|
| CLI commands | `cli/main.py`, command help output |
| Daemon protocol | `validators/kernel/daemon/protocol.py` |
| HTTP behavior | `validators/kernel/daemon/server.py` |
| Session state | `validators/kernel/daemon/manager.py`, `storage.py` |
| Supervisor phases | `validators/kernel/daemon/supervisor/models.py`, `core.py` |
| Phase transitions | `phases.py`, `review.py`, `recovery.py`, `gitops.py` |
| Harness turn | `validators/harness/runner/execution.py` |
| Tool governance | `validators/kernel/tools.py`, `contract.py`, `identity.py` |
| Gates | `validators/harness/*_gate.py`, `delivery_integrity.py` |
| Knowledge compiler | `validators/knowledge/compiler/` |
| Knowledge storage | `validators/knowledge/storage.py`, `writer.py` |
| Knowledge query | `validators/knowledge/api.py` |
| Work-order model | `schemas/work-order.schema.json`, `work_order_ops.py` |
| Memory | `validators/memory/store.py` |
| Experience | `validators/experience/store.py` |
| Skills | `validators/skill/store.py` |
| Configuration | `validators/kernel/settings.py`, `home.py` |
| Tests | `tests/`, `pyproject.toml`, collection output |

## Appendix B — Document Status

This guide documents the repository state on 2026-12-10.
It does not replace the source code.
When the code and this guide disagree, the code is authoritative.
Update this guide when behavior changes.
