"""Moderation journal access and review tests."""

from collections.abc import Iterator

import pytest
from flask import Flask

from app.extensions import db
from app.models import (
    AuthorType,
    Client,
    Dialog,
    DialogStatus,
    Employee,
    GeneralSettings,
    Message,
    ModerationEntry,
    ModerationEvent,
    Permission,
    Role,
)
from app.services.moderation_service import BLOCKED_TERM, normalize_entry


@pytest.fixture
def moderation_review_records(app: Flask) -> Iterator[int]:
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    with app.app_context():
        db.create_all()
        client = Client(name="Moderation Customer", login="moderation-customer")
        client.set_password("customer-password")
        employee = Employee(
            name="Moderation Reviewer",
            email="reviewer@example.com",
            position="Reviewer",
            password_hash="",
        )
        employee.set_password("reviewer-password")
        role = Role(code="moderation_reviewer", name="Moderation reviewer")
        role.permissions = [
            Permission(
                code="settings.view",
                name="View settings",
                category="settings",
            ),
            Permission(
                code="settings.edit",
                name="Edit settings",
                category="settings",
            ),
        ]
        employee.roles.append(role)
        first_line_role = Role(
            code="test_first_line",
            name="First line",
            is_first_line=True,
            is_active=True,
            role_type="MAIN",
        )
        db.session.add_all(
            [
                client,
                employee,
                first_line_role,
                GeneralSettings(
                    id=1,
                    blocked_words_enabled=True,
                    classifier_enabled=False,
                    ollama_enabled=False,
                ),
            ]
        )
        db.session.add(
            ModerationEntry(
                kind=BLOCKED_TERM,
                value="badword",
                normalized_value=normalize_entry("badword"),
                match_type="WHOLE_WORD",
                is_active=True,
            )
        )
        db.session.flush()
        dialog = Dialog(
            client_id=client.id,
            subject="Moderation test",
            channel="Web",
            status=DialogStatus.OPEN,
        )
        db.session.add(dialog)
        db.session.flush()
        event = ModerationEvent(
            dialog_id=dialog.id,
            source="classifier",
            message_text="Example rejected text",
            reason="Некорректное сообщение",
            category="abuse",
            confidence=0.95,
        )
        db.session.add(event)
        db.session.commit()
        event_id = event.id
        yield event_id
        db.session.remove()
        db.drop_all()


def test_blocked_initial_message_still_creates_dialog_and_explains_rejection(
    client, app: Flask, moderation_review_records: int
) -> None:
    login_response = client.post(
        "/client/login",
        data={"login": "moderation-customer", "password": "customer-password"},
    )
    assert login_response.status_code == 302

    response = client.post(
        "/portal/dialogs/new",
        data={"subject": "Blocked request", "message": "This contains badword."},
    )
    assert response.status_code == 302

    with app.app_context():
        dialog = db.session.scalar(db.select(Dialog).where(Dialog.subject == "Blocked request"))
        assert dialog is not None
        event = db.session.scalar(
            db.select(ModerationEvent).where(ModerationEvent.dialog_id == dialog.id)
        )
        assert event is not None
        assert event.message_text == "This contains badword."
        assert event.matched_value == "badword"

        messages = db.session.scalars(
            db.select(Message).where(Message.dialog_id == dialog.id)
        ).all()
        assert any(
            message.author_type == AuthorType.SYSTEM
            and "Сообщение не отправлено." in message.text
            and "переформулируйте" in message.text
            for message in messages
        )
        assert not any(message.author_type == AuthorType.CLIENT for message in messages)


def test_employee_with_settings_permission_can_review_moderation_event(
    client, app: Flask, moderation_review_records: int
) -> None:
    response = client.post(
        "/login",
        data={"email": "reviewer@example.com", "password": "reviewer-password"},
    )
    assert response.status_code == 302

    journal_response = client.get("/settings/moderation/events")
    assert journal_response.status_code == 200
    assert b"Example rejected text" in journal_response.data

    review_response = client.post(
        f"/settings/moderation/events/{moderation_review_records}/review",
        data={"review_status": "IGNORED", "review_note": "Ложное срабатывание"},
    )
    assert review_response.status_code == 302

    with app.app_context():
        event = db.session.get(ModerationEvent, moderation_review_records)
        assert event is not None
        assert event.review_status == "IGNORED"
        assert event.review_note == "Ложное срабатывание"
        assert event.reviewed_by_employee_id is not None
        assert event.reviewed_at is not None


def test_employee_without_settings_edit_cannot_review_event(
    client, app: Flask, moderation_review_records: int
) -> None:
    with app.app_context():
        role = db.session.scalar(db.select(Role).where(Role.code == "moderation_reviewer"))
        assert role is not None
        role.permissions = [
            permission for permission in role.permissions if permission.code != "settings.edit"
        ]
        db.session.commit()

    client.post(
        "/login",
        data={"email": "reviewer@example.com", "password": "reviewer-password"},
    )
    response = client.post(
        f"/settings/moderation/events/{moderation_review_records}/review",
        data={"review_status": "REVIEWED", "review_note": ""},
    )

    assert response.status_code == 403


def test_moderation_journal_contains_only_blocked_messages(
    client, moderation_review_records: int
) -> None:
    client.post(
        "/login",
        data={"email": "reviewer@example.com", "password": "reviewer-password"},
    )
    response = client.get("/settings/moderation/events")
    assert response.status_code == 200
    assert "Найдено записей: 1".encode() in response.data
    assert b"Example rejected text" in response.data
