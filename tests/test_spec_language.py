"""The expression language and spec validation reject ill-formed specs early."""

from __future__ import annotations

import pytest

from agentcheck import INT, Action, Guard, Invariant, MapSort, Param, Spec, SpecError, Var, forall
from agentcheck.ir import BOOL, Const, Post, lift, show

m = Var("m")
x = Var("x")


def make(**overrides):  # type: ignore[no-untyped-def]
    base = dict(
        name="t",
        state={"m": MapSort(INT), "x": INT},
        init={"m": 0, "x": 0},
        actions=(Action("inc", ("k",), (Guard("pos", Param("k") > 0),), {"x": x + Param("k")}),),
    )
    base.update(overrides)
    return Spec(**base)


def test_valid_spec_builds() -> None:
    spec = make()
    assert spec.action("inc").guard("pos").label == "pos"


def test_expressions_have_no_truth_value() -> None:
    with pytest.raises(TypeError, match="no Python truth value"):
        bool(x > 1)
    with pytest.raises(TypeError):
        if x == 1:
            pass


def test_lift_rejects_floats_and_strings() -> None:
    with pytest.raises(TypeError):
        lift(1.5)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        lift("1")  # type: ignore[arg-type]


def test_structural_equality_and_rendering() -> None:
    a = (m[Param("k")] + 1) <= x
    b = (m[Param("k")] + 1) <= x
    assert a.same(b)
    assert not a.same((m[Param("k")] + 2) <= x)
    assert show(a) == "((m[k] + 1) <= x)"
    assert show(Const(True)) == "true"


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        (x[Param("k")] == 0, "non-map"),
        (m == m, "scalars"),
        (x + Const(True) > 0, "Int operands"),
        (Var("nope") > 0, "unknown variable"),
        (Param("zz") > 0, "unknown parameter"),
        (Post("x") > 0, "post-state"),
    ],
)
def test_guard_type_errors(bad, message) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(SpecError, match=message):
        make(actions=(Action("a", ("k",), (Guard("g", bad),), {}),))


def test_bound_variables_are_restricted() -> None:
    # Allowed: map index, and equality between bound variables.
    make(invariants=(Invariant("ok", forall("i j", lambda i, j: (m[i] == m[j]).implies(i == j) | (i != j))),))
    # Not allowed: arithmetic or ordering on a bound variable.
    with pytest.raises(SpecError, match="bound variable"):
        make(invariants=(Invariant("bad", forall("i", lambda i: m[i] >= i)),))
    with pytest.raises(SpecError, match="bound variable"):
        make(invariants=(Invariant("bad", forall("i", lambda i: m[i + 1] >= 0)),))
    with pytest.raises(SpecError, match="other bound"):
        make(invariants=(Invariant("bad", forall("i", lambda i: (i == x) | (m[i] >= 0))),))


def test_no_map_updates_inside_forall() -> None:
    with pytest.raises(SpecError, match="not allowed inside forall"):
        make(invariants=(Invariant("bad", forall("i", lambda i: m.store(x, 1)[i] >= 0)),))


def test_init_and_names_are_checked() -> None:
    with pytest.raises(SpecError, match="init must cover"):
        make(init={"m": 0})
    with pytest.raises(SpecError, match="wrong sort"):
        make(init={"m": True, "x": 0})
    with pytest.raises(SpecError, match="shadows"):
        make(actions=(Action("a", ("x",), (), {}),))
    with pytest.raises(SpecError, match="read-only"):
        make(config=("c",), actions=(Action("a", (), (), {"c": Const(1)}),))
    with pytest.raises(SpecError, match="duplicate action"):
        a = Action("a", (), (), {})
        make(actions=(a, a))


def test_step_property_must_mention_post_state() -> None:
    from agentcheck import StepProperty

    with pytest.raises(SpecError, match="never mentions"):
        make(step_properties=(StepProperty("s", x >= 0),))
    make(step_properties=(StepProperty("s", Post("x") >= x),))


def test_without_guard_removes_exactly_one_guard() -> None:
    spec = make()
    mutant = spec.without_guard("inc", "pos")
    assert mutant.action("inc").guards == ()
    assert spec.action("inc").guards  # original untouched
    with pytest.raises(KeyError):
        spec.without_guard("inc", "missing")


def test_bool_maps_typecheck() -> None:
    spec = make(state={"m": MapSort(BOOL), "x": INT}, init={"m": False, "x": 0}, actions=())
    assert spec.state["m"] == MapSort(BOOL)
