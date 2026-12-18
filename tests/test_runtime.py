"""The enforcement runtime: decisions, atomicity, auditing and the monitor."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from agentcheck.audit import AuditError, AuditLog, AuditRecord, verify_chain
from agentcheck.runtime import Denied, Enforcer, InvariantBreach, RequestError
from agentcheck.specs.invoice import PAID, SPEC

CFG = {"budget_limit": 1_000, "dual_approval_threshold": 500}


def fresh(**kw) -> Enforcer:  # type: ignore[no-untyped-def]
    return Enforcer(SPEC, CFG, **kw)


def receive(e: Enforcer, i: int, amt: int, who: int = 1, ref: int | None = None):  # type: ignore[no-untyped-def]
    return e.submit("receive", {"i": i, "amt": amt, "who": who, "vendor_ref": i if ref is None else ref})


def test_happy_path_and_status() -> None:
    e = fresh()
    assert receive(e, 1, 100).allowed
    assert e.submit("approve", {"i": 1, "who": 2}).allowed
    d = e.submit("pay", {"i": 1})
    assert d.allowed and e.read("status", 1) == PAID and e.read("spent") == 100


@pytest.mark.parametrize(
    ("steps", "blocked_by"),
    [
        ([], ["is_open", "enough_approvals"]),  # pay an invoice that doesn't exist
        ([("approve", {"i": 1, "who": 1})], ["enough_approvals"]),  # self-approval was denied
        ([("approve", {"i": 1, "who": 2}), ("amend", {"i": 1, "new_amount": 900})], ["enough_approvals"]),
    ],
)
def test_denials_name_the_failing_guards(steps, blocked_by) -> None:  # type: ignore[no-untyped-def]
    e = fresh()
    receive(e, 1, 100) if steps else None
    for action, params in steps:
        e.submit(action, params)
    d = e.submit("pay", {"i": 1})
    assert not d.allowed
    assert set(blocked_by) <= set(d.failed_guards)
    assert "denied by" in d.explain()


def test_high_value_needs_two_distinct_approvers() -> None:
    e = fresh()
    receive(e, 1, 800, who=1)
    e.submit("approve", {"i": 1, "who": 2})
    assert e.submit("pay", {"i": 1}).failed_guards == ("enough_approvals",)
    assert e.submit("approve", {"i": 1, "who": 2}).failed_guards == ("not_twice",)
    assert e.submit("approve", {"i": 1, "who": 3}).allowed
    assert e.submit("pay", {"i": 1}).allowed


def test_budget_and_duplicate_reference() -> None:
    e = fresh()
    for i, amt in [(1, 400), (2, 400), (3, 400)]:
        receive(e, i, amt, ref=i)
        e.submit("approve", {"i": i, "who": 9})
    assert e.submit("pay", {"i": 1}).allowed
    assert e.submit("pay", {"i": 2}).allowed
    assert e.submit("pay", {"i": 3}).failed_guards == ("within_budget",)
    receive(e, 4, 10, ref=1)  # same vendor reference as invoice 1
    e.submit("approve", {"i": 4, "who": 9})
    assert e.submit("pay", {"i": 4}).failed_guards == ("ref_not_paid",)


def test_check_is_side_effect_free() -> None:
    e = fresh()
    before = e.snapshot()
    assert e.check("receive", {"i": 1, "amt": 5, "who": 1, "vendor_ref": 1}).allowed
    assert e.snapshot() == before
    assert e.audit.records == ()


def test_require_raises_denied() -> None:
    e = fresh()
    with pytest.raises(Denied) as err:
        e.require("pay", {"i": 1})
    assert not err.value.decision.allowed


@pytest.mark.parametrize(
    ("action", "params", "match"),
    [
        ("teleport", {}, "unknown action"),
        ("pay", {}, "missing"),
        ("pay", {"i": 1, "extra": 2}, "unexpected"),
        ("pay", {"i": "1"}, "must be an int"),
        ("pay", {"i": True}, "must be an int"),
    ],
)
def test_malformed_requests(action, params, match) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(RequestError, match=match):
        fresh().submit(action, params)


def test_config_must_satisfy_assumptions() -> None:
    with pytest.raises(RequestError, match="assumption"):
        Enforcer(SPEC, {"budget_limit": -1, "dual_approval_threshold": 0})
    with pytest.raises(RequestError, match="exactly"):
        Enforcer(SPEC, {"budget_limit": 1})


def test_failed_effect_is_not_committed() -> None:
    e = fresh()
    receive(e, 1, 100)
    e.submit("approve", {"i": 1, "who": 2})

    def bank_down(_state):  # type: ignore[no-untyped-def]
        raise ConnectionError("bank unavailable")

    with pytest.raises(ConnectionError):
        e.submit("pay", {"i": 1}, effect=bank_down)
    assert e.read("status", 1) != PAID and e.read("spent") == 0
    assert "effect failed" in e.audit.records[-1].note
    assert e.submit("pay", {"i": 1}, effect=lambda s: "tx-1").result == "tx-1"


def test_effect_sees_the_checked_state() -> None:
    e = fresh()
    receive(e, 1, 100)
    e.submit("approve", {"i": 1, "who": 2})
    seen = {}
    e.submit("pay", {"i": 1}, effect=lambda s: seen.setdefault("amount", s.get("amount", 1)))
    assert seen == {"amount": 100}


def test_concurrent_double_payment_is_impossible() -> None:
    """Many threads race to pay the same invoice and a duplicate of it: exactly one wins."""
    e = fresh()
    receive(e, 1, 100, ref=77)
    receive(e, 2, 100, ref=77)
    for i in (1, 2):
        e.submit("approve", {"i": i, "who": 5})
    transfers: list[int] = []
    barrier = threading.Barrier(32)

    def worker(n: int) -> None:
        barrier.wait()
        e.submit("pay", {"i": 1 + n % 2}, effect=lambda s, n=n: transfers.append(n))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(32)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(transfers) == 1
    assert e.read("spent") == 100
    assert sum(r.allowed for r in e.audit.records if r.action == "pay") == 1


def test_monitor_catches_a_spec_whose_proof_would_fail() -> None:
    """With a guard removed, the runtime monitor refuses to commit the bad state."""
    broken = SPEC.without_guard("pay", "within_budget")
    e = Enforcer(broken, {"budget_limit": 50, "dual_approval_threshold": 500})
    e.submit("receive", {"i": 1, "amt": 100, "who": 1, "vendor_ref": 1})
    e.submit("approve", {"i": 1, "who": 2})
    with pytest.raises(InvariantBreach, match="BudgetNeverExceeded"):
        e.submit("pay", {"i": 1})
    assert e.read("spent") == 0


def test_audit_chain_and_tamper_detection(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    e = fresh(audit=AuditLog(path))
    receive(e, 1, 100)
    e.submit("pay", {"i": 1})
    e.submit("approve", {"i": 1, "who": 2})
    e.audit.verify()
    lines = path.read_text().splitlines()
    assert len(lines) == 3
    assert [json.loads(x)["allowed"] for x in lines] == [True, False, True]

    # Reloading continues the same chain.
    log2 = AuditLog(path)
    assert log2.head == e.audit.head

    # Editing any record breaks verification at that record.
    rec = json.loads(lines[1])
    rec["allowed"] = True
    tampered = [AuditRecord.from_json(lines[0]), AuditRecord.from_json(json.dumps(rec))]
    with pytest.raises(AuditError, match="record 1"):
        verify_chain(tampered)
    # Deleting a record breaks it too.
    with pytest.raises(AuditError):
        verify_chain([AuditRecord.from_json(lines[0]), AuditRecord.from_json(lines[2])])
