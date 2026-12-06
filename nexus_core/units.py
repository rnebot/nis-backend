"""Units: the factor between two bracketed unit texts, by pint."""
from functools import lru_cache

import pint

_registry = pint.UnitRegistry()
_registry.define("head = [head]")
_registry.define("EUR = [currency]")


def clean(unit):
    """'[kg]' -> 'kg'; None or '[]' -> ''."""
    return (unit or "").strip().strip("[]").strip()


@lru_cache(maxsize=4096)
def factor(origin, destination):
    """Number that turns a value in "origin" into one in "destination".

    1.0 when either side has no unit or both are written the same.
    None when the units are unknown to pint or do not convert.
    """
    origin, destination = clean(origin), clean(destination)
    if not origin or not destination or origin == destination:
        return 1.0
    try:
        return float(_registry.Quantity(1.0, origin).to(destination).magnitude)
    except Exception:  # undefined unit, dimensionality, syntax of the unit text
        return None


def known(unit):
    """Does pint know the unit? A model may use others; they then convert only to themselves."""
    import re
    text = clean(unit)
    # m3, km2, hm3: written without the sign of the power, as people do
    for written in (text, re.sub(r"([A-Za-z])(\d)(?![\d.])", r"\1**\2", text)):
        try:
            _registry.Quantity(1.0, written)
            return True
        except Exception:  # undefined unit, or not written as one
            continue
    return False
