"""
instrumenter.py
---------------
Multi-file AST instrumentation: transforms an entire library package (A)
into an instrumented copy (A') by rewriting every .py file with _probe() calls.

Strategy
--------
1. Copy source_dir  →  output_dir  (shutil.copytree)
2. Build a _FUNC_MAP across ALL files (scope-aware, keyed by full path)
3. Write _probe_registry.py into output_dir.parent with _FUNC_MAP embedded
4. For every .py file in output_dir:
      a. Parse to AST
      b. Apply LibraryInstrumentationTransformer
      c. Inject  `from _probe_registry import _probe`  as the first import
      d. ast.unparse() back to source text and write in-place

Instrumentation points
----------------------
  • Function parameters          → _probe() statement at top of body
  • AnnAssign  (x: T = e)        → RHS wrapped:  x: T = _probe("x", e, ...)
  • Assign     (x = e)           → RHS wrapped:  x    = _probe("x", e, ...)
  • Assign     (self.x = e)      → RHS wrapped:  self.x = _probe("self.x", e, ...)
  • Assign     (obj.attr = e)    → RHS wrapped with category "attr_assign"
  • Assign     (d[k] = e)        → RHS wrapped with category "subscript_assign"
  • Assign     (a, b = e)        → post-probe each Name element (unpack_variable)
  • AugAssign  (x += e)          → probe after assignment: _probe("x", x, ...)
  • Return     (return e)        → value wrapped: return _probe("return", e, ...)
  • Yield      (yield e)         → value wrapped: yield _probe("yield", e, ...)
  • YieldFrom  (yield from e)    → iterable wrapped
  • For        (for x in ...)    → probe inserted at start of loop body
  • AsyncFor   (async for x ...) → same as For
  • With       (with X as y)     → probe inserted at start of with body
  • AsyncWith  (async with X as) → same as With
  • NamedExpr  (x := e)          → value wrapped: x := _probe("x", e, ...)

Key design
----------
The func_name argument to _probe() is the FULL SCOPE PATH, combining both
class names and function names in order, e.g.:

    "HTTPConnection::__init__"
    "HTTPConnection::connect::_inner"

This avoids sig_key collisions when two different outer contexts each contain
a nested function with the same name.  The _FUNC_MAP is built with the same
scope-aware key so lookups always match.
"""

from __future__ import annotations

import ast
import json
import shutil
from pathlib import Path


# ── Scope-aware function-map builder ──────────────────────────────────────────

def _build_func_map(source_dir: Path) -> dict[str, dict]:
    """
    Recursively scan all .py files under source_dir and build:

        "<basename>::<full_scope_path>"  →  { signature, is_async, line }

    where <full_scope_path> includes enclosing class and function names, e.g.:
        "connection.py::HTTPConnection::__init__"
        "connection.py::HTTPConnection::connect::_do_handshake"

    Using basename (not full path) for the file portion keeps the key stable
    regardless of whether we are working in source_dir or output_dir.
    """
    func_map: dict[str, dict] = {}

    def _ann(node) -> str:
        return ast.unparse(node) if node else "Any"

    def _build_sig(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
        args = node.args
        parts: list[str] = []
        for arg in args.posonlyargs:
            if arg.arg != "self":
                parts.append(f"{arg.arg}: {_ann(arg.annotation)}")
        if args.posonlyargs:
            parts.append("/")
        for arg in args.args:
            if arg.arg != "self":
                parts.append(f"{arg.arg}: {_ann(arg.annotation)}")
        if args.vararg:
            parts.append(f"*{args.vararg.arg}: {_ann(args.vararg.annotation)}")
        for arg in args.kwonlyargs:
            if arg.arg != "self":
                parts.append(f"{arg.arg}: {_ann(arg.annotation)}")
        if args.kwarg:
            parts.append(f"**{args.kwarg.arg}: {_ann(args.kwarg.annotation)}")
        ret_str = _ann(node.returns)
        return f"{node.name}({', '.join(parts)}) -> {ret_str}"

    def _visit(stmts: list, scope_prefix: str, rel: str) -> None:
        for node in stmts:
            if isinstance(node, ast.ClassDef):
                new_prefix = f"{scope_prefix}::{node.name}" if scope_prefix else node.name
                _visit(node.body, new_prefix, rel)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                new_prefix = f"{scope_prefix}::{node.name}" if scope_prefix else node.name
                key = f"{rel}::{new_prefix}"
                func_map[key] = {
                    "signature": _build_sig(node),
                    "is_async":  isinstance(node, ast.AsyncFunctionDef),
                    "line":      node.lineno,
                }
                _visit(node.body, new_prefix, rel)

    for py_file in sorted(source_dir.rglob("*.py")):
        rel = py_file.name          # basename only
        try:
            src  = py_file.read_text(encoding="utf-8")
            tree = ast.parse(src)
        except (SyntaxError, UnicodeDecodeError):
            continue
        _visit(tree.body, "", rel)

    return func_map


# ── _probe_registry.py template ───────────────────────────────────────────────

_PROBE_REGISTRY_TEMPLATE = """\
# _probe_registry.py — auto-generated by library_checker/instrumenter.py
# DO NOT EDIT

from __future__ import annotations
import json
import threading
import os
from pathlib import Path

_lock = threading.RLock()
current_test: str | None = None

# Function metadata keyed by "<basename>::<full_scope_path>"
# e.g. "connection.py::HTTPConnection::__init__"
_FUNC_MAP: dict[str, dict] = {func_map_repr}

# Store only lightweight keys in memory to reduce peak consumption by 60-70%
_test_counts: dict[tuple, int] = {{}}  # sig_key -> count of unique tests
_seen_tests: set[tuple] = set()       # (sig_key, test_name)

# Prepare log file
_out_path_str = os.environ.get("PROBE_LOG_PATH", "logs/runtime_log.jsonl")
_out_path = Path(_out_path_str)
if _out_path.suffix != ".jsonl":
    _out_path = _out_path.with_suffix(".jsonl")
_out_path.parent.mkdir(parents=True, exist_ok=True)
_log_file = _out_path.open("a", encoding="utf-8")

_total_probes = 0


def _probe(
    var_name:    str,
    value:       object,
    line:        int,
    func_name:   str,
    category:    str,
    source_file: str,
) -> object:
    global _total_probes
    try:
        actual_cls   = type(value)
        actual_type  = actual_cls.__name__
        # Capture full MRO (ancestor class names) and module — used by the
        # comparator for generic subclass checks without any library-specific
        # hardcoding.
        actual_mro    = [c.__name__ for c in actual_cls.__mro__]
        actual_module = getattr(actual_cls, "__module__", "") or ""
        # sig_key uses the full scope path (func_name may be "ClassName::method::inner")
        # so entries from identically-named functions in different scopes never collide.
        sig_key = (source_file, line, func_name, var_name, actual_type)
        seen_key = (sig_key, current_test)

        # Fast path (no lock)
        if seen_key in _seen_tests:
            return value
        if _test_counts.get(sig_key, 0) >= 10:
            return value

        val_repr = repr(value)[:120]

        with _lock:
            _total_probes += 1
            if seen_key in _seen_tests or _test_counts.get(sig_key, 0) >= 10:
                return value
                
            _seen_tests.add(seen_key)
            
            is_first_for_sig = sig_key not in _test_counts
            if current_test:
                _test_counts[sig_key] = _test_counts.get(sig_key, 0) + 1
            else:
                if is_first_for_sig:
                    _test_counts[sig_key] = 0

            basename  = Path(source_file).name
            func_meta = _FUNC_MAP.get(f"{{basename}}::{{func_name}}", {{}})
            
            entry = {{
                "file":                source_file,
                "line":                line,
                "function_name":       func_name,
                "function_signature":  func_meta.get("signature", f"{{func_name}}(...)"),
                "parameter_name":      var_name,
                "annotation":          actual_type,
                "actual_type":         actual_type,
                "actual_value":        val_repr,
                "annotation_category": category,
                "is_async":            func_meta.get("is_async", False),
                "annotation_source":   "runtime",
                "tests":               [current_test] if current_test else [],
                "type_mro":            actual_mro,
                "type_module":         actual_module,
            }}
            
            _log_file.write(json.dumps(entry) + "\\n")
            _log_file.flush()

    except Exception:
        pass
    return value


def dump(path: str) -> None:
    pass
"""


# ── AST Instrumentation Transformer ──────────────────────────────────────────

class LibraryInstrumentationTransformer(ast.NodeTransformer):
    """
    Transforms every .py file in the library with _probe() calls at all
    significant runtime-observable points.

    Scope tracking
    ~~~~~~~~~~~~~~
    _scope_stack  — ordered list of enclosing class *and* function names.
                    e.g. inside HTTPConnection.__init__ it is
                    ["HTTPConnection", "__init__"]
    _func_depth   — how many function definitions deep we are.
                    Guards that probes requiring a function context (return,
                    yield, for-loop, with-as, walrus) are only inserted
                    inside actual functions.

    _current_scope returns the full double-colon path, e.g.:
        "HTTPConnection::__init__"
        "<module>"  (when outside all functions/classes)
    """

    def __init__(self, source_file: str) -> None:
        self._source_file  = source_file
        self._scope_stack: list[str] = []   # class names + function names in order
        self._func_depth:  int       = 0    # function nesting depth
        self.probes_inserted = 0

    @property
    def _current_scope(self) -> str:
        """Full qualified scope, e.g. 'HTTPConnection::__init__'."""
        return "::".join(self._scope_stack) if self._scope_stack else "<module>"

    # ── probe node factories ───────────────────────────────────────────────────

    def _probe_expr(
        self,
        var_name:   str,
        value_node: ast.expr,
        lineno:     int,
        category:   str,
    ) -> ast.expr:
        """Return  _probe(var_name, value_node, lineno, scope, category, file)  as an expr node."""
        self.probes_inserted += 1
        call = ast.Call(
            func=ast.Name(id="_probe", ctx=ast.Load()),
            args=[
                ast.Constant(value=var_name),
                value_node,
                ast.Constant(value=lineno),
                ast.Constant(value=self._current_scope),   # full scope path
                ast.Constant(value=category),
                ast.Constant(value=self._source_file),
            ],
            keywords=[],
        )
        ast.copy_location(call, value_node)
        return call

    def _probe_stmt(
        self,
        var_name: str,
        var_ref:  ast.expr,
        lineno:   int,
        category: str,
    ) -> ast.Expr:
        """Return a standalone  _probe(...)  statement node."""
        call = self._probe_expr(var_name, var_ref, lineno, category)
        return ast.Expr(value=call)

    # ── class visitor ──────────────────────────────────────────────────────────

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:              # noqa: N802
        """Push the class name onto the scope stack while visiting class body."""
        self._scope_stack.append(node.name)
        node = self.generic_visit(node)   # recurses into class body members
        self._scope_stack.pop()
        return node

    # ── function visitors ─────────────────────────────────────────────────────

    def _visit_function(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> ast.AST:
        self._scope_stack.append(node.name)
        self._func_depth += 1

        # ── parameter probes ──────────────────────────────────────────────────
        param_probes: list[ast.stmt] = []
        args = node.args

        for arg in args.posonlyargs + args.args + args.kwonlyargs:
            if arg.arg == "self":
                continue
            param_probes.append(self._probe_stmt(
                var_name = arg.arg,
                var_ref  = ast.Name(id=arg.arg, ctx=ast.Load()),
                lineno   = arg.lineno,
                category = "parameter",
            ))

        if args.vararg:
            param_probes.append(self._probe_stmt(
                var_name = f"*{args.vararg.arg}",
                var_ref  = ast.Name(id=args.vararg.arg, ctx=ast.Load()),
                lineno   = args.vararg.lineno,
                category = "parameter",
            ))

        if args.kwarg:
            param_probes.append(self._probe_stmt(
                var_name = f"**{args.kwarg.arg}",
                var_ref  = ast.Name(id=args.kwarg.arg, ctx=ast.Load()),
                lineno   = args.kwarg.lineno,
                category = "parameter",
            ))

        # ── recurse into body ─────────────────────────────────────────────────
        new_body: list[ast.stmt] = []
        for stmt in node.body:
            result = self.visit(stmt)
            if isinstance(result, list):
                new_body.extend(result)
            elif result is not None:
                new_body.append(result)

        # Keep docstring first, then parameter probes
        has_docstring = (
            len(new_body) > 0
            and isinstance(new_body[0], ast.Expr)
            and isinstance(new_body[0].value, ast.Constant)
            and isinstance(new_body[0].value.value, str)
        )
        if has_docstring:
            node.body = [new_body[0]] + param_probes + new_body[1:]
        else:
            node.body = param_probes + new_body

        self._func_depth -= 1
        self._scope_stack.pop()
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:           # noqa: N802
        return self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST: # noqa: N802
        return self._visit_function(node)

    # ── assignment visitors ───────────────────────────────────────────────────

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:               # noqa: N802
        """x: T = expr  →  x: T = _probe("x", expr, ...)"""
        if node.value is None:
            return node
        if isinstance(node.target, ast.Name):
            node.value = self._probe_expr(
                var_name   = node.target.id,
                value_node = node.value,
                lineno     = node.lineno,
                category   = "body_variable",
            )
        return node

    def visit_Assign(self, node: ast.Assign) -> ast.AST | list[ast.AST]:    # noqa: N802
        """
        Handles four target patterns:

          x = expr          → x = _probe("x", expr, ...)           [body_variable]
          self.x = expr     → self.x = _probe("self.x", expr, ...) [attr_assign]
          obj.attr = expr   → same, attr_assign category
          d[k] = expr       → d[k] = _probe("d[k]", expr, ...)     [subscript_assign]
          a, b = expr       → a, b = expr
                               _probe("a", a, ...)                  [unpack_variable]
                               _probe("b", b, ...)
        """
        if len(node.targets) != 1:
            return node

        target = node.targets[0]
        post_probes: list[ast.stmt] = []

        if isinstance(target, ast.Name):
            # Simple assignment: x = expr
            node.value = self._probe_expr(
                var_name   = target.id,
                value_node = node.value,
                lineno     = node.lineno,
                category   = "body_variable",
            )

        elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
            # Attribute assignment: self.x = expr  /  cls.x = expr
            attr_name = f"{target.value.id}.{target.attr}"
            node.value = self._probe_expr(
                var_name   = attr_name,
                value_node = node.value,
                lineno     = node.lineno,
                category   = "attr_assign",
            )

        elif isinstance(target, ast.Subscript):
            # Subscript assignment: d[key] = expr
            try:
                var_name = ast.unparse(target)
                if len(var_name) > 60:
                    var_name = ast.unparse(target.value) + "[...]"
            except Exception:
                var_name = "subscript"
            node.value = self._probe_expr(
                var_name   = var_name,
                value_node = node.value,
                lineno     = node.lineno,
                category   = "subscript_assign",
            )

        elif isinstance(target, ast.Tuple):
            # Tuple unpacking: a, b = expr  →  post-probe each Name element
            for elt in target.elts:
                if isinstance(elt, ast.Name):
                    post_probes.append(self._probe_stmt(
                        var_name = elt.id,
                        var_ref  = ast.Name(id=elt.id, ctx=ast.Load()),
                        lineno   = node.lineno,
                        category = "unpack_variable",
                    ))

        if post_probes:
            return [node, *post_probes]
        return node

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.AST | list[ast.AST]:  # noqa: N802
        """
        x += expr  →  x += expr
                       _probe("x", x, ...)

        Probes the variable AFTER the augmented assignment to capture the new value.
        Only simple Name targets are probed (not x.attr += ...).
        """
        self.generic_visit(node)   # recurse into children first
        if isinstance(node.target, ast.Name):
            probe = self._probe_stmt(
                var_name = node.target.id,
                var_ref  = ast.Name(id=node.target.id, ctx=ast.Load()),
                lineno   = node.lineno,
                category = "augmented_assign",
            )
            return [node, probe]
        return node

    def visit_Return(self, node: ast.Return) -> ast.AST:                     # noqa: N802
        """return expr  →  return _probe("return", expr, ...)"""
        if node.value is not None and self._func_depth > 0:
            node.value = self._probe_expr(
                var_name   = "return",
                value_node = node.value,
                lineno     = node.lineno,
                category   = "return",
            )
        return node

    # ── yield visitors ────────────────────────────────────────────────────────

    def visit_Expr(self, node: ast.Expr) -> ast.AST:                         # noqa: N802
        """
        Probe yield / yield-from expressions when used as standalone statements.

          yield value       →  yield _probe("yield", value, ...)
          yield from iter   →  yield from _probe("yield_from", iter, ...)
        """
        if self._func_depth > 0:
            if isinstance(node.value, ast.Yield) and node.value.value is not None:
                node.value.value = self._probe_expr(
                    var_name   = "yield",
                    value_node = node.value.value,
                    lineno     = node.lineno,
                    category   = "yield",
                )
            elif isinstance(node.value, ast.YieldFrom) and node.value.value is not None:
                node.value.value = self._probe_expr(
                    var_name   = "yield_from",
                    value_node = node.value.value,
                    lineno     = node.lineno,
                    category   = "yield_from",
                )
        return node

    # ── loop and context-manager visitors ─────────────────────────────────────

    def visit_For(self, node: ast.For) -> ast.AST:                           # noqa: N802
        """
        for x in iterable:  →  for x in iterable:
                                    _probe("x", x, ...)   ← at start of each iteration
                                    ... body ...
        """
        node = self.generic_visit(node)   # recurse into body/orelse first
        if isinstance(node.target, ast.Name) and self._func_depth > 0:
            probe = self._probe_stmt(
                var_name = node.target.id,
                var_ref  = ast.Name(id=node.target.id, ctx=ast.Load()),
                lineno   = node.lineno,
                category = "loop_variable",
            )
            node.body.insert(0, probe)
        return node

    def visit_AsyncFor(self, node: ast.AsyncFor) -> ast.AST:                 # noqa: N802
        """Same as visit_For but for async for loops."""
        node = self.generic_visit(node)
        if isinstance(node.target, ast.Name) and self._func_depth > 0:
            probe = self._probe_stmt(
                var_name = node.target.id,
                var_ref  = ast.Name(id=node.target.id, ctx=ast.Load()),
                lineno   = node.lineno,
                category = "loop_variable",
            )
            node.body.insert(0, probe)
        return node

    def visit_With(self, node: ast.With) -> ast.AST:                         # noqa: N802
        """
        with X as y:  →  with X as y:
                              _probe("y", y, ...)   ← at start of with block
                              ... body ...
        """
        node = self.generic_visit(node)   # recurse into body first
        if self._func_depth > 0:
            probes: list[ast.stmt] = []
            for item in node.items:
                if item.optional_vars and isinstance(item.optional_vars, ast.Name):
                    probes.append(self._probe_stmt(
                        var_name = item.optional_vars.id,
                        var_ref  = ast.Name(id=item.optional_vars.id, ctx=ast.Load()),
                        lineno   = node.lineno,
                        category = "with_variable",
                    ))
            if probes:
                node.body = probes + node.body
        return node

    def visit_AsyncWith(self, node: ast.AsyncWith) -> ast.AST:               # noqa: N802
        """Same as visit_With but for async with blocks."""
        node = self.generic_visit(node)
        if self._func_depth > 0:
            probes: list[ast.stmt] = []
            for item in node.items:
                if item.optional_vars and isinstance(item.optional_vars, ast.Name):
                    probes.append(self._probe_stmt(
                        var_name = item.optional_vars.id,
                        var_ref  = ast.Name(id=item.optional_vars.id, ctx=ast.Load()),
                        lineno   = node.lineno,
                        category = "with_variable",
                    ))
            if probes:
                node.body = probes + node.body
        return node

    def visit_NamedExpr(self, node: ast.NamedExpr) -> ast.AST:               # noqa: N802
        """
        Walrus operator: (x := expr)  →  (x := _probe("x", expr, ...))
        """
        if self._func_depth > 0:
            node.value = self._probe_expr(
                var_name   = node.target.id,
                value_node = node.value,
                lineno     = node.lineno,
                category   = "walrus_variable",
            )
        return node


# ── Per-file instrumentation ──────────────────────────────────────────────────

def _instrument_file(py_file: Path) -> int:
    """
    Instrument a single .py file in-place inside _instrumented/.

    Steps:
      1. Parse the source.
      2. Apply LibraryInstrumentationTransformer.
      3. Inject `from _probe_registry import _probe` after any __future__ imports.
      4. ast.unparse() back to text and write.

    Returns number of probes inserted, or -1 if the file was skipped (e.g. syntax error).
    """
    try:
        src  = py_file.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(py_file))
    except (SyntaxError, UnicodeDecodeError) as exc:
        print(f"  [instrumenter] SKIP {py_file.name}: {exc}")
        return -1

    transformer = LibraryInstrumentationTransformer(source_file=str(py_file))
    new_tree    = transformer.visit(tree)
    ast.fix_missing_locations(new_tree)

    # Inject `from _probe_registry import _probe` after __future__ imports
    import_node = ast.ImportFrom(
        module="_probe_registry",
        names=[ast.alias(name="_probe")],
        level=0,
    )
    ast.fix_missing_locations(import_node)

    # Find insertion point: after docstring and any `from __future__ import ...`
    insert_pos = 0
    for i, stmt in enumerate(new_tree.body):
        if i == 0 and isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
            insert_pos = i + 1
            continue
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
            insert_pos = i + 1
            continue
        break

    new_tree.body.insert(insert_pos, import_node)
    ast.fix_missing_locations(new_tree)

    new_src = ast.unparse(new_tree)
    py_file.write_text(new_src, encoding="utf-8")
    return transformer.probes_inserted


# ── Main entry point ──────────────────────────────────────────────────────────

def instrument_library(
    source_dir:  Path,
    output_dir:  Path,
) -> Path:
    """
    Copy source_dir → output_dir, write _probe_registry.py, instrument all .py files.

    Returns output_dir (the instrumented package root).
    """
    # 1. Fresh copy of the library source
    if output_dir.exists():
        shutil.rmtree(output_dir)
    shutil.copytree(source_dir, output_dir)
    print(f"  [instrumenter] Copied {source_dir} -> {output_dir}")

    # 2. Build scope-aware func map from ORIGINAL source (before any transformation)
    print("  [instrumenter] Building function signature map ...")
    func_map = _build_func_map(source_dir)
    print(f"  [instrumenter] Found {len(func_map)} functions across all files")

    # 3. Write _probe_registry.py into output_dir.parent (i.e. _instrumented/)
    #    so it is importable as a top-level module via PYTHONPATH=_instrumented/
    registry_src  = _PROBE_REGISTRY_TEMPLATE.format(
        func_map_repr=repr(func_map),   # repr() gives valid Python booleans
    )
    registry_path = output_dir.parent / "_probe_registry.py"
    registry_path.write_text(registry_src, encoding="utf-8")
    print(f"  [instrumenter] Wrote _probe_registry.py -> {registry_path}")

    # 4. Instrument every .py file in the copy
    ok = skipped = 0
    total_probes_inserted = 0
    for py_file in sorted(output_dir.rglob("*.py")):
        if py_file.name == "_probe_registry.py":
            continue
        probes = _instrument_file(py_file)
        if probes >= 0:
            ok += 1
            total_probes_inserted += probes
        else:
            skipped += 1

    print(f"  [instrumenter] Instrumented {ok} files, skipped {skipped}")
    print(f"  [instrumenter] Total probe locations inserted: {total_probes_inserted}")

    stat_path = Path(f"logs/{output_dir.name}/instrumentation_stats.json")
    stat_path.parent.mkdir(parents=True, exist_ok=True)
    with stat_path.open("w", encoding="utf-8") as f:
        json.dump({"total_instrumented_locations": total_probes_inserted}, f, indent=2)

    return output_dir
