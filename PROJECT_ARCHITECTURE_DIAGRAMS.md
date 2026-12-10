# StackMind Architecture Diagrams

**Project:** StackMind CLI (`stackmind`)
**Version:** 3.22.0
**Review date:** 2026-12-10
**Diagram language:** Mermaid

This file contains the diagrams referenced by `PROJECT_ENGINEERING_GUIDE.md`.
Each diagram uses component names from the source code.
Each diagram shows the direction of communication.
Each diagram avoids components that do not exist in the repository.

---

## Diagram 1 — System Context

This diagram shows StackMind in its environment.
The engine runs on a workstation.
It reads and writes a target project.
It uses local files and optional external services.

```mermaid
flowchart LR
    Operator["Human operator"]
    TUI["StackMind TUI"]
    CLI["StackMind CLI"]
    Daemon["Local daemon"]
    Engine["StackMind engine"]
    Runtime["Runtime instance .sync"]
    Project["Target project source"]
    Git["Git repository"]
    Providers["Model providers"]
    Ollama["Ollama local server"]
    Home["Global home .stackmindcli"]

    Operator -->|"commands and approvals"| TUI
    Operator -->|"commands"| CLI
    TUI -->|"JSON-RPC and SSE"| Daemon
    CLI -->|"library calls"| Engine
    Daemon -->|"library calls"| Engine
    Engine -->|"read and write"| Runtime
    Engine -->|"read and governed write"| Project
    Engine -->|"history and diff"| Git
    Engine -->|"HTTPS"| Providers
    Engine -->|"HTTP loopback"| Ollama
    Engine -->|"settings and registry"| Home
    Runtime -->|"work orders, contracts, knowledge"| Engine
```

### Notes

- The daemon binds to `127.0.0.1` by default.
- The knowledge compiler does not call a model provider.
- The default harness provider is `EchoLLMProvider`.
- External providers are optional for deterministic operation.

---

## Diagram 2 — High-Level Architecture

This diagram shows the main layers and their direction of dependency.

```mermaid
flowchart TB
    subgraph Presentation["Presentation layer"]
        CLI["CLI cli/main.py"]
        TUI["TUI cli/tui"]
    end

    subgraph Protocol["Protocol layer"]
        HTTP["HTTP server server.py"]
        RPC["JSON-RPC protocol protocol.py"]
        SSE["SSE event stream"]
        MCP["MCP adapter"]
    end

    subgraph Orchestration["Orchestration layer"]
        Manager["SessionManager manager.py"]
        Supervisor["LifecycleSupervisor supervisor/core.py"]
        StateStore["SupervisorStateManager state_store.py"]
    end

    subgraph Execution["Execution layer"]
        Runner["AgentRunner runner/core.py"]
        Gateway["ProviderGateway providers/gateway.py"]
        Tools["ToolGateway kernel/tools.py"]
        Sandbox["ProcessSandbox kernel/sandbox.py"]
    end

    subgraph Governance["Governance layer"]
        Contracts["AgentContract and ContractEvaluator"]
        WorkOrders["work_order_ops.py"]
        Gates["Harness gates"]
        Review["Review gate and delivery integrity"]
    end

    subgraph Knowledge["Knowledge layer"]
        Compiler["Knowledge compiler"]
        Registry["SymbolRegistry"]
        Writer["KnowledgeWriter"]
        API["KnowledgeAPI"]
        Projections["Projections"]
    end

    subgraph Learning["Learning layer"]
        Experience["Experience store"]
        Memory["Memory store"]
        Skills["Skill store"]
        Mining["Pattern mining"]
    end

    subgraph Persistence["Persistence layer"]
        IO["durable_write_text and durable_write_yaml"]
        DaemonStorage["DaemonStorage"]
        SQLite["SQLite FTS5 indexes"]
    end

    CLI --> Manager
    TUI --> RPC
    HTTP --> RPC
    RPC --> Manager
    RPC --> SSE
    MCP --> Tools
    Manager --> Supervisor
    Manager --> Runner
    Supervisor --> Runner
    Supervisor --> Gates
    Supervisor --> WorkOrders
    Supervisor --> StateStore
    Runner --> Gateway
    Runner --> Tools
    Runner --> API
    Gateway --> Tools
    Tools --> Contracts
    Tools --> Sandbox
    Tools --> WorkOrders
    Gates --> Review
    Compiler --> Registry
    Compiler --> Writer
    Writer --> Projections
    API --> Registry
    API --> Projections
    Experience --> Memory
    Experience --> Mining
    Mining --> Skills
    Writer --> IO
    WorkOrders --> IO
    Manager --> DaemonStorage
    Memory --> SQLite
    Experience --> SQLite
```

### Notes

- `SessionManager` is the execution substrate for the supervisor.
- The supervisor does not call a model directly. It starts turns through the manager.
- The harness reads knowledge through `KnowledgeAPI`.
- The harness writes through `ToolGateway`.
- The knowledge writer takes the runtime write lock.

---

## Diagram 3 — Component Interaction

This diagram shows the main runtime interactions for a delivery run.

```mermaid
flowchart LR
    Operator["Operator"]
    TUI["TUI"]
    Daemon["LocalDaemon"]
    Protocol["JsonRpcProtocol"]
    Manager["SessionManager"]
    Supervisor["LifecycleSupervisor"]
    Runner["AgentRunner"]
    Provider["ProviderGateway"]
    Tools["ToolGateway"]
    Gates["Gates"]
    WorkOrders["Work order store"]
    Knowledge["KnowledgeAPI"]
    Disk["Runtime files"]

    Operator -->|"prompt, approve, resume"| TUI
    TUI -->|"POST /rpc"| Daemon
    Daemon --> Protocol
    Protocol --> Manager
    Manager --> Supervisor
    Supervisor -->|"start_turn"| Manager
    Manager -->|"run_once"| Runner
    Runner -->|"complete"| Provider
    Provider -->|"tool calls"| Tools
    Tools -->|"authorized writes"| Disk
    Runner -->|"context"| Knowledge
    Runner -->|"verification"| Gates
    Supervisor -->|"dispatch and status"| WorkOrders
    Supervisor -->|"gate decisions"| Gates
    Supervisor -->|"run state"| Disk
    Manager -->|"events"| Daemon
    Daemon -->|"SSE /events"| TUI
```

### Notes

- The TUI is a control surface. It does not own runtime state.
- The supervisor reads operation results and work-order files.
- The gates read persisted artifacts and return evidence.
- The daemon publishes events for the TUI.

---

## Diagram 4 — Data Flow

This diagram shows how data moves from source and operator input to derived knowledge and learning.

```mermaid
flowchart TB
    Source["Project source code"]
    Runtime["Runtime YAML and JSON"]
    Git["Git history"]
    Operator["Operator prompt and approvals"]

    Parser["Parser and polyglot front ends"]
    Resolver["Resolver"]
    IR["CompilerIR"]
    Registry["SymbolRegistry"]
    Writer["KnowledgeWriter"]
    Nodes["Knowledge nodes"]
    Revisions["Knowledge revisions"]
    Projections["Reverse index, search index, metrics"]
    API["KnowledgeAPI"]
    Context["ContextBundle"]
    Harness["AgentRunner"]
    Provider["Model provider"]
    Tools["ToolGateway"]
    Deliverables["Deliverables and reports"]
    Gates["Verification gates"]
    Evidence["Evidence and verdicts"]
    Experience["Experience records"]
    Memory["Memory records"]
    Skills["Skills"]

    Source --> Parser
    Runtime --> Parser
    Git --> Parser
    Parser --> Resolver
    Resolver --> IR
    Registry --> Resolver
    IR --> Writer
    Writer --> Nodes
    Writer --> Revisions
    Nodes --> Projections
    Nodes --> API
    Projections --> API
    Operator --> Harness
    API --> Context
    Context --> Harness
    Harness --> Provider
    Provider --> Tools
    Tools --> Deliverables
    Deliverables --> Gates
    Gates --> Evidence
    Evidence --> Experience
    Experience --> Memory
    Experience --> Skills
    Evidence --> Runtime
```

### Notes

- The registry is canonical state about identity.
- Nodes and projections are derived and rebuildable.
- AI enrichment is optional and separate from the deterministic path.
- Learning requires verified evidence.

---

## Diagram 5 — Entity Relationship Diagram

This diagram shows the logical entities and their relationships.
The runtime uses files, not a relational database.
The diagram shows logical keys, not foreign-key constraints.

```mermaid
erDiagram
    PROJECT ||--|| RUNTIME_INSTANCE : contains
    RUNTIME_INSTANCE ||--o{ AGENT : defines
    RUNTIME_INSTANCE ||--o{ WORK_ORDER : stores
    RUNTIME_INSTANCE ||--o{ CONTRACT : stores
    RUNTIME_INSTANCE ||--o{ RUN : records
    RUNTIME_INSTANCE ||--o{ KNOWLEDGE_REVISION : stores
    RUNTIME_INSTANCE ||--o{ MEMORY_RECORD : stores
    RUNTIME_INSTANCE ||--o{ EXPERIENCE_RECORD : stores
    RUNTIME_INSTANCE ||--o{ SKILL : stores

    AGENT ||--o{ CONTRACT : bound_by
    WORK_ORDER ||--o| CONTRACT : has
    WORK_ORDER ||--o{ WORK_ORDER : depends_on
    WORK_ORDER ||--o{ DELIVERABLE : declares
    WORK_ORDER ||--o{ REVIEW_VERDICT : reviewed_by
    WORK_ORDER ||--o{ EXPERIENCE_RECORD : produces

    SESSION ||--o{ OPERATION : contains
    SESSION ||--o{ PLAN : proposes
    SESSION ||--|| RUN : drives
    RUN ||--o{ OPERATION : dispatches
    OPERATION ||--o{ OPERATION : has_child

    KNOWLEDGE_REVISION ||--o{ KNOWLEDGE_NODE : contains
    KNOWLEDGE_NODE ||--|| REGISTRY_RECORD : identified_by
    KNOWLEDGE_NODE ||--o{ KNOWLEDGE_EDGE : source_of
    KNOWLEDGE_NODE ||--o{ KNOWLEDGE_EDGE : target_of

    EXPERIENCE_RECORD ||--o{ MEMORY_RECORD : supports
    EXPERIENCE_RECORD ||--o{ SKILL : distills_to
    SKILL ||--o{ SKILL_VERSION : has
```

### Entity key summary

| Entity | Primary key | Important fields |
|---|---|---|
| `PROJECT` | Path | Name, workspace root |
| `RUNTIME_INSTANCE` | `.sync` path | Runtime version |
| `AGENT` | Agent name | Role, status, session count |
| `WORK_ORDER` | `id` | Type, status, priority, dependencies, revision |
| `CONTRACT` | `work_order` | Agent, allow, deny, write mode, budget |
| `DELIVERABLE` | Path | Type, description |
| `SESSION` | `session_id` | Workspace, state |
| `OPERATION` | `operation_id` | Session, parent, status, work order |
| `PLAN` | `plan_id` | Title, content, status |
| `RUN` | `run_id` | Phase, budget, workspace, session |
| `REVIEW_VERDICT` | Subject hash and path | Reviewer, verdict, evidence |
| `KNOWLEDGE_REVISION` | Revision number | Inputs, compiler version |
| `KNOWLEDGE_NODE` | `node_id` | Kind, path, qualified name, signature |
| `REGISTRY_RECORD` | `node_id` | Birth key, aliases, status |
| `MEMORY_RECORD` | `memory_id` | Type, content, status, provenance |
| `EXPERIENCE_RECORD` | `experience_id` | Work order, agent, outcome |
| `SKILL` | Name and version | Status, steps, risk, provenance |

---

## Diagram 6 — Sequence: Project Initialization

```mermaid
sequenceDiagram
    autonumber
    actor Operator
    participant CLI as cli_main_py
    participant Init as cli_init_py
    participant Templates as templates_sync
    participant Schemas as schemas
    participant Validate as validate_result
    participant Home as validators_kernel_home_py
    participant Git as git

    Operator->>CLI: stackmind init ./project
    CLI->>Init: init(project_path, name, agents, no_git)
    Init->>Init: check .sync does not exist
    Init->>Templates: read templates
    Init->>Init: compute PROTOCOL_DIGEST hash
    Init->>Init: render placeholders
    Init->>Schemas: copy JSON schemas
    Init->>Git: git init and initial commit
    Init->>Validate: validate_result()
    Validate-->>Init: errors or empty list
    Init->>Home: register_project()
    Init-->>CLI: success or failure
    CLI-->>Operator: result panel
```

### Error path

If `.sync/` exists, `init` raises `RuntimeError`.
If templates are missing, `init` raises `FileNotFoundError`.
If validation returns errors, `init` returns `False` and the CLI exits with code 1.

---

## Diagram 7 — Sequence: Delivery Run

This diagram shows the normal supervisor path.
Repair and recovery paths are omitted for clarity.

```mermaid
sequenceDiagram
    autonumber
    actor Operator
    participant TUI
    participant Daemon as LocalDaemon
    participant Manager as SessionManager
    participant Supervisor as LifecycleSupervisor
    participant Architect as claude
    participant Worker as codex_or_gemini
    participant QA as gemma
    participant Gates
    participant Disk as Runtime_files

    Operator->>TUI: product goal
    TUI->>Daemon: session.turn
    Daemon->>Manager: start_turn
    Manager->>Supervisor: start_run
    Supervisor->>Architect: PLANNING turn
    Architect->>Disk: write PLAN.md
    Supervisor->>Supervisor: validate plan
    Supervisor-->>Operator: AWAITING_APPROVAL
    Operator->>TUI: approve plan
    TUI->>Daemon: plan.approve
    Daemon->>Manager: approve_plan
    Manager->>Supervisor: advance
    Supervisor->>Architect: AUTHORING turn
    Architect->>Disk: write work orders and contracts
    Supervisor->>Gates: authoring readiness
    Gates-->>Supervisor: pass or repair
    Supervisor->>Worker: DISPATCHING turn
    Worker->>Disk: write deliverables
    Supervisor->>QA: QA review turn
    QA->>Disk: write QA verdict
    Supervisor->>Gates: integration review
    Gates-->>Supervisor: pass or rework
    Supervisor->>Architect: FINAL_REVIEW turn
    Architect->>Disk: write final verdict
    Supervisor->>Gates: delivery integrity
    Gates-->>Supervisor: pass or fail
    Supervisor->>Supervisor: PRODUCT_READY
    Supervisor->>Supervisor: GITOPS
    Supervisor->>Supervisor: COMPLETE
    Supervisor-->>TUI: run state and events
    TUI-->>Operator: completion surface
```

### Notes

- The supervisor makes at most one transition per `advance()` call.
- A failed gate can route to `ARCHITECT_REPAIR`, `ARCHITECT_RECOVERY_DECISION`, `BLOCKED`, or `WAITING_FOR_HUMAN`.
- A run stops when the turn budget reaches zero.

---

## Diagram 8 — Sequence: Harness Turn

```mermaid
sequenceDiagram
    autonumber
    participant Caller as CLI_or_SessionManager
    participant Runner as AgentRunner
    participant Tree as TREE_yaml
    participant Discovery as discover_next_task
    participant Knowledge as KnowledgeAPI
    participant Provider as LLM_provider
    participant Tools as ToolGateway
    participant Sandbox as ProcessSandbox
    participant Verify as Verification_gates
    participant Disk as Workspace

    Caller->>Runner: run_once(agent, prompt, work_order_id)
    Runner->>Tree: load runtime tree
    Runner->>Runner: ensure protocol citizenship
    Runner->>Discovery: find work order or inbox item
    Discovery-->>Runner: HarnessTask
    Runner->>Knowledge: build context
    Knowledge-->>Runner: ContextBundle
    Runner->>Provider: complete(prompt, tools)
    Provider-->>Runner: text and tool calls
    loop each tool call
        Runner->>Tools: execute tool
        Tools->>Tools: check policy and contract
        Tools->>Sandbox: run command when required
        Sandbox-->>Tools: result
        Tools->>Disk: write when authorized
        Tools-->>Runner: tool result
    end
    Runner->>Verify: verify staged output
    Verify-->>Runner: pass or fail
    Runner->>Disk: persist result and evidence
    Runner-->>Caller: HarnessRunResult
```

### Failure paths

- No task: status `idle`.
- Contract denial: status `blocked`.
- Tool limit: typed error.
- Provider interruption: status `blocked` or retry result.
- Verification failure: status `blocked` or `failed`.

---

## Diagram 9 — Sequence: Knowledge Build and Query

```mermaid
sequenceDiagram
    autonumber
    actor Operator
    participant CLI as cli_graph_py
    participant Compiler as compile_project
    participant Parser as parse_py_and_polyglot_parse_py
    participant Registry as SymbolRegistry
    participant Writer as KnowledgeWriter
    participant Projections as build_projections
    participant API as KnowledgeAPI
    participant Disk as Knowledge_store

    Operator->>CLI: stackmind graph build
    CLI->>Compiler: compile_project(project)
    Compiler->>Parser: discover and parse files
    Parser-->>Compiler: ParsedFile records
    Compiler->>Registry: get or create node IDs
    Registry-->>Compiler: stable node IDs
    Compiler-->>CLI: CompilerIR
    CLI->>Writer: write_knowledge(ir)
    Writer->>Disk: write nodes and revision
    CLI->>Projections: build_projections(project)
    Projections->>Disk: write reverse index, search, metrics
    CLI-->>Operator: revision and counts

    Operator->>CLI: stackmind graph query
    CLI->>API: query(...)
    API->>Disk: read revision and nodes
    API-->>CLI: KnowledgeEnvelope
    CLI-->>Operator: results
```

### Notes

- The compiler is deterministic.
- The registry is canonical state about identity.
- Nodes and projections are derived.
- A query does not write knowledge.

---

## Diagram 10 — Supervisor State Machine

This diagram shows the main phases and transitions.
It includes the normal path and the main repair and stop paths.

```mermaid
stateDiagram-v2
    [*] --> INIT
    INIT --> PLANNING
    PLANNING --> AWAITING_APPROVAL
    PLANNING --> ARCHITECT_REPAIR
    PLANNING --> BLOCKED
    PLANNING --> WAITING_FOR_HUMAN
    AWAITING_APPROVAL --> AUTHORING
    AWAITING_APPROVAL --> FAILED
    AUTHORING --> AUTHORING_READINESS_GATE
    AUTHORING --> ARCHITECT_REPAIR
    AUTHORING_READINESS_GATE --> DISPATCHING
    AUTHORING_READINESS_GATE --> ARCHITECT_REPAIR
    ARCHITECT_REPAIR --> AUTHORING
    ARCHITECT_REPAIR --> AWAITING_APPROVAL
    ARCHITECT_REPAIR --> BLOCKED
    DISPATCHING --> EXECUTING
    DISPATCHING --> INTEGRATION_REVIEW
    DISPATCHING --> ARCHITECT_REPAIR
    DISPATCHING --> WAITING_FOR_HUMAN
    EXECUTING --> EXECUTING
    EXECUTING --> INTEGRATION_REVIEW
    EXECUTING --> ARCHITECT_RECOVERY_DECISION
    EXECUTING --> BLOCKED
    ARCHITECT_RECOVERY_DECISION --> EXECUTING
    ARCHITECT_RECOVERY_DECISION --> DISPATCHING
    ARCHITECT_RECOVERY_DECISION --> AWAITING_APPROVAL
    ARCHITECT_RECOVERY_DECISION --> BLOCKED
    ARCHITECT_RECOVERY_DECISION --> WAITING_FOR_HUMAN
    INTEGRATION_REVIEW --> FINAL_REVIEW
    INTEGRATION_REVIEW --> EXECUTING
    INTEGRATION_REVIEW --> DISPATCHING
    INTEGRATION_REVIEW --> ARCHITECT_RECOVERY_DECISION
    INTEGRATION_REVIEW --> WAITING_FOR_HUMAN
    FINAL_REVIEW --> PRODUCT_READY
    FINAL_REVIEW --> EXECUTING
    FINAL_REVIEW --> WAITING_FOR_HUMAN
    PRODUCT_READY --> GITOPS
    PRODUCT_READY --> FINAL_REVIEW
    GITOPS --> COMPLETE
    GITOPS --> FINAL_REVIEW
    GITOPS --> BLOCKED
    GITOPS --> WAITING_FOR_HUMAN
    COMPLETE --> [*]
    FAILED --> [*]
    BLOCKED --> [*]
    WAITING_FOR_HUMAN --> [*]
```

### Notes

- `QA_REVIEW` is a defined phase constant. The dispatch table maps it to `_advance_integration_review`.
- `WAITING_FOR_HUMAN`, `BLOCKED`, and `FAILED` are stop states for the current advance loop.
- A human resume can move a waiting run back to an active phase.
- `COMPLETE` is re-evaluated. A violation moves the run to `FAILED`.

---

## Diagram 11 — Work-Order Lifecycle

```mermaid
stateDiagram-v2
    [*] --> READY
    READY --> ACTIVE: dispatch eligible
    ACTIVE --> COMPLETED: verified and archived
    ACTIVE --> BLOCKED: blocker recorded
    ACTIVE --> FAILED: unrecoverable failure
    BLOCKED --> ACTIVE: blocker resolved
    BLOCKED --> CANCELLED: cancelled
    COMPLETED --> ACTIVE: explicit reopen with provenance
    ACTIVE --> SUPERSEDED: replaced by successor
    FAILED --> [*]
    CANCELLED --> [*]
    SUPERSEDED --> [*]
    COMPLETED --> [*]
```

### Notes

- A completed work order is immutable in place.
- A reopen records `reopened_from` and appends to `completion_history`.
- A revision must increase on amendment.
- A change to a code-affecting field can set `evidence_stale` on dependents.

---

## Diagram 12 — Knowledge Compiler Pipeline

```mermaid
flowchart LR
    Files["Source files"]
    Discover["discover_source_files"]
    Parse["parse.py"]
    Polyglot["polyglot_parse.py"]
    Augment["Framework compilers"]
    Resolve["resolve.py"]
    Registry["SymbolRegistry"]
    IR["CompilerIR"]
    Writer["KnowledgeWriter"]
    Nodes["Node store"]
    Revisions["Revision store"]
    Reverse["Reverse index"]
    Search["Search index"]
    Metrics["Metrics"]
    Enrich["Optional enrichment"]

    Files --> Discover
    Discover --> Parse
    Discover --> Polyglot
    Parse --> Augment
    Polyglot --> Augment
    Augment --> Resolve
    Registry --> Resolve
    Resolve --> IR
    IR --> Writer
    Writer --> Nodes
    Writer --> Revisions
    Nodes --> Reverse
    Nodes --> Search
    Nodes --> Metrics
    Nodes --> Enrich
```

### Framework compilers

- `fastapi_compiler.py`
- `django_compiler.py`
- `pydantic_compiler.py`
- `sqlalchemy_compiler.py`
- `celery_compiler.py`
- `alembic_compiler.py`
- `doc_compiler.py`
- `config_compiler.py`
- `cicd_compiler.py`
- `test_compiler.py`
- `cycle_compiler.py`
- `dead_code_compiler.py`
- `health_compiler.py`
- `impact_compiler.py`

---

## Diagram 13 — Deployment Architecture

This diagram shows the current local deployment model.
No container or cluster is used.

```mermaid
flowchart TB
    subgraph Workstation["Developer workstation"]
        subgraph PythonEnv["Python virtual environment"]
            Package["stackmind package"]
            CLI["stackmind CLI"]
            Daemon["LocalDaemon process"]
        end

        subgraph Project["Target project"]
            Source["Source code"]
            Sync[".sync runtime instance"]
            Knowledge[".sync/knowledge"]
            Learning[".sync/memory and .sync/skills"]
        end

        Home["~/.stackmindcli"]
        Git["Git repository"]
    end

    subgraph External["External services"]
        Anthropic["Anthropic API"]
        OpenAI["OpenAI API"]
        Gemini["Gemini API"]
        OpenRouter["OpenRouter API"]
        Ollama["Ollama local server"]
    end

    CLI --> Package
    CLI --> Daemon
    Daemon --> Sync
    Package --> Source
    Package --> Sync
    Package --> Knowledge
    Package --> Learning
    Package --> Home
    Package --> Git
    Daemon --> Anthropic
    Daemon --> OpenAI
    Daemon --> Gemini
    Daemon --> OpenRouter
    Daemon --> Ollama
```

### Notes

- The daemon listens on loopback.
- The daemon state is under `.sync/runtime/daemon/`.
- The global home holds settings and the project registry.
- External providers are optional.

---

## Diagram 14 — Security Boundaries

```mermaid
flowchart LR
    Operator["Operator"]
    TUI["TUI"]
    Daemon["Daemon loopback"]
    Token["Daemon token file"]
    Contract["Agent contract"]
    Gateway["ToolGateway"]
    Sandbox["ProcessSandbox"]
    Workspace["Workspace"]
    Secrets["Settings and environment keys"]
    Providers["Model providers"]

    Operator -->|"local input"| TUI
    TUI -->|"JSON-RPC"| Daemon
    Daemon -->|"admin token check"| Token
    Daemon -->|"start turn"| Gateway
    Gateway -->|"scope check"| Contract
    Gateway -->|"command check"| Sandbox
    Gateway -->|"authorized write"| Workspace
    Daemon -->|"read keys"| Secrets
    Daemon -->|"HTTPS"| Providers
```

### Security notes

- The daemon uses HTTP on loopback. It does not use TLS.
- Administrative methods require a token or console confirmation.
- Headless mode rejects console confirmation.
- Contracts limit paths and operations.
- The sandbox limits commands.
- Provider keys are stored in settings files or environment variables.
- Settings files do not receive restrictive permissions from the settings writer.

---

## Diagram 15 — Learning Pipeline

```mermaid
flowchart LR
    WorkOrder["Verified work order"]
    Snapshot["Workspace snapshot"]
    Experience["Experience record"]
    Index["Experience FTS5 index"]
    Memory["Memory record"]
    Mining["Pattern mining"]
    Cluster["Pattern cluster"]
    Skill["Candidate skill"]
    Verify["3-stage verification"]
    Active["Active skill"]

    WorkOrder --> Snapshot
    Snapshot --> Experience
    Experience --> Index
    Experience --> Memory
    Experience --> Mining
    Mining --> Cluster
    Cluster --> Skill
    Skill --> Verify
    Verify --> Active
```

### Notes

- Learning requires verified evidence.
- Experience records are immutable.
- Memory records can decay or be superseded.
- Skill versions are immutable.
- Promotion changes the active pointer.

---

## Diagram 16 — Daemon Request Lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant Client
    participant Server as DaemonHTTPServer
    participant Handler as Handler
    participant Protocol as JsonRpcProtocol
    participant Manager as SessionManager
    participant Storage as DaemonStorage

    Client->>Server: POST /rpc
    Server->>Server: acquire concurrency slot
    Server->>Handler: process request
    Handler->>Handler: validate Content-Length and body size
    Handler->>Handler: parse JSON
    Handler->>Protocol: handle(request)
    Protocol->>Protocol: validate JSON-RPC envelope
    Protocol->>Protocol: check admin authorization
    Protocol->>Manager: dispatch method
    Manager->>Storage: persist state when required
    Manager-->>Protocol: result
    Protocol-->>Handler: JSON-RPC response
    Handler-->>Client: HTTP 200
    Server->>Server: release concurrency slot
```

### Error paths

- Missing Content-Length: HTTP 411.
- Body too large: HTTP 413.
- Invalid JSON: HTTP 400.
- Too many concurrent requests: HTTP 503.
- Unknown method: JSON-RPC `-32601`.
- Policy denial: JSON-RPC `-32003`.
- Internal error: JSON-RPC `-32603`.

---

## Diagram 17 — Work-Order Dependency and Evidence Flow

```mermaid
flowchart TB
    Upstream["Upstream work order revision N"]
    Amend["Amendment to revision N+1"]
    Classify{"Changed field type"}
    Rework["Mark dependents requires_rework"]
    Revalidate["Mark dependents requires_revalidation"]
    Stale["evidence_stale marker"]
    Reverify["Re-run declared tests and build"]
    Clear["Clear stale marker"]
    Block["Keep marker and block revalidation"]

    Upstream --> Amend
    Amend --> Classify
    Classify -->|"code-affecting field"| Rework
    Classify -->|"test_plan only"| Revalidate
    Rework --> Stale
    Revalidate --> Stale
    Stale --> Reverify
    Reverify -->|"pass"| Clear
    Reverify -->|"upstream advanced again"| Block
```

### Notes

- Code-affecting fields include deliverables, dependencies, scope, instructions, description, and acceptance criteria.
- `test_plan` changes require revalidation, not rework.
- The historical completion record is preserved.
- The current evidence is invalidated.

---

## Diagram 18 — TUI Control Surface

```mermaid
flowchart LR
    Keyboard["Keyboard input"]
    Commands["commands.py"]
    State["state.py"]
    Layout["layout.py"]
    Views["views.py"]
    Terminal["terminal.py"]
    Client["DaemonClient"]
    Daemon["LocalDaemon"]
    Events["SSE events"]

    Keyboard --> Commands
    Commands --> Client
    Client --> Daemon
    Daemon --> Events
    Events --> State
    State --> Views
    Views --> Layout
    Layout --> Terminal
    Terminal --> Keyboard
```

### Notes

- The TUI is a presentation layer.
- The daemon is the source of truth for sessions and operations.
- The TUI recovers its transcript from events.
- The TUI does not write runtime files directly.

---

## Diagram 19 — Provider Gateway Flow

```mermaid
flowchart LR
    Runner["AgentRunner"]
    Gateway["ProviderGateway"]
    Adapter["ProviderAdapter"]
    Provider["External provider"]
    Tools["ToolGateway"]
    Errors["Typed provider errors"]
    Budget["Turn and tool budgets"]

    Runner --> Gateway
    Gateway --> Budget
    Gateway --> Adapter
    Adapter --> Provider
    Provider --> Adapter
    Adapter --> Gateway
    Gateway -->|"tool call"| Tools
    Tools -->|"result"| Gateway
    Gateway -->|"error"| Errors
    Errors --> Runner
```

### Notes

- The gateway mediates model calls and tool execution.
- The gateway enforces turn and tool limits.
- Provider errors are typed.
- The harness receives a result or a typed failure.

---

## Diagram 20 — Repository Module Map

```mermaid
flowchart TB
    Root["Repository root"]
    CLI["cli"]
    TUI["cli/tui"]
    Kernel["validators/kernel"]
    Daemon["validators/kernel/daemon"]
    Supervisor["validators/kernel/daemon/supervisor"]
    Harness["validators/harness"]
    Runner["validators/harness/runner"]
    Knowledge["validators/knowledge"]
    Compiler["validators/knowledge/compiler"]
    Memory["validators/memory"]
    Experience["validators/experience"]
    Skill["validators/skill"]
    Learning["validators/learning"]
    Verification["validators/verification"]
    Ingest["validators/ingest"]
    Schemas["schemas"]
    Templates["templates"]
    Migrations["migrations"]
    Tests["tests"]
    Docs["docs"]

    Root --> CLI
    Root --> Kernel
    Root --> Harness
    Root --> Knowledge
    Root --> Memory
    Root --> Experience
    Root --> Skill
    Root --> Learning
    Root --> Verification
    Root --> Ingest
    Root --> Schemas
    Root --> Templates
    Root --> Migrations
    Root --> Tests
    Root --> Docs
    CLI --> TUI
    Kernel --> Daemon
    Daemon --> Supervisor
    Harness --> Runner
    Knowledge --> Compiler
```

### Notes

- `cli/` contains command surfaces.
- `validators/` contains runtime behavior.
- `schemas/`, `templates/`, and `migrations/` support runtime instances.
- `tests/` contains the test suite.
- `docs/` contains design and governance documents.

---

## Diagram Validation Notes

- All component names come from source files or command output.
- All arrows show the direction of calls or data flow.
- The diagrams do not show a database server because the project does not use one.
- The diagrams do not show a container or cluster because the repository has no container or cluster configuration.
- The diagrams do not show a message broker because the project does not use one.
- The diagrams show optional external providers as external systems.
- The diagrams show the daemon as a local process.
