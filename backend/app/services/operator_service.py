"""Loader operators: a short code for card messages, the full name for the attendance table.

The code is the first two letters of the name (Sohel -> SO). When two names start with the same
two letters both are numbered (Sachin SA -> SA1, then Saurabh SA2), and the reply says so. A code
can also be chosen by hand (``/operator_add Sohel SH``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import Operator
from app.database.repositories import audit

_CODE_RE = re.compile(r"^[A-Z]{2,4}\d{0,2}$")
# Words a card message may carry that are not operators ("Operator: SO", "H 120 ltr 5355").
# An operator whose code or name is one of them still wins.
FILLER_WORDS = frozenset(
    "operator operators oprator opr op shift shifts hm hmr ltr ltrs litre litres liter liters trip trips "
    "at and nil null none na by name ok sir the of to in on is am pm card date hsd fuel diesel total "
    "opening closing open close refill".split()
)


class OperatorError(ValueError):
    pass


def clean_name(name: str) -> str:
    """Trim, collapse spaces, and capitalise words typed all in lower case ("sohel" -> "Sohel")."""
    words = re.sub(r"\s+", " ", name.strip().strip(".,;:")).split(" ")
    return " ".join(w if any(c.isupper() for c in w) else w.capitalize() for w in words if w)


def base_code(name: str) -> str:
    letters = re.sub(r"[^A-Za-z]", "", name)
    if len(letters) < 2:
        raise OperatorError(f"'{name}': a name needs at least two letters (A–Z) for its code")
    return letters[:2].upper()


def is_code(token: str) -> bool:
    return bool(_CODE_RE.match(token))


@dataclass
class Added:
    operator: Operator
    renumbered: list[tuple[Operator, str]] = field(default_factory=list)  # (operator, its old code)


class OperatorService:
    def __init__(self, session: Session) -> None:
        self.session = session

    def list_all(self) -> list[Operator]:
        return list(self.session.scalars(select(Operator).order_by(Operator.code)))

    def find(self, token: str) -> Operator | None:
        """By code (any case) or by full name (any case)."""
        token = token.strip().strip("'\"‘’“”`")
        for op in self.list_all():
            if op.code == token.upper() or op.name.casefold() == token.casefold():
                return op
        return None

    @staticmethod
    def match(token: str, operators: list[Operator], *, prefixes: bool = True) -> list[Operator]:
        """Operators a card-message word means: its code or full name (any case); else, for three
        letters or more, the operators with a name (or a word of it) starting so: "Vish" → Vishanu.
        Several matches mean the word is ambiguous."""
        exact = [o for o in operators if o.code == token.upper() or o.name.casefold() == token.casefold()]
        if exact or not prefixes or len(token) < 3 or not token.isalpha():
            return exact
        low = token.casefold()
        return [o for o in operators if any(word.casefold().startswith(low) for word in o.name.split())]

    def add(self, name: str, *, code: str | None = None, actor: int | None) -> Added:
        name = clean_name(name)
        if not name:
            raise OperatorError("Operator name is missing")
        if len(name) > 64:
            raise OperatorError("Operator name must be at most 64 characters")
        operators = self.list_all()
        same = next((op for op in operators if op.name.casefold() == name.casefold()), None)
        if same is not None:
            raise OperatorError(f"{same.name} is already an operator (code {same.code})")
        added = Added(Operator(name=name, added_by=actor))
        if code:
            code = code.upper()
            if not is_code(code):
                raise OperatorError(f"Code '{code}': use 2–4 letters, optionally followed by a number (SO, SH, SA2)")
            taken = next((op for op in operators if op.code == code), None)
            if taken is not None:
                raise OperatorError(f"Code {code} is already {taken.name}'s")
            added.operator.code = code
        else:
            prefix = base_code(name)
            group = [op for op in operators if re.fullmatch(rf"{prefix}\d*", op.code)]
            if not group:
                added.operator.code = prefix
            else:
                for op in group:
                    if op.code == prefix:  # the first one gets its number now: SA -> SA1
                        added.renumbered.append((op, op.code))
                        op.code = f"{prefix}1"
                numbers = [int(op.code[len(prefix):]) for op in group]
                added.operator.code = f"{prefix}{max(numbers) + 1}"
        self.session.add(added.operator)
        self.session.flush()
        audit(
            self.session, "operator_added", actor=actor, entity_type="operator", entity_id=added.operator.code,
            name=name, renumbered={old: op.code for op, old in added.renumbered},
        )
        return added

    def remove(self, token: str, *, actor: int | None) -> Operator | None:
        op = self.find(token)
        if op is None:
            return None
        self.session.delete(op)
        self.session.flush()
        audit(self.session, "operator_removed", actor=actor, entity_type="operator", entity_id=op.code, name=op.name)
        return op

    def resolve(self, tokens: list[str]) -> tuple[dict[str, Operator], list[str], dict[str, list[Operator]]]:
        """Card-message words -> operators. Returns ({word: operator}, unknown words, {word: the
        operators it could be}). Filler words are ignored unless they are an operator's code or
        name ("nil" is never the start of "Nilesh"); with no operators set up, every word is ignored
        (as before operators existed)."""
        operators = self.list_all()
        found: dict[str, Operator] = {}
        unknown: list[str] = []
        ambiguous: dict[str, list[Operator]] = {}
        for token in tokens:
            matches = self.match(token, operators, prefixes=token.lower() not in FILLER_WORDS)
            if len(matches) == 1:
                found[token] = matches[0]
            elif matches:
                ambiguous[token] = matches
            elif operators and token.lower() not in FILLER_WORDS:
                unknown.append(token)
        return found, unknown, ambiguous
