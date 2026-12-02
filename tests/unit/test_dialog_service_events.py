"""Dialog service keeps state changes and system history in one transaction."""

import pytest

from app.extensions import db
from app.models import Client, Dialog, DialogStatus, Message
from app.models.message import AuthorType
from app.services.dialog_service import change_status


@pytest.fixture
def dialog_record(app):
    with app.app_context():
        db.create_all()
        client = Client(
            name="Lifecycle Customer",
            login="lifecycle-customer",
            email="lifecycle@example.com",
        )
        db.session.add(client)
        db.session.flush()
        dialog = Dialog(client_id=client.id, subject="Test request", channel="Web")
        db.session.add(dialog)
        db.session.commit()
        dialog_id = dialog.id
        yield dialog_id
        db.session.remove()
        db.drop_all()


def test_status_change_and_system_event_are_committed_together(app, dialog_record):
    with app.app_context():
        dialog = db.session.get(Dialog, dialog_record)
        assert dialog is not None

        change_status(
            dialog,
            DialogStatus.IN_PROGRESS,
            system_message="Статус изменен: открыто → в работе.",
        )

        stored_dialog = db.session.get(Dialog, dialog_record)
        events = db.session.scalars(
            db.select(Message).where(Message.dialog_id == dialog_record)
        ).all()
        assert stored_dialog is not None
        assert stored_dialog.status == DialogStatus.IN_PROGRESS
        assert len(events) == 1
        assert events[0].author_type == AuthorType.SYSTEM
        assert events[0].text == "Статус изменен: открыто → в работе."


def test_invalid_status_transition_does_not_create_history_event(app, dialog_record):
    with app.app_context():
        dialog = db.session.get(Dialog, dialog_record)
        assert dialog is not None

        with pytest.raises(ValueError, match="Недопустимый переход статуса"):
            change_status(
                dialog,
                DialogStatus.WAITING_CLIENT,
                system_message="Не должно быть сохранено.",
            )

        db.session.rollback()
        stored_dialog = db.session.get(Dialog, dialog_record)
        events = db.session.scalars(
            db.select(Message).where(Message.dialog_id == dialog_record)
        ).all()
        assert stored_dialog is not None
        assert stored_dialog.status == DialogStatus.OPEN
        assert events == []
