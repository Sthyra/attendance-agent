"""ReportGenerator — produces daily, weekly, and monthly attendance reports on demand or on schedule."""

from .generator import (
    generate,
    generate_daily,
    generate_weekly,
    generate_monthly,
    get_employee_attendance_summary,
    ReportType,
    ReportFormat,
    AggregationScope,
)

__all__ = [
    "generate",
    "generate_daily",
    "generate_weekly",
    "generate_monthly",
    "get_employee_attendance_summary",
    "ReportType",
    "ReportFormat",
    "AggregationScope",
]