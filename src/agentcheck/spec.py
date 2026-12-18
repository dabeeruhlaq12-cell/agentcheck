"""Specifications: state, actions with labelled guards, and the properties to prove.

A :class:`Spec` describes a guarded transition system:

* **config** – integers fixed for a deployment (a budget limit, an approval
  threshold). The prover treats them symbolically, so a proof holds for
  *every* config value that satisfies the spec's ``assumptions``.
* **state** – scalars and integer-indexed maps, with initial values.
* **actions** – what an agent may ask to do. Each action has integer
  parameters, a list of named guards (all must hold) and simultaneous
  updates to state variables.
* **invariants** – state predicates. ``kind="property"`` marks the safety
  properties the spec exists to guarantee; ``kind="lemma"`` marks helper
  facts needed to make the proof inductive.
* **step properties** – two-state predicates over every transition, written
  with :class:`~agentcheck.ir.Var` (before) and :class:`~agentcheck.ir.Post`
  (after), e.g. "a paid invoice stays paid".
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from .ir import (
    ARITH_OPS,
    BOOL,
    BOOL_OPS,
    EQUALITY_OPS,
    INT,
    ORDER_OPS,
    BinOp,
    Bound,
    Const,
    Expr,
    ForAll,
    Ite,
    MapSort,
    Not,
    Param,
    Post,
    Scalar,
    Select,
    Sort,
    Store,
    Var,
)

__all__ = [
    "Action",
    "Guard",
    "Invariant",
    "Spec",
    "SpecError",
    "StepProperty",
    "typecheck",
]


class SpecError(ValueError):
    """Raised when a specification is ill-formed."""


@dataclass(frozen=True)
class Guard:
    label: str
    expr: Expr
    doc: str = ""


@dataclass(frozen=True)
class Action:
    name: str
    params: tuple[str, ...]
    guards: tuple[Guard, ...]
    updates: Mapping[str, Expr]
    doc: str = ""

    def guard(self, label: str) -> Guard:
        for g in self.guards:
            if g.label == label:
                return g
        raise KeyError(f"action {self.name!r} has no guard {label!r}")


@dataclass(frozen=True)
class Invariant:
    name: str
    expr: Expr
    kind: Literal["property", "lemma"] = "property"
    doc: str = ""


@dataclass(frozen=True)
class StepProperty:
    name: str
    expr: Expr
    doc: str = ""


@dataclass(frozen=True)
class Spec:
    name: str
    state: Mapping[str, Sort]
    init: Mapping[str, int | bool]
    actions: tuple[Action, ...]
    invariants: tuple[Invariant, ...] = ()
    step_properties: tuple[StepProperty, ...] = ()
    config: tuple[str, ...] = ()
    assumptions: tuple[Expr, ...] = ()
    doc: str = ""

    def __post_init__(self) -> None:
        validate(self)

    # -- lookups -----------------------------------------------------------
    def action(self, name: str) -> Action:
        for a in self.actions:
            if a.name == name:
                return a
        raise KeyError(f"spec {self.name!r} has no action {name!r}")

    @property
    def properties(self) -> tuple[Invariant, ...]:
        return tuple(i for i in self.invariants if i.kind == "property")

    @property
    def lemmas(self) -> tuple[Invariant, ...]:
        return tuple(i for i in self.invariants if i.kind == "lemma")

    def sort_of(self, name: str) -> Sort:
        if name in self.state:
            return self.state[name]
        if name in self.config:
            return INT
        raise KeyError(name)

    def without_guard(self, action: str, label: str) -> Spec:
        """A copy of this spec with one guard removed (used for mutation analysis)."""
        actions = []
        for a in self.actions:
            if a.name == action:
                a.guard(label)  # raises if missing
                a = Action(
                    a.name,
                    a.params,
                    tuple(g for g in a.guards if g.label != label),
                    a.updates,
                    a.doc,
                )
            actions.append(a)
        return Spec(
            name=f"{self.name} without {action}.{label}",
            state=self.state,
            init=self.init,
            actions=tuple(actions),
            invariants=self.invariants,
            step_properties=self.step_properties,
            config=self.config,
            assumptions=self.assumptions,
            doc=self.doc,
        )


# ---------------------------------------------------------------------------
# Type checking
# ---------------------------------------------------------------------------


@dataclass
class _Ctx:
    spec: Spec
    params: frozenset[str] = frozenset()
    bound: frozenset[str] = frozenset()
    allow_post: bool = False
    in_forall: bool = False


def typecheck(e: Expr, spec: Spec, *, params: tuple[str, ...] = (), allow_post: bool = False) -> Sort:
    """Return the sort of ``e`` or raise :class:`SpecError`."""
    return _tc(e, _Ctx(spec, frozenset(params), frozenset(), allow_post))


def _tc(e: Expr, c: _Ctx) -> Sort:
    if isinstance(e, Const):
        return BOOL if isinstance(e.value, bool) else INT
    if isinstance(e, Var):
        try:
            return c.spec.sort_of(e.name)
        except KeyError:
            raise SpecError(f"unknown variable {e.name!r}") from None
    if isinstance(e, Post):
        if not c.allow_post:
            raise SpecError(f"{e.name}' (post-state) is only allowed in step properties")
        if e.name not in c.spec.state:
            raise SpecError(f"unknown state variable {e.name!r}")
        return c.spec.state[e.name]
    if isinstance(e, Param):
        if e.name not in c.params:
            raise SpecError(f"unknown parameter {e.name!r}")
        return INT
    if isinstance(e, Bound):
        # Bare bound variables are only legal in the positions handled by
        # Select and ==/!= below, which never reach this branch.
        raise SpecError(
            f"bound variable {e.name!r} may only be used as a map index "
            "or compared with ==/!= against another bound variable"
        )
    if isinstance(e, Select):
        ms = _tc(e.map, c)
        if not isinstance(ms, MapSort):
            raise SpecError(f"indexing a non-map: {e!r}")
        if isinstance(e.index, Bound):
            _check_bound(e.index, c)
        elif _tc(e.index, c) is not INT:
            raise SpecError(f"map index must be Int: {e!r}")
        return ms.value
    if isinstance(e, Store):
        if c.in_forall:
            raise SpecError("map updates are not allowed inside forall")
        ms = _tc(e.map, c)
        if not isinstance(ms, MapSort):
            raise SpecError(f"updating a non-map: {e!r}")
        if _tc(e.index, c) is not INT:
            raise SpecError(f"map index must be Int: {e!r}")
        if _tc(e.value, c) is not ms.value:
            raise SpecError(f"stored value has the wrong sort: {e!r}")
        return ms
    if isinstance(e, BinOp):
        if e.op in EQUALITY_OPS and (isinstance(e.left, Bound) or isinstance(e.right, Bound)):
            if not (isinstance(e.left, Bound) and isinstance(e.right, Bound)):
                raise SpecError(f"bound variables may only be compared with other bound variables: {e!r}")
            _check_bound(e.left, c)
            _check_bound(e.right, c)
            return BOOL
        ls, rs = _tc(e.left, c), _tc(e.right, c)
        if e.op in ARITH_OPS:
            _expect(ls, rs, INT, e)
            return INT
        if e.op in ORDER_OPS:
            _expect(ls, rs, INT, e)
            return BOOL
        if e.op in EQUALITY_OPS:
            if ls != rs or not isinstance(ls, Scalar):
                raise SpecError(f"== and != compare two scalars of the same sort: {e!r}")
            return BOOL
        if e.op in BOOL_OPS:
            _expect(ls, rs, BOOL, e)
            return BOOL
        raise SpecError(f"unknown operator {e.op}")
    if isinstance(e, Not):
        if _tc(e.arg, c) is not BOOL:
            raise SpecError(f"'not' needs a Bool: {e!r}")
        return BOOL
    if isinstance(e, Ite):
        if _tc(e.cond, c) is not BOOL:
            raise SpecError(f"if-condition must be Bool: {e!r}")
        ts, es = _tc(e.then, c), _tc(e.orelse, c)
        if ts != es:
            raise SpecError(f"if-branches have different sorts: {e!r}")
        return ts
    if isinstance(e, ForAll):
        clash = set(e.vars) & (c.bound | c.params | set(c.spec.state) | set(c.spec.config))
        if clash or len(set(e.vars)) != len(e.vars):
            raise SpecError(f"forall rebinds a name: {sorted(clash) or e.vars}")
        inner = _Ctx(c.spec, c.params, c.bound | set(e.vars), c.allow_post, True)
        if _tc(e.body, inner) is not BOOL:
            raise SpecError(f"forall body must be Bool: {e!r}")
        return BOOL
    raise SpecError(f"unknown expression node {type(e).__name__}")


def _check_bound(b: Bound, c: _Ctx) -> None:
    if b.name not in c.bound:
        raise SpecError(f"unbound variable {b.name!r}")


def _expect(ls: Sort, rs: Sort, want: Scalar, e: Expr) -> None:
    if ls is not want or rs is not want:
        raise SpecError(f"operator needs {want.value} operands: {e!r}")


def _mentions_post(e: Expr) -> bool:
    if isinstance(e, Post):
        return True
    return any(_mentions_post(ch) for ch in _children(e))


def _children(e: Expr) -> tuple[Expr, ...]:
    if isinstance(e, Select):
        return (e.map, e.index)
    if isinstance(e, Store):
        return (e.map, e.index, e.value)
    if isinstance(e, BinOp):
        return (e.left, e.right)
    if isinstance(e, Not):
        return (e.arg,)
    if isinstance(e, Ite):
        return (e.cond, e.then, e.orelse)
    if isinstance(e, ForAll):
        return (e.body,)
    return ()


def validate(spec: Spec) -> None:
    """Check that a spec is well-formed. Called automatically on construction."""
    names = set(spec.state)
    if overlap := names & set(spec.config):
        raise SpecError(f"names used for both state and config: {sorted(overlap)}")
    if set(spec.init) != names:
        missing, extra = names - set(spec.init), set(spec.init) - names
        raise SpecError(f"init must cover exactly the state (missing {missing}, extra {extra})")
    for name, sort in spec.state.items():
        v = spec.init[name]
        want = sort.value if isinstance(sort, MapSort) else sort
        if (want is BOOL) != isinstance(v, bool):
            raise SpecError(f"init value for {name!r} has the wrong sort")
    for a in spec.assumptions:
        if typecheck(a, spec) is not BOOL:
            raise SpecError(f"assumption must be Bool: {a!r}")
    seen_actions: set[str] = set()
    for act in spec.actions:
        if act.name in seen_actions:
            raise SpecError(f"duplicate action {act.name!r}")
        seen_actions.add(act.name)
        if len(set(act.params)) != len(act.params):
            raise SpecError(f"{act.name}: duplicate parameter")
        if clash := set(act.params) & (names | set(spec.config)):
            raise SpecError(f"{act.name}: parameter shadows a variable: {sorted(clash)}")
        labels = [g.label for g in act.guards]
        if len(set(labels)) != len(labels):
            raise SpecError(f"{act.name}: duplicate guard label")
        for g in act.guards:
            if typecheck(g.expr, spec, params=act.params) is not BOOL:
                raise SpecError(f"{act.name}.{g.label}: guard must be Bool")
        for var, upd in act.updates.items():
            if var not in spec.state:
                raise SpecError(f"{act.name}: updates unknown or read-only variable {var!r}")
            if typecheck(upd, spec, params=act.params) != spec.state[var]:
                raise SpecError(f"{act.name}: update of {var!r} has the wrong sort")
    for inv in spec.invariants:
        if inv.kind not in ("property", "lemma"):
            raise SpecError(f"{inv.name}: kind must be 'property' or 'lemma'")
        if typecheck(inv.expr, spec) is not BOOL:
            raise SpecError(f"invariant {inv.name!r} must be Bool")
    for sp in spec.step_properties:
        if typecheck(sp.expr, spec, allow_post=True) is not BOOL:
            raise SpecError(f"step property {sp.name!r} must be Bool")
        if not _mentions_post(sp.expr):
            raise SpecError(f"step property {sp.name!r} never mentions the post-state")
    all_names = [i.name for i in spec.invariants] + [s.name for s in spec.step_properties]
    if len(set(all_names)) != len(all_names):
        raise SpecError("invariant and step-property names must be unique")
