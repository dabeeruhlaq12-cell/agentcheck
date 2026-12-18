"""A small, typed expression language for transition-system specifications.

Every guard, update and invariant in an AgentCheck spec is a tree of the
nodes defined here. The same tree is interpreted by two independent
back ends:

* :mod:`agentcheck.z3backend` lowers it to SMT for the proofs, and
* :mod:`agentcheck.pyeval` evaluates it on concrete state at run time.

Keeping a single source of truth is the point of the design: the runtime
enforces exactly the formulas the prover checked, rather than a hand-written
re-implementation of them.

Expressions are built with ordinary Python operators::

    status = Var("status")
    i = Param("i")
    guard = (status[i] == RECEIVED) & (Var("spent") + amount[i] <= limit)

Python's ``and``/``or``/``not`` cannot be overloaded, so use ``&``, ``|``
and ``~`` instead. Using an expression in a Python ``if`` raises
:class:`TypeError` to catch that mistake early.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

__all__ = [
    "BOOL",
    "INT",
    "BinOp",
    "Bound",
    "Const",
    "Expr",
    "ExprLike",
    "ForAll",
    "Ite",
    "MapSort",
    "Not",
    "Op",
    "Param",
    "Post",
    "Scalar",
    "Select",
    "Sort",
    "Store",
    "Var",
    "conj",
    "implies",
    "ite",
    "lift",
]


class Scalar(Enum):
    """Scalar sorts. Integers are mathematical (unbounded) integers."""

    INT = "Int"
    BOOL = "Bool"


INT = Scalar.INT
BOOL = Scalar.BOOL


@dataclass(frozen=True)
class MapSort:
    """A total map from integers to a scalar sort (an SMT array)."""

    value: Scalar

    def __str__(self) -> str:
        return f"Map[Int, {self.value.value}]"


Sort = Scalar | MapSort


class Op(Enum):
    ADD = "+"
    SUB = "-"
    MUL = "*"
    EQ = "=="
    NE = "!="
    LT = "<"
    LE = "<="
    GT = ">"
    GE = ">="
    AND = "and"
    OR = "or"
    IMPLIES = "=>"


ARITH_OPS = frozenset({Op.ADD, Op.SUB, Op.MUL})
ORDER_OPS = frozenset({Op.LT, Op.LE, Op.GT, Op.GE})
EQUALITY_OPS = frozenset({Op.EQ, Op.NE})
BOOL_OPS = frozenset({Op.AND, Op.OR, Op.IMPLIES})


class Expr:
    """Base class of all expression nodes.

    Nodes compare by identity (``==`` builds an equality *expression*), so
    use :meth:`same` for structural comparison.
    """

    __slots__ = ()

    # --- arithmetic -------------------------------------------------------
    def __add__(self, other: ExprLike) -> Expr:
        return BinOp(Op.ADD, self, lift(other))

    def __radd__(self, other: ExprLike) -> Expr:
        return BinOp(Op.ADD, lift(other), self)

    def __sub__(self, other: ExprLike) -> Expr:
        return BinOp(Op.SUB, self, lift(other))

    def __rsub__(self, other: ExprLike) -> Expr:
        return BinOp(Op.SUB, lift(other), self)

    def __mul__(self, other: ExprLike) -> Expr:
        return BinOp(Op.MUL, self, lift(other))

    def __rmul__(self, other: ExprLike) -> Expr:
        return BinOp(Op.MUL, lift(other), self)

    # --- comparisons ------------------------------------------------------
    def __eq__(self, other: object) -> Expr:  # type: ignore[override]
        return BinOp(Op.EQ, self, lift(other))  # type: ignore[arg-type]

    def __ne__(self, other: object) -> Expr:  # type: ignore[override]
        return BinOp(Op.NE, self, lift(other))  # type: ignore[arg-type]

    def __lt__(self, other: ExprLike) -> Expr:
        return BinOp(Op.LT, self, lift(other))

    def __le__(self, other: ExprLike) -> Expr:
        return BinOp(Op.LE, self, lift(other))

    def __gt__(self, other: ExprLike) -> Expr:
        return BinOp(Op.GT, self, lift(other))

    def __ge__(self, other: ExprLike) -> Expr:
        return BinOp(Op.GE, self, lift(other))

    # --- boolean ----------------------------------------------------------
    def __and__(self, other: ExprLike) -> Expr:
        return BinOp(Op.AND, self, lift(other))

    def __rand__(self, other: ExprLike) -> Expr:
        return BinOp(Op.AND, lift(other), self)

    def __or__(self, other: ExprLike) -> Expr:
        return BinOp(Op.OR, self, lift(other))

    def __ror__(self, other: ExprLike) -> Expr:
        return BinOp(Op.OR, lift(other), self)

    def __invert__(self) -> Expr:
        return Not(self)

    def implies(self, other: ExprLike) -> Expr:
        return BinOp(Op.IMPLIES, self, lift(other))

    # --- maps -------------------------------------------------------------
    def __getitem__(self, index: ExprLike) -> Expr:
        return Select(self, lift(index))

    def store(self, index: ExprLike, value: ExprLike) -> Expr:
        return Store(self, lift(index), lift(value))

    # --- guard rails ------------------------------------------------------
    def __bool__(self) -> bool:
        raise TypeError(
            "AgentCheck expressions have no Python truth value; use &, | and ~ instead of and, or and not"
        )

    __hash__ = object.__hash__

    def same(self, other: Expr) -> bool:
        """Structural equality."""
        return _same(self, other)

    def __repr__(self) -> str:
        return show(self)


ExprLike = Expr | int | bool


@dataclass(frozen=True, eq=False, repr=False)
class Const(Expr):
    value: int | bool


@dataclass(frozen=True, eq=False, repr=False)
class Var(Expr):
    """A state variable (scalar or map), read in the pre-state."""

    name: str


@dataclass(frozen=True, eq=False, repr=False)
class Post(Expr):
    """A state variable read in the post-state. Only valid in step properties."""

    name: str


@dataclass(frozen=True, eq=False, repr=False)
class Param(Expr):
    """An integer action parameter, chosen by the agent."""

    name: str


@dataclass(frozen=True, eq=False, repr=False)
class Bound(Expr):
    """A variable bound by an enclosing :class:`ForAll`."""

    name: str


@dataclass(frozen=True, eq=False, repr=False)
class Select(Expr):
    map: Expr
    index: Expr


@dataclass(frozen=True, eq=False, repr=False)
class Store(Expr):
    map: Expr
    index: Expr
    value: Expr


@dataclass(frozen=True, eq=False, repr=False)
class BinOp(Expr):
    op: Op
    left: Expr
    right: Expr


@dataclass(frozen=True, eq=False, repr=False)
class Not(Expr):
    arg: Expr


@dataclass(frozen=True, eq=False, repr=False)
class Ite(Expr):
    cond: Expr
    then: Expr
    orelse: Expr


@dataclass(frozen=True, eq=False, repr=False)
class ForAll(Expr):
    """Universal quantification over integers.

    Bound variables may only be used as map indices or compared with ``==``
    and ``!=``. That restriction is checked by :func:`agentcheck.spec.typecheck`
    and is what lets the runtime monitor decide quantified formulas exactly
    by enumerating a finite set of witnesses (see :mod:`agentcheck.pyeval`).
    """

    vars: tuple[str, ...]
    body: Expr


def lift(value: ExprLike) -> Expr:
    """Turn a Python ``int``/``bool`` into a :class:`Const`."""
    if isinstance(value, Expr):
        return value
    if isinstance(value, bool | int):
        return Const(value)
    raise TypeError(f"cannot use {value!r} ({type(value).__name__}) in an expression")


def implies(a: ExprLike, b: ExprLike) -> Expr:
    return BinOp(Op.IMPLIES, lift(a), lift(b))


def ite(cond: ExprLike, then: ExprLike, orelse: ExprLike) -> Expr:
    return Ite(lift(cond), lift(then), lift(orelse))


def conj(*parts: ExprLike) -> Expr:
    """Conjunction of zero or more expressions (``True`` when empty)."""
    if not parts:
        return Const(True)
    result = lift(parts[0])
    for part in parts[1:]:
        result = BinOp(Op.AND, result, lift(part))
    return result


def forall(names: str | tuple[str, ...], body_fn) -> Expr:  # type: ignore[no-untyped-def]
    """Convenience: ``forall("i", lambda i: status[i] >= 0)``."""
    if isinstance(names, str):
        names = tuple(names.split())
    bound = [Bound(n) for n in names]
    return ForAll(tuple(names), lift(body_fn(*bound)))


__all__ += ["forall"]


def _same(a: Expr, b: Expr) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, Const):
        return type(a.value) is type(b.value) and a.value == b.value  # type: ignore[attr-defined]
    if isinstance(a, Var | Post | Param | Bound):
        return a.name == b.name  # type: ignore[attr-defined]
    if isinstance(a, Select):
        return _same(a.map, b.map) and _same(a.index, b.index)  # type: ignore[attr-defined]
    if isinstance(a, Store):
        return (
            _same(a.map, b.map)  # type: ignore[attr-defined]
            and _same(a.index, b.index)  # type: ignore[attr-defined]
            and _same(a.value, b.value)  # type: ignore[attr-defined]
        )
    if isinstance(a, BinOp):
        return a.op is b.op and _same(a.left, b.left) and _same(a.right, b.right)  # type: ignore[attr-defined]
    if isinstance(a, Not):
        return _same(a.arg, b.arg)  # type: ignore[attr-defined]
    if isinstance(a, Ite):
        return (
            _same(a.cond, b.cond)  # type: ignore[attr-defined]
            and _same(a.then, b.then)  # type: ignore[attr-defined]
            and _same(a.orelse, b.orelse)  # type: ignore[attr-defined]
        )
    if isinstance(a, ForAll):
        return a.vars == b.vars and _same(a.body, b.body)  # type: ignore[attr-defined]
    raise TypeError(f"unknown node {type(a).__name__}")


def show(e: Expr) -> str:
    """Render an expression as readable text (used in reports and errors)."""
    if isinstance(e, Const):
        return str(e.value).lower() if isinstance(e.value, bool) else str(e.value)
    if isinstance(e, Var | Param | Bound):
        return e.name
    if isinstance(e, Post):
        return f"{e.name}'"
    if isinstance(e, Select):
        return f"{show(e.map)}[{show(e.index)}]"
    if isinstance(e, Store):
        return f"{show(e.map)}{{{show(e.index)} := {show(e.value)}}}"
    if isinstance(e, BinOp):
        return f"({show(e.left)} {e.op.value} {show(e.right)})"
    if isinstance(e, Not):
        return f"not {show(e.arg)}"
    if isinstance(e, Ite):
        return f"(if {show(e.cond)} then {show(e.then)} else {show(e.orelse)})"
    if isinstance(e, ForAll):
        return f"(forall {', '.join(e.vars)}. {show(e.body)})"
    raise TypeError(f"unknown node {type(e).__name__}")
