"""Message service transaction-boundary tests."""

from collections.abc import Iterator

import pytest

from app.extensions import db
from app.models import AuthorType, Client, Dialog, Message
from app.services.message_service import create_message


@pytest.fixture
def dialog_id(app) -> Iterator[int]:
    with app.app_context():
        db.create_all()
        client = Client(
            name="Message Customer",
            login="message-customer",
            email="message@example.com",
        )
        db.session.add(client)
        db.session.flush()
        dialog = Dialog(client_id=client.id, subject="Message test", channel="Web")
        db.session.add(dialog)
        db.session.commit()
        value = dialog.id
        yield value
        db.session.remove()
        db.drop_all()


def test_create_message_can_join_callers_transaction(app, dialog_id):
    with app.app_context():
        message = create_message(
            dialog_id, AuthorType.EMPLOYEE, 1, "Transactional reply", commit=False
        )
        assert message.id is not None
        assert db.session.scalar(db.select(db.func.count()).select_from(Message)) == 1

        db.session.rollback()
        assert db.session.scalar(db.select(db.func.count()).select_from(Message)) == 0


def test_create_message_commits_by_default(app, dialog_id):
    with app.app_context():
        message = create_message(dialog_id, AuthorType.EMPLOYEE, 1, "Committed reply")
        message_id = message.id
        db.session.remove()

        stored = db.session.get(Message, message_id)
        assert stored is not None
        assert stored.text == "Committed reply"
