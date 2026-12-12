"""Make moderation_events a dialog-linked journal of rejected messages.

Revision ID: 20261212_01
Revises: 20261127_02
Create Date: 2026-12-12
"""

from alembic import op
import sqlalchemy as sa

revision = "20261212_01"
down_revision = "20261127_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()

    # Preserve old rejected events by creating a dialog when an event predates one.
    orphaned_events = bind.execute(
        sa.text(
            "SELECT id, client_id, created_at, reason FROM moderation_events "
            "WHERE decision = 'REJECTED' AND dialog_id IS NULL ORDER BY id"
        )
    ).mappings()
    for event in orphaned_events:
        client_id = event["client_id"]
        if client_id is None:
            client_id = bind.execute(
                sa.text(
                    "INSERT INTO clients (name, is_active) "
                    "VALUES (:name, false) RETURNING id"
                ),
                {"name": f"Удалённый клиент для события модерации #{event['id']}"},
            ).scalar_one()

        dialog_id = bind.execute(
            sa.text(
                "INSERT INTO dialogs "
                "(client_id, subject, status, channel, created_at, updated_at) "
                "VALUES (:client_id, :subject, 'WAITING_CLIENT', 'Web', :created_at, :created_at) "
                "RETURNING id"
            ),
            {
                "client_id": client_id,
                "subject": f"Историческая блокировка #{event['id']}",
                "created_at": event["created_at"],
            },
        ).scalar_one()
        bind.execute(
            sa.text("UPDATE moderation_events SET dialog_id = :dialog_id WHERE id = :event_id"),
            {"dialog_id": dialog_id, "event_id": event["id"]},
        )
        bind.execute(
            sa.text(
                "INSERT INTO messages "
                "(dialog_id, author_type, author_id, text, is_internal, created_at, updated_at, moderation_status) "
                "VALUES (:dialog_id, 'SYSTEM', NULL, :text, false, :created_at, :created_at, 'ACCEPTED')"
            ),
            {
                "dialog_id": dialog_id,
                "text": (
                    f"Сообщение не отправлено. Причина: {event['reason']}\\n"
                    "Исправьте текст с учётом рекомендации и отправьте его повторно."
                ),
                "created_at": event["created_at"],
            },
        )

    # Accepted and bypassed decisions are deliberately not part of this journal.
    bind.execute(sa.text("DELETE FROM moderation_events WHERE decision <> 'REJECTED'"))

    op.drop_constraint("ck_moderation_event_decision", "moderation_events", type_="check")
    op.drop_constraint("moderation_events_client_id_fkey", "moderation_events", type_="foreignkey")
    op.drop_constraint(
        "fk_moderation_events_message_id_messages", "moderation_events", type_="foreignkey"
    )
    op.drop_constraint("moderation_events_dialog_id_fkey", "moderation_events", type_="foreignkey")
    op.drop_index("ix_moderation_events_client_id", table_name="moderation_events")
    op.drop_index("ix_moderation_events_message_id", table_name="moderation_events")
    op.drop_column("moderation_events", "client_id")
    op.drop_column("moderation_events", "message_id")
    op.drop_column("moderation_events", "decision")
    op.alter_column("moderation_events", "dialog_id", existing_type=sa.Integer(), nullable=False)
    op.create_foreign_key(
        "fk_moderation_events_dialog_id_dialogs",
        "moderation_events",
        "dialogs",
        ["dialog_id"],
        ["id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_moderation_events_dialog_id_dialogs", "moderation_events", type_="foreignkey"
    )
    op.alter_column("moderation_events", "dialog_id", existing_type=sa.Integer(), nullable=True)
    op.add_column("moderation_events", sa.Column("client_id", sa.Integer(), nullable=True))
    op.add_column("moderation_events", sa.Column("message_id", sa.Integer(), nullable=True))
    op.add_column(
        "moderation_events",
        sa.Column("decision", sa.String(length=20), nullable=False, server_default="REJECTED"),
    )
    op.create_foreign_key(
        "moderation_events_client_id_fkey",
        "moderation_events",
        "clients",
        ["client_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_moderation_events_message_id_messages",
        "moderation_events",
        "messages",
        ["message_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "moderation_events_dialog_id_fkey",
        "moderation_events",
        "dialogs",
        ["dialog_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_moderation_events_client_id", "moderation_events", ["client_id"])
    op.create_index("ix_moderation_events_message_id", "moderation_events", ["message_id"])
    op.create_check_constraint(
        "ck_moderation_event_decision",
        "moderation_events",
        "decision IN ('ACCEPTED', 'REJECTED', 'BYPASSED')",
    )
