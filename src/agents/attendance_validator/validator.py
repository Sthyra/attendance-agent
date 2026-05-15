"""AttendanceValidator — combines geo-fence and time-window rules into a PASS/FAIL/FLAGGED verdict."""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Optional

from .geo import evaluate as evaluate_geo
from .models import (
    AttendanceValidatorConfig,
    GeoRuleConfig,
    RuleResult,
    TimeWindowRuleConfig,
    ValidationResult,
    Verdict,
)
from .time_window import evaluate as evaluate_time_window

logger = logging.getLogger(__name__)

# Convenience aliases
GeoRule = GeoRuleConfig
TimeRule = TimeWindowRuleConfig


class AttendanceValidator:
    """
    Evaluates an attendance submission against configurable geo-fence and
    time-window rules.

    Usage:
        config = AttendanceValidatorConfig(
            geo=GeoRuleConfig(office_lat=28.6280, office_lon=77.2197, radius_m=500),
            time_window=TimeWindowRuleConfig(tolerance_min=30, shift_start_hour=9),
        )
        validator = AttendanceValidator(config)
        result = validator.validate(
            submission_dt=datetime(2026, 5, 13, 9, 12, tzinfo=timezone.utc),
            submission_date=date(2026, 5, 13),
            employee_lat=28.6281,
            employee_lon=77.2198,
        )
        print(result.verdict)  # Verdict.PASS
    """

    def __init__(self, config: Optional[AttendanceValidatorConfig] = None) -> None:
        self.config = config or AttendanceValidatorConfig()

    # -------------------------------------------------------------------------
    # Public API
    # -------------------------------------------------------------------------

    def validate(
        self,
        submission_dt: datetime,
        submission_date: date,
        employee_lat: float,
        employee_lon: float,
    ) -> ValidationResult:
        """
        Run both rules and return a combined ValidationResult.

        Combining logic:
          - FAIL  if either rule fails
          - FLAGGED if both pass but time window is late (> threshold)
          - PASS  if both rules pass within their tolerances

        Logs each rule's name, input values, and verdict.
        """
        rule_results: list[RuleResult] = []

        # Geo rule
        geo_result = evaluate_geo(
            config=self.config.geo,
            employee_lat=employee_lat,
            employee_lon=employee_lon,
        )
        rule_results.append(geo_result)
        logger.info(
            "[AttendanceValidator] rule=%s verdict=%s inputs=%s",
            geo_result.rule_name,
            geo_result.verdict.value,
            geo_result.input_values,
        )

        # Time window rule
        time_result = evaluate_time_window(
            config=self.config.time_window,
            submission_dt=submission_dt,
            submission_date=submission_date,
            flag_late_submissions_minutes=self.config.flag_late_submissions_minutes,
        )
        rule_results.append(time_result)
        logger.info(
            "[AttendanceValidator] rule=%s verdict=%s inputs=%s",
            time_result.rule_name,
            time_result.verdict.value,
            time_result.input_values,
        )

        # Combine
        combined = _combine(rule_results)
        logger.info(
            "[AttendanceValidator] combined verdict=%s rules=%s",
            combined.verdict.value,
            [r.verdict.value for r in rule_results],
        )

        return ValidationResult(
            verdict=combined.verdict,
            rule_results=rule_results,
            timestamp=datetime.now(timezone.utc),
        )

    def validate_from_response(
        self,
        submission_dt: datetime,
        employee_lat: float,
        employee_lon: float,
    ) -> ValidationResult:
        """
        Convenience overload that derives submission_date from submission_dt.
        """
        return self.validate(
            submission_dt=submission_dt,
            submission_date=submission_dt.date(),
            employee_lat=employee_lat,
            employee_lon=employee_lon,
        )


# ---------------------------------------------------------------------------
# Combining logic
# ---------------------------------------------------------------------------

def _combine(rule_results: list[RuleResult]) -> ValidationResult:
    """
    Merge per-rule results into a single Verdict.

    Priority (highest first):
      FAIL    — any rule failed
      FLAGGED — both passed but time_window rule flagged the submission as late
      PASS    — all rules passed
    """
    verdicts = [r.verdict for r in rule_results]

    if Verdict.FAIL in verdicts:
        final = Verdict.FAIL
    elif Verdict.FLAGGED in verdicts:
        final = Verdict.FLAGGED
    else:
        final = Verdict.PASS

    return ValidationResult(
        verdict=final,
        rule_results=rule_results,
    )