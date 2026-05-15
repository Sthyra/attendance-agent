"""AttendanceValidator — geo-fence + time-window validation for attendance submissions."""
from .geo import evaluate as evaluate_geo
from .geo import haversine_distance
from .models import (
    AttendanceValidatorConfig,
    GeoRuleConfig,
    RuleResult,
    TimeWindowRuleConfig,
    ValidationResult,
    Verdict,
)
from .time_window import evaluate as evaluate_time_window
from .validator import AttendanceValidator

__all__ = [
    "AttendanceValidator",
    "AttendanceValidatorConfig",
    "GeoRuleConfig",
    "TimeWindowRuleConfig",
    "RuleResult",
    "ValidationResult",
    "Verdict",
    "haversine_distance",
    "evaluate_geo",
    "evaluate_time_window",
]