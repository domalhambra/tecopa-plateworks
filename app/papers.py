# app/papers.py
"""The papers the Lab prints on, read strictly from config/papers.toml.
Imports nothing from app.main."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal, get_args

from app.tables import load_table, require

Intent = Literal["perceptual", "relative"]
INTENTS: tuple[str, ...] = get_args(Intent)
PAPERS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "config", "papers.toml")
_FILE, _TOL = "config/papers.toml", 1e-6


class PaperError(ValueError):
    """The paper table, or a piece that the roll cannot take, is wrong."""


@dataclass(frozen=True, slots=True)
class Paper:
    key: str
    name: str
    roll_in: float
    profile: str
    intent: Intent
    preset: str
    enabled: bool


def load_papers(path: str | os.PathLike[str] = PAPERS_PATH) -> list[Paper]:
    """Every row of the table, in file order."""
    rows = load_table(path, "paper", Paper, PaperError)
    for p in rows:
        require(p.roll_in > 0,
                f'{_FILE}: paper "{p.key}": roll_in must be a number above 0, not {p.roll_in!r}',
                PaperError)
        for field in ("key", "name", "profile", "preset"):
            require(getattr(p, field).strip(),
                    f'{_FILE}: paper "{p.key}": {field} must be text in quotes', PaperError)
    return rows


def enabled_paper(path: str | os.PathLike[str] = PAPERS_PATH) -> Paper:
    """The one paper with enabled = true. None, or more than one, is refused."""
    on = [p for p in load_papers(path) if p.enabled]
    require(len(on) == 1,
            f"{_FILE} must have exactly one paper with enabled = true, and it has {len(on)}",
            PaperError)
    return on[0]


def feed_rotation(w_in: float, h_in: float, roll_in: float) -> int:
    """0 or 90: degrees counter-clockwise that put a side of `roll_in` across the roll."""
    if abs(w_in - roll_in) <= _TOL:
        return 0
    if abs(h_in - roll_in) <= _TOL:
        return 90
    raise PaperError(f"A {w_in:g} x {h_in:g} in piece does not fit the {roll_in:g} in "
                     f"roll: neither side is {roll_in:g} in")
