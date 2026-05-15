"""Time-window rule — checks submission time against shift start."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from .models import AttendanceValidatorConfig, RuleResult, TimeWindowRuleConfig, Verdict


def evaluate(
    config: TimeWindowRuleConfig,
    submission_dt: datetime,
    submission_date: date,
    flag_late_submissions_minutes: int = 240,
) -> RuleResult:
    """
    Evaluate the time-window rule.

    - PASS  when submission is within tolerance_min before/after shift_start.
    - FLAGGED when submission is after shift_start + flag_late_submissions_minutes.
    - FAIL   when submission is outside geo-fence but within the flag window,
             or when early (more than tolerance_min before shift start).
    """
    tz = submission_dt.tzinfo or timezone.utc
    shift_start = datetime(
        submission_date.year, submission_date.month, submission_date.day,
        config.shift_start_hour, config.shift_start_minute, tzinfo=tz,
    )

    delta = submission_dt - shift_start
    delta_minutes = delta.total_seconds() / 60

    # Both PASS and FAIL conditions share the same geometric tolerance check
    within_window = abs(delta_minutes) <= config.tolerance_min

    if within_window:
        detail = f"submission={_fmt_dt(submission_dt)} shift_start={_fmt_dt(shift_start)} delta=+{delta_minutes:.0f}min — within window"
        verdict = Verdict.PASS
    elif delta_minutes > flag_late_submissions_minutes:
        detail = f"submission={_fmt_dt(submission_dt)} shift_start={_fmt_dt(shift_start)} delta=+{delta_minutes:.0f}min (> {flag_late_submissions_minutes}min) — flagged late"
        verdict = Verdict.FLAGGED
    else:
        detail = f"submission={_fmt_dt(submission_dt)} shift_start={_fmt_dt(shift_start)} delta={delta_minutes:+.0f}min — outside window"
        verdict = Verdict.FAIL

    return RuleResult(
        rule_name=config.name,
        input_values={
            "submission_dt": submission_dt.isoformat(),
            "shift_start": shift_start.isoformat(),
            "tolerance_min": config.tolerance_min,
        },
        verdict=verdict,
        detail=detail,
    )


def _fmt_dt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M %Z")