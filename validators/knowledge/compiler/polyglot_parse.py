"""Deterministic multi-language Tree-sitter parser for the StackMind knowledge graph.

Supports JavaScript/JSX/ESM/CJS, TypeScript/TSX, Go, Rust, Java, C/C++, HTML, and CSS
using prebuilt MIT-licensed official ``tree-sitter-*`` bindings, with a zero-dependency
fallback extractor when optional parser wheels are absent.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Callable

from .parse import (
    ParsedCall,
    ParsedDiagnostic,
    ParsedFile,
    ParsedRelation,
    ParsedSymbol,
    _content_hash,
    _location,
    _module_name,
    _rel_path,
)

POLYGLOT_EXTENSIONS: dict[str, str] = {
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".html": "html",
    ".htm": "html",
    ".css": "css",
}

_LANGUAGE_LOADERS: dict[str, Callable[[], Any]] = {}
try:
    from tree_sitter import Language, Parser  # type: ignore

    _HAS_TREE_SITTER = True
except ImportError:  # pragma: no cover - fallback path
    Language = None  # type: ignore
    Parser = None  # type: ignore
    _HAS_TREE_SITTER = False


def _register_loaders() -> None:
    if not _HAS_TREE_SITTER or _LANGUAGE_LOADERS:
        return
    try:
        import tree_sitter_javascript as ts_js  # type: ignore

        _LANGUAGE_LOADERS["javascript"] = ts_js.language
    except ImportError:
        pass
    try:
        import tree_sitter_typescript as ts_ts  # type: ignore

        _LANGUAGE_LOADERS["typescript"] = ts_ts.language_typescript
        _LANGUAGE_LOADERS["tsx"] = ts_ts.language_tsx
    except ImportError:
        pass
    for lang_name, mod_name in (
        ("go", "tree_sitter_go"),
        ("rust", "tree_sitter_rust"),
        ("java", "tree_sitter_java"),
        ("c", "tree_sitter_c"),
        ("cpp", "tree_sitter_cpp"),
        ("html", "tree_sitter_html"),
        ("css", "tree_sitter_css"),
    ):
        try:
            mod = __import__(mod_name)
            _LANGUAGE_LOADERS[lang_name] = mod.language
        except ImportError:
            pass


_PARSER_CACHE: dict[str, Any] = {}


def _get_parser(lang: str) -> Any | None:
    _register_loaders()
    if lang in _PARSER_CACHE:
        return _PARSER_CACHE[lang]
    loader = _LANGUAGE_LOADERS.get(lang)
    if loader is None or Language is None or Parser is None:
        return None
    parser = Parser(Language(loader()))
    _PARSER_CACHE[lang] = parser
    return parser


def is_polyglot_source(path: Path) -> bool:
    """Return True when ``path`` has a supported non-Python source extension."""
    return path.suffix.lower() in POLYGLOT_EXTENSIONS


def parse_polyglot_file(path: Path, root: Path) -> ParsedFile:
    """Parse a non-Python source file into the canonical ``ParsedFile`` IR."""
    rel_path = _rel_path(root, path)
    module_name = _module_name(rel_path)
    lang = POLYGLOT_EXTENSIONS.get(path.suffix.lower())
    if not lang:
        return ParsedFile(path=rel_path, module_name=module_name)

    try:
        source = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return ParsedFile(
            path=rel_path,
            module_name=module_name,
            diagnostics=[ParsedDiagnostic(path=rel_path, code="READ_ERROR", message=str(exc))],
        )

    source_bytes = source.encode("utf-8", errors="replace")
    parser = _get_parser(lang)
    if parser is None:
        return _parse_fallback(rel_path, module_name, lang, source)

    tree = parser.parse(source_bytes)
    root_node = tree.root_node
    last_line = max(1, len(source.splitlines()))
    module_symbol = ParsedSymbol(
        kind="Module",
        path=rel_path,
        qualified_name=module_name,
        module_name=module_name,
        signature="",
        location={"line": 1, "column": 0, "end_line": last_line, "end_column": 0},
        content_hash=_content_hash(source),
        owner_qualified_name=None,
    )

    extractor = _TreeSitterExtractor(rel_path, module_name, lang, source)
    extractor.visit(root_node)

    return ParsedFile(
        path=rel_path,
        module_name=module_name,
        tree=None,  # Keep Python AST tree as None so Python-only framework augmenters skip safely.
        symbols=[module_symbol, *extractor.symbols],
        calls=extractor.calls,
        relations=extractor.relations,
        imports=dict(sorted(extractor.imports.items())),
    )


def _node_text(node: Any) -> str:
    if node is None or not getattr(node, "text", None):
        return ""
    return node.text.decode("utf-8", errors="replace")


def _ts_location(node: Any) -> dict[str, int]:
    sp = getattr(node, "start_point", (0, 0))
    ep = getattr(node, "end_point", sp)
    return {
        "line": int(sp[0]) + 1,
        "column": int(sp[1]),
        "end_line": int(ep[0]) + 1,
        "end_column": int(ep[1]),
    }


def _strip_quotes(raw: str) -> str:
    return raw.strip().strip("\"'`<>")


def resolve_relative_module(source_rel_path: str, import_spec: str) -> str:
    """Resolve JS/TS/HTML/CSS relative imports into StackMind dotted module names."""
    spec = _strip_quotes(import_spec)
    if not spec:
        return ""
    if spec.startswith(("./", "../", "/")):
        base_dir = Path(source_rel_path).parent
        raw_target = Path(spec.lstrip("/")) if spec.startswith("/") else (base_dir / spec)
        parts: list[str] = []
        for part in raw_target.parts:
            if part in ("", "."):
                continue
            if part == "..":
                if parts:
                    parts.pop()
            else:
                parts.append(part)
        if not parts:
            return ""
        resolved_path = Path(*parts)
        if resolved_path.suffix.lower() in POLYGLOT_EXTENSIONS:
            resolved_path = resolved_path.with_suffix("")
        mod_parts = list(resolved_path.parts)
        return ".".join(mod_parts)
    if "::" in spec:
        return spec.replace("crate::", "").replace("::", ".")
    return spec.replace("/", ".")


def _first_line_sig(node: Any) -> str:
    text = _node_text(node).strip()
    first = text.splitlines()[0] if text else ""
    return first.split("{", 1)[0].strip()[:160]


class _TreeSitterExtractor:
    """Walks a Tree-sitter syntax tree to emit StackMind IR symbols, calls, and relations."""

    _CLASS_TYPES = frozenset({
        "class_declaration",
        "class_specifier",
        "interface_declaration",
        "enum_declaration",
        "record_declaration",
        "struct_item",
        "enum_item",
        "trait_item",
        "type_alias_declaration",
    })
    _FUNC_TYPES = frozenset({
        "function_declaration",
        "generator_function_declaration",
        "function_item",
        "function_definition",
        "method_definition",
        "method_declaration",
        "constructor_declaration",
    })

    def __init__(self, rel_path: str, module_name: str, lang: str, source: str) -> None:
        self.rel_path = rel_path
        self.module_name = module_name
        self.lang = lang
        self.source = source
        self.symbols: list[ParsedSymbol] = []
        self.calls: list[ParsedCall] = []
        self.relations: list[ParsedRelation] = []
        self.imports: dict[str, str] = {}
        self._scope_stack: list[tuple[str, str]] = [("Module", module_name)]
        self._seen_symbols: set[tuple[str, str]] = set()

    def _current_owner(self) -> str:
        return self._scope_stack[-1][1]

    def _add_symbol(self, kind: str, name: str, node: Any, owner_qual: str) -> str:
        if len(self._scope_stack) == 1:
            qual = name
        elif self._scope_stack[-1][0] == "Module":
            qual = name
        else:
            qual = f"{self._scope_stack[-1][1]}.{name}"
        if (kind, qual) in self._seen_symbols:
            return qual
        self._seen_symbols.add((kind, qual))
        self.symbols.append(
            ParsedSymbol(
                kind=kind,
                path=self.rel_path,
                qualified_name=qual,
                module_name=self.module_name,
                signature=_first_line_sig(node),
                location=_ts_location(node),
                content_hash=_content_hash(_node_text(node)),
                owner_qualified_name=owner_qual,
            )
        )
        return qual

    def visit(self, node: Any) -> None:
        ntype = node.type

        if self.lang in ("html",):
            self._handle_html(node)
        elif self.lang == "css":
            self._handle_css(node)
        elif ntype in ("import_statement", "import_declaration", "use_declaration", "preproc_include"):
            self._handle_import(node)
            return
        elif ntype == "type_declaration" and self.lang == "go":
            self._handle_go_type(node)
        elif ntype == "impl_item" and self.lang == "rust":
            self._handle_rust_impl(node)
            return
        elif ntype in self._CLASS_TYPES:
            name = _node_text(node.child_by_field_name("name")).strip()
            if name:
                qual = self._add_symbol("Class", name, node, self._current_owner())
                self._scope_stack.append(("Class", qual))
                for child in node.children:
                    self.visit(child)
                self._scope_stack.pop()
                return
        elif ntype in self._FUNC_TYPES:
            func_name = self._extract_func_name(node)
            if func_name:
                in_class = self._scope_stack[-1][0] == "Class"
                kind = "Method" if (in_class or ntype in ("method_definition", "method_declaration", "constructor_declaration")) else "Function"
                owner = self._current_owner()
                qual = self._add_symbol(kind, func_name, node, owner)
                self._scope_stack.append((kind, qual))
                for child in node.children:
                    self.visit(child)
                self._scope_stack.pop()
                return
        elif ntype == "variable_declarator" and self.lang in ("javascript", "typescript", "tsx"):
            if self._handle_js_var_func(node):
                return

        if ntype in ("call_expression", "new_expression", "method_invocation", "object_creation_expression"):
            self._handle_call(node)

        for child in node.children:
            self.visit(child)

    def _extract_func_name(self, node: Any) -> str:
        name_node = node.child_by_field_name("name")
        if name_node is not None:
            name = _node_text(name_node).strip()
            if self.lang == "go" and node.type == "method_declaration":
                recv = self._extract_go_receiver_type(node)
                return f"{recv}.{name}" if recv else name
            return name
        decl = node.child_by_field_name("declarator")
        if decl is not None:
            inner = decl.child_by_field_name("declarator") or decl
            return _node_text(inner).split("(", 1)[0].strip().lstrip("*&")
        return ""

    def _extract_go_receiver_type(self, node: Any) -> str:
        params = node.child_by_field_name("receiver")
        if params is None:
            for c in node.children:
                if c.type == "parameter_list":
                    params = c
                    break
        if params is None:
            return ""
        text = _node_text(params)
        m = re.search(r"\*?\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)$", text.strip())
        return m.group(1) if m else ""

    def _handle_go_type(self, node: Any) -> None:
        for child in node.children:
            if child.type == "type_spec":
                name = _node_text(child.child_by_field_name("name")).strip()
                if name:
                    self._add_symbol("Class", name, child, self._current_owner())

    def _handle_rust_impl(self, node: Any) -> None:
        type_node = node.child_by_field_name("type")
        type_name = _node_text(type_node).split("<", 1)[0].strip()
        if type_name:
            self._scope_stack.append(("Class", type_name))
            for child in node.children:
                self.visit(child)
            self._scope_stack.pop()
        else:
            for child in node.children:
                self.visit(child)

    def _handle_js_var_func(self, node: Any) -> bool:
        name_node = node.child_by_field_name("name")
        value_node = node.child_by_field_name("value")
        if name_node is None or value_node is None:
            return False
        name = _node_text(name_node).strip()
        if value_node.type in ("arrow_function", "function_expression", "function"):
            if not name:
                return False
            qual = self._add_symbol("Function", name, node, self._current_owner())
            self._scope_stack.append(("Function", qual))
            self.visit(value_node)
            self._scope_stack.pop()
            return True
        # CommonJS require: const api = require('./api.js') or const { a, b } = require('./api.js')
        if value_node.type == "call_expression" and _node_text(value_node.child_by_field_name("function")).strip() == "require":
            args = _node_text(value_node.child_by_field_name("arguments"))
            m = re.search(r"""['"]([^'"]+)['"]""", args)
            if m:
                target_mod = resolve_relative_module(self.rel_path, m.group(1))
                if target_mod:
                    line = _ts_location(node)["line"]
                    self.relations.append(
                        ParsedRelation(self.rel_path, self.module_name, "IMPORTS", target_mod, line)
                    )
                    if name.startswith("{") and name.endswith("}"):
                        for spec in name[1:-1].split(","):
                            orig, _, alias = spec.strip().partition(":")
                            local = (alias or orig).strip()
                            orig_c = orig.strip()
                            if local and orig_c:
                                self.imports[local] = f"{target_mod}.{orig_c}"
                    elif name:
                        self.imports[name] = target_mod
        return False

    def _handle_import(self, node: Any) -> None:
        line = _ts_location(node)["line"]
        text = _node_text(node)
        if self.lang in ("javascript", "typescript", "tsx"):
            src_node = node.child_by_field_name("source")
            raw_src = _node_text(src_node)
            target_mod = resolve_relative_module(self.rel_path, raw_src)
            if not target_mod:
                return
            self.relations.append(ParsedRelation(self.rel_path, self.module_name, "IMPORTS", target_mod, line))
            # Extract default, namespace, and named bindings
            for child in node.children:
                if child.type == "import_clause":
                    for sub in child.children:
                        if sub.type == "identifier":
                            self.imports[_node_text(sub).strip()] = target_mod
                        elif sub.type == "namespace_import":
                            alias = _node_text(sub).replace("*", "").replace("as", "").strip()
                            if alias:
                                self.imports[alias] = target_mod
                        elif sub.type == "named_imports":
                            for spec in re.findall(r"([A-Za-z_$][A-Za-z0-9_$]*)(?:\s+as\s+([A-Za-z_$][A-Za-z0-9_$]*))?", _node_text(sub)):
                                orig, alias = spec[0], spec[1] or spec[0]
                                self.imports[alias] = f"{target_mod}.{orig}"
            return

        if self.lang == "go":
            for m in re.finditer(r'(?:([A-Za-z_][A-Za-z0-9_]*)\s+)?"([^"]+)"', text):
                alias, pkg = m.group(1), m.group(2)
                target_mod = resolve_relative_module(self.rel_path, pkg)
                local = alias or pkg.rstrip("/").rsplit("/", 1)[-1]
                self.imports[local] = target_mod
                self.relations.append(ParsedRelation(self.rel_path, self.module_name, "IMPORTS", target_mod, line))
        elif self.lang == "rust":
            cleaned = re.sub(r"^(?:pub\s+)?use\s+", "", text).rstrip(";").strip()
            if "{" in cleaned:
                prefix, rest = cleaned.split("{", 1)
                prefix_mod = resolve_relative_module(self.rel_path, prefix.rstrip(":"))
                for item in rest.rstrip("}").split(","):
                    sym = item.strip().split(" as ")[-1].strip()
                    orig = item.strip().split(" as ")[0].strip()
                    if sym:
                        self.imports[sym] = f"{prefix_mod}.{orig}" if prefix_mod else orig
                if prefix_mod:
                    self.relations.append(ParsedRelation(self.rel_path, self.module_name, "IMPORTS", prefix_mod, line))
            else:
                target_mod = resolve_relative_module(self.rel_path, cleaned)
                local = target_mod.rsplit(".", 1)[-1]
                self.imports[local] = target_mod
                self.relations.append(ParsedRelation(self.rel_path, self.module_name, "IMPORTS", target_mod, line))
        elif self.lang == "java":
            cleaned = re.sub(r"^import\s+(?:static\s+)?", "", text).rstrip(";").strip()
            local = cleaned.rsplit(".", 1)[-1]
            self.imports[local] = cleaned
            self.relations.append(ParsedRelation(self.rel_path, self.module_name, "IMPORTS", cleaned, line))
        elif self.lang in ("c", "cpp"):
            m = re.search(r'["<]([^">]+)[">]', text)
            if m:
                target_mod = resolve_relative_module(self.rel_path, m.group(1))
                self.relations.append(ParsedRelation(self.rel_path, self.module_name, "IMPORTS", target_mod, line))

    def _handle_call(self, node: Any) -> None:
        line = _ts_location(node)["line"]
        source_qual = self._current_owner()
        ntype = node.type
        target_name = ""

        if ntype == "call_expression":
            fn = node.child_by_field_name("function")
            raw = _node_text(fn).strip()
            if raw.startswith("this."):
                raw = f"{self._current_class()}.{raw[5:]}" if self._current_class() else raw[5:]
            target_name = raw.replace("::", ".")
        elif ntype == "new_expression":
            ctor = node.child_by_field_name("constructor")
            target_name = _node_text(ctor).strip()
        elif ntype == "method_invocation":
            obj = _node_text(node.child_by_field_name("object")).strip()
            mname = _node_text(node.child_by_field_name("name")).strip()
            target_name = f"{obj}.{mname}" if obj else mname
        elif ntype == "object_creation_expression":
            t = node.child_by_field_name("type")
            target_name = _node_text(t).strip()

        if target_name and "(" not in target_name and len(target_name) <= 120:
            self.calls.append(ParsedCall(self.rel_path, source_qual, target_name, line))

        # Capture frontend -> backend /api/ endpoint relations and Express/Fastify routes
        node_str = _node_text(node)
        if target_name in ("fetch", "axios.get", "axios.post", "axios.put", "axios.delete", "axios.patch", "EventSource"):
            ep = re.search(r"""['"`](/[A-Za-z0-9_/\-{}:]+)['"`]""", node_str)
            if ep:
                self.relations.append(ParsedRelation(self.rel_path, source_qual, "CALLS_ENDPOINT", ep.group(1), line, 0.9))

    def _current_class(self) -> str | None:
        for kind, qual in reversed(self._scope_stack):
            if kind == "Class":
                return qual
        return None

    def _handle_html(self, node: Any) -> None:
        if node.type == "start_tag":
            tag_text = _node_text(node)
            line = _ts_location(node)["line"]
            for attr in ("src", "href"):
                m = re.search(rf"""\b{attr}\s*=\s*['"]([^'"]+)['"]""", tag_text, re.IGNORECASE)
                if m:
                    val = m.group(1)
                    if not val.startswith(("http://", "https://", "//", "#", "data:")):
                        target_mod = resolve_relative_module(self.rel_path, val)
                        if target_mod:
                            self.relations.append(ParsedRelation(self.rel_path, self.module_name, "IMPORTS", target_mod, line))

    def _handle_css(self, node: Any) -> None:
        if node.type == "import_statement":
            line = _ts_location(node)["line"]
            m = re.search(r"""['"]([^'"]+)['"]""", _node_text(node))
            if m:
                target_mod = resolve_relative_module(self.rel_path, m.group(1))
                if target_mod:
                    self.relations.append(ParsedRelation(self.rel_path, self.module_name, "IMPORTS", target_mod, line))


def _parse_fallback(rel_path: str, module_name: str, lang: str, source: str) -> ParsedFile:
    """Zero-dependency deterministic fallback extractor when tree-sitter wheels are absent."""
    last_line = max(1, len(source.splitlines()))
    module_symbol = ParsedSymbol(
        kind="Module",
        path=rel_path,
        qualified_name=module_name,
        module_name=module_name,
        signature="",
        location={"line": 1, "column": 0, "end_line": last_line, "end_column": 0},
        content_hash=_content_hash(source),
        owner_qualified_name=None,
    )
    symbols: list[ParsedSymbol] = [module_symbol]
    relations: list[ParsedRelation] = []
    imports: dict[str, str] = {}

    if lang in ("javascript", "typescript", "tsx"):
        for idx, line_text in enumerate(source.splitlines(), start=1):
            m_imp = re.search(r"""import\s+(.+?)\s+from\s+['"]([^'"]+)['"]""", line_text)
            if m_imp:
                clause, spec = m_imp.group(1), m_imp.group(2)
                target_mod = resolve_relative_module(rel_path, spec)
                if target_mod:
                    relations.append(ParsedRelation(rel_path, module_name, "IMPORTS", target_mod, idx))
                    for orig, alias in re.findall(r"([A-Za-z_$][A-Za-z0-9_$]*)(?:\s+as\s+([A-Za-z_$][A-Za-z0-9_$]*))?", clause):
                        if orig not in ("as", "type"):
                            imports[alias or orig] = f"{target_mod}.{orig}" if "{" in clause else target_mod
            m_fn = re.match(r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)", line_text)
            if m_fn:
                fn_name = m_fn.group(1)
                symbols.append(
                    ParsedSymbol(
                        kind="Function",
                        path=rel_path,
                        qualified_name=fn_name,
                        module_name=module_name,
                        signature=line_text.strip().split("{", 1)[0].strip()[:120],
                        location={"line": idx, "column": 0, "end_line": idx, "end_column": len(line_text)},
                        content_hash=hashlib.sha256(line_text.encode("utf-8")).hexdigest(),
                        owner_qualified_name=module_name,
                    )
                )

    return ParsedFile(
        path=rel_path,
        module_name=module_name,
        tree=None,
        symbols=symbols,
        calls=[],
        relations=relations,
        imports=dict(sorted(imports.items())),
    )
