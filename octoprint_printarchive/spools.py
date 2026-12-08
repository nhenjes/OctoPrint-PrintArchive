# coding=utf-8
"""Turn the selected spool from a spool-tracking plugin into the fields the archive keeps.

Supports the Spoolman plugin (spools kept on a Spoolman server) and SpoolManager.
Plain Python with no OctoPrint imports; the plugin does the lookups.
"""
from __future__ import absolute_import

import math


def _num(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _per_kg(price, weight_g):
    price, weight_g = _num(price), _num(weight_g)
    if price is None or weight_g is None:
        return None
    return round(price / weight_g * 1000.0, 4)


def _text(value, limit=100):
    if value is None:
        return None
    value = str(value).strip()
    return value[:limit] or None


def _color(value):
    value = _text(value, 9)
    if not value:
        return None
    value = value.lstrip("#")
    if len(value) in (6, 8) and all(c in "0123456789abcdefABCDEF" for c in value):
        return "#" + value[:6].lower()
    return None


def from_spoolman(spool):
    """A spool object from Spoolman's API (/api/v1/spool)."""
    spool = spool or {}
    filament = spool.get("filament") or {}
    vendor = (filament.get("vendor") or {}).get("name")
    name = " ".join(p for p in (_text(vendor), _text(filament.get("name"))) if p) or None
    price = spool.get("price") if _num(spool.get("price")) else filament.get("price")
    weight = spool.get("initial_weight") if _num(spool.get("initial_weight")) \
        else filament.get("weight")
    return dict(
        spool_name="#{} {}".format(spool.get("id"), name or "").strip(),
        spool_material=_text(filament.get("material")),
        spool_color=_color(filament.get("color_hex")),
        spool_source="Spoolman",
        spool_diameter=_num(filament.get("diameter")),
        spool_density=_num(filament.get("density")),
        spool_cost_per_kg=_per_kg(price, weight),
    )


def from_spoolmanager(info):
    """One entry of SpoolManager's api_getSelectedSpoolInformations()."""
    info = info or {}
    return dict(
        spool_name=_text(info.get("spoolName")),
        spool_material=_text(info.get("material")),
        spool_color=_color(info.get("color")),
        spool_source="SpoolManager",
        spool_diameter=_num(info.get("diameter")),
        spool_density=_num(info.get("density")),
        spool_cost_per_kg=_per_kg(info.get("cost"), info.get("weight")),
    )
