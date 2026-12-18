"""SMT back end: inductive proofs, bounded model checking and mutation analysis.

Proof method
------------
Let ``Inv`` be the conjunction of every invariant (properties and lemmas)
and ``A`` the spec's assumptions about config. For each invariant ``I`` we
discharge, with Z3:

* **initiation** – ``A ∧ Init ⇒ I``
* **consecution** – for every action ``a``:
  ``A ∧ Inv(s) ∧ guards_a(s, p) ⇒ I(update_a(s, p))``

and for every step property ``S`` and action ``a``:
``A ∧ Inv(s) ∧ guards_a(s, p) ⇒ S(s, update_a(s, p))``.

Each obligation is checked by asking Z3 whether its negation is
satisfiable; ``unsat`` means proved. Together these establish, by induction
on the length of any execution, that every reachable state satisfies every
invariant and every transition satisfies every step property — for any
number of invoices, any amounts and any config allowed by ``A``.

The proofs are about the *transition system*, i.e. about what the runtime
lets through. They say nothing about the agent or model choosing actions.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import z3

from .ir import (
    INT,
    BinOp,
    Bound,
    Const,
    Expr,
    ForAll,
    Ite,
    MapSort,
    Not,
    Op,
    Param,
    Post,
    Select,
    Sort,
    Store,
    Var,
)
from .pyeval import MapVal, evaluate
from .spec import Action, Spec

__all__ = [
    "MutationResult",
    "Obligation",
    "ProofReport",
    "Trace",
    "find_firing",
    "find_reachable",
    "find_violation",
    "mutation_analysis",
    "prove",
    "write_smt2",
]

Status = Literal["proved", "failed", "unknown"]


# ---------------------------------------------------------------------------
# Encoding
# ---------------------------------------------------------------------------


def _z3_sort(sort: Sort) -> z3.SortRef:
    if isinstance(sort, MapSort):
        return z3.ArraySort(z3.IntSort(), _z3_sort(sort.value))
    return z3.IntSort() if sort is INT else z3.BoolSort()


class Encoder:
    """Lowers IR to Z3 terms for one spec. Config constants are shared."""

    def __init__(self, spec: Spec):
        self.spec = spec
        self.config = {name: z3.Int(f"cfg.{name}") for name in spec.config}

    def state(self, tag: str) -> dict[str, z3.ExprRef]:
        """Fresh symbolic constants for one state, named ``<var>@<tag>``."""
        return {name: z3.Const(f"{name}@{tag}", _z3_sort(sort)) for name, sort in self.spec.state.items()}

    def init_state(self) -> dict[str, z3.ExprRef]:
        out: dict[str, z3.ExprRef] = {}
        for name, sort in self.spec.state.items():
            v = self.spec.init[name]
            lit = z3.BoolVal(v) if isinstance(v, bool) else z3.IntVal(v)
            out[name] = z3.K(z3.IntSort(), lit) if isinstance(sort, MapSort) else lit
        return out

    def params(self, action: Action, tag: str) -> dict[str, z3.ArithRef]:
        return {p: z3.Int(f"{action.name}.{p}@{tag}") for p in action.params}

    def assumptions(self) -> z3.BoolRef:
        env = {**self.config}
        return z3.And(*[self.term(a, env) for a in self.spec.assumptions])

    def env(self, state: Mapping[str, z3.ExprRef]) -> dict[str, z3.ExprRef]:
        return {**self.config, **state}

    def term(
        self,
        e: Expr,
        pre: Mapping[str, z3.ExprRef],
        *,
        post: Mapping[str, z3.ExprRef] | None = None,
        params: Mapping[str, z3.ExprRef] | None = None,
        bound: Mapping[str, z3.ExprRef] | None = None,
    ) -> z3.ExprRef:
        pre = {**self.config, **pre}
        params = params or {}
        bound = dict(bound or {})

        def go(x: Expr) -> z3.ExprRef:
            if isinstance(x, Const):
                return z3.BoolVal(x.value) if isinstance(x.value, bool) else z3.IntVal(x.value)
            if isinstance(x, Var):
                return pre[x.name]
            if isinstance(x, Post):
                assert post is not None
                return post[x.name]
            if isinstance(x, Param):
                return params[x.name]
            if isinstance(x, Bound):
                return bound[x.name]
            if isinstance(x, Select):
                return z3.Select(go(x.map), go(x.index))
            if isinstance(x, Store):
                return z3.Store(go(x.map), go(x.index), go(x.value))
            if isinstance(x, Not):
                return z3.Not(go(x.arg))
            if isinstance(x, Ite):
                return z3.If(go(x.cond), go(x.then), go(x.orelse))
            if isinstance(x, ForAll):
                vs = [z3.Int(f"{v}!q") for v in x.vars]
                saved = {v: bound.get(v) for v in x.vars}
                bound.update(zip(x.vars, vs, strict=True))
                body = go(x.body)
                for v, old in saved.items():
                    if old is None:
                        bound.pop(v)
                    else:
                        bound[v] = old
                return z3.ForAll(vs, body)
            if isinstance(x, BinOp):
                a, b = go(x.left), go(x.right)
                return _BINOPS[x.op](a, b)
            raise TypeError(f"unknown node {type(x).__name__}")

        return go(e)

    def guards(
        self, action: Action, pre: Mapping[str, z3.ExprRef], params: Mapping[str, z3.ExprRef]
    ) -> z3.BoolRef:
        return z3.And(*[self.term(g.expr, pre, params=params) for g in action.guards])

    def apply(
        self, action: Action, pre: Mapping[str, z3.ExprRef], params: Mapping[str, z3.ExprRef]
    ) -> dict[str, z3.ExprRef]:
        """The post-state as terms over the pre-state (simultaneous assignment)."""
        post = dict(pre)
        for var, upd in action.updates.items():
            post[var] = self.term(upd, pre, params=params)
        return post

    def invariants(self, state: Mapping[str, z3.ExprRef]) -> z3.BoolRef:
        return z3.And(*[self.term(i.expr, state) for i in self.spec.invariants])


_BINOPS = {
    Op.ADD: lambda a, b: a + b,
    Op.SUB: lambda a, b: a - b,
    Op.MUL: lambda a, b: a * b,
    Op.EQ: lambda a, b: a == b,
    Op.NE: lambda a, b: a != b,
    Op.LT: lambda a, b: a < b,
    Op.LE: lambda a, b: a <= b,
    Op.GT: lambda a, b: a > b,
    Op.GE: lambda a, b: a >= b,
    Op.AND: lambda a, b: z3.And(a, b),
    Op.OR: lambda a, b: z3.Or(a, b),
    Op.IMPLIES: lambda a, b: z3.Implies(a, b),
}


# ---------------------------------------------------------------------------
# Inductive proof
# ---------------------------------------------------------------------------


@dataclass
class Obligation:
    """One proof obligation and its outcome."""

    kind: Literal["assumptions", "initiation", "consecution", "step", "enabled"]
    target: str  # invariant / step property name, or "-" for assumptions
    action: str | None
    status: Status
    seconds: float
    counterexample: str | None = None
    smt2: str = field(default="", repr=False)

    @property
    def label(self) -> str:
        where = f" under {self.action}" if self.action else ""
        return f"{self.kind}: {self.target}{where}"


@dataclass
class ProofReport:
    spec: str
    obligations: list[Obligation]

    @property
    def ok(self) -> bool:
        return all(o.status == "proved" for o in self.obligations)

    def failures(self) -> list[Obligation]:
        return [o for o in self.obligations if o.status != "proved"]


def _check_valid(
    claim: z3.BoolRef, hypotheses: Iterable[z3.BoolRef], timeout_ms: int
) -> tuple[Status, z3.ModelRef | None, str]:
    """Is ``hypotheses ⇒ claim`` valid? Returns status, a model if not, and SMT-LIB."""
    s = z3.Solver()
    s.set(timeout=timeout_ms)
    for h in hypotheses:
        s.add(h)
    s.add(z3.Not(claim))
    smt2 = s.to_smt2()
    r = s.check()
    if r == z3.unsat:
        return "proved", None, smt2
    if r == z3.sat:
        return "failed", s.model(), smt2
    return "unknown", None, smt2


def _check_sat(formula: z3.BoolRef, hypotheses: Iterable[z3.BoolRef], timeout_ms: int) -> tuple[Status, str]:
    s = z3.Solver()
    s.set(timeout=timeout_ms)
    for h in hypotheses:
        s.add(h)
    s.add(formula)
    smt2 = s.to_smt2()
    r = s.check()
    return ("proved" if r == z3.sat else "failed" if r == z3.unsat else "unknown"), smt2


def prove(spec: Spec, *, timeout_ms: int = 60_000, witness_depth: int = 4) -> ProofReport:
    """Discharge every initiation, consecution and step obligation of ``spec``."""
    enc = Encoder(spec)
    A = enc.assumptions()
    obligations: list[Obligation] = []

    def record(kind, target, action, fn):  # type: ignore[no-untyped-def]
        t0 = time.perf_counter()
        status, model, smt2 = fn()
        dt = time.perf_counter() - t0
        cex = _describe_model(model) if model is not None else None
        obligations.append(Obligation(kind, target, action, status, dt, cex, smt2))

    # 0. The assumptions must be satisfiable, or every proof is vacuous.
    def assumptions_sat():  # type: ignore[no-untyped-def]
        status, smt2 = _check_sat(A, [], timeout_ms)
        return status, None, smt2

    record("assumptions", "-", None, assumptions_sat)

    init = enc.init_state()
    for inv in spec.invariants:
        claim = enc.term(inv.expr, init)
        record("initiation", inv.name, None, lambda c=claim: _check_valid(c, [A], timeout_ms))

    for act in spec.actions:
        pre = enc.state("pre")
        params = enc.params(act, "pre")
        hyps = [A, enc.invariants(pre), enc.guards(act, pre, params)]
        post = enc.apply(act, pre, params)

        # Non-vacuity: the action can actually fire in some reachable state.
        # (A guard that is never true would make every proof about it trivial.)
        def enabled(a=act):  # type: ignore[no-untyped-def]
            trace = find_firing(spec, a.name, max_depth=witness_depth, timeout_ms=timeout_ms)
            if trace is None:
                return "failed", None, ""
            return "proved", None, ""

        record("enabled", act.name, act.name, enabled)

        for inv in spec.invariants:
            claim = enc.term(inv.expr, post)
            record("consecution", inv.name, act.name, lambda c=claim, h=hyps: _check_valid(c, h, timeout_ms))
        for sp in spec.step_properties:
            claim = enc.term(sp.expr, pre, post=post)
            record("step", sp.name, act.name, lambda c=claim, h=hyps: _check_valid(c, h, timeout_ms))

    return ProofReport(spec.name, obligations)


def _describe_model(model: z3.ModelRef) -> str:
    lines = []
    for d in sorted(model.decls(), key=lambda d: d.name()):
        lines.append(f"{d.name()} = {model[d]}")
    return "\n".join(lines)


def write_smt2(report: ProofReport, directory: Path | str) -> list[Path]:
    """Write every obligation as a standalone SMT-LIB 2 file.

    Each file asserts the hypotheses and the *negated* claim, so a proved
    obligation is one where any SMT solver answers ``unsat`` (``sat`` for the
    ``assumptions`` sanity check). This lets anyone re-check
    the proofs with a different solver.
    """
    out = Path(directory)
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for n, ob in enumerate(report.obligations):
        if not ob.smt2:  # "enabled" checks are witnessed by traces, not single queries
            continue
        expect = "sat" if ob.kind == "assumptions" else "unsat"
        name = f"{n:03d}-{ob.kind}-{ob.target}" + (f"-{ob.action}" if ob.action else "")
        path = out / (name.replace("/", "_") + ".smt2")
        path.write_text(f"; {ob.label}\n; expected: {expect}\n{ob.smt2}")
        written.append(path)
    return written


# ---------------------------------------------------------------------------
# Bounded model checking
# ---------------------------------------------------------------------------


@dataclass
class Step:
    action: str
    params: dict[str, int]


@dataclass
class Trace:
    """A concrete execution found by the model checker."""

    config: dict[str, int]
    steps: list[Step]
    violates: str | None  # property name, or None for a reachability witness

    def __str__(self) -> str:
        cfg = ", ".join(f"{k}={v}" for k, v in self.config.items())
        lines = [f"config: {cfg}" if cfg else "config: (none)"]
        for n, st in enumerate(self.steps, 1):
            args = ", ".join(f"{k}={v}" for k, v in st.params.items())
            lines.append(f"  {n}. {st.action}({args})")
        if self.violates:
            lines.append(f"  => violates {self.violates}")
        return "\n".join(lines)


def _unroll(enc: Encoder, depth: int):  # type: ignore[no-untyped-def]
    """Symbolic executions of exactly ``depth`` steps from the initial state."""
    spec = enc.spec
    states = [enc.init_state()]
    constraints: list[z3.BoolRef] = [enc.assumptions()]
    choices = []
    all_params = []
    for t in range(depth):
        pre = states[-1]
        nxt = enc.state(f"t{t + 1}")
        choice = z3.Int(f"choice@{t}")
        choices.append(choice)
        options = []
        params_t = {}
        for k, act in enumerate(spec.actions):
            params = enc.params(act, f"t{t}")
            params_t[act.name] = params
            post = enc.apply(act, pre, params)
            frame = z3.And(*[nxt[v] == post[v] for v in spec.state])
            options.append(z3.And(choice == k, enc.guards(act, pre, params), frame))
        constraints.append(z3.Or(*options))
        all_params.append(params_t)
        states.append(nxt)
    return states, constraints, choices, all_params


def _extract(enc: Encoder, model: z3.ModelRef, choices, all_params) -> tuple[dict[str, int], list[Step]]:  # type: ignore[no-untyped-def]
    config = {k: model.eval(v, model_completion=True).as_long() for k, v in enc.config.items()}
    steps = []
    for t, choice in enumerate(choices):
        k = model.eval(choice, model_completion=True).as_long()
        act = enc.spec.actions[k]
        params = {
            p: model.eval(v, model_completion=True).as_long() for p, v in all_params[t][act.name].items()
        }
        steps.append(Step(act.name, params))
    return config, steps


def find_violation(
    spec: Spec,
    *,
    max_depth: int = 6,
    properties: Iterable[str] | None = None,
    timeout_ms: int = 60_000,
) -> Trace | None:
    """Shortest execution (up to ``max_depth`` steps) that breaks a headline property.

    Checks every invariant of kind ``property`` in each reached state and
    every step property on each transition. ``properties`` restricts the
    search to the named ones.
    """
    enc = Encoder(spec)
    wanted = set(properties) if properties is not None else None
    state_props = [i for i in spec.properties if wanted is None or i.name in wanted]
    step_props = [s for s in spec.step_properties if wanted is None or s.name in wanted]
    for depth in range(0, max_depth + 1):
        states, constraints, choices, all_params = _unroll(enc, depth)
        targets: list[tuple[str, z3.BoolRef]] = [
            (p.name, z3.Not(enc.term(p.expr, states[-1]))) for p in state_props
        ]
        if depth >= 1:
            targets += [(s.name, z3.Not(enc.term(s.expr, states[-2], post=states[-1]))) for s in step_props]
        for name, bad in targets:
            solver = z3.Solver()
            solver.set(timeout=timeout_ms)
            solver.add(*constraints, bad)
            if solver.check() == z3.sat:
                config, steps = _extract(enc, solver.model(), choices, all_params)
                return Trace(config, steps, name)
    return None


def find_reachable(spec: Spec, goal: Expr, *, max_depth: int = 6, timeout_ms: int = 60_000) -> Trace | None:
    """Shortest execution reaching a state where ``goal`` holds (a liveness sanity check)."""
    enc = Encoder(spec)
    for depth in range(0, max_depth + 1):
        states, constraints, choices, all_params = _unroll(enc, depth)
        solver = z3.Solver()
        solver.set(timeout=timeout_ms)
        solver.add(*constraints, enc.term(goal, states[-1]))
        if solver.check() == z3.sat:
            config, steps = _extract(enc, solver.model(), choices, all_params)
            return Trace(config, steps, None)
    return None


def find_firing(spec: Spec, action: str, *, max_depth: int = 4, timeout_ms: int = 60_000) -> Trace | None:
    """Shortest execution from the initial state whose last step is ``action``."""
    enc = Encoder(spec)
    k = [a.name for a in spec.actions].index(action)
    for depth in range(1, max_depth + 1):
        _states, constraints, choices, all_params = _unroll(enc, depth)
        solver = z3.Solver()
        solver.set(timeout=timeout_ms)
        solver.add(*constraints, choices[-1] == k)
        if solver.check() == z3.sat:
            config, steps = _extract(enc, solver.model(), choices, all_params)
            return Trace(config, steps, None)
    return None


# ---------------------------------------------------------------------------
# Replay (cross-checks the SMT back end against the Python back end)
# ---------------------------------------------------------------------------


def initial_state(spec: Spec, config: Mapping[str, int]) -> dict[str, object]:
    state: dict[str, object] = dict(config)
    for name, sort in spec.state.items():
        v = spec.init[name]
        state[name] = MapVal(v) if isinstance(sort, MapSort) else v
    return state


def replay(spec: Spec, trace: Trace) -> tuple[bool, str | None]:
    """Run a trace with the Python evaluator.

    Returns ``(feasible, violated)``: whether every step's guards held, and
    the first headline property (state or step) that the run breaks.
    """
    state = initial_state(spec, trace.config)
    for prop in spec.properties:
        if not evaluate(prop.expr, state):
            return True, prop.name
    for st in trace.steps:
        act = spec.action(st.action)
        for g in act.guards:
            if not evaluate(g.expr, state, params=st.params):
                return False, None
        post = dict(state)
        for var, upd in act.updates.items():
            post[var] = evaluate(upd, state, params=st.params)
        for sp in spec.step_properties:
            if not evaluate(sp.expr, state, post=post):
                return True, sp.name
        state = post
        for prop in spec.properties:
            if not evaluate(prop.expr, state):
                return True, prop.name
    return True, None


__all__ += ["initial_state", "replay"]


# ---------------------------------------------------------------------------
# Mutation analysis
# ---------------------------------------------------------------------------


@dataclass
class MutationResult:
    action: str
    guard: str
    witness: Trace | None
    replay_confirms: bool | None
    depth: int

    @property
    def necessary(self) -> bool:
        return self.witness is not None and bool(self.replay_confirms)


def mutation_analysis(spec: Spec, *, max_depth: int = 6, timeout_ms: int = 60_000) -> list[MutationResult]:
    """Remove each guard in turn and search for an execution that breaks a property.

    A guard is *shown necessary* when, without it, the model checker finds
    a concrete execution violating a headline property and the Python
    runtime evaluator, replaying that execution independently, agrees.

    A guard with no witness within ``max_depth`` steps is either redundant
    for the stated properties (defence in depth) or needs a longer trace.
    """
    results = []
    for act in spec.actions:
        for g in act.guards:
            mutant = spec.without_guard(act.name, g.label)
            trace = find_violation(mutant, max_depth=max_depth, timeout_ms=timeout_ms)
            confirms = None
            if trace is not None:
                feasible, violated = replay(mutant, trace)
                confirms = feasible and violated is not None
            results.append(MutationResult(act.name, g.label, trace, confirms, max_depth))
    return results
