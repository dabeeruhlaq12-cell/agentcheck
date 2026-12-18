"""Concrete evaluation of IR expressions: the runtime's back end.

Values are Python ``int`` (unbounded, like SMT ``Int``), ``bool`` and
:class:`MapVal`, an immutable map with a default value (like an SMT array
built from a constant array and a finite number of stores).

Quantifiers are decided *exactly*, not sampled. The type checker only lets
a bound variable appear as a map index or in ``==``/``!=`` against another
bound variable. Under that restriction a formula ``forall x1..xk. body``
cannot tell apart two integers that are both outside the maps' finite
support except by whether they are equal to each other, so it is enough to
try every key in the support plus ``k`` fresh, pairwise distinct integers.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field

from .ir import (
    BinOp,
    Bound,
    Const,
    Expr,
    ForAll,
    Ite,
    Not,
    Op,
    Param,
    Post,
    Select,
    Store,
    Var,
)

__all__ = ["EvalError", "MapVal", "Value", "evaluate"]


class EvalError(RuntimeError):
    pass


class MapVal(Mapping[int, "int | bool"]):
    """An immutable total map from ``int`` to a scalar, with a default value.

    Only keys whose value differs from the default are stored, so two maps are
    equal exactly when they agree on every integer.
    """

    __slots__ = ("_default", "_entries", "_hash")

    def __init__(self, default: int | bool, entries: Mapping[int, int | bool] | None = None):
        self._default = default
        self._entries: dict[int, int | bool] = {
            k: v for k, v in (entries or {}).items() if v != default or type(v) is not type(default)
        }
        self._hash: int | None = None

    @property
    def default(self) -> int | bool:
        return self._default

    def get_value(self, key: int) -> int | bool:
        return self._entries.get(key, self._default)

    def set(self, key: int, value: int | bool) -> MapVal:
        entries = dict(self._entries)
        entries[key] = value
        return MapVal(self._default, entries)

    def support(self) -> Iterable[int]:
        """Keys whose value differs from the default."""
        return self._entries.keys()

    # Mapping protocol over the *support* (handy for printing and JSON).
    def __getitem__(self, key: int) -> int | bool:
        return self.get_value(key)

    def __iter__(self) -> Iterator[int]:
        return iter(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, MapVal):
            return NotImplemented
        return self._default == other._default and self._entries == other._entries

    def __hash__(self) -> int:
        if self._hash is None:
            self._hash = hash((self._default, frozenset(self._entries.items())))
        return self._hash

    def __repr__(self) -> str:
        return f"MapVal(default={self._default!r}, {self._entries!r})"


Value = "int | bool | MapVal"


@dataclass
class Env:
    state: Mapping[str, object]
    post: Mapping[str, object] | None = None
    params: Mapping[str, int] = field(default_factory=dict)
    bound: dict[str, int] = field(default_factory=dict)


def evaluate(
    e: Expr,
    state: Mapping[str, object],
    *,
    params: Mapping[str, int] | None = None,
    post: Mapping[str, object] | None = None,
) -> object:
    """Evaluate ``e`` in ``state`` (which must also contain config values)."""
    return _ev(e, Env(state, post, dict(params or {})))


def _ev(e: Expr, env: Env) -> object:
    if isinstance(e, Const):
        return e.value
    if isinstance(e, Var):
        try:
            return env.state[e.name]
        except KeyError:
            raise EvalError(f"no value for {e.name!r}") from None
    if isinstance(e, Post):
        if env.post is None:
            raise EvalError("post-state read outside a step property")
        return env.post[e.name]
    if isinstance(e, Param):
        try:
            return env.params[e.name]
        except KeyError:
            raise EvalError(f"missing parameter {e.name!r}") from None
    if isinstance(e, Bound):
        return env.bound[e.name]
    if isinstance(e, Select):
        m = _ev(e.map, env)
        assert isinstance(m, MapVal)
        return m.get_value(_int(_ev(e.index, env)))
    if isinstance(e, Store):
        m = _ev(e.map, env)
        assert isinstance(m, MapVal)
        return m.set(_int(_ev(e.index, env)), _ev(e.value, env))  # type: ignore[arg-type]
    if isinstance(e, Not):
        return not _bool(_ev(e.arg, env))
    if isinstance(e, Ite):
        return _ev(e.then, env) if _bool(_ev(e.cond, env)) else _ev(e.orelse, env)
    if isinstance(e, BinOp):
        return _binop(e, env)
    if isinstance(e, ForAll):
        return _forall(e, env)
    raise EvalError(f"unknown node {type(e).__name__}")


def _binop(e: BinOp, env: Env) -> object:
    op = e.op
    # Short-circuit boolean operators (sound: the logic is total and pure).
    if op is Op.AND:
        return _bool(_ev(e.left, env)) and _bool(_ev(e.right, env))
    if op is Op.OR:
        return _bool(_ev(e.left, env)) or _bool(_ev(e.right, env))
    if op is Op.IMPLIES:
        return (not _bool(_ev(e.left, env))) or _bool(_ev(e.right, env))
    a, b = _ev(e.left, env), _ev(e.right, env)
    if op is Op.EQ:
        return a == b and type(a) is type(b)
    if op is Op.NE:
        return not (a == b and type(a) is type(b))
    x, y = _int(a), _int(b)
    if op is Op.ADD:
        return x + y
    if op is Op.SUB:
        return x - y
    if op is Op.MUL:
        return x * y
    if op is Op.LT:
        return x < y
    if op is Op.LE:
        return x <= y
    if op is Op.GT:
        return x > y
    if op is Op.GE:
        return x >= y
    raise EvalError(f"unknown operator {op}")


def _forall(e: ForAll, env: Env) -> bool:
    support: set[int] = set(env.bound.values())
    for source in (env.state, env.post or {}):
        for v in source.values():
            if isinstance(v, MapVal):
                support.update(v.support())
    start = max((abs(k) for k in support), default=0) + 1
    fresh = [start + n for n in range(len(e.vars))]
    candidates = sorted(support) + fresh
    saved = dict(env.bound)
    try:
        for combo in itertools.product(candidates, repeat=len(e.vars)):
            env.bound.update(zip(e.vars, combo, strict=True))
            if not _bool(_ev(e.body, env)):
                return False
        return True
    finally:
        env.bound.clear()
        env.bound.update(saved)


def counterexample(
    e: ForAll, state: Mapping[str, object], *, post: Mapping[str, object] | None = None
) -> dict[str, int] | None:
    """Return a binding of ``e``'s variables that falsifies its body, if any."""
    env = Env(state, post)
    support: set[int] = set()
    for source in (state, post or {}):
        for v in source.values():
            if isinstance(v, MapVal):
                support.update(v.support())
    start = max((abs(k) for k in support), default=0) + 1
    candidates = sorted(support) + [start + n for n in range(len(e.vars))]
    for combo in itertools.product(candidates, repeat=len(e.vars)):
        env.bound = dict(zip(e.vars, combo, strict=True))
        if not _bool(_ev(e.body, env)):
            return env.bound
    return None


__all__ += ["counterexample"]


def _int(v: object) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        raise EvalError(f"expected Int, got {v!r}")
    return v


def _bool(v: object) -> bool:
    if not isinstance(v, bool):
        raise EvalError(f"expected Bool, got {v!r}")
    return v
