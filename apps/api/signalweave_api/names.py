"""What a new account may be called (ADR-0042, experimental): one rule for the dashboard and for the command. An account
that is there keeps its name, whatever that is."""
from __future__ import annotations

import sqlite3
import unicodedata

LONGEST = 64  # the sign-in cuts off the rest
# Latin letters only: in other scripts, and in the rest of Unicode, are letters that nobody can tell from these
LETTERS = frozenset(c for c in map(chr, (*range(128), *range(0xC0, 0x17F))) if c.isalnum())
SIGNS = frozenset(" ._@'+-")
RULE = (f"name: up to {LONGEST} Latin letters, digits, spaces and . _ @ ' + -, beginning with a letter or a digit, and "
        "with no space at its end")
THE_COMMAND = "a command on the server"  # who did it, in the audit log: no account may pass for it
# after case and accents are gone: what still looks like something else
ALIKE = str.maketrans({"0": "o", "1": "l", "i": "l", "ı": "l", "ł": "l", "ø": "o", "đ": "d", "ð": "d", "ħ": "h",
                       "ŧ": "t", "þ": "p", "ĸ": "k", "ŋ": "n", "æ": "ae", "œ": "oe"})


def allowed(name: object) -> bool:
    return (isinstance(name, str) and 0 < len(name) <= LONGEST and set(name) <= LETTERS | SIGNS and name[0] in LETTERS
            and name[-1] != " ")


def look(name: str) -> str:
    """The same for names that a person can take for each other: case, accents, gaps, 0 and O, 1, l and I."""
    bare = unicodedata.normalize("NFKD", unicodedata.normalize("NFKD", name).casefold()).translate(ALIKE)
    return "".join(c for c in bare if c.isalnum())


def passes_for_the_command(name: str) -> bool:
    """Whether the audit log could be read as if THE_COMMAND had done what this account did."""
    return all(word in look(name) for word in ("command", "server"))


def like(db: sqlite3.Connection, name: str) -> str | None:
    """An account that is there and whose name looks like this one."""
    return next((other for (other,) in db.execute("SELECT name FROM users ORDER BY name").fetchall()
                 if other != name and look(other) == look(name)), None)
