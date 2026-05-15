"""Canonical data models for employee records."""
from dataclasses import dataclass, asdict
from typing import Optional


@dataclass
class Employee:
    employee_id: str
    name: str
    email: str
    manager_email: Optional[str]
    department: Optional[str]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Employee":
        return cls(
            employee_id=str(data["employee_id"]),
            name=str(data["name"]),
            email=str(data["email"]),
            manager_email=data.get("manager_email") or None,
            department=data.get("department") or None,
        )