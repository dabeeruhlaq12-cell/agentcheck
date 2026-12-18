"""Tamper-evident audit log: every decision, allowed or denied, in a hash chain.

Each record stores the SHA-256 of the previous record, so editing,
deleting or reordering any past entry breaks verification from that point
on. (Like any hash chain, it cannot stop someone who rewrites the *whole*
log; anchor the latest hash somewhere you don't control for that.)
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = ["GENESIS", "AuditError", "AuditLog", "AuditRecord", "verify_chain"]

GENESIS = "0" * 64


class AuditError(ValueError):
    pass


@dataclass(frozen=True)
class AuditRecord:
    seq: int
    time: str
    action: str
    params: Mapping[str, int]
    allowed: bool
    failed_guards: tuple[str, ...]
    note: str
    prev: str
    hash: str

    def body(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "time": self.time,
            "action": self.action,
            "params": dict(sorted(self.params.items())),
            "allowed": self.allowed,
            "failed_guards": list(self.failed_guards),
            "note": self.note,
            "prev": self.prev,
        }

    def to_json(self) -> str:
        return json.dumps({**self.body(), "hash": self.hash}, sort_keys=True)

    @staticmethod
    def from_json(line: str) -> AuditRecord:
        d = json.loads(line)
        return AuditRecord(
            seq=d["seq"],
            time=d["time"],
            action=d["action"],
            params=d["params"],
            allowed=d["allowed"],
            failed_guards=tuple(d["failed_guards"]),
            note=d["note"],
            prev=d["prev"],
            hash=d["hash"],
        )


def _digest(body: Mapping[str, Any]) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class AuditLog:
    """Append-only log, kept in memory and optionally mirrored to a JSONL file."""

    def __init__(self, path: Path | str | None = None, *, clock: Callable[[], str] = _utc_now):
        self._records: list[AuditRecord] = []
        self._path = Path(path) if path is not None else None
        self._clock = clock
        self._lock = threading.Lock()
        if self._path is not None and self._path.exists():
            self._records = load(self._path)
            verify_chain(self._records)

    def append(
        self,
        action: str,
        params: Mapping[str, int],
        *,
        allowed: bool,
        failed_guards: Iterable[str] = (),
        note: str = "",
    ) -> AuditRecord:
        with self._lock:
            prev = self._records[-1].hash if self._records else GENESIS
            rec = AuditRecord(
                seq=len(self._records),
                time=self._clock(),
                action=action,
                params=dict(sorted(params.items())),
                allowed=allowed,
                failed_guards=tuple(failed_guards),
                note=note,
                prev=prev,
                hash="",
            )
            rec = dataclasses.replace(rec, hash=_digest(rec.body()))
            self._records.append(rec)
            if self._path is not None:
                with self._path.open("a", encoding="utf-8") as f:
                    f.write(rec.to_json() + "\n")
            return rec

    @property
    def records(self) -> tuple[AuditRecord, ...]:
        return tuple(self._records)

    @property
    def head(self) -> str:
        return self._records[-1].hash if self._records else GENESIS

    def verify(self) -> None:
        verify_chain(self._records)


def load(path: Path | str) -> list[AuditRecord]:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [AuditRecord.from_json(line) for line in lines if line.strip()]


def verify_chain(records: Iterable[AuditRecord]) -> None:
    """Raise :class:`AuditError` at the first record that does not chain correctly."""
    prev = GENESIS
    for n, rec in enumerate(records):
        if rec.seq != n:
            raise AuditError(f"record {n}: sequence number is {rec.seq}")
        if rec.prev != prev:
            raise AuditError(f"record {n}: does not point at the previous record")
        if _digest(rec.body()) != rec.hash:
            raise AuditError(f"record {n}: contents do not match its hash")
        prev = rec.hash
