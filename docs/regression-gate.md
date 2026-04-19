# Regression Gate

The fourth tournament layer. Catches patches that compile, pass their own test, and pass the peer tests — but quietly break a pre-existing test somewhere else in the repo.

## Why it exists

The bug was in `refund()`. The fix accidentally changes behavior that `checkout()` depends on. Nobody wrote a test for that interaction *tonight*, but `tests/test_checkout.py::test_partial_refund` has been green for months. Without this gate, that breakage ships as the winning patch.

With the gate, the tournament reports:

```
candidate 2: GREEN + 4/4 peer + WARN 3 regressions (broke test_checkout_partial_refund)
candidate 3: GREEN + 4/4 peer + 0 regressions                                  WINNER
```

Three layers of defense become four: **runner -> peers -> regression -> judge**.

## How it works

Two extra pytest runs per episode:

1. **Baseline (Phase 0)** — run `pytest tests/` on the *unpatched* snapshot. Record the set `B` of passing node IDs. Launched concurrently with Phase 1 via `asyncio.create_task`, so baseline latency hides under the LLM generation round.
2. **Per-candidate regression (Phase 3)** — for each survivor of cross-val, run `pytest tests/` on that candidate's *patched* snapshot. Record the passing set `P_i`. The regression set is `B \ P_i` — tests that used to pass and no longer do. Four candidates run in parallel via `asyncio.gather`.

Set difference has three nice properties:
- **Already-failing baseline tests are ignored** — if a test fails on the unpatched snapshot it isn't in `B`, so a candidate failing it again doesn't count.
- **Brand-new tests added by a patch are ignored** — new node IDs aren't in `B` either.
- **Deleted tests count as regressions** — a node ID in `B` missing from `P_i` is, correctly, a regression.

Per-test enumeration comes from [`pytest-json-report`](https://pypi.org/project/pytest-json-report/). Each run emits `/tmp/pytest.json` with one record per test; the runner projects it into `tests_passed` / `tests_failed` lists on the `RunResponse`.

## Severity: DEMOTE, not eliminate

A regressing candidate keeps `status = green_ok`. It still competes. But the survivor sort key in [`_rank_survivors`](../backend/orchestrator.py) puts regression-free candidates first:

```python
(1 if regressions_broken > 0 else 0,   # clean candidates first
 -cross_val_passed,                     # then more peer tests passed
 regressions_broken,                    # among regressors, fewer first
 files_touched,
 elapsed_ms)
```

If **every** candidate regresses, the least-regressing still wins. We never produce `no_winner` from this gate alone.

The judge gets told about regressions too — principle 0 of the system prompt is "regression-free wins, all else equal" — so even in close calls the demote signal reinforces rather than fights the LLM tie-break.

## Setup

### One-time

1. **Apply the Supabase migration** — open the SQL Editor and run [`supabase/schema_v4.sql`](../supabase/schema_v4.sql). Adds `regressions_broken int` and `regressions_list text[]` to `agents`. Idempotent and safe to re-run. The orchestrator gracefully degrades if this is skipped (see [`backend/supa.py`](../backend/supa.py)), so the tool window still shows regression data via in-memory state — but the Vercel leaderboard won't have the columns.

2. **Rebuild the runner image** — picks up `pytest-json-report==1.5.0` and `pytest-timeout==2.3.1` from [`runner/Dockerfile`](../runner/Dockerfile):
   ```
   just runner-build
   ```
   Without this, the runner falls back to empty `tests_passed` lists and every candidate appears regression-clean. Check runner stderr for `ImportError: pytest_jsonreport` if counts look suspiciously zero.

### Per-run

Nothing. The gate is always on. Phase 3 is skipped automatically when the baseline itself fails to collect (e.g., import error on the unpatched snapshot) — all candidates pass through untouched and a log line records the skip.

## Testing it

### Unit tests (no Docker)

```
python -m pytest backend/tests/test_regression_gate.py -v
```

Three tests, ~90 LOC:

- `test_regressions_are_set_difference_of_baseline_minus_candidate` — stubs `run_in_docker` at the orchestrator boundary (not the runner itself — per [CLAUDE.md](../CLAUDE.md) rule 1) and proves the set-difference accounting.
- `test_rank_survivors_demotes_regressors_below_clean` — a regressor with *higher* `cross_val_passed` still sorts below a clean candidate.
- `test_rank_survivors_all_regressors_still_yields_a_winner` — least-regressing wins when every candidate regresses.

### End-to-end (Docker + real LLMs)

```
just seed null_guard
```

The null_guard seed ships a designed-to-break pinning test, [`tests/test_refund.py::test_refund_preserves_half_cent_as_integer_cents`](../seeds/null_guard/tests/test_refund.py), which pins the contract that `int(refund_amount * 100)` *truncates* half-cents. Any candidate that "cleans up" that line to `round(float(refund_amount * 100))` rounds banker-style and breaks the test — so at least one lane should surface a regression in a typical episode.

Look for this block in orchestrator stdout:

```
=== phase 3: regression gate (baseline: 3 passers) ===
  null_guard_fix_a  REGR  0/3 regressions (1200ms)
  null_guard_fix_b  REGR  1/3 regressions (1140ms) - tests/test_refund.py::test_refund_preserves_half_cent_as_integer_cents
  ...
```

### Plugin smoke

```
just plugin-run
```

In the sandbox IDE, trigger [`seeds/null_guard/crash.py`](../seeds/null_guard/crash.py). In the RedGreen tool window:

- A regressing lane's phase column renders amber: `GREEN + 2/3 peer tests + WARN 1 regression`.
- Selecting that row shows a `Broke:` block in the details pane listing the broken node IDs (capped at 5, with `...and N more` suffix).
- A **winner** that still regressed shows the amber WARN alongside the trophy — intentional, so the demo doesn't hide the cost.

## Reading the output

### Phase column in the tool window

| Label fragment | Meaning |
|---|---|
| `0 regressions` | Candidate passed `N/M` peer tests AND broke zero pre-existing tests. Green text. |
| `WARN 1 regression` | Broke exactly one pre-existing test. Amber text. |
| `WARN K regressions` | Broke K pre-existing tests (K >= 2). Amber text. |
| *(nothing appended)* | Either cross-val didn't run (candidate failed earlier) or the regression gate was skipped because baseline collection failed. |

### Details pane

When a lane with regressions is selected, the `Broke:` block lists pytest node IDs of the tests that passed in baseline `B` but not in the candidate's patched run `P_i`. Node IDs are pytest's canonical `path::TestClass::test_method` form — copy/paste them into `pytest` to re-run locally.

### Leaderboard / Supabase

After the v4 migration, the `agents` table has two new columns per row:

- `regressions_broken int not null default 0`
- `regressions_list text[]` — capped at 5 node IDs in the orchestrator

Old pre-v4 rows keep `0` and `NULL`, which the plugin renders as "no regression data" without decoration.

## Failure modes worth knowing

| Failure | What happens | What to check |
|---|---|---|
| `pytest-json-report` missing in the runner image | Every candidate looks regression-clean (empty `tests_passed` list) | Did you run `just runner-build` after pulling? Look for `ImportError` in runner stderr. |
| Baseline itself fails (collection error on unpatched snapshot) | Phase 3 is skipped entirely, log line records the reason | The unpatched seed has a legitimately broken `tests/` directory — fix the seed. |
| Slow pre-existing test | `pytest-timeout --timeout=30` kills individual tests; a timed-out test counts as failing, i.e. a regression for that candidate | If this fires on a legitimately slow test, raise the timeout. |
| Patch creates many new test files | New node IDs aren't in `B`; set-diff ignores them. Warning logged if `len(P_i) > len(B) + 2` | Usually benign — intentional test additions by the candidate. |
| Supabase v4 columns missing | Graceful degradation in `upsert_agent`; the plugin still receives regression data via in-memory orchestrator state for the current session | Apply `supabase/schema_v4.sql`. |
| Every candidate regresses | Demote semantics still pick a winner (the least-regressing one) | Expected — intentional, not a bug. The winner row will still render amber. |

## Cost

Two extra runner calls per episode (1 baseline + 4 parallel candidates). Expected added wall-time: **2-6 seconds**, within the 60-second demo budget. Breakdown:

- Baseline (~2-8s) runs concurrent with Phase 1 (~8-20s) — hidden.
- Four regression runs (~1-5s each) run in parallel — ~5s ceiling.
- Snapshot prep (~5 extra copies, tens of MB each) — sub-second with warm page cache.

## Files

| File | Role |
|---|---|
| [`runner/run_test.py`](../runner/run_test.py) | New `phase="baseline"` and `phase="regression"` paths; emits `tests_passed` / `tests_failed` node IDs |
| [`runner/Dockerfile`](../runner/Dockerfile) | `pytest-json-report` + `pytest-timeout` |
| [`contracts/schemas.py`](../contracts/schemas.py) | `SCHEMA_VERSION = "3"`; `RunRequest.phase`, `RunResponse.tests_passed/failed`, `AgentResult.regressions_broken/list` |
| [`plugin/src/main/kotlin/com/redgreen/Models.kt`](../plugin/src/main/kotlin/com/redgreen/Models.kt) | Kotlin mirror of the two new `AgentResult` fields |
| [`backend/orchestrator.py`](../backend/orchestrator.py) | `BaselineResult`, `_phase0_baseline`, `_phase3_regression_gate`, `_rank_survivors` demote key |
| [`backend/judge.py`](../backend/judge.py) | Principle 0 ("regression-free wins") + per-candidate regression rendering in the judge prompt |
| [`backend/supa.py`](../backend/supa.py) | `upsert_agent` v3+v4 graceful degradation |
| [`backend/main.py`](../backend/main.py) | `_supabase_status` projects the two new fields onto `AgentResult` |
| [`supabase/schema_v4.sql`](../supabase/schema_v4.sql) | Additive migration for the two new columns |
| [`plugin/src/main/kotlin/com/redgreen/RedGreenToolWindowFactory.kt`](../plugin/src/main/kotlin/com/redgreen/RedGreenToolWindowFactory.kt) | Phase-column amber hint; details-pane `Broke:` block |
| [`seeds/null_guard/tests/test_refund.py`](../seeds/null_guard/tests/test_refund.py) | Designed-to-break pinning test for the demo beat |
| [`backend/tests/test_regression_gate.py`](../backend/tests/test_regression_gate.py) | Unit tests for set-difference + demote ranking |
