"""Tests for AttendanceRecorder."""
from __future__ import annotations

import json
import tempfile
from datetime import date, datetime, timezone

import pytest

from .models import AttendanceStatus, SubmissionSource, ValidatorVerdict
from .recorder import get_record, record_attendance


class TestRecordAttendance:
    def test_insert_new_record(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = f"{tmpdir}/store.jsonl"

            rec, is_new = record_attendance(
                "emp-001",
                date(2026, 5, 13),
                AttendanceStatus.PASS,
                latitude=22.5,
                longitude=88.3,
                source=SubmissionSource.EMAIL_CLICK,
                validator_verdict=ValidatorVerdict.APPROVED,
                store_path=path,
            )

        assert is_new is True
        assert rec.employee_id == "emp-001"
        assert rec.date == "2026-05-13"
        assert rec.status == AttendanceStatus.PASS
        assert rec.latitude == 22.5
        assert rec.longitude == 88.3
        assert rec.source == SubmissionSource.EMAIL_CLICK
        assert rec.validator_verdict == ValidatorVerdict.APPROVED

    def test_upsert_does_not_duplicate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = f"{tmpdir}/store.jsonl"

            # First insert
            record_attendance(
                "emp-002",
                date(2026, 5, 13),
                AttendanceStatus.PASS,
                store_path=path,
            )
            # Second insert for same key — upsert
            rec2, is_new = record_attendance(
                "emp-002",
                date(2026, 5, 13),
                AttendanceStatus.FLAGGED,
                store_path=path,
            )

            assert is_new is False
            assert rec2.status == AttendanceStatus.FLAGGED

            # Verify store has exactly one line
            with open(path, encoding="utf-8") as f:
                lines = [l for l in f if l.strip()]
            assert len(lines) == 1

    def test_upsert_updates_status_fields(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = f"{tmpdir}/store.jsonl"

            record_attendance(
                "emp-003",
                date(2026, 5, 13),
                AttendanceStatus.UNKNOWN,
                latitude=40.0,
                longitude=74.0,
                store_path=path,
            )

            # Upsert with new status and location
            rec2, _ = record_attendance(
                "emp-003",
                date(2026, 5, 13),
                AttendanceStatus.FAIL,
                latitude=41.0,
                longitude=75.0,
                store_path=path,
            )

        assert rec2.status == AttendanceStatus.FAIL
        assert rec2.latitude == 41.0
        assert rec2.longitude == 75.0

    def test_different_employees_same_date_no_collision(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = f"{tmpdir}/store.jsonl"

            record_attendance(
                "emp-a",
                date(2026, 5, 13),
                AttendanceStatus.PASS,
                store_path=path,
            )
            record_attendance(
                "emp-b",
                date(2026, 5, 13),
                AttendanceStatus.FAIL,
                store_path=path,
            )

            with open(path, encoding="utf-8") as f:
                lines = [l for l in f if l.strip()]

            assert len(lines) == 2

    def test_different_dates_same_employee_no_collision(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = f"{tmpdir}/store.jsonl"

            record_attendance(
                "emp-001",
                date(2026, 5, 12),
                AttendanceStatus.PASS,
                store_path=path,
            )
            record_attendance(
                "emp-001",
                date(2026, 5, 13),
                AttendanceStatus.PASS,
                store_path=path,
            )

            with open(path, encoding="utf-8") as f:
                lines = [l for l in f if l.strip()]

            assert len(lines) == 2


class TestGetRecord:
    def test_get_existing_record(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = f"{tmpdir}/store.jsonl"

            record_attendance(
                "emp-010",
                date(2026, 5, 13),
                AttendanceStatus.PASS,
                source=SubmissionSource.MANUAL,
                store_path=path,
            )
            rec = get_record("emp-010", date(2026, 5, 13), store_path=path)

        assert rec is not None
        assert rec.employee_id == "emp-010"
        assert rec.status == AttendanceStatus.PASS
        assert rec.source == SubmissionSource.MANUAL

    def test_get_nonexistent_record(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = f"{tmpdir}/store.jsonl"
            rec = get_record("emp-999", date(2026, 5, 13), store_path=path)

        assert rec is None


class TestLateSubmissions:
    def test_late_submission_accepted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = f"{tmpdir}/store.jsonl"
            past = datetime(2026, 5, 10, 9, 0, 0, tzinfo=timezone.utc)

            rec, is_new = record_attendance(
                "emp-020",
                date(2026, 5, 13),
                AttendanceStatus.PASS,
                recorded_at=past,
                store_path=path,
            )

        assert is_new is True
        assert rec.recorded_at == past

    def test_late_submission_upsert(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = f"{tmpdir}/store.jsonl"
            past = datetime(2026, 5, 10, 9, 0, 0, tzinfo=timezone.utc)

            record_attendance(
                "emp-021",
                date(2026, 5, 13),
                AttendanceStatus.UNKNOWN,
                store_path=path,
            )
            # Upsert with a late recorded_at — should preserve original
            rec2, is_new = record_attendance(
                "emp-021",
                date(2026, 5, 13),
                AttendanceStatus.PASS,
                recorded_at=past,
                store_path=path,
            )

        assert is_new is False
        # Original recorded_at must NOT be overwritten by past value
        assert rec2.recorded_at is not None
        assert str(rec2.recorded_at) != str(past)