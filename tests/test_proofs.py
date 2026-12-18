"""The proofs go through, fail loudly when they should, and are not vacuous."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from agentcheck.cli import main
from agentcheck.ir import Var
from agentcheck.specs.invoice import PAID, SPEC
from agentcheck.z3backend import find_firing, find_reachable, mutation_analysis, prove, replay, write_smt2


@pytest.fixture(scope="module")
def report():  # type: ignore[no-untyped-def]
    return prove(SPEC)


def test_every_obligation_is_proved(report) -> None:  # type: ignore[no-untyped-def]
    assert report.ok, [o.label for o in report.failures()]


def test_obligation_coverage(report) -> None:  # type: ignore[no-untyped-def]
    n_inv, n_step, n_act = len(SPEC.invariants), len(SPEC.step_properties), len(SPEC.actions)
    expected = (
        1 + n_inv + n_act * (1 + n_inv + n_step)
    )  # assumptions, init, (enabled+consecution+step)/action
    assert len(report.obligations) == expected
    for inv in SPEC.invariants:
        assert any(o.kind == "initiation" and o.target == inv.name for o in report.obligations)
        for act in SPEC.actions:
            assert any(o.target == inv.name and o.action == act.name for o in report.obligations)


def test_headline_properties(report) -> None:  # type: ignore[no-untyped-def]
    names = {p.name for p in SPEC.properties} | {s.name for s in SPEC.step_properties}
    assert names == {
        "NoPaymentWithoutApproval",
        "SeparationOfDuties",
        "PaidAmountWasApproved",
        "BudgetNeverExceeded",
        "NoDuplicatePayment",
        "PaidRecordIsFrozen",
        "RejectionIsFinal",
        "SpendOnlyGrows",
    }


def test_missing_lemma_makes_induction_fail_with_counterexample() -> None:
    weaker = dataclasses.replace(
        SPEC, invariants=tuple(i for i in SPEC.invariants if i.name != "PaidRefIsMarked")
    )
    r = prove(weaker, timeout_ms=5_000)
    failed = {o.label for o in r.failures()}
    # Without the lemma the induction step for pay cannot be closed. With
    # quantified state Z3 may report this as "unknown" rather than producing
    # a counterexample; either way it must not be reported as proved.
    assert "consecution: NoDuplicatePayment under pay" in failed
    assert not r.ok


def test_a_false_property_is_not_proved() -> None:
    from agentcheck import Invariant

    lie = Invariant("NothingIsEverPaid", Var("spent") == 0)
    r = prove(dataclasses.replace(SPEC, invariants=(*SPEC.invariants, lie)), timeout_ms=10_000)
    assert not r.ok
    ob = next(o for o in r.failures() if o.target == "NothingIsEverPaid" and o.action == "pay")
    assert ob.status in ("failed", "unknown")


def test_every_action_can_fire_and_payment_is_reachable() -> None:
    for act in SPEC.actions:
        trace = find_firing(SPEC, act.name)
        assert trace is not None and trace.steps[-1].action == act.name
        assert replay(SPEC, trace) == (True, None)
    paid = find_reachable(SPEC, Var("status")[7] == PAID)
    assert paid is not None
    assert [s.action for s in paid.steps] == ["receive", "approve", "pay"]


def test_smt2_export(report, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    files = write_smt2(report, tmp_path)
    assert len(files) == sum(1 for o in report.obligations if o.smt2)
    text = files[1].read_text()
    assert "; expected: unsat" in text and "(check-sat)" in text


@pytest.mark.slow
def test_mutation_analysis() -> None:
    results = {f"{r.action}.{r.guard}": r for r in mutation_analysis(SPEC, max_depth=7)}
    defence_in_depth = {"approve.at_most_two", "pay.amount_unchanged"}
    for name, r in results.items():
        if name in defence_in_depth:
            assert not r.necessary, name
        else:
            assert r.necessary, f"{name}: no attack found without this guard"
            assert r.replay_confirms
    # The headline attacks are found by the property they are about.
    assert results["pay.ref_not_paid"].witness.violates == "NoDuplicatePayment"  # type: ignore[union-attr]
    assert results["pay.within_budget"].witness.violates == "BudgetNeverExceeded"  # type: ignore[union-attr]
    assert results["approve.not_own_invoice"].witness.violates == "SeparationOfDuties"  # type: ignore[union-attr]
    assert results["pay.enough_approvals"].witness.violates == "NoPaymentWithoutApproval"  # type: ignore[union-attr]


def test_cli_prove(capsys, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    assert main(["prove", "--smt2", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "ALL PROVED" in out
    assert any(tmp_path.iterdir())


def test_readme_refund_example() -> None:
    import runpy
    from pathlib import Path

    ns = runpy.run_path(str(Path(__file__).parents[1] / "examples" / "refund_spec.py"))
    assert prove(ns["SPEC"]).ok
    assert main(["prove", "examples.refund_spec:SPEC"]) == 0
