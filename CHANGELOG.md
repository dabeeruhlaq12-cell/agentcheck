# Changelog

## 0.1.0 (2026-12-18)

First release.

- Typed specification language shared by the prover and the runtime.
- Z3 back end: inductive proofs of state invariants and step properties,
  bounded model checking, mutation analysis with runtime replay, SMT-LIB export.
- Independent re-check of every obligation with cvc5.
- `Enforcer` runtime: atomic check → effect → commit, runtime monitor,
  hash-chained audit log.
- Accounts-payable spec with eight proved properties, and an agent-facing
  tool layer (`InvoiceDesk`).
