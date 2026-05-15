"""Unit tests for AttendanceValidator."""
from __future__ import annotations

import math
from datetime import date, datetime, timezone

import pytest

from attendance_validator.geo import haversine_distance, evaluate as evaluate_geo
from attendance_validator.models import GeoRuleConfig, RuleResult, TimeWindowRuleConfig, Verdict
from attendance_validator.time_window import evaluate as evaluate_time_window
from attendance_validator.validator import AttendanceValidator
from attendance_validator.models import AttendanceValidatorConfig


# ---------------------------------------------------------------------------
# Haversine
# ---------------------------------------------------------------------------

class TestHaversine:
    def test_same_point_returns_zero(self):
        d = haversine_distance(28.6280, 77.2197, 28.6280, 77.2197)
        assert d == pytest.approx(0, abs=1e-6)

    def test_known_distance_delhi_to_gurgaon(self):
        # ~NDwarka to Gurgaon golf course road approx 20 km
        delhi_lat, delhi_lon = 28.6139, 77.2090
        gurgaon_lat, gurgaon_lon = 28.4595, 77.0265
        d = haversine_distance(delhi_lat, delhi_lon, gurgaon_lat, gurgaon_lon)
        assert 23_000 < d < 27_000  # ~24.75 km

    def test_symmetric(self):
        d1 = haversine_distance(28.6280, 77.2197, 28.6500, 77.2300)
        d2 = haversine_distance(28.6500, 77.2300, 28.6280, 77.2197)
        assert d1 == pytest.approx(d2)


# ---------------------------------------------------------------------------
# Geo rule
# ---------------------------------------------------------------------------

class TestGeoRule:
    @pytest.fixture
    def office(self) -> tuple[float, float]:
        return 28.6280, 77.2197  # Approx Noida/Greater Noida area

    def test_within_radius_is_pass(self, office):
        lat, lon = office
        config = GeoRuleConfig(office_lat=lat, office_lon=lon, radius_m=500)
        result = evaluate_geo(config, lat, lon)
        assert result.verdict == Verdict.PASS
        assert "within" in result.detail

    def test_just_outside_radius_is_fail(self, office):
        # About 707m diagonal = sqrt(500²+500²) — well outside 500m radius
        lat, lon = office[0] + 0.0045, office[1] + 0.0045  # ~500m each direction
        config = GeoRuleConfig(office_lat=office[0], office_lon=office[1], radius_m=500)
        result = evaluate_geo(config, lat, lon)
        assert result.verdict == Verdict.FAIL
        assert "outside" in result.detail

    def test_on_boundary_is_pass(self):
        # Haversine of ~250m → should pass at 500m radius
        # Approx: 0.00225 deg lat ≈ 250m
        office_lat, office_lon = 28.6280, 77.2197
        config = GeoRuleConfig(office_lat=office_lat, office_lon=office_lon, radius_m=500)
        employee_lat = office_lat + 0.002
        result = evaluate_geo(config, employee_lat, office_lon)
        assert result.verdict == Verdict.PASS

    def test_input_values_logged(self):
        config = GeoRuleConfig(name="office_geo", office_lat=28.0, office_lon=77.0, radius_m=500)
        result = evaluate_geo(config, 28.0001, 77.0001)
        assert "office_lat" in result.input_values
        assert "radius_m" in result.input_values


# ---------------------------------------------------------------------------
# Time window rule
# ---------------------------------------------------------------------------

class TestTimeWindowRule:
    @pytest.fixture
    def base_date(self) -> date:
        return date(2026, 5, 13)

    @pytest.fixture
    def base_dt(self, base_date) -> datetime:
        return datetime(2026, 5, 13, 9, 0, 0, tzinfo=timezone.utc)

    def test_exactly_on_time_is_pass(self, base_dt, base_date):
        config = TimeWindowRuleConfig(tolerance_min=30, shift_start_hour=9, shift_start_minute=0)
        result = evaluate_time_window(config, base_dt, base_date)
        assert result.verdict == Verdict.PASS

    def test_15_minutes_late_is_pass(self, base_date):
        # 09:15 — within 30 min tolerance
        dt = datetime(2026, 5, 13, 9, 15, 0, tzinfo=timezone.utc)
        config = TimeWindowRuleConfig(tolerance_min=30, shift_start_hour=9, shift_start_minute=0)
        result = evaluate_time_window(config, dt, base_date)
        assert result.verdict == Verdict.PASS

    def test_45_minutes_late_is_fail(self, base_date):
        # 09:45 — outside 30 min tolerance but within 4h flag window
        dt = datetime(2026, 5, 13, 9, 45, 0, tzinfo=timezone.utc)
        config = TimeWindowRuleConfig(tolerance_min=30, shift_start_hour=9, shift_start_minute=0)
        result = evaluate_time_window(config, dt, base_date)
        assert result.verdict == Verdict.FAIL
        assert "outside" in result.detail.lower()

    def test_5_hours_late_is_flagged(self, base_date):
        # 14:00 — more than 240 min after shift start
        dt = datetime(2026, 5, 13, 14, 0, 0, tzinfo=timezone.utc)
        config = TimeWindowRuleConfig(tolerance_min=30, shift_start_hour=9, shift_start_minute=0)
        result = evaluate_time_window(config, dt, base_date, flag_late_submissions_minutes=240)
        assert result.verdict == Verdict.FLAGGED
        assert "flagged" in result.detail.lower()

    def test_25_minutes_early_is_pass(self, base_date):
        # 08:35 — within 30 min tolerance before shift
        dt = datetime(2026, 5, 13, 8, 35, 0, tzinfo=timezone.utc)
        config = TimeWindowRuleConfig(tolerance_min=30, shift_start_hour=9, shift_start_minute=0)
        result = evaluate_time_window(config, dt, base_date)
        assert result.verdict == Verdict.PASS

    def test_45_minutes_early_is_fail(self, base_date):
        # 08:15 — outside 30 min tolerance before shift
        dt = datetime(2026, 5, 13, 8, 15, 0, tzinfo=timezone.utc)
        config = TimeWindowRuleConfig(tolerance_min=30, shift_start_hour=9, shift_start_minute=0)
        result = evaluate_time_window(config, dt, base_date)
        assert result.verdict == Verdict.FAIL

    def test_input_values_logged(self, base_date, base_dt):
        config = TimeWindowRuleConfig(tolerance_min=30, shift_start_hour=9, shift_start_minute=0)
        result = evaluate_time_window(config, base_dt, base_date)
        assert "submission_dt" in result.input_values
        assert "shift_start" in result.input_values
        assert "tolerance_min" in result.input_values


# ---------------------------------------------------------------------------
# AttendanceValidator combine logic
# ---------------------------------------------------------------------------

class TestAttendanceValidatorCombine:
    @pytest.fixture
    def default_config(self) -> AttendanceValidatorConfig:
        return AttendanceValidatorConfig(
            geo=GeoRuleConfig(office_lat=28.6280, office_lon=77.2197, radius_m=500),
            time_window=TimeWindowRuleConfig(tolerance_min=30, shift_start_hour=9, shift_start_minute=0),
        )

    def test_both_pass_is_pass(self, default_config):
        validator = AttendanceValidator(default_config)
        result = validator.validate(
            submission_dt=datetime(2026, 5, 13, 9, 15, tzinfo=timezone.utc),
            submission_date=date(2026, 5, 13),
            employee_lat=28.6280,
            employee_lon=77.2197,
        )
        assert result.verdict == Verdict.PASS
        assert len(result.rule_results) == 2

    def test_geo_fail_is_fail(self, default_config):
        validator = AttendanceValidator(default_config)
        result = validator.validate(
            submission_dt=datetime(2026, 5, 13, 9, 15, tzinfo=timezone.utc),
            submission_date=date(2026, 5, 13),
            employee_lat=0.0,  # Very far from office
            employee_lon=0.0,
        )
        assert result.verdict == Verdict.FAIL

    def test_time_fail_is_fail(self, default_config):
        validator = AttendanceValidator(default_config)
        result = validator.validate(
            submission_dt=datetime(2026, 5, 13, 14, 0, tzinfo=timezone.utc),  # 5h late
            submission_date=date(2026, 5, 13),
            employee_lat=28.6280,
            employee_lon=77.2197,
        )
        # time window → FLAGGED, geo → PASS → overall FLAGGED (not FAIL)
        assert result.verdict == Verdict.FLAGGED

    def test_validate_from_response_derives_date(self, default_config):
        validator = AttendanceValidator(default_config)
        dt = datetime(2026, 5, 13, 9, 10, tzinfo=timezone.utc)
        result = validator.validate_from_response(
            submission_dt=dt,
            employee_lat=28.6280,
            employee_lon=77.2197,
        )
        assert result.verdict == Verdict.PASS

    def test_rule_results_have_input_values(self, default_config):
        validator = AttendanceValidator(default_config)
        result = validator.validate(
            submission_dt=datetime(2026, 5, 13, 9, 10, tzinfo=timezone.utc),
            submission_date=date(2026, 5, 13),
            employee_lat=28.6281,
            employee_lon=77.2198,
        )
        for rr in result.rule_results:
            assert rr.input_values  # not empty
            assert rr.rule_name
            assert rr.verdict is not None