"""Read and edit the three tables in memories/user/goals.md. Everything else in it is kept.

The whole file is part of the cloud model's prompt, so amounts of money are refused.
"""

import re
from datetime import date

from sentinel.config import Settings
from sentinel.governance import mentions_amount
from sentinel.memory import write_memory

TABLES = {  # key: (heading, columns)
    "goals": ("## Financial goals", ("Goal", "Target date", "Target allocation / note")),
    "targets": ("## Target allocation", ("Bucket", "Target %", "Drift tolerance")),
    "bills": ("## Money admin calendar", ("Item", "Due", "Repeats")),
}
REPEATS = ("", "monthly", "quarterly", "yearly")
_EXAMPLE = re.compile(r"<[^>]+>|\be\.g\. ")  # template rows nobody has filled in


def _load(settings: Settings) -> str:
    path = settings.root / "memories/user/goals.md"
    return path.read_text() if path.exists() else "# Goals\n"


def _split(text: str, heading: str) -> tuple[str, str, str]:
    """The text before a section, the section, and the text after it."""
    found = re.search(rf"^{re.escape(heading)}[^\n]*\n(?:(?!## ).*(?:\n|\Z))*?(?=## |\Z)", text, re.M)
    if not found:
        return text.rstrip() + "\n\n", f"{heading}\n", ""
    return text[: found.start()], found[0], text[found.end() :]


def read_table(settings: Settings, key: str) -> list[list[str]]:
    section = _split(_load(settings), TABLES[key][0])[1]
    lines = [x for x in section.splitlines() if x.startswith("|")][2:]  # skip header and rule
    rows = [[c.strip() for c in x.strip().strip("|").split("|")] for x in lines]
    return [(r + ["", ""])[:3] for r in rows if any(r) and not _EXAMPLE.search(" ".join(r))]


def write_table(settings: Settings, key: str, rows: list[list[str]]) -> None:
    heading, columns = TABLES[key]
    clean = [_check(key, [" ".join(c.replace("|", "/").split()) for c in row]) for row in rows]
    lines = [f"| {' | '.join(columns)} |", "|---|---|---|"]
    lines += [f"| {' | '.join(row)} |" for row in clean] or ["| | | |"]
    before, section, after = _split(_load(settings), heading)
    kept = [x for x in section.rstrip("\n").splitlines() if not x.startswith("|")]
    # The table goes where the old one was: directly below the heading and any text above it.
    first = next((i for i, x in enumerate(section.splitlines()) if x.startswith("|")), len(kept))
    kept[first:first] = lines
    write_memory(settings, "user/goals.md", before + "\n".join(kept).rstrip() + "\n\n" * bool(after)
                 + after + "\n" * (not after))


def _check(key: str, row: list[str]) -> list[str]:
    if len(row) != 3 or not row[0]:
        raise ValueError("every row needs a name")
    name, second, third = row
    if mentions_amount(" ".join(row)):
        raise ValueError(f"{name}: leave amounts out; this table is shared with the cloud model")
    if key == "targets":
        tolerance = _number(name, third or "5")
        share = f"{_number(name, second):g}" if second else ""  # not decided yet
        return [name, share, f"±{tolerance:g}"]
    if key == "bills":
        try:
            due = date.fromisoformat(second).isoformat()
        except ValueError:
            raise ValueError(f"{name}: the due date must look like 2027-03-31") from None
        if third.lower() not in REPEATS:
            raise ValueError(f"{name}: repeats must be monthly, quarterly, yearly or empty")
        return [name, due, third.lower()]
    return row


def _number(name: str, text: str) -> float:
    found = re.fullmatch(r"±?\s*(\d{1,3}(?:\.\d+)?)\s*%?", text)
    if not found or float(found[1]) > 100:
        raise ValueError(f"{name}: {text!r} is not a percentage from 0 to 100")
    return float(found[1])
