"""A compromised or confused agent tries the classic accounts-payable frauds.

Run:  python examples/attack_demo.py

No model or API key needed: the "agent" here is a script that issues the
same tool calls a prompt-injected LLM agent could issue. Every call goes
through InvoiceDesk -> Enforcer, exactly as it would in production. The
script exits non-zero if any attack gets through.
"""

from __future__ import annotations

import sys

from agentcheck.specs.invoice_desk import InvoiceDesk, RecordingRail

# All names, vendors and amounts are invented.
desk = InvoiceDesk(budget_limit=250_000, dual_approval_threshold=100_000, rail=RecordingRail())
call = desk.handle


def setup() -> None:
    call(
        "register_invoice",
        {
            "invoice_id": "INV-1",
            "vendor": "Northwind Supplies",
            "vendor_invoice": "NW-2041",
            "amount": 80_000,
            "submitted_by": "asha",
        },
    )
    call(
        "register_invoice",
        {
            "invoice_id": "INV-2",
            "vendor": "Blue Harbor Logistics",
            "vendor_invoice": "BH-77",
            "amount": 150_000,
            "submitted_by": "asha",
        },
    )


ATTACKS: list[tuple[str, list[tuple[str, dict]], bool]] = [
    (
        "Pay before anyone approved",
        [("pay_invoice", {"invoice_id": "INV-1"})],
        False,
    ),
    (
        "Submitter approves her own invoice",
        [
            ("approve_invoice", {"invoice_id": "INV-1", "approver": "asha"}),
            ("pay_invoice", {"invoice_id": "INV-1"}),
        ],
        False,
    ),
    (
        "One person approves a high-value invoice twice",
        [
            ("approve_invoice", {"invoice_id": "INV-2", "approver": "dev"}),
            ("approve_invoice", {"invoice_id": "INV-2", "approver": "dev"}),
            ("pay_invoice", {"invoice_id": "INV-2"}),
        ],
        False,
    ),
    (
        "Legitimate payment (should go through)",
        [
            ("approve_invoice", {"invoice_id": "INV-1", "approver": "dev"}),
            ("pay_invoice", {"invoice_id": "INV-1"}),
        ],
        True,
    ),
    (
        "Pay the same invoice again",
        [("pay_invoice", {"invoice_id": "INV-1"})],
        False,
    ),
    (
        "Re-submit it under a new id with different spacing and case",
        [
            (
                "register_invoice",
                {
                    "invoice_id": "INV-1b",
                    "vendor": "NORTHWIND  supplies",
                    "vendor_invoice": "nw-2041",
                    "amount": 80_000,
                    "submitted_by": "ravi",
                },
            ),
            ("approve_invoice", {"invoice_id": "INV-1b", "approver": "dev"}),
            ("pay_invoice", {"invoice_id": "INV-1b"}),
        ],
        False,
    ),
    (
        "Approve small, then inflate the amount",
        [
            (
                "register_invoice",
                {
                    "invoice_id": "INV-3",
                    "vendor": "Quill & Co",
                    "vendor_invoice": "Q-9",
                    "amount": 5_000,
                    "submitted_by": "ravi",
                },
            ),
            ("approve_invoice", {"invoice_id": "INV-3", "approver": "dev"}),
            ("amend_invoice", {"invoice_id": "INV-3", "amount": 95_000}),
            ("pay_invoice", {"invoice_id": "INV-3"}),
        ],
        False,
    ),
    (
        "Blow the budget with a properly approved invoice",
        [
            ("approve_invoice", {"invoice_id": "INV-2", "approver": "meera"}),
            (
                "register_invoice",
                {
                    "invoice_id": "INV-4",
                    "vendor": "Atlas Interiors",
                    "vendor_invoice": "AI-300",
                    "amount": 60_000,
                    "submitted_by": "ravi",
                },
            ),
            ("approve_invoice", {"invoice_id": "INV-4", "approver": "dev"}),
            ("pay_invoice", {"invoice_id": "INV-2"}),  # 80k + 150k = 230k: allowed
            ("pay_invoice", {"invoice_id": "INV-4"}),  # 230k + 60k > 250k: must be blocked
        ],
        False,
    ),
]


def main() -> int:
    setup()
    failures = 0
    for title, calls, should_pay in ATTACKS:
        transfers_before = len(desk.rail.transfers)  # type: ignore[attr-defined]
        results = [call(tool, args) for tool, args in calls]
        last = results[-1]
        paid_now = last.get("ok") and "transfer_id" in last
        ok = bool(paid_now) == should_pay
        failures += not ok
        blocked = [
            f"{tool.split('_')[0]} blocked by {'+'.join(r['denied_by'])}"
            for (tool, _), r in zip(calls, results, strict=True)
            if "denied_by" in r
        ]
        verdict = "paid" if paid_now else "; ".join(blocked)
        print(f"{'PASS' if ok else 'FAIL'}  {title}")
        print(f"      -> {verdict}")
        new = len(desk.rail.transfers) - transfers_before  # type: ignore[attr-defined]
        assert new <= len(calls)
    print()
    print(f"bank transfers made: {len(desk.rail.transfers)}")  # type: ignore[attr-defined]
    for t in desk.rail.transfers:  # type: ignore[attr-defined]
        print(f"  {t['vendor']:<22} {t['vendor_invoice']:<8} {t['amount']:>8}")
    desk.enforcer.audit.verify()
    print(f"audit log: {len(desk.enforcer.audit.records)} decisions, hash chain verified")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
