"""Stateless pytest referee for RedGreen.

Runs inside the Docker runner. Expects a JSON RunRequest on stdin:

    {
      "episode_id": "...",
      "agent": "null_guard",
      "test_code": "def test_repro(): ...",
      "patch_unified_diff": "...",   // optional
      "repo_snapshot_path": "/work", // snapshot mounted at /work
      "phase": "red"|"cross_val"|"baseline"|"regression"|null
    }

Returns a JSON RunResponse on stdout:

    {
      "status": "RED"|"GREEN"|"ERROR",
      "stdout": "...",
      "duration_ms": int,
      "passed": int, "failed": int, "errors": int,
      "tests_passed": [nodeid, ...],
      "tests_failed": [nodeid, ...]
    }

Gate semantics:
  - phase=="red" or (phase is None and no patch): expect the generated test to FAIL.
  - phase=="cross_val" or (phase is None and patch given): legacy GREEN gate.
  - phase=="baseline": no patch, no new tests — enumerate passing node IDs on the
                       unpatched snapshot.
  - phase=="regression": patch applied, no new tests — enumerate passing node IDs
                         on the patched snapshot. rc=1 is expected (a regression
                         in `tests/` is the very signal we're looking for).
"""

from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys
import tempfile
import time


NEW_TEST_PATH_RELATIVE = "tests/test_redgreen_generated.py"
JSON_REPORT_PATH = str(pathlib.Path(tempfile.gettempdir()) / "redgreen_pytest_report.json")


def _log(msg: str) -> None:
    sys.stderr.write(msg.rstrip() + "\n")
    sys.stderr.flush()


def _apply_unified_diff(repo_root: pathlib.Path, diff_text: str) -> None:
    """Apply a unified diff using context-based search & replace.

    We intentionally IGNORE the line numbers in `@@` headers — real models
    emit stale, wrong, or entirely missing coordinates. The hunk body itself
    contains enough context: the sequence of ` ` + `-` lines must appear
    verbatim in the target file, and we replace it with the sequence of
    ` ` + `+` lines.

    Supports:
      - `@@` with or without line numbers
      - multiple hunks per file
      - multiple files per diff
      - new-file creation (`--- /dev/null`)
    """
    current_file: pathlib.Path | None = None
    hunks: list[list[str]] = []
    active_hunk: list[str] | None = None
    file_is_new = False

    def flush_file() -> None:
        nonlocal current_file, hunks
        if current_file is None:
            return
        if file_is_new:
            # New-file hunk: just write the "+" lines.
            new_lines = [ln[1:] for h in hunks for ln in h if ln.startswith("+")]
            current_file.parent.mkdir(parents=True, exist_ok=True)
            current_file.write_text("\n".join(new_lines) + ("\n" if new_lines else ""))
        else:
            _apply_hunks_to_file(current_file, hunks)
        current_file = None
        hunks = []

    for line in diff_text.splitlines():
        if line.startswith("--- "):
            flush_file()
            file_is_new = line[4:].strip() in ("/dev/null", "a//dev/null")
        elif line.startswith("+++ "):
            target = line[4:].strip()
            if target.startswith("b/"):
                target = target[2:]
            if target == "/dev/null":
                current_file = None
            else:
                current_file = repo_root / target
        elif line.startswith("@@"):
            active_hunk = []
            hunks.append(active_hunk)
        elif active_hunk is not None and line and line[0] in ("+", "-", " "):
            active_hunk.append(line)
        # Silently ignore other lines (e.g., `diff --git`, `index ...`, blank lines).

    flush_file()


def _apply_hunks_to_file(path: pathlib.Path, hunks: list[list[str]]) -> None:
    if not path.exists():
        raise FileNotFoundError(f"patch targets missing file: {path}")
    original_text = path.read_text()
    original_lines = original_text.splitlines()

    for hunk in hunks:
        if not hunk:
            continue
        before = [ln[1:] for ln in hunk if ln and ln[0] in (" ", "-")]
        after = [ln[1:] for ln in hunk if ln and ln[0] in (" ", "+")]

        if not before:
            # Pure-insertion hunk: unsafe without an anchor. Refuse.
            raise ValueError("pure-insertion hunk without context — cannot locate")

        idx = _find_subsequence(original_lines, before)
        if idx < 0:
            # Try tolerating trailing-whitespace / tab diffs.
            idx = _find_subsequence(
                [s.rstrip() for s in original_lines],
                [s.rstrip() for s in before],
            )
        if idx < 0:
            raise ValueError(f"hunk does not match any location; first before-line: {before[0]!r}")

        original_lines[idx:idx + len(before)] = after

    trailing_nl = "\n" if original_text.endswith("\n") else ""
    path.write_text("\n".join(original_lines) + trailing_nl)


def _find_subsequence(haystack: list[str], needle: list[str]) -> int:
    if not needle or len(needle) > len(haystack):
        return -1
    for i in range(0, len(haystack) - len(needle) + 1):
        if haystack[i:i + len(needle)] == needle:
            return i
    return -1


def _run_pytest(repo_root: pathlib.Path, target: str) -> tuple[int, str, int]:
    # Clear any stale report file from a prior invocation in the same container.
    try:
        pathlib.Path(JSON_REPORT_PATH).unlink()
    except FileNotFoundError:
        pass
    started = time.monotonic()
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", target,
            "-q", "--tb=short", "-p", "no:cacheprovider",
            "--json-report", f"--json-report-file={JSON_REPORT_PATH}",
            "--json-report-omit=keywords,log",
            "--timeout=30",
        ],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=60,
    )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    return proc.returncode, combined, elapsed_ms


def _parse_pytest_counts(output: str) -> tuple[int, int, int]:
    """Pull (passed, failed, errors) from a pytest summary line.

    Works with both `-q` ("3 passed, 1 failed in 0.05s") and verbose outputs.
    Missing numbers default to 0. Handles the summary appearing anywhere in
    the last few hundred chars.
    """
    passed = failed = errors = 0
    tail = output[-800:]
    m = re.search(r"(\d+)\s+passed", tail)
    if m: passed = int(m.group(1))
    m = re.search(r"(\d+)\s+failed", tail)
    if m: failed = int(m.group(1))
    m = re.search(r"(\d+)\s+error", tail)
    if m: errors = int(m.group(1))
    return passed, failed, errors


def _parse_pytest_json(path: str) -> tuple[list[str], list[str]]:
    """Return (tests_passed, tests_failed) as sorted node-id lists.

    Empty lists when the report is missing or malformed — the caller treats
    that as "no per-test visibility; trust the aggregate counts".
    """
    try:
        data = json.loads(pathlib.Path(path).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return [], []
    passed: list[str] = []
    failed: list[str] = []
    for t in data.get("tests", []):
        nodeid = t.get("nodeid") or ""
        outcome = t.get("outcome") or ""
        if outcome == "passed":
            passed.append(nodeid)
        elif outcome in ("failed", "error"):
            failed.append(nodeid)
        # skipped / xfailed / xpassed: neither set (they're not "real" passes or breaks).
    passed.sort()
    failed.sort()
    return passed, failed


def main() -> int:
    raw = sys.stdin.read()
    try:
        req = json.loads(raw)
    except json.JSONDecodeError as e:
        print(json.dumps({"status": "ERROR", "stdout": f"bad json on stdin: {e}", "duration_ms": 0}))
        return 0

    repo_root = pathlib.Path(req["repo_snapshot_path"])
    if not repo_root.exists():
        print(json.dumps({"status": "ERROR", "stdout": f"snapshot missing: {repo_root}", "duration_ms": 0}))
        return 0

    phase = req.get("phase")  # None | "red" | "cross_val" | "baseline" | "regression"
    patch = req.get("patch_unified_diff")
    skip_test_writes = phase in ("baseline", "regression")

    if not skip_test_writes:
        tests_dir = repo_root / "tests"
        tests_dir.mkdir(parents=True, exist_ok=True)

        # Write test files. Two modes:
        #   - legacy: `test_code` (single file) -> tests/test_redgreen_generated.py
        #   - cross-val: `test_files` (dict name -> content) -> tests/<name>
        if req.get("test_files"):
            for name, content in req["test_files"].items():
                safe = pathlib.Path(name).name  # disallow path traversal
                (tests_dir / safe).write_text(content)
        if req.get("test_code"):
            (tests_dir / NEW_TEST_PATH_RELATIVE.split("/", 1)[1]).write_text(req["test_code"])

    if patch:
        try:
            _apply_unified_diff(repo_root, patch)
        except Exception as e:  # noqa: BLE001
            print(json.dumps({"status": "ERROR", "stdout": f"patch apply failed: {e}", "duration_ms": 0}))
            return 0

    rc, output, elapsed_ms = _run_pytest(repo_root, "tests/")
    passed, failed, errors = _parse_pytest_counts(output)
    tests_passed, tests_failed = _parse_pytest_json(JSON_REPORT_PATH)
    report_present = bool(tests_passed or tests_failed)

    if phase in ("baseline", "regression"):
        # "Tests ran and we got a report" -> GREEN. rc=1 is expected for
        # regression (breaks are the signal); rc=0/5 for a clean baseline.
        status = "GREEN" if report_present else "ERROR"
    elif patch is None:
        # RED gate semantics unchanged.
        if rc == 1 and "test_redgreen_generated" in output:
            status = "RED"
        elif rc == 2 and "test_redgreen_generated" in output:
            status = "RED"
        elif rc == 0:
            status = "ERROR"
        else:
            status = "ERROR"
    else:
        # Legacy/cross-val GREEN gate.
        status = "GREEN" if rc in (0, 5) else "ERROR"

    if not report_present and phase in ("baseline", "regression"):
        _log(
            "[runner] pytest-json-report produced no file; "
            "tests_passed/tests_failed will be empty — is pytest-json-report installed?"
        )

    print(json.dumps({
        "status": status,
        "stdout": output[-4000:],
        "duration_ms": elapsed_ms,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "tests_passed": tests_passed,
        "tests_failed": tests_failed,
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
