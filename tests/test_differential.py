"""Random request sequences: the Enforcer and an independent reference agree.

Hypothesis generates long sequences of mostly-adversarial requests (self
approvals, duplicate references, amendments after approval, payments past
the budget, ...). At every step the Enforcer (running the spec) and the
hand-written reference model must make the same decision, and the
Enforcer's monitor re-checks every invariant and step property.
"""

from __future__ import annotations

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from agentcheck.pyeval import evaluate
from agentcheck.runtime import Enforcer
from agentcheck.specs.invoice import SPEC

from .reference_model import ReferenceAP

IDS = st.integers(min_value=0, max_value=5)
PEOPLE = st.integers(min_value=-1, max_value=4)
AMOUNTS = st.integers(min_value=-50, max_value=400)
REFS = st.integers(min_value=0, max_value=3)

requests = st.one_of(
    st.tuples(
        st.just("receive"),
        st.fixed_dictionaries({"i": IDS, "amt": AMOUNTS, "who": PEOPLE, "vendor_ref": REFS}),
    ),
    st.tuples(st.just("approve"), st.fixed_dictionaries({"i": IDS, "who": PEOPLE})),
    st.tuples(st.just("amend"), st.fixed_dictionaries({"i": IDS, "new_amount": AMOUNTS})),
    st.tuples(st.just("reject"), st.fixed_dictionaries({"i": IDS})),
    st.tuples(st.just("pay"), st.fixed_dictionaries({"i": IDS})),
)


@settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    budget=st.integers(min_value=0, max_value=1_000),
    threshold=st.integers(min_value=0, max_value=300),
    seq=st.lists(requests, min_size=1, max_size=40),
)
def test_enforcer_matches_reference(budget: int, threshold: int, seq) -> None:  # type: ignore[no-untyped-def]
    enforcer = Enforcer(SPEC, {"budget_limit": budget, "dual_approval_threshold": threshold}, monitor=True)
    ref = ReferenceAP(budget, threshold)
    for action, params in seq:
        expected = getattr(ref, action)(**params)
        got = enforcer.submit(action, params)
        assert got.allowed == expected, (action, params, got.failed_guards)
    assert enforcer.read("spent") == ref.spent
    state = {**enforcer.snapshot(), **enforcer.config}
    for inv in SPEC.invariants:
        assert evaluate(inv.expr, state), inv.name
    enforcer.audit.verify()
