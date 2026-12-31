"""Codes a person reads in a mail and types: making one, showing it, and reading
back what was typed.

The alphabet is RFC 8628's (section 6.1). It has no vowels, so no code spells a
word, and no digits, so a phone's keyboard never has to be switched while
typing one. That leaves nothing that reads as something else either: no O
beside a 0, no I or L beside a 1.

Standard library only, and nothing of the app: a script makes codes with this
where there is no database.
"""

import secrets
import unicodedata

ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"

_GROUP = 4
# The minus sign is a mathematical symbol to Unicode, not a dash (Pd).
_MINUS = "\u2212"
# Anything longer is not a code, whatever filler came with it. Reading one back
# looks at every character, and a body can hold millions.
_LONGEST_TYPED = 100


def make(letters: int) -> str:
    """A new code of this many letters, as it is hashed: capitals, no dashes."""
    return "".join(secrets.choice(ALPHABET) for _ in range(letters))


def shown(code: str) -> str:
    """A code as a mail shows it, in groups of four: WDJB-MJHT."""
    return "-".join(code[at : at + _GROUP] for at in range(0, len(code), _GROUP))


def normalised(typed: str) -> str:
    """What somebody typed or pasted, as `make` would have written it.

    Upper case, with white space, dashes of any kind, and control and format
    characters dropped: a phone turns two hyphens into a dash, and a paste
    brings along line ends and zero-width spaces nobody can see. Anything else
    stays, so what is not a code does not become one. What is over-long reads as
    empty, which no code is.
    """
    if len(typed) > _LONGEST_TYPED:
        return ""
    return "".join(c for c in typed.upper() if not _is_filler(c))


def _is_filler(character: str) -> bool:
    category = unicodedata.category(character)
    return category.startswith("Z") or category in ("Cc", "Cf", "Pd") or character == _MINUS
