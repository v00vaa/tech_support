"""Browser workflow tests for authenticated support employees."""

from collections.abc import Iterator

import pytest
from flask.testing import FlaskClient

from app.extensions import db
from app.models import (
    AuthorType,
    Client,
    Dialog,
    DialogStatus,
    Employee,
    Message,
    Permission,
    Role,
)
from app.services.dialog_service import create_dialog
from app.services.message_service import create_message
from app.services.rbac_service import ensure_rbac_catalogue


@pytest.fixture
def support_system(app, client: FlaskClient) -> Iterator[dict[str, object]]:
    app.config["WTF_CSRF_ENABLED"] = False

    with app.app_context():
        db.create_all()
        administrator_role, support_role = ensure_rbac_catalogue()

        administrator = Employee(
            name="Administrator",
            email="admin-tests@example.com",
            position="Administrator",
            password_hash="",
            is_active=True,
        )
        administrator.set_password("Admin-password-123!")
        administrator.roles = [administrator_role]

        target_employee = Employee(
            name="Support Agent",
            email="agent-tests@example.com",
            position="Support",
            password_hash="",
            is_active=True,
        )
        target_employee.set_password("Agent-password-123!")
        target_employee.roles = [support_role]

        customer = Client(
            name="Test Customer",
            email="customer-tests@example.com",
            phone="+70000000000",
        )
        db.session.add_all([administrator, target_employee, customer])
        db.session.commit()

        dialog = create_dialog(customer.id, target_employee.id, "Initial dialog", "Web")
        message = create_message(
            dialog.id,
            AuthorType.EMPLOYEE,
            target_employee.id,
            "Initial public message",
        )
        custom_role = Role(
            code="test_custom_role",
            name="Test custom role",
            is_system=False,
            is_active=True,
        )
        db.session.add(custom_role)
        db.session.commit()

        ids = {
            "administrator": administrator.id,
            "employee": target_employee.id,
            "client": customer.id,
            "dialog": dialog.id,
            "message": message.id,
            "role": custom_role.id,
            "support_role": support_role.id,
        }

    with client.session_transaction() as session:
        session["_user_id"] = str(ids["administrator"])
        session["_fresh"] = True

    yield {"client": client, "ids": ids}

    with app.app_context():
        db.session.remove()
        db.drop_all()


def _client(system: dict[str, object]) -> FlaskClient:
    return system["client"]  # type: ignore[return-value]


def _ids(system: dict[str, object]) -> dict[str, int]:
    return system["ids"]  # type: ignore[return-value]


def test_authenticated_employee_can_open_browser_pages(
    support_system: dict[str, object],
) -> None:
    client = _client(support_system)
    ids = _ids(support_system)

    paths = [
        "/",
        "/clients",
        f"/clients/{ids['client']}",
        f"/clients/{ids['client']}/edit",
        "/employees",
        "/employees/create",
        f"/employees/{ids['employee']}",
        f"/employees/{ids['employee']}/edit",
        f"/employees/{ids['employee']}/roles",
        "/dialogs",
        f"/dialogs/{ids['dialog']}",
        f"/dialogs/{ids['dialog']}/edit",
        f"/messages/{ids['message']}/edit",
        "/settings",
        "/settings/roles",
        "/settings/roles/create",
        f"/settings/roles/{ids['role']}/edit",
        "/settings/workflow",
    ]

    for path in paths:
        response = client.get(path)
        assert response.status_code == 200, path


def test_client_manual_creation_is_disabled_but_edit_and_deactivate_remain(
    support_system: dict[str, object],
) -> None:
    client = _client(support_system)
    client_id = _ids(support_system)["client"]

    assert client.get("/clients/create").status_code == 403
    assert (
        client.post(
            "/clients/create",
            data={
                "name": "New Customer",
                "email": "new-customer@example.com",
                "phone": "+71111111111",
                "submit": "Save",
            },
        ).status_code
        == 403
    )

    edited = client.post(
        f"/clients/{client_id}/edit",
        data={
            "name": "Updated Customer",
            "email": "updated-customer@example.com",
            "phone": "",
            "submit": "Save",
        },
    )
    assert edited.status_code == 302

    deactivated = client.post(f"/clients/{client_id}/deactivate")
    assert deactivated.status_code == 302

    with client.application.app_context():
        customer = db.session.get(Client, client_id)
        assert customer is not None
        assert customer.is_active is False
        assert db.session.get(Dialog, _ids(support_system)["dialog"]) is not None
        assert (
            db.session.scalar(db.select(Client).where(Client.email == "new-customer@example.com"))
            is None
        )


def test_employee_create_edit_and_deactivate_routes(
    support_system: dict[str, object],
) -> None:
    client = _client(support_system)
    employee_id = _ids(support_system)["employee"]

    created = client.post(
        "/employees/create",
        data={
            "name": "New Agent",
            "email": "new-agent@example.com",
            "position": "Support",
            "password": "New-agent-password-123!",
            "is_active": "y",
            "submit": "Save",
        },
    )
    assert created.status_code == 302

    edited = client.post(
        f"/employees/{employee_id}/edit",
        data={
            "name": "Updated Agent",
            "email": "updated-agent@example.com",
            "position": "Senior Support",
            "is_active": "y",
            "submit": "Save",
        },
    )
    assert edited.status_code == 302

    deactivated = client.post(f"/employees/{employee_id}/delete")
    assert deactivated.status_code == 302

    with client.application.app_context():
        employee = db.session.get(Employee, employee_id)
        assert employee is not None
        assert employee.is_active is False


def test_employee_cannot_deactivate_the_current_account(
    support_system: dict[str, object],
) -> None:
    client = _client(support_system)
    administrator_id = _ids(support_system)["administrator"]

    response = client.post(f"/employees/{administrator_id}/delete")

    assert response.status_code == 302
    with client.application.app_context():
        administrator = db.session.get(Employee, administrator_id)
        assert administrator is not None
        assert administrator.is_active is True


def test_dialog_create_edit_status_assignment_and_close_routes(
    support_system: dict[str, object],
) -> None:
    client = _client(support_system)
    ids = _ids(support_system)

    created = client.post(
        "/dialogs/create",
        data={
            "client_id": str(ids["client"]),
            "responsible_employee_id": str(ids["employee"]),
            "subject": "New dialog",
            "channel": "Web",
            "submit": "Save",
        },
    )
    assert created.status_code == 404

    dialog_id = ids["dialog"]
    edited = client.post(
        f"/dialogs/{dialog_id}/edit",
        data={
            "client_id": str(ids["client"]),
            "responsible_employee_id": "0",
            "subject": "Updated dialog",
            "channel": "API",
            "submit": "Save",
        },
    )
    assert edited.status_code == 302

    status_changed = client.post(
        f"/dialogs/{dialog_id}/status",
        data={"status": "IN_PROGRESS", "submit": "Change"},
    )
    assert status_changed.status_code == 302

    assigned = client.post(
        f"/dialogs/{dialog_id}/assign",
        data={"responsible_employee_id": str(ids["employee"]), "submit": "Assign"},
    )
    assert assigned.status_code == 302

    with client.application.app_context():
        dialog = db.session.get(Dialog, dialog_id)
        assert dialog is not None
        assert dialog.subject == "Updated dialog"
        assert dialog.status.value == "IN_PROGRESS"
        assert dialog.responsible_employee_id == ids["employee"]

    closed = client.post(f"/dialogs/{dialog_id}/close")
    assert closed.status_code == 302

    with client.application.app_context():
        dialog = db.session.get(Dialog, dialog_id)
        assert dialog is not None
        assert dialog.status == DialogStatus.CLOSED
        assert dialog.closed_at is not None


def test_message_create_edit_and_soft_delete_routes(
    support_system: dict[str, object],
) -> None:
    client = _client(support_system)
    ids = _ids(support_system)
    dialog_id = ids["dialog"]
    message_id = ids["message"]

    created = client.post(
        f"/dialogs/{dialog_id}/messages",
        data={"text": "A public response", "submit": "Send"},
    )
    assert created.status_code == 302

    internal = client.post(
        f"/dialogs/{dialog_id}/messages",
        data={"text": "An internal note", "is_internal": "y", "submit": "Send"},
    )
    assert internal.status_code == 302

    edited = client.post(
        f"/messages/{message_id}/edit",
        data={"text": "Edited public response", "submit": "Save"},
    )
    assert edited.status_code == 302

    deleted = client.post(f"/messages/{message_id}/delete")
    assert deleted.status_code == 302

    with client.application.app_context():
        message = db.session.get(Message, message_id)
        assert message is not None
        assert message.text == "Edited public response"
        assert message.deleted_at is not None
        assert (
            db.session.scalar(db.select(Message).where(Message.text == "An internal note"))
            is not None
        )


def test_employee_roles_and_custom_role_routes(support_system: dict[str, object]) -> None:
    client = _client(support_system)
    ids = _ids(support_system)

    assigned = client.post(
        f"/employees/{ids['employee']}/roles",
        data={"roles": [str(ids["support_role"])], "submit": "Save"},
    )
    assert assigned.status_code == 302

    create_page = client.get("/settings/roles/create")
    assert create_page.status_code == 200
    assert "Код роли" not in create_page.get_data(as_text=True)

    created = client.post(
        "/settings/roles/create",
        data={
            "name": "QA Manager",
            "description": "Role used in route tests",
            "permissions": ["dialogs.view"],
            "is_active": "y",
            "submit": "Save",
        },
    )
    assert created.status_code == 302

    with client.application.app_context():
        role = db.session.scalar(db.select(Role).where(Role.name == "QA Manager"))
        assert role is not None
        assert role.code.startswith("role_")
        role_id = role.id
        original_code = role.code

    edited = client.post(
        f"/settings/roles/{role_id}/edit",
        data={
            "code": "qa_manager_updated",
            "name": "Updated QA Manager",
            "description": "Updated role description",
            "permissions": ["dialogs.view", "dialogs.reply"],
            "is_active": "y",
            "submit": "Save",
        },
    )
    assert edited.status_code == 302

    with client.application.app_context():
        role = db.session.get(Role, role_id)
        assert role is not None
        assert role.code == original_code
        assert {permission.code for permission in role.permissions} == {
            "dialogs.view",
            "dialogs.reply",
        }


def test_login_logout_and_password_change_routes(
    app,
    client: FlaskClient,
) -> None:
    app.config["WTF_CSRF_ENABLED"] = False
    with app.app_context():
        db.create_all()
        administrator_role, _ = ensure_rbac_catalogue()
        employee = Employee(
            name="Login User",
            email="login-user@support.local",
            position="Support",
            password_hash="",
            is_active=True,
            must_change_password=True,
        )
        employee.set_password("Temporary-password-123!")
        employee.roles = [administrator_role]
        db.session.add(employee)
        db.session.commit()
        employee_id = employee.id

    assert client.get("/login").status_code == 200
    invalid_login = client.post(
        "/login",
        data={"email": "login-user@support.local", "password": "wrong-password"},
    )
    assert invalid_login.status_code == 200
    assert b"Invalid email address" not in invalid_login.data

    valid_login = client.post(
        "/login",
        data={
            "email": "  LOGIN-USER@SUPPORT.LOCAL  ",
            "password": "Temporary-password-123!",
        },
    )
    assert valid_login.status_code == 302
    assert valid_login.headers["Location"].endswith("/change-password")

    wrong_current_password = client.post(
        "/change-password",
        data={
            "current_password": "incorrect",
            "new_password": "New-password-123!",
            "confirm_password": "New-password-123!",
        },
    )
    assert wrong_current_password.status_code == 200

    changed = client.post(
        "/change-password",
        data={
            "current_password": "Temporary-password-123!",
            "new_password": "New-password-456!",
            "confirm_password": "New-password-456!",
        },
    )
    assert changed.status_code == 302

    with app.app_context():
        employee = db.session.get(Employee, employee_id)
        assert employee is not None
        assert employee.check_password("New-password-456!")
        assert employee.must_change_password is False

    logged_out = client.post("/logout")
    assert logged_out.status_code == 302


def test_employee_create_requires_a_password(support_system: dict[str, object]) -> None:
    response = _client(support_system).post(
        "/employees/create",
        data={
            "name": "Passwordless Agent",
            "email": "passwordless-agent@example.com",
            "position": "Support",
            "is_active": "y",
            "submit": "Save",
        },
    )

    assert response.status_code == 200
    assert "Укажите пароль".encode() in response.data


def test_employee_edit_cannot_deactivate_the_last_administrator(
    support_system: dict[str, object],
) -> None:
    client = _client(support_system)
    administrator_id = _ids(support_system)["administrator"]

    response = client.post(
        f"/employees/{administrator_id}/edit",
        data={
            "name": "Administrator",
            "email": "admin-tests@example.com",
            "position": "Administrator",
            "submit": "Save",
        },
    )

    assert response.status_code == 200
    with client.application.app_context():
        administrator = db.session.get(Employee, administrator_id)
        assert administrator is not None
        assert administrator.is_active is True


def test_invalid_dialog_status_transition_is_rejected(
    support_system: dict[str, object],
) -> None:
    client = _client(support_system)
    dialog_id = _ids(support_system)["dialog"]

    response = client.post(
        f"/dialogs/{dialog_id}/status",
        data={"status": "RESOLVED", "submit": "Change"},
    )

    assert response.status_code == 302
    with client.application.app_context():
        dialog = db.session.get(Dialog, dialog_id)
        assert dialog is not None
        assert dialog.status.value == "OPEN"


def test_default_support_role_can_be_edited(support_system: dict[str, object]) -> None:
    client = _client(support_system)
    support_role_id = _ids(support_system)["support_role"]

    response = client.get(f"/settings/roles/{support_role_id}/edit")

    assert response.status_code == 200


def test_public_message_requires_reply_permission(
    support_system: dict[str, object],
) -> None:
    client = _client(support_system)
    ids = _ids(support_system)

    with client.application.app_context():
        view_permission = db.session.scalar(
            db.select(Permission).where(Permission.code == "dialogs.view")
        )
        assert view_permission is not None
        viewer_role = Role(
            code="dialog_viewer_only",
            name="Dialog viewer only",
            permissions=[view_permission],
        )
        viewer = Employee(
            name="Read-only Employee",
            email="read-only-employee@example.com",
            position="Observer",
            password_hash="",
            is_active=True,
            roles=[viewer_role],
        )
        viewer.set_password("Read-only-password-123!")
        db.session.add(viewer)
        db.session.commit()
        viewer_id = viewer.id

    with client.session_transaction() as session:
        session["_user_id"] = str(viewer_id)
        session["_fresh"] = True

    response = client.post(
        f"/dialogs/{ids['dialog']}/messages",
        data={"text": "This response must be denied", "submit": "Send"},
    )

    assert response.status_code == 403


def test_registration_settings_page_is_accessible(support_system: dict[str, object]) -> None:
    response = _client(support_system).get("/settings/registration")
    assert response.status_code == 200


def test_registration_settings_update_requires_contact_channel(
    support_system: dict[str, object],
) -> None:
    client = _client(support_system)
    invalid = client.post(
        "/settings/registration",
        data={"automatic_enabled": "y", "manual_enabled": "y", "submit": "Save"},
    )
    assert invalid.status_code == 200

    saved = client.post(
        "/settings/registration",
        data={
            "automatic_enabled": "y",
            "manual_enabled": "y",
            "email_enabled": "y",
            "phone_enabled": "y",
            "collect_request_details": "y",
            "submit": "Save",
        },
    )
    assert saved.status_code == 302


def test_role_routing_configuration_routes(support_system: dict[str, object]) -> None:
    from app.models import RoleRoute

    client = _client(support_system)
    ids = _ids(support_system)
    source_id = ids["role"]
    target_id = ids["support_role"]

    assert client.get(f"/settings/roles/{source_id}/routing/outgoing").status_code == 200
    assert client.get(f"/settings/roles/{target_id}/routing/incoming").status_code == 200
    assert client.get(f"/settings/roles/{source_id}/routing/unknown").status_code == 404

    response = client.post(
        f"/settings/roles/{source_id}/routing/add",
        data={
            "target_role_id": str(target_id),
            "is_default": "y",
            "auto_forward_after_minutes": "15",
            "submit": "Save",
        },
    )
    assert response.status_code == 302

    with client.application.app_context():
        route = db.session.scalar(
            db.select(RoleRoute).where(
                RoleRoute.source_role_id == source_id,
                RoleRoute.target_role_id == target_id,
            )
        )
        assert route is not None
        route_id = route.id

    deleted = client.post(
        f"/settings/roles/{source_id}/routing/{route_id}/delete",
        data={"submit": "Delete"},
    )
    assert deleted.status_code == 302


def test_role_membership_and_permission_routes(support_system: dict[str, object]) -> None:
    client = _client(support_system)
    ids = _ids(support_system)
    role_id = ids["role"]
    employee_id = ids["employee"]

    added = client.post(
        f"/settings/roles/{role_id}/members/add",
        data={"employee_id": str(employee_id), "submit": "Add"},
    )
    assert added.status_code == 302

    removed = client.post(
        f"/settings/roles/{role_id}/members/{employee_id}/remove",
        data={"employee_id": str(employee_id), "submit": "Remove"},
    )
    assert removed.status_code == 302

    page = client.get(f"/settings/roles/{role_id}/permissions")
    assert page.status_code == 200
    updated = client.post(
        f"/settings/roles/{role_id}/permissions",
        data={"permissions": ["dialogs.view"], "submit": "Save"},
    )
    assert updated.status_code == 302

    with client.application.app_context():
        role = db.session.get(Role, role_id)
        assert role is not None
        assert {permission.code for permission in role.permissions} == {"dialogs.view"}


def test_administrator_can_select_only_one_first_line_role(
    support_system: dict[str, object],
) -> None:
    client = _client(support_system)
    ids = _ids(support_system)

    selected = client.post(
        f"/settings/roles/{ids['role']}/first-line",
        data={"is_first_line": "y"},
    )
    assert selected.status_code == 302

    with client.application.app_context():
        selected_role = db.session.get(Role, ids["role"])
        support_role = db.session.get(Role, ids["support_role"])
        assert selected_role is not None and selected_role.is_first_line is True
        assert support_role is not None and support_role.is_first_line is False

    restored = client.post(
        f"/settings/roles/{ids['support_role']}/first-line",
        data={"is_first_line": "y"},
    )
    assert restored.status_code == 302

    with client.application.app_context():
        selected_role = db.session.get(Role, ids["role"])
        support_role = db.session.get(Role, ids["support_role"])
        assert selected_role is not None and selected_role.is_first_line is False
        assert support_role is not None and support_role.is_first_line is True


def test_non_administrator_cannot_change_first_line_role(
    support_system: dict[str, object],
) -> None:
    client = _client(support_system)
    ids = _ids(support_system)
    with client.session_transaction() as session:
        session["_user_id"] = f"employee:{ids['employee']}"
        session["_fresh"] = True

    response = client.post(
        f"/settings/roles/{ids['role']}/first-line",
        data={"is_first_line": "y"},
    )
    assert response.status_code == 403


def test_employee_can_atomically_claim_dialog_from_their_role_queue(
    support_system: dict[str, object],
) -> None:
    client = _client(support_system)
    ids = _ids(support_system)
    with client.application.app_context():
        queued_dialog = Dialog(
            client_id=ids["client"],
            assigned_role_id=ids["support_role"],
            subject="Queue claim",
            status=DialogStatus.OPEN,
        )
        db.session.add(queued_dialog)
        db.session.commit()
        queued_dialog_id = queued_dialog.id

    with client.session_transaction() as session:
        session["_user_id"] = f"employee:{ids['employee']}"
        session["_fresh"] = True

    response = client.post(f"/dialogs/{queued_dialog_id}/claim")
    assert response.status_code == 302

    with client.application.app_context():
        claimed = db.session.get(Dialog, queued_dialog_id)
        assert claimed is not None
        assert claimed.responsible_employee_id == ids["employee"]
        assert claimed.status == DialogStatus.IN_PROGRESS
        event = db.session.scalar(
            db.select(Message).where(
                Message.dialog_id == queued_dialog_id,
                Message.author_type == AuthorType.SYSTEM,
            )
        )
        assert event is not None
