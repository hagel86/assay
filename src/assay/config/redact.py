"""Keeping a pasted credential out of an error message."""

from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import quote

# Well-known credential prefixes: a value starting with one is a secret, not a name.
_TOKEN_PREFIXES = ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "glpat-", "sk-", "xox")


def looks_like_credential(text: str) -> bool:
    """True for text that is more plausibly a pasted credential than a reference name."""
    mixed_case = (
        any(c.islower() for c in text)
        and any(c.isupper() for c in text)
        and any(c.isdigit() for c in text)
    )
    return text.lower().startswith(_TOKEN_PREFIXES) or (len(text) >= 20 and mixed_case)


def shown(value: str) -> str:
    """Quote a value for a message, unless it looks like a credential."""
    return repr(value) if not looks_like_credential(value) else "str"


def _forms(secret: str) -> set[str]:
    """The secret as written, and percent-encoded (either hex case, ``/`` kept or not)."""
    forms = {secret}
    for safe in ("", "/"):
        encoded = quote(secret, safe=safe)
        forms.add(encoded)
        forms.add(re.sub(r"%[0-9A-F]{2}", lambda m: m.group().lower(), encoded))
    return forms


def scrub(text: str, secrets: Iterable[str]) -> str:
    """Replace each known secret value in ``text``, also percent-encoded, with ``***``."""
    forms = {form for secret in secrets if secret for form in _forms(secret)}
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, "***")
    return text
