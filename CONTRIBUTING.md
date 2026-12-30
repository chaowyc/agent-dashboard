# Contributing to AGY Dashboard

Thank you for contributing to `agy-dashboard`! To keep the project fast, auditable, and zero-dependency, please follow the guidelines below.

## Core Design Principles

1. **Zero Third-Party Runtime Dependencies**
   - Backend code must use **only the Python 3.9+ standard library** (`http.server`, `sqlite3`, `select`, `concurrent.futures`, `urllib`, `gzip`, etc.).
   - Always include `from __future__ import annotations` in Python modules and avoid Python 3.10+ runtime-only constructs (such as `match`/`case` or `zip(..., strict=True)`) so macOS system Python (`3.9.6+`) and Linux Python `3.9+` work out of the box.
   - Frontend code under `agy_dashboard/static/` uses native ES modules, semantic HTML, SVG, and CSS with **no bundler or npm runtime dependencies**.
2. **Non-Intrusive Observation & Safety**
   - Telemetry collectors must remain read-only with respect to agent transcripts, `colab-cli` credentials, and busy Colab kernels.
   - Never log or return unredacted credentials (`agy_dashboard/utils/redact.py`).
   - Escape all untrusted strings (`escHtml` / `textContent`) before DOM insertion.
3. **Privacy in Fixtures & Commits**
   - Never include real session transcripts, personal home paths (`/Users/<realname>`), real machine hostnames, or live API keys in tests, docs, or commit messages. Use synthetic temporary directories (`tempfile.TemporaryDirectory()`) and clearly fake test tokens (`sk-test...`).

## Local Verification Checklist

Run the full syntax and test suite before opening a Pull Request:

```bash
# 1. Python syntax check across all tracked Python modules (core, hooks, scripts, Feishu runtime & tests)
python3 -c 'import py_compile, subprocess; [py_compile.compile(f, doraise=True) for f in subprocess.check_output(["git", "ls-files", "*.py"], text=True).splitlines()]'

# 2. Per-file JS & MJS syntax check (Node --check validates one file per invocation)
for f in $(git ls-files '*.js' '*.mjs'); do node --check "$f"; done

# 3. Core Python unit & integration tests
python3 -m unittest discover -s tests -v

# 4. Optional Feishu bridge tests (when lark-oapi is installed in venv)
python3 -m unittest discover -s integrations/feishu -p 'test_*.py' -v

# 5. Node frontend & plugin tests
node --test tests/test_stats_refresh.mjs tests/test_mcp_bridge.mjs tests/test_fingerprint.mjs integrations/feishu/deepseek/plugin.test.js
```

## Contributing Model Fingerprint Baselines

To add or calibrate tokenizer / throughput baselines for a new model family in `/#fingerprint`, edit [`agy_dashboard/fingerprints/baselines.json`](agy_dashboard/fingerprints/baselines.json) and add corresponding differential test cases in [`tests/test_model_fingerprint.py`](tests/test_model_fingerprint.py).
