"""Unit test for the regression gate's set-difference logic.

Per CLAUDE.md rule 1: the RUNNER (pytest in Docker) must never be mocked in
the main pipeline. This test stubs `run_in_docker` at the orchestrator level
to inject a deterministic RunnerResult — we are testing orchestrator
accounting, not the runner.

Covers the failure this gate exists to catch: a patch passes cross-val but
silently breaks a pre-existing test from baseline B.
"""
from __future__ import annotations

import asyncio
from unittest.mock import patch

from backend import orchestrator
from backend.orchestrator import (
    AgentOutcome,
    AgentSpec,
    BaselineResult,
    RunnerResult,
    _phase3_regression_gate,
    _rank_survivors,
)
from contracts.schemas import AnalyzeRequest


def _dummy_request() -> AnalyzeRequest:
    return AnalyzeRequest(
        stacktrace="TypeError: x", frame_file="x.py", frame_line=1,
        frame_source="", repo_hash="h", repo_snapshot_path=".",
    )


def _outcome(name: str, patch: str = "--- a/x\n+++ b/x\n") -> AgentOutcome:
    spec = AgentSpec(name=name, model="m", provider=lambda **kw: None)  # type: ignore[arg-type]
    return AgentOutcome(
        spec=spec, status="green_ok", elapsed_ms=100, files_touched=1,
        cross_val_passed=3, cross_val_failed=0, test_code="", patch=patch, rationale="",
    )


def test_regressions_are_set_difference_of_baseline_minus_candidate():
    baseline = BaselineResult(
        passed={"tests/test_a.py::t1", "tests/test_a.py::t2", "tests/test_b.py::t3"},
        failed=set(), ok=True, duration_ms=10,
    )
    clean = _outcome("agent_clean")
    regressor = _outcome("agent_regressor")

    # Clean candidate: all baseline tests still pass. Regressor: t2 broke.
    async def fake_run(**kwargs):
        if "regressor" in kwargs["patch"]:
            return RunnerResult(
                status="GREEN", stdout="", duration_ms=5,
                tests_passed=["tests/test_a.py::t1", "tests/test_b.py::t3"],
            )
        return RunnerResult(
            status="GREEN", stdout="", duration_ms=5,
            tests_passed=sorted(baseline.passed),
        )

    clean.patch = "clean"
    regressor.patch = "regressor"

    with patch.object(orchestrator, "run_in_docker", fake_run), \
         patch.object(orchestrator, "supa") as supa_mock:
        supa_mock.upsert_agent = lambda **kw: None
        results = asyncio.run(
            _phase3_regression_gate(
                [clean, regressor], baseline, _dummy_request(), "ep-1",
            )
        )

    results_by_name = {o.spec.name: o for o in results}
    assert results_by_name["agent_clean"].regressions_broken == 0
    assert results_by_name["agent_clean"].regressions_list == []
    assert results_by_name["agent_regressor"].regressions_broken == 1
    assert results_by_name["agent_regressor"].regressions_list == ["tests/test_a.py::t2"]


def test_rank_survivors_demotes_regressors_below_clean():
    """Demote-not-eliminate: regressing candidate stays green_ok but sorts last."""
    clean = _outcome("clean")
    clean.cross_val_passed = 3

    regressor = _outcome("regressor")
    regressor.cross_val_passed = 4  # even with a higher peer score...
    regressor.regressions_broken = 1

    ranked = _rank_survivors([regressor, clean])
    assert [o.spec.name for o in ranked] == ["clean", "regressor"]


def test_rank_survivors_all_regressors_still_yields_a_winner():
    """If every candidate regresses, least-regressing wins. No no_winner here."""
    a = _outcome("a"); a.regressions_broken = 2
    b = _outcome("b"); b.regressions_broken = 1
    ranked = _rank_survivors([a, b])
    assert ranked[0].spec.name == "b"
