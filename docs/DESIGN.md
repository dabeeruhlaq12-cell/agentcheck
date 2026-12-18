# Design notes

## The model

A spec is a guarded transition system over integer-indexed maps and
scalars. Each action has integer parameters, named guards and simultaneous
updates. Config constants (budget, approval threshold) are symbolic in the
proofs and concrete at run time.

Integers are mathematical integers in both back ends (SMT `Int`, Python
`int`), so there is no overflow mismatch to reason about.

## Proof method

Let `Inv` be the conjunction of all invariants (headline properties and
helper lemmas) and `A` the config assumptions. For each invariant `I`:

```
initiation:   A ∧ Init            ⇒ I
consecution:  A ∧ Inv(s) ∧ G_a(s,p) ⇒ I(T_a(s,p))      for every action a
```

and for each step property `S`: `A ∧ Inv(s) ∧ G_a(s,p) ⇒ S(s, T_a(s,p))`.
By induction on execution length, every reachable state satisfies `Inv`
and every transition satisfies every `S`. Each obligation is a single Z3
query (`unsat` of the negation). Quantified invariants range over all
integers, so the result holds for any number of records.

Lemmas are ordinary invariants that make the headline properties
inductive. For example `NoDuplicatePayment` alone is not inductive: the
proof of `pay` needs to know that every paid record's reference is marked
in `ref_paid`, which is the lemma `PaidRefIsMarked`. The test-suite checks
that removing that lemma makes the proof fail, so lemmas are not decoration.

Sanity checks guard against vacuous proofs: the assumptions must be
satisfiable, and every action must actually fire in some execution from the
initial state (found by bounded model checking).

## Mutation analysis

A proof says the guards are *sufficient*. Mutation analysis asks whether
each is *necessary*: remove it, and search all executions up to `k` steps
(bounded model checking, unrolled into one SMT query per depth and
property) for one that violates a headline property. Every witness is
replayed by the Python evaluator, which must agree that the guards along
the way pass and the property breaks.

"No witness within k steps" is reported as such, not as "redundant":
either the guard is defence in depth for the stated properties, or the
attack needs a longer trace. In the invoice spec the two such guards are
explained in the spec itself.

## Why the runtime is trustworthy

The runtime does not contain a second copy of the rules. It evaluates the
same IR objects the prover encoded. What remains to trust:

| Component | Size | How it is checked |
|---|---|---|
| `pyeval.py` interpreter | under 250 lines | property-based agreement with Z3 on every guard, update, invariant and step property of the spec (`tests/test_backends_agree.py`) |
| `z3backend.Encoder` | ~100 lines | same agreement tests; proofs re-checked by cvc5 from the exported SMT-LIB |
| Spec says what a human means | n/a | differential tests against a hand-written reference implementation (`tests/reference_model.py`) on random adversarial request sequences |
| `Enforcer` atomicity | lock around check-effect-commit | 32-thread race test on a duplicate payment |
| Adapter (`InvoiceDesk`) | string → int interning, tool schemas | unit and concurrency tests |
| Z3, cvc5, CPython | external | two independent solvers agree on every obligation |

### Deciding quantifiers exactly at run time

The runtime monitor re-checks quantified invariants after each step. That
is exact, not sampled, because of a restriction the type checker enforces:
a bound variable may appear only as a map index or in `==`/`!=` against
another bound variable. Maps are constant outside a finite support. So two
assignments to the bound variables that agree on which support key (if
any) each variable takes, and on which variables are equal to each other,
give the formula the same value. Trying every support key plus `k` fresh,
pairwise-distinct integers therefore covers every case
(`tests/test_backends_agree.py::test_quantifier_enumeration_matches_brute_force`).

The cost is `O(|support|^k)` for a `k`-variable invariant. With the monitor
on, `NoDuplicatePayment` (k = 2) is quadratic in the number of records; turn
the monitor off (`monitor=False`) for large states once you trust the
proofs, or keep it on as a tripwire in tests and staging.

## Side effects

`Enforcer.submit(action, params, effect=...)` runs the effect *after* the
guards pass and *before* committing, under the same lock, and hands it a
read-only view of the checked state. If the effect raises, nothing is
committed. If it fails after doing something irreversible (a transfer that
went out but timed out), no gate can know; pass an idempotency key
downstream (the invoice desk uses the normalised vendor reference).

## Known limitations

* **What is proved is the transition system.** The proofs say nothing about
  which actions an agent will choose, about prompt injection, or about the
  adapter that maps tool arguments to integers (which is tested, not proved).
* **One process.** The lock serialises requests within a process. A
  multi-process deployment needs the state in a store with serialisable
  transactions, with the check-and-commit done inside one transaction.
* **Safety only.** There are no liveness properties ("every approved invoice
  is eventually paid").
* **Integer-only parameters.** Strings are interned by the adapter.
* **Spec authoring needs care.** If an invariant is too weak to be
  inductive, Z3 may answer `unknown` (quantifiers) instead of giving a
  counterexample. The CLI reports that as not proved.
