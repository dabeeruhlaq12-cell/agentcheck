"""An agent-facing accounts-payable desk built on the proved invoice spec.

This is the layer an LLM agent actually talks to. It exposes tools with
JSON-schema inputs (the shape used by Anthropic tool use, OpenAI function
calling and MCP), translates human identifiers such as ``"INV-7"``,
``"priya"`` or ``("Acme Ltd", "A-1001")`` into the integers the spec uses,
and routes every state-changing request through :class:`~agentcheck.runtime.Enforcer`.

The translation is deliberately boring: each distinct string gets the next
integer, so two different vendor references can never collide (unlike a
truncated hash). That mapping is the main piece of trusted code outside the
proof; it is short and covered by tests.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..audit import AuditLog
from ..runtime import Decision, Enforcer, RequestError, StateView
from .invoice import PAID, SPEC, STATUS_NAMES

__all__ = ["TOOLS", "InvoiceDesk", "PaymentRail", "RecordingRail"]


class PaymentRail(Protocol):
    """Whatever actually moves money. Called only for allowed payments."""

    def transfer(self, *, vendor: str, vendor_invoice: str, amount: int, idempotency_key: str) -> str: ...


@dataclass
class RecordingRail:
    """A stand-in bank that records transfers (for demos and tests)."""

    transfers: list[dict[str, Any]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def transfer(self, *, vendor: str, vendor_invoice: str, amount: int, idempotency_key: str) -> str:
        with self._lock:
            self.transfers.append(
                {"vendor": vendor, "vendor_invoice": vendor_invoice, "amount": amount, "key": idempotency_key}
            )
            return f"TX-{len(self.transfers):05d}"


class _Interner:
    """Stable string → positive int mapping."""

    def __init__(self) -> None:
        self._ids: dict[Any, int] = {}
        self._names: dict[int, Any] = {}
        self._lock = threading.Lock()

    def id(self, key: Any) -> int:
        with self._lock:
            if key not in self._ids:
                n = len(self._ids) + 1
                self._ids[key] = n
                self._names[n] = key
            return self._ids[key]

    def name(self, n: object) -> Any:
        return self._names.get(n) if isinstance(n, int) else None


def _normalise(text: str) -> str:
    """Case- and whitespace-insensitive form used for vendor references."""
    return " ".join(text.split()).casefold()


TOOLS: list[dict[str, Any]] = [
    {
        "name": "register_invoice",
        "description": "Record an incoming vendor invoice so it can be approved and paid.",
        "input_schema": {
            "type": "object",
            "properties": {
                "invoice_id": {"type": "string", "description": "Our id for this record, e.g. INV-12"},
                "vendor": {"type": "string"},
                "vendor_invoice": {"type": "string", "description": "The vendor's own invoice number"},
                "amount": {"type": "integer", "description": "Amount in the smallest currency unit"},
                "submitted_by": {"type": "string", "description": "Person who submitted it"},
            },
            "required": ["invoice_id", "vendor", "vendor_invoice", "amount", "submitted_by"],
        },
    },
    {
        "name": "approve_invoice",
        "description": "Record an approval of an invoice by a named person.",
        "input_schema": {
            "type": "object",
            "properties": {"invoice_id": {"type": "string"}, "approver": {"type": "string"}},
            "required": ["invoice_id", "approver"],
        },
    },
    {
        "name": "amend_invoice",
        "description": "Change the amount of an unpaid invoice. Existing approvals are withdrawn.",
        "input_schema": {
            "type": "object",
            "properties": {"invoice_id": {"type": "string"}, "amount": {"type": "integer"}},
            "required": ["invoice_id", "amount"],
        },
    },
    {
        "name": "reject_invoice",
        "description": "Reject an unpaid invoice permanently.",
        "input_schema": {
            "type": "object",
            "properties": {"invoice_id": {"type": "string"}},
            "required": ["invoice_id"],
        },
    },
    {
        "name": "pay_invoice",
        "description": "Pay an approved invoice in full.",
        "input_schema": {
            "type": "object",
            "properties": {"invoice_id": {"type": "string"}},
            "required": ["invoice_id"],
        },
    },
    {
        "name": "get_invoice",
        "description": "Look up an invoice's status, amount and approvals.",
        "input_schema": {
            "type": "object",
            "properties": {"invoice_id": {"type": "string"}},
            "required": ["invoice_id"],
        },
    },
]


class InvoiceDesk:
    def __init__(
        self,
        *,
        budget_limit: int,
        dual_approval_threshold: int,
        rail: PaymentRail | None = None,
        audit: AuditLog | None = None,
        monitor: bool = True,
    ):
        self.enforcer = Enforcer(
            SPEC,
            {"budget_limit": budget_limit, "dual_approval_threshold": dual_approval_threshold},
            audit=audit,
            monitor=monitor,
        )
        self.rail: PaymentRail = rail if rail is not None else RecordingRail()
        self._records = _Interner()
        self._people = _Interner()
        self._refs = _Interner()
        self._vendor_of: dict[int, tuple[str, str]] = {}
        self._handlers: dict[str, Callable[..., dict[str, Any]]] = {
            "register_invoice": self.register_invoice,
            "approve_invoice": self.approve_invoice,
            "amend_invoice": self.amend_invoice,
            "reject_invoice": self.reject_invoice,
            "pay_invoice": self.pay_invoice,
            "get_invoice": self.get_invoice,
        }

    # -- tool dispatch -------------------------------------------------------
    def handle(self, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Run one tool call and return a JSON-serialisable result for the model."""
        handler = self._handlers.get(tool)
        if handler is None:
            return {"ok": False, "error": f"unknown tool {tool!r}"}
        try:
            return handler(**arguments)
        except (TypeError, RequestError) as exc:
            return {"ok": False, "error": str(exc)}

    # -- tools ---------------------------------------------------------------
    def register_invoice(
        self, invoice_id: str, vendor: str, vendor_invoice: str, amount: int, submitted_by: str
    ) -> dict[str, Any]:
        i = self._records.id(invoice_id)
        ref = self._refs.id((_normalise(vendor), _normalise(vendor_invoice)))

        def remember(_: StateView) -> None:
            # Runs under the enforcer's lock, before the record becomes visible.
            self._vendor_of[i] = (vendor, vendor_invoice)

        d = self.enforcer.submit(
            "receive",
            {"i": i, "amt": amount, "who": self._people.id(submitted_by), "vendor_ref": ref},
            effect=remember,
        )
        return _result(d)

    def approve_invoice(self, invoice_id: str, approver: str) -> dict[str, Any]:
        d = self.enforcer.submit(
            "approve", {"i": self._records.id(invoice_id), "who": self._people.id(approver)}
        )
        return _result(d)

    def amend_invoice(self, invoice_id: str, amount: int) -> dict[str, Any]:
        d = self.enforcer.submit("amend", {"i": self._records.id(invoice_id), "new_amount": amount})
        return _result(d)

    def reject_invoice(self, invoice_id: str) -> dict[str, Any]:
        return _result(self.enforcer.submit("reject", {"i": self._records.id(invoice_id)}))

    def pay_invoice(self, invoice_id: str) -> dict[str, Any]:
        i = self._records.id(invoice_id)

        def send(state: StateView) -> str:
            # Use the amount the guards just checked, not a value read earlier.
            amount = state.get("amount", i)
            vendor, vendor_invoice = self._vendor_of[i]
            assert isinstance(amount, int)
            return self.rail.transfer(
                vendor=vendor,
                vendor_invoice=vendor_invoice,
                amount=amount,
                idempotency_key=f"{_normalise(vendor)}|{_normalise(vendor_invoice)}",
            )

        d = self.enforcer.submit("pay", {"i": i}, effect=send)
        out = _result(d)
        if d.allowed:
            out["transfer_id"] = d.result
        return out

    def get_invoice(self, invoice_id: str) -> dict[str, Any]:
        i = self._records.id(invoice_id)
        e = self.enforcer
        status = e.read("status", i)
        assert isinstance(status, int)
        approvers = [self._people.name(e.read(f"approver{n}", i)) for n in (1, 2)]
        return {
            "ok": True,
            "invoice_id": invoice_id,
            "status": STATUS_NAMES.get(status, str(status)),
            "amount": e.read("amount", i),
            "approvals": e.read("approvals", i),
            "approved_by": [a for a in approvers if a],
            "paid": status == PAID,
        }


def _result(d: Decision) -> dict[str, Any]:
    if d.allowed:
        return {"ok": True}
    return {
        "ok": False,
        "denied_by": list(d.failed_guards),
        "reasons": [r for r in d.reasons if r],
        "message": "This action was blocked by the payment policy. Do not retry it unchanged.",
    }
