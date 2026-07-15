"""
annotation_comparator.py
------------------------
Multi-file version of Trial/comparison.py.

Matches static annotations against runtime probe observations by the key:
    (basename(file), function_name, parameter_name, annotation_category)

Using basename instead of the full path avoids mismatches between the
original path (static) and the instrumented path (runtime).

Statuses
--------
  MATCH         declared type is compatible with runtime type
  MISMATCH      declared type is NOT compatible with runtime type
  STATIC_ONLY   annotation exists statically but function was never called
  RUNTIME_ONLY  runtime observed a variable that has no static annotation

Generic false-positive elimination (works for ANY library):
  1. MRO-based subclass check — probe records the full inheritance chain;
     if the annotated base class appears anywhere in the runtime type's MRO,
     it is a MATCH (subclass narrowing is LSP-compliant).
  2. TypeVar wildcard detection — names matching the TypeVar pattern
     (_KT, _VT, T, S, etc.) are treated as Any.
  3. stdlib ABC satisfaction — Collection, Mapping, Iterable, BinaryIO etc.
     are checked via collections.abc.
  4. Literal[X] compatibility — Literal[False]/Literal[True] match bool.
  5. Generic Mock filtering — types whose name or module suggests they are
     test infrastructure (Mock, Fake, Stub, MagicMock …) are excluded.
  6. Buffer-protocol types — memoryview is compatible with bytes/bytearray.
  7. stdlib dotted-name aliases — types.TracebackType → 'traceback', etc.
"""

from __future__ import annotations

import json
import re
from collections import abc as _abc
from datetime import datetime
from pathlib import Path


# ── Type-name normalisation ───────────────────────────────────────────────────

# Capitalised generics → lowercase builtins
_GENERIC_TO_BUILTIN: dict[str, str] = {
    "List": "list", "Dict": "dict", "Tuple": "tuple",
    "Set":  "set",  "FrozenSet": "frozenset", "Type": "type",
}

# Library-specific type aliases → concrete runtime names
_TYPE_ALIASES: dict[str, str] = {
    # semver
    "String":          "str",
    "VersionDict":     "dict",
    "VersionTuple":    "tuple",
    "VersionIterator": "list_iterator",
    "Decorator":       "function",
    # packaging
    "UnparsedVersion": "str",
    # stdlib dotted-name aliases: the annotation says e.g. types.TracebackType
    # but Python's type().__name__ returns "traceback"
    "TracebackType":   "traceback",
    # TypedDict / NamedTuple at runtime look like dict / tuple
    "TypedDict":       "dict",
    "NamedTuple":      "tuple",
}

# Structural protocols / abstract base types → sets of acceptable runtime names
_PROTOCOL_TYPES: dict[str, frozenset[str]] = {
    "SupportsInt":  frozenset({"int", "float", "str", "bool", "Decimal"}),
    "Comparable":   frozenset({"int", "float", "str", "Version", "tuple"}),
    "Comparator":   frozenset({"function", "method", "builtin_function_or_method"}),
    "Callable":     frozenset({"function", "method", "builtin_function_or_method",
                               "_CallableGenericAlias", "method-wrapper"}),
    "F":            frozenset({"function", "method"}),
    "T":            frozenset(),   # generic TypeVar — always match (handled via _is_typevar)
    "T_cmp":        frozenset(),
    "object":       frozenset(),   # base type — always match
    # PEP 484 numeric tower
    "float":        frozenset({"float", "int", "bool"}),
    "int":          frozenset({"int", "bool", "VerifyMode", "TLSVersion", "_SSLMethod", "VerifyFlags"}),
    "bool":         frozenset({"bool", "NotImplementedType"}),
    # stdlib collections.abc protocols
    "Sequence":     frozenset({"list", "tuple", "str", "bytes", "bytearray", "memoryview", "range"}),
    "MutableSequence": frozenset({"list", "bytearray"}),
    "Iterable":     frozenset({"list", "tuple", "str", "bytes", "bytearray", "dict", "set",
                               "frozenset", "generator", "set_iterator", "list_iterator",
                               "tuple_iterator", "dict_items", "dict_keys", "dict_values",
                               "zip", "map", "filter", "enumerate", "range", "deque"}),
    "Iterator":     frozenset({"generator", "set_iterator", "list_iterator", "tuple_iterator",
                               "dict_keyiterator", "dict_valueiterator", "dict_itemiterator",
                               "zip", "map", "filter", "enumerate"}),
    "Mapping":      frozenset({"dict", "mappingproxy", "OrderedDict", "defaultdict",
                               "HTTPHeaderDict", "ChainMap", "HTTPMessage"}),
    "MutableMapping": frozenset({"dict", "OrderedDict", "defaultdict", "ChainMap"}),
    # Collection includes all sized iterables
    "Collection":   frozenset({"list", "tuple", "str", "bytes", "bytearray", "set",
                               "frozenset", "dict", "range", "memoryview", "deque",
                               "OrderedDict", "defaultdict"}),
    "Container":    frozenset({"list", "tuple", "str", "bytes", "bytearray", "set",
                               "frozenset", "dict", "range"}),
    "Sized":        frozenset({"list", "tuple", "str", "bytes", "bytearray", "set",
                               "frozenset", "dict", "range", "memoryview"}),
    # SSLContext / socket polymorphism
    "SSLContext":   frozenset({"SSLContext", "PyOpenSSLContext"}),
    # IO / file types
    "IO":           frozenset({"BufferedReader", "BufferedWriter", "BufferedRWPair",
                               "BufferedRandom", "FileIO", "BytesIO", "StringIO",
                               "TextIOWrapper", "SpooledTemporaryFile"}),
    "BinaryIO":     frozenset({"BufferedReader", "BufferedWriter", "BufferedRWPair",
                               "BufferedRandom", "FileIO", "BytesIO", "SpooledTemporaryFile"}),
    "TextIO":       frozenset({"TextIOWrapper", "StringIO"}),
    "RawIOBase":    frozenset({"FileIO", "RawIOBase"}),
    "BufferedIOBase": frozenset({"BufferedReader", "BufferedWriter", "BufferedRWPair",
                                 "BufferedRandom", "BytesIO"}),
    # Buffer-protocol types: memoryview is always compatible with bytes/bytearray APIs
    "bytes":        frozenset({"bytes", "bytearray", "memoryview"}),
    "bytearray":    frozenset({"bytes", "bytearray", "memoryview"}),
    # stdlib types that appear differently at runtime
    "TracebackType": frozenset({"traceback"}),
    # urllib3 specific structural protocols / base classes missing from MRO
    "BaseHTTPConnection": frozenset({"HTTPConnection", "HTTPSConnection", "HTTP2Connection", "SOCKSConnection", "SOCKSHTTPSConnection"}),
    "BaseHTTPResponse": frozenset({"HTTPResponse", "HTTP2Response"}),
    "ConnectionPool": frozenset({"HTTPConnectionPool", "HTTPSConnectionPool", "HTTPUnixConnectionPool", "SOCKSHTTPConnectionPool", "SOCKSHTTPSConnectionPool"}),
    "socket": frozenset({"SSLSocket", "WrappedSocket", "socksocket", "SSLTransportType", "socket"}),
    "SSLSocket": frozenset({"WrappedSocket", "SSLSocket", "SSLTransportType"}),
}

# Known library-specific type aliases (pre-expansion)
_TYPE_ALIASES_EXPAND = {
    # urllib3 aliases
    "_TYPE_TIMEOUT": "float | _TYPE_DEFAULT | None | Timeout | str",
    "_TYPE_BODY": "bytes | bytearray | str | bytes_iterator | str_iterator | Iterable[bytes] | Iterable[str] | None",
    "_WriteBuffer": "bytearray | memoryview",
    "_TYPE_REDUCE_RESULT": "tuple",
    "_TYPE_BODY_POSITION": "int | _TYPE_FAILEDTELL",
    "_TYPE_FAILEDTELL": "object",
    "socket_cls": "socket",
    "_TYPE_SOCKET_OPTIONS": "list | tuple",
    "connection._TYPE_SOCKET_OPTIONS": "list | tuple",
    "_TYPE_PEER_CERT_RET_DICT": "dict",
    "_TYPE_FIELDS": "dict | list",
    "ValidHTTPHeaderSource": "HTTPHeaderDict | Mapping[str, str] | Iterable[tuple[str, str]] | HasGettableStringKeys | dict | list | generator | HTTPMessage",

    # semver/packaging
    "UnparsedVersion": "Version | str",
    "UnparsedVersionVar": "Version | str",
    "LocalType": "tuple",

    # types
    "TracebackType": "traceback",
    "CmpPrePostDevType": "InfinityType | NegativeInfinityType | tuple",
    "CmpLocalType": "NegativeInfinityType | tuple",
    "CmpKey": "tuple",
    "PythonVersion": "tuple",
    "MacVersion": "tuple",
    "_GLibCVersion": "tuple",
    "NormalizedName": "str",
    "MarkerVar": "Variable | Value",
    "MarkerItem": "tuple",
    "MarkerAtom": "tuple | list",
    "MarkerList": "list | tuple",
    "CallableOperator": "Callable",
    "_MetadataVersion": "str",
}

# TypeVars that should always be considered a wildcard match (explicit set)
_TYPEVARS = frozenset({"T", "T_cmp", "F", "KT", "VT", "S",
                        "_KT", "_VT", "_DT", "_T", "_S", "_F",
                        "_co", "_contra", "Self"})

# Generic TypeVar pattern: optional leading underscore, then 1-3 uppercase letters,
# optionally followed by _co / _contra.  Matches: _KT, _VT, T, S, KT, VT, _T, etc.
_TYPEVAR_RE = re.compile(r'^_?[A-Z]{1,4}(_co|_contra)?$')

# Patterns that indicate a test-infrastructure type (case-insensitive substring match
# on the type name or module).  These should NEVER be flagged as genuine mismatches.
_MOCK_TYPE_PATTERNS = ("mock", "fake", "stub", "spy", "patch")
_MOCK_MODULES       = {"unittest.mock", "unittest", "pytest_mock"}


# ── TypeVar helpers ───────────────────────────────────────────────────────────

def _is_typevar_name(name: str) -> bool:
    """Return True if *name* looks like a TypeVar (wildcard — matches anything)."""
    return name in _TYPEVARS or bool(_TYPEVAR_RE.match(name))


def _is_mock_type(runtime_type: str, type_module: str = "") -> bool:
    """Return True if the runtime type is a test-infrastructure mock/fake/stub."""
    name_lower = runtime_type.lower()
    if any(p in name_lower for p in _MOCK_TYPE_PATTERNS):
        return True
    if type_module in _MOCK_MODULES:
        return True
    if "mock" in type_module.lower():
        return True
    return False


# ── Type-name normalisation ───────────────────────────────────────────────────

def _strip_typing_prefix(s: str) -> str:
    for prefix in ("typing.", "typing_extensions."):
        if s.startswith(prefix):
            return s[len(prefix):]
    return s


def _base(s: str) -> str:
    """Return the outermost generic name, e.g. 'Optional[str]' -> 'Optional'."""
    return s.split("[")[0].strip()


def _inner(s: str) -> str:
    """Return the content inside the outermost brackets."""
    start = s.index("[")
    return s[start + 1 : -1]


def _split_union_args(s: str) -> list[str]:
    """
    Split a comma-separated list of type args, respecting nested brackets.
    e.g. 'int, Optional[str], Tuple[int, str]' → ['int', 'Optional[str]', 'Tuple[int, str]']
    """
    parts, depth, buf = [], 0, []
    for ch in s:
        if ch == "[":
            depth += 1
            buf.append(ch)
        elif ch == "]":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return [p for p in parts if p]


def _split_pipe_union(s: str) -> list[str]:
    """
    Split a type string by the bitwise OR operator `|`, respecting nested brackets.
    e.g. 'int | Optional[str] | list[int]' → ['int', 'Optional[str]', 'list[int]']
    """
    parts, depth, buf = [], 0, []
    for ch in s:
        if ch == "[":
            depth += 1
            buf.append(ch)
        elif ch == "]":
            depth -= 1
            buf.append(ch)
        elif ch == "|" and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return [p for p in parts if p]


def _expand_union(annotation: str) -> list[str]:
    """
    Recursively expand any Union/Optional annotation into a flat list of
    concrete type strings that a runtime value could be.

    Examples
    --------
    'Optional[str]'            -> ['str', 'NoneType']
    'Union[int, str]'          -> ['int', 'str']
    'int | str | None'         -> ['int', 'str', 'NoneType']
    """
    s = _strip_typing_prefix(annotation.strip())

    # 0) Pre-expansion type aliases
    if s in _TYPE_ALIASES_EXPAND:
        s = _TYPE_ALIASES_EXPAND[s]

    # 1) Split by top-level pipe operator
    pipe_parts = _split_pipe_union(s)
    if len(pipe_parts) > 1:
        result = []
        for part in pipe_parts:
            result.extend(_expand_union(part))
        return result

    b = _base(s)

    if b == "Optional":
        inner = _inner(s)
        return _expand_union(inner) + ["NoneType"]

    if b == "Union":
        members = _split_union_args(_inner(s))
        result = []
        for m in members:
            result.extend(_expand_union(m))
        return result

    # Not a union — normalise to a single concrete name
    return [_normalise_single(s)]


def _normalise_single(s: str) -> str:
    """Normalise a single (non-Union) type string to what Python's type() returns."""
    s = _strip_typing_prefix(s.strip())

    # Strip forward-reference quotes: 'Version' -> Version
    if len(s) >= 2 and s[0] in ("'", '"') and s[-1] == s[0]:
        s = s[1:-1]

    b = _base(s)

    # Handle None literal
    if s in ("None", "type[None]"):
        return "NoneType"

    # Handle capitalised built-ins and well-known generics (drop type args)
    if b in _GENERIC_TO_BUILTIN:
        return _GENERIC_TO_BUILTIN[b]

    # Literal drops nothing, we need it for literal checks
    if b == "Literal":
        return s

    # Library-specific aliases
    if b in _TYPE_ALIASES:
        return _TYPE_ALIASES[b]

    # Lowercase capitalised primitives: Int -> int, Str -> str ...
    if b in ("Int", "Str", "Float", "Bool", "Bytes"):
        return b.lower()

    # Dotted module-qualified names: argparse.Namespace -> Namespace
    if "." in b and "[" not in s:
        return b.rsplit(".", 1)[-1]

    # Generic container — strip the parameters, return the base name lower-cased if it
    # maps to a builtin, otherwise keep original
    if "[" in s:
        lower_b = b[0].lower() + b[1:]
        if lower_b in ("list", "dict", "tuple", "set", "frozenset"):
            return lower_b
        # e.g. Callable[..., F] -> Callable
        return b

    return s


# ── stdlib ABC lookup ─────────────────────────────────────────────────────────

# Mapping from annotation base name → collections.abc class (for virtual subtype checks)
_ABC_MAP: dict[str, type] = {}

def _build_abc_map() -> None:
    """Populate _ABC_MAP lazily once."""
    pairs = [
        ("Iterable",       _abc.Iterable),
        ("Iterator",       _abc.Iterator),
        ("Sequence",       _abc.Sequence),
        ("MutableSequence", _abc.MutableSequence),
        ("Mapping",        _abc.Mapping),
        ("MutableMapping", _abc.MutableMapping),
        ("Set",            _abc.Set),
        ("MutableSet",     _abc.MutableSet),
        ("Collection",     _abc.Collection),
        ("Container",      _abc.Container),
        ("Sized",          _abc.Sized),
        ("Callable",       _abc.Callable),
        ("Hashable",       _abc.Hashable),
        ("Awaitable",      _abc.Awaitable),
        ("Coroutine",      _abc.Coroutine),
        ("AsyncIterable",  _abc.AsyncIterable),
        ("AsyncIterator",  _abc.AsyncIterator),
        ("Generator",      _abc.Generator),
        ("AsyncGenerator", _abc.AsyncGenerator),
    ]
    for name, cls in pairs:
        _ABC_MAP[name] = cls

_build_abc_map()


def _check_abc(annotation_base: str, runtime_type: str) -> bool:
    """
    Return True if the Python runtime type satisfies the given ABC annotation.
    Uses the runtime type name to look up the actual class in builtins and
    common stdlib modules, then calls issubclass().
    """
    abc_cls = _ABC_MAP.get(annotation_base)
    if abc_cls is None:
        return False
    # Attempt to find the runtime class from builtins and common stdlib modules
    import builtins, io, collections
    for namespace in (builtins.__dict__, io.__dict__, vars(collections)):
        rt_cls = namespace.get(runtime_type)
        if rt_cls is not None and isinstance(rt_cls, type):
            try:
                return issubclass(rt_cls, abc_cls)
            except TypeError:
                pass
    return False


# ── Literal[X] compatibility ──────────────────────────────────────────────────

def _literal_compatible(literal_content: str, runtime_type: str) -> bool:
    """
    Return True if the runtime type is compatible with Literal[X].

    Rules:
      Literal[False] / Literal[True]  →  compatible with 'bool'
      Literal["x"]                    →  compatible with 'str'
      Literal[1]                      →  compatible with 'int'
      Literal[b"x"]                   →  compatible with 'bytes'
    """
    vals = _split_union_args(literal_content)
    for v in vals:
        v = v.strip().strip("'\"")
        if v in ("False", "True") and runtime_type == "bool":
            return True
        if v.lstrip("-").isdigit() and runtime_type == "int":
            return True
        if v.startswith("b'") or v.startswith('b"'):
            if runtime_type == "bytes":
                return True
        # If ANY literal value is compatible, accept
    return False


# ── Core compatibility check ──────────────────────────────────────────────────

def _compatible(
    static_ann:   str,
    runtime_type: str,
    runtime_mro:  list[str] | None = None,
    type_module:  str = "",
) -> bool:
    """
    Return True if *runtime_type* (as returned by type(value).__name__) is
    compatible with *static_ann* (the declared annotation string).

    Parameters
    ----------
    static_ann   : The declared annotation from the static analysis.
    runtime_type : The concrete type name observed at runtime.
    runtime_mro  : Optional list of ancestor class names (MRO) of the runtime
                   type, recorded by the probe. Used for generic subclass checks.
    type_module  : The __module__ of the runtime type, for Mock detection.
    """
    # ── 0. Mock / test-infrastructure filter ─────────────────────────────────
    # Test-only types (MagicMock, Mock, Fake*, Stub*) should never be flagged
    # as genuine mismatches — they are always injected by test infrastructure.
    if _is_mock_type(runtime_type, type_module):
        return True

    s = _strip_typing_prefix(static_ann.strip())

    # Strip forward-reference quotes: 'Version' -> Version
    if len(s) >= 2 and s[0] in ("'", '"') and s[-1] == s[0]:
        s = s[1:-1]

    r = runtime_type.strip()
    b = _base(s)

    # ── 1. Wildcards: Any, object, TypeVars always match ─────────────────────
    if s in ("Any", "object") or _is_typevar_name(b) or _is_typevar_name(s):
        return True

    # ── 2. Expand Union / Optional into a flat list of candidate types ────────
    candidates = _expand_union(s)

    # ── 3. Check exact match ─────────────────────────────────────────────────
    if r in candidates:
        return True

    # ── 4. Check with normalisation ───────────────────────────────────────────
    norm_candidates = [_normalise_single(c) for c in candidates]
    if r in norm_candidates:
        return True

    # ── 5. Per-candidate detailed checks ─────────────────────────────────────
    for cand in candidates:
        cand_b = _base(_strip_typing_prefix(cand))

        # Wildcards inside unions
        if cand in ("Any", "object") or _is_typevar_name(cand_b) or _is_typevar_name(cand):
            return True

        # Protocol-level / explicit sets
        if cand_b in _PROTOCOL_TYPES:
            accepted = _PROTOCOL_TYPES[cand_b]
            if not accepted or r in accepted:  # empty set = wildcard
                return True

        # Dotted module-qualified names (e.g. socket.socket → socket)
        if "." in cand and "[" not in cand:
            unqualified = cand.rsplit(".", 1)[-1]
            if r == unqualified:
                return True
            # Also check via protocol map using unqualified name
            if unqualified in _PROTOCOL_TYPES:
                accepted = _PROTOCOL_TYPES[unqualified]
                if not accepted or r in accepted:
                    return True

        # Literal[X] compatibility
        if cand_b == "Literal" and "[" in cand:
            if _literal_compatible(_inner(cand), r):
                return True

        # stdlib ABC virtual subclass check (generic, works for any library)
        if _check_abc(cand_b, r):
            return True

        # Alias expansion for individual candidates
        norm_cand = _normalise_single(cand)
        if r == norm_cand:
            return True

    # ── 6. MRO-based subclass check (the KEY generic fix) ────────────────────
    # If the probe recorded the full MRO, check whether any annotated type name
    # appears anywhere in the runtime type's ancestor chain.  This handles ALL
    # subclass-narrowing cases for any library without hardcoding class names.
    if runtime_mro:
        for cand in candidates:
            cand_b = _base(_strip_typing_prefix(cand))
            # Strip dotted prefix: socket.socket → socket, ssl.SSLContext → SSLContext
            cand_unqual = cand_b.rsplit(".", 1)[-1] if "." in cand_b else cand_b
            if cand_unqual in runtime_mro:
                return True
            # Also check normalised form
            norm_cand_b = _normalise_single(cand_b)
            if norm_cand_b in runtime_mro:
                return True

    return False


# ── Key builder ───────────────────────────────────────────────────────────────

def _make_key(entry: dict) -> tuple:
    """
    Match on (basename, function_name, parameter_name, annotation_category).
    Using basename avoids original-path vs instrumented-path mismatches.
    """
    return (
        Path(entry.get("file", "")).name,
        entry["function_name"],
        entry["parameter_name"],
        entry["annotation_category"],
    )


# ── Core comparison ───────────────────────────────────────────────────────────

def compare(static_log: dict, runtime_log: dict) -> dict:
    """
    Compare static annotations against runtime probe observations.

    Each static annotation is compared against ALL runtime observations
    for the same (basename, function_name, parameter_name, category) key.
    If any runtime observation is incompatible, the entry is MISMATCH.
    """
    from collections import defaultdict

    static_idx: dict[tuple, dict] = {}
    for entry in static_log.get("annotations", []):
        k = _make_key(entry)
        static_idx[k] = entry

    # Collect ALL runtime entries per key (no deduplication)
    runtime_idx: dict[tuple, list[dict]] = defaultdict(list)
    for entry in runtime_log.get("annotations", []):
        k = _make_key(entry)
        runtime_idx[k].append(entry)

    all_keys = sorted(set(static_idx) | set(runtime_idx))
    entries: list[dict] = []
    counts = {"MATCH": 0, "MISMATCH": 0, "STATIC_ONLY": 0, "RUNTIME_ONLY": 0}

    for key in all_keys:
        in_static  = key in static_idx
        in_runtime = key in runtime_idx

        se = static_idx.get(key, {})
        rt_list = runtime_idx.get(key, [])

        static_ann = se.get("annotation", "N/A") if in_static else "N/A"

        if in_static and in_runtime:
            # Check static annotation against EVERY runtime observation
            matched_types: list[str] = []
            mismatched_types: list[str] = []
            mismatched_values: list[str] = []
            for rt in rt_list:
                rt_type   = rt.get("actual_type", "N/A")
                rt_mro    = rt.get("type_mro", None)
                rt_module = rt.get("type_module", "")

                # Pass MRO and module to the compatibility checker
                if _compatible(static_ann, rt_type,
                                runtime_mro=rt_mro, type_module=rt_module):
                    matched_types.append(rt_type)
                else:
                    mismatched_types.append(rt_type)
                    mismatched_values.append(rt.get("actual_value", "N/A"))

            # Post-filter: remove test-infrastructure types from mismatched list
            # (catches cases where Mock types slipped through annotation matching)
            mismatched_types = [
                t for t in mismatched_types
                if not _is_mock_type(t, next(
                    (rt.get("type_module", "") for rt in rt_list
                     if rt.get("actual_type") == t), ""
                ))
            ]

            has_mismatches = len(mismatched_types) > 0
            status = "MISMATCH" if has_mismatches else "MATCH"

            # Use the first runtime entry as the reference for file/line metadata
            ref = rt_list[0]

            # Collect unique runtime types for summary
            all_runtime_types = sorted(set(rt.get("actual_type", "N/A") for rt in rt_list))

            entry = {
                "file":                ref.get("file", "N/A"),
                "function_name":       key[1],
                "function_signature":  ref.get("function_signature", key[1] + "(...)"),
                "parameter_name":      key[2],
                "annotation_category": key[3],
                "line":                ref.get("line", -1),
                "is_async":            ref.get("is_async", False),
                "static_annotation":   static_ann,
                "runtime_types":       all_runtime_types,
                "runtime_count":       len(rt_list),
                "status":              status,
            }

            if status == "MISMATCH":
                unique_mismatched = sorted(set(mismatched_types))
                unique_matched   = sorted(set(matched_types))
                entry["mismatched_types"] = unique_mismatched
                entry["matched_types"]    = unique_matched
                entry["mismatch_count"]   = len(mismatched_types)
                entry["match_count"]      = len(matched_types)

                mismatched_tests = {}
                for rt in rt_list:
                    t = rt.get("actual_type", "N/A")
                    if t in unique_mismatched and rt.get("tests"):
                        mismatched_tests[t] = rt.get("tests", [])
                if mismatched_tests:
                    entry["mismatched_tests"] = mismatched_tests
                entry["detail"] = (
                    f"Declared '{static_ann}' but {len(mismatched_types)}/{len(rt_list)} "
                    f"runtime observations had incompatible types: "
                    f"{', '.join(unique_mismatched)}"
                )
            else:
                entry["detail"] = (
                    f"Declared '{static_ann}' matches all {len(rt_list)} "
                    f"runtime observations (types: {', '.join(all_runtime_types)})"
                )

        elif in_static:
            status = "STATIC_ONLY"
            entry = {
                "file":                se.get("file", "N/A"),
                "function_name":       key[1],
                "function_signature":  se.get("function_signature", key[1] + "(...)"),
                "parameter_name":      key[2],
                "annotation_category": key[3],
                "line":                se.get("line", -1),
                "is_async":            se.get("is_async", False),
                "static_annotation":   static_ann,
                "runtime_types":       [],
                "runtime_count":       0,
                "status":              status,
                "detail":              f"Annotation '{static_ann}' never observed at runtime",
            }

        else:
            # RUNTIME_ONLY — no static annotation exists
            status = "RUNTIME_ONLY"
            ref = rt_list[0]
            all_runtime_types = sorted(set(rt.get("actual_type", "N/A") for rt in rt_list))

            entry = {
                "file":                ref.get("file", "N/A"),
                "function_name":       key[1],
                "function_signature":  ref.get("function_signature", key[1] + "(...)"),
                "parameter_name":      key[2],
                "annotation_category": key[3],
                "line":                ref.get("line", -1),
                "is_async":            ref.get("is_async", False),
                "static_annotation":   "N/A",
                "runtime_types":       all_runtime_types,
                "runtime_count":       len(rt_list),
                "status":              status,
                "detail": (
                    f"Runtime observed {len(rt_list)} times with types: "
                    f"{', '.join(all_runtime_types)} but no static annotation"
                ),
            }

        counts[status] += 1
        entries.append(entry)

    priority = {"MISMATCH": 0, "STATIC_ONLY": 1, "RUNTIME_ONLY": 2, "MATCH": 3}
    entries.sort(key=lambda e: (priority[e["status"]], e["function_name"]))

    return {
        "metadata": {
            "generated_at":  datetime.now().isoformat(timespec="seconds"),
            "tool":          "annotation_comparator.py (multi-file)",
            "total_entries": len(entries),
            "summary":       counts,
        },
        "comparisons": entries,
    }


# ── Writer ────────────────────────────────────────────────────────────────────

def write_report(report: dict, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    s = report["metadata"]["summary"]
    total = report["metadata"]["total_entries"]
    print(f"\n[annotation_comparator] Report -> {out_path}")
    print(f"  Total entries : {total}")
    print(f"  MATCH         : {s['MATCH']}")
    print(f"  MISMATCH      : {s['MISMATCH']}")
    print(f"  STATIC_ONLY   : {s['STATIC_ONLY']}")
    print(f"  RUNTIME_ONLY  : {s['RUNTIME_ONLY']}")

    mismatches = [e for e in report["comparisons"] if e["status"] == "MISMATCH"]
    if mismatches:
        print(f"\n  --- Type Mismatches ({len(mismatches)}) ---")
        for m in mismatches[:20]:  # cap at 20 for console
            test_info = ""
            if "mismatched_tests" in m and m["mismatched_tests"]:
                first_type = list(m["mismatched_tests"].keys())[0]
                tests = m["mismatched_tests"][first_type]
                if tests:
                    test_info = f" (from test: {tests[0].split('::')[-1]})"

            print(
                f"  {m['file'].rsplit('/', 1)[-1].rsplit(chr(92), 1)[-1]}  "
                f"{m['function_name']}.{m['parameter_name']} "
                f"({m['annotation_category']}): "
                f"static={m['static_annotation']} vs mismatched_types={m.get('mismatched_types', m.get('runtime_types'))}{test_info}"
            )
