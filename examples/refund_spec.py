"""The smallest useful spec: refunds under a limit. Used in the README.

Run:  python examples/refund_spec.py
"""

from __future__ import annotations

from agentcheck import INT, Action, Guard, Invariant, Param, Spec, Var
from agentcheck.runtime import Enforcer
from agentcheck.z3backend import prove

balance, limit = Var("balance"), Var("limit")
amt = Param("amt")

SPEC = Spec(
    name="refunds",
    config=("limit",),
    assumptions=(limit >= 0,),
    state={"balance": INT},
    init={"balance": 0},
    actions=(
        Action(
            "refund",
            ("amt",),
            guards=(
                Guard("positive", amt > 0),
                Guard("under_limit", balance + amt <= limit, "daily refund limit"),
            ),
            updates={"balance": balance + amt},
        ),
    ),
    invariants=(Invariant("WithinLimit", balance <= limit),),
)

if __name__ == "__main__":
    assert prove(SPEC).ok
    gate = Enforcer(SPEC, {"limit": 10_000})
    print(gate.submit("refund", {"amt": 2_500}).explain())
    print(gate.submit("refund", {"amt": 9_000}).explain())
