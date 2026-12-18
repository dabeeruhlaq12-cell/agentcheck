"""The two back ends (Z3 and Python) give the same answer on concrete states.

The runtime enforces the spec with :mod:`agentcheck.pyeval`; the proofs are
about :mod:`agentcheck.z3backend`'s encoding. If the two disagreed anywhere,
a proved property could fail at run time. These tests evaluate every guard,
update, invariant and step property of the invoice spec both ways on
thousands of random concrete states and require identical results.
"""

from __future__ import annotations

import itertools

import pytest
import z3
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from agentcheck.ir import MapSort
from agentcheck.pyeval import MapVal, evaluate
from agentcheck.specs.invoice import SPEC
from agentcheck.z3backend import Encoder

KEYS = st.integers(min_value=-3, max_value=6)
INTS = st.integers(min_value=-5, max_value=8)


@st.composite
def states(draw):  # type: ignore[no-untyped-def]
    state: dict[str, object] = {
        "budget_limit": draw(st.integers(min_value=0, max_value=30)),
        "dual_approval_threshold": draw(st.integers(min_value=0, max_value=10)),
    }
    for name, sort in SPEC.state.items():
        if isinstance(sort, MapSort):
            vals = st.booleans() if sort.value.value == "Bool" else INTS
            default = draw(vals)
            entries = draw(st.dictionaries(KEYS, vals, max_size=4))
            state[name] = MapVal(default, entries)
        else:
            state[name] = draw(INTS)
    return state


def to_z3_value(v: object) -> z3.ExprRef:
    if isinstance(v, MapVal):
        d = v.default
        arr = z3.K(z3.IntSort(), z3.BoolVal(d) if isinstance(d, bool) else z3.IntVal(d))
        for k in v.support():
            val = v.get_value(k)
            arr = z3.Store(arr, k, z3.BoolVal(val) if isinstance(val, bool) else z3.IntVal(val))
        return arr
    if isinstance(v, bool):
        return z3.BoolVal(v)
    assert isinstance(v, int)
    return z3.IntVal(v)


def z3_truth(term: z3.ExprRef, hypotheses: list[z3.BoolRef] | None = None) -> bool:
    """Decide a Boolean term (possibly quantified) whose free symbols are fixed by ``hypotheses``."""
    hyps = hypotheses or []
    s = z3.Solver()
    s.add(*hyps, z3.Not(term))
    if s.check() == z3.unsat:
        return True
    s = z3.Solver()
    s.add(*hyps, term)
    assert s.check() == z3.unsat, f"solver could not decide {term}"
    return False


def z3_value_equal(term: z3.ExprRef, expected: object) -> bool:
    return z3_truth(term == to_z3_value(expected))


ENC = Encoder(SPEC)


def concrete_env(state: dict[str, object]) -> dict[str, z3.ExprRef]:
    return {k: to_z3_value(v) for k, v in state.items() if k in SPEC.state}


def concrete_config(state: dict[str, object]) -> list[z3.BoolRef]:
    return [ENC.config[k] == state[k] for k in SPEC.config]


def decide_with_config(term: z3.ExprRef, state: dict[str, object]) -> bool:
    return z3_truth(term, concrete_config(state))


SETTINGS = settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@SETTINGS
@given(states(), st.lists(INTS, min_size=4, max_size=4))
def test_guards_and_updates_agree(state, args) -> None:  # type: ignore[no-untyped-def]
    pre = concrete_env(state)
    for act in SPEC.actions:
        params = dict(zip(act.params, args, strict=False))
        zparams = {k: z3.IntVal(v) for k, v in params.items()}
        for g in act.guards:
            py = evaluate(g.expr, state, params=params)
            zt = decide_with_config(ENC.term(g.expr, pre, params=zparams), state)
            assert py == zt, f"{act.name}.{g.label} disagrees"
        for var, upd in act.updates.items():
            py = evaluate(upd, state, params=params)
            zterm = ENC.term(upd, pre, params=zparams)
            assert decide_with_config(zterm == to_z3_value(py), state), f"{act.name} update of {var}"


@SETTINGS
@given(states())
def test_invariants_agree(state) -> None:  # type: ignore[no-untyped-def]
    pre = concrete_env(state)
    for inv in SPEC.invariants:
        py = evaluate(inv.expr, state)
        zt = decide_with_config(ENC.term(inv.expr, pre), state)
        assert py == zt, f"{inv.name} disagrees on {state}"


@SETTINGS
@given(states(), states())
def test_step_properties_agree(a, b) -> None:  # type: ignore[no-untyped-def]
    b.update({k: a[k] for k in SPEC.config})
    pre, post = concrete_env(a), concrete_env(b)
    for sp in SPEC.step_properties:
        py = evaluate(sp.expr, a, post=b)
        zt = decide_with_config(ENC.term(sp.expr, pre, post=post), a)
        assert py == zt, sp.name


@pytest.mark.parametrize("n_vars", [1, 2, 3])
def test_quantifier_enumeration_matches_brute_force(n_vars: int) -> None:
    """The finite-witness rule for forall agrees with checking a wide integer range."""
    from agentcheck.ir import ForAll, Var, conj
    from agentcheck.pyeval import Env, _bool, _ev, _forall

    m = Var("m")
    names = tuple("abc"[:n_vars])
    from agentcheck.ir import Bound

    bs = [Bound(n) for n in names]
    # A body mixing selects and equalities between bound variables.
    clauses = [(m[b] >= 1).implies(m[bs[0]] >= 1) for b in bs]
    if n_vars > 1:
        clauses.append((bs[0] == bs[1]) | (m[bs[0]] != m[bs[1]]) | (m[bs[0]] == 0))
    body = conj(*clauses)
    formula = ForAll(names, body)
    rng = range(-6, 7)
    for default, entries in itertools.product((0, 1), ({}, {1: 1}, {1: 1, 2: 1}, {-2: 3, 4: 0})):
        state = {"m": MapVal(default, entries)}
        fast = _forall(formula, Env(state))
        slow = True
        for combo in itertools.product(rng, repeat=n_vars):
            env = Env(state, bound=dict(zip(names, combo, strict=True)))
            if not _bool(_ev(body, env)):
                slow = False
                break
        assert fast == slow, (default, entries)
