# PythonTypeMismatch

A tool that **detects type annotation mismatches** in Python libraries by comparing statically declared type annotations against actual runtime types observed during test execution.

> *"Do the type annotations in this library actually match what happens at runtime?"*

Static type checkers like **mypy** trust annotations — they can't tell you when an annotation is **wrong**. PythonTypeMismatch fills that gap by instrumenting your code, running your tests, and reporting every place where declared types diverge from observed behavior.

---

## How It Works

The pipeline operates in **6 automated steps**:

```
Source Code (.py files)
        │
        ▼
┌────────────────────────┐
│  ① Static Analysis     │  Parse AST → extract all declared type annotations
└──────────┬─────────────┘
           │
           ▼
┌────────────────────────┐
│  ② Baseline Test Run   │  Run pytest on the unmodified library
└──────────┬─────────────┘
           │
           ▼
┌────────────────────────┐
│  ③ AST Instrumentation │  Rewrite source files to inject runtime probes
└──────────┬─────────────┘
           │
           ▼
┌────────────────────────┐
│  ④ Instrumented Run    │  Run pytest on instrumented code → collect runtime types
└──────────┬─────────────┘
           │
           ▼
┌────────────────────────┐
│  ⑤ Test Comparison     │  Verify instrumentation didn't break any tests
└──────────┬─────────────┘
           │
           ▼
┌────────────────────────┐
│  ⑥ Annotation Compare  │  Static annotations vs runtime types → mismatch report
└──────────┘
```

### Step Details

| Step | Module | What It Does |
|------|--------|--------------|
| **① Static Analysis** | `static_analyser.py` | Uses Python's `ast` module to extract every type annotation — parameters, returns, body variables, class attributes, module globals, type aliases, type comments, and PEP 695 type parameters. |
| **② Baseline Test Run** | `pytest_runner.py` | Runs the library's test suite via `subprocess` against the original unmodified source. Parses JUnit XML output into structured results. |
| **③ AST Instrumentation** | `instrumenter.py` | Creates an instrumented copy of the library by AST-rewriting every `.py` file. Injects `_probe()` calls at function parameters, return statements, assignments, yields, for-loops, with-blocks, and walrus expressions. |
| **④ Instrumented Test Run** | `pytest_runner.py` + `probe_plugin.py` | Runs pytest on the instrumented copy. The probe plugin sets `current_test` per test so each observation is traceable. Runtime types are logged as JSONL. |
| **⑤ Test Comparison** | `test_comparator.py` | Compares baseline vs instrumented test results. Flags `REGRESSION` (passed → failed) to detect instrumentation side effects. |
| **⑥ Annotation Comparison** | `annotation_comparator.py` | The core analysis engine. Joins static annotations with runtime observations and runs a multi-layered compatibility check. |

---

## Compatibility Engine

The annotation comparator (`annotation_comparator.py`) uses a sophisticated multi-layered type compatibility checker:

1. **Mock Filtering** — Types from `unittest.mock` or containing "mock", "fake", "stub" are always compatible
2. **Wildcard Matching** — `Any`, `object`, and `TypeVar`s always match
3. **Union/Optional Expansion** — Recursively flattens `Union[X, Y]`, `Optional[X]`, and `X | Y`
4. **Normalisation** — Strips `typing.` prefixes, maps `List` → `list`, handles forward references
5. **Protocol/ABC Checks** — Maps abstract types to acceptable concrete implementations (e.g., `Iterable` → `{list, tuple, str, dict, ...}`)
6. **MRO-based Subclass Check** — Uses the runtime type's MRO to verify subclass relationships
7. **Literal Compatibility** — `Literal[True]` matches `bool`, `Literal[1]` matches `int`

---

## Project Structure

```
PythonTypeMismatch/
├── library_checker/           # Core pipeline package
│   ├── __init__.py            # Package init
│   ├── pipeline.py            # Main orchestrator — CLI entry point
│   ├── static_analyser.py     # AST-based type annotation extractor
│   ├── instrumenter.py        # AST rewriter — injects runtime probes
│   ├── probe_plugin.py        # Pytest plugin — bridges tests ↔ probe registry
│   ├── pytest_runner.py       # Subprocess pytest executor + JUnit XML parser
│   ├── test_comparator.py     # Baseline vs instrumented test result comparator
│   └── annotation_comparator.py  # Static vs runtime type mismatch detector
└── .gitignore
```

---

## Installation

### Prerequisites

- **Python 3.10+** (uses `match` statements, `X | Y` union syntax)
- **pytest** (for test execution)

### Setup

```bash
# Clone the repository
git clone https://github.com/<your-username>/PythonTypeMismatch.git
cd PythonTypeMismatch

# Install dependencies
pip install pytest
```

---

## Usage

### Basic Usage

Run the pipeline against a target library:

```bash
python -m library_checker.pipeline \
    --library /path/to/library/src/package_name \
    --tests /path/to/library/tests
```

### Full Options

```bash
python -m library_checker.pipeline \
    --library /path/to/library/src/package_name \
    --tests /path/to/library/tests \
    --output ./logs \
    --instrumented ./_instrumented \
    --pytest-arg "-x" \
    --pytest-arg "--timeout=60" \
    --extra-path /path/to/extra/dependencies \
    --baseline-path /path/to/baseline/dependencies
```

| Flag | Description | Default |
|------|-------------|---------|
| `--library` | Path to the library's source package directory | `target/semver/src/semver` |
| `--tests` | Path to the library's test directory | `target/semver/tests` |
| `--output` | Directory for output logs and reports | `logs` |
| `--instrumented` | Directory for the instrumented copy | `_instrumented` |
| `--pytest-arg` | Extra arguments passed to instrumented pytest run | — |
| `--baseline-pytest-arg` | Extra arguments passed to baseline pytest run | — |
| `--extra-path` | Additional `sys.path` entries for instrumented run | — |
| `--baseline-path` | Additional `sys.path` entries for baseline run | — |

### Output

All results are written to the `--output` directory (default: `logs/`):

| File | Description |
|------|-------------|
| `static_annotations.json` | All extracted static type annotations |
| `baseline_results.xml` / `.json` | Baseline pytest results |
| `instrumented_results.xml` / `.json` | Instrumented pytest results |
| `runtime_log.jsonl` | Raw runtime type observations (one JSON per line) |
| `test_comparison.json` | Baseline vs instrumented test comparison |
| `annotation_comparison.json` | **Final mismatch report** |

---

## Example Output

A mismatch entry in `annotation_comparison.json` looks like:

```json
{
    "file": "version.py",
    "function": "Version.parse",
    "parameter": "version_string",
    "category": "parameter",
    "static_annotation": "str",
    "runtime_types_observed": ["bytes", "int"],
    "status": "MISMATCH",
    "tests": ["test_version.py::test_parse_invalid_input"]
}
```

This tells you: the `version_string` parameter of `Version.parse` is annotated as `str`, but tests actually pass `bytes` and `int` values — indicating either the annotation is incomplete or the tests are exercising unintended behavior.

---

## Running Tests

Run the built-in unit tests for the annotation comparator:

```bash
pytest library_checker/test_comparator.py -v
```

---

## Known Limitations

- **Requires a test suite** — The tool can only observe types exercised by tests. Untested code paths won't be analyzed.
- **Single-threaded probe collection** — The probe registry uses a global dict with thread-safety via `threading.Lock`, but parallel test execution (e.g., `pytest-xdist`) may still cause issues.
- **In-place directory manipulation** — The pipeline temporarily hides the original library directory during the instrumented test run to force Python to import the instrumented copy. A crash during this phase could leave the directory in a renamed state (a `try/finally` block mitigates this).

---

## Future Improvements

- [ ] **Configurable type aliases** — Move library-specific alias mappings out of hardcoded dicts into a configuration file
- [ ] **Parallel pipeline steps** — Steps ① (static analysis) and ② (baseline test run) are independent and could run concurrently
- [ ] **Structured output formats** — Add HTML/Markdown report generation for CI/CD integration
- [ ] **Shared utility functions** — Extract duplicated signature-building and annotation-unparsing logic into a common module
- [ ] **Dataclass-based data transfer** — Replace raw `dict` usage with `dataclass` or `TypedDict` for annotation entries, test results, and comparison entries
- [ ] **Expanded test coverage** — Add unit tests for `StaticAnalyser`, `Instrumenter`, and `PytestRunner` modules

---

## License

This project is provided as-is for research and educational purposes.
