"""Tests for multi-language (polyglot) Knowledge Graph compilation, cross-file call/import
resolution, incremental updates, cycle detection, and ToolGateway impact analysis.
"""

from __future__ import annotations

from pathlib import Path

from cli.init import init
from validators.kernel.boundary import OperationJournal, RuntimeBoundary
from validators.kernel.contract import ContractNormalizer
from validators.kernel.identity import get_role_policy
from validators.kernel.tools import ToolGateway
from validators.kernel.workspace import ScratchWorkspace
from validators.knowledge.api import KnowledgeAPI
from validators.knowledge.compiler import compile_project
from validators.knowledge.compiler.incremental import incremental_update
from validators.knowledge.projections import build_projections
from validators.knowledge.writer import write_knowledge


def _put(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _build(project: Path) -> None:
    write_knowledge(project, compile_project(project), built_at="fixed")
    build_projections(project)


def test_js_es_modules_and_html_cross_file_call_and_impact_graph(tmp_path: Path):
    project = tmp_path / "js_app"
    init(project, name="JSApp", no_git=True)

    _put(
        project,
        "src/frontend/assets/js/modules/api.js",
        (
            "export async function fetchHealth() {\n"
            "  return fetch('/api/health');\n"
            "}\n"
        ),
    )
    _put(
        project,
        "src/frontend/assets/js/components/health.js",
        (
            "import { fetchHealth } from '../modules/api.js';\n"
            "export class HealthPanel {\n"
            "  async refresh() {\n"
            "    return fetchHealth();\n"
            "  }\n"
            "}\n"
        ),
    )
    _put(
        project,
        "src/frontend/assets/js/main.js",
        (
            "import { HealthPanel } from './components/health.js';\n"
            "export function boot() {\n"
            "  const p = new HealthPanel();\n"
            "  return p;\n"
            "}\n"
        ),
    )
    _put(
        project,
        "src/frontend/index.html",
        '<!doctype html><html><body><script type="module" src="./assets/js/main.js"></script></body></html>\n',
    )

    _build(project)
    api = KnowledgeAPI(project)

    callers = api.callers("fetchHealth")
    caller_names = [r.qualified_name for r in callers.results]
    assert "HealthPanel.refresh" in caller_names

    # Transitive impact from changing api.js:fetchHealth includes HealthPanel.refresh
    impact = api.impact("fetchHealth", depth=3)
    assert any(r.path == "src/frontend/assets/js/components/health.js" for r in impact.results)

    # Module import relation from index.html -> main.js
    importers = api.traverse(
        "src.frontend.assets.js.main",
        relation="IMPORTS",
        direction="inbound",
        depth=1,
    )
    assert any(r.path == "src/frontend/index.html" for r in importers.results)

    # Search works for JS symbols
    search_hits = api.search("fetchHealth HealthPanel")
    assert any(r.qualified_name == "fetchHealth" for r in search_hits.results)


def test_typescript_go_rust_java_c_cpp_symbols_and_calls(tmp_path: Path):
    project = tmp_path / "polyglot_repo"
    init(project, name="Polyglot", no_git=True)

    _put(
        project,
        "web/client.ts",
        (
            "export interface Note { id: string; }\n"
            "export const saveNote = (n: Note): void => { persist(n); };\n"
            "function persist(n: Note): void {}\n"
        ),
    )
    _put(
        project,
        "services/server.go",
        (
            'package main\nimport "net/http"\n'
            "type Handler struct {}\n"
            "func (h *Handler) Serve() { validate(); }\n"
            'func validate() { http.Get("/ok"); }\n'
        ),
    )
    _put(
        project,
        "engine/lib.rs",
        (
            "struct Engine {}\n"
            "impl Engine {\n"
            "    fn tick(&self) { step(); }\n"
            "}\n"
            "fn step() {}\n"
        ),
    )
    _put(
        project,
        "jvm/Main.java",
        (
            "public class Main {\n"
            "    public void start() { initWorker(); }\n"
            "    private void initWorker() {}\n"
            "}\n"
        ),
    )
    _put(
        project,
        "native/calc.cpp",
        (
            "class Calc {\n"
            "public:\n"
            "    int compute() { return helper(); }\n"
            "};\n"
            "int helper() { return 42; }\n"
        ),
    )

    _build(project)
    api = KnowledgeAPI(project)

    assert "saveNote" in [r.qualified_name for r in api.callers("persist").results]
    assert "Handler.Serve" in [r.qualified_name for r in api.callers("validate").results]
    assert "Engine.tick" in [r.qualified_name for r in api.callers("step").results]
    assert "Main.start" in [r.qualified_name for r in api.callers("initWorker").results]
    assert "Calc.compute" in [r.qualified_name for r in api.callers("helper").results]


def test_polyglot_incremental_update_and_cycle_detection(tmp_path: Path):
    project = tmp_path / "inc_js"
    init(project, name="IncJS", no_git=True)

    _put(project, "src/a.js", "import { bFn } from './b.js';\nexport function aFn() { return bFn(); }\n")
    _put(project, "src/b.js", "import { aFn } from './a.js';\nexport function bFn() { return aFn(); }\n")

    first = incremental_update(project)
    assert first.changed is True
    assert "src/a.js" in first.dirty_paths
    assert "src/b.js" in first.dirty_paths

    api = KnowledgeAPI(project)
    cycles = api.filter(kind="ImportCycle")
    assert len(cycles.results) >= 1

    # Second run with no file modifications produces zero revisions
    noop = incremental_update(project)
    assert noop.changed is False

    # Updating one JS file updates incrementally
    _put(project, "src/a.js", "import { bFn } from './b.js';\nexport function aFn() { return bFn() + 1; }\n")
    second = incremental_update(project)
    assert second.changed is True
    assert "src/a.js" in second.dirty_paths


def test_tool_gateway_polyglot_analysis_without_prior_cache(tmp_path: Path):
    auth = tmp_path / "repo"
    auth.mkdir()
    _put(auth, "src/api.js", "export function loadData() { return 1; }\n")
    _put(auth, "src/view.js", "import { loadData } from './api.js';\nexport function render() { return loadData(); }\n")

    ws = ScratchWorkspace(authoritative_root=auth, root=auth, attempt_id="att-1")
    contract = ContractNormalizer.normalize({
        "agent_id": "gemini",
        "work_order": "WO-010",
        "scope": {"allow": ["*"], "deny": [], "write": "read-write"},
        "budget": {"max_tokens": 10000, "max_tool_calls": 20, "max_turns": 10},
    })
    gw = ToolGateway(
        workspace=ws,
        boundary=RuntimeBoundary(OperationJournal()),
        contract=contract,
        policy=get_role_policy("frontend"),
        session_id="sess-1",
        attempt_id="att-1",
        actor_id="gemini",
        provider_id="mock",
    )

    assert "render" in gw.find_callers("loadData")
    assert "loadData" in gw.find_callees("render")
    impact = gw.impact_analysis("loadData")
    assert "src/view.js" in impact["impacted_files"]
    deps = gw.dependency_analysis("src/api.js")
    assert "src.view" in deps["imported_by"]
