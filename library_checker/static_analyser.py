"""
static_analyser.py
------------------
Multi-file static annotation extractor.
Walks every .py file under a library directory and extracts type annotations
from all reachable scopes.

Annotation categories extracted
--------------------------------
  parameter          — function / method parameters (incl. *args, **kwargs)
  return             — function return type
  body_variable      — AnnAssign inside a function body  (x: T = ...)
  class_attribute    — AnnAssign directly in a class body (bare or valued)
  module_global      — AnnAssign at module-level
  type_alias         — old-style  NAME = Union[...] / TypeVar(...)  at module or class level
  type_comment       — legacy  # type: T  comments
  type_parameter     — PEP 695 TypeVar / ParamSpec / TypeVarTuple on functions/classes

function_name field
-------------------
Uses the FULL SCOPE PATH, combining enclosing class and function names with
"::", mirroring the scope key used by instrumenter.py:

    "HTTPConnection::__init__"
    "HTTPConnection::connect::_inner"

For class-level and module-level annotations (where there is no enclosing
function) the function_name is the enclosing class path, or "<module>".

Duplicate-prevention rules
---------------------------
* @typing.overload variants are SKIPPED; only the implementation overload
  (the last definition, which has no @overload decorator) is extracted.
* @property getter and setter both produce entries, but their parameter_name
  differs ("return" vs "value") so they do not collide.
* _walk_skip_nested is boundary-aware: it stops at *both* nested functions
  AND nested class definitions, so annotations are never attributed to the
  wrong scope.
"""

from __future__ import annotations

import ast
import json
from datetime import datetime
from pathlib import Path


# ── Type-alias keyword heuristic ─────────────────────────────────────────────

_TYPE_ALIAS_KEYWORDS = frozenset({
    "Union", "Optional", "TypeVar", "ParamSpec", "TypeVarTuple",
    "Literal", "NewType", "TypeAlias", "Annotated",
    "Tuple", "Dict", "List", "Set", "FrozenSet",
    "Callable", "ClassVar", "Final",
})


def _looks_like_type_alias(assign_node: ast.Assign) -> bool:
    """
    Return True if a bare  NAME = <expr>  looks like a type alias.
    Heuristics:
      - RHS contains a known typing keyword
      - Or the name is ALL_CAPS / CamelCase (convention)
    """
    try:
        rhs = ast.unparse(assign_node.value)
    except Exception:
        return False
    return any(kw in rhs for kw in _TYPE_ALIAS_KEYWORDS)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _unparse_annotation(node) -> str:
    if node is None:
        return "Any"
    return ast.unparse(node)


def _build_signature(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    parts: list[str] = []
    arguments = func_node.args

    for arg in arguments.posonlyargs:
        if arg.arg == "self":
            continue
        parts.append(f"{arg.arg}: {_unparse_annotation(arg.annotation)}")
    if arguments.posonlyargs:
        parts.append("/")

    for arg in arguments.args:
        if arg.arg == "self":
            continue
        parts.append(f"{arg.arg}: {_unparse_annotation(arg.annotation)}")

    if arguments.vararg:
        parts.append(f"*{arguments.vararg.arg}: {_unparse_annotation(arguments.vararg.annotation)}")

    for arg in arguments.kwonlyargs:
        if arg.arg == "self":
            continue
        parts.append(f"{arg.arg}: {_unparse_annotation(arg.annotation)}")

    if arguments.kwarg:
        parts.append(f"**{arguments.kwarg.arg}: {_unparse_annotation(arguments.kwarg.annotation)}")

    ret = _unparse_annotation(func_node.returns)
    return f"{func_node.name}({', '.join(parts)}) -> {ret}"


def _make_entry(
    *,
    parameter_name: str,
    annotation: str,
    file: str,
    line: int,
    function_name: str,
    function_signature: str,
    annotation_category: str,
    is_async: bool,
) -> dict:
    return {
        "file":                file,
        "line":                line,
        "function_name":       function_name,
        "function_signature":  function_signature,
        "parameter_name":      parameter_name,
        "annotation":          annotation,
        "annotation_category": annotation_category,
        "is_async":            is_async,
        "annotation_source":   "inline",
    }


def _is_overload(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """
    Return True if this function is decorated with @typing.overload or @overload.
    These variants carry no new type info vs the implementation signature and
    would produce duplicate entries.
    """
    for dec in func_node.decorator_list:
        name = ast.unparse(dec)
        if name in ("overload", "typing.overload", "typing_extensions.overload"):
            return True
    return False


def _property_mutator_kind(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> str | None:
    """
    Return 'setter' or 'deleter' if this function is a property setter/deleter,
    else None.

    A @property setter always returns None and its return annotation would
    duplicate the corresponding getter's return entry (same function_name, same
    parameter_name='return').  We detect it here and treat the 'value' parameter
    as a 'property_setter' annotation instead, avoiding the collision.
    """
    for dec in func_node.decorator_list:
        name = ast.unparse(dec)
        # matches @foo.setter, @foo.deleter, @property.setter, etc.
        if name.endswith(".setter"):
            return "setter"
        if name.endswith(".deleter"):
            return "deleter"
    return None


def _walk_skip_nested(node: ast.AST):
    """
    Walk all descendants of *node* but do NOT descend into nested
    FunctionDef / AsyncFunctionDef *or* ClassDef nodes.

    This ensures AnnAssign and other annotations inside a function body are
    attributed ONLY to that function, not to any outer or inner scope.
    Stopping at ClassDef prevents local-class annotations being double-counted
    here and again when the class is visited by _visit_scope.
    """
    yield node
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield from _walk_skip_nested(child)


# ── Per-file analyser ─────────────────────────────────────────────────────────

def analyse_file(source_path: Path) -> list[dict]:
    """Extract all annotation entries from a single .py file."""
    try:
        source = source_path.read_text(encoding="utf-8")
        tree   = ast.parse(source, filename=str(source_path), type_comments=True)
    except (SyntaxError, UnicodeDecodeError):
        return []

    file_str = str(source_path)
    entries: list[dict] = []

    # ── Module-level annotations ──────────────────────────────────────────────
    _visit_module_level(tree.body, file_str, entries)

    # ── Class and function scopes ─────────────────────────────────────────────
    _visit_scope(tree.body, scope_prefix="", file_str=file_str, entries=entries)

    return entries


# ── Module-level visitor ──────────────────────────────────────────────────────

def _visit_module_level(stmts: list, file_str: str, entries: list) -> None:
    """
    Extract annotations that live at the very top of a module (not inside any
    class or function).
    """
    _STUB_SIG = "<module>(...)"

    for node in stmts:
        # module-level  x: T = ...  or  x: T
        if isinstance(node, ast.AnnAssign):
            entries.append(_make_entry(
                parameter_name=ast.unparse(node.target),
                annotation=_unparse_annotation(node.annotation),
                file=file_str,
                line=node.lineno,
                function_name="<module>",
                function_signature=_STUB_SIG,
                annotation_category="module_global",
                is_async=False,
            ))

        # module-level old-style type alias: NAME = Union[...] / TypeVar(...) etc.
        elif (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and _looks_like_type_alias(node)
        ):
            entries.append(_make_entry(
                parameter_name=node.targets[0].id,
                annotation=ast.unparse(node.value),
                file=file_str,
                line=node.lineno,
                function_name="<module>",
                function_signature=_STUB_SIG,
                annotation_category="type_alias",
                is_async=False,
            ))

        # PEP 695 type alias:  type Name = ...
        elif hasattr(ast, "TypeAlias") and isinstance(node, ast.TypeAlias):
            entries.append(_make_entry(
                parameter_name=ast.unparse(node.name),
                annotation=ast.unparse(node.value),
                file=file_str,
                line=node.lineno,
                function_name="<module>",
                function_signature=_STUB_SIG,
                annotation_category="type_alias",
                is_async=False,
            ))

        # type comment on a module-level assignment:  x = ...  # type: T
        elif isinstance(node, ast.Assign):
            tc = getattr(node, "type_comment", None)
            if tc and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                entries.append(_make_entry(
                    parameter_name=node.targets[0].id,
                    annotation=tc,
                    file=file_str,
                    line=node.lineno,
                    function_name="<module>",
                    function_signature=_STUB_SIG,
                    annotation_category="type_comment",
                    is_async=False,
                ))


# ── Scope-aware recursive visitor ─────────────────────────────────────────────

def _visit_scope(
    stmts: list,
    scope_prefix: str,
    file_str: str,
    entries: list,
) -> None:
    """
    Recursively walk class and function bodies, building a full scope path.
    Handles:
      • class bodies   → class_attribute entries + recurse into methods/nested classes
      • function bodies → parameter / return / body_variable entries + recurse
    """
    for node in stmts:

        # ── Class definition ──────────────────────────────────────────────────
        if isinstance(node, ast.ClassDef):
            class_path = f"{scope_prefix}::{node.name}" if scope_prefix else node.name
            _visit_class(node, class_path=class_path, file_str=file_str, entries=entries)

        # ── Function / method definition ──────────────────────────────────────
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # Skip @overload variants — only the implementation is useful
            if _is_overload(node):
                continue
            func_path = f"{scope_prefix}::{node.name}" if scope_prefix else node.name
            _visit_function(node, func_path=func_path, file_str=file_str, entries=entries)


def _visit_class(
    node: ast.ClassDef,
    class_path: str,
    file_str: str,
    entries: list,
) -> None:
    """
    Extract class-level annotations and recurse into methods / nested classes.
    """
    _STUB_SIG = f"{class_path.rsplit('::', 1)[-1]}(...)"

    # PEP 695 class type parameters: class Box[T]:
    for tp in getattr(node, "type_params", None) or []:
        if isinstance(tp, ast.TypeVar):
            kind, ann = "TypeVar", (ast.unparse(tp.bound) if tp.bound else "Any")
        elif isinstance(tp, ast.ParamSpec):
            kind, ann = "ParamSpec", "ParamSpec"
        elif isinstance(tp, ast.TypeVarTuple):
            kind, ann = "TypeVarTuple", "TypeVarTuple"
        else:
            kind = type(tp).__name__
            ann  = kind
        entries.append(_make_entry(
            parameter_name=tp.name,
            annotation=ann,
            file=file_str,
            line=node.lineno,
            function_name=class_path,
            function_signature=_STUB_SIG,
            annotation_category=f"type_parameter ({kind})",
            is_async=False,
        ))

    for child in node.body:
        # class-level  x: T  or  x: T = value
        if isinstance(child, ast.AnnAssign):
            entries.append(_make_entry(
                parameter_name=ast.unparse(child.target),
                annotation=_unparse_annotation(child.annotation),
                file=file_str,
                line=child.lineno,
                function_name=class_path,
                function_signature=_STUB_SIG,
                annotation_category="class_attribute",
                is_async=False,
            ))

        # class-level old-style type alias: MyType = Union[...]
        elif (
            isinstance(child, ast.Assign)
            and len(child.targets) == 1
            and isinstance(child.targets[0], ast.Name)
            and _looks_like_type_alias(child)
        ):
            entries.append(_make_entry(
                parameter_name=child.targets[0].id,
                annotation=ast.unparse(child.value),
                file=file_str,
                line=child.lineno,
                function_name=class_path,
                function_signature=_STUB_SIG,
                annotation_category="type_alias",
                is_async=False,
            ))

        # type comment inside class body
        elif isinstance(child, ast.Assign):
            tc = getattr(child, "type_comment", None)
            if tc and len(child.targets) == 1 and isinstance(child.targets[0], ast.Name):
                entries.append(_make_entry(
                    parameter_name=child.targets[0].id,
                    annotation=tc,
                    file=file_str,
                    line=child.lineno,
                    function_name=class_path,
                    function_signature=_STUB_SIG,
                    annotation_category="type_comment",
                    is_async=False,
                ))

    # Recurse into methods, nested classes, etc.
    _visit_scope(node.body, scope_prefix=class_path, file_str=file_str, entries=entries)


def _visit_function(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    func_path: str,
    file_str: str,
    entries: list,
) -> None:
    """
    Extract parameter, return, and body-variable annotations for one function,
    then recurse into any nested scopes (inner functions, local classes).
    """
    is_async        = isinstance(node, ast.AsyncFunctionDef)
    signature       = _build_signature(node)
    arguments       = node.args
    mutator_kind    = _property_mutator_kind(node)  # 'setter', 'deleter', or None

    # ── Parameters ────────────────────────────────────────────────────────────
    for arg in arguments.posonlyargs:
        if arg.arg == "self":
            continue
        entries.append(_make_entry(
            parameter_name=arg.arg,
            annotation=_unparse_annotation(arg.annotation),
            file=file_str,
            line=arg.end_lineno or node.lineno,
            function_name=func_path,
            function_signature=signature,
            annotation_category="parameter",
            is_async=is_async,
        ))

    for arg in arguments.args:
        if arg.arg == "self":
            continue
        # For setters/deleters the value parameter was already emitted above
        # as property_setter; don't emit it again as a plain 'parameter'.
        if mutator_kind is not None:
            continue
        entries.append(_make_entry(
            parameter_name=arg.arg,
            annotation=_unparse_annotation(arg.annotation),
            file=file_str,
            line=arg.end_lineno or node.lineno,
            function_name=func_path,
            function_signature=signature,
            annotation_category="parameter",
            is_async=is_async,
        ))

    if arguments.vararg:
        entries.append(_make_entry(
            parameter_name=f"*{arguments.vararg.arg}",
            annotation=f"tuple[{_unparse_annotation(arguments.vararg.annotation)}, ...]",
            file=file_str,
            line=arguments.vararg.end_lineno or node.lineno,
            function_name=func_path,
            function_signature=signature,
            annotation_category="parameter",
            is_async=is_async,
        ))

    for arg in arguments.kwonlyargs:
        if arg.arg == "self":
            continue
        entries.append(_make_entry(
            parameter_name=arg.arg,
            annotation=_unparse_annotation(arg.annotation),
            file=file_str,
            line=arg.end_lineno or node.lineno,
            function_name=func_path,
            function_signature=signature,
            annotation_category="parameter",
            is_async=is_async,
        ))

    if arguments.kwarg:
        entries.append(_make_entry(
            parameter_name=f"**{arguments.kwarg.arg}",
            annotation=f"dict[str, {_unparse_annotation(arguments.kwarg.annotation)}]",
            file=file_str,
            line=arguments.kwarg.end_lineno or node.lineno,
            function_name=func_path,
            function_signature=signature,
            annotation_category="parameter",
            is_async=is_async,
        ))

    # ── Return type ───────────────────────────────────────────────────────────
    # For @property setters and deleters the return is always None and their
    # function_name collides with the getter (same name, same scope).  Instead
    # of adding a duplicate 'return' entry, emit the 'value' parameter with a
    # distinct category so the entry is still queryable.
    if mutator_kind is not None:
        # Find the 'value' parameter (first non-self argument)
        value_arg = next(
            (a for a in arguments.args if a.arg != "self"), None
        )
        if value_arg:
            entries.append(_make_entry(
                parameter_name=value_arg.arg,
                annotation=_unparse_annotation(value_arg.annotation),
                file=file_str,
                line=value_arg.end_lineno or node.lineno,
                function_name=func_path,
                function_signature=signature,
                annotation_category=f"property_{mutator_kind}",
                is_async=is_async,
            ))
        # Skip parameter loop below for self; value already handled above
    else:
        entries.append(_make_entry(
            parameter_name="return",
            annotation=_unparse_annotation(node.returns),
            file=file_str,
            line=node.lineno,
            function_name=func_path,
            function_signature=signature,
            annotation_category="return",
            is_async=is_async,
        ))

    # ── Body variables: AnnAssign inside THIS function only ───────────────────
    # _walk_skip_nested stops at nested functions AND classes, so annotations
    # from inner scopes are not attributed here.
    for child in _walk_skip_nested(node):
        if child is node:
            continue   # skip the function node itself
        if isinstance(child, ast.AnnAssign):
            entries.append(_make_entry(
                parameter_name=ast.unparse(child.target),
                annotation=_unparse_annotation(child.annotation),
                file=file_str,
                line=child.lineno,
                function_name=func_path,
                function_signature=signature,
                annotation_category="body_variable",
                is_async=is_async,
            ))
        # type comment inside function body
        elif isinstance(child, ast.Assign):
            tc = getattr(child, "type_comment", None)
            if tc and len(child.targets) == 1 and isinstance(child.targets[0], ast.Name):
                entries.append(_make_entry(
                    parameter_name=child.targets[0].id,
                    annotation=tc,
                    file=file_str,
                    line=child.lineno,
                    function_name=func_path,
                    function_signature=signature,
                    annotation_category="type_comment",
                    is_async=is_async,
                ))

    # ── PEP 695 function type parameters ─────────────────────────────────────
    for tp in getattr(node, "type_params", None) or []:
        if isinstance(tp, ast.TypeVar):
            kind, ann = "TypeVar", (ast.unparse(tp.bound) if tp.bound else "Any")
        elif isinstance(tp, ast.ParamSpec):
            kind, ann = "ParamSpec", "ParamSpec"
        elif isinstance(tp, ast.TypeVarTuple):
            kind, ann = "TypeVarTuple", "TypeVarTuple"
        else:
            kind = type(tp).__name__
            ann  = kind
        entries.append(_make_entry(
            parameter_name=tp.name,
            annotation=ann,
            file=file_str,
            line=node.lineno,
            function_name=func_path,
            function_signature=signature,
            annotation_category=f"type_parameter ({kind})",
            is_async=is_async,
        ))

    # ── Recurse into nested scopes ────────────────────────────────────────────
    _visit_scope(node.body, scope_prefix=func_path, file_str=file_str, entries=entries)


# ── Multi-file analyser ───────────────────────────────────────────────────────

def analyse_library(library_src_dir: Path) -> list[dict]:
    """
    Walk all .py files under library_src_dir and return a flat list of
    annotation entries across the whole library.
    """
    all_entries: list[dict] = []
    py_files = sorted(library_src_dir.rglob("*.py"))
    for path in py_files:
        file_entries = analyse_file(path)
        all_entries.extend(file_entries)
        print(f"  [static] {path.name:30s}  {len(file_entries):4d} annotations")
    return all_entries


# ── Writer ────────────────────────────────────────────────────────────────────

def write_log(entries: list[dict], log_file: Path, target_name: str) -> None:
    payload = {
        "metadata": {
            "generated_at":      datetime.now().isoformat(timespec="seconds"),
            "tool":              "static_analyser.py (ast-based, multi-file)",
            "analysis_type":     "static",
            "target_file":       target_name,
            "total_annotations": len(entries),
        },
        "annotations": entries,
    }
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"  [static] Wrote {len(entries)} annotations -> {log_file}")
