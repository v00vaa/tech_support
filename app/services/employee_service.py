"""Employee CRUD operations with administrator safety checks."""

from werkzeug.security import generate_password_hash

from app.extensions import db
from app.models.employee import Employee
from app.services.access_control_service import (
    ensure_another_active_administrator,
    is_active_administrator,
)


def create_employee(
    name: str, email: str, position: str, password: str, is_active: bool
) -> Employee:
    employee = Employee(
        name=name,
        email=email,
        position=position,
        is_active=is_active,
        password_hash=generate_password_hash(password),
    )
    db.session.add(employee)
    db.session.commit()
    return employee


def _ensure_active_administrator_invariant(employee: Employee, is_active: bool) -> None:
    ensure_another_active_administrator(
        employee,
        will_remain_administrator=is_active and is_active_administrator(employee),
    )


def update_employee(
    employee: Employee, name: str, email: str, position: str, is_active: bool
) -> Employee:
    """Update profile and activity atomically, preserving an active administrator."""
    _ensure_active_administrator_invariant(employee, is_active)
    employee.name = name
    employee.email = email
    employee.position = position
    employee.is_active = is_active
    db.session.commit()
    return employee


def set_employee_active_state(employee: Employee, is_active: bool) -> Employee:
    """Activate or deactivate an employee without removing their account history."""
    _ensure_active_administrator_invariant(employee, is_active)
    if employee.is_active != is_active:
        employee.is_active = is_active
        db.session.commit()
    return employee
