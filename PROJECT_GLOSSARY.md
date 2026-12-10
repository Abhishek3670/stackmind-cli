# StackMind Project Glossary

**Project:** StackMind CLI (`stackmind`)
**Version:** 3.22.0
**Review date:** 2026-12-10
**Purpose:** Define project terms, abbreviations, and concepts in plain language.

This glossary uses the same term for the same component as `PROJECT_ENGINEERING_GUIDE.md`.
Each definition states what the term means in this project. It does not give a general industry definition unless the project uses that definition.

---

## A

### ACTIVE
A work-order bucket and status. An ACTIVE work order is eligible for dispatch when its dependencies and gates permit dispatch.
Storage: `.sync/work-orders/ACTIVE/`.

### Agent
A named role that executes work in the runtime. The default agents are `claude`, `codex`, `gemini`, `gemma`, and `local-llm`.
An agent has a role, a contract, an inbox, an outbox, and a boot snapshot.

### Agent Matrix
The governance document that maps agents to roles, permissions, and responsibilities.
File: `docs/governance/AGENT_MATRIX.md`.

### AgentRunner
The public class that executes one governed agent turn.
File: `validators/harness/runner/core.py`.
Alias: `HarnessRunner`.

### AWAITING_APPROVAL
A supervisor phase. The plan is ready and the run waits for a human approval or rejection.

### ARCHITECT_RECOVERY_DECISION
A supervisor phase. The architecture role decides how to recover from a blocker or a failed attempt.

### ARCHITECT_REPAIR
A supervisor phase. The architecture role repairs authoring artifacts or scope.

### Authoring
The lifecycle stage in which the architecture role writes work orders and contracts from the approved plan.

### Authoring gate
A deterministic check that validates authored artifacts before dispatch.
File: `validators/harness/authoring_gate.py`.

### Authoring readiness gate
A supervisor phase and check that validates coverage, ownership, dependencies, and contracts before dispatch.
File: `validators/harness/authoring_readiness.py`.

---

## B

### Birth hash
The SHA-256 digest of a symbol birth key. The first 16 hexadecimal characters form the node ID suffix.
Formula: `first16(SHA256(path:qualified_name))`.

### Birth key
The canonical identity input for a symbol: repository-relative path and qualified name.
Function: `birth_key` in `validators/knowledge/registry.py`.

### BLOCKED
A work-order status and supervisor phase. Work cannot continue until a blocker is resolved.
A blocked work order is stored in `.sync/work-orders/BLOCKED/`.

### Boot snapshot
A YAML record that describes an agent at session start.
File: `.sync/runtime/boot/<agent>.boot.yaml`.
Schema: `schemas/boot.schema.json`.

### Budget
A limit on turns, files, tokens, or retries.
The supervisor uses a global turn budget. Contracts use file and token budgets.

---

## C

### CCR
Contract Change Request. A request from a worker to expand its contract scope.
Schema: `schemas/contract-change-request.schema.json`.

### CEO
The top human authority in the documented governance model.
The CEO approves high-level direction and can authorize exceptions.

### CLI
Command-line interface. The `stackmind` command.
Entry point: `cli/main.py`.

### COMPLETE
The terminal supervisor phase for a successful delivery.
The phase is re-evaluated against delivery integrity before the run is accepted as complete.

### COMPLETED
A work-order bucket and status. The work is finished and archived.
Storage: `.sync/work-orders/COMPLETED/`.

### Contract
A YAML record that limits an agent to a set of paths and operations.
It also carries a budget.
Files: `.sync/contracts/WO-NNN.yaml`, `.sync/agents/<agent>.contract.yaml`.
Schema: `schemas/contract.schema.json`.

### Contract evaluator
The component that checks an operation against a contract.
File: `validators/kernel/contract.py`.

### Context bundle
A bounded set of knowledge snippets that the harness inserts into a prompt.
Class: `ContextBundle` in `validators/knowledge/api.py`.

---

## D

### Daemon
The local HTTP JSON-RPC server.
Default address: `127.0.0.1:8765`.
Main class: `LocalDaemon` in `validators/kernel/daemon/server.py`.

### Daemon state
The persisted record of sessions, operations, plans, runs, and events.
File: `.sync/runtime/daemon/daemon-state.json`.

### D024 gate
A mandatory QA gate. It prevents release progression without a valid QA approval.
File: `validators/harness/d024_gate.py`.

### D025 gate
A command classification gate.
File: `validators/harness/d025_gate.py`.

### Deliverable
A file or artifact that a work order must produce.
Schema field: `deliverable` or `deliverables` in `schemas/work-order.schema.json`.

### Deliverable verifier
A content-aware checker for generated artifacts.
It detects empty files, placeholders, malformed JSON or YAML, missing sections, and truncation.
File: `validators/harness/deliverable_verifier.py`.

### Delivery integrity
The end-to-end evidence layer that decides whether a workspace can be delivered.
File: `validators/harness/delivery_integrity.py`.

### Dependency
A work order that must complete before another work order can dispatch.
Schema field: `dependencies`.

### Dependency graph
The directed acyclic graph formed by work-order dependencies.
The supervisor uses it for dispatch order and impact.

### DISPATCHING
A supervisor phase. Eligible work orders are sent to workers.

### Doctor
The CLI command that checks version compatibility, schema alignment, agent health, and migration status.
File: `cli/doctor.py`.

---

## E

### Engine
The Python package in this repository.
The engine is separate from a runtime instance.

### Enrichment
Optional AI-generated summaries or embeddings for knowledge nodes.
Enrichment does not block deterministic compilation.
Files: `validators/knowledge/enricher.py`, `enricher_queue.py`.

### Evidence
A recorded fact that supports a decision.
Evidence can include file hashes, command output, test results, review verdicts, and timestamps.

### Evidence stale
A work-order marker that shows prior verification evidence is no longer valid after an upstream change.
Schema field: `evidence_stale`.

### EXECUTING
A supervisor phase. The supervisor monitors worker operations and QA flow.

### Experience record
An immutable record of a verified execution episode.
Storage: `.sync/experience/records/`.
Schema: `schemas/experience.schema.json`.

### Execution profile
A named policy that controls harness behavior.
Values include `low`, `medium`, and `high`.
File: `validators/kernel/profile.py`.

---

## F

### FAILED
A terminal supervisor phase. The run cannot continue without operator action.

### FINAL_REVIEW
A supervisor phase. The architecture role performs final acceptance against the approved plan.

### Flow analysis
A bounded static analysis that finds source-to-sink paths.
Command: `stackmind analyze flows`.
File: `validators/knowledge/analysis/flow.py`.

### FTS5
SQLite Full-Text Search version 5.
Used for memory and experience search indexes.

---

## G

### Gate
A deterministic check that must pass before a lifecycle step can continue.
A gate returns a decision and evidence.
A gate fails closed.

### GITOPS
A supervisor phase. The GitOps role performs release operations.

### GitOps
The release and repository operations role.
Default agent: `local-llm`.

### Graph
The compiled knowledge graph.
It contains nodes, edges, revisions, and projections.

---

## H

### Harness
The governed execution layer that runs one agent turn.
It builds context, calls a provider, executes tools, verifies output, and records evidence.
Package: `validators/harness/`.

### HarnessRunResult
The result object of one harness turn.
Fields include status, persisted flag, task ID, report path, reason, and metadata.

### Headless mode
A mode with no interactive console.
It is enabled by `SUPERVISOR_HEADLESS=1` or `CI=1`.
Administrative console confirmation fails closed in this mode.

---

## I

### INDEX.yaml
The work-order ledger.
File: `.sync/work-orders/INDEX.yaml`.
Schema: `schemas/index.schema.json`.

### INIT
The first supervisor phase. The run is created and moves to planning.

### INTEGRATION_REVIEW
A supervisor phase. The architecture role reviews the integrated product and the integration gate evaluates evidence.

### IR
Intermediate representation. The compiler output before storage.
Class: `CompilerIR` in `validators/knowledge/compiler/ir.py`.

---

## J

### JSON-RPC
The remote procedure call protocol used by the daemon.
Version: 2.0.
Transport: HTTP POST to `/rpc`.

---

## K

### Knowledge API
The read-only query surface over compiled knowledge.
Class: `KnowledgeAPI` in `validators/knowledge/api.py`.

### Knowledge compiler
The deterministic compiler that converts source and runtime artifacts into the knowledge graph.
Package: `validators/knowledge/compiler/`.

### Knowledge node
One compiled symbol or artifact.
Storage: `.sync/knowledge/nodes/<kind>/<bucket>/<node_id>.json`.
Schema: `schemas/knowledge/node.schema.json`.

### Knowledge revision
A record of one compile pass.
Storage: `.sync/knowledge/revisions/<n>.json`.
Schema: `schemas/knowledge/revision.schema.json`.

---

## L

### Lifecycle supervisor
The deterministic state machine that drives a delivery run.
Class: `LifecycleSupervisor` in `validators/kernel/daemon/supervisor/core.py`.

### Lock
The advisory write lock that serializes canonical writes.
File: `.sync/runtime/LOCK`.
Commands: `stackmind lock acquire`, `release`, `status`.

---

## M

### MCP
Model Context Protocol. A protocol for exposing tools to model clients.
Package: `validators/kernel/mcp/`.
Daemon path: `/mcp`.

### Memory record
A durable fact, preference, or decision with provenance and confidence.
Storage: `.sync/memory/records/`.
Schema: `schemas/memory.schema.json`.

### Migration
A YAML manifest that upgrades or downgrades a runtime instance.
Directory: `migrations/`.
Schema: `schemas/migration.schema.json`.

### Milestone
A named unit in an approved plan.
Work orders can reference a milestone through `milestone_id`.

---

## N

### Node ID
The stable identifier of a knowledge node.
Format: `TYPE-<16 hex characters>`.
Example shape: `CLASS-0123456789abcdef`.

### Node store
The sharded directory of knowledge node files.
Root: `.sync/knowledge/nodes/`.

---

## O

### Operation
One tracked execution in a session.
It has an ID, a status, a parent, optional children, and optional work-order binding.
States include `REQUESTED`, `AUTHORIZED`, `RUNNING`, `COMPLETED`, `FAILED`, `CANCEL_REQUESTED`, `CANCELLED`, and `BLOCKED`.

### Outbox
A directory where an agent writes messages or results for other agents.
Path: `.sync/outbox/<agent>/`.

---

## P

### Plan
The approved delivery plan.
File: `.sync/playbook/PLAN.md` or `PLAN.md`.
Plan records are held by the session manager.

### PLANNING
A supervisor phase. The architecture role writes the plan.

### PRODUCT_READY
A supervisor phase. Final acceptance passed and the run is ready for GitOps.

### Projection
A derived cache built from the knowledge graph.
Current projections: reverse index, search index, metrics.
Root: `.sync/knowledge/cache/`.

### Protocol digest
A hash of the runtime protocol document.
Files: `.sync/PROTOCOL_DIGEST.md`, `.sync/PROTOCOL_DIGEST.hash`.

---

## Q

### QA
Quality assurance. The review role that authors tests and verdicts.
Default agent: `gemma`.

### QA verdict
A persisted review decision.
Statuses include `PASS`, `FAIL`, `NO_TEST_EVIDENCE`, and `PROVISIONAL_PASS`.
File: `validators/harness/review_gate.py`.

### QA_REVIEW
A supervisor phase constant. In the current dispatch table it maps to the integration review handler.

---

## R

### Registry
The canonical record of symbol identity.
It stores birth keys, node IDs, aliases, and status.
Root: `.sync/knowledge/registry/`.

### Revision
A monotonic version number.
Work orders, contracts, and knowledge stores use revisions.

### Role
A logical function: architecture, backend, frontend, QA, or GitOps.
The role map connects agents to roles.

### Run
One supervisor delivery lifecycle.
Class: `RunState`.
State file: `.sync/runtime/supervisor/run-*.yaml`.

### Runtime instance
The `.sync/` directory inside a target project.
It contains the runtime state, work orders, contracts, knowledge, memory, experience, and skills.

### Runtime version
The protocol version of a runtime instance.
File: `.sync/RUNTIME_VERSION`.
Current value in new instances: `3.1.0`.

---

## S

### Sandbox
The process isolation layer for commands.
File: `validators/kernel/sandbox.py`.

### Schema
A JSON Schema document that validates a runtime artifact.
Directory: `schemas/`.

### Scope
The set of paths and operations that a contract permits.
Schema field: `scope`.

### Session
A daemon conversation with state, history, operations, and plans.
Created by `session.create`.

### Skill
A versioned, reusable procedure with steps, applicability, risk, and verification evidence.
Storage: `.sync/skills/`.
Schema: `schemas/skill.schema.json`.

### SSE
Server-Sent Events. The daemon streams events on `GET /events`.

### Stale evidence
See **Evidence stale**.

### Supervisor
See **Lifecycle supervisor**.

---

## T

### Tool gateway
The component that authorizes, executes, and journals tool operations.
Class: `ToolGateway` in `validators/kernel/tools.py`.

### TREE.yaml
The runtime tree record. It holds agent status and work-order counts.
File: `.sync/runtime/TREE.yaml`.
Schema: `schemas/tree.schema.json`.

### TUI
Terminal user interface.
Package: `cli/tui/`.
Command: `stackmind tui`.

### Turn
One agent execution cycle inside a session or harness run.
A turn has a prompt, tool calls, output, and a result.

### Turn budget
The number of turns a run may consume.
It is set at run start and reduced as turns execute.

---

## U

### User turn
A turn started by an operator prompt.
It can create or continue a run.

---

## V

### Validation layer
One of the checks in `stackmind validate`.
Layers: schema, structure, protocol, boot, and knowledge.

### Verdict
A review decision. See **QA verdict** and **Final review**.

---

## W

### WAITING_FOR_HUMAN
A supervisor phase. The run needs an operator decision or re-attestation.

### Work order
A YAML record that defines one unit of work.
It has an ID, type, title, status, priority, assigned agents, dependencies, and optional deliverables.
Storage: `.sync/work-orders/`.
Schema: `schemas/work-order.schema.json`.

### Work-order journal
A durable record of consequential work-order mutations.
Root: `.sync/runtime/work-order-ops/`.
Audit: `.sync/reports/work_order_amendments.jsonl`.

### Write lock
See **Lock**.

---

## Abbreviations

| Abbreviation | Meaning |
|---|---|
| API | Application Programming Interface |
| CCR | Contract Change Request |
| CEO | Chief Executive Officer |
| CLI | Command-Line Interface |
| D024 | Governance decision that defines the mandatory QA gate |
| D025 | Governance decision that defines command classification |
| FTS5 | SQLite Full-Text Search version 5 |
| GitOps | Git operations and release management |
| HTTP | Hypertext Transfer Protocol |
| IR | Intermediate Representation |
| JSON | JavaScript Object Notation |
| JSONL | JSON Lines |
| MCP | Model Context Protocol |
| QA | Quality Assurance |
| RPC | Remote Procedure Call |
| SHA | Secure Hash Algorithm |
| SQLite | Embedded relational database library |
| SSE | Server-Sent Events |
| TUI | Terminal User Interface |
| UTC | Coordinated Universal Time |
| YAML | YAML Ain't Markup Language |

---

## Naming rules used in this project

- Agent names are lowercase: `claude`, `codex`, `gemini`, `gemma`, `local-llm`.
- Work-order IDs use three digits: `WO-001`.
- Requirement IDs use three digits: `R001`.
- Knowledge node IDs use an uppercase type prefix and 16 lowercase hexadecimal characters.
- Phase names use uppercase snake case: `AWAITING_APPROVAL`.
- Work-order statuses use uppercase: `ACTIVE`, `BLOCKED`, `COMPLETED`.
- File paths in documentation use forward slashes.

---

## Terms that are not used in this project

These terms appear in general agent literature but are not project components:

- Swarm.
- Agent marketplace.
- Vector database.
- Message broker.
- Kubernetes cluster.
- Microservice mesh.

Do not use these terms to describe StackMind behavior unless a source file supports the term.
