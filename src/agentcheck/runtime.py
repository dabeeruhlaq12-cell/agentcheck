"""The enforcement runtime: a gate between an agent and the actions it requests.

:class:`Enforcer` holds the authoritative state of the transition system.
For every request it

1. validates the parameters,
2. evaluates each guard of the action — the very IR expressions the prover
   reasoned about — on the current state,
3. if any guard fails, denies and records which ones,
4. otherwise computes the post-state, optionally re-checks every invariant
   and step property on it (a monitor that should never fire if the proofs
   hold), runs the side effect, and only then commits.

Steps 2–4 happen under a lock, so two concurrent requests cannot both pass
a guard that only one of them should (the time-of-check/time-of-use race
behind most real duplicate payments).
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, TypeVar

from .audit import AuditLog
from .pyeval import MapVal, evaluate
from .spec import Spec
from .z3backend import initial_state

__all__ = ["Decision", "Denied", "Enforcer", "InvariantBreach", "RequestError", "StateView"]

T = TypeVar("T")


class StateView:
    """Read-only access to one state of the transition system."""

    def __init__(self, state: Mapping[str, object]):
        self._state = state

    def __getitem__(self, var: str) -> object:
        return self._state[var]

    def get(self, var: str, key: int) -> object:
        m = self._state[var]
        assert isinstance(m, MapVal)
        return m.get_value(key)


class RequestError(ValueError):
    """The request itself is malformed (unknown action, bad parameters)."""


class InvariantBreach(RuntimeError):
    """The monitor saw a state the proofs say is unreachable. Nothing was committed."""


@dataclass(frozen=True)
class Decision:
    allowed: bool
    action: str
    params: Mapping[str, int]
    failed_guards: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    audit_seq: int | None = None
    result: Any = field(default=None, compare=False)

    def explain(self) -> str:
        if self.allowed:
            return f"{self.action}: allowed"
        why = "; ".join(
            f"{g} ({r})" if r else g for g, r in zip(self.failed_guards, self.reasons, strict=True)
        )
        return f"{self.action}: denied by {why}"


class Denied(Exception):
    def __init__(self, decision: Decision):
        super().__init__(decision.explain())
        self.decision = decision


class Enforcer:
    """Serialises agent actions through the guards of a proved spec.

    Args:
        spec: the specification. Run :func:`agentcheck.z3backend.prove` on it
            (the CLI and test-suite do) — the runtime does not re-prove it.
        config: concrete values for the spec's config constants. They must
            satisfy the spec's assumptions, or the proofs don't apply.
        audit: where to record decisions. A fresh in-memory log by default.
        monitor: re-check every invariant and step property after each
            allowed action. Costs time proportional to the state size (pairs
            of records for two-variable properties); worth keeping on unless
            measured otherwise.
    """

    def __init__(
        self,
        spec: Spec,
        config: Mapping[str, int],
        *,
        audit: AuditLog | None = None,
        monitor: bool = True,
    ):
        if set(config) != set(spec.config):
            raise RequestError(f"config must set exactly {sorted(spec.config)}, got {sorted(config)}")
        for k, v in config.items():
            _require_int(k, v)
        for a in spec.assumptions:
            if not evaluate(a, dict(config)):
                raise RequestError(f"config violates the spec's assumption {a!r}")
        self.spec = spec
        self.config = dict(config)
        self.audit = audit if audit is not None else AuditLog()
        self.monitor = monitor
        self._state = initial_state(spec, config)
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    def snapshot(self) -> dict[str, object]:
        """A copy of the current state (maps are immutable, so a shallow copy is safe)."""
        with self._lock:
            return {k: v for k, v in self._state.items() if k not in self.config}

    def read(self, var: str, key: int | None = None) -> object:
        with self._lock:
            v = self._state[var]
            if key is None:
                return v
            assert isinstance(v, MapVal)
            return v.get_value(key)

    # ------------------------------------------------------------------
    def check(self, action: str, params: Mapping[str, int]) -> Decision:
        """Would ``action`` be allowed right now? Changes nothing, records nothing."""
        with self._lock:
            act, params = self._validate(action, params)
            return self._decide(act.name, params)

    def submit(
        self,
        action: str,
        params: Mapping[str, int],
        *,
        effect: Callable[[StateView], T] | None = None,
        note: str = "",
    ) -> Decision:
        """Check, run ``effect`` and commit atomically.

        ``effect`` receives a read-only view of the state the guards were
        checked against, so it acts on exactly the values that were approved
        (reading them again outside the lock would reopen the race).

        If a guard fails, nothing happens except an audit entry. If ``effect``
        raises, the transition is not committed, the failure is audited and
        the exception propagates. An effect that fails *after* doing something
        irreversible (a transfer that went out but timed out) is outside what
        any gate can see: give the downstream system an idempotency key, such
        as the vendor reference, so retries are harmless.
        """
        with self._lock:
            act, params = self._validate(action, params)
            decision = self._decide(act.name, params)
            if not decision.allowed:
                rec = self.audit.append(
                    act.name,
                    params,
                    allowed=False,
                    failed_guards=decision.failed_guards,
                    note=note,
                )
                return _with_seq(decision, rec.seq)

            post = dict(self._state)
            for var, upd in act.updates.items():
                post[var] = evaluate(upd, self._state, params=params)
            if self.monitor:
                self._monitor(self._state, post)

            result = None
            if effect is not None:
                try:
                    result = effect(StateView(self._state))
                except Exception as exc:
                    self.audit.append(
                        act.name,
                        params,
                        allowed=True,
                        note=f"effect failed, not committed: {type(exc).__name__}",
                    )
                    raise
            self._state = post
            rec = self.audit.append(act.name, params, allowed=True, note=note)
            return Decision(True, act.name, params, audit_seq=rec.seq, result=result)

    def require(self, action: str, params: Mapping[str, int], **kw: Any) -> Decision:
        """Like :meth:`submit` but raises :class:`Denied` instead of returning a denial."""
        d = self.submit(action, params, **kw)
        if not d.allowed:
            raise Denied(d)
        return d

    # ------------------------------------------------------------------
    def _validate(self, action: str, params: Mapping[str, int]):  # type: ignore[no-untyped-def]
        try:
            act = self.spec.action(action)
        except KeyError:
            raise RequestError(f"unknown action {action!r}") from None
        missing = set(act.params) - set(params)
        extra = set(params) - set(act.params)
        if missing or extra:
            raise RequestError(
                f"{action}: expected parameters {list(act.params)}, "
                f"missing {sorted(missing)}, unexpected {sorted(extra)}"
            )
        for k, v in params.items():
            _require_int(f"{action}.{k}", v)
        return act, {p: params[p] for p in act.params}

    def _decide(self, action: str, params: Mapping[str, int]) -> Decision:
        act = self.spec.action(action)
        failed = [g for g in act.guards if not evaluate(g.expr, self._state, params=params)]
        if failed:
            return Decision(
                False,
                action,
                params,
                tuple(g.label for g in failed),
                tuple(g.doc for g in failed),
            )
        return Decision(True, action, params)

    def _monitor(self, pre: Mapping[str, object], post: Mapping[str, object]) -> None:
        for inv in self.spec.invariants:
            if not evaluate(inv.expr, post):
                raise InvariantBreach(f"invariant {inv.name} would be violated")
        for sp in self.spec.step_properties:
            if not evaluate(sp.expr, pre, post=post):
                raise InvariantBreach(f"step property {sp.name} would be violated")


def _with_seq(d: Decision, seq: int) -> Decision:
    return Decision(d.allowed, d.action, d.params, d.failed_guards, d.reasons, seq, d.result)


def _require_int(name: str, v: object) -> None:
    if isinstance(v, bool) or not isinstance(v, int):
        raise RequestError(f"{name} must be an int, got {type(v).__name__}")
