# Related work, and what AgentCheck adds

This survey was done in December 2026 before writing any code, from each
project's own documentation or paper. It is a snapshot; corrections are
welcome.

## The gap

Guarding an agent's *individual* tool calls is well served. What is less
well served is the question a finance or security reviewer actually asks:

> Across **any** sequence of requests the agent could make, can money leave
> without approval, leave twice, or exceed the budget?

That is a property of the *whole state machine* the agent drives, not of
one call. Answering it needs three things together:

1. rules that can see accumulated state (what has been paid, by whom, how much),
2. a proof that those rules preserve the properties for every reachable state, and
3. a runtime that enforces **the same rules that were proved**, atomically.

## Survey

| Tool | What it checks | Sees history/state across calls? | Proves properties of the rules? |
|---|---|---|---|
| [Open Policy Agent](https://www.openpolicyagent.org/) (Rego) | Each request against policy + supplied data | Only data you pass in per request | No built-in proof of policy properties |
| [Cedar](https://www.cedarpolicy.com/) + [Cedar Analysis](https://aws.amazon.com/blogs/opensource/introducing-cedar-analysis-open-source-tools-for-verifying-authorization-policies) | Each authorization request | No: the language excludes loops and stateful operations | Yes, *stateless* properties of policy sets (equivalence, shadowing, deny-all) via SMT; the analyses themselves are verified in Lean |
| [Policy in Amazon Bedrock AgentCore](https://aws.amazon.com/blogs/security/why-policy-in-amazon-bedrock-agentcore-chose-cedar-for-securing-agentic-workflows/) | Each agent tool call at a gateway, with Cedar | No cross-call mechanism described | Cedar Analysis on the policy set at authoring time |
| [Invariant Guardrails](https://github.com/invariantlabs-ai/invariant) | Pattern rules over traces of messages and tool calls (e.g. call A followed by call B) | Yes, by matching the trace | No |
| [AgentSpec](https://arxiv.org/abs/2503.18666) (2025) | Trigger/predicate/enforcement rules at run time | Rule-dependent | No; evaluation is empirical |
| [ShieldAgent](https://arxiv.org/abs/2503.22738) (ICML 2025) | Each action against probabilistic rule circuits | Uses state predicates | Probabilistic, per action; no formal sequence-level proof |
| [MITR](https://isslab.ai/mitr/) | Each tool call checked with Z3 against facts, hash-chained receipts | Not for the decision itself, per its page | Per-call SMT check, not invariants over sequences; solver in the non-open version |
| NeMo Guardrails, Guardrails AI, LlamaFirewall | Dialogue flows, output validation, prompt-injection and alignment classifiers | Varies | No; mostly model- or pattern-based |

## What AgentCheck adds

* **Stateful guards in one small language.** Guards read accumulated
  state (spent total, which vendor references were paid, who approved).
* **Inductive proofs over all executions.** Safety properties are proved
  for every reachable state, any number of invoices, any amounts and any
  budget/threshold allowed by the assumptions — not tested on examples.
  Two-state "step" properties (a paid invoice never changes) are proved too.
* **The runtime interprets the proved artefact.** There is no second,
  hand-written copy of the rules to drift out of sync. The remaining
  trusted code (two short interpreters) is cross-checked by property-based
  tests, and the decisions are cross-checked against an independently
  written reference implementation.
* **Evidence that the rules are not vacuous or padded.** Each guard is
  removed in turn; the bounded model checker produces a concrete attack
  trace for every guard that matters, and the runtime replays it to confirm.
  Guards with no attack are reported honestly as defence in depth.
* **Solver independence.** Every obligation is exported as SMT-LIB and
  re-checked by cvc5.
* **Atomic enforcement.** Check, side effect and commit happen under one
  lock, closing the time-of-check/time-of-use race behind real duplicate
  payments.

## What it does not try to do

It does not detect prompt injection, judge whether an agent's *intent* is
good, filter content, or verify anything about the model. It complements
those tools: they reduce how often a bad request is made; AgentCheck bounds
what a bad request can achieve.
