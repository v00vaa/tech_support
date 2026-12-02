"""Create an idempotent, fictional demo dataset for local development.

Run after migrations:
    python -m app.seed_demo

Every demo account uses password 1234. Never use these credentials outside
a disposable development database.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from werkzeug.security import generate_password_hash

from app import create_app
from app.extensions import db
from app.models import (
    AuthorType,
    Client,
    Dialog,
    DialogStatus,
    Employee,
    GeneralSettings,
    Message,
    Permission,
    RegistrationSettings,
    Role,
    RoleRoute,
)
from app.services.rbac_service import ensure_rbac_catalogue
from app.services.role_service import ensure_special_roles

DEMO_PASSWORD = "1234"  # nosec B105 - fixed demo-only credential requested for local seed data


def _get_or_create_role(code: str, name: str, description: str) -> Role:
    role = db.session.scalar(select(Role).where(Role.code == code))
    if role is None:
        role = Role(
            code=code,
            name=name,
            description=description,
            is_system=False,
            is_active=True,
            role_type="MAIN",
        )
        db.session.add(role)
        db.session.flush()
    return role


def _get_or_create_employee(
    *,
    email: str,
    name: str,
    position: str,
    roles: list[Role],
) -> Employee:
    employee = db.session.scalar(select(Employee).where(Employee.email == email))
    if employee is None:
        employee = Employee(
            email=email,
            name=name,
            position=position,
            password_hash=generate_password_hash(DEMO_PASSWORD),
        )
        db.session.add(employee)
    employee.name = name
    employee.position = position
    employee.is_active = True
    employee.must_change_password = False
    employee.set_password(DEMO_PASSWORD)
    employee.roles = roles
    db.session.flush()
    return employee


def _get_or_create_client(
    *,
    email: str,
    login: str,
    name: str,
    phone: str,
) -> Client:
    client = db.session.scalar(select(Client).where(Client.email == email))
    if client is None:
        client = Client(email=email, login=login, name=name, phone=phone)
        db.session.add(client)
    client.login = login
    client.name = name
    client.phone = phone
    client.is_active = True
    client.set_password(DEMO_PASSWORD)
    db.session.flush()
    return client


def _get_or_create_dialog(
    *,
    client: Client,
    subject: str,
    status: DialogStatus,
    role: Role,
    employee: Employee | None,
    channel: str = "Web",
    days_ago: int = 0,
) -> Dialog:
    dialog = db.session.scalar(
        select(Dialog).where(Dialog.client_id == client.id, Dialog.subject == subject)
    )
    created_at = datetime.now(UTC) - timedelta(days=days_ago)
    if dialog is None:
        dialog = Dialog(
            client_id=client.id,
            subject=subject,
            status=status,
            assigned_role=role,
            responsible_employee=employee,
            role_assigned_at=created_at,
            channel=channel,
            created_at=created_at,
            updated_at=created_at,
        )
        db.session.add(dialog)
        db.session.flush()
    else:
        dialog.status = status
        dialog.assigned_role = role
        dialog.responsible_employee = employee
        dialog.channel = channel
        dialog.closed_at = created_at if status == DialogStatus.CLOSED else None
    if status == DialogStatus.CLOSED:
        dialog.closed_at = created_at
    else:
        dialog.closed_at = None
    db.session.flush()
    return dialog


def _add_conversation(
    dialog: Dialog,
    entries: list[tuple[AuthorType, int | None, str, bool]],
) -> None:
    if dialog.messages:
        return
    for author_type, author_id, text, is_internal in entries:
        db.session.add(
            Message(
                dialog=dialog,
                author_type=author_type,
                author_id=author_id,
                text=text,
                is_internal=is_internal,
                moderation_status="ACCEPTED",
            )
        )


def seed_demo_data() -> None:
    """Insert or refresh demo users, roles, queues, dialogs and conversations."""
    db.create_all()
    administrator_role, support_level_1 = ensure_rbac_catalogue()

    support_level_2 = _get_or_create_role(
        "support_level_2",
        "Поддержка — уровень 2",
        "Решение сложных технических проблем и сопровождение интеграций.",
    )
    support_level_2.is_active = True
    level_2_permission_codes = {
        "clients.view",
        "dialogs.view",
        "dialogs.reply",
        "dialogs.add_internal_note",
        "dialogs.change_status",
        "dialogs.transfer",
        "dialogs.route_to_role",
    }
    support_level_2.permissions = list(
        db.session.scalars(
            select(Permission).where(Permission.code.in_(level_2_permission_codes))
        ).all()
    )
    db.session.flush()

    _, level_1_hr = ensure_special_roles(support_level_1)
    level_2_manager, _ = ensure_special_roles(support_level_2)

    administrator = _get_or_create_employee(
        email="admin@support.local",
        name="Администратор демонстрационной системы",
        position="Администратор",
        roles=[administrator_role],
    )
    anna = _get_or_create_employee(
        email="anna.petrova@support.local",
        name="Анна Петрова",
        position="Специалист поддержки — уровень 1",
        roles=[support_level_1],
    )
    dmitry = _get_or_create_employee(
        email="dmitry.smirnov@support.local",
        name="Дмитрий Смирнов",
        position="Специалист поддержки — уровень 1",
        roles=[support_level_1],
    )
    sergey = _get_or_create_employee(
        email="sergey.volkov@support.local",
        name="Сергей Волков",
        position="Старший специалист — уровень 2",
        roles=[support_level_2],
    )
    elena = _get_or_create_employee(
        email="elena.kuznetsova@support.local",
        name="Елена Кузнецова",
        position="Координатор первой линии",
        roles=[support_level_1, level_1_hr],
    )
    pavel = _get_or_create_employee(
        email="pavel.orlov@support.local",
        name="Павел Орлов",
        position="Руководитель второй линии",
        roles=[support_level_2, level_2_manager],
    )

    ivan = _get_or_create_client(
        email="ivan.ivanov@example.test",
        login="ivan.ivanov",
        name="Иван Иванов",
        phone="+7 900 100-10-01",
    )
    maria = _get_or_create_client(
        email="maria.sidorova@example.test",
        login="maria.sidorova",
        name="Мария Сидорова",
        phone="+7 900 100-10-02",
    )
    company = _get_or_create_client(
        email="it@romashka.example.test",
        login="romashka",
        name="ООО «Ромашка»",
        phone="+7 900 100-10-03",
    )
    alex = _get_or_create_client(
        email="alexey@example.test",
        login="alexey.petrov",
        name="Алексей Петров",
        phone="+7 900 100-10-04",
    )
    olga = _get_or_create_client(
        email="olga@example.test",
        login="olga.novikova",
        name="Ольга Новикова",
        phone="+7 900 100-10-05",
    )

    route = db.session.scalar(
        select(RoleRoute).where(
            RoleRoute.source_role_id == support_level_1.id,
            RoleRoute.target_role_id == support_level_2.id,
        )
    )
    if route is None:
        route = RoleRoute(source_role=support_level_1, target_role=support_level_2)
        db.session.add(route)
    for other_route in support_level_1.outgoing_routes:
        if other_route is not route:
            other_route.is_default = False
            other_route.auto_forward_after_minutes = None
    route.is_default = True
    route.auto_forward_after_minutes = 60

    dialogs: list[tuple[Dialog, list[tuple[AuthorType, int | None, str, bool]]]] = [
        (
            _get_or_create_dialog(
                client=ivan,
                subject="Не открывается личный кабинет",
                status=DialogStatus.OPEN,
                role=support_level_1,
                employee=None,
            ),
            [
                (AuthorType.CLIENT, ivan.id, "После ввода логина страница остаётся пустой.", False),
                (
                    AuthorType.CLIENT,
                    ivan.id,
                    "Пробовал Chrome и Firefox — результат одинаковый.",
                    False,
                ),
            ],
        ),
        (
            _get_or_create_dialog(
                client=maria,
                subject="Ошибка при оплате счёта",
                status=DialogStatus.IN_PROGRESS,
                role=support_level_1,
                employee=anna,
                days_ago=1,
            ),
            [
                (AuthorType.CLIENT, maria.id, "При оплате счёта появляется ошибка 502.", False),
                (AuthorType.EMPLOYEE, anna.id, "Проверяю журнал платёжного сервиса.", False),
                (AuthorType.EMPLOYEE, anna.id, "Уточнить время последней неудачной попытки.", True),
            ],
        ),
        (
            _get_or_create_dialog(
                client=company,
                subject="Не приходит код подтверждения",
                status=DialogStatus.WAITING_CLIENT,
                role=support_level_1,
                employee=dmitry,
                days_ago=2,
            ),
            [
                (
                    AuthorType.CLIENT,
                    company.id,
                    "Сотруднику не приходит код входа на почту.",
                    False,
                ),
                (AuthorType.EMPLOYEE, dmitry.id, "Проверьте папки «Спам» и «Рассылки».", False),
                (AuthorType.EMPLOYEE, dmitry.id, "Нужно запросить адрес почты сотрудника.", True),
                (AuthorType.SYSTEM, None, "Ожидаем дополнительную информацию от клиента.", False),
            ],
        ),
        (
            _get_or_create_dialog(
                client=alex,
                subject="Сбой синхронизации данных",
                status=DialogStatus.WAITING_EMPLOYEE,
                role=support_level_1,
                employee=None,
                days_ago=1,
            ),
            [
                (
                    AuthorType.CLIENT,
                    alex.id,
                    "Данные из основной системы перестали обновляться.",
                    False,
                ),
                (AuthorType.SYSTEM, None, "Обращение ожидает назначения специалиста.", False),
            ],
        ),
        (
            _get_or_create_dialog(
                client=olga,
                subject="Настройка интеграции с 1С",
                status=DialogStatus.IN_PROGRESS,
                role=support_level_2,
                employee=sergey,
                days_ago=3,
            ),
            [
                (AuthorType.CLIENT, olga.id, "Нужно настроить обмен данными с 1С.", False),
                (
                    AuthorType.EMPLOYEE,
                    sergey.id,
                    "Подготовьте версию платформы и тип конфигурации.",
                    False,
                ),
                (
                    AuthorType.EMPLOYEE,
                    sergey.id,
                    "Проверить совместимость API и формат выгрузки.",
                    True,
                ),
            ],
        ),
        (
            _get_or_create_dialog(
                client=ivan,
                subject="Запрос на подключение API",
                status=DialogStatus.OPEN,
                role=support_level_2,
                employee=None,
                days_ago=4,
            ),
            [
                (AuthorType.CLIENT, ivan.id, "Нужен доступ к API для внутренней CRM.", False),
                (AuthorType.SYSTEM, None, "Обращение передано на вторую линию поддержки.", False),
            ],
        ),
        (
            _get_or_create_dialog(
                client=company,
                subject="Восстановление доступа сотрудника",
                status=DialogStatus.RESOLVED,
                role=support_level_2,
                employee=sergey,
                days_ago=5,
            ),
            [
                (
                    AuthorType.CLIENT,
                    company.id,
                    "Сотрудник потерял доступ после смены телефона.",
                    False,
                ),
                (
                    AuthorType.EMPLOYEE,
                    sergey.id,
                    "Доступ восстановлен, повторный вход доступен.",
                    False,
                ),
                (AuthorType.CLIENT, company.id, "Подтверждаю, всё работает.", False),
            ],
        ),
        (
            _get_or_create_dialog(
                client=maria,
                subject="Как изменить контактный телефон",
                status=DialogStatus.CLOSED,
                role=support_level_1,
                employee=anna,
                days_ago=10,
            ),
            [
                (
                    AuthorType.CLIENT,
                    maria.id,
                    "Подскажите, где изменить контактный телефон?",
                    False,
                ),
                (
                    AuthorType.EMPLOYEE,
                    anna.id,
                    "Откройте профиль и выберите «Контактные данные».",
                    False,
                ),
                (AuthorType.SYSTEM, None, "Обращение закрыто.", False),
            ],
        ),
    ]

    for dialog, messages in dialogs:
        _add_conversation(dialog, messages)

    if db.session.get(GeneralSettings, 1) is None:
        db.session.add(GeneralSettings(id=1))
    if db.session.get(RegistrationSettings, 1) is None:
        db.session.add(RegistrationSettings(id=1))

    db.session.commit()

    print("Демонстрационные данные успешно подготовлены.")
    print("Пароль для всех учётных записей: 1234")
    print("")
    print("Сотрудники:")
    for employee in (administrator, anna, dmitry, sergey, elena, pavel):
        role_names = ", ".join(role.name for role in employee.roles)
        print(f"  {employee.email:<38} {employee.name} [{role_names}]")
    print("")
    print("Клиенты:")
    for client in (ivan, maria, company, alex, olga):
        print(f"  {client.login:<20} {client.email:<38} {client.name}")
    print("")
    print(f"Создано/обновлено демонстрационных обращений: {len(dialogs)}")


def main() -> None:
    app = create_app()
    with app.app_context():
        seed_demo_data()


if __name__ == "__main__":
    main()
