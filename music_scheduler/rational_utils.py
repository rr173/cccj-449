"""Exact rational helpers for integer linear acoustic energy."""

from __future__ import annotations

from fractions import Fraction
from typing import Any


def parse_fraction(value: Any, field: str = "coefficient") -> Fraction:
    """Parse a rational transfer coefficient.

    Accepted forms: ``"1/100"``, ``"0.01"``, ``1``, ``[1, 100]``,
    ``{"numerator": 1, "denominator": 100}`` and the short ``n/d`` forms.
    Floats are accepted only through their exact decimal string when supplied
    as a string; JSON numbers are avoided because they are not exact rationals.
    """
    if value is None or isinstance(value, bool):
        raise ValueError(f"{field} must be a rational number")

    if isinstance(value, Fraction):
        return value

    if isinstance(value, int):
        return Fraction(value, 1)

    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{field} must not be empty")
        try:
            return Fraction(text)
        except (ValueError, ZeroDivisionError) as exc:
            raise ValueError(f"{field} is not a rational number: {value!r}") from exc

    if isinstance(value, (list, tuple)) and len(value) == 2:
        num, den = value
        if isinstance(num, bool) or isinstance(den, bool):
            raise ValueError(f"{field} numerator/denominator must be integers")
        return Fraction(int(num), int(den))

    if isinstance(value, dict):
        num = value.get("numerator", value.get("n", value.get("num")))
        den = value.get("denominator", value.get("d", value.get("den")))
        if num is None:
            num = value.get("value")
            if num is None:
                raise ValueError(f"{field} object needs numerator/denominator")
            return parse_fraction(num, field)
        if den is None:
            den = 1
        return Fraction(int(num), int(den))

    raise ValueError(f"unsupported rational value for {field}: {value!r}")


def canonical_fraction(value: Any, field: str = "coefficient") -> str:
    return str(parse_fraction(value, field))


def fraction_json(value: Fraction | str | int) -> dict[str, int | str | float]:
    frac = value if isinstance(value, Fraction) else parse_fraction(value)
    return {
        "fraction": str(frac),
        "numerator": frac.numerator,
        "denominator": frac.denominator,
        "decimal": float(frac),
    }


def parse_int(value: Any, field: str, *, minimum: int | None = None,
              maximum: int | None = None, default: int | None = None) -> int:
    if value is None:
        if default is not None:
            return default
        raise ValueError(f"{field} is required")
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer minute count")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str):
        text = value.strip()
        try:
            result = int(text)
        except ValueError as exc:
            raise ValueError(f"{field} must be an integer minute count") from exc
    else:
        raise ValueError(f"{field} must be an integer minute count")
    if minimum is not None and result < minimum:
        raise ValueError(f"{field} must be >= {minimum}")
    if maximum is not None and result > maximum:
        raise ValueError(f"{field} must be <= {maximum}")
    return result
