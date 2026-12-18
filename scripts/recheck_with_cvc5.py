"""Re-check AgentCheck's SMT-LIB proof obligations with cvc5, an independent solver.

Usage:
    agentcheck prove --smt2 build/smt2
    python scripts/recheck_with_cvc5.py build/smt2

Each file says on its second line which answer counts as proved
(``; expected: unsat`` for proof obligations, ``sat`` for sanity checks).
Requires ``pip install cvc5``.
"""

from __future__ import annotations

import sys
from pathlib import Path

import cvc5


def check(path: Path) -> str:
    tm = cvc5.TermManager()
    solver = cvc5.Solver(tm)
    solver.setOption("produce-models", "false")
    solver.setOption("tlimit-per", "60000")
    solver.setOption("arrays-exp", "true")  # needed for constant arrays (initial states)
    solver.setLogic("ALL")
    parser = cvc5.InputParser(solver)
    parser.setStringInput(cvc5.InputLanguage.SMT_LIB_2_6, path.read_text(), str(path))
    sm = parser.getSymbolManager()
    result = None
    while True:
        cmd = parser.nextCommand()
        if cmd.isNull():
            break
        if str(cmd).startswith("(set-logic") or str(cmd).startswith("(set-info"):
            continue
        out = cmd.invoke(solver, sm)
        if str(cmd).startswith("(check-sat"):
            result = out.strip()
    return result or "no check-sat"


def main(directory: str) -> int:
    files = sorted(Path(directory).glob("*.smt2"))
    if not files:
        print(f"no .smt2 files in {directory}")
        return 2
    bad = 0
    for f in files:
        expected = f.read_text().splitlines()[1].split(":", 1)[1].strip()
        got = check(f)
        ok = got == expected
        bad += not ok
        print(f"{'ok ' if ok else 'BAD'} {got:<8} {f.name}")
    print(
        f"cvc5 {cvc5.__version__ if hasattr(cvc5, '__version__') else ''}: "
        f"{len(files) - bad}/{len(files)} obligations confirmed"
    )
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "build/smt2"))
