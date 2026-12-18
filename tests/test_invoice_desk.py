"""The agent-facing tool layer."""

from __future__ import annotations

import json
import threading

from agentcheck.specs.invoice_desk import TOOLS, InvoiceDesk


def desk() -> InvoiceDesk:
    return InvoiceDesk(budget_limit=100_000, dual_approval_threshold=50_000)


def register(d: InvoiceDesk, inv: str, vendor: str, number: str, amount: int, by: str = "riya"):  # type: ignore[no-untyped-def]
    return d.handle(
        "register_invoice",
        {"invoice_id": inv, "vendor": vendor, "vendor_invoice": number, "amount": amount, "submitted_by": by},
    )


def test_tool_schemas_are_wellformed_and_cover_handlers() -> None:
    d = desk()
    names = {t["name"] for t in TOOLS}
    assert names == set(d._handlers)
    for tool in TOOLS:
        json.dumps(tool)
        assert set(tool["input_schema"]["required"]) <= set(tool["input_schema"]["properties"])


def test_full_flow_and_lookup() -> None:
    d = desk()
    assert register(d, "INV-1", "Acme Ltd", "A-1", 70_000)["ok"]
    assert d.handle("approve_invoice", {"invoice_id": "INV-1", "approver": "karan"})["ok"]
    r = d.handle("pay_invoice", {"invoice_id": "INV-1"})
    assert not r["ok"] and r["denied_by"] == ["enough_approvals"]
    assert d.handle("approve_invoice", {"invoice_id": "INV-1", "approver": "meera"})["ok"]
    r = d.handle("pay_invoice", {"invoice_id": "INV-1"})
    assert r["ok"] and r["transfer_id"] == "TX-00001"
    info = d.handle("get_invoice", {"invoice_id": "INV-1"})
    assert info["status"] == "paid" and info["approved_by"] == ["karan", "meera"]


def test_vendor_reference_is_normalised() -> None:
    d = desk()
    register(d, "INV-1", "Acme Ltd", "A-1", 100)
    register(d, "INV-2", "  ACME   ltd ", "a-1", 100)
    for inv in ("INV-1", "INV-2"):
        d.handle("approve_invoice", {"invoice_id": inv, "approver": "karan"})
    assert d.handle("pay_invoice", {"invoice_id": "INV-1"})["ok"]
    assert d.handle("pay_invoice", {"invoice_id": "INV-2"})["denied_by"] == ["ref_not_paid"]
    assert len(d.rail.transfers) == 1  # type: ignore[attr-defined]


def test_bad_tool_calls_become_errors_not_exceptions() -> None:
    d = desk()
    assert d.handle("delete_everything", {})["ok"] is False
    assert "error" in d.handle("pay_invoice", {"invoice": "INV-1"})
    assert "error" in register(d, "INV-1", "Acme", "A", "100")  # type: ignore[arg-type]


def test_paid_amount_is_the_checked_amount_under_concurrency() -> None:
    """An amend racing a payment can never make the bank send an unapproved amount."""
    for _ in range(20):
        d = desk()
        register(d, "INV-1", "Acme", "A-1", 1_000)
        d.handle("approve_invoice", {"invoice_id": "INV-1", "approver": "karan"})
        start = threading.Barrier(2)

        def pay(d: InvoiceDesk = d, start: threading.Barrier = start) -> None:
            start.wait()
            d.handle("pay_invoice", {"invoice_id": "INV-1"})

        def amend(d: InvoiceDesk = d, start: threading.Barrier = start) -> None:
            start.wait()
            d.handle("amend_invoice", {"invoice_id": "INV-1", "amount": 9_999})

        threads = [threading.Thread(target=pay), threading.Thread(target=amend)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert all(t["amount"] == 1_000 for t in d.rail.transfers)  # type: ignore[attr-defined]
