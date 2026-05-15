"""Canonical data models for attendance validation."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Optional


class Verdict(Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    FLAGGED = "FLAGGED"


# ---------------------------------------------------------------------------
# Rule configs
# ---------------------------------------------------------------------------

@dataclass
class GeoRuleConfig:
    """Geo-fence rule: employee must be within radius_m of office_lat/lon."""
    name: str = "geo_fence"
    radius_m: float = 500.0
    office_lat: float = 0.0
    office_lon: float = 0.0


@dataclass
class TimeWindowRuleConfig:
    """Time-window rule: employee must clock in within tolerance_min of shift_start."""
    name: str = "time_window"
    tolerance_min: int = 30
    shift_start_hour: int = 9
    shift_start_minute: int = 0


@dataclass
class AttendanceValidatorConfig:
    """Top-level config for AttendanceValidator."""
    geo: GeoRuleConfig = field(default_factory=GeoRuleConfig)
    time_window: TimeWindowRuleConfig = field(default_factory=TimeWindowRuleConfig)
    flag_late_submissions_minutes: int = 240  # submissions > 4h after shift start → FLAGGED


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------

@dataclass
class RuleResult:
    rule_name: str
    input_values: dict
    verdict: Verdict
    detail: str


@dataclass
class ValidationResult:
    verdict: Verdict
    rule_results: list[RuleResult]
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def log_summary(self) -> dict:
        return {
            "verdict": self.verdict.value,
            "timestamp": self.timestamp.isoformat(),
            "rules": [
                {
                    "rule_name": r.rule_name,
                    "input_values": r.input_values,
                    "verdict": r.verdict.value,
                    "detail": r.detail,
                }
                for r in self.rule_results
            ],
        }
