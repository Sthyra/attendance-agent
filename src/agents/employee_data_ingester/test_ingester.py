"""Tests for EmployeeDataIngester."""
import tempfile, os
from pathlib import Path

import openpyxl
import pytest

from employee_data_ingester.models import Employee
from employee_data_ingester.excel_parser import read_xlsx
from employee_data_ingester.ingester import run


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def make_xlsx(rows: list[list]) -> str:
    """Write rows (first row = header) to a temp .xlsx and return its path."""
    wb = openpyxl.Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    path = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False).name
    wb.save(path)
    return path


# ---------------------------------------------------------------------------
# unit tests
# ---------------------------------------------------------------------------

def test_employee_to_dict_roundtrips():
    emp = Employee("E001", "Alice Adams", "alice@corp.com", "bob@corp.com", "Sales")
    d = emp.to_dict()
    assert d == {
        "employee_id": "E001",
        "name": "Alice Adams",
        "email": "alice@corp.com",
        "manager_email": "bob@corp.com",
        "department": "Sales",
    }


def test_employee_from_dict():
    d = {"employee_id": "E002", "name": "Bob", "email": "b@x.com", "manager_email": None, "department": ""}
    emp = Employee.from_dict(d)
    assert emp.employee_id == "E002"
    assert emp.email == "b@x.com"
    assert emp.manager_email is None
    assert emp.department is None


def test_read_xlsx_single_employee(tmp_path):
    path = tmp_path / "roster.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["employee_id", "name", "email", "manager_email", "department"])
    ws.append(["E001", "Carol Chen", "carol@corp.com", "mgr@corp.com", "Eng"])
    wb.save(path)

    rows, src = read_xlsx(str(path))
    assert len(rows) == 1
    assert rows[0]["employee_id"] == "E001"
    assert rows[0]["name"] == "Carol Chen"
    assert src.startswith("file://")


def test_read_xlsx_with_empty_cells():
    path = make_xlsx([
        ["employee_id", "name", "email", "manager_email", "department"],
        ["E001", "Dan", "dan@corp.com", "", "Eng"],
    ])
    rows, _ = read_xlsx(path)
    assert rows[0]["manager_email"] == ""   # empty cell → ""
    assert rows[0]["department"] == "Eng"
    os.unlink(path)


def test_run_deduplication():
    path = make_xlsx([
        ["employee_id", "name", "email", "manager_email", "department"],
        ["E001", "Alice", "alice@x.com", "mgr@x.com", "Sales"],
        ["E002", "Bob", "bob@x.com", "", "Eng"],
        ["E001", "Alice Updated", "alice@x.com", "mgr@x.com", "Sales"],  # duplicate
    ])

    result = run(source="xlsx", xlsx_path=path)
    ids = [r["employee_id"] for r in result]
    assert ids == ["E001", "E002"]                    # last occurrence wins
    name_for_e001 = next(r for r in result if r["employee_id"] == "E001")["name"]
    assert name_for_e001 == "Alice Updated"
    os.unlink(path)


def test_run_skips_rows_missing_required_fields():
    path = make_xlsx([
        ["employee_id", "name", "email", "manager_email", "department"],
        ["E001", "Valid", "valid@x.com", "", "Eng"],
        ["", "No ID", "nox@x.com", "", "Eng"],       # missing employee_id
        ["E003", "", "nox@x.com", "", "Eng"],        # missing name
    ])
    result = run(source="xlsx", xlsx_path=path)
    assert len(result) == 1
    assert result[0]["employee_id"] == "E001"
    os.unlink(path)


def test_run_xlsx_column_aliases():
    path = make_xlsx([
        ["Emp Id", "Full Name", "Email Address", "Dept"],
        ["E001", "Fiona Ford", "fiona@x.com", "Finance"],
    ])
    result = run(source="xlsx", xlsx_path=path)
    assert len(result) == 1
    assert result[0]["employee_id"] == "E001"
    assert result[0]["name"] == "Fiona Ford"
    assert result[0]["department"] == "Finance"
    os.unlink(path)


def test_run_requires_path():
    # When neither xlsx_path arg nor env var is set the call must raise
    saved = os.environ.pop("EMPLOYEE_ROSTER_XLSX_PATH", None)
    try:
        with pytest.raises(ValueError, match="xlsx_path"):
            run(source="xlsx")
    finally:
        if saved is not None:
            os.environ["EMPLOYEE_ROSTER_XLSX_PATH"] = saved
