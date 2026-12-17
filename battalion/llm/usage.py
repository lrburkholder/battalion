"""Token projections preserve missing evidence independently per direction."""
from collections.abc import Iterable


def sum_tokens(values: Iterable[int | None]) -> int | None:
    total = 0
    for value in values:
        if value is None:
            return None
        total += value
    return total


def display_tokens(value: int | None) -> str:
    return "unknown" if value is None else str(value)
