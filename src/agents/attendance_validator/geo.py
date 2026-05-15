"""Geo-fence rule using the Haversine formula."""
from __future__ import annotations

import math
from dataclasses import dataclass

from .models import GeoRuleConfig, RuleResult, Verdict

# Earth's mean radius in metres
_EARTH_RADIUS_M = 6_371_000


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """
    Great-circle distance between two points using the Haversine formula.

    Returns distance in metres.
    """
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)

    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

    return _EARTH_RADIUS_M * c


def evaluate(
    config: GeoRuleConfig,
    employee_lat: float,
    employee_lon: float,
) -> RuleResult:
    """
    Evaluate the geo-fence rule.

    Returns RuleResult with:
      - PASS  when employee is within radius_m of the office
      - FAIL  when employee is outside the geo-fence
    """
    distance_m = haversine_distance(
        employee_lat, employee_lon,
        config.office_lat, config.office_lon,
    )
    within = distance_m <= config.radius_m

    return RuleResult(
        rule_name=config.name,
        input_values={
            "employee_lat": round(employee_lat, 6),
            "employee_lon": round(employee_lon, 6),
            "office_lat": round(config.office_lat, 6),
            "office_lon": round(config.office_lon, 6),
            "radius_m": config.radius_m,
        },
        verdict=Verdict.PASS if within else Verdict.FAIL,
        detail=f"distance={distance_m:.1f}m, limit={config.radius_m:.1f}m — {'within' if within else 'outside geo-fence'}",
    )