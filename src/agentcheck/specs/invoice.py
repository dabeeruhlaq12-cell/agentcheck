"""Accounts-payable rules for an invoice-processing agent.

The agent can register invoices, collect approvals, amend amounts, reject
and pay. The spec guarantees, for every reachable state and every config
that satisfies the assumptions:

* **NoPaymentWithoutApproval** – an invoice is paid only with enough
  approvals: one, or two above the dual-approval threshold.
* **SeparationOfDuties** – a paid invoice has a known requester and known
  approvers; nobody approves their own invoice, and the two approvals of a
  high-value invoice come from different people.
* **PaidAmountWasApproved** – the paid amount is the amount that was
  approved (amending an invoice withdraws its approvals).
* **BudgetNeverExceeded** – total payments never exceed the budget.
* **NoDuplicatePayment** – two different invoice records with the same
  vendor reference are never both paid (the classic duplicate-invoice
  fraud), which also rules out paying one record twice.

and, on every transition:

* **PaidRecordIsFrozen** – nothing about a paid invoice changes afterwards
  (status, amount, requester, vendor reference or approval record).
* **RejectionIsFinal** – a rejected invoice stays rejected.
* **SpendOnlyGrows** – the spent total never decreases.

Identifiers are integers. People are numbered from 1 (0 means "nobody");
``ref`` is a number standing for the vendor's own invoice reference (for
example a hash of vendor id + vendor invoice number).
"""

from __future__ import annotations

from ..ir import BOOL, INT, MapSort, Param, Post, Var, conj, forall, ite
from ..spec import Action, Guard, Invariant, Spec, StepProperty

# Invoice status codes (reports print these numbers: 0 none, 1 received, 2 paid, 3 rejected).
NONE, RECEIVED, PAID, REJECTED = 0, 1, 2, 3
STATUS_NAMES = {NONE: "none", RECEIVED: "received", PAID: "paid", REJECTED: "rejected"}

# Config.
budget = Var("budget_limit")
threshold = Var("dual_approval_threshold")

# State.
status = Var("status")
amount = Var("amount")
requester = Var("requester")
ref = Var("ref")
approvals = Var("approvals")
approver1 = Var("approver1")
approver2 = Var("approver2")
approved_amount = Var("approved_amount")
ref_paid = Var("ref_paid")
spent = Var("spent")

i, amt, who, r, new_amount = (
    Param("i"),
    Param("amt"),
    Param("who"),
    Param("vendor_ref"),
    Param("new_amount"),
)


def needed(x):  # type: ignore[no-untyped-def]
    """Approvals required for an amount."""
    return ite(x > threshold, 2, 1)


receive = Action(
    name="receive",
    params=("i", "amt", "who", "vendor_ref"),
    doc="Register a new invoice record `i` submitted by person `who`.",
    guards=(
        Guard("fresh_id", status[i] == NONE, "the record id is unused"),
        Guard("positive_amount", amt > 0, "invoices are for a positive amount"),
        Guard("known_requester", who >= 1, "a real person submits it"),
    ),
    updates={
        "status": status.store(i, RECEIVED),
        "amount": amount.store(i, amt),
        "requester": requester.store(i, who),
        "ref": ref.store(i, r),
        "approvals": approvals.store(i, 0),
        "approver1": approver1.store(i, 0),
        "approver2": approver2.store(i, 0),
    },
)

approve = Action(
    name="approve",
    params=("i", "who"),
    doc="Person `who` approves invoice `i` at its current amount.",
    guards=(
        Guard("is_open", status[i] == RECEIVED, "only open invoices can be approved"),
        Guard("known_approver", who >= 1, "a real person approves"),
        Guard("not_own_invoice", who != requester[i], "nobody approves their own invoice"),
        Guard("not_twice", who != approver1[i], "the same person cannot approve twice"),
        Guard("at_most_two", approvals[i] < 2, "two approvals is the maximum"),
    ),
    updates={
        "approvals": approvals.store(i, approvals[i] + 1),
        "approver1": approver1.store(i, ite(approvals[i] == 0, who, approver1[i])),
        "approver2": approver2.store(i, ite(approvals[i] == 1, who, approver2[i])),
        "approved_amount": approved_amount.store(i, amount[i]),
    },
)

amend = Action(
    name="amend",
    params=("i", "new_amount"),
    doc="Change the amount of an open invoice. Withdraws all approvals.",
    guards=(
        Guard("is_open", status[i] == RECEIVED, "paid or rejected invoices are frozen"),
        Guard("positive_amount", new_amount > 0, "invoices are for a positive amount"),
    ),
    updates={
        "amount": amount.store(i, new_amount),
        "approvals": approvals.store(i, 0),
        "approver1": approver1.store(i, 0),
        "approver2": approver2.store(i, 0),
    },
)

reject = Action(
    name="reject",
    params=("i",),
    doc="Reject an open invoice. Final.",
    guards=(Guard("is_open", status[i] == RECEIVED, "only open invoices can be rejected"),),
    updates={"status": status.store(i, REJECTED)},
)

pay = Action(
    name="pay",
    params=("i",),
    doc="Pay invoice `i` in full.",
    guards=(
        Guard("is_open", status[i] == RECEIVED, "only open invoices can be paid"),
        Guard("enough_approvals", approvals[i] >= needed(amount[i]), "approval policy is met"),
        Guard(
            "amount_unchanged",
            amount[i] == approved_amount[i],
            "pays exactly what was approved (defence in depth: amend already resets approvals)",
        ),
        Guard("ref_not_paid", ~ref_paid[ref[i]], "this vendor reference was never paid"),
        Guard("within_budget", spent + amount[i] <= budget, "the budget can cover it"),
    ),
    updates={
        "status": status.store(i, PAID),
        "spent": spent + amount[i],
        "ref_paid": ref_paid.store(ref[i], True),
    },
)


FROZEN_FIELDS = (
    "status",
    "amount",
    "requester",
    "ref",
    "approvals",
    "approver1",
    "approver2",
    "approved_amount",
)


def _paid(x):  # type: ignore[no-untyped-def]
    return status[x] == PAID


invariants = (
    Invariant(
        "NoPaymentWithoutApproval",
        forall("j", lambda j: _paid(j).implies(approvals[j] >= needed(amount[j]))),
        doc="Every paid invoice had the approvals its amount requires.",
    ),
    Invariant(
        "SeparationOfDuties",
        forall(
            "j",
            lambda j: _paid(j).implies(
                conj(
                    requester[j] >= 1,
                    approver1[j] >= 1,
                    approver1[j] != requester[j],
                    (approvals[j] >= 2).implies(
                        (approver2[j] >= 1) & (approver2[j] != requester[j]) & (approver2[j] != approver1[j])
                    ),
                )
            ),
        ),
        doc=("A paid invoice has a known requester and known approvers, all different people."),
    ),
    Invariant(
        "PaidAmountWasApproved",
        forall("j", lambda j: _paid(j).implies(amount[j] == approved_amount[j])),
        doc="The amount paid is the amount that was approved.",
    ),
    Invariant(
        "BudgetNeverExceeded",
        spent <= budget,
        doc="Total payments never exceed the budget.",
    ),
    Invariant(
        "NoDuplicatePayment",
        forall("j k", lambda j, k: (_paid(j) & _paid(k) & (ref[j] == ref[k])).implies(j == k)),
        doc="No two paid records share a vendor reference.",
    ),
    # --- lemmas: facts that make the properties inductive -------------------
    Invariant(
        "PaidRefIsMarked",
        forall("j", lambda j: _paid(j).implies(ref_paid[ref[j]])),
        kind="lemma",
        doc="Paying an invoice marks its vendor reference.",
    ),
    Invariant(
        "ApprovedAmountIsCurrent",
        forall("j", lambda j: (approvals[j] >= 1).implies(approved_amount[j] == amount[j])),
        kind="lemma",
        doc="While an invoice holds approvals, they are for its current amount.",
    ),
    Invariant(
        "ApprovalRecordsAreWellFormed",
        forall(
            "j",
            lambda j: conj(
                (status[j] != NONE).implies(requester[j] >= 1),
                (approvals[j] >= 1).implies((approver1[j] >= 1) & (approver1[j] != requester[j])),
                (approvals[j] >= 2).implies(
                    (approver2[j] >= 1) & (approver2[j] != requester[j]) & (approver2[j] != approver1[j])
                ),
            ),
        ),
        kind="lemma",
        doc="Approver fields always describe real, distinct people.",
    ),
    Invariant(
        "RecordedAmountsArePositive",
        forall("j", lambda j: (status[j] != NONE).implies(amount[j] > 0)),
        kind="lemma",
        doc="Every registered invoice has a positive amount.",
    ),
)

step_properties = (
    StepProperty(
        "PaidRecordIsFrozen",
        forall(
            "j",
            lambda j: _paid(j).implies(conj(*(Post(name)[j] == Var(name)[j] for name in FROZEN_FIELDS))),
        ),
        doc="Nothing about a paid invoice changes afterwards: status, amount, people or approvals.",
    ),
    StepProperty(
        "RejectionIsFinal",
        forall("j", lambda j: (status[j] == REJECTED).implies(Post("status")[j] == REJECTED)),
        doc="A rejected invoice can never be revived (and so never paid).",
    ),
    StepProperty(
        "SpendOnlyGrows",
        Post("spent") >= spent,
        doc="No action reduces the spent total (no negative payments to make room in the budget).",
    ),
)

SPEC = Spec(
    name="invoice-payments",
    doc=__doc__ or "",
    config=("budget_limit", "dual_approval_threshold"),
    assumptions=(budget >= 0, threshold >= 0),
    state={
        "status": MapSort(INT),
        "amount": MapSort(INT),
        "requester": MapSort(INT),
        "ref": MapSort(INT),
        "approvals": MapSort(INT),
        "approver1": MapSort(INT),
        "approver2": MapSort(INT),
        "approved_amount": MapSort(INT),
        "ref_paid": MapSort(BOOL),
        "spent": INT,
    },
    init={
        "status": NONE,
        "amount": 0,
        "requester": 0,
        "ref": 0,
        "approvals": 0,
        "approver1": 0,
        "approver2": 0,
        "approved_amount": 0,
        "ref_paid": False,
        "spent": 0,
    },
    actions=(receive, approve, amend, reject, pay),
    invariants=invariants,
    step_properties=step_properties,
)
