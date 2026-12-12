"""Customer authentication and portal isolation tests."""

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
    Role,
)
from app.services.moderation_service import normalize_entry


@pytest.fixture
def customer_records(app: Flask) -> Iterator[tuple[int, int, int]]:
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    with app.app_context():
        db.create_all()
        customer = Client(name="Customer One", login="customer-one", email="one@example.com")
        customer.set_password("correct-horse-battery")
        other = Client(name="Customer Two", login="customer-two", email="two@example.com")
        other.set_password("another-correct-password")
        employee = Employee(
            name="Support Employee",
            email="employee@example.com",
            position="Support",
            password_hash="",
        )
        employee.set_password("employee-password")
        first_line_role = Role(
            code="test_first_line",
            name="Test first-line support",
            is_first_line=True,
        )
        db.session.add_all([customer, other, employee, first_line_role])
        db.session.flush()

        dialog = Dialog(client_id=other.id, subject="Private request", channel="Web")
        db.session.add(dialog)
        db.session.flush()
        own_dialog = Dialog(
            client_id=customer.id,
            assigned_role_id=first_line_role.id,
            subject="My request",
            channel="Web",
        )
        db.session.add(own_dialog)
        db.session.flush()
        db.session.add_all(
            [
                Message(
                    dialog_id=dialog.id,
                    author_type=AuthorType.EMPLOYEE,
                    author_id=None,
                    text="OTHER-CUSTOMER-INTERNAL-CONTENT",
                    is_internal=True,
                ),
                Message(
                    dialog_id=own_dialog.id,
                    author_type=AuthorType.EMPLOYEE,
                    author_id=None,
                    text="PUBLIC-ANSWER",
                    is_internal=False,
                ),
                Message(
                    dialog_id=own_dialog.id,
                    author_type=AuthorType.EMPLOYEE,
                    author_id=None,
                    text="INTERNAL-ONLY-CONTENT",
                    is_internal=True,
                ),
            ]
        )
        db.session.commit()
        ids = (customer.id, dialog.id, own_dialog.id)
        yield ids
        db.session.remove()
        db.drop_all()


def test_customer_can_login_and_open_portal(client, customer_records) -> None:
    response = client.post(
        "/client/login",
        data={"login": "CUSTOMER-ONE", "password": "correct-horse-battery"},
    )

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/portal/")

    portal_response = client.get("/portal/")
    assert portal_response.status_code == 200
    assert b"Customer One" in portal_response.data


def test_authenticated_navbar_logout_form_contains_csrf_token(client, customer_records) -> None:
    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )

    response = client.get("/portal/")

    assert response.status_code == 200
    assert b'name="csrf_token"' in response.data
    assert b'action="/logout"' in response.data


def test_customer_cannot_open_staff_pages(client, customer_records) -> None:
    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )

    response = client.get("/clients")

    assert response.status_code == 403


def test_customer_cannot_read_another_customers_dialog(client, customer_records) -> None:
    _, other_dialog_id, _ = customer_records
    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )

    response = client.get(f"/portal/dialogs/{other_dialog_id}")

    assert response.status_code == 404


def test_customer_login_rejects_invalid_password(client, customer_records) -> None:
    response = client.post(
        "/client/login",
        data={"login": "customer-one", "password": "wrong-password"},
    )

    assert response.status_code == 200
    assert "Неверный логин или пароль".encode() in response.data


def test_employee_cannot_open_customer_portal(client, customer_records) -> None:
    response = client.post(
        "/login",
        data={"email": "employee@example.com", "password": "employee-password"},
    )

    assert response.status_code == 302
    assert client.get("/portal/").status_code == 403


def test_customer_sees_public_messages_but_not_internal_notes(client, customer_records) -> None:
    _, _, own_dialog_id = customer_records
    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )

    response = client.get(f"/portal/dialogs/{own_dialog_id}")

    assert response.status_code == 200
    assert b"PUBLIC-ANSWER" in response.data
    assert b"INTERNAL-ONLY-CONTENT" not in response.data


def test_customer_can_create_a_support_dialog(client, customer_records, app) -> None:
    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )
    response = client.post(
        "/portal/dialogs/new",
        data={"subject": "New request", "message": "Please help"},
    )

    assert response.status_code == 302
    with app.app_context():
        dialog = db.session.scalar(db.select(Dialog).where(Dialog.subject == "New request"))
        assert dialog is not None
        assert dialog.channel == "Web"
        assert dialog.assigned_role_id is not None
        assert dialog.assigned_role.is_first_line is True
        assert dialog.role_assigned_at is not None


def test_customer_cannot_create_dialog_without_first_line_configuration(
    client, customer_records, app
) -> None:
    with app.app_context():
        role = db.session.scalar(db.select(Role).where(Role.code == "test_first_line"))
        assert role is not None
        role.is_first_line = False
        db.session.commit()

    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )
    response = client.post(
        "/portal/dialogs/new",
        data={"subject": "Unrouted request", "message": "Please help"},
    )

    assert response.status_code == 503
    with app.app_context():
        assert (
            db.session.scalar(db.select(Dialog).where(Dialog.subject == "Unrouted request")) is None
        )


def test_customer_can_reply_to_own_dialog(client, customer_records, app) -> None:
    _, _, own_dialog_id = customer_records
    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )
    response = client.post(
        f"/portal/dialogs/{own_dialog_id}",
        data={"text": "Additional details"},
    )

    assert response.status_code == 302
    with app.app_context():
        message = db.session.scalar(db.select(Message).where(Message.text == "Additional details"))
        assert message is not None
        assert message.author_type == AuthorType.CLIENT
        assert message.is_internal is False


def test_employee_and_customer_session_ids_are_namespaced() -> None:
    customer = Client(id=7, name="Customer", login="customer")
    employee = Employee(
        id=7,
        name="Employee",
        email="employee@example.com",
        position="Support",
        password_hash="hash",
    )

    assert customer.get_id() == "client:7"
    assert employee.get_id() == "employee:7"


def test_customer_creates_dialog_and_records_blocked_message_with_words(
    client, customer_records, app
) -> None:
    with app.app_context():
        db.session.add_all(
            [
                GeneralSettings(id=1, blocked_words_enabled=True),
                ModerationEntry(
                    kind="BLOCKED_TERM",
                    value="spam",
                    normalized_value=normalize_entry("spam"),
                ),
            ]
        )
        db.session.commit()

    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )
    response = client.post(
        "/portal/dialogs/new",
        data={"subject": "Blocked request", "message": "This is SPAM"},
    )

    assert response.status_code == 302
    with app.app_context():
        blocked_dialog = db.session.scalar(
            db.select(Dialog).where(Dialog.subject == "Blocked request")
        )
        assert blocked_dialog is not None
        assert blocked_dialog.status == DialogStatus.WAITING_CLIENT
        event = db.session.scalar(
            db.select(ModerationEvent).where(ModerationEvent.message_text == "This is SPAM")
        )
        assert event is not None
        assert event.dialog_id == blocked_dialog.id
        assert event.source == "blocked_words"
        assert event.matched_value == "spam"
        assert event.match_type == "WHOLE_WORD"
        assert event.review_status == "NEW"
        feedback = db.session.scalar(
            db.select(Message).where(
                Message.dialog_id == blocked_dialog.id,
                Message.author_type == AuthorType.SYSTEM,
                Message.text.startswith("Сообщение не отправлено."),
            )
        )
        assert feedback is not None


def test_customer_cannot_reply_with_blocked_words(client, customer_records, app) -> None:
    _, _, own_dialog_id = customer_records
    with app.app_context():
        db.session.add_all(
            [
                GeneralSettings(id=1, blocked_words_enabled=True),
                ModerationEntry(
                    kind="BLOCKED_TERM",
                    value="spam",
                    normalized_value=normalize_entry("spam"),
                ),
            ]
        )
        db.session.commit()

    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )
    response = client.post(
        f"/portal/dialogs/{own_dialog_id}",
        data={"text": "This is spam"},
    )

    assert response.status_code == 302
    with app.app_context():
        assert db.session.scalar(db.select(Message).where(Message.text == "This is spam")) is None
        event = db.session.scalar(
            db.select(ModerationEvent).where(ModerationEvent.message_text == "This is spam")
        )
        assert event is not None
        assert event.dialog_id == own_dialog_id


def test_customer_can_create_dialog_ajax_confirms_delivery_to_specialist(
    client, customer_records
) -> None:
    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )
    response = client.post(
        "/portal/dialogs/new",
        data={"subject": "AJAX request", "message": "Please help"},
        headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload is not None
    assert payload["status"] == "sent"
    assert "специалисту" in payload["message"]
    assert payload["redirect_url"].startswith("/portal/dialogs/")


def test_customer_new_dialog_uses_background_moderation_and_status_endpoint(
    client, customer_records, app
) -> None:
    with app.app_context():
        db.session.add(
            GeneralSettings(
                id=1,
                blocked_words_enabled=False,
                classifier_enabled=True,
                ollama_enabled=True,
            )
        )
        db.session.commit()

    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )
    response = client.post(
        "/portal/dialogs/new",
        data={"subject": "Background review", "message": "Please investigate"},
        headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
    )

    assert response.status_code == 202
    payload = response.get_json()
    assert payload is not None
    assert payload["status"] == "processing"
    message_id = payload["message_id"]
    assert client.get(f"/portal/messages/{message_id}/moderation").json == {"status": "processing"}

    with app.app_context():
        message = db.session.get(Message, message_id)
        assert message is not None
        message.moderation_status = "REJECTED"
        message.moderation_reason = "Уточните, когда возникла проблема."
        db.session.commit()

    result = client.get(f"/portal/messages/{message_id}/moderation")
    assert result.status_code == 200
    assert result.json == {
        "status": "needs_revision",
        "reason": "Уточните, когда возникла проблема.",
    }


def test_customer_can_create_dialog_when_blocked_word_filter_is_disabled(
    client, customer_records, app
) -> None:
    with app.app_context():
        db.session.add(
            GeneralSettings(
                id=1,
                blocked_words="spam",
                blocked_words_enabled=False,
            )
        )
        db.session.commit()

    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )
    response = client.post(
        "/portal/dialogs/new",
        data={"subject": "Allowed while filter disabled", "message": "This is spam"},
    )

    assert response.status_code == 302
    with app.app_context():
        dialog = db.session.scalar(
            db.select(Dialog).where(Dialog.subject == "Allowed while filter disabled")
        )
        assert dialog is not None


def test_classifier_rejects_invalid_customer_message_in_background(
    client, customer_records, app, monkeypatch
) -> None:
    with app.app_context():
        db.session.add(
            GeneralSettings(
                id=1,
                classifier_enabled=True,
                ollama_enabled=True,
            )
        )
        db.session.commit()

    monkeypatch.setattr(
        "app.services.moderation_queue_service.classify_message",
        lambda message, settings: {
            "is_invalid": True,
            "category": "abuse",
            "reason": "Сообщение содержит оскорбления.",
            "confidence": 0.99,
        },
    )
    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )
    response = client.post(
        "/portal/dialogs/new",
        data={"subject": "Invalid request", "message": "Bad message"},
    )

    assert response.status_code == 302
    with app.app_context():
        dialog = db.session.scalar(db.select(Dialog).where(Dialog.subject == "Invalid request"))
        assert dialog is not None
        message = db.session.scalar(
            db.select(Message).where(Message.dialog_id == dialog.id, Message.text == "Bad message")
        )
        assert message is not None
        assert message.moderation_status == "PENDING"
        from app.services.moderation_queue_service import process_pending_moderation

        assert process_pending_moderation(limit=1) == 1
        db.session.refresh(message)
        assert message.moderation_status == "REJECTED"
        assert message.moderation_reason == "Сообщение содержит оскорбления."
        event = db.session.scalar(
            db.select(ModerationEvent).where(ModerationEvent.dialog_id == dialog.id)
        )
        assert event is not None
        assert event.message_text == message.text
        assert event.source == "classifier"
        assert event.model_name == "qwen2.5:3b"
        assert event.category == "abuse"
        assert event.confidence == 0.99
        feedback = db.session.scalar(
            db.select(Message).where(
                Message.dialog_id == dialog.id,
                Message.author_type == AuthorType.SYSTEM,
                Message.text.startswith("Сообщение не отправлено."),
            )
        )
        assert feedback is not None
        dialog_id = dialog.id

    rejected_dialog_response = client.get(f"/portal/dialogs/{dialog_id}")
    assert rejected_dialog_response.status_code == 200
    assert b"Bad message" not in rejected_dialog_response.data
    assert "Сообщение не отправлено.".encode() in rejected_dialog_response.data

    retry_response = client.post(
        f"/portal/dialogs/{dialog_id}",
        data={"text": "The issue started yesterday and affects login."},
        headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
    )
    assert retry_response.status_code == 202
    retry_payload = retry_response.get_json()
    assert retry_payload is not None
    assert retry_payload["status"] == "processing"

    with app.app_context():
        rejected_message = db.session.scalar(
            db.select(Message).where(Message.text == "Bad message")
        )
        retry_message = db.session.scalar(
            db.select(Message).where(
                Message.dialog_id == dialog_id,
                Message.text == "The issue started yesterday and affects login.",
            )
        )
        assert rejected_message is not None
        assert rejected_message.moderation_status == "SUPERSEDED"
        assert retry_message is not None
        assert retry_message.moderation_status == "PENDING"


def test_customer_new_dialog_queues_ai_assistant_when_classifier_is_disabled(
    client, customer_records, app
) -> None:
    with app.app_context():
        db.session.add(
            GeneralSettings(
                id=1,
                blocked_words_enabled=False,
                classifier_enabled=False,
                ollama_enabled=True,
                ai_assistant_enabled=True,
            )
        )
        db.session.commit()

    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )
    response = client.post(
        "/portal/dialogs/new",
        data={"subject": "AI assistant only", "message": "I cannot sign in"},
        headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
    )

    assert response.status_code == 202
    payload = response.get_json()
    assert payload is not None
    assert payload["status"] == "processing"
    with app.app_context():
        message = db.session.get(Message, payload["message_id"])
        assert message is not None
        assert message.moderation_status == "PENDING"


def test_classifier_is_not_called_when_ollama_is_disabled(
    client, customer_records, app, monkeypatch
) -> None:
    with app.app_context():
        db.session.add(
            GeneralSettings(
                id=1,
                classifier_enabled=True,
                ollama_enabled=False,
            )
        )
        db.session.commit()

    def fail_if_called(*args, **kwargs):
        raise AssertionError("Ollama must stay disabled")

    monkeypatch.setattr("app.web.routes.classify_message", fail_if_called)
    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )
    response = client.post(
        "/portal/dialogs/new",
        data={"subject": "No model request", "message": "Normal message"},
    )

    assert response.status_code == 302


def test_customer_cannot_open_moderation_journal(client, customer_records) -> None:
    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )

    response = client.get("/settings/moderation/events")

    assert response.status_code == 403


def test_accepted_customer_message_is_not_recorded_in_moderation_journal(
    client, customer_records, app
) -> None:
    with app.app_context():
        db.session.add(GeneralSettings(id=1, blocked_words_enabled=True, classifier_enabled=False))
        db.session.commit()
    client.post(
        "/client/login",
        data={"login": "customer-one", "password": "correct-horse-battery"},
    )
    response = client.post(
        "/portal/dialogs/new",
        data={"subject": "Allowed request", "message": "Normal support request"},
    )
    assert response.status_code == 302
    with app.app_context():
        dialog = db.session.scalar(db.select(Dialog).where(Dialog.subject == "Allowed request"))
        assert dialog is not None
        event = db.session.scalar(
            db.select(ModerationEvent).where(ModerationEvent.dialog_id == dialog.id)
        )
        assert event is None
        accepted_message = db.session.scalar(
            db.select(Message).where(
                Message.dialog_id == dialog.id,
                Message.author_type == AuthorType.CLIENT,
                Message.text == "Normal support request",
            )
        )
        assert accepted_message is not None
        assert accepted_message.moderation_status == "ACCEPTED"
