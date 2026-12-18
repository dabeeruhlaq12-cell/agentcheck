"""AgentCheck: proved invariants and a matching runtime gate for AI agent actions."""

from .ir import BOOL, INT, MapSort, Param, Post, Var, conj, forall, implies, ite
from .spec import Action, Guard, Invariant, Spec, SpecError, StepProperty

__version__ = "0.1.0"

__all__ = [
    "BOOL",
    "INT",
    "Action",
    "Guard",
    "Invariant",
    "MapSort",
    "Param",
    "Post",
    "Spec",
    "SpecError",
    "StepProperty",
    "Var",
    "__version__",
    "conj",
    "forall",
    "implies",
    "ite",
]
