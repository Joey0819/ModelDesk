"""Tests for lint rules checker.

Uses importlib to load scripts/lint_rules.py by path (no __init__.py needed).
All fixtures use real historical failure cases to prove each rule catches issues.
Only standard library; no network access.
"""
import ast
import importlib.util
import json
import os
import sys
import tempfile
import textwrap
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

# Load lint_rules module by path
_SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "lint_rules.py"
_spec = importlib.util.spec_from_file_location("lint_rules", _SCRIPT_PATH)
lint_rules = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lint_rules)


class TestR1PlatformCopy(unittest.TestCase):
    """R1: detect Mac/macOS in user-facing string literals with ratchet baseline."""

    def test_real_backend_hit_detected(self):
        """Real文案『模型连接只能在这台 Mac 的 ModelDesk 中管理』must be caught.

        The sentence is kept here as a fixture rather than read back from
        model_connections.py: that file has since been migrated to
        machine_label(), and a rule test that only passes while the bug is still
        in the tree fails the moment somebody fixes the bug. The historical
        literal is the evidence that matters, so it lives in the test.
        """
        historical = 'raise HTTPException(403, "模型连接只能在这台 Mac 的 ModelDesk 中管理")'
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".py",
            dir=str(lint_rules.REPO_ROOT / "backend"), delete=False,
        ) as f:
            f.write(historical + "\n")
            tmpname = f.name
        try:
            literals = lint_rules._extract_py_string_literals(Path(tmpname))
            mac_strings = [t for _, t in literals if lint_rules.R1_PATTERN.search(t)]
            found = any("模型连接只能在这台 Mac 的 ModelDesk 中管理" in s for s in mac_strings)
            self.assertTrue(
                found,
                "R1 failed to flag the real historical sentence; "
                f"extracted literals were {mac_strings}",
            )
        finally:
            os.unlink(tmpname)

    def test_migrated_production_copy_uses_machine_label(self):
        """The sentence above is historical: production code must not carry it."""
        filepath = lint_rules.REPO_ROOT / "backend" / "model_connections.py"
        if not filepath.exists():
            self.skipTest("model_connections.py not present")
        source = filepath.read_text(encoding="utf-8")
        self.assertNotIn(
            "模型连接只能在这台 Mac 的 ModelDesk 中管理",
            source,
            "model_connections.py regressed to hardcoded Mac copy; use machine_label()",
        )

    def test_neutral_text_not_flagged(self):
        """Neutral text『运行 ModelDesk 的这台电脑』should NOT match R1 pattern."""
        neutral = "运行 ModelDesk 的这台电脑"
        match = lint_rules.R1_PATTERN.search(neutral)
        self.assertIsNone(match, f"Neutral text should not match R1 pattern, got: {match}")

    def test_baseline_match_passes(self):
        """A hit that exists in baseline should NOT produce a violation."""
        baseline = {
            ("R1", "backend/fake.py", "这台 Mac 上的服务"): {"rule": "R1"}
        }
        # Create a temp file with the matching string
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", dir=str(lint_rules.REPO_ROOT / "backend"), delete=False) as f:
            f.write('x = "这台 Mac 上的服务"\n')
            tmpname = f.name
        try:
            relpath = os.path.relpath(tmpname, lint_rules.REPO_ROOT)
            baseline_key = ("R1", relpath, "这台 Mac 上的服务")
            baseline[baseline_key] = {"rule": "R1"}
            viols, shrink = lint_rules.check_r1(baseline)
            new_viols = [v for v in viols if relpath in v]
            self.assertEqual(len(new_viols), 0, f"Baseline match should pass, got: {new_viols}")
        finally:
            os.unlink(tmpname)

    def test_shrink_reported_not_failure(self):
        """When baseline has entry but code doesn't, report shrink without failure."""
        # Build a baseline that covers ALL current real hits plus one phantom entry
        full_baseline = {}
        # Scan real code to build complete baseline
        # Build the baseline the same way check_r1 decides what is a hit, so
        # exempted capability statements are not mistaken for shrink candidates.
        for relpath in lint_rules._walk_backend_py(exclude_tests=True, exclude_platform_support=True):
            if relpath in lint_rules.R1_EXEMPT_FILES:
                continue
            filepath = lint_rules.REPO_ROOT / relpath
            literals = lint_rules._extract_py_string_literals(filepath)
            for _, text in literals:
                if not lint_rules.R1_PATTERN.search(text):
                    continue
                if lint_rules.R1_EXCLUDE_PATTERN.search(text):
                    continue
                fp = text.strip()
                full_baseline[("R1", relpath, fp)] = {"rule": "R1"}
        for relpath in lint_rules._walk_frontend_src(exclude_tests=True):
            if relpath in lint_rules.R1_EXEMPT_FILES:
                continue
            filepath = lint_rules.REPO_ROOT / relpath
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    source = f.read()
            except (UnicodeDecodeError, OSError):
                continue
            stripped = lint_rules._strip_js_comments(source)
            source_lines = stripped.split("\n")
            strings = lint_rules._extract_js_strings(stripped)
            for lineno, text in strings:
                if not lint_rules.R1_PATTERN.search(text):
                    continue
                if lint_rules.R1_EXCLUDE_PATTERN.search(text):
                    continue
                if lint_rules._r1_guarded(source_lines, lineno):
                    continue
                fp = text.strip()
                full_baseline[("R1", relpath, fp)] = {"rule": "R1"}
        # Add phantom entry that doesn't exist in code
        full_baseline[("R1", "backend/nonexistent_removed.py", "旧的 Mac 文案")] = {"rule": "R1"}
        viols, shrink = lint_rules.check_r1(full_baseline)
        self.assertEqual(len(viols), 0, f"Shrink should not produce violations, got: {viols[:3]}")
        self.assertGreater(len(shrink), 0, "Should report at least one shrink entry")
        named = [s for s in shrink if "nonexistent_removed.py" in s]
        self.assertTrue(named, f"Shrink should name the phantom file, got: {shrink[:3]}")

    def test_new_violation_without_baseline(self):
        """New Mac string NOT in baseline must be flagged as violation."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", dir=str(lint_rules.REPO_ROOT / "backend"), delete=False) as f:
            f.write('msg = "请在这台 Mac 操作"\n')
            tmpname = f.name
        try:
            relpath = os.path.relpath(tmpname, lint_rules.REPO_ROOT)
            viols, shrink = lint_rules.check_r1(baseline={})
            new_viols = [v for v in viols if relpath in v]
            self.assertGreater(len(new_viols), 0, "New Mac string should be flagged")
            self.assertIn("machine_label", new_viols[0], "Error must mention machine_label() fix")
        finally:
            os.unlink(tmpname)


class TestR2BareSuppression(unittest.TestCase):
    """R2: every suppression comment needs a reason and valid expiry."""

    def test_only_actual_python_comments_count_even_across_multiline_strings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scripts = root / 'scripts'
            scripts.mkdir()
            (scripts / 'sample.py').write_text('examples = """\n# noqa\n"""  # noqa\n')
            with patch.object(lint_rules, 'REPO_ROOT', root), patch.object(lint_rules, 'SCRIPT_DIR', scripts):
                violations = lint_rules.check_r2()
            self.assertEqual(len(violations), 1)
            self.assertIn('scripts/sample.py:3 ', violations[0])

    def test_valid_suppression_passes(self):
        """Suppression with reason=... expires=2099-01-01 should pass."""
        line = '# noqa reason=legacy API expires=2099-01-01'
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", dir=str(lint_rules.REPO_ROOT / "backend"), delete=False) as f:
            f.write(f'{line}\nx = 1\n')
            tmpname = f.name
        try:
            relpath = os.path.relpath(tmpname, lint_rules.REPO_ROOT)
            with patch.object(lint_rules, '_walk_backend_py', return_value=[relpath]):
                with patch.object(lint_rules, '_walk_frontend_src', return_value=[]):
                    viols = lint_rules.check_r2()
            file_viols = [v for v in viols if relpath in v]
            self.assertEqual(len(file_viols), 0, f"Valid suppression should pass, got: {file_viols}")
        finally:
            os.unlink(tmpname)

    def test_bare_eslint_disable_flagged(self):
        """Bare eslint-disable without reason/expires must be flagged."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", dir=str(lint_rules.REPO_ROOT / "backend"), delete=False) as f:
            # Write as actual Python comment, not string literal
            f.write('# eslint-disable next-line\nx = 1\n')
            tmpname = f.name
        try:
            relpath = os.path.relpath(tmpname, lint_rules.REPO_ROOT)
            with patch.object(lint_rules, '_walk_backend_py', side_effect=lambda *a, **kw: [relpath]):
                with patch.object(lint_rules, '_walk_frontend_src', return_value=[]):
                    viols = lint_rules.check_r2()
            file_viols = [v for v in viols if relpath in v]
            self.assertGreater(len(file_viols), 0, "Bare eslint-disable should be flagged")
            self.assertIn("reason", file_viols[0], "Error must mention missing reason")
        finally:
            os.unlink(tmpname)

    def test_empty_reason_flagged(self):
        """reason= (empty) must be flagged."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", dir=str(lint_rules.REPO_ROOT / "backend"), delete=False) as f:
            # Write as actual Python comment with empty reason
            f.write('# noqa reason= expires=2099-01-01\nx = 1\n')
            tmpname = f.name
        try:
            relpath = os.path.relpath(tmpname, lint_rules.REPO_ROOT)
            with patch.object(lint_rules, '_walk_backend_py', side_effect=lambda *a, **kw: [relpath]):
                with patch.object(lint_rules, '_walk_frontend_src', return_value=[]):
                    viols = lint_rules.check_r2()
            file_viols = [v for v in viols if relpath in v]
            self.assertGreater(len(file_viols), 0, "Empty reason should be flagged")
        finally:
            os.unlink(tmpname)

    def test_expired_date_flagged(self):
        """expires=2020-01-01 (past) must be flagged."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", dir=str(lint_rules.REPO_ROOT / "backend"), delete=False) as f:
            f.write('# type: ignore reason=legacy expires=2020-01-01\nx = 1\n')
            tmpname = f.name
        try:
            relpath = os.path.relpath(tmpname, lint_rules.REPO_ROOT)
            with patch.object(lint_rules, '_walk_backend_py', side_effect=lambda *a, **kw: [relpath]):
                with patch.object(lint_rules, '_walk_frontend_src', return_value=[]):
                    viols = lint_rules.check_r2()
            file_viols = [v for v in viols if relpath in v]
            self.assertGreater(len(file_viols), 0, "Expired date should be flagged")
            self.assertIn("expires", file_viols[0], "Error must mention expires issue")
        finally:
            os.unlink(tmpname)


class TestR3ReturnArity(unittest.TestCase):
    """R3: detect functions returning tuples of varying lengths."""

    def test_nested_function_is_checked_independently(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'backend').mkdir()
            (root / 'backend' / 'sample.py').write_text(textwrap.dedent("""\
                def outer():
                    async def inner(flag):
                        if flag:
                            return (1, 2)
                        return (1, 2, 3)
                    return inner
                """))
            with patch.object(lint_rules, 'REPO_ROOT', root):
                violations = lint_rules.check_r3()
            self.assertEqual(len(violations), 1)
            self.assertIn('inner()', violations[0])

    def test_mixed_arity_flagged(self):
        """Function returning (a,b) and (a,b,c) must be flagged."""
        source = textwrap.dedent('''\
            def process(flag):
                if flag:
                    return (1, 2)
                else:
                    return (1, 2, 3)
        ''')
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", dir=str(lint_rules.REPO_ROOT / "backend"), delete=False) as f:
            f.write(source)
            tmpname = f.name
        try:
            relpath = os.path.relpath(tmpname, lint_rules.REPO_ROOT)
            orig_walk = lint_rules._walk_backend_py
            with patch.object(lint_rules, '_walk_backend_py', return_value=[relpath]):
                viols = lint_rules.check_r3()
            file_viols = [v for v in viols if relpath in v]
            self.assertGreater(len(file_viols), 0, "Mixed arity should be flagged")
            self.assertIn("process", file_viols[0], "Error must name the function")
        finally:
            os.unlink(tmpname)

    def test_uniform_arity_passes(self):
        """Function always returning 2-tuple should pass."""
        source = textwrap.dedent('''\
            def get_pair(x):
                if x > 0:
                    return (x, x*2)
                return (0, 0)
        ''')
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", dir=str(lint_rules.REPO_ROOT / "backend"), delete=False) as f:
            f.write(source)
            tmpname = f.name
        try:
            relpath = os.path.relpath(tmpname, lint_rules.REPO_ROOT)
            with patch.object(lint_rules, '_walk_backend_py', return_value=[relpath]):
                viols = lint_rules.check_r3()
            file_viols = [v for v in viols if relpath in v]
            self.assertEqual(len(file_viols), 0, f"Uniform arity should pass, got: {file_viols}")
        finally:
            os.unlink(tmpname)

    def test_none_and_single_pass(self):
        """Mixing bare return / return None / single value should pass."""
        source = textwrap.dedent('''\
            def maybe(x):
                if x is None:
                    return
                if x < 0:
                    return None
                return x
        ''')
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", dir=str(lint_rules.REPO_ROOT / "backend"), delete=False) as f:
            f.write(source)
            tmpname = f.name
        try:
            relpath = os.path.relpath(tmpname, lint_rules.REPO_ROOT)
            with patch.object(lint_rules, '_walk_backend_py', return_value=[relpath]):
                viols = lint_rules.check_r3()
            file_viols = [v for v in viols if relpath in v]
            self.assertEqual(len(file_viols), 0, f"Non-tuple returns should pass, got: {file_viols}")
        finally:
            os.unlink(tmpname)

    def test_nested_function_not_counted(self):
        """Nested function with different arity should not cause parent to fail."""
        source = textwrap.dedent('''\
            def outer(x):
                def inner(y):
                    return (y, y+1, y+2)
                return (x, inner(x))
        ''')
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", dir=str(lint_rules.REPO_ROOT / "backend"), delete=False) as f:
            f.write(source)
            tmpname = f.name
        try:
            relpath = os.path.relpath(tmpname, lint_rules.REPO_ROOT)
            with patch.object(lint_rules, '_walk_backend_py', return_value=[relpath]):
                viols = lint_rules.check_r3()
            file_viols = [v for v in viols if "outer" in v and relpath in v]
            self.assertEqual(len(file_viols), 0, f"Nested func arity should not affect parent, got: {file_viols}")
        finally:
            os.unlink(tmpname)


class TestR4RuleTable(unittest.TestCase):
    """R4: CLAUDE.md rule table must match REGISTRY bidirectionally."""

    def test_table_has_unimplemented_rule(self):
        """Table lists R9 but REGISTRY has no R9 → violation."""
        fake_content = textwrap.dedent('''\
            ## Rule Enforcement / 规则执行表
            | 规则 id | 拦什么 | 执行者 |
            |---------|--------|--------|
            | R1 | platform-copy | scripts/lint_rules.py |
            | R9 | phantom rule | scripts/lint_rules.py |
        ''')
        with patch.object(lint_rules, 'CLAUDE_MD_PATH') as mock_path:
            mock_path.exists.return_value = True
            m = unittest.mock.mock_open(read_data=fake_content)
            with patch('builtins.open', m):
                viols = lint_rules.check_r4()
        r9_viols = [v for v in viols if 'R9' in v]
        self.assertGreater(len(r9_viols), 0, "Unimplemented R9 in table should be flagged")
        self.assertIn("linter 无实现", r9_viols[0], "Error must mention missing implementation")

    def test_impl_missing_from_table(self):
        """REGISTRY has R5 but table doesn't list it → violation."""
        fake_content = textwrap.dedent('''\
            ## Rule Enforcement / 规则执行表
            | 规则 id | 拦什么 | 执行者 |
            |---------|--------|--------|
            | R1 | platform-copy | scripts/lint_rules.py |
        ''')
        # Temporarily add R5 to registry
        original_registry = dict(lint_rules.REGISTRY)
        lint_rules.REGISTRY["R5"] = lambda: []
        try:
            with patch.object(lint_rules, 'CLAUDE_MD_PATH') as mock_path:
                mock_path.exists.return_value = True
                m = unittest.mock.mock_open(read_data=fake_content)
                with patch('builtins.open', m):
                    viols = lint_rules.check_r4()
            r5_viols = [v for v in viols if 'R5' in v]
            self.assertGreater(len(r5_viols), 0, "R5 impl without table entry should be flagged")
            self.assertIn("规则表未列出", r5_viols[0], "Error must mention missing table entry")
        finally:
            lint_rules.REGISTRY.clear()
            lint_rules.REGISTRY.update(original_registry)

    def test_matching_table_passes(self):
        """When table and REGISTRY match exactly, no violations."""
        # Build table content from actual REGISTRY
        rows = "\n".join(
            f"| {rid} | desc | scripts/lint_rules.py |"
            for rid in sorted(lint_rules.REGISTRY.keys())
        )
        fake_content = f"## Rule Enforcement / 规则执行表\n| 规则 id | 拦什么 | 执行者 |\n|---------|--------|--------|\n{rows}\n"
        with patch.object(lint_rules, 'CLAUDE_MD_PATH') as mock_path:
            mock_path.exists.return_value = True
            m = unittest.mock.mock_open(read_data=fake_content)
            with patch('builtins.open', m):
                viols = lint_rules.check_r4()
        self.assertEqual(len(viols), 0, f"Matching table should pass, got: {viols}")


class TestR5BackendScc(unittest.TestCase):
    """R5: full-AST (including function-local lazy imports) Tarjan SCC ratchet."""

    def test_function_local_lazy_import_cycle_fails_ratchet(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "backend"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("")
            (pkg / "a.py").write_text("def f():\n    from .b import g\n    return g()\n")
            (pkg / "b.py").write_text("def g():\n    from .c import h\n    return h()\n")
            (pkg / "c.py").write_text("def h():\n    from .a import f\n    return f()\n")
            with patch.object(lint_rules, "REPO_ROOT", root):
                viols = lint_rules.check_r5(max_scc_all=2, max_scc_top=2)
        self.assertEqual(len(viols), 2, f"Expected both all and top-level SCC violations, got: {viols}")
        self.assertTrue(all(v.startswith("R5 ") and "3 个模块" in v for v in viols))

    def test_acyclic_modules_pass_ratchet(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "backend"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("")
            (pkg / "leaf.py").write_text("VALUE = 1\n")
            (pkg / "mid.py").write_text("from .leaf import VALUE\n")
            (pkg / "top.py").write_text("def run():\n    from .mid import VALUE\n    return VALUE\n")
            with patch.object(lint_rules, "REPO_ROOT", root):
                viols = lint_rules.check_r5(max_scc_all=2, max_scc_top=2)
        self.assertEqual(viols, [])

    def test_real_backend_passes_reduced_ratchet(self):
        all_max, _ = lint_rules._backend_import_sccs(include_subdirs=True)
        top_max, _ = lint_rules._backend_import_sccs(include_subdirs=False)
        self.assertLess(lint_rules.R5_MAX_SCC_ALL, 56)
        self.assertLessEqual(all_max, lint_rules.R5_MAX_SCC_ALL)
        self.assertLessEqual(top_max, lint_rules.R5_MAX_SCC_TOP)
        self.assertEqual(lint_rules.check_r5(), [])


class TestR6StorageAndDto(unittest.TestCase):
    """R6: atomic JSON persistence in backend/*.py and '_'-key filtering in workbench.list_jobs."""

    def test_bare_json_dump_open_write_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "backend"
            pkg.mkdir()
            (pkg / "unsafe.py").write_text(textwrap.dedent("""\
                import json
                from pathlib import Path

                def write_inline(path, data):
                    json.dump(data, open(path, "w"))

                def write_ctx(path, data):
                    with open(path, "w", encoding="utf-8") as handle:
                        json.dump(data, handle)

                def write_path_open(path, data):
                    with Path(path).open("w") as handle:
                        json.dump(data, handle)
            """))
            with patch.object(lint_rules, "REPO_ROOT", root):
                viols = lint_rules.check_r6()
        self.assertEqual(len(viols), 3, f"Expected all 3 bare json.dump writes flagged, got: {viols}")
        self.assertTrue(all("backend/unsafe.py:" in v for v in viols))

    def test_zero_exemptions_rejects_storage_py_and_atomic_write_passes(self):
        self.assertEqual(lint_rules.R6_ATOMIC_JSON_EXEMPT_FILES, frozenset())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "backend"
            pkg.mkdir()
            (pkg / "storage.py").write_text(textwrap.dedent("""\
                import json
                def save(path, data):
                    with open(path, "w") as f:
                        json.dump(data, f)
            """))
            (pkg / "safe_store.py").write_text(textwrap.dedent("""\
                import json, os, tempfile
                def save_fd(path, data):
                    fd, tmp_name = tempfile.mkstemp(dir=".")
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump(data, f)
                    os.replace(tmp_name, path)
                def save_named(data):
                    with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
                        json.dump(data, f)
            """))
            with patch.object(lint_rules, "REPO_ROOT", root):
                viols = lint_rules.check_r6()
        self.assertEqual(len(viols), 1, f"Re-added non-atomic backend/storage.py must be caught, got: {viols}")
        self.assertIn("backend/storage.py:4", viols[0])

    def test_pre_fix_list_jobs_leaking_underscore_keys_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "backend"
            pkg.mkdir()
            (pkg / "workbench.py").write_text(textwrap.dedent("""\
                async def list_jobs(project_id=None):
                    jobs = []
                    return [{k: v for k, v in job.items() if k not in {"events", "result"}} for job in jobs]
            """))
            with patch.object(lint_rules, "REPO_ROOT", root):
                viols = lint_rules.check_r6()
        self.assertEqual(len(viols), 1, f"Pre-fix list_jobs must be caught, got: {viols}")
        self.assertIn("list_jobs()", viols[0])

    def test_list_jobs_filtering_underscore_keys_or_public_job_summary_passes(self):
        samples = [
            textwrap.dedent("""\
                async def list_jobs(project_id=None):
                    jobs = []
                    return [{k: v for k, v in job.items() if not k.startswith("_")} for job in jobs]
            """),
            textwrap.dedent("""\
                async def list_jobs(project_id=None):
                    jobs = []
                    return [public_job_summary(job) for job in jobs]
            """),
            textwrap.dedent("""\
                def _strip(value):
                    return {k: v for k, v in value.items() if not str(k).startswith("_")}
                def public_job_summary(job):
                    return _strip(job)
                async def list_jobs(project_id=None):
                    return [public_job_summary(job) for job in []]
            """),
        ]
        for idx, code in enumerate(samples):
            with self.subTest(sample=idx), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pkg = root / "backend"
                pkg.mkdir()
                (pkg / "workbench.py").write_text(code)
                with patch.object(lint_rules, "REPO_ROOT", root):
                    viols = lint_rules.check_r6()
                self.assertEqual(viols, [], f"Sample {idx} should pass R6, got: {viols}")

        # A local public_job_summary that forgets to filter '_'-keys must still be caught.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "backend"
            pkg.mkdir()
            (pkg / "workbench.py").write_text(textwrap.dedent("""\
                def public_job_summary(job):
                    return {k: v for k, v in job.items() if k != "events"}
                async def list_jobs(project_id=None):
                    return [public_job_summary(job) for job in []]
            """))
            with patch.object(lint_rules, "REPO_ROOT", root):
                viols = lint_rules.check_r6()
        self.assertEqual(len(viols), 1, f"Broken local public_job_summary must be caught, got: {viols}")


if __name__ == "__main__":
    unittest.main()
