"""An independent, hand-written implementation of the invoice rules.

It shares no code with the spec or the IR. The differential tests drive it
and the Enforcer with the same random requests and require identical
decisions, which catches mistakes in the spec's guards/updates *and* in the
IR evaluator that a proof alone would not (a proof shows the spec is
consistent with its properties, not that it says what a human meant).
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Record:
    status: str
    amount: int
    requester: int
    ref: int
    approvers: list[int] = field(default_factory=list)
    approved_amount: int = 0


@dataclass
class ReferenceAP:
    budget_limit: int
    dual_approval_threshold: int
    records: dict[int, Record] = field(default_factory=dict)
    paid_refs: set[int] = field(default_factory=set)
    spent: int = 0

    def receive(self, i: int, amt: int, who: int, vendor_ref: int) -> bool:
        if i in self.records or amt <= 0 or who < 1:
            return False
        self.records[i] = Record("received", amt, who, vendor_ref)
        return True

    def approve(self, i: int, who: int) -> bool:
        r = self.records.get(i)
        if r is None or r.status != "received" or who < 1:
            return False
        if who == r.requester or who in r.approvers[:1] or len(r.approvers) >= 2:
            return False
        r.approvers.append(who)
        r.approved_amount = r.amount
        return True

    def amend(self, i: int, new_amount: int) -> bool:
        r = self.records.get(i)
        if r is None or r.status != "received" or new_amount <= 0:
            return False
        r.amount = new_amount
        r.approvers.clear()
        return True

    def reject(self, i: int) -> bool:
        r = self.records.get(i)
        if r is None or r.status != "received":
            return False
        r.status = "rejected"
        return True

    def pay(self, i: int) -> bool:
        r = self.records.get(i)
        if r is None or r.status != "received":
            return False
        needed = 2 if r.amount > self.dual_approval_threshold else 1
        if len(r.approvers) < needed:
            return False
        if r.amount != r.approved_amount:
            return False
        if r.ref in self.paid_refs or self.spent + r.amount > self.budget_limit:
            return False
        r.status = "paid"
        self.paid_refs.add(r.ref)
        self.spent += r.amount
        return True
