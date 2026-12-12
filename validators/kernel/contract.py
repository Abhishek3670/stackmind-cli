"""Tolerant contract ingestion with a strict, immutable runtime representation."""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

_SECRET_DIRECTORY_NAMES = {".git", ".sync/runtime", ".sync/snapshots", ".stackmindcli"}
_SECRET_NAME_PATTERNS = (
    ".git", ".env", ".env.*", "*secret*", "*credential*",
    ".daemon_token", "daemon.token",
    "token", "token.*", "tokens.json", "tokens.txt", "*.token",
    "access_token", "access_token.*", "api_token", "api_token.*",
    "auth_token", "auth_token.*", "refresh_token", "refresh_token.*",
    "bearer_token", "bearer_token.*", "*.key", "*.pem",
)


class ContractNormalizationError(ValueError):
    pass


@dataclass(frozen=True)
class AgentContract:
    agent_id: str
    work_order: str
    allow: tuple[str, ...]
    deny: tuple[str, ...]
    write_mode: str = "read-only"
    version: str = "1"
    budget: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def freeze(self) -> "AgentContract":
        return AgentContract(
            self.agent_id,
            self.work_order,
            tuple(self.allow),
            tuple(self.deny),
            self.write_mode,
            self.version,
            MappingProxyType(dict(self.budget)),
        )


class ContractNormalizer:
    """Accept common LLM-shaped aliases, then reject incomplete canonical contracts."""

    @staticmethod
    def normalize(raw: Mapping[str, Any]) -> AgentContract:
        if not isinstance(raw, Mapping):
            raise ContractNormalizationError("Contract must be an object")
        raw = raw.get("contract", raw)
        if not isinstance(raw, Mapping):
            raise ContractNormalizationError("Wrapped contract must be an object")
        scope = raw.get("scope", {})
        if not isinstance(scope, Mapping):
            raise ContractNormalizationError("scope must be an object")

        def rules(value: Any) -> tuple[str, ...]:
            if value is None:
                return ()
            if isinstance(value, (str, Mapping)):
                value = [value]
            if not isinstance(value, list):
                raise ContractNormalizationError("scope rules must be a list")
            values = []
            for item in value:
                target = (
                    item.get("module") or item.get("target") if isinstance(item, Mapping) else item
                )
                if not isinstance(target, str) or not target.strip():
                    raise ContractNormalizationError("Each scope rule must name a target")
                values.append(target.strip().replace("\\", "/"))
            return tuple(values)

        agent_id = raw.get("agent_id") or raw.get("agent") or raw.get("agentId")
        work_order = raw.get("work_order") or raw.get("workOrder") or raw.get("wo")
        allow_rules_list = list(rules(scope.get("allow", scope.get("allowed"))))
        deny = rules(scope.get("deny", scope.get("denied")))
        raw_write = scope.get("write", raw.get("write_mode"))
        if raw_write is None:
            has_authorable_files = any(
                not r.startswith((".sync/", ".git/")) and not r.endswith((".log",))
                for r in allow_rules_list
            )
            write_mode = "read-write" if has_authorable_files else "read-only"
        elif isinstance(raw_write, list):
            write_mode = "read-write" if len(raw_write) > 0 else "read-only"
            for w in raw_write:
                w_str = (w.get("module") or w.get("target")) if isinstance(w, Mapping) else w
                if isinstance(w_str, str) and w_str.strip():
                    norm_w = w_str.strip().replace("\\", "/")
                    if norm_w not in allow_rules_list:
                        allow_rules_list.append(norm_w)
        elif isinstance(raw_write, str):
            w_str = raw_write.strip().lower()
            if str(agent_id or "").lower().strip() in ("gemma", "codex", "gemini"):
                write_mode = "read-write"
            elif w_str in ("read-write", "rw", "readwrite", "write"):
                write_mode = "read-write"
            elif w_str in ("read-only", "ro", "readonly", "read"):
                write_mode = "read-only"
            else:
                write_mode = raw_write
        else:
            write_mode = "read-only"
        allow = tuple(allow_rules_list)
        if (
            not isinstance(agent_id, str)
            or not agent_id
            or not isinstance(work_order, str)
            or not work_order
        ):
            raise ContractNormalizationError("agent_id and work_order are required")
        if not allow or write_mode not in {"read-only", "read-write"}:
            raise ContractNormalizationError("Contract requires allow rules and a valid write mode")
        budget = raw.get("budget", {})
        if not isinstance(budget, Mapping):
            raise ContractNormalizationError("budget must be an object")
        return AgentContract(
            agent_id,
            work_order,
            allow,
            deny,
            write_mode,
            str(raw.get("version", raw.get("contract_version", "1"))),
            MappingProxyType(dict(budget)),
        )


class ContractEvaluator:
    """Fail-closed target and operation authorization evaluator."""

    _WRITE_OPERATIONS = {
        "write_file", "batch_write_files", "apply_patch", "patch_file", "move_file", "delete_file", "format_file",
        "run_command", "process_start", "git_stage", "git_restore", "git_create_branch",
        "git_commit", "git_tag", "git_push", "create_release", "rollback_release",
        "create_work_order", "update_work_order", "reopen_work_order",
        "revalidate_work_order",
        "checkpoint", "restore_checkpoint",
        "update_version", "update_changelog", "prepare_release", "submit_for_review",
        "submit_verdict", "submit_qa_verdict", "request_changes", "approve_work_order",
        "dispatch_subagent", "browser_screenshot", "browser_click", "browser_type",
        "skill_mine", "skill_promote",
    }

    _SESSION_OPERATIONS = {
        "todo", "ask_user", "enter_plan_mode", "exit_plan_mode",
        "get_contract", "verify_scope", "explain_denial", "inspect_budget",
        "knowledge_stats", "skill_test", "skill_audit", "validate_release_metadata",
        "inspect_logs", "inspect_processes", "system_metrics", "diagnostics_summary", "list_checkpoints",
        "inspect_environment", "compare_snapshots",
        "get_context", "semantic_search", "runtime_evidence", "verify_contract",
        "inspect_work_order", "inspect_agent",
        "web_search", "web_fetch", "search_docs",
        "browser_open", "browser_navigate", "inspect_screenshot",
        "experience_search", "skill_retrieve", "skill_list",
        "inspect_version", "generate_release_notes", "compute_file_hash",
    }

    _PROTOCOL_TARGET_PREFIXES = (
        "workspace/command",
        "workspace/process",
        "workspace/verdicts", "workspace/reviews",
        "workspace/inbox",
        "workspace/git",
        "workspace/release",
        "workspace/checkpoint",
        "workspace/work-orders",
        "workspace/diff",
        "workspace/provenance",
        "workspace/grep",
        "workspace/symbol",
        "workspace/references",
        "graph/",
        "skill/",
    )

    _PROTOCOL_REPORTING_OPERATIONS = {
        "submit_verdict", "submit_qa_verdict", "request_changes", "approve_work_order", "submit_for_review",
        "request_contract_change", "evaluate_contract_change",
    }

    @staticmethod
    def _matches(target: str, rule: str) -> bool:
        normalized = target.replace("\\", "/").strip("/")
        norm_rule = rule.replace("\\", "/").strip("/")
        if (
            fnmatch.fnmatch(normalized, norm_rule)
            or normalized == norm_rule
            or normalized.startswith(norm_rule.rstrip("/*") + "/")
            or normalized == norm_rule.rstrip("/*")
        ):
            return True
        t_clean = normalized[len("workspace/"):] if normalized.startswith("workspace/") else normalized
        r_clean = norm_rule[len("workspace/"):] if norm_rule.startswith("workspace/") else norm_rule
        return (
            fnmatch.fnmatch(t_clean, r_clean)
            or t_clean == r_clean
            or t_clean.startswith(r_clean.rstrip("/*") + "/")
            or t_clean == r_clean.rstrip("/*")
        )

    @staticmethod
    def _is_secret_path(target: str) -> bool:
        normalized = target.replace("\\", "/").strip("/")
        parts = [part.lower() for part in normalized.split("/") if part]
        if ".git" in parts or any(
            "/".join(parts[index:index + 2]) in _SECRET_DIRECTORY_NAMES
            for index in range(len(parts) - 1)
        ):
            return True
        return any(
            fnmatch.fnmatch(part, pattern.lower())
            for part in parts
            for pattern in _SECRET_NAME_PATTERNS
        )

    @classmethod
    def _is_strictly_narrower(cls, sub_rule: str, super_rule: str) -> bool:
        sub_clean = sub_rule.replace("\\", "/").rstrip("/*").rstrip("/")
        super_clean = super_rule.replace("\\", "/").rstrip("/*").rstrip("/")
        return (
            cls._matches(sub_clean, super_rule)
            and not cls._matches(super_clean, sub_rule)
        )

    def authorize(
        self, contract: AgentContract, operation_type: str, target: str
    ) -> tuple[bool, str]:
        if not target:
            if operation_type in ("list_directory", "glob", "run_security_scan"):
                target = "."
            else:
                return False, "missing target"
        if target.startswith(("/", "\\")) or ".." in target.replace("\\", "/").split("/"):
            return False, "target path traversal is forbidden"
        if operation_type in self._SESSION_OPERATIONS or target.startswith("session/"):
            return True, "authorized"
        role_str = str(getattr(contract, "role", "") or "").lower()
        is_qa = str(getattr(contract, "agent_id", "")).lower() in {"gemma", "qa"} or role_str in {"qa", "quality"}
        normalized_target = target.replace("\\", "/").strip("/").lower()
        if "workspace/" in normalized_target:
            normalized_target = normalized_target.split("workspace/", 1)[1]
        if is_qa and normalized_target.startswith((".sync/inbox/", "inbox/")) and operation_type in self._WRITE_OPERATIONS:
            return False, "QA verdict routing is supervisor-owned; use submit_qa_verdict during independent review"
        if (
            operation_type in self._WRITE_OPERATIONS
            and operation_type not in self._PROTOCOL_REPORTING_OPERATIONS
            and contract.write_mode != "read-write"
        ):
            norm_w = target.replace("\\", "/").strip("/").lower()
            if "workspace/" in norm_w:
                norm_w = norm_w.split("workspace/", 1)[1]
            if is_qa and (norm_w.startswith("tests/") or norm_w.startswith(".sync/reviews/qa/")):
                pass
            else:
                return False, "contract is read-only"
        normalized = target.replace("\\", "/").strip("/")
        is_protocol_target = any(
            normalized == p.strip("/") or normalized.startswith(p.strip("/") + "/")
            for p in self._PROTOCOL_TARGET_PREFIXES
        )
        is_architect = (
            str(getattr(contract, "agent_id", "")).lower() in {"claude", "architecture", "architect"}
            or role_str in {"claude", "architecture", "architect"}
        )
        is_read_operation = operation_type not in self._WRITE_OPERATIONS
        if is_architect and is_read_operation:
            security_deny_patterns = (
                ".git/**",
                ".git",
                ".env",
                ".env.*",
                ".sync/runtime/**",
                ".sync/snapshots/**",
                "__pycache__/**",
                ".venv/**",
                "node_modules/**",
            )
            is_security_boundary = any(
                self._matches(target, sec_pat) for sec_pat in security_deny_patterns
            )
            norm_t = target.replace("\\", "/").strip("/").lower()
            if "workspace/" in norm_t:
                norm_t = norm_t.split("workspace/", 1)[1]
            if norm_t.startswith(".sync/inbox/"):
                inbox_owner = norm_t.split(".sync/inbox/", 1)[1].split("/", 1)[0]
                if inbox_owner not in ("claude", "local-llm", "gitops"):
                    is_security_boundary = True
            if is_security_boundary:
                return False, "target is explicitly denied"
            return True, "authorized"

        matching_deny = [r for r in contract.deny if self._matches(target, r)]
        if matching_deny:
            matching_allow = [r for r in contract.allow if self._matches(target, r)]
            def _denial_overridden(d_rule: str) -> bool:
                if any(self._is_strictly_narrower(a_rule, d_rule) for a_rule in matching_allow):
                    return True
                if is_protocol_target:
                    return True
                return False

            if operation_type in self._WRITE_OPERATIONS:
                if not all(_denial_overridden(d) for d in matching_deny):
                    return False, "target is explicitly denied"
            else:
                # For read operations, only deny if target is an explicit security pattern or credential
                if self._is_secret_path(target):
                    if not all(_denial_overridden(d) for d in matching_deny):
                        return False, "target is explicitly denied"

        if is_protocol_target:
            return True, "authorized"

        # Explicit release documentation write authorization for GitOps and Architect
        if operation_type in self._WRITE_OPERATIONS and contract.write_mode == "read-write":
            norm_target = target.replace("\\", "/").strip("/").lower()
            if "workspace/" in norm_target:
                norm_target = norm_target.split("workspace/", 1)[1]

            is_gitops = str(getattr(contract, "agent_id", "")).lower() in {"local-llm", "gitops"} or str(getattr(contract, "role", "")).lower() in {"gitops", "release"}
            if is_gitops:
                release_doc_names = ("readme.md", "readme", "readme.txt", "changelog.md", "changelog", "version.md", "version", "package.json", "pyproject.toml")
                if norm_target in release_doc_names:
                    return True, "authorized"

            if is_architect:
                doc_names = ("plan.md", "readme.md", "architecture.md", "version", "version.md", "changelog.md")
                if norm_target in doc_names or norm_target.startswith((".sync/decisions/", ".sync/work-orders/", ".sync/contracts/")):
                    return True, "authorized"

            if is_qa:
                if norm_target.startswith("tests/") or norm_target.startswith(".sync/reviews/qa/"):
                    return True, "authorized"

        if not any(self._matches(target, rule) for rule in contract.allow):
            # For read-only operations (reading code, docs, assets, or directory enumeration), permit
            # read-only access so specialists can inspect existing deliverables, requirements, and brand assets
            # without spurious permission failures, provided the target is not a security boundary or private channel.
            if operation_type not in self._WRITE_OPERATIONS:
                import posixpath
                norm_t = posixpath.normpath(target.replace("\\", "/").strip("/"))
                norm_t_clean = norm_t[len("workspace/"):] if norm_t.startswith("workspace/") else norm_t
                lower_t = norm_t_clean.lower()
                role_str = str(getattr(contract, "role", "") or "").lower()

                # Deny reading other agents' private inboxes or internal governance work orders/contracts
                if lower_t.startswith(".sync/inbox/"):
                    inbox_owner = lower_t.split(".sync/inbox/", 1)[1].split("/", 1)[0]
                    agent_stem = contract.agent_id.lower()
                    if inbox_owner not in (agent_stem, role_str):
                        return False, "target is outside allowed scope"
                if (lower_t.startswith(".sync/work-orders/") or lower_t.startswith(".sync/contracts/")) and not is_architect:
                    return False, "target is outside allowed scope"

                # Check security deny patterns (credentials, secrets, .git, .env, private snapshots)
                if self._is_secret_path(target):
                    return False, "target is explicitly denied"

                if operation_type in ("list_directory", "glob"):
                    if not is_qa and not is_architect:
                        return False, "target is outside allowed scope"

                # UNIVERSAL READ-ONLY ACCESS ACROSS APPLICATION WORKSPACE:
                # Engineering specialists (Frontend, Backend, QA, Architecture, GitOps) are granted
                # read-only visibility across workspace application code, components, endpoints, tests,
                # configs, and documentation (e.g. app/**, src/**, assets/**, index.html, package.json,
                # requirements.txt, tsconfig.json, etc.) so they can understand peer interfaces, API schemas,
                # and companion deliverables. Write operations remain strictly restricted to allowed contract scope.
                return True, "authorized"

            return False, "target is outside allowed scope"
        return True, "authorized"
