"""Client CRUD operations with history-preserving deactivation."""

from app.extensions import db
from app.models.client import Client


def create_client(name: str, email: str, phone: str | None) -> Client:
    client = Client(name=name, email=email, phone=phone or None)
    db.session.add(client)
    db.session.commit()
    return client


def update_client(client: Client, name: str, email: str, phone: str | None) -> Client:
    client.name, client.email, client.phone = name, email, phone or None
    db.session.commit()
    return client


def set_client_active_state(client: Client, is_active: bool) -> Client:
    """Deactivate or restore a client without deleting their support history."""
    if client.is_active != is_active:
        client.is_active = is_active
        db.session.commit()
    return client


def deactivate_client(client: Client) -> Client:
    """Deactivate a client; dialogs, messages, and attachments remain intact."""
    return set_client_active_state(client, False)
