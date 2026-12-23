"""Reusable shape validators for specs, patches, catalogs and fixtures."""

import re
from unicodedata import category

RULE_ID = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
CHECK_ID = re.compile(r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)*")


def fields(
    value: object,
    expected: set[str],
    label: str,
    *,
    optional: frozenset[str] = frozenset(),
) -> None:
    """Require an object with exactly the expected fields, plus any optional ones."""
    if (
        not isinstance(value, dict)
        or not expected <= value.keys() <= expected | optional
    ):
        extras = f" with optional {', '.join(sorted(optional))}" if optional else ""
        raise ValueError(f"{label} must contain {', '.join(sorted(expected))}{extras}")


def identifier(value: object, pattern: re.Pattern, label: str) -> None:
    """Require a short identifier matching *pattern*."""
    if (
        not isinstance(value, str)
        or len(value) > 64
        or pattern.fullmatch(value) is None
    ):
        raise ValueError(f"invalid {label}")


def list_of(value: object, maximum: int, label: str, *, minimum: int = 1) -> None:
    """Require a list within the given length bounds."""
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise ValueError(f"{label} must be a list with {minimum} to {maximum} entries")


def text(value: object, maximum: int, label: str) -> None:
    """Require printable, non-blank text of bounded length."""
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > maximum
        or any(
            category(char) in {"Cc", "Cf", "Cs"} and char not in "\n\t"
            for char in value
        )
    ):
        raise ValueError(f"{label} must be 1 to {maximum} printable characters")
