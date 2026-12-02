#!/usr/bin/env python3
"""ModelDesk lint rules checker.

Usage:
    python3 scripts/lint_rules.py            # exit 0 = pass, 1 = violations
    python3 scripts/lint_rules.py --report   # human-readable summary

Rules are registered in REGISTRY and can be imported by tests via
importlib.util.spec_from_file_location.
"""
import ast
import json
import os
import re
import sys
import tokenize
from datetime import date
from pathlib import Path

# ── Constants ────────────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
BASELINE_PATH = SCRIPT_DIR / "rules-baseline.json"
CLAUDE_MD_PATH = REPO_ROOT / "CLAUDE.md"
TODAY = date.today()

# R1 exists for one specific bug: user-facing copy that asserts the *current
# host* is a Mac without consulting the platform. Verified against the three
# historical commits (9b12b67, e85bcba, 8be0ee6) — every line they had to fix
# matches R1_PATTERN. Not every mention of Mac is that bug: naming macOS as a
# capability ("the Muse bridge only works on macOS, Linux is unsupported") is
# accurate on any host, and a platform id -> label map ("darwin" -> "macOS")
# is the source of truth rather than an assumption, so both are exempt below.
R1_PATTERN = re.compile(r"(?<![A-Za-z])Mac(?![a-z])|(?<![A-Za-z])macOS(?![A-Za-z])")
R1_EXCLUDE_PATTERN = re.compile(r"仅在|只在|不支持|不是\s*Mac|非\s*macOS")
R1_GUARD_PATTERN = re.compile(r"is_macos|machine_label|isMacos|machine\.|platform")
R1_EXEMPT_FILES = {
    "frontend/src/machine.js",        # the label table is the source of truth
    "frontend/src/fleet-state.js",    # platform id -> display name map
    "backend/platform_support.py",    # defines machine_label() itself
}

# R5 backend all-import SCC ratchet (reduced from 56 / 49 to 40 / 36).
R5_MAX_SCC_ALL = 40
R5_MAX_SCC_TOP = 36

# R6 atomic JSON write exemptions: legacy upstream conversation store only.
R6_ATOMIC_JSON_EXEMPT_FILES = {
    "backend/storage.py",
}


def _r1_guarded(source_lines, lineno):
    """A line that already consults the platform is allowed to name it."""
    if not source_lines or not (1 <= lineno <= len(source_lines)):
        return False
    return bool(R1_GUARD_PATTERN.search(source_lines[lineno - 1]))


# ── Helpers ──────────────────────────────────────────────────────────

def _load_baseline():
    """Return dict mapping (rule, file, fingerprint) -> entry."""
    if not BASELINE_PATH.exists():
        return {}
    with open(BASELINE_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    result = {}
    for entry in data.get("entries", []):
        key = (entry["rule"], entry["file"], entry["fingerprint"])
        result[key] = entry
    return result


def _walk_backend_py(exclude_tests=False, exclude_platform_support=False):
    """Yield relative paths of .py files under backend/."""
    backend_dir = REPO_ROOT / "backend"
    if not backend_dir.is_dir():
        return
    for root, dirs, files in os.walk(backend_dir):
        dirs[:] = sorted(dirs)
        for fn in sorted(files):
            if not fn.endswith(".py"):
                continue
            if exclude_tests and fn.startswith("test_"):
                continue
            if exclude_platform_support and fn == "platform_support.py":
                continue
            yield os.path.relpath(os.path.join(root, fn), REPO_ROOT)


def _walk_frontend_src(exclude_tests=True):
    """Yield relative paths of .js/.jsx files under frontend/src/."""
    src_dir = REPO_ROOT / "frontend" / "src"
    if not src_dir.is_dir():
        return
    for root, dirs, files in os.walk(src_dir):
        dirs[:] = sorted(dirs)
        # Skip test directories
        if exclude_tests:
            dirs[:] = [d for d in dirs if d != "tests" and d != "__tests__"]
        for fn in sorted(files):
            if not (fn.endswith(".js") or fn.endswith(".jsx")):
                continue
            if exclude_tests and fn.endswith(".test.js"):
                continue
            yield os.path.relpath(os.path.join(root, fn), REPO_ROOT)


def _is_docstring(node, parent):
    """Check if an Expr(Constant str) is a docstring (first stmt in body)."""
    if isinstance(parent, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        if hasattr(parent, "body") and len(parent.body) > 0 and parent.body[0] is node:
            return True
    return False


def _extract_py_string_literals(filepath):
    """Extract (lineno, text) from Python file, skipping docstrings."""
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            source = f.read()
        tree = ast.parse(source, filename=str(filepath))
    except (SyntaxError, UnicodeDecodeError):
        return []

    results = []

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.parents = []

        def generic_visit(self, node):
            self.parents.append(node)
            for child in ast.iter_child_nodes(node):
                self.visit(child)
            self.parents.pop()

        def visit_Constant(self, node):
            if isinstance(node.value, str):
                parent = self.parents[-1] if self.parents else None
                grandparent = self.parents[-2] if len(self.parents) >= 2 else None
                if parent and isinstance(parent, ast.Expr) and grandparent and _is_docstring(parent, grandparent):
                    return
                results.append((node.lineno, node.value))

        def visit_JoinedStr(self, node):
            for val in node.values:
                if isinstance(val, ast.Constant) and isinstance(val.value, str):
                    results.append((val.lineno, val.value))

    v = Visitor()
    v.visit(tree)
    return results


def _strip_js_comments(source):
    """Remove // and /* */ comments from JS source, respecting strings."""
    result = []
    i = 0
    n = len(source)
    in_str = None
    while i < n:
        c = source[i]
        if in_str:
            result.append(c)
            if c == "\\" and i + 1 < n:
                result.append(source[i + 1])
                i += 2
                continue
            if c == in_str:
                in_str = None
            i += 1
        else:
            if c in ('"', "'", "`"):
                in_str = c
                result.append(c)
                i += 1
            elif c == "/" and i + 1 < n and source[i + 1] == "/":
                while i < n and source[i] != "\n":
                    i += 1
            elif c == "/" and i + 1 < n and source[i + 1] == "*":
                i += 2
                while i < n - 1 and not (source[i] == "*" and source[i + 1] == "/"):
                    i += 1
                i += 2
            else:
                result.append(c)
                i += 1
    return "".join(result)


def _extract_js_strings(source):
    """Extract (lineno, text) from comment-stripped JS/JSX source."""
    results = []
    line_num = 1
    i = 0
    n = len(source)
    while i < n:
        c = source[i]
        if c == "\n":
            line_num += 1
            i += 1
        elif c in ('"', "'"):
            quote = c
            i += 1
            content = []
            while i < n and source[i] != quote:
                if source[i] == "\\" and i + 1 < n:
                    content.append(source[i + 1])
                    i += 2
                else:
                    if source[i] == "\n":
                        line_num += 1
                    content.append(source[i])
                    i += 1
            if i < n:
                i += 1  # skip closing quote
            results.append((line_num, "".join(content)))
        elif c == "`":
            i += 1
            content = []
            depth = 0
            while i < n:
                if source[i] == "\\" and i + 1 < n:
                    content.append(source[i + 1])
                    i += 2
                    continue
                if source[i] == "`" and depth == 0:
                    i += 1
                    break
                if source[i] == "$" and i + 1 < n and source[i + 1] == "{":
                    depth += 1
                    content.append(source[i])
                    i += 1
                elif source[i] == "}" and depth > 0:
                    depth -= 1
                    content.append(source[i])
                    i += 1
                else:
                    if source[i] == "\n":
                        line_num += 1
                    content.append(source[i])
                    i += 1
            results.append((line_num, "".join(content)))
        else:
            i += 1
    return results


# ── Rule Implementations ─────────────────────────────────────────────

def check_r1(baseline=None):
    """R1 platform-copy: detect Mac/macOS in user-facing string literals.

    Ratchet: only flag hits NOT in baseline. Report shrink opportunities.
    Returns (violations, shrink_list).
    """
    if baseline is None:
        baseline = _load_baseline()

    violations = []
    current_hits = {}  # (file, fingerprint) -> lineno

    # Backend scan
    for relpath in _walk_backend_py(exclude_tests=True, exclude_platform_support=True):
        if relpath in R1_EXEMPT_FILES:
            continue
        filepath = REPO_ROOT / relpath
        literals = _extract_py_string_literals(filepath)
        for lineno, text in literals:
            if not R1_PATTERN.search(text) or R1_EXCLUDE_PATTERN.search(text):
                continue
            fp = text.strip()
            key = ("R1", relpath, fp)
            current_hits[(relpath, fp)] = lineno
            if key not in baseline:
                violations.append(
                    f"R1 {relpath}:{lineno} — "
                    f"文案断言当前主机是 Mac「{fp[:60]}」；"
                    f"修复：改用 backend/platform_support.py 的 machine_label()"
                )

    # Frontend scan
    for relpath in _walk_frontend_src(exclude_tests=True):
        filepath = REPO_ROOT / relpath
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                source = f.read()
        except (UnicodeDecodeError, OSError):
            continue
        stripped = _strip_js_comments(source)
        source_lines = stripped.split("\n")
        strings = _extract_js_strings(stripped)
        for lineno, text in strings:
            if not R1_PATTERN.search(text) or R1_EXCLUDE_PATTERN.search(text):
                continue
            if relpath in R1_EXEMPT_FILES or _r1_guarded(source_lines, lineno):
                continue
            fp = text.strip()
            key = ("R1", relpath, fp)
            current_hits[(relpath, fp)] = lineno
            if key not in baseline:
                violations.append(
                    f"R1 {relpath}:{lineno} — "
                    f"文案断言当前主机是 Mac「{fp[:60]}」；"
                    f"修复：用 machineInfo() 的 label，或改成中性文案『运行 ModelDesk 的这台电脑』"
                )

    # Detect shrink: baseline entries that no longer exist in code
    shrink = []
    r1_baseline_entries = {k for k in baseline if k[0] == "R1"}
    current_keys = {("R1", relpath, fp) for relpath, fp in current_hits}
    for key in sorted(r1_baseline_entries - current_keys):
        shrink.append(
            f"SHRINK R1 {key[1]} — baseline 条目「{key[2][:60]}」已不在代码中，可从 baseline 删除"
        )

    return violations, shrink


def check_r2():
    """R2 bare-suppression: every suppression comment needs reason + expires.

    Zero tolerance: any suppression without valid reason=... expires=YYYY-MM-DD
    (where expires >= today) is a violation.

    Only flags actual suppression directives in comments, not mentions inside
    string literals or docstrings.
    """
    violations = []

    suppression_re = re.compile(
        r"eslint-disable|@ts-ignore|@ts-expect-error|#\s*noqa|#\s*type:\s*ignore|pylint:\s*disable"
    )

    # Extract reason and expires values from suppression comment text.
    # Strategy: find reason= and capture until next keyword or EOL;
    # then validate that captured text has non-whitespace content.
    reason_raw_pat = re.compile(r"reason\s*=\s*(.*?)\s*(?:expires\b|$)")
    expires_pat = re.compile(r"expires\s*=\s*(\d{4}-\d{2}-\d{2})")

    def _py_comment_lines(filepath):
        """Yield (lineno, comment_text) for real Python comments only."""
        try:
            with tokenize.open(filepath) as source:
                for token in tokenize.generate_tokens(source.readline):
                    if token.type == tokenize.COMMENT:
                        yield token.start[0], token.string
        except (OSError, UnicodeDecodeError, SyntaxError, tokenize.TokenError):
            return

    def _js_comment_lines(filepath):
        """Yield (lineno, comment_text) for JS/JSX comments only."""
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                source = f.read()
        except (UnicodeDecodeError, OSError):
            return
        lines = source.split("\n")
        i = 0
        n = len(source)
        line_num = 1
        in_str = None
        while i < n:
            c = source[i]
            if in_str:
                if c == "\\" and i + 1 < n:
                    i += 2
                    continue
                if c == "\n":
                    line_num += 1
                if c == in_str:
                    in_str = None
                i += 1
            else:
                if c in ('"', "'", "`"):
                    in_str = c
                    i += 1
                elif c == "/" and i + 1 < n and source[i + 1] == "/":
                    # Single-line comment - capture it
                    end = source.find("\n", i)
                    if end == -1:
                        end = n
                    yield (line_num, source[i:end])
                    i = end
                elif c == "/" and i + 1 < n and source[i + 1] == "*":
                    # Block comment - capture it
                    end = source.find("*/", i + 2)
                    if end == -1:
                        end = n
                    else:
                        end += 2
                    comment_text = source[i:end]
                    # May span multiple lines; report on start line
                    yield (line_num, comment_text)
                    newlines = comment_text.count("\n")
                    line_num += newlines
                    i = end
                elif c == "\n":
                    line_num += 1
                    i += 1
                else:
                    i += 1

    def _check_suppression(text, relpath, lineno):
        """Check a comment text for suppression directives."""
        if not suppression_re.search(text):
            return
        has_reason = False
        has_valid_expires = False
        rm = reason_raw_pat.search(text)
        if rm and rm.group(1).strip():
            has_reason = True
        em = expires_pat.search(text)
        if em:
            try:
                exp_date = date.fromisoformat(em.group(1))
                if exp_date >= TODAY:
                    has_valid_expires = True
            except ValueError:
                pass

        if not has_reason or not has_valid_expires:
            issues = []
            if not has_reason:
                issues.append("缺少 reason=<非空文本>")
            if not has_valid_expires:
                issues.append("缺少有效 expires=YYYY-MM-DD（需 >= 今天）")
            violations.append(
                f"R2 {relpath}:{lineno} — "
                f"抑制注释不完整：{'; '.join(issues)}；"
                f"修复：补 reason=... expires=...，或按 pstack 原则删抑制修真错"
            )

    # Scan Python files: only check actual comments, not string literals
    py_scopes = []
    for relpath in _walk_backend_py(exclude_tests=False):
        py_scopes.append(relpath)
    for fn in sorted(os.listdir(SCRIPT_DIR)):
        if fn.endswith(".py"):
            py_scopes.append(os.path.relpath(SCRIPT_DIR / fn, REPO_ROOT))

    for relpath in py_scopes:
        filepath = REPO_ROOT / relpath
        for lineno, comment_text in _py_comment_lines(filepath):
            _check_suppression(comment_text, relpath, lineno)

    # Scan JS/JSX files: only check actual comments
    for relpath in _walk_frontend_src(exclude_tests=True):
        filepath = REPO_ROOT / relpath
        for lineno, comment_text in _js_comment_lines(filepath):
            _check_suppression(comment_text, relpath, lineno)

    # Scan desktop/*.cjs: only check actual comments
    desktop_dir = REPO_ROOT / "desktop"
    if desktop_dir.is_dir():
        for fn in sorted(os.listdir(desktop_dir)):
            if fn.endswith(".cjs"):
                relpath = os.path.relpath(desktop_dir / fn, REPO_ROOT)
                filepath = REPO_ROOT / relpath
                for lineno, comment_text in _js_comment_lines(filepath):
                    _check_suppression(comment_text, relpath, lineno)

    return violations


def check_r3():
    """R3 return-arity: detect functions returning tuples of varying lengths.

    Zero tolerance: if a function directly returns tuples of different sizes,
    that's a violation. Evaluate each function in its own lexical scope.
    """
    violations = []

    for relpath in _walk_backend_py(exclude_tests=True):
        filepath = REPO_ROOT / relpath
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                source = f.read()
            tree = ast.parse(source, filename=str(filepath))
        except (SyntaxError, UnicodeDecodeError):
            continue

        def _collect_return_arities(node):
            """Collect tuple arities of direct return statements in a function."""
            arities = set()
            for child in ast.iter_child_nodes(node):
                # Skip nested functions, lambdas, classes
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                    continue
                if isinstance(child, ast.Return):
                    if child.value is not None:
                        if isinstance(child.value, ast.Tuple):
                            arities.add(len(child.value.elts))
                # Recurse into non-function bodies (if/for/while/try/etc.)
                if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                    arities.update(_collect_return_arities(child))
            return arities

        class FuncVisitor(ast.NodeVisitor):
            def _visit_func(self, node):
                name = node.name
                arities = _collect_return_arities(node)
                if len(arities) > 1:
                    violations.append(
                        f"R3 {relpath}:{node.lineno} — "
                        f"函数 {name}() 返回元组长度不一致 {sorted(arities)}；"
                        f"修复：统一为单一返回形状（推荐具名 tuple 或 dict），禁止调用方按索引猜"
                    )
                # Each nested function gets its own independent return contract.
                self.generic_visit(node)

            def visit_FunctionDef(self, node):
                self._visit_func(node)

            def visit_AsyncFunctionDef(self, node):
                self._visit_func(node)

        FuncVisitor().visit(tree)

    return violations


def check_r4():
    """R4 rule-table: CLAUDE.md rule table must match REGISTRY bidirectionally."""
    violations = []

    # Read CLAUDE.md and extract rule ids from the enforcement table
    if not CLAUDE_MD_PATH.exists():
        violations.append(
            "R4 CLAUDE.md — 文件不存在；修复：创建 CLAUDE.md 并添加规则执行表"
        )
        return violations

    with open(CLAUDE_MD_PATH, "r", encoding="utf-8") as f:
        content = f.read()

    # Find the rule enforcement table section
    # Look for table rows like | R1 | ... | ... |
    table_rule_ids = set()
    in_table = False
    for line in content.split("\n"):
        stripped = line.strip()
        if "Rule Enforcement" in line or "规则执行表" in line:
            in_table = True
            continue
        if in_table and stripped.startswith("|"):
            # Parse first column as rule id
            cols = [c.strip() for c in stripped.split("|")]
            # cols[0] is empty (before first |), cols[1] is rule id
            if len(cols) >= 2:
                rule_id = cols[1].strip()
                if rule_id and rule_id != "规则 id" and not rule_id.startswith("---"):
                    table_rule_ids.add(rule_id)
        elif in_table and not stripped.startswith("|") and stripped:
            # Left the table section
            if not stripped.startswith("#"):
                continue
            break

    registry_ids = set(REGISTRY.keys())

    # Table has code but no implementation
    for rid in sorted(table_rule_ids - registry_ids):
        violations.append(
            f"R4 CLAUDE.md — 规则表有 {rid} 但 linter 无实现；"
            f"修复：在 lint_rules.py 注册 {rid} 实现，或从表中移除"
        )

    # Implementation exists but not in table
    for rid in sorted(registry_ids - table_rule_ids):
        violations.append(
            f"R4 CLAUDE.md — linter 有 {rid} 实现但规则表未列出；"
            f"修复：在 CLAUDE.md 规则表补一行 {rid}"
        )

    return violations


def _tarjan_sccs(nodes, adj):
    """Return strongly connected components sorted by descending size."""
    index = 0
    indices = {}
    lowlink = {}
    stack = []
    on_stack = set()
    sccs = []

    def strongconnect(v):
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(adj.get(v, ())):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(sorted(comp))

    for v in sorted(nodes):
        if v not in indices:
            strongconnect(v)
    return sorted(sccs, key=lambda comp: (-len(comp), comp))


def _backend_import_sccs(include_subdirs=True):
    """Compute full-AST (including function-local lazy imports) Tarjan SCCs."""
    backend_dir = REPO_ROOT / "backend"
    if not backend_dir.is_dir():
        return 0, []

    mods = {}
    for root, dirs, files in os.walk(backend_dir):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        if not include_subdirs and Path(root) != backend_dir:
            dirs[:] = []
            continue
        for fn in sorted(files):
            if not fn.endswith(".py") or fn.startswith("test_"):
                continue
            path = Path(root) / fn
            rel = path.relative_to(REPO_ROOT).with_suffix("")
            parts = list(rel.parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            mods[".".join(parts)] = path

    if not mods:
        return 0, []

    mod_set = set(mods)
    adj = {mod: set() for mod in mods}
    for mod, path in mods.items():
        pkg_parts = mod.split(".") if path.name == "__init__.py" else mod.split(".")[:-1]
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError, OSError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name
                    if name in mod_set and name != mod:
                        adj[mod].add(name)
                    else:
                        parts = name.split(".")
                        for cut in range(len(parts) - 1, 0, -1):
                            cand = ".".join(parts[:cut])
                            if cand in mod_set and cand != mod:
                                adj[mod].add(cand)
                                break
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    trim = len(pkg_parts) - (node.level - 1)
                    if trim < 0:
                        continue
                    base = pkg_parts[:trim]
                    if node.module:
                        base = base + node.module.split(".")
                else:
                    if not node.module:
                        continue
                    base = node.module.split(".")
                base_mod = ".".join(base)
                if base_mod in mod_set and base_mod != mod:
                    adj[mod].add(base_mod)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    cand = f"{base_mod}.{alias.name}" if base_mod else alias.name
                    if cand in mod_set and cand != mod:
                        adj[mod].add(cand)

    all_sccs = _tarjan_sccs(mods.keys(), adj)
    nontrivial = [comp for comp in all_sccs if len(comp) > 1]
    max_size = len(all_sccs[0]) if all_sccs else 0
    return max_size, nontrivial


def check_r5(max_scc_all=None, max_scc_top=None):
    """R5 backend-scc: ratchet max full-AST Tarjan SCC size across backend/."""
    limit_all = R5_MAX_SCC_ALL if max_scc_all is None else max_scc_all
    limit_top = R5_MAX_SCC_TOP if max_scc_top is None else max_scc_top
    violations = []

    all_max, all_sccs = _backend_import_sccs(include_subdirs=True)
    if all_max > limit_all:
        sample = ", ".join(all_sccs[0][:6]) if all_sccs else ""
        violations.append(
            f"R5 backend/**/*.py — 全量 AST（含函数内延迟导入）最大循环依赖 SCC 为 {all_max} 个模块，"
            f"超过上限 {limit_all}（含 {sample} 等）；修复：通过依赖反转或抽离纯叶子模块打破回边"
        )

    top_max, top_sccs = _backend_import_sccs(include_subdirs=False)
    if top_max > limit_top:
        sample = ", ".join(top_sccs[0][:6]) if top_sccs else ""
        violations.append(
            f"R5 backend/*.py — 顶层目录全量 AST 最大循环依赖 SCC 为 {top_max} 个模块，"
            f"超过上限 {limit_top}（含 {sample} 等）；修复：打破新增的跨模块回边"
        )

    return violations


def _is_write_mode_const(node):
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and any(
        flag in node.value for flag in ("w", "a", "x", "+")
    )


def _is_bare_write_open(node):
    """Return True for bare open(..., 'w'...) or path.open('w'...) calls."""
    if not isinstance(node, ast.Call):
        return False
    mode_arg = None
    if isinstance(node.func, ast.Name) and node.func.id == "open":
        if len(node.args) >= 2:
            mode_arg = node.args[1]
        else:
            for kw in node.keywords:
                if kw.arg == "mode":
                    mode_arg = kw.value
                    break
    elif isinstance(node.func, ast.Attribute) and node.func.attr == "open":
        if isinstance(node.func.value, ast.Name) and node.func.value.id == "os":
            return False
        if len(node.args) >= 1:
            mode_arg = node.args[0]
        else:
            for kw in node.keywords:
                if kw.arg == "mode":
                    mode_arg = kw.value
                    break
    else:
        return False
    return _is_write_mode_const(mode_arg)


def _json_dump_fp_arg(node):
    """If node is json.dump(...), return its fp argument node; else None."""
    if not isinstance(node, ast.Call):
        return None
    if not (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "dump"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "json"
    ):
        return None
    if len(node.args) >= 2:
        return node.args[1]
    for kw in node.keywords:
        if kw.arg == "fp":
            return kw.value
    return None


def _has_underscore_key_filter(node):
    """Return True if AST node contains a negated .startswith('_') guard."""
    for child in ast.walk(node):
        if isinstance(child, ast.UnaryOp) and isinstance(child.op, ast.Not):
            operand = child.operand
            if (
                isinstance(operand, ast.Call)
                and isinstance(operand.func, ast.Attribute)
                and operand.func.attr == "startswith"
                and operand.args
                and isinstance(operand.args[0], ast.Constant)
                and operand.args[0].value == "_"
            ):
                return True
    return False


def _called_local_names(node):
    names = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            if isinstance(child.func, ast.Name):
                names.add(child.func.id)
            elif isinstance(child.func, ast.Attribute):
                names.add(child.func.attr)
    return names


def check_r6():
    """R6 storage-and-dto: forbid bare non-atomic json.dump(..., open(..., 'w'))
    in backend/*.py (exempting documented legacy backend/storage.py) AND enforce
    that backend/workbench.py list_jobs filters '_'-prefixed internal keys.
    """
    violations = []
    backend_dir = REPO_ROOT / "backend"
    if not backend_dir.is_dir():
        return violations

    # 1. Non-atomic json.dump(..., open(..., 'w')) check across backend/*.py
    for fn in sorted(os.listdir(backend_dir)):
        if not fn.endswith(".py") or fn.startswith("test_"):
            continue
        filepath = backend_dir / fn
        if not filepath.is_file():
            continue
        relpath = os.path.relpath(filepath, REPO_ROOT)
        if relpath in R6_ATOMIC_JSON_EXEMPT_FILES:
            continue
        try:
            tree = ast.parse(filepath.read_text(encoding="utf-8"), filename=str(filepath))
        except (SyntaxError, UnicodeDecodeError, OSError):
            continue

        class BareJsonDumpVisitor(ast.NodeVisitor):
            def __init__(self):
                self.scopes = [set()]

            def _is_bare_var(self, name):
                return any(name in scope for scope in reversed(self.scopes))

            def visit_FunctionDef(self, node):
                self.scopes.append(set())
                self.generic_visit(node)
                self.scopes.pop()

            def visit_AsyncFunctionDef(self, node):
                self.scopes.append(set())
                self.generic_visit(node)
                self.scopes.pop()

            def visit_Assign(self, node):
                if _is_bare_write_open(node.value):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            self.scopes[-1].add(target.id)
                self.generic_visit(node)

            def visit_With(self, node):
                added = []
                for item in node.items:
                    if _is_bare_write_open(item.context_expr) and isinstance(item.optional_vars, ast.Name):
                        self.scopes[-1].add(item.optional_vars.id)
                        added.append(item.optional_vars.id)
                for stmt in node.body:
                    self.visit(stmt)
                for name in added:
                    self.scopes[-1].discard(name)

            def visit_Call(self, node):
                fp = _json_dump_fp_arg(node)
                if fp is not None and (
                    _is_bare_write_open(fp)
                    or (isinstance(fp, ast.Name) and self._is_bare_var(fp.id))
                ):
                    violations.append(
                        f"R6 {relpath}:{node.lineno} — 禁止非原子 json.dump(..., open(..., 'w')) 写入；"
                        f"修复：改用 backend/execution_store.py 的 save_json() 或 tempfile + os.replace"
                    )
                self.generic_visit(node)

        BareJsonDumpVisitor().visit(tree)

    # 2. workbench.list_jobs must filter '_'-prefixed internal keys
    workbench_path = backend_dir / "workbench.py"
    if workbench_path.is_file():
        try:
            wb_tree = ast.parse(workbench_path.read_text(encoding="utf-8"), filename=str(workbench_path))
        except (SyntaxError, UnicodeDecodeError, OSError):
            wb_tree = None
        if wb_tree is not None:
            top_funcs = {
                node.name: node
                for node in wb_tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            list_jobs_fn = top_funcs.get("list_jobs")
            if list_jobs_fn is None:
                violations.append(
                    "R6 backend/workbench.py — 未找到 list_jobs()，无法校验 `_` 前缀内部键过滤"
                )
            else:
                direct_ok = _has_underscore_key_filter(list_jobs_fn)
                calls = _called_local_names(list_jobs_fn)
                helper_ok = False
                if "public_job_summary" in calls:
                    if "public_job_summary" not in top_funcs:
                        # Imported or external helper named public_job_summary(...)
                        helper_ok = True
                    else:
                        # Transitive check over local helper functions called by public_job_summary
                        visited = set()
                        queue = ["public_job_summary"]
                        while queue:
                            fname = queue.pop()
                            if fname in visited or fname not in top_funcs:
                                continue
                            visited.add(fname)
                            fn_node = top_funcs[fname]
                            if _has_underscore_key_filter(fn_node):
                                helper_ok = True
                                break
                            queue.extend(_called_local_names(fn_node) - visited)
                if not (direct_ok or helper_ok):
                    violations.append(
                        f"R6 backend/workbench.py:{list_jobs_fn.lineno} — "
                        f"list_jobs() 未过滤 `_` 前缀内部键（可能泄漏 _skill_snapshots 等内部状态）；"
                        f"修复：通过 public_job_summary(job) 投影或显式过滤 `not key.startswith('_')`"
                    )

    return violations


# ── Registry ─────────────────────────────────────────────────────────

REGISTRY = {
    "R1": check_r1,
    "R2": check_r2,
    "R3": check_r3,
    "R4": check_r4,
    "R5": check_r5,
    "R6": check_r6,
}


# ── Main ─────────────────────────────────────────────────────────────

def main():
    report_mode = "--report" in sys.argv

    all_violations = []
    r1_shrink = []
    baseline = _load_baseline()
    r1_baseline_count = sum(1 for k in baseline if k[0] == "R1")

    for rule_id, checker in sorted(REGISTRY.items()):
        if rule_id == "R1":
            viols, shrink = checker(baseline)
            all_violations.extend(viols)
            r1_shrink = shrink
        else:
            viols = checker()
            all_violations.extend(viols)

    # Count R1 hits the same way check_r1 does — raw pattern matches minus the
    # documented exemptions. Counting raw matches here reported 18 while only 6
    # were actionable, which reads like missing violations that do not exist.
    r1_current_hits = 0
    for relpath_info in _walk_backend_py(exclude_tests=True, exclude_platform_support=True):
        if relpath_info in R1_EXEMPT_FILES:
            continue
        filepath = REPO_ROOT / relpath_info
        literals = _extract_py_string_literals(filepath)
        for _, text in literals:
            if R1_PATTERN.search(text) and not R1_EXCLUDE_PATTERN.search(text):
                r1_current_hits += 1
    for relpath_info in _walk_frontend_src(exclude_tests=True):
        if relpath_info in R1_EXEMPT_FILES:
            continue
        filepath = REPO_ROOT / relpath_info
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                source = f.read()
        except (UnicodeDecodeError, OSError):
            continue
        stripped = _strip_js_comments(source)
        source_lines = stripped.split("\n")
        strings = _extract_js_strings(stripped)
        for lineno, text in strings:
            if not R1_PATTERN.search(text) or R1_EXCLUDE_PATTERN.search(text):
                continue
            if _r1_guarded(source_lines, lineno):
                continue
            r1_current_hits += 1

    # Print violations
    for v in all_violations:
        print(v)

    if report_mode:
        print()
        print("=" * 60)
        print("Lint Rules Report")
        print("=" * 60)
        print(f"R1 baseline 收录数: {r1_baseline_count}")
        print(f"R1 当前命中数:     {r1_current_hits}")
        print(f"R1 新增违规数:     {sum(1 for v in all_violations if v.startswith('R1 '))}")
        print(f"R1 shrink 可收缩:  {len(r1_shrink)}")
        if r1_shrink:
            print()
            print("Shrink 清单（baseline 条目已不在代码中，可安全删除）:")
            for s in r1_shrink:
                print(f"  {s}")
        print()
        print(f"R2 违规数: {sum(1 for v in all_violations if v.startswith('R2 '))}")
        print(f"R3 违规数: {sum(1 for v in all_violations if v.startswith('R3 '))}")
        print(f"R4 违规数: {sum(1 for v in all_violations if v.startswith('R4 '))}")
        r5_all_max, _ = _backend_import_sccs(include_subdirs=True)
        r5_top_max, _ = _backend_import_sccs(include_subdirs=False)
        print(f"R5 最大 SCC (backend/**/*.py): {r5_all_max} / 上限 {R5_MAX_SCC_ALL}")
        print(f"R5 最大 SCC (backend/*.py):    {r5_top_max} / 上限 {R5_MAX_SCC_TOP}")
        print(f"R5 违规数: {sum(1 for v in all_violations if v.startswith('R5 '))}")
        print(f"R6 违规数: {sum(1 for v in all_violations if v.startswith('R6 '))}")
        print(f"总违规数:  {len(all_violations)}")

    sys.exit(1 if all_violations else 0)


if __name__ == "__main__":
    main()
