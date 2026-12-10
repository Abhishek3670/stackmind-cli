# Changelog

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [3.22.0] - 2026-12-10

### Added
- **Delivery Recovery, Protected Verification Reserves & Coordination Envelopes**:
  - Added staged budget allocations (`planning`, `implementation`, `verification_reserve`, `transport`) and `protected_verification_reserve` in `validators/kernel/daemon/supervisor/`, ensuring atomic lock-serialized reservations with rollback on rejected starts (`reserve_operation_turn`).
  - Added run/session-scoped budget resolution (`_resolve_state_for_turn` in `validators/kernel/daemon/supervisor/core.py`) so unrelated workspace sessions and new `:goal` runs do not inherit exhausted budgets from other runs.
  - Added `handoff_envelope` metadata and `AttemptLedger` accounting across `SessionManager` (`validators/kernel/daemon/manager.py`) and supervisor phases.
- **Provider Timeouts, Rate-Limit Backoff & Supervisor-Owned QA Reviews**:
  - Added configurable `provider_turn_timeout` (default `0` / unlimited wall-clock cap, with stream inactivity/cancellation watchdogs active) exposed via `:config provider-timeout <sec|unlimited>` and the TUI Settings panel (`cli/tui/commands.py`, `cli/tui/settings_panel.py`, `validators/kernel/settings.py`).
  - Added cancellable 5-minute 429 rate-limit retry backoff across provider adapters (`validators/kernel/providers/adapter.py`) with stream watchdog first-chunk deadline extension (`validators/kernel/providers/gateway.py`).
  - Separated independent read-only `qa_review` turns (`submit_qa_verdict`, `QA_REVIEW_SYSTEM_PROMPT`, `QA_REVIEW_CORE_TOOL_NAMES`) from QA test-authoring turns, retiring legacy worker `.sync/inbox/claude/**` verdict write grants (`validators/harness/authoring_compiler.py`, `authoring_policy.py`, `authoring_readiness.py`).
- **Authoring Idempotency, Ledger Migration & Final-Review Budgeting**:
  - Fingerprinted full work-order execution/verification metadata in `validators/kernel/daemon/authoring.py`, verified stored work-order digests before serving idempotency cache hits, added deterministic legacy batch ledger migration, and rolled back partial authoring batches cleanly.
  - Bounded `final_review_rounds` / `max_final_review_rounds` and reset `gitops_retries` cleanly on resume (`validators/kernel/daemon/supervisor/review.py`, `validators/kernel/daemon/supervisor/gitops.py`), while cancelling stranded duplicate planning WOs and architect delegation WOs.

### Fixed
- **Secret-Path Filtering & Supervisor-Owned QA Verdict Routing**:
  - Replaced the broad `*token*` pattern in `ContractEvaluator._is_secret_path` (`validators/kernel/contract.py`) with explicit `_SECRET_DIRECTORY_NAMES` and `_SECRET_NAME_PATTERNS` so source modules such as `calc/engine/tokens.py` and `tokenizer.py` are readable while `.sync/runtime`, `.git`, `.env`, and secret token/key files stay denied.
  - Updated `_handle_qa_gate_pending` and `_escalate_qa_or_halt` (`validators/kernel/daemon/supervisor/execution.py`, `recovery.py`, `manager.py`) to route invalid `PASS` verdicts classified as `QAFailureClass.PRODUCT_FAILURE` to worker rework, halt deterministically on `QA_VERDICT_MISSING` / `QA_REVIEW_BUDGET_EXHAUSTED` for human intervention, and allow explicit `:resume` (`reset_transient_qa=True`) to renew QA review budgets.
- **Role Boundaries, Loop-Guard Diagnostics & Canonical Index Counts**:
  - Removed arbitrary `run_command` access from Architect policies (`validators/kernel/identity.py`, `permission_matrix.py`, `validators/harness/task_contract.py`), tightened repair/planning prompts with canonical work-order inventories to prevent duplicate batch cloning, and surfaced `guard_error` / `guard_tool_errors` on loop-guard stops (`validators/harness/runner/completion.py`, `staging.py`).
  - Extracted shared `sync_work_order_index_counts` (`validators/kernel/work_order_ops.py`) across authoring, reconciliation, bootstrap, and archival so `INDEX.yaml` counts stay aligned with canonical `ACTIVE` (including `PENDING`), `COMPLETED`, `BLOCKED`, and `CANCELLED` buckets.
  - Added `PROVIDER_STREAM_INTERRUPTED` transient classification (`attempts.py`, `models.py`), retried interrupted planning turns once (`phases.py`), and added a recheck retry for stalled `ARCHITECT_REPAIR` operations.
- **Coordinator FIFO Contention Queue Cleanup & Recovery Diagnostics**:
  - Added `SessionManager._prune_stale_contention_queue` (`validators/kernel/daemon/manager.py`) and invoked it across `complete_operation`, `force_clear_active_operation`, `begin_operation`, startup recovery, resume/re-attest recovery, and `cancel_session` so terminal or unowned slot entries no longer block later dispatches.
  - Updated `_advance_recovery_decision` and `_architect_turn` (`validators/kernel/daemon/supervisor/recovery.py`) to clear stale contention state on fallback cleanup and surface `OperationContentionError` causes in `state.error` rather than masking them.
- **TUI Error Preservation, Streaming Timeouts & Daemon Port Checks**:
  - Stopped `AutonomousDeliveryState.add_message` (`cli/tui/state.py`) duplicate suppression at non-command `user` prompt boundaries and marked turn submission `[ERROR]` entries with `is_error=True` (`cli/tui/commands.py`) so repeated errors or replies on subsequent turns remain visible.
  - Updated `stackmind daemon start` (`cli/daemon.py`) to fail fast with a `ClickException` when the target port is already served by another daemon, honored `client_timeout=0` in interactive TUI sessions, preserved `TREE.yaml` live operation snapshots across lookup errors, and retained queued FIFO prompts across transient failures.

## [3.21.0] - 2026-12-03

### Added
- **Strict Runtime & Final Acceptance Gates (`STACKMIND_STRICT_GATES_MODE=shadow|enforce`)**:
  - Added [`validators/harness/strict_runtime_gate.py`](validators/harness/strict_runtime_gate.py) (`shadow` by default) to deterministically validate installed `node_modules/<pkg>/package.json` manifests vs. declared dependencies and undeclared JS/TS imports, resolve HTML `<script>`/`<link>`/service-worker and local module imports on disk, and execute a loopback ephemeral-port HTTP server boot probe (`GET /api/health` with direct `ProxyHandler({})`).
  - Wired strict runtime findings and explicit command `returncode`/`exit_code` verification (`_has_explicit_returncode`) into `IntegrationGate` (`validators/harness/integration_gate.py`), plus `FINAL_REVIEW` checks in `evaluate_final_acceptance` (`validators/harness/review_gate.py`) flagging `QA_NO_TEST_EVIDENCE` on code deliverables.
- **Timeout Recovery Semantics (`BLOCKED_TIMEOUT`)**:
  - Added `block_work_order_timeout` in `validators/kernel/work_order_ops.py` so timed-out active work orders transition to `BLOCKED_TIMEOUT` instead of `CANCELLED`, preserve downstream dependency edges during graph healing, and remain mandatory acceptance prerequisites in `required_wo_ids_for_run`.
  - Updated `LayaDecisionAdapter.decide_recovery_action` (`validators/routing/laya_adapter.py`) and supervisor recovery prompts (`validators/kernel/daemon/supervisor/recovery.py`) to escalate first timeouts to `amend_contract` (`rev + 1`) and repeat timeouts to `architect_fix` (split/restructure guidance).
- **Polyglot Knowledge Graph & Self-Healing `WorkOrderGraph`**:
  - Expanded the Tree-sitter knowledge compiler (`validators/knowledge/compiler/`) across JS/TS, Go, Rust, Java, C, C++, HTML, and CSS.
  - Introduced `WorkOrderGraph` with mtime-based cache invalidation and self-healing dependency reconciliation (`validators/kernel/work_order_ops.py`).

### Fixed
- **Live Junction Removal, Python 3.10 Safe Cleanup & Sandbox Limits**:
  - Removed live `node_modules` directory junctions inside scratch temp dirs and implemented Python `>=3.10` `safe_rmtree` and `safe_temp_dir` helpers (`validators/kernel/workspace.py`) that unlink symlinks/junctions safely without recursing into real project dependencies.
  - Raised default sandbox memory limit to `4096` MB (`validators/harness/sandbox.py`), made unimplemented `browser_*` tool stubs raise `NotImplementedError` instead of returning silent no-op passes, and removed synthesized passing `FINAL_REVIEW` fallbacks.
- **Bounded, Change-Aware `BLOCKED` Auto-Resume & Completion Integrity**:
  - Updated `SessionManager._drive_run` (`validators/kernel/daemon/manager.py`) to bound auto-resumes (`STACKMIND_MAX_AUTO_RESUMES=20`, `STACKMIND_MAX_TRANSIENT_AUTO_RESUMES=2`), preserve retry/repair counters across internal resumes (`preserve_counters=True` in `_prepare_run_for_resume` and `unblock_in_flight_work_orders`), and compare normalized, mtime-independent workspace/YAML fingerprints (`_compute_resume_fingerprint`, refreshed post-prepare).
  - Fixed `delivery_integrity.qa_status` (`validators/harness/delivery_integrity.py`) to return `QA_INCONCLUSIVE` on `NO_TEST_EVIDENCE` / `QA_PROVISIONAL_PASS` ahead of gate checks, prevented `recovery.py` (`_is_valid_completed_wo`) from closing WOs with `missing_deliverables` as `COMPLETED`, and added non-empty directory deliverable hashing in `completion_record_for` (`validators/kernel/daemon/supervisor/release.py`).
- **Harness Staging, Reconciliation & TUI Responsiveness**:
  - Protected active repair/rework work orders targeting `COMPLETED` files from being auto-cancelled in `reconcile_active_work_orders_with_plan` (`validators/kernel/daemon/authoring.py`), excluded implied parent directories from scope gates, healed flat placeholder files during staging overlay/commit, and reduced TUI input lag via VT100 line-erase and cached transcript hashing.

## [3.20.0] - 2026-11-26

### Added
- **Full-Stack Unified Entrypoint Governance & Cross-Tier Routing**:
  - In `validators/harness/runner/prompts.py` (`LEAD_ARCHITECT_SYSTEM_PROMPT`), mandated the *Full-Stack Runnable Integration Invariant*: whenever an architecture plan specifies frontend UI communicating with backend API routes, the Lead Architect must author an executable integration work order (`type: code`) delivering a unified entrypoint runner (`run_app.py`, `server.py`, or static mounts `StaticFiles` / `express.static`) and explicit backend CORS (`allow_origins=['*']`).
  - In `validators/harness/runner/completion.py`, expanded `SYSTEM INTEGRATION RULE` to require an executable entrypoint deliverable (`run_app.py`, `server.py`, or static files mounting) for full-stack architectures.
  - In `validators/harness/integration_gate.py`, implemented `_check_fullstack_entrypoint_integrity` to deterministically verify that full-stack projects declare unified entrypoints (`run_app.py`, `server.py`, `main.py`, `package.json` start scripts, or static mount calls) before approving integration review.
  - In `validators/harness/delivery_integrity.py`, dynamically inspects and loads non-superseded work orders, eliminating hardcoded work order ID sets and preventing false-positive duplicate work-order rejections across planning and release evaluations.
- **Full-Stack Live Integration QA Testing Doctrine**:
  - In `validators/harness/runner/models.py` (`QA_SYSTEM_PROMPT`), instructed QA agents to author integration test suites verifying unified application entrypoints and live endpoint behavior using `TestClient` (FastAPI/Starlette) or `test_client()` (Flask), ensuring both API routes (HTTP 200/201) and static files (HTML/JS) resolve without 404 or cross-origin relative path errors.
- **TUI Settings Panel Model Browser & Provider Key Discovery**:
  - In `cli/tui/settings_panel.py`, implemented full interactive model switching and custom base URL discovery for Ollama and local OpenAI-compatible endpoints (`/v1/models`).
  - Added visual model list picker and dedicated provider configuration menus.

### Fixed
- **Architect Authoring & Supervisor Recovery Loop Hardening**:
  - In `validators/kernel/daemon/supervisor/recovery.py`, enhanced `_apply_architect_fix` to auto-bump revisions, safely clear blocked markers, and prevent false-positive `MAX_AUTHORING_REPAIRS_EXHAUSTED` loops.
  - In `validators/kernel/daemon/supervisor/review.py`, synthesized canonical passing verdicts when the architect successfully completes integration reviews on disk.
  - In `validators/kernel/daemon/supervisor/phases.py`, ensured QA verdict archiving uses `rejected` suffix during QA defect routing, ensuring fresh review dispatch after developer repairs.
  - In `validators/harness/delivery_integrity.py`, removed static `KNOWN_SUPERSEDED_WO_IDS` constant that erroneously masked active work orders in clean workspaces.

## [3.19.0] - 2026-11-23

### Added
- **Worker Knowledge Graph Query Access**:
  - Exposed `query_graph` tool directly to worker agents in `validators/kernel/gateway.py` and `validators/kernel/tools.py`. Workers can now explore project structure, symbol hierarchies, call chains, and routes via the in-memory compiler knowledge graph even when physical files do not exist yet on disk.
  - Added smart filtering to prevent non-fatal file-read probe attempts from tripping consecutive tool failure circuit breakers.
- **TUI Line Clear (`Ctrl+U`) Binding**:
  - Added `Ctrl+U` (`VK_U`) shortcut across `RawLineEditor` and `Win32ConsoleReader` to instantly kill/clear the composer input line buffer without requiring repeated backspaces.
- **QA Dependency Assurance**:
  - Enforced package manifest verification (`package.json`, `requirements.txt`) and automatic dependency installation in the QA verification pipeline prior to running test suites.

### Fixed
- **Terminal SGR Mouse Tracking Escape Sequence Leakage**:
  - In `cli/tui/keyboard.py` and `cli/tui/terminal.py`, expanded `DISABLE_MOUSE_REPORTING_SEQ` to extinguish all terminal mouse modes (`\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1005l\x1b[?1006l\x1b[?1015l`), including any-event motion tracking (`?1003`) and urxvt (`?1015`).
  - In `cli/tui/settings_panel.py` (`_read_field_input`), added an in-flight pipe drain grace period (20ms) and switched input echoing to full-line clear-and-render (`\r\x1b[2K...`) with continuous mouse artifact purging, eliminating raw mouse escape spam (`^[[<35;...`) from leaking into model name, API key, and URL prompts.
  - In `cli/tui/keyboard.py` (`_parse_escape_sequence`), classified unclicked mouse motion (`btn == 35`) as `<MOUSE_IGNORE>` and handled caret representations across single, double, and triple bracket formats (`[<`, `^[<`, `^[[<`, `^[[[<`).
  - In `drain_console_input()`, added explicit flushing of `_win32_reader._pending_keys`.
  - In `validators/kernel/settings.py` (`sanitize_model_name`), enhanced regex sanitization to strip arbitrary bracket variations and wrapped coordinate suffixes (`;yM`).
- **Role-Deliverable Compatibility & Work Order Auto-Unblocking**:
  - In `validators/kernel/daemon/authoring.py`, inverted role-deliverable checks in `reconcile_active_work_orders_with_plan` to enforce deliverable invariants (backend deliverables `.py`/`.sql` to `codex`, frontend `.html`/`.css` to `gemini`, test suites to `gemma`) as authoritative overrides over milestone agent tags, preventing `AuthoringGate` rejections.
  - Added self-healing in `reconcile_active_work_orders_with_plan` to automatically clear `BLOCKED` status and `blocked_reason` on disk once role-deliverable incompatibilities are reconciled.
  - Expanded `normalize_work_order_data` in `validators/harness/authoring_yaml.py` to auto-normalize `assigned_agents` across all deliverable file extensions.
  - Added parser support in `authoring.py` for work order markdown tables embedded in `PLAN.md` and automatic revival of plan tasks erroneously marked cancelled.
- **Supervisor Recovery & 429 Rate Limit Handling**:
  - Added exponential backoff and jitter for HTTP 429 / rate limits in `OpenAICompatibleAdapter` and `validators/kernel/daemon/supervisor/recovery.py`.
  - Isolated transient rate limits from persistent `repair_attempts` counters to prevent premature transitions to `Phase.BLOCKED`.
  - In `validators/kernel/daemon/manager.py` (`_prepare_run_for_resume`), wrapped session plan listing in safe error handling to prevent `KeyError: 'unknown session'` crashes on mock or external sessions.
  - Synchronized `published_wo_ids` upon discovery and forwarded detailed QA failure evidence directly to architect recovery contexts.
- **Sandbox & Windows Compatibility Shims**:
  - Added Windows platform shims for `grep` and `npx`, and injected non-interactive CI environment variables (`CI=true`, `npm_config_yes=true`) to eliminate prompt hangs during dependency installation and tool execution.
  - Corrected dotfile exclusions and submodule prefix matching in contract scope rules.

## [3.18.0] - 2026-11-14

### Added
- **Provider Streaming Silence Watchdog**:
  - Added `stream_idle_timeout` setting (default: 600s, configurable via `:stream_idle_timeout` or `settings.json`) to `StackMindSettings` in `validators/kernel/settings.py`.
  - Added `:stream_idle_timeout` (`:stream-timeout`, `:idle-timeout`) command in `cli/tui/commands.py` and `cli/tui/command_dialog.py`.
  - Integrated streaming watchdog timer into `ProviderGateway` (`validators/kernel/providers/gateway.py`) to detect and abort hanging SSE/streaming connections without user stalling.
- **Lead Architect Playbook Grounding & Chat Rejection**:
  - In `validators/kernel/tools.py` (`write_file`), added strict validation rejecting conversational greetings or informal chat text accidentally written to `PLAN.md`.
  - In `validators/harness/plan.py` (`repair_plan_structure`), added automatic detection of UI/frontend keywords (`webpage`, `landing`, `ui`, `frontend`, `portfolio`, `html`, `css`) to infer and assign frontend milestones to `gemini` rather than defaulting to `codex`.
  - In `validators/kernel/daemon/authoring.py` (`determine_assigned_agent`, `decompose_milestone`), grounded generic milestones in project goal keywords and extracted goal metadata from `WO-000.yaml`.
  - In `validators/harness/task_contract.py`, injected specialized Lead Architect playbook instructions for `WO-000` turns.
  - Added unit test suite in `tests/test_playbook_grounding_and_chat_rejection.py`.

### Fixed
- **Test Suite Dual-Syntax Verification**:
  - In `validators/harness/review_gate.py`, added Python syntax compilation and JavaScript comment stripping (`re.sub(r'^\s*/\*.*?\*/', '', content, flags=re.DOTALL)`) for test files ending in `.js` containing Python test suites, resolving dual syntax check rejections between Node.js and Python compilers.
- **Meta-Work Order & Roadmap Classification**:
  - In `validators/harness/authoring_compiler.py` and `validators/harness/authoring_readiness.py`, expanded `_is_meta_work_order` to classify architecture planning, research, post-release roadmap orders (such as `WO-025`, `WO-036`), and audit orders as meta-work orders, eliminating `MISSING_CONTRACT` and `WORKER_ROLE_NOT_PERMITTED` errors for `claude`.
  - In `validators/harness/authoring_semantic.py`, disallowed `.sync/` and `schemas/` paths as work order deliverables and rejected meta-order titles attempting to patch existing tasks through child orders.
- **Supervisor Recovery Decision & Invariant 4 Hardening**:
  - In `validators/kernel/daemon/supervisor/recovery.py` and `controls.py`, hardened transition checks to prune cancelled ghost work orders (`WO-007`, `WO-008`, `WO-009`, `WO-010`) before verifying Invariant 4, preventing `StateIntegrityError` during `ARCHITECT_RECOVERY_DECISION -> DISPATCHING`.
  - In `controls.py` (`resume_run_with_human_override`, `re_attest_run`), automatically cleared stale blockers and rediscovered worker work orders directly from disk.
- **False Architect Completion Nudge Elimination**:
  - In `validators/harness/runner/completion.py` and `validators/kernel/providers/gateway.py`, recognized `.sync/decisions/recovery/`, `INDEX.yaml`, and `PLAN.md` as valid architectural deliverables so valid recovery turns are not misclassified as empty completions.
- **TUI Dropdown Artifact Clearing**:
  - In `cli/tui/keyboard.py` and `cli/tui/terminal.py`, added clean line-clearing when dropdown height shrinks (`prev_H > new_H`) and fixed stream passing in `_clear_dropdown`, eliminating ghost suggestion lines on the terminal screen.

### Changed
- **Repository Scaffold Hygiene**:
  - In `cli/init.py`, removed automatic generation of boilerplate `README.md`, `CHANGELOG.md`, and `VERSION` files during `stackmind init`, reserving their authoring for specialist agents (Lead Architect, GitOps) as functional project milestones.

## [3.17.0] - 2026-11-12

### Fixed
- **TUI Thinking Timer Isolation**:
  - Each `▼ Thought for Xs` segment now tracks its own independent start time instead of sharing a single cumulative timer. Fixed `_append_thinking_segment()` in `cli/tui/state.py` to never append to already-finalized segments (those with an `elapsed` field), and `_finalize_last_thinking_segment()` to iterate in reverse and finalize only the last unfinalized thinking segment.
- **Cross-Process Lock Race Condition** (`cli/lock.py`):
  - Concurrent `acquire_lock` / `release_lock` calls can no longer overwrite each other. Introduced `_lock_gate()` context manager using OS-level file locking (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX) around `.sync/runtime/.LOCK.gate` to serialize all lock mutations as a single atomic read-decide-replace operation.
  - PID+UUID-isolated temporary files prevent collisions between concurrent writers.
  - Retry loop in `read_lock()` handles transient Windows `PermissionError` during file replacement.
- **Daemon State Truncation on Failed Save** (`validators/kernel/daemon/storage.py`):
  - Removed dangerous direct-write fallback (`open("w")`) that could truncate the state file to 0 bytes on crash. Replaced with 10-retry progressive backoff (`0.02 * (attempt + 1)`), automatic `.bak` backup before replacement, and `.pending.json` fallback path.
  - `load()` now recovers from `.pending.json` or `.json.bak` if the primary state file is corrupt or missing.
- **Daemon Request Size & Concurrency Limits** (`validators/kernel/daemon/server.py`):
  - Added `MAX_REQUEST_BODY_SIZE` (16 MB, configurable via `STACKMIND_MAX_REQUEST_BODY_SIZE`) with `Content-Length` validation (411/400/413 responses).
  - Added `BoundedSemaphore(64)` concurrency cap (configurable via `STACKMIND_MAX_CONCURRENT_REQUESTS`) with 503 rejection for excess connections.
  - Added 30s client socket timeout (configurable via `STACKMIND_CLIENT_SOCKET_TIMEOUT`) for slowloris protection.

## [3.16.0] - 2026-11-12

### Added
- **Autonomous Uninterrupted Orchestration with Laya Decision Specialist**:
  - Implemented `LayaDecisionAdapter` in `validators/kernel/daemon/supervisor/laya_adapter.py` providing deterministic, schema-compliant fallback recovery decisions when architecture repair turns fail, time out, or stall.
  - Added autonomous recovery decision fallback into `_load_recovery_decision` and `_advance_recovery_decision` in `recovery.py` and `phases.py`, eliminating manual `:resume` interruptions and avoiding `MAX_RECOVERY_ATTEMPTS_EXHAUSTED` loops.
  - Added turn timeout rescue for `Phase.ARCHITECT_RECOVERY_DECISION` in `validators/kernel/daemon/supervisor/core.py`, preventing runner timeouts from forcing the session into `WAITING_FOR_HUMAN` or `BLOCKED`.
  - Added comprehensive test coverage in `tests/test_autonomous_recovery_and_laya_decision.py` verifying synthetic decision generation, schema compliance, and timeout recovery.

### Fixed
- **In-Memory Python Syntax Verification in Review Gate**:
  - In `validators/harness/review_gate.py` (`run_stack_appropriate_verifier`), replaced external `subprocess.run([sys.executable, "-m", "py_compile", ...])` with in-memory Python syntax compilation using `compile(content, str(target), "exec")`.
  - Resolves Windows filesystem locking issues (`[Errno 13] Permission denied`) caused by concurrent processes writing into `.pyc` caches in `__pycache__` directories.
- **Delegation Routing & QA Review Hijacking Prevention**:
  - In `validators/kernel/tools.py` (`delegate_task`), constrained `is_review` to only match when `canonical_role == "qa"` or `canonical_agent in ("gemma", "qa")`. Prevents worker instructions that mention words like "verify" from inadvertently hijacking active worker delegations into predecessor QA review operations.
  - Added explicit `work_order_id` argument and `\b(WO-\d{3})\b` regex parsing to `delegate_task` to ensure worker re-dispatch binds directly to existing active repair work orders (e.g. `WO-003`).
  - In `_find_existing_deliverable_owner`, prioritized active work orders over completed predecessor tasks even when work orders are momentarily transitioning.
- **Supervisor Operation Cleanup & Re-blocking Prevention**:
  - Cleaned up stale `dependency_escalation_op_id` in `_reset_phase_operation_id()` and `_cleanup_orphaned_operations()` in `manager.py`, preventing cancelled turns from immediately re-blocking the supervisor loop in 25ms.
  - Routed failed dependency escalations to `Phase.ARCHITECT_RECOVERY_DECISION` rather than immediately transitioning to `Phase.BLOCKED`.
- **TUI Cursor Drift Elimination & Composer Margins**:
  - In `cli/tui/app.py` and `cli/tui/terminal.py`, clamped composer cursor row and column coordinates strictly within layout bounds, eliminating cursor drift during typing, command execution, and viewport shifts.
  - Drained trailing mouse escape sequences from input buffers to prevent escape sequences from leaking into composer text.
  - Hoisted mouse reporting imports in `cli/tui/terminal.py`, fixing `UnboundLocalError` on `:exit`.
  - Excluded internal work-order and QA reports from conversational transcript recovery in `cli/tui/app.py`.
- **LLM Chat History Error Sanitization**:
  - Sanitized raw transport errors (e.g. Ollama 402 billing notices) and internal system notices from agent chat histories in `validators/harness/` and `cli/tui/app.py`, preventing transient server messages from polluting LLM context windows.

### Refactored
- **Ponytail Compiler AST Helper Deduplication**:
  - Added canonical `safe_unparse()` and `location()` implementations to `validators/knowledge/compiler/parse.py`.
  - Deduplicated repeated AST unparsing and node location helper routines across Alembic, Celery, Django, FastAPI, Pydantic, and SQLAlchemy compilers, cutting boilerplate and ensuring uniform error handling.
- **Contract SHA-256 Hash Deduplication**:
  - In `validators/harness/contract_gate.py`, replaced internal `_contract_file_sha256` implementation by directly importing and reusing `validators/harness/contract_hash.py`.

## [3.15.0] - 2026-11-11

### Added
- **Terminal Mouse Interaction & SGR Extended Reporting**:
  - Enabled standard terminal SGR mouse reporting (`\x1b[?1000h\x1b[?1002h\x1b[?1006h`) in `cli/tui/keyboard.py` and `cli/tui/terminal.py`.
  - Added Windows Console QuickEdit mode synchronization: automatically clears `ENABLE_QUICK_EDIT_MODE` when mouse reporting is enabled so clicks, drags, and wheel events route directly to the TUI; safely restores QuickEdit on exit or when mouse reporting is disabled.
  - Added `:mouse [on|off]` slash command to toggle mouse reporting at runtime, registered in autocomplete dropdown and command palette.
- **Collapsible Runtime Side Panel (`Ctrl+B`)**:
  - Added sidebar toggle support via keyboard shortcut (`Ctrl+B`), clickable header button (`[–]` to collapse, `[+ Expand]` to restore), divider click (`│`), or slash commands (`:collapse`, `:panel`, `:sidebar`).
  - Added `:scrollbar [on|off]` command to control right-edge scrollbar visibility when the side panel is collapsed.
- **Column-Isolated In-App Drag-to-Copy**:
  - Added `_handle_mouse_release` in `cli/tui/app.py` to extract conversation text cleanly without selecting sidebar widgets, divider characters, or prompt input.
  - Preserves 100% of leading indentation, nested bullet points (`•`), list markers (` 1 `), and blank separator lines.
  - Automatically trims outer conversation margin padding (`Padding((0, 1))`) so top-level headings are flush while relative list indentation is preserved.
- **Pristine Markdown Copying in `:copy`**:
  - Integrated `strip_internal_reasoning` and `format_contract_payload` in `cli/tui/commands.py` (`:copy`) so raw contract JSON and `<think>` tags are formatted into clean Markdown with original code backticks, indentation, and line spacing.
- **Edge-to-Edge True ANSI Clearing**:
  - Replaced space padding with `\x1b[K` (*Erase to Line End*) in `_pad_frame_to_width` in `cli/tui/terminal.py` and stripped trailing spaces in `slice_conversation_viewport` in `cli/tui/layout.py`. Eliminates hundreds of trailing space characters from terminal cells and guarantees native terminal selections copy clean empty newlines without full-width space blocks.

### Fixed
- **Read-Write Contract Auto-Defaulting on Recovery**:
  - In `validators/kernel/contract.py`, worker contracts declaring authorable files default to read-write mode to prevent unauthorized write attempts during recovery cycles.
- **Sanitized Null Work Orders in Recovery Decisions**:
  - In `validators/kernel/daemon/supervisor/recovery.py`, sanitized null or missing `replacement_work_orders` and contract revisions, preventing validation crashes on autonomous repair application.

### Performance
- **Ponytail Ladder Optimizations**:
  - Consolidated duplicate trailing whitespace regex passes into shared `_strip_trailing_spaces` helper across layout and terminal rendering.
  - Compacted `_pad_frame_to_width` and `:scrollbar` command parsing.

## [3.14.1] - 2026-11-10

### Added
- **Multi-Agent Orchestration Empirical Study & Evaluation**:
  - Published comprehensive empirical telemetry and analysis report across 204 journal turns, 6.06M tokens, and 4 specialized agents in `reports/STACKMIND_ORCHESTRATION_DEEP_STUDY.md`.
  - Details behavioral profiles, security audit routing, token expenditure patterns, and architectural recommendations for future engine releases.

### Fixed
- **Retrospective Dependency Graph Validation Exemption**:
  - In `validators/kernel/daemon/supervisor/dependencies.py`, completed work orders (`bucket == "COMPLETED"`, `status == "COMPLETED"`, or declared `completion`) are now exempt from retrospective dependency graph validation and re-evaluation.
  - Fixes critical deadlock where pruning an obsolete prerequisite caused subsequent completed tasks declaring it to fail graph validation and trigger infinite recovery loops.
- **Deterministic Work Order Completion in Autonomous Recovery**:
  - In `validators/kernel/daemon/supervisor/recovery.py` (`_clear_worker_blocker`, `_advance_repair`), work orders that already have verified completion on disk are automatically marked `COMPLETED`, added to `completed_wo_ids`, removed from `worker_wo_ids`, and skip worker redispatch.
- **Dynamic `PYTHONPATH` Workspace Root Injection & Allowlist**:
  - Added `PYTHONPATH` to `DEFAULT_ENV_ALLOWLIST` in `validators/kernel/sandbox.py`.
  - Automatically injected project workspace root into `PYTHONPATH` for sandboxed test runner execution (`run_tests` in `validators/kernel/tools.py`), resolving `ModuleNotFoundError` for local project modules (e.g. `src/`) during QA verification.
- **Snapshot State Verification Exemption for Governance Artifacts**:
  - Excluded `.sync/` and `.git/` directories from state snapshot hashing in `validators/harness/runner/verification.py`, allowing governance files (e.g. recovery decisions, inbox notifications) to be safely authored without tripping false-positive verification errors.
- **Turn 1 Planning Deliverable Auto-Synthesis**:
  - Synthesized `PLAN.md` directly from planning turn output in `validators/harness/runner/completion.py` when the architectural lead model completes planning without explicit file creation tool calls.
- **Direct Resume Dispatching for Active Runs**:
  - In `validators/kernel/daemon/supervisor/phases.py`, `:resume` now checks `worker_wo_ids` and advances directly to `DISPATCHING`/`EXECUTING`, preventing erroneous reversions to `PLANNING`.

## [3.14.0] - 2026-11-09

### Added
- **Ponytail Turn Budget Scaling & Autonomous Resume Durability**:
  - Sized the `:resume` command grant to 500 turns (configurable dynamically via `STACKMIND_TURN_BUDGET` environment variable) and initial run turn budget to `200 + 20 * N` work orders in `validators/kernel/daemon/manager.py` and `validators/kernel/daemon/supervisor/phases.py`.
  - Raised `max_human_resumes` cap from 2 to 100 and `max_daemon_restarts` to 50, preventing `human resume cap exhausted` re-attestation rejections on complex multi-agent runs.
  - Re-ordered resume preparation in `SessionManager`: `_prepare_run_for_resume` now executes ahead of `re_attest_run`, ensuring newly confirmed budgets take effect before state re-attestation.
  - Reset `budget_usage["FINAL_REVIEW"]` on resume and re-routed active runs to `Phase.DISPATCHING` instead of prematurely trapping resumed sessions in `FINAL_REVIEW`.
- **Harness Tool Limits Scaling**:
  - Increased `DEFAULT_MAX_TOOL_CALLS` and `DEFAULT_MAX_TURNS` from 20 to 75 in `validators/kernel/gateway.py`, preventing mid-turn truncation on heavy test or authoring cycles.
- **Authoring Gate & Report Deliverable Normalization**:
  - Added first-class support for `deliverable.type: report` across `validators/harness/authoring_gate.py` and `schemas/work-order.schema.json`.
  - Hardened deliverable path evaluation in `authoring_gate.py` to prevent `str(None) -> "none"` from failing role-check invariants with false-positive `Role-deliverable mismatch: QA agent cannot be assigned deliverable 'none'`.
- **Plan Auto-Attestation on Resume**:
  - Auto-defaults `plan_id = "PLAN-001"` in `validators/harness/review_gate.py` and `validators/kernel/daemon/manager.py` whenever `PLAN.md` is present on disk, eliminating false `FINAL_ACCEPTANCE_BLOCKED: no user-approved plan is recorded for this run`.
- **Ephemeral Test Log Exemption & Evidence Normalization**:
  - Excluded ephemeral test logs (`tests/*.log`, `.node_test_output.log`) from peer-owned deliverable registration in `validators/harness/contract_gate.py`, preventing cross-worker contract collision blocks.
  - Normalized dictionary-shaped QA verdict evidence in `validators/kernel/daemon/supervisor/execution.py` before list operations to prevent `AttributeError: 'dict' object has no attribute 'extend'`.

### Fixed
- **Autonomous Recovery Loop Resolution & Worker Contention Prevention**:
  - Implemented immediate archiving of consumed recovery decision files (`.sync/decisions/recovery/{wo_id}.decision.json`) upon application in `_apply_recovery_decision` and on repair exit in `_advance_repair` (`validators/kernel/daemon/supervisor/recovery.py`).
  - Added automatic action normalization: when a blocker is an `INVALID_DEPENDENCY`, `SUPERSEDED_DEPENDENCY`, or `DEPENDENCY_DEADLOCK`, any `amend_contract` decision is automatically normalized to `architect_fix`. This directs the Lead Architect with permissions to rewrite `.sync/work-orders/ACTIVE/` instead of looping on contract updates.
  - Eliminated `Architect turn contention cleanup` preemption loops where worker agents (`codex`, `gemma`) were repeatedly cancelled mid-turn.

## [3.13.0] - 2026-11-04

### Added
- **Evidence-Based Closed-Loop Verification ("LLM Proposes, Harness Decides")**:
  - **`QA_NO_TEST_EVIDENCE` Outcome & Stack-Appropriate Static Verifiers**:
    - Introduced `QA_NO_TEST_EVIDENCE = "NO_TEST_EVIDENCE"` and `QA_PROVISIONAL_PASS = "PROVISIONAL_PASS"` in `validators/harness/review_gate.py`.
    - Implemented `run_stack_appropriate_verifier` providing deterministic syntax and structure validation:
      - JavaScript/TypeScript: `node --check` with deterministic AST balance checks.
      - Python: bytecode compile check via `python -m py_compile`.
      - HTML: document tree balance and structure parsing via `HTMLParser`.
      - CSS: selector syntax and block brace matching.
      - JSON: structural parsing via `json.loads`.
    - In `validate_qa_verdict`, automatically converts false-negative QA rejections caused by absent test suites (pytest exit codes 4/5) into `NO_TEST_EVIDENCE` when static checks pass, preventing premature rework and recovery turns on early work orders.
  - **Authoritative Harness QA Verdict Synthesis**:
    - Implemented `_synthesize_authoritative_qa_verdict` in `validators/kernel/daemon/supervisor/execution.py`.
    - Governed verdict files (`.sync/reviews/{wo_id}/qa_verdict.json`) are synthesized authoritatively by the harness:
      - Timestamp is generated from system UTC ISO-8601 (`datetime.now(timezone.utc)`), eliminating LLM hallucinated dates (e.g. 2025-05-22).
      - Subject hash is computed directly from true deliverable SHA-256 hashes on disk.
      - Revision count is governed by the supervisor's authoritative ledger.
  - **Single Deliverable Ownership Across the Workspace**:
    - Added `_find_existing_deliverable_owner` to `validators/kernel/tools.py` (`ToolGateway`) scanning `ACTIVE`, `BLOCKED`, and `COMPLETED` work orders.
    - Updated `delegate_task` so that when the Lead Architect delegates a QA review for an existing deliverable, the supervisor registers a review operation rather than authoring duplicate competing work orders (e.g. WO-011, WO-012, WO-013) that claim the worker's files.
    - Cross-worker deliverable collisions raise `CONTRACT_VALIDATION_ERROR` immediately at authoring time.
  - **Resume and Recovery Self-Healing & Completed Work Order Integrity**:
    - Guarded `cancel_work_order` to strictly forbid cancelling work orders that are already `COMPLETED` or archived on disk.
    - Fixed `manager.py:complete_operation` so internal operation contention cleanups or supervisor turn resets do not inadvertently cancel underlying work orders.
    - Fixed order of operations in `_prepare_run_for_resume` to populate `state.completed_wo_ids` from `COMPLETED/` before calling `unblock_in_flight_work_orders`, preventing completed tasks from being pulled back to `ACTIVE/`.
    - Corrected `unblock_in_flight_work_orders` in `controls.py` to leave already completed work orders in `COMPLETED/`.
    - Fixed `_advance_recovery_decision` in `recovery.py`: when no work orders remain blocked on resume, transitions directly to `INTEGRATION_REVIEW` (or `DISPATCHING`), eliminating the "Recovery decision operation was lost and could not be re-dispatched" failure loop.
  - **Strict `architect_fix` Recovery Gate**:
    - Hardened `_advance_architect_repair` in `validators/kernel/daemon/supervisor/recovery.py`:
      1. **Prerequisite Dependency Verification**: An Architect repair turn cannot mark a work order `COMPLETED` if any of its declared dependencies are `BLOCKED`, `FAILED`, or incomplete.
      2. **Harness Delivery Hash Verification**: Computes SHA-256 hashes of declared deliverables on disk to ensure physical artifacts exist before order closure.
      3. **Static Verifier Gate**: Executes `run_stack_appropriate_verifier` on repaired deliverables; orders failing static checks cannot be closed and are redispatched with concrete diagnostic context.
  - **Full QA Diagnostics Retention & Elimination of `failure_code: UNKNOWN`**:
    - Fixed the "lost-reason" bug in `validators/kernel/daemon/supervisor/core.py` where `_transition` previously cleared `state.error = None` on transitions to `WAITING_FOR_HUMAN`, `ARCHITECT_RECOVERY_DECISION`, and `FINAL_REVIEW`.
    - Implemented `_classify_failure_code` in `validators/kernel/daemon/supervisor/controls.py`, ensuring all worker blockers escalated to recovery receive typed, non-empty canonical failure codes (never `UNKNOWN`).
    - Expanded truncation clips from 200 characters to 4,000 characters in `completion.py` and 2,000 characters in `task_contract.py` so the Architect receives the complete QA report, failure stack traces, and actionable remediation instructions.
  - **Ephemeral Smoke & Test Log Exemption**:
    - Updated `validators/harness/contract_validation.py` to filter out ephemeral test artifacts (`tests/*_smoke_log.*`, `*.tmp`, `*.log`, `_tmp_*`) from the post-execution `max_files_touched` file budget.
  - **Model Specialization Architectural Guidance**:
    - Documented recommendations for role-model specialization: deploying high-reasoning models for Architecture (`claude`) and QA (`gemma`), while isolating dedicated execution models for Worker tasks (`codex`, `gemini`, `local-llm`).

### Fixed
- Fixed unhandled `NameError` for `resolve_playbook_file` in `validators/harness/delivery_integrity.py`.
- Fixed recovery repair indentation and branch structure in `validators/kernel/daemon/supervisor/recovery.py`.
- Fixed `shutil.copytree` workspace staging race condition: replaced raw directory copy in `staging.py` and `execution.py` with `copy_workspace_for_staging`, which excludes `.sync/runtime`, daemon lock/state files, and transient `.tmp` files, and safely handles files unlinked concurrently by background daemon processes.
- **Preserved Agent Boot Snapshots in Staged Workspace**:
  - In `validators/harness/runner/staging.py`, updated `copy_workspace_for_staging` to preserve `.sync/runtime/boot/` snapshots while excluding ephemeral daemon locks and state, allowing `stackmind validate` on staged copies to discover registered agents.
- **Transparent Global Turn Budget Exhaustion**:
  - In `validators/kernel/daemon/protocol.py`, explicitly caught `BudgetExhaustedError` and return JSON-RPC error code `-32002` with actionable guidance (`"Global turn budget exhausted: ... Run :resume to continue."`), eliminating generic `"Internal error"` masks.
  - In `cli/tui/commands.py` and `cli/tui/runtime_panel.py`, added dedicated budget-exhausted warning boxes and status displays indicating that running `:resume` replenishes the turn budget.
- **PyYAML Enum Serialization & Run State Persistence**:
  - In `validators/kernel/daemon/supervisor/control_plane.py`, `models.py`, and `core.py`, converted Enum instances (e.g. `BlockerSubsystem`) to strings in lifecycle events, added recursive YAML sanitization in `RunState.to_dict()`, and registered `yaml.SafeDumper.add_multi_representer(Enum, ...)` to ensure shadow run state files are persisted reliably without swallowed `RepresenterError` exceptions.
- **Integration Review Adoption Scoping**:
  - In `validators/kernel/daemon/supervisor/review.py`, ensured `_adopt_running_integration_operation` ignores planning, authoring, recovery, and worker operations, eliminating false adoption of active turns from other phases.
- **Orphaned Operation Startup Grace Period (`manager.py:begin_operation`)**:
  - Added elapsed grace period check (`STALE_OPERATION_GRACE_SECONDS`, 15.0s) in `begin_operation` before terminating an active operation whose thread is still starting.
  - Prevents newly dispatched operations whose worker threads are in the process of spinning up from being falsely killed as orphaned operations (`"Orphaned operation cleaned up on new turn"`).
- **Dual-Repair Dispatch Prevention (`manager.py:_drive_turn_execution`)**:
  - Guarded work-order gate failure auto-repair in `manager.py`: when an active supervisor run exists (`has_supervisor`), the daemon manager defers repair lifecycle to the supervisor's state machine (`Phase.ARCHITECT_REPAIR`), preventing double-dispatch collisions.
- **Tolerant Work Order & Index Deliverable Type Normalization (`authoring_yaml.py`)**:
  - Added automatic mapping of common LLM aliases to schema-conformant enums in `normalize_work_order_data`:
    - `type`: `QA`, `TEST`, `TESTING`, `VERIFICATION`, `REVIEW` -> `VALIDATION`.
    - `deliverable.type` & `deliverables[].type`: `report`, `documentation`, `audit`, `markdown` -> `doc`; `test`, `tests`, `script` -> `code`.
  - Normalized work order entries inside `INDEX.yaml` during staged validation.
- **Resumption Phase Preservation (`manager.py:resume_run`)**:
  - Restored priority check for historical non-terminal `prev_phase` in `resume_run` before evaluating worker completion fallbacks.
- **`QA_NO_TEST_EVIDENCE` and Documentation Deliverable Gate Support (`review_gate.py`, `execution.py`, `delivery_integrity.py`)**:
  - In `validate_qa_verdict`, implemented `_is_missing_test_evidence_item` to structurally verify that failing test evidence items indicate absent tests (exit code 4/5, no tests found), strictly preventing real functional test failures (`AssertionError`, `traceback`, failed test assertions) from being laundered into provisional passes.
  - Narrowed `required_actions` exemptions in `validate_qa_verdict` so generic words (such as "check") do not launder functional bug remediation.
  - In `delivery_integrity.py:qa_status`, guarded delivery release gates by treating provisional `NO_TEST_EVIDENCE` verdicts as `QA_INCONCLUSIVE` with clear guidance that final delivery requires genuine test execution before release.
  - In `_synthesize_authoritative_qa_verdict`, sanitized test-requesting actions from `required_actions` for documentation-only deliverables (`types <= {"doc", "config"}`) and promoted verdicts to `QA_PASS` when functional acceptance criteria pass.
- **Review Deliverable Exemption for QA Agents (`authoring_readiness.py`)**:
  - Updated `validate_authoring_readiness` to allow review/validation work orders assigned to `gemma` (`type: VALIDATION` or deliverables under `.sync/reviews/` / `.sync/inbox/` / `type: doc`) without requiring an executable code deliverable under `tests/`.
- **Atomic Companion Contract Cleanup in Artifact Archival (`review.py`)**:
  - Updated `_archive_rejected_artifacts` to archive and unlink companion contracts alongside archived work orders, completely preventing orphaned contract files from blocking authoring readiness gates.

## [3.12.0] - 2026-11-04

### Added
- **General Architecture Resilience & Harness Hardening**:
  - **Recovery & Repair Overwrite Governance**:
    - Enhanced `validators/harness/authoring_conflict.py` to recognize recovery repair context from `.sync/decisions/recovery/*.json`, supervisor execution run state, and repair markers.
    - Added automated revision bumping (`revision` and `contract_revision`) and audit trail appending during recovery and repair passes, completely eliminating `Overwrite conflict` deadlocks when the Lead Architect (`claude`) amends active tasks.
  - **Unquoted YAML Scalar Auto-Repair**:
    - Implemented `repair_unquoted_yaml_scalars()` in `validators/harness/authoring_yaml.py` and integrated into `validators/harness/authoring_gate.py`.
    - Automatically folds unquoted scalar strings containing colons (e.g. `description: ... EXTRACT PURE LOGIC: ...`) or indented multi-line continuations into YAML folded block scalars (`>-`), eliminating PyYAML `ScannerError` ("mapping values are not allowed here").
  - **Work Order & Contract Schema Normalization**:
    - Added comprehensive normalization in `normalize_work_order_data()`: sanitizes `amendments` (mapping `author` -> `agent`, `timestamp`/`time` -> `date`, `entry`/`message`/`note` -> `reason`, ensuring required integer `revision` and string `reason`) and `log` (mapping `author` -> `agent`, `timestamp`/`time` -> `date`, `entry`/`message`/`note` -> `action`), stripping unexpected properties to strictly satisfy schema validation (`additionalProperties: false`).
    - Added `budget` sanitization in `normalize_contract_data()` to strip unexpected LLM keys.
  - **Ephemeral Test & Smoke Log Budget Exemption**:
    - Added `_is_ephemeral_test_file()` filtering in `validators/harness/contract_gate.py`: ignores scratch smoke logs, runner logs, and temporary test artifacts (`tests/*_smoke_log.*`, `*_log.txt`, `*.tmp`, `*.log`, `_tmp_*`) during post-execution file budget validation.
    - Buffered `max_files_touched` in `validators/kernel/daemon/authoring.py` to `max(5, len(expected) + 3)` so workers have headroom for test fixtures.
  - **Plan Structure Auto-Repair**:
    - Integrated `repair_plan_structure()` in `validators/kernel/tools.py` (`ToolGateway.write_file`) and `validators/harness/runner/verification.py` to ensure `PLAN.md` always contains checklist milestone items (`- [ ] Milestone 1: ...`), preventing empty writes or checklist omission blocks.

### Fixed
- **Supervisor Advance & Auto-Healing on Resume**:
  - In `validators/kernel/daemon/manager.py`, prevented invalid `EXECUTING` transitions when no operations are active, and added auto-healing for `FAILED` active work orders on resume.
- **Deliverable Collisions & Milestone Binding**:
  - In `validators/harness/authoring_compiler.py`, automatically deconflicted deliverables between QA and developer work orders, binding contract scopes to explicit milestone deliverables.
- **QA Review Scope Bounding**:
  - Bound QA review verification strictly to declared deliverables, preventing QA reviews from flagging unaffected workspace files as unverified.


## [3.11.0] - 2026-11-02

### Added
- **Contract Change Request (CCR) Protocol (Item C.1)**:
  - Formally implemented schema-backed dynamic contract amendment protocol in `schemas/contract-change-request.schema.json`.
  - Added `request_contract_change` and `evaluate_contract_change_request` operations to `validators/kernel/operations.py` and `validators/kernel/tools.py`.
  - Role-gated execution in `validators/kernel/identity.py`: worker agents (`codex`, `gemini`, `gemma`, `local-llm`) can request scope changes with sequential `CCR-xxx` tracking; strictly the Lead Architect (`claude`) can approve or reject amendments.
  - On approval, dynamically updates `.sync/contracts/<wo_id>.yaml`, bumps contract revision, synchronizes runtime contract state, and sends an inbox notification to the requesting agent.
- **Plan Binding & Scope Drift Guard (Item C.2)**:
  - Added `plan_binding_hash` (SHA-256) property to `schemas/work-order.schema.json`.
  - In `validators/harness/authoring_gate.py` and `authoring_semantic.py`, added fail-closed verification: work orders bound to an approved `PLAN.md` must match its content hash.
  - Scope drift guard parses deliverables against `PLAN.md` milestones and rejects unapproved deliverables.
- **Global Concurrency Semaphore & Agent Limits (Item D.3)**:
  - Implemented `AgentConcurrencyLimiter` in `validators/kernel/concurrency.py` with thread-safe acquisition, capacity checks, and cancellation support.
  - Added `max_concurrent_agents` (default 2) to `StackMindSettings` with `STACKMIND_MAX_CONCURRENT_AGENTS` environment override.
  - Integrated cooperative turn queueing with cancellation polling in `SessionManager._run_turn` and slot release in `finally:`.
  - Enforced concurrency cap on parallel dispatches in `LifecycleSupervisor._advance_dispatching` and `_advance_executing`.
- **Distributed Work Order Tracing & Run Cost Ledger (Item C.6)**:
  - Implemented `WorkOrderTracer` in `validators/kernel/tracing.py` recording execution spans for all participating agents (`claude`, `codex`, `gemini`, `gemma`, `local-llm`) into `.sync/traces/{work_order_id}.json`.
  - Token consumption and USD pricing tables with `compute_token_cost()`.
  - Maintained global `.sync/traces/run_cost_ledger.json` tracking total cost, token count, and breakdowns per agent and per work order.
  - Added markdown summary exporter (`export_summary_markdown`) and automatic span recording in `SessionManager.complete_operation`.
- **Fixed Feature Evals Regression Suite (Item C.7)**:
  - Implemented `FixedFeatureEvalRunner` in `validators/harness/evals.py` running canonical past feature scenarios (`ScaffoldFeatureScenario`, `AuthFeatureScenario`, `ContractGovernanceScenario`) to verify determinism, contract enforcement, and tool compliance when prompts, tools, or models change.
- **Crash Recovery & Cancel Cleanup Hardening (Items B.2 & C.4)**:
  - Added commit trailer verification (`StackMind-Work-Order`, `StackMind-Contract-Revision`) to `create_gitops_commit` in `validators/kernel/daemon/supervisor/release.py` to ensure idempotent resume without duplicate commits.
  - Implemented `cleanup_cancelled_operation` in `validators/kernel/work_order_ops.py` to unstage git changes, reset index, and update `INDEX.yaml` on cancel.
- **Cross-Platform Linux Import Integrity (WO-001)**:
  - Safely promoted Windows process creation constant `_CREATE_SUSPENDED` to module scope in `validators/kernel/sandbox.py` to prevent import failures on Linux environments.

## [3.10.10] - 2026-10-30

### Changed
- **Modularized the Lifecycle Supervisor and Agent Runner**: split the runtime's two largest modules into focused packages. Method bodies moved verbatim and each package re-exports the previous module-level surface, so existing imports (`from validators.kernel.daemon.supervisor import Phase`, `from validators.harness.runner import HarnessRunner`) are unchanged.
  - `validators/kernel/daemon/supervisor.py` (7,856 lines) → `validators/kernel/daemon/supervisor/`: `models` (phases, results, exit codes, `RunState`), `core` (`LifecycleSupervisor` composed from phase-focused mixins), `phases`, `execution`, `review`, `recovery`, `gitops`, `controls`, `status`, `release`.
  - `validators/harness/runner.py` (4,134 lines) → `validators/harness/runner/`: `models` (dataclasses, output schema, prompts), `core` (`AgentRunner` composed from turn-focused mixins), `execution`, `completion`, `discovery`, `decisions`, `prompts`, `commands`, `staging`, `verification`, `reconciliation`, `workspace`.
  - Verified with method-by-method AST parity (113/113 supervisor and 36/36 runner methods identical), 1,674 targeted tests, and a full-suite comparison that shows the same 92 pre-existing failures before and after.

## [3.10.9] - 2026-10-29

### Added
- **Autonomous Release Blocker Remediation & Packaging Auto-Synthesis**:
  - In `validators/kernel/daemon/supervisor.py` (`_ensure_release_documentation`), added automated synthesis and reconciliation for `README.md` and `CHANGELOG.md`. Automatically replaces empty or scaffold boilerplate with rich product overviews, architecture deliverables, and getting started guides, and appends `## [0.1.0]` release notes listing verified components.
  - In `LifecycleSupervisor._advance_integration_review`, added automated governance remediation for non-code packaging and runtime retry blockers. If the Lead Architect or gate reports documentation gaps (`CHANGELOG.md`, `README.md`), board inconsistencies (`WO-000` still active), or past retry anomalies (`WORKER_TIMEOUT` retry 1/2) while all core code deliverables pass QA, the supervisor auto-reconciles `WO-000` to `COMPLETED`, synthesizes documentation, waives the non-code blockers, and transitions cleanly to `Phase.PRODUCT_READY`.
  - Genuine code defects and broken endpoints remain strictly preserved in `state.integration_blockers` and route to developer rework.
- **Root Planning Work Order (`WO-000`) Auto-Reconciliation**:
  - Automatically reconciles `WO-000` (and `state.planning_wo_id`) from `ACTIVE/` to `COMPLETED/` on disk upon authoring readiness publication, upon worker execution completion, and defensively at the start of integration review, ensuring the work-order board remains consistent.
- **Integration Review Prompt & System Message Guidance**:
  - Updated integration review prompt directives in `validators/kernel/daemon/supervisor.py` and system messages in `validators/harness/runner.py` (`is_architecture and is_integration_review`) to clarify that release packaging documentation is governed by GitOps and supervisor, `WO-000` completion is automated, and historical worker timeouts that succeeded on retry are internal self-healing runtime events that must not block integration review.
  - In `validators/kernel/daemon/manager.py`, automatically verifies release documentation before generating the official Product Delivery Status report.

## [3.10.8] - 2026-10-28

### Added
- **Resilient Architect Recovery Turn Dispatch**:
  - In `validators/kernel/daemon/supervisor.py` (`_handle_turn_timeout`), automatically cancels and clears timed-out operations from `session["active_operation"]` upon monotonic deadline expiration.
  - In `_architect_turn`, added defensive contention recovery: if `start_turn` raises due to a lingering or timed-out worker operation, clears `session["active_operation"]` and retries dispatch.
  - In `_advance_recovery_decision`, added a clean contention retry before marking a recovery decision lost and halting in `Phase.BLOCKED`.
- **Standard Test Module Allowlist in Dependency Gate**:
  - In `validators/harness/dependency_gate.py` (`STANDARD_TEST_MODULES`), expanded allowed test imports to include `"yaml"`, `"pyyaml"`, `"mock"`, `"httpx"`, `"requests"`, `"responses"`, and `"pytest_mock"`.
  - Ensures QA verification suites authoring tests against Docker compose manifests or HTTP endpoints are not blocked by false-positive undeclared dependency checks, while production code remains strictly verified against project manifests.

## [3.10.7] - 2026-10-28

### Added
- **Host OS Awareness & Cross-Platform Tooling**:
  - Injected Host Operating System (`Windows`, `macOS`, or `Linux`) and primary shell environment (`powershell / cmd.exe` vs `posix / bash`) into compiled task contracts (`TASK CONTRACT JSON`), system prompt directives (`render_worker_system`), and `permission_matrix.py`.
  - Added OS-specific tool guidance informing models that Unix commands (e.g. `ls -la`, `cat`, `touch`) are not native Windows executables and instructing them to use StackMind built-in tools (`list_directory`, `read_file`, `grep`, `write_file`).
  - Added native Windows command emulation in `ToolGateway.run_command`: commands such as `ls`, `ls -la`, `dir`, and `pwd` are handled natively on Windows rather than failing with executable-not-found errors.
  - Added graceful `FileNotFoundError` handling in `ProcessSandbox.run()`: catching missing binary invocations and returning exit code 127 with helpful OS-aware guidance instead of crashing or tripping consecutive tool failure circuit breakers.
- **QA Read Accessibility for Test Authoring**:
  - In `validators/kernel/contract.py` (`ContractEvaluator.authorize`), authorized QA agents (`gemma`, `qa`) for read-only `list_directory` and `glob` across all workspace code and resource folders (`src/`, `server/`, `css/`, etc.).
  - Preserved fail-closed write isolation: QA agents remain strictly blocked from modifying application source files (`write_file`, `apply_patch`, `patch_file`), confining write permissions to `tests/**` and inbox review artifacts.
  - Updated QA worker dispatch instructions in `LifecycleSupervisor` to guide inspecting `server/`, `src/`, `index.html` via `read_file` and `list_directory` to author accurate verification assertions.

## [3.10.6] - 2026-10-28

### Added
- **Pre-Flight Dependency DAG Linter (`AuthoringGate` & `AuthoringReadinessGate`)**:
  - Implemented automated topological sort and DAG validation in `validators/harness/authoring_gate.py` and `validators/harness/authoring_readiness.py`.
  - Added deterministic failure checks for:
    - `INVERTED_GITOPS_DEPENDENCY`: Rejects worker work orders (e.g. Frontend, Backend, QA) that depend on GitOps release tasks (`local-llm`), preventing mutual dependency deadlocks before execution starts.
    - `SELF_DEPENDENCY`: Rejects work orders that list themselves in their dependencies list.
    - `DEPENDENCY_CYCLE`: Detects dependency cycles across active work orders and `INDEX.yaml` using `graphlib.TopologicalSorter`.
    - `DEPENDENCY_MISSING`: Prevents publishing work orders referencing non-existent prerequisites.
  - Added canonical authoring policy rule `dependency.dag` in `validators/harness/authoring_policy.py`.
- **Autonomous IDLE_STALL Escalation to ARCHITECT_RECOVERY_DECISION**:
  - In `validators/kernel/daemon/supervisor.py`, when a run encounters an `IDLE_STALL` during `EXECUTING`, `DISPATCHING`, or `INTEGRATION_REVIEW` due to unmet dependencies or deadlocks, the supervisor now automatically escalates to `Phase.ARCHITECT_RECOVERY_DECISION` with structured dependency diagnostic context (`DEPENDENCY_DEADLOCK`) instead of abruptly surrendering to `WAITING_FOR_HUMAN`.
  - Empowered the Lead Architect to autonomously execute `architect_fix` or `resolve_blocker` on stalled work orders: repairs active work orders on disk, clears blocker records, and directly re-dispatches the worker to execute its implementation task.
- **Active Work Order Remediation in Chat Mode & Lead Architect Directive**:
  - Instructed the Lead Architect in `render_team_status` ([`validators/harness/task_contract.py`](file:///W:/Aatish/Stuff/stackmind-cli/validators/harness/task_contract.py)), `runner.py`, and `permission_matrix.py` to actively inspect and repair work order configurations and dependencies in `.sync/work-orders/ACTIVE/` and `INDEX.yaml` using `write_file` when a run is stalled or blocked, rather than passively directing the user to run `:resume`.

## [3.10.5] - 2026-10-28

### Added
- **Project Grounding & Plan Context Auto-Injection**:
  - Automatically injects `project_plan_overview` from `PLAN.md` and `brand_reference` from `brand-kit.html` into the compiled task contract block (`TASK CONTRACT JSON`), guaranteeing all specialist workers possess foundational project constraints, brand tokens, and architecture from turn 1.
  - Expanded worker contract task `description` truncation threshold from 1,500 to 2,500 characters and increased `acceptance_criteria` capacity from 10 to 15 items.
  - Enhanced worker workflow instructions to explicitly mandate inspecting `PLAN.md` and `brand-kit.html` alongside `index.html` during initial exploratory turns.
- **Pinned Original User Goal in Transcript Compaction**:
  - Pinned the initial user prompt in the TUI transcript compaction summary (`Original user goal: '...'`), ensuring high-level user directives and requirements are never dropped after multiple compaction cycles.

### Fixed
- **Inverted GitOps Dependency Deadlock Guard**:
  - In `_dependencies_met` ([`validators/kernel/daemon/supervisor.py`](file:///W:/Aatish/Stuff/stackmind-cli/validators/kernel/daemon/supervisor.py)), ensured worker work orders cannot be deadlocked by accidental dependencies on `state.gitops_wo_id`. Since GitOps is a terminal milestone release stage that only executes *after* all workers complete, worker execution is never blocked by a GitOps order.
- **Multi-Turn Tool Output Context Retention**:
  - Relaxed premature tool output truncation in `GovernedToolRuntime` (`_compact_messages_for_context`): doubled recent tool retention window (`keep_recent = 4` for cloud providers) and raised retention cap from 600 to 1,200 characters so multi-file inspections aren't wiped out before implementation.
- **Contract Directory Listing & Resource Folder Scoping**:
  - Refined `list_directory` in `validators/kernel/contract.py` to seamlessly authorize standard workspace resource folders (`assets/`, `public/`, `static/`, `docs/`, `templates/`) and allowed rule ancestors while strictly rejecting out-of-scope directories.

## [3.10.4] - 2026-10-28

### Fixed
- **Inverted GitOps Dependency Deadlock Guard**:
  - In `_dependencies_met` ([`validators/kernel/daemon/supervisor.py`](file:///W:/Aatish/Stuff/stackmind-cli/validators/kernel/daemon/supervisor.py)), ensured worker work orders cannot be deadlocked by accidental dependencies on `state.gitops_wo_id`. Since GitOps is a terminal milestone release stage that only executes *after* all workers complete, worker execution is never blocked by a GitOps order.
- **Deliverable-First QA Defect Ownership Resolution**:
  - Prioritized canonical deliverable ownership via `_reworkable_wo_for_path` over raw regex matches (`WO-\d+`) in review filenames or text bodies in `_find_qa_defect_verdicts`.
  - Prevented LLM misattributions (e.g. QA blaming `WO-006` for defects in `index.html` owned by `WO-002`) from locking developers in contracts where modifying the defective file is forbidden.
  - Enhanced deliverable extraction in `_reworkable_wo_for_path` to resolve paths across both single and plural `deliverable`/`deliverables` definitions and companion contract `scope.allow` modules.
- **Supervisor Operation Contention Resilience**:
  - Handled `OperationContentionError` explicitly in `_handle_qa_evidence_gap`, `_worker_dispatch`, `_integration_rework`, and GitOps dispatch in `validators/kernel/daemon/supervisor.py`.
  - Rolled back retry and attempt counts and yielded `AdvanceResult.WAITING_FOR_OPERATION` when a session is busy with an in-flight operation, preventing temporary session concurrency locks from falsely marking work orders as failed or terminating runs into `Phase.FAILED`.
- **QA Rework Bound Alignment**:
  - Aligned worker rework escalation in `_route_qa_defect_to_developers` with `state.max_qa_reworks`.

## [3.10.3] - 2026-10-28

### Fixed
- **Inverted GitOps Dependency Deadlock Guard**:
  - In `_dependencies_met` ([`validators/kernel/daemon/supervisor.py`](file:///W:/Aatish/Stuff/stackmind-cli/validators/kernel/daemon/supervisor.py)), ensured worker work orders cannot be deadlocked by accidental dependencies on `state.gitops_wo_id`. Since GitOps is a terminal milestone release stage that only executes *after* all workers complete, worker execution is never blocked by a GitOps order.
- **Permission Denial Storm & Specialist Read Scoping**:
  - Authorized all project specialists (`gemini`, `codex`, `gemma`, `local-llm`, etc.) to read workspace project files (HTML, CSS, JS, markdown documentation, project assets, configurations, and directory listings) without spurious permission denials.
  - Restricted read denials exclusively to true security boundaries (`.git/**`, `.env*`, `.sync/runtime/**`, `.sync/snapshots/**`, secrets/tokens/keys) and private inter-agent inboxes.
  - Sanitized contract compilation in `authoring_compiler.py` to prevent workspace deliverables (e.g. `index.html`) from being placed into `scope.deny`.
- **Global Turn Budget Depletion Loop Guard**:
  - Fixed turn budget deduction in `validators/kernel/daemon/supervisor.py`: budget is now only decremented after `start_turn` successfully instantiates an operation, preventing contention exceptions from burning through turn budgets in rapid loops.
  - Added single-turn in-flight operation contention guards in `_advance_executing` to prevent concurrent turn dispatch collisions when running in single-operation mode.
- **Daemon Boot Recovery & In-Memory Attestation Resilience**:
  - Fixed workspace root resolution in `manager.py` during boot recovery when daemon storage is nested in test or custom directories.
  - Guarded in-memory run attestation in `supervisor.advance()` so in-memory run states without prior disk checkpoints are registered seamlessly during execution.

## [3.10.2] - 2026-10-28

### Added
- **Work Order Schema `cancellation_reason` Support**:
  - Added `"cancellation_reason"` property to `schemas/work-order.schema.json` to natively support cancellation and supersession audit reasons written by authoring reconciliation.
- **Robust Work Order Shorthand Normalization**:
  - Enhanced `AuthoringGate.normalize_work_order_data` to automatically coerce LLM variations for `test_plan` (strings or lists of strings coerced to canonical `{"sources": [...], "tests": [...]}` mappings), `acceptance_criteria` (single strings to lists), `priority_override` shorthand, and `implementation_estimate` numeric fields.
- **Regression Test Suite Expansion**:
  - Added test coverage in `tests/test_blocked_orchestration_honesty_and_asset_code_gate.py` verifying `cancellation_reason` schema acceptance, compatible status handling in `work-orders/BLOCKED/`, historical contract retention for blocked orders, and authoring revision auto-bumping.

### Fixed
- **Inverted GitOps Dependency Deadlock Guard**:
  - In `_dependencies_met` ([`validators/kernel/daemon/supervisor.py`](file:///W:/Aatish/Stuff/stackmind-cli/validators/kernel/daemon/supervisor.py)), ensured worker work orders cannot be deadlocked by accidental dependencies on `state.gitops_wo_id`. Since GitOps is a terminal milestone release stage that only executes *after* all workers complete, worker execution is never blocked by a GitOps order.
- **Status Protocol Synchronization for Archived/Cancelled Work Orders**:
  - Fixed `INDEX.yaml` synchronization in `validators/harness/runner.py` and `validators/kernel/daemon/supervisor.py` to preserve the work order's actual status (`CANCELLED` or `BLOCKED`) rather than overwriting `status: "BLOCKED"` in `INDEX.yaml`.
  - Updated `cli/validate.py` (`_validate_work_orders_against_index`) to recognize `CANCELLED`, `FAILED`, and `BLOCKED` as compatible non-executable states in the `work-orders/BLOCKED/` directory, preventing false protocol desync errors from blocking staged validation during planning turns.
- **Authoring Readiness Orphan Contract False Positives**:
  - Updated `validate_authoring_readiness` in `validators/harness/authoring_readiness.py` to recognize contracts belonging to work orders in `work-orders/BLOCKED/` and `work-orders/COMPLETED/`, eliminating bogus `ORPHAN_CONTRACT` errors on archived historical tasks.
- **AuthoringGate Overwrite Safeguard Auto-Bumping in All Active Supervisor Phases**:
  - Extended the repair/authoring safeguard in `validators/harness/authoring_gate.py` to cover all active orchestrator phases (`PLANNING`, `AWAITING_APPROVAL`, `AUTHORING`, `AUTHORING_READINESS_GATE`, `ARCHITECT_REPAIR`, `ARCHITECT_RECOVERY_DECISION`, `BLOCKED`), ensuring authorized authors (`claude`, `architecture`, `ceo`) automatically bump revisions with audit amendment records rather than being rejected with `Overwrite conflict` when refining tasks.

## [3.10.1] - 2026-10-28

### Added
- **Architect Situational Awareness & Orchestration State Grounding**:
  - Injected live supervisor run phase, blockers, and error telemetry (`run-*.yaml`) directly into `render_team_status` in `validators/harness/task_contract.py`.
  - Added explicit instructions directing the Lead Architect to provide completely honest, diagnostic responses when the user asks "what happened", "is it working", or for run status, strictly prohibiting hallucinating that "the orchestration is working" or "nothing broke" when the supervisor is in `BLOCKED` or `FAILED` phase.
  - Automatically halted specialist agent display statuses in `render_team_status` when the supervisor orchestration is blocked, preventing false reports of active specialist execution.
- **Robust Authoring Overwrite Safeguard for Active Runs**:
  - Updated `AuthoringGate` in `validators/harness/authoring_gate.py` to recognize active and blocked supervisor run states, allowing authorized authors (`claude`, `architecture`, `ceo`) to repair active work orders and contracts without triggering `Overwrite conflict` rejections.
  - Automatically bumps `revision` and `contract_revision` with audit amendment records during repair turns.
- **Automated Regression Suite for Orchestration Honesty & Readiness**:
  - Added `tests/test_blocked_orchestration_honesty_and_asset_code_gate.py` verifying asset exclusion, truthful status reporting, and repair turn gating.

### Fixed
- **Inverted GitOps Dependency Deadlock Guard**:
  - In `_dependencies_met` ([`validators/kernel/daemon/supervisor.py`](file:///W:/Aatish/Stuff/stackmind-cli/validators/kernel/daemon/supervisor.py)), ensured worker work orders cannot be deadlocked by accidental dependencies on `state.gitops_wo_id`. Since GitOps is a terminal milestone release stage that only executes *after* all workers complete, worker execution is never blocked by a GitOps order.
- **`CANCELLED` Work Order Status Validation in `ACTIVE` & `BLOCKED`**:
  - Updated `WORK_ORDER_ALLOWED_STATUSES` and `_normalize_work_order_status` in `cli/validate.py` to allow `"CANCELLED"` (and `"CANCELED"`) work orders in `ACTIVE/` and `BLOCKED/` directories.
  - Eliminated staged validation rejection errors that previously crashed Architect repair turns.
- **Milestone Component Deliverable Deduplication**:
  - Fixed Pass 2 of `reconcile_active_work_orders_with_plan` in `validators/kernel/daemon/authoring.py`: Only deduplicates work orders sharing the exact same deliverable path or identical title within a milestone, preserving distinct component tasks (`package.json`, `index.html`, `styles.css`, `main.js`, `tokens.css`).
  - Added automatic reactivation of approved tasks in `PLAN.md` that were previously marked cancelled by deduplication bugs.
- **Asset and Directory Classification in Companion Test Gate**:
  - Updated `_is_code_deliverable` in `validators/harness/authoring_readiness.py`: Assets (`.png`, `.svg`, `.ico`), styles (`.css`), directories (paths ending in `/` or extensionless), and documents are explicitly excluded from code deliverable companion test requirements, eliminating false `TEST_COVERAGE_UNPLANNED` readiness failures on image/asset work orders.
- **Automated QA Deliverable Normalization**:
  - Guaranteed in `validators/kernel/daemon/authoring.py` that QA work orders delivering documentation (`.md` or `type: doc`) are automatically normalized to executable test suites (`tests/test_qa_verification.py` or `tests/verify_landing.py`), satisfying D024 gate requirements.
- **Contract Synthesis & Scope Authorization**:
  - Pass 3c in `authoring.py` automatically synthesizes missing contracts and ensures existing contracts allow the deliverable path and test suites.
- **TUI Cancelled Work Order Status Rendering**:
  - Fixed `cli/tui/state.py` so cancelled work orders with cancellation reasons are not mistakenly flipped to `BLOCKED` with exclamation mark `!`, rendering cleanly as `⊘` (cancelled).
  - Enhanced `CURRENT OPERATION: Blocked` panel in `cli/tui/runtime_panel.py` with `Run :resume to retry` guidance.

### Added
- **Autonomous Multi-Agent Lifecycle & Supervisor Driver Integration**:
  - Automatically attaches and spins up a background supervisor driver (`_drive_run`) upon operator plan approval in chat, seamlessly transitioning from plan proposal directly into autonomous multi-agent execution (`PLANNING → AUTHORING → DISPATCHING → EXECUTING`) without manual intervention.
  - Implemented authoring task synthesizer fallback in `validators/harness/runner.py` for headless authoring turns when `work_order_id` (e.g. `WO-000`) is not pre-materialized on disk.
  - Guarded non-report operation tracking with on-disk existence checks, preventing crashes on newly synthesized work orders.
- **Authoring Readiness Compiler Companion Test Auto-Injection**:
  - Automatic companion test planning injection in `validators/harness/authoring_compiler.py`: When a project has zero planned test artifacts (e.g. single-milestone builds or frontend landing sites), the compiler automatically injects deterministic companion test planning (`tests/test_{stem}.py`) into `test_plan` for uncovered code deliverables.
  - Automatically updates `implementation_estimate.expected_files` and contract `scope.allow` to include `tests/**`, eliminating `TEST_COVERAGE_UNPLANNED` readiness failures on frontend deliverables like `index.html`.
  - Enabled active work order compilation for work orders currently in `BLOCKED` status undergoing repair.
- **AuthoringGate Smart Overwrite Safeguard & Auto-Bumping**:
  - Resolved overwrite-conflict catch-22 in `validators/harness/authoring_gate.py`: Authorized authors (`claude`, `architecture`, `ceo`) can now repair active work orders and contracts in repair or blocked mode without triggering `Overwrite conflict`.
  - Automatically increments revisions (`revision = existing_rev + 1`, `contract_revision = existing_rev + 1`) and appends audit amendment records if the model does not supply a higher revision number during repair.
- **Governed Architect Repair Guidance & Schema Templates**:
  - In `validators/kernel/daemon/supervisor.py`, `_enter_architect_repair` now monotonically increments `state.authoring_revision += 1` on each repair attempt.
  - Injected explicit, copy-pasteable schema templates for `test_plan`, `implementation_estimate`, and contract `budget` into `_authoring_repair_prompt`, eliminating guesswork and schema violations during repair turns.
- **Child Work Order Collision Preservation & Plan Reconciliation**:
  - Fixed renumbering bug in `validators/kernel/daemon/authoring.py`: Preserved `proposed_wos = renumbered_wos` during child work order synthesis, preventing ID collisions and duplicate work order sets (`WO-001..WO-004` alongside `WO-005..WO-008`).
  - Added plan reconciliation to `SessionManager.approve_plan` in `validators/kernel/daemon/manager.py` to automatically cancel and clean up orphaned active work orders when a new plan is approved.
- **TUI State Optimistic Worker Desync Fix**:
  - Fixed worker status rendering in `cli/tui/state.py`: Worker agent statuses (`Backend`, `Frontend`, `QA`, `GitOps`) now remain `WAITING` until operations actually start, eliminating misleading optimistic `implementing` status before dispatch.
- **TUI Mouse Access, Scrollbar Navigation & Native Clipboard Integration**:
  - Native zero-dependency cross-platform clipboard utility (`cli/tui/clipboard.py`) leveraging Win32 `ctypes` (`OpenClipboard`, `GetClipboardData`, `SetClipboardData`), macOS `pbcopy`/`pbpaste`, and Linux `wl-clipboard`/`xclip`/`xsel`.
  - Full keyboard clipboard paste support via `Ctrl+V` (`\x16` or VK `0x56`) and `Shift+Insert` in `RawLineEditor`.
  - Right-click mouse paste: right-clicking anywhere in the input line or terminal viewport immediately pastes OS clipboard text into the active composer.
  - Interactive mouse scrollbar navigation: clicking on the conversation viewport's scrollbar track jumps or smoothly pages up/down, keeping multiline conversations easily navigable without leaving the mouse.
  - Multi-line clipboard paste: preserves CRLF / LF line endings cleanly into composer buffer.
  - System clipboard commands (`:copy`, `:yank`, `:clipboard`, `:copy all`): copies latest assistant response or full conversation transcript to the OS clipboard with character confirmation.
- **Multi-Modal Document, Image & Archive Ingestion Engine (Pillar 4)**:
  - New `validators/ingest` subsystem (`models.py`, `parsers.py`, `store.py`) enabling attachment ingestion and prompt grounding across documents, images, and archives.
  - Zero-dependency document extraction: parses Word `.docx` documents (paragraphs, headings, Markdown tables via stdlib `xml.etree.ElementTree` and `zipfile`), PDFs (stream object text extraction), CSVs (Markdown tables), and multi-encoding plain text / Markdown.
  - Image asset inspection: extracts width, height, aspect ratio, color mode, and SHA-256 for `.png`, `.jpg`, `.jpeg`, `.webp`, `.svg`, and produces structured grounding metadata.
  - Secure archive extraction: decompresses `.zip`, `.tar.gz`, `.tgz` with strict Zip Slip path traversal protection (rejecting `..` and escaped target paths) and maximum uncompressed byte bounds.
  - Workspace attachment persistence: manages raw immutable files under `.sync/attachments/raw/`, extracted markdown under `.sync/attachments/extracted/`, and registry index in `manifest.json`.
  - Context grounding injection: automatically injects verified user attachments into KnowledgeAPI `assemble_context` for both Architecture (`WO-000`) planning and Worker execution.
  - TUI commands: `:attach <path>` / `:upload <path>` (ingest and index), `:attachments` / `:files` (list tracked assets), and `:attachment <id>` (view details/preview).
  - CLI commands: `stackmind attach <path> [--workspace PATH] [--tag TAG]` and `stackmind attachments`.
  - Full test coverage with 7 automated unit tests in `tests/test_ingest_attachments.py`.

### Fixed
- **Inverted GitOps Dependency Deadlock Guard**:
  - In `_dependencies_met` ([`validators/kernel/daemon/supervisor.py`](file:///W:/Aatish/Stuff/stackmind-cli/validators/kernel/daemon/supervisor.py)), ensured worker work orders cannot be deadlocked by accidental dependencies on `state.gitops_wo_id`. Since GitOps is a terminal milestone release stage that only executes *after* all workers complete, worker execution is never blocked by a GitOps order.
- **Win32 `Ctrl+O` Thinking Toggle and Control Key Parsing**:
  - Resolved an issue in `cli/tui/keyboard.py` where Windows console / Windows Terminal sends `UnicodeChar == '\x00'` when `Ctrl` is held, causing `Win32ConsoleReader.parse_input_record` to drop `Ctrl+O` (`vk=0x4F`), `Ctrl+K` (`vk=0x4B`), and `Ctrl+L` (`vk=0x4C`).
  - Added dedicated `is_ctrl` virtual key code resolution for `Ctrl+O`, `Ctrl+K`, `Ctrl+L`, `Ctrl+C`, `Ctrl+D`, and `Ctrl+V`.
- **Smooth Mouse Scrollbar Dragging**:
  - Updated terminal mouse reporting sequences to enable SGR Mode 1002 (`\x1b[?1000h\x1b[?1002h\x1b[?1006h`), enabling continuous button-motion tracking during mouse drags.
  - Added support for button code `32` (left drag) in `_handle_mouse_click`, mapping the thumb's proportional position directly across the scrollbar travel height to smoothly drag the conversation viewport.
- **Native Mouse Text Selection & Clipboard Copy**:
  - Direct native click-and-drag text selection is enabled by default without requiring `Shift`, leaving terminal mouse management to the native console / terminal emulator.
  - Removed `:mouse` command and removed the temporary "Hold Shift+Drag to select & copy text (or run :copy)" tooltip hint for an uncluttered terminal experience.
  - Retained `:copy` (for latest assistant response) and `:copy all` (for full conversation transcript) for instant zero-dependency OS clipboard copying.
  - Updated `:help` menu and shortcuts documentation to cleanly reflect `Ctrl+O`, `Ctrl+C`, `Ctrl+V`, and `:copy [all]`.
- **Provider vs. Role Single-Responsibility Separation & Mismatch Fix**:
  - Enforced strict separation of concerns between `:provider` and `:roles`:
    - **`:provider`** (with alias `:providers`) is the ONLY surface for configuring provider definitions (endpoints, base URLs, API keys, status enabled/disabled, default models, and connection health checks). Purged duplicate role menus and role prompts from the provider configuration surface.
    - **`:roles`** (with alias `:role`) is the ONLY surface for assigning providers and models to agent roles (`Architecture`, `Backend`, `Frontend`, `Q/A`, `GitOps`).
    - Unified `:models` into `:provider` and removed duplicate `:models` command from autocompletion and help.
    - Updated `:rebind` deprecation notices to cleanly distinguish `:roles` for role assignments from `:provider` for provider definitions.
  - Fixed role persistence and daemon synchronization:
    - Resolved an issue where pressing `[Esc]` in `:roles` exited without persisting role changes to `settings.json` or syncing with the daemon.
    - Added immediate auto-persistence to disk and real-time daemon synchronization (`client.settings_update`) whenever role providers or models are cycled, updating both the `AGENTS` sidebar and runtime state in real-time.
    - Updated `SessionManager._default_runner` in `validators/kernel/daemon/manager.py` to prioritize workspace role assignments from `settings.json` over in-memory defaults, eliminating provider/role mismatches where turns were routed to stale providers.
- **Provider View Navigation Cleanup**:
  - Removed confusing `◄ Return to StackMind Settings (:config)` row from the `:provider` view in `cli/tui/settings_panel.py`.
  - `:provider` now cleanly presents only provider definitions and the direct `Save Settings to Disk & Apply to Runtime` action, while `[Esc]` cleanly exits and saves (or returns to `:config` if the user originally navigated from `:config`).

### Deprecated
- **TUI `:rebind` Colon Command**:
  - The `:rebind <role> <backend> [model]` colon command is formally deprecated and scheduled for removal in a future major release.
  - Interactive role binding is now fully consolidated under `:roles` (for visual role assignment across providers and models) and `:provider` (for endpoint and credential management).
  - Executing `:rebind` now surfaces structured `[DEPRECATED]` notices and redirection guidance, helping users avoid positional syntax errors and active-turn rebinding lock conflicts.

## [3.9.0] - 2026-10-17

### Added
- **Multi-Engine Image Search & Media Asset Extraction**:
  - `IMAGE_SEARCH = "image_search"` registered in `OperationType` and permitted across `claude`, `codex`, and `gemini` agent roles in `validators/kernel/identity.py`.
  - DuckDuckGo Images API integration (`search_duckduckgo_images`) with automated session `vqd` token acquisition and query parsing.
  - Wikimedia Commons image search (`search_wikimedia_images`) querying Wikimedia Action APIs for public domain and Creative Commons media assets with author and license attribution metadata.
  - SerpAPI Google Images mode (`engine="google_images"`, `tbm="isch"`) in `search_serpapi`.
  - Integrated `perform_image_search` and `perform_web_search(media_type="images")` routing queries to DuckDuckGo, Wikimedia, or SerpAPI based on provider configuration.
  - HTML media asset extraction in `perform_web_fetch` (`_HTMLToTextExtractor`): parses `<img>` tags (`src`, `srcset`, `alt`, `title`), resolves relative paths to absolute URLs using page `base_url`, and synthesizes a dedicated `## Discovered Images & Media Assets:` reference block.
  - `ToolGateway.image_search` and `ToolGateway.web_fetch(extract_images=True)` exposed with tool call routing in `ProviderGateway`.
- **Deliverable Quality Assurance & Media Integrity Gate**:
  - HTML media asset integrity verification in `DeliverableVerifier` (`_check_html_media_assets`).
  - Strict detection of broken media syntax: flags empty or missing `src`, placeholder strings, search and gallery landing pages incorrectly used as raw image URLs (e.g. Unsplash photo search URLs), and missing local relative assets.
  - Non-blocking remote image reachability probe (HTTP HEAD requests) detecting 404s, 403s, and non-image HTML responses.
  - Integrated deliverable verification directly into `ToolGateway.verify_deliverable` to ensure agent-produced deliverables conform to QA integrity standards before finalization.
  - Comprehensive unit test coverage across web search, image extraction, and deliverable QA gates (`test_tools_web_research.py`, `test_deliverable_verifier.py`, `test_tools_qa_verification.py`).

## [3.8.0] - 2026-10-13

### Added
- **Tolerant Contract Shorthand Normalization & Autonomous Recovery Resilience**:
  - `schemas/contract.schema.json` relaxed to accept float/number versions (`schema_version`, `contract_revision`), string rule lists for `scope.allow` and `scope.deny`, and write target arrays for `scope.write`.
  - `AuthoringGate.normalize_contract_data` automatically coerces LLM shorthand into canonical schema dicts (`[{"module": ...}]`, `"read-write"`) and attaches `normalized_content` to `AuthoringGateDecision`.
  - `ToolGateway.write_file` and `apply_patch` write canonicalized YAML to disk, guaranteeing consistent structured format for all subsequent validation gates and runner turns.
  - Transparent bundled schema fallback in `ToolGateway.read_file` when reading `schemas/**` or `.sync/schemas/**` without a local workspace copy.
  - Schema mirroring in `cli/init.py#ensure_workspace_protocol_scaffolding` to ensure bundled schemas exist in `<workspace>/schemas/`.
  - Actionable error feedback in provider gateway for authoring validation failures, eliminating false "out of scope" warnings.
  - Multi-layer tolerance in `ContractNormalizer.normalize` and `AgentContract.is_node_in_scope` for list `write` modes and string-shaped rules.
  - Explicit schema structure guidance in `LifecycleSupervisor._recovery_repair_prompt`.
- **Procedural Skills & Execution Profiles System**:
  - Multi-tier execution profiles (`lite`, `medium`, `full`, `ultra`) tuning skill injection budgets and tool latency.
  - Automated skill consumer, store, and selector for dynamic runtime procedural knowledge injection.
  - Architectural skill selection and runbook audit tools.
- **Central Home & Projects Workspace Management**:
  - Multi-project registry management in `~/.stackmindcli/` via `cli/projects.py` and `validators/kernel/home.py`.
- **GitOps & Security Scan Autonomous Recovery**:
  - Authorized `run_security_scan` across root workspace directories without false contract denials.
  - Bounded GitOps recovery retries with structured feedback in `_advance_gitops`.
  - Allowlisted standard container credentials (`postgres`, `localhost`, `root`) in security credential leak detector.
- **TUI Visual Fidelity & Streaming Robustness**:
  - `:skills` and `:skill` commands for exploring registered procedural skills.
  - Robust healing of invalid JSON escapes and unwrap decision blocks to markdown in stream turns.
  - Dropdown line clearing on shrunk command matches and stream termination on autonomous delivery completion.
- **Live Autonomous Lifecycle & Integration Review Hardening**:
  - Dedicated read-only integration review contract (`WO-005`) binding Claude's review turn strictly to declared deliverables and tests without write permissions.
  - Integration review harness schema validation with structured JSON failure feedback and bounded retries.
  - Supervisor auto-recovery on daemon restart supporting both `Phase.BLOCKED` and `Phase.FAILED` runs with pre-failure phase restoration.
  - GitOps turn retry mechanism in `_advance_gitops` to absorb transient network hiccups before transitioning to `Phase.FAILED`.
  - TUI `:resume` unblocking integration calling `run_resume` to re-drive supervisor runs.
  - Section 7 in `STACKMIND-CLI.md` documenting verified tools and lifecycle test results.

## [3.7.0] - 2026-09-29

### Added
- **Lifecycle Supervisor & Deterministic Multi-Agent Orchestration**:
  - Deterministic state machine (`INIT` → `PLANNING` → `AWAITING_APPROVAL` → `AUTHORING` → `DISPATCHING` → `EXECUTING` → `INTEGRATION_REVIEW` → `PRODUCT_READY` → `GITOPS` → `COMPLETE`).
  - S1 TUI adapter and daemon integration: `:goal` dispatches supervised runs, `:status` renders active run phase, and `:approve`/`:reject` route through supervisor plan resolution.
  - S2 Human approval gate: halts execution in `AWAITING_APPROVAL`, resuming on operator approval or re-planning on rejection with operator feedback.
  - S3 Real deliverable disk verification: checks declared deliverable on disk before marking work orders completed.
  - S4 Blocked turn escalation: transitions to `Phase.BLOCKED` on unrecoverable gate failures without infinite retry loops.
  - S5 Multi-session run isolation: complete separation of run states and daemon storage per session.
  - S6 Real SessionManager concurrent worker dispatch: introduces supervisor batch operations (`parent_operation_id`) allowing sibling worker operations (`WO-002`, `WO-003`) to run concurrently in daemon operation tracking.
  - S7 Governed QA retry loop: automatic retry with structured error feedback up to `max_retries` before transitioning to `Phase.FAILED`.
  - S8 Crash recovery and resumability: recovers in-flight operations upon daemon restart without duplicate turn dispatch.
- **Driver Reliability Hardening**:
  - Dedicated `OperationContentionError` for mutual exclusion collisions in `SessionManager.begin_operation`.
  - Double-bounded contention handling: bounded consecutive contention attempts (`max_contention_retries=50`) and continuous operation timeout (`max_wait_seconds=300`) escalating cleanly to `Phase.BLOCKED`.
- **Narrowed Architecture Default Contract**:
  - Narrowed Claude default contract to minimal legitimate authoring boundary: `PLAN.md`, `.sync/work-orders/**`, `.sync/contracts/**`, and assigned inboxes (`local-llm`, `claude`), with explicit denial of `src/**`, `tests/**`, runtime state, and other agents' inboxes.
- **GitOps Release Provenance Trailers**:
  - Standardized commit message trailers for release commits (`Work-Order`, `Released-By`, `Approved-By`, `Architect`, `Target-Work-Orders`).
- **Import / Dependency Satisfiability Gate**:
  - Fail-closed import satisfiability verification examining agent deliverables using Python AST.
  - Manifest parsing (`pyproject.toml`, `requirements*.txt`) with import-to-distribution name mappings.
  - Detection and explicit diagnostics for undeclared external third-party imports without environment mutation.
- **Phase B: Governed Tool & Context Hardening**:
  - Cumulative and per-turn tool-call limit enforcement with deterministic termination.
  - No-progress and pathological loop detection (identical repetition, ping-pong cycles, signature tracking).
  - Bounded context output truncation and structured recovery warnings before failure limits.
  - Single-turn tool-less graceful finalization upon loop guard trip preserving valid deliverable salvage.
- **No-Op Deliverable Completion Prevention Gate**:
  - Hardened `outcome_verified` verification dimension to require observable deliverable addition or modification in the staged diff.
  - Disentangled harness-owned bookkeeping writes from task staged diffs, preventing vacuous completion without deliverable writeback.
  - Enriched diagnostic blockers when declared deliverables are missing from the turn's staged diff.

## [3.6.0] - 2026-09-28

### Added
- **Governed Multi-Agent Runtime & Tool Loop (WO-026, Phases A & B)**:
  - Connected `AgentRunner` to `ProviderGateway` and `OllamaAdapter` for model tool loop execution (`read_file`, `write_file`).
  - Pre-turn `ScratchWorkspace` instantiation and `ToolGateway` with fail-closed contract boundary checks and path traversal containment.
  - In-memory turn tool loop with budget exhaustion tracking and robust tool call argument parsing and repair.
- **Autonomous Architecture Planning & Turn 1 Synthesizer (Phase C)**:
  - Integrated `:goal` and user request synthesis in `AgentRunner.discover_next_task` for Architecture role (`claude`).
  - Implemented `synthesize_bootstrap_planning` generating structured, actionable `PLAN.md` documents grounded in repository knowledge graph context.
  - Added structural schema validation ensuring required sections (`Objectives`, `Milestones`, `Implementation Scope`, `Risk Analysis`) exist before plan approval.
- **Governed Work Order & Contract Authoring (Phase D)**:
  - Implemented Turn 2 architecture authoring gate enabling `claude` to autonomously author `.sync/work-orders/ACTIVE/<WO-ID>.yaml` and `.sync/contracts/<WO-ID>.yaml`.
  - Added overwrite conflict detection preventing uncoordinated overwrites of existing active work orders and contracts.
  - Implemented advisory file locking (`AcquireAdvisoryLock`) during authoring to enforce concurrency control.
  - Automated asynchronous inbox dispatch notice generation for assigned worker agents.
- **D024 Mandatory QA Gate & Pre-Flight Hardening (Phase E)**:
  - Enforced programmatic gating in `D024Gate` requiring verified approval verdicts before closing work orders.
  - Added companion test file presence verification for code deliverables (`deliverable.type == "code"`).
  - Integrated AST-based hardcoded credential comparison detection (`_InsecureAuthASTVisitor`) in `validators/kernel/security.py` detecting sensitive equality comparisons (`password == "admin"`, dict credential stores) with false-positive suppression for test files.

## [3.5.2] - 2026-09-26

### Added
- **Unified Daemon Discovery & TUI Auto-Attachment (WO-024)**:
  - Automatic daemon discovery in `stackmind tui` (probes port 8765, attaches if running, auto-starts with fallback).
  - Clean detachment on TUI exit (does not terminate pre-existing external daemons).
  - `stackmind daemon status` command reporting online status, PID, port, and active session count.
  - Enhanced `stackmind daemon start` and `stop` with reliable PID tracking and process termination.

## [3.5.1] - 2026-09-26

### Fixed
- **Inverted GitOps Dependency Deadlock Guard**:
  - In `_dependencies_met` ([`validators/kernel/daemon/supervisor.py`](file:///W:/Aatish/Stuff/stackmind-cli/validators/kernel/daemon/supervisor.py)), ensured worker work orders cannot be deadlocked by accidental dependencies on `state.gitops_wo_id`. Since GitOps is a terminal milestone release stage that only executes *after* all workers complete, worker execution is never blocked by a GitOps order.
- **Full-stretched TUI Layout Restoration (WO-022)**:
  - Eliminated centered conversation deck side gutters on wide screens, restoring full-stretched 2-column layout.
  - Normalized composer input positioning to column 0 with proper cursor repositioning.
  - Closed box borders and maintained chrome integrity across all resolution breakpoints.

## [3.5.0] - 2026-09-26

### Added
- **5-Tier Responsive TUI Layout Engine (WO-019)**:
  - Constraint-based responsive architecture with 5 breakpoints: Very Narrow (<80 cols), Narrow (80-99), Normal (100-139), Wide (140-179), Very Wide (>=180).
  - Single-column full-width modes with compact runtime badges (Very Narrow/Narrow).
  - Proportional 2-column layout with adaptive conversation/runtime panel widths (Normal/Wide).
  - Centered conversation deck with balanced gutters and max-width constraint (Very Wide).
  - Adaptive text handling: middle-truncation for paths (`format_responsive_path`), word-aware soft truncation for titles and status messages.

### Changed
- **Layout Computation (`cli/tui/layout.py`)**:
  - Replaced single binary `NARROW_THRESHOLD=100` with 5-tier `ColumnLayout` tier system.
  - Dynamic `render_full_screen_workspace` adapting composer, status bar, and panel rendering per tier.
- **Testing Coverage**:
  - Comprehensive regression tests for exact row/column bounds across 5 resolutions (70x20, 90x25, 120x30, 160x40, 200x50).
  - Dynamic resize transition tests (120→90, 90→160) verifying no geometry drift or border clipping.

## [3.4.0] - 2026-09-23

### Added
- **Native Win32 Console Input Reader (Windows)**:
  - Low-level console input reader (`Win32ConsoleReader`) utilizing `kernel32.dll` (`ReadConsoleInputW`, `GetNumberOfConsoleInputEvents`) to bypass `msvcrt` limitations.
  - Recombination of UTF-16 surrogate pairs (`0xD800`–`0xDFFF`) into complete Unicode code points.
  - Multi-record VT escape sequence assembly buffer (`_read_escape_sequence`) for parsing escape sequences generated under `ENABLE_VIRTUAL_TERMINAL_INPUT`.
- **SGR Extended Mouse Scrolling**:
  - Full support for SGR mouse reporting mode 1006 (`\x1b[<64;...M` / `\x1b[<65;...M`) mapped to `<WHEEL_UP>` and `<WHEEL_DOWN>` across Windows and POSIX.
  - Conversation viewport vertical scrolling (`scroll_up`, `scroll_down`, Page Up, Page Down) in alternate screen buffer mode.
  - Non-wheel mouse clicks (`<MOUSE_0_...M>`) filtered to prevent composer buffer corruption.
- **Escape Sequence Navigation**:
  - Direct assembly and decoding of Page Up (`\x1b[5~`), Page Down (`\x1b[6~`), Up Arrow (`\x1b[A`), and Down Arrow (`\x1b[B`) VT sequences.

### Changed
- **Default Windows Console Input Routing**:
  - Promoted `_read_raw_key_windows_v2` (`Win32ConsoleReader`) to the default input reader on Windows platforms.
  - Preserved legacy `msvcrt.getwch()` reading path as an explicit fallback via `STACKMIND_LEGACY_INPUT=1`.

### Fixed
- **Inverted GitOps Dependency Deadlock Guard**:
  - In `_dependencies_met` ([`validators/kernel/daemon/supervisor.py`](file:///W:/Aatish/Stuff/stackmind-cli/validators/kernel/daemon/supervisor.py)), ensured worker work orders cannot be deadlocked by accidental dependencies on `state.gitops_wo_id`. Since GitOps is a terminal milestone release stage that only executes *after* all workers complete, worker execution is never blocked by a GitOps order.
- **Windows Terminal Mouse Wheel Collapse**:
  - Resolved issue where mouse wheel events collapsed into Up/Down Arrow scan codes (`0xE0 0x48` / `0x50` via `msvcrt.getwch()`), causing stray navigation jumps.
- **Composer Escape Character Leakage**:
  - Fixed stray ANSI escape sequence characters (`[A`, `[B`) leaking into the composer prompt buffer by buffering multi-part escape sequences and retaining mouse reporting throughout the TUI lifecycle.

## [3.3.0] - 2026-09-22

### Added
- **Ollama Error Transparency (WO-007)**:
  - In-stream NDJSON error chunk detection for runtime issues such as Out of Memory (OOM) / VRAM exhaustion during token streaming.
  - HTTP error body extraction and propagation for backend and network failures.
  - Connection failure and timeout banners with actionable diagnostic messaging.
  - Dedicated error alert box rendered directly in conversation chat history.

### Changed
- **TUI Stream & Status Bar Layout (WO-007)**:
  - Relocated Status Bar from the top header to the bottom of the screen.
  - In-viewport streaming lifecycle: composer is cleared and hidden immediately upon prompt submission, allowing streaming tokens to appear directly inside the conversation viewport without visual jumping.
  - Suppressed generic "Turn operation completed." message on failed or cancelled operations.

### Improved
- **Composer Layout Symmetry (WO-008)**:
  - Aligned composer text area width precisely with the conversation viewport, terminating neatly at the vertical divider of the runtime panel.
- **Status Bar Layout Symmetry (WO-009)**:
  - Aligned bottom status bar width with the conversation viewport and composer box, establishing seamless visual symmetry across left and right panels.
- **Panel-Aware Rate-Limited Streaming (WO-011)**:
  - Replaced raw stdout token streaming with rate-limited (100ms / 8–10 Hz) full-frame redraws in the conversation viewport.
  - Constrained in-progress streaming output to conversation column width, avoiding panel spillover.
  - Eliminated status tick and streamed text racing corruption by suppressing ticks during active streaming and routing them through redraw.
- **Busy-State Composer During Active Generation (WO-013)**:
  - Rendered rounded composer container visible throughout token generation with inactive border styling (`#475569`) and busy placeholder (`Generating response... (Ctrl+C to cancel)`).
  - Restores active composer (`Type a message...`, highlighted blue border, active cursor) seamlessly once turn finishes.

### Fixed
- **Inverted GitOps Dependency Deadlock Guard**:
  - In `_dependencies_met` ([`validators/kernel/daemon/supervisor.py`](file:///W:/Aatish/Stuff/stackmind-cli/validators/kernel/daemon/supervisor.py)), ensured worker work orders cannot be deadlocked by accidental dependencies on `state.gitops_wo_id`. Since GitOps is a terminal milestone release stage that only executes *after* all workers complete, worker execution is never blocked by a GitOps order.
- **ANSI Escape Styling in Workspace Layout (WO-012)**:
  - Preserved full ANSI styling (user message backgrounds, assistant model badges, markdown syntax highlighting) across the entire conversation viewport by enabling truecolor capture console in `render_workspace_layout_str`.
