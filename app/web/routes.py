"""Browser routes split into compact entity blueprints."""

import csv
import io
import re
from collections.abc import Callable
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any, NamedTuple
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    get_flashed_messages,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from flask.typing import ResponseReturnValue
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy import exists, func, or_, update

from app.extensions import db
from app.models import (
    Attachment,
    AuthorType,
    Client,
    Dialog,
    DialogStatus,
    Employee,
    EmployeeInvitation,
    GeneralSettings,
    Message,
    ModerationEntry,
    ModerationEvent,
    Permission,
    RegistrationSettings,
    Role,
    RoleRoute,
)
from app.services import client_service, dialog_service, employee_service, message_service
from app.services.access_control_service import (
    can_access_dialog,
    can_delegate_permissions,
    has_permission,
    is_active_administrator,
    permission_required,
)
from app.services.classifier_service import classify_message
from app.services.employee_invitation_service import (
    EmployeeInvitationConflict,
    InvalidEmployeeInvitation,
    accept_employee_invitation,
    create_employee_invitation,
    get_valid_employee_invitation,
    revoke_employee_invitation,
    send_employee_invitation_email,
)
from app.services.moderation_service import (
    BLOCKED_TERM,
    INVALID_EXAMPLE,
    add_entries,
    find_blocked_entries,
    import_entries,
    parse_import_content,
)
from app.services.ollama_client import OllamaClient, OllamaError
from app.services.registration_provider import (
    RegistrationProviderError,
    RegistrationTokenInvalid,
    get_registration_provider,
)
from app.services.role_service import (
    assign_employee_roles,
    can_manage_role_members,
    manage_role_members,
    save_role,
    update_employee_active_state,
)
from app.services.routing_service import (
    delete_role_route,
    route_dialog_to_role,
    save_role_route,
)
from app.web.forms import (
    AssignForm,
    ChangePasswordForm,
    ClientDialogForm,
    ClientForm,
    ClientLoginForm,
    ClientRegistrationForm,
    ClientReplyForm,
    DialogEditForm,
    DialogRouteForm,
    EmployeeForm,
    EmployeeInvitationAcceptForm,
    EmployeeInvitationForm,
    EmployeeRolesForm,
    GeneralSettingsForm,
    LoginForm,
    MessageForm,
    ModerationImportForm,
    ModerationReviewForm,
    ModerationSettingsForm,
    OllamaSettingsForm,
    RegistrationSettingsForm,
    RoleFirstLineForm,
    RoleForm,
    RoleMemberForm,
    RoleMemberRemoveForm,
    RolePermissionsForm,
    RoleRouteDeleteForm,
    RoleRouteForm,
    StatusForm,
    WebChannelSettingsForm,
    WorkflowRouteForm,
)

main_bp = Blueprint("main", __name__)
auth_bp = Blueprint("auth", __name__)
clients_bp = Blueprint("clients", __name__, url_prefix="/clients")
employees_bp = Blueprint("employees", __name__, url_prefix="/employees")
dialogs_bp = Blueprint("dialogs", __name__, url_prefix="/dialogs")
messages_bp = Blueprint("messages", __name__, url_prefix="/messages")
settings_bp = Blueprint("settings", __name__, url_prefix="/settings")
portal_bp = Blueprint("portal", __name__, url_prefix="/portal")


_ALLOWED_ATTACHMENT_EXTENSIONS = {
    "csv",
    "doc",
    "docx",
    "gif",
    "jpeg",
    "jpg",
    "pdf",
    "png",
    "txt",
    "webp",
    "xls",
    "xlsx",
    "zip",
}
_MAX_ATTACHMENT_SIZE = 10 * 1024 * 1024
_MAX_ATTACHMENTS_PER_MESSAGE = 5
_OLE_SIGNATURE = bytes.fromhex("D0CF11E0A1B11AE1")
_PNG_SIGNATURE = bytes.fromhex("89504E470D0A1A0A")


def _detect_attachment_content_type(filename: str, content: bytes) -> str:
    """Validate file bytes against the allowed extension and return a trusted MIME type."""
    extension = Path(filename).suffix.lower().removeprefix(".")

    if extension in {"jpg", "jpeg"} and content.startswith(bytes.fromhex("FFD8FF")):
        return "image/jpeg"
    if extension == "png" and content.startswith(_PNG_SIGNATURE):
        return "image/png"
    if extension == "gif" and content[:6] in {b"GIF87a", b"GIF89a"}:
        return "image/gif"
    if (
        extension == "webp"
        and len(content) >= 12
        and content[:4] == b"RIFF"
        and content[8:12] == b"WEBP"
    ):
        return "image/webp"
    if extension == "pdf" and content.startswith(b"%PDF-"):
        return "application/pdf"
    if extension in {"doc", "xls"} and content.startswith(_OLE_SIGNATURE):
        return "application/msword" if extension == "doc" else "application/vnd.ms-excel"

    if extension in {"zip", "docx", "xlsx"}:
        try:
            with ZipFile(io.BytesIO(content)) as archive:
                names = set(archive.namelist())
        except (BadZipFile, OSError):
            names = set()

        if extension == "zip" and names:
            return "application/zip"
        if extension == "docx" and {
            "[Content_Types].xml",
            "word/document.xml",
        }.issubset(names):
            return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        if extension == "xlsx" and {
            "[Content_Types].xml",
            "xl/workbook.xml",
        }.issubset(names):
            return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    if extension in {"txt", "csv"}:
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = ""
        else:
            has_control_chars = any(
                ord(character) < 32 and character not in "\t\n\r" for character in text
            )
            if text and not has_control_chars:
                return "text/csv" if extension == "csv" else "text/plain"

    raise ValueError("Содержимое файла не соответствует его расширению.")


class ModerationDecision(NamedTuple):
    """Complete outcome of one customer-message moderation pass."""

    reason: str | None
    classifier_unavailable: bool
    category: str | None
    confidence: float | None
    source: str
    decision: str
    model_name: str | None
    matched_value: str | None
    match_type: str | None


def _moderate_customer_message(
    message: str,
    settings: GeneralSettings | None,
    *,
    include_classifier: bool = True,
) -> ModerationDecision:
    """Evaluate deterministic rules first, then the optional AI classifier."""
    if settings is None:
        return ModerationDecision(None, False, None, None, "none", "BYPASSED", None, None, None)

    source = "none"
    if settings.blocked_words_enabled:
        source = "blocked_words"
        records = db.session.scalars(
            db.select(ModerationEntry)
            .where(
                ModerationEntry.kind == BLOCKED_TERM,
                ModerationEntry.is_active.is_(True),
            )
            .order_by(ModerationEntry.id)
        ).all()
        matches = find_blocked_entries(message, records)
        if matches:
            match = matches[0]
            return ModerationDecision(
                "Сообщение содержит недопустимое выражение. Удалите его или переформулируйте эту "
                "часть нейтрально, сохранив суть обращения.",
                False,
                match.category or "blocked_words",
                None,
                "blocked_words",
                "REJECTED",
                None,
                match.value,
                match.match_type,
            )

    if settings.classifier_enabled and include_classifier:
        source = "classifier"
        if not settings.ollama_enabled:
            return ModerationDecision(
                None,
                True,
                None,
                None,
                source,
                "BYPASSED",
                None,
                None,
                None,
            )
        try:
            classification = classify_message(message, settings)
        except (OllamaError, ValueError):
            current_app.logger.exception("Message classification failed; allowing message")
            return ModerationDecision(
                None,
                True,
                None,
                None,
                source,
                "BYPASSED",
                settings.ollama_model,
                None,
                None,
            )
        if classification["is_invalid"] and (
            classification["confidence"] >= settings.classifier_min_confidence
        ):
            reason = classification["reason"].strip()
            return ModerationDecision(
                reason
                or (
                    "Уточните суть обращения, укажите ожидаемый результат и уже выполненные "
                    "действия. Если часть сведений недоступна, сообщите об этом и опишите, "
                    "что известно."
                ),
                False,
                classification["category"][:80] or None,
                classification["confidence"],
                source,
                "REJECTED",
                settings.ollama_model,
                None,
                None,
            )
        reason = (
            "Классификатор отметил сообщение, но уверенность ниже порога."
            if classification["is_invalid"]
            else "Классификатор не обнаружил нарушений."
        )
        return ModerationDecision(
            reason,
            False,
            classification["category"][:80] or None,
            classification["confidence"],
            source,
            "ACCEPTED",
            settings.ollama_model,
            None,
            None,
        )

    if not settings.blocked_words_enabled:
        return ModerationDecision(None, False, None, None, "none", "BYPASSED", None, None, None)
    return ModerationDecision(
        None,
        False,
        None,
        None,
        source,
        "ACCEPTED",
        None,
        None,
        None,
    )


def _should_queue_ai_processing(settings: GeneralSettings | None) -> bool:
    """Queue the Ollama pipeline when classification or customer guidance is enabled."""
    return bool(
        settings
        and settings.ollama_enabled
        and (settings.classifier_enabled or settings.ai_assistant_enabled)
    )


def _dialog_has_unresolved_moderation(dialog_id: int, *, include_rejected: bool = True) -> bool:
    """Check whether a dialog has messages not yet delivered to the support queue."""
    statuses = ["PENDING", "PROCESSING"]
    if include_rejected:
        statuses.append("REJECTED")
    return (
        db.session.scalar(
            db.select(Message.id)
            .where(
                Message.dialog_id == dialog_id,
                Message.moderation_status.in_(statuses),
                Message.deleted_at.is_(None),
            )
            .limit(1)
        )
        is not None
    )


def _record_moderation_decision(
    *,
    client_id: int,
    dialog_id: int | None,
    message: str,
    result: ModerationDecision,
    message_id: int | None = None,
) -> None:
    """Persist a complete moderation decision without breaking message delivery."""
    db.session.add(
        ModerationEvent(
            client_id=client_id,
            dialog_id=dialog_id,
            message_id=message_id,
            source=result.source,
            message_text=message if result.decision == "REJECTED" else "",
            decision=result.decision,
            category=result.category,
            matched_value=result.matched_value,
            match_type=result.match_type,
            model_name=result.model_name,
            reason=result.reason
            or (
                "Сообщение принято: нарушений не обнаружено."
                if result.decision == "ACCEPTED"
                else "Проверка модерации не выполнялась."
            ),
            confidence=result.confidence,
        )
    )
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Could not persist moderation decision event")


def _store_message_attachments(message: Message, uploads: list[Any]) -> list[Path]:
    """Persist validated uploads under private instance storage, never the public static folder."""
    selected = [upload for upload in uploads if upload and upload.filename]
    if len(selected) > _MAX_ATTACHMENTS_PER_MESSAGE:
        raise ValueError(f"Можно прикрепить не более {_MAX_ATTACHMENTS_PER_MESSAGE} файлов.")

    prepared: list[tuple[Any, str, str, int, str]] = []
    for upload in selected:
        original_name = (upload.filename or "").replace("\\", "/").rsplit("/", maxsplit=1)[-1]
        filename = re.sub(r"[\\x00-\\x1f\\x7f]", "", original_name).strip()
        suffix = Path(filename).suffix.lower()
        extension = suffix.removeprefix(".")
        if not filename or extension not in _ALLOWED_ATTACHMENT_EXTENSIONS:
            raise ValueError("Недопустимый тип файла.")

        upload.stream.seek(0, 2)
        size_bytes = upload.stream.tell()
        upload.stream.seek(0)
        if size_bytes <= 0 or size_bytes > _MAX_ATTACHMENT_SIZE:
            raise ValueError("Размер каждого файла должен быть от 1 байта до 10 МБ.")
        content = upload.stream.read()
        upload.stream.seek(0)
        content_type = _detect_attachment_content_type(filename, content)
        prepared.append((upload, filename, suffix, size_bytes, content_type))

    storage_dir = Path(current_app.instance_path) / "uploads"
    storage_dir.mkdir(parents=True, exist_ok=True)
    saved_paths: list[Path] = []
    try:
        for upload, filename, suffix, size_bytes, content_type in prepared:
            storage_key = f"{uuid4().hex}{suffix}"
            path = storage_dir / storage_key
            upload.save(path)
            saved_paths.append(path)
            db.session.add(
                Attachment(
                    message_id=message.id,
                    filename=filename[:255],
                    storage_key=storage_key,
                    content_type=content_type,
                    size_bytes=size_bytes,
                )
            )
    except Exception:
        _remove_saved_attachments(saved_paths)
        raise
    return saved_paths


def _remove_saved_attachments(paths: list[Path]) -> None:
    for path in paths:
        path.unlink(missing_ok=True)


def _dialog_edit_form(form: DialogEditForm) -> None:
    """Populate choices for editing dialog metadata without changing its queue."""
    form.client_id.choices = [
        (client.id, client.name)
        for client in db.session.scalars(db.select(Client).order_by(Client.name))
    ]
    form.responsible_employee_id.choices = [(0, "Не назначен")] + [
        (employee.id, employee.name)
        for employee in db.session.scalars(
            db.select(Employee).where(Employee.is_active).order_by(Employee.name)
        )
    ]
    configured_channels = current_app.config.get(
        "SUPPORT_CHANNELS",
        [("Web", "Веб-кабинет"), ("API", "Внешний API"), ("Widget", "Виджет")],
    )
    form.channel.choices = [(str(value), str(label)) for value, label in configured_channels]


def _assign_form(form: AssignForm) -> None:
    form.responsible_employee_id.choices = [(0, "Не назначен")] + [
        (employee.id, employee.name)
        for employee in db.session.scalars(
            db.select(Employee).where(Employee.is_active).order_by(Employee.name)
        )
    ]


@main_bp.get("/")
@login_required
@permission_required("dialogs.view")
def index() -> ResponseReturnValue:
    stats = {
        "clients": db.session.scalar(db.select(func.count()).select_from(Client)) or 0,
        "employees": db.session.scalar(db.select(func.count()).select_from(Employee)) or 0,
        "open": db.session.scalar(
            db.select(func.count()).select_from(Dialog).where(Dialog.status == DialogStatus.OPEN)
        )
        or 0,
        "in_progress": db.session.scalar(
            db.select(func.count())
            .select_from(Dialog)
            .where(Dialog.status == DialogStatus.IN_PROGRESS)
        )
        or 0,
        "closed": db.session.scalar(
            db.select(func.count()).select_from(Dialog).where(Dialog.status == DialogStatus.CLOSED)
        )
        or 0,
    }
    return render_template("index.html", stats=stats)


def _get_registration_settings() -> RegistrationSettings:
    """Return the singleton registration settings row, creating defaults if needed."""
    settings = db.session.get(RegistrationSettings, 1)
    if settings is None:
        settings = RegistrationSettings(id=1)
        db.session.add(settings)
        db.session.commit()
    return settings


def _load_external_client(token: str) -> dict[str, str | None]:
    """Fetch the profile from the configured main-system adapter."""
    try:
        profile = get_registration_provider().get_profile(token)
    except RegistrationTokenInvalid:
        abort(400, description="Ссылка регистрации недействительна или устарела.")
    except RegistrationProviderError:
        current_app.logger.exception("Main-system registration profile request failed")
        abort(503, description="Сервис основной системы временно недоступен.")
    return {
        "external_id": profile.external_id,
        "name": profile.name,
        "email": profile.email,
        "phone": profile.phone,
    }


def _redeem_registration_token(token: str, external_id: str) -> bool:
    """Redeem after local account creation; the provider operation must be idempotent."""
    try:
        get_registration_provider().redeem_token(
            token,
            idempotency_key=f"support-client-{external_id}",
        )
    except RegistrationTokenInvalid:
        current_app.logger.warning(
            "Registration token redemption rejected for external client %s", external_id
        )
        return False
    except RegistrationProviderError:
        current_app.logger.exception(
            "Could not redeem registration token for external client %s", external_id
        )
        return False
    return True


@auth_bp.route("/register", methods=["GET", "POST"])
def client_register() -> ResponseReturnValue:
    """Register a client manually or confirm a profile fetched from the main system."""
    if current_user.is_authenticated:
        if isinstance(current_user._get_current_object(), Client):
            return redirect(url_for("portal.index"))
        return redirect(url_for("main.index"))

    settings = _get_registration_settings()
    token = (request.args.get("token") or request.form.get("registration_token") or "").strip()
    automatic_mode = bool(token)

    if automatic_mode and not settings.automatic_enabled:
        abort(404)
    if not automatic_mode and not settings.manual_enabled:
        abort(404)

    external_client = _load_external_client(token) if automatic_mode else None
    form = ClientRegistrationForm()
    if external_client and request.method == "GET":
        form.name.data = external_client["name"] or ""
        form.email.data = external_client["email"] or ""
        form.phone.data = external_client["phone"] or ""

    existing_client = None
    if external_client:
        existing_client = db.session.scalar(
            db.select(Client).where(Client.external_id == external_client["external_id"])
        )

    if existing_client is not None:
        assert external_client is not None
        if _redeem_registration_token(token, str(external_client["external_id"])):
            flash(
                "Этот профиль уже зарегистрирован. Ссылка регистрации больше не действует.",
                "info",
            )
        else:
            flash(
                "Аккаунт уже создан, но подтвердить использование ссылки в основной системе "
                "не удалось. Повторите попытку позже или обратитесь к администратору.",
                "warning",
            )
        return redirect(url_for("auth.client_registration_complete"))

    if form.validate_on_submit():
        errors: list[str] = []
        email = (form.email.data or "").strip().lower() if settings.email_enabled else None
        phone = (form.phone.data or "").strip() if settings.phone_enabled else None
        if not email and not phone:
            errors.append("Укажите хотя бы один доступный способ связи.")
        if email and db.session.scalar(db.select(Client).where(func.lower(Client.email) == email)):
            errors.append("Этот email уже используется.")
        if phone and db.session.scalar(db.select(Client).where(Client.phone == phone)):
            errors.append("Этот телефон уже используется.")

        login_value = (form.login.data or "").strip().casefold()
        if db.session.scalar(db.select(Client).where(func.lower(Client.login) == login_value)):
            errors.append("Этот логин уже используется.")

        request_name = (form.name.data or "").strip()
        if settings.collect_request_details and not request_name:
            errors.append("Укажите имя для обращений.")

        if errors:
            form.login.errors = [*form.login.errors, *[e for e in errors if "логин" in e.lower()]]
            form.email.errors = [*form.email.errors, *[e for e in errors if "email" in e.lower()]]
            form.phone.errors = [*form.phone.errors, *[e for e in errors if "телефон" in e.lower()]]
            form.name.errors = [*form.name.errors, *[e for e in errors if "имя" in e.lower()]]
            if any("способ связи" in e for e in errors):
                target = form.email if settings.email_enabled else form.phone
                target.errors = [*target.errors, "Укажите хотя бы один доступный способ связи."]
        else:
            if automatic_mode and not external_client:
                abort(400)
            assert form.password.data is not None

            name = request_name if settings.collect_request_details else login_value
            client = Client(
                name=name,
                login=login_value,
                email=email,
                phone=phone,
                external_id=external_client["external_id"] if external_client else None,
            )
            client.set_password(form.password.data)
            db.session.add(client)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise

            if (
                automatic_mode
                and external_client is not None
                and not _redeem_registration_token(token, str(external_client["external_id"]))
            ):
                flash(
                    "Аккаунт создан, но основная система пока не подтвердила использование "
                    "ссылки. Не создавайте повторный аккаунт; обратитесь к администратору.",
                    "warning",
                )
            else:
                flash(
                    "Аккаунт клиента создан. Теперь можно войти в клиентский кабинет.",
                    "success",
                )
            # Do not keep the bearer token in the address bar after the POST.
            return redirect(url_for("auth.client_registration_complete"))

    response = make_response(
        render_template(
            "auth/register.html",
            form=form,
            settings=settings,
            external_client=external_client,
            automatic_mode=automatic_mode,
            already_registered=False,
            registration_token=token if automatic_mode else "",
        )
    )
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@auth_bp.get("/register/complete")
def client_registration_complete() -> ResponseReturnValue:
    """Show registration result without redirecting customers to employee login."""
    messages = get_flashed_messages(with_categories=True)
    if not messages:
        return redirect(url_for("auth.client_login"))
    response = make_response(render_template("auth/registration_complete.html", messages=messages))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def client_required(view: Callable[..., Any]) -> Callable[..., Any]:
    """Require a logged-in customer, never an employee account."""

    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        if not current_user.is_authenticated:
            return redirect(url_for("auth.client_login"))
        if not isinstance(current_user._get_current_object(), Client):
            abort(403)
        if not current_user.is_active:
            abort(403)
        return view(*args, **kwargs)

    return wrapped


@auth_bp.route("/client/login", methods=["GET", "POST"])
def client_login() -> ResponseReturnValue:
    """Authenticate a customer by their local username and password."""
    if current_user.is_authenticated:
        if isinstance(current_user._get_current_object(), Client):
            return redirect(url_for("portal.index"))
        return redirect(url_for("main.index"))

    form = ClientLoginForm()
    if form.validate_on_submit():
        login_value = (form.login.data or "").strip().casefold()
        client = db.session.scalar(db.select(Client).where(func.lower(Client.login) == login_value))
        if client and client.is_active and client.check_password(form.password.data):
            login_user(client, remember=False, fresh=True)
            flash("Вы успешно вошли в клиентский кабинет.", "success")
            return redirect(url_for("portal.index"))
        flash("Неверный логин или пароль.", "danger")

    return render_template("auth/client_login.html", form=form)


@auth_bp.route("/login", methods=["GET", "POST"])
def login() -> ResponseReturnValue:
    if current_user.is_authenticated:
        if isinstance(current_user._get_current_object(), Client):
            return redirect(url_for("portal.index"))
        if getattr(current_user, "must_change_password", False):
            return redirect(url_for("auth.change_password"))
        return redirect(url_for("main.index"))
    form = LoginForm()
    if form.validate_on_submit():
        employee = db.session.scalar(db.select(Employee).where(Employee.email == form.email.data))
        if employee and employee.is_active and employee.check_password(form.password.data):
            login_user(employee)
            flash("Вы успешно вошли в систему.", "success")
            if employee.must_change_password:
                return redirect(url_for("auth.change_password"))
            return redirect(url_for("main.index"))
        flash("Неверный email или пароль.", "danger")
    return render_template(
        "auth/login.html",
        form=form,
        registration_settings=_get_registration_settings(),
        registration_demo_enabled=(current_app.config["REGISTRATION_PROVIDER_MODE"] == "mock"),
    )


@auth_bp.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password() -> ResponseReturnValue:
    form = ChangePasswordForm()
    if form.validate_on_submit():
        if not current_user.check_password(form.current_password.data):
            form.current_password.errors = [
                *form.current_password.errors,
                "Текущий пароль указан неверно.",
            ]
        else:
            current_user.set_password(form.new_password.data)
            current_user.must_change_password = False
            db.session.commit()
            flash("Пароль успешно изменен.", "success")
            return redirect(url_for("main.index"))
    return render_template("auth/change_password.html", form=form)


@auth_bp.post("/logout")
@login_required
def logout() -> ResponseReturnValue:
    was_client = isinstance(current_user._get_current_object(), Client)
    logout_user()
    flash("Вы вышли из системы.", "info")
    return redirect(url_for("auth.client_login" if was_client else "auth.login"))


@portal_bp.get("/", endpoint="index")
@client_required
def portal_index() -> ResponseReturnValue:
    """Show only the current customer's support requests."""
    dialogs = db.session.scalars(
        db.select(Dialog)
        .where(Dialog.client_id == current_user.id)
        .order_by(Dialog.updated_at.desc())
    ).all()
    settings = db.session.get(GeneralSettings, 1)
    web_channel_enabled = settings.web_channel_enabled if settings else True
    return render_template(
        "portal/index.html", dialogs=dialogs, web_channel_enabled=web_channel_enabled
    )


def _moderation_applies_to_dialog(dialog: Dialog) -> bool:
    """Only moderate while a dialog is waiting unclaimed in the first-line queue."""
    if dialog.responsible_employee_id is not None:
        return False
    first_line_role = db.session.scalar(
        db.select(Role.id).where(
            Role.is_first_line.is_(True),
            Role.is_active.is_(True),
            Role.role_type == "MAIN",
            Role.scope_role_id.is_(None),
            Role.code != "administrator",
        )
    )
    return (
        first_line_role is not None
        and dialog.assigned_role_id == first_line_role
        and dialog.status
        in {
            DialogStatus.OPEN,
            DialogStatus.WAITING_EMPLOYEE,
            DialogStatus.WAITING_CLIENT,
        }
        and not _dialog_has_unresolved_moderation(dialog.id, include_rejected=False)
    )


def _moderation_bypassed_decision() -> ModerationDecision:
    """Represent a workflow-approved message that must not be blocked by moderation."""
    return ModerationDecision(None, False, None, None, "workflow", "BYPASSED", None, None, None)


@portal_bp.route("/dialogs/new", methods=["GET", "POST"], endpoint="dialog_create")
@client_required
def portal_dialog_create() -> ResponseReturnValue:
    """Create a customer dialog after checking its first message."""
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    settings = db.session.get(GeneralSettings, 1)
    if settings is not None and not settings.web_channel_enabled:
        notice = "Приём новых обращений через веб-кабинет временно отключён."
        if is_ajax:
            return jsonify(status="error", message=notice), 503
        flash(notice, "warning")
        return redirect(url_for("portal.index"))

    form = ClientDialogForm()
    if form.validate_on_submit():
        first_line_role = db.session.scalar(
            db.select(Role).where(
                Role.is_first_line.is_(True),
                Role.is_active.is_(True),
                Role.role_type == "MAIN",
                Role.scope_role_id.is_(None),
                Role.code != "administrator",
            )
        )
        if first_line_role is None:
            notice = (
                "Создание обращений временно недоступно: администратор не настроил "
                "активную роль первого уровня поддержки."
            )
            if is_ajax:
                return jsonify(status="error", message=notice), 503
            flash(notice, "danger")
            return render_template("portal/dialog_form.html", form=form), 503

        raw_message = (form.message.data or "").strip()
        async_moderation = _should_queue_ai_processing(settings)
        moderation = _moderate_customer_message(
            raw_message,
            settings,
            include_classifier=not async_moderation,
        )
        if moderation.decision == "REJECTED":
            _record_moderation_decision(
                client_id=current_user.id,
                dialog_id=None,
                message=raw_message,
                result=moderation,
            )
            if is_ajax:
                return jsonify(status="needs_revision", message=moderation.reason), 422
            form.message.errors = [
                *form.message.errors,
                moderation.reason or "Сообщение отклонено.",
            ]
            return render_template("portal/dialog_form.html", form=form), 400

        now = datetime.now(UTC)
        dialog = Dialog(
            client_id=current_user.id,
            assigned_role_id=first_line_role.id,
            role_assigned_at=now,
            subject=(form.subject.data or "").strip(),
            channel="Web",
            status=DialogStatus.OPEN,
        )
        db.session.add(dialog)
        db.session.flush()
        dialog.updated_at = datetime.now(UTC)
        db.session.add(
            Message(
                dialog_id=dialog.id,
                author_type=AuthorType.SYSTEM,
                author_id=None,
                text="Обращение создано.",
                is_internal=False,
            )
        )
        message = Message(
            dialog_id=dialog.id,
            author_type=AuthorType.CLIENT,
            author_id=current_user.id,
            text=raw_message,
            is_internal=False,
            moderation_status=(
                "PENDING"
                if async_moderation
                else "BYPASSED"
                if moderation.decision == "BYPASSED"
                else "ACCEPTED"
            ),
        )
        db.session.add(message)
        db.session.flush()
        saved_paths: list[Path] = []
        try:
            saved_paths = _store_message_attachments(message, form.attachments.data or [])
            db.session.commit()
        except ValueError as error:
            db.session.rollback()
            _remove_saved_attachments(saved_paths)
            if is_ajax:
                return jsonify(status="error", message=str(error)), 400
            form.message.errors = [*form.message.errors, str(error)]
            return render_template("portal/dialog_form.html", form=form), 400
        except Exception:
            db.session.rollback()
            _remove_saved_attachments(saved_paths)
            raise

        if not async_moderation:
            _record_moderation_decision(
                client_id=current_user.id,
                dialog_id=dialog.id,
                message=raw_message,
                result=moderation,
                message_id=message.id,
            )
        destination = url_for("portal.dialog_detail", dialog_id=dialog.id)
        if async_moderation:
            flash("Сообщение принято. Выполняется проверка.", "info")
            if is_ajax:
                return jsonify(
                    status="processing",
                    message="Сообщение принято. Выполняется проверка.",
                    redirect_url=destination,
                    message_id=message.id,
                ), 202
            return redirect(destination)
        if is_ajax:
            flash("Обращение создано. Сообщение отправлено специалисту.", "success")
            return jsonify(
                status="sent",
                message="Обращение создано. Сообщение отправлено специалисту.",
                redirect_url=destination,
            )
        if moderation.classifier_unavailable:
            flash(
                "Классификатор временно недоступен; сообщение принято без AI-проверки.",
                "warning",
            )
        flash("Обращение создано. Сообщение отправлено специалисту.", "success")
        return redirect(destination)

    if is_ajax:
        errors = {
            field: [str(error) for error in field_errors]
            for field, field_errors in form.errors.items()
        }
        return jsonify(status="error", message="Проверьте заполнение формы.", errors=errors), 400
    return render_template("portal/dialog_form.html", form=form)


@portal_bp.get("/messages/<int:message_id>/moderation", endpoint="moderation_status")
@client_required
def portal_moderation_status(message_id: int) -> ResponseReturnValue:
    """Return the moderation state of a message owned by the authenticated customer."""
    message = db.session.scalar(
        db.select(Message)
        .join(Dialog, Message.dialog_id == Dialog.id)
        .where(
            Message.id == message_id,
            Message.author_type == AuthorType.CLIENT,
            Message.deleted_at.is_(None),
            Dialog.client_id == current_user.id,
        )
    )
    if message is None:
        abort(404)
    state = message.moderation_status
    if state in {"PENDING", "PROCESSING"}:
        return jsonify(status="processing")
    if state == "REJECTED":
        return jsonify(status="needs_revision", reason=message.moderation_reason or "")
    if state == "SUPERSEDED":
        return jsonify(status="superseded")
    follow_up = db.session.scalar(
        db.select(Message.id)
        .where(
            Message.dialog_id == message.dialog_id,
            Message.id > message.id,
            Message.author_type == AuthorType.SYSTEM,
            Message.is_internal.is_(False),
            Message.deleted_at.is_(None),
        )
        .limit(1)
    )
    if follow_up is not None:
        return jsonify(status="refresh")
    return jsonify(status="sent")


@portal_bp.route("/dialogs/<int:dialog_id>", methods=["GET", "POST"], endpoint="dialog_detail")
@client_required
def portal_dialog_detail(dialog_id: int) -> ResponseReturnValue:
    """Read and reply only to a dialog owned by the authenticated customer."""
    dialog = db.session.scalar(
        db.select(Dialog).where(
            Dialog.id == dialog_id,
            Dialog.client_id == current_user.id,
        )
    )
    if dialog is None:
        abort(404)

    form = ClientReplyForm()
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    if request.method == "POST":
        if dialog.status == DialogStatus.CLOSED:
            abort(403, description="Закрытое обращение нельзя продолжить.")
        if form.validate_on_submit():
            if _dialog_has_unresolved_moderation(dialog.id, include_rejected=False):
                notice = "Дождитесь завершения проверки предыдущего сообщения."
                if is_ajax:
                    return jsonify(status="error", message=notice), 409
                flash(notice, "warning")
                return redirect(url_for("portal.dialog_detail", dialog_id=dialog.id))

            global_settings = db.session.get(GeneralSettings, 1)
            raw_message = (form.text.data or "").strip()
            moderation_applies = _moderation_applies_to_dialog(dialog)
            async_moderation = moderation_applies and _should_queue_ai_processing(global_settings)
            moderation = (
                _moderate_customer_message(
                    raw_message,
                    global_settings,
                    include_classifier=not async_moderation,
                )
                if moderation_applies
                else _moderation_bypassed_decision()
            )
            if moderation.decision == "REJECTED":
                _record_moderation_decision(
                    client_id=current_user.id,
                    dialog_id=dialog.id,
                    message=raw_message,
                    result=moderation,
                )
                if is_ajax:
                    return jsonify(status="needs_revision", message=moderation.reason), 422
                flash(moderation.reason or "Сообщение отклонено.", "danger")
                return redirect(url_for("portal.dialog_detail", dialog_id=dialog.id))

            dialog.updated_at = datetime.now(UTC)
            message = Message(
                dialog_id=dialog.id,
                author_type=AuthorType.CLIENT,
                author_id=current_user.id,
                text=raw_message,
                is_internal=False,
                moderation_status=(
                    "PENDING"
                    if async_moderation
                    else "BYPASSED"
                    if moderation.decision == "BYPASSED"
                    else "ACCEPTED"
                ),
            )
            db.session.execute(
                update(Message)
                .where(
                    Message.dialog_id == dialog.id,
                    Message.moderation_status == "REJECTED",
                )
                .values(moderation_status="SUPERSEDED")
            )
            db.session.add(message)
            db.session.flush()
            saved_paths: list[Path] = []
            try:
                saved_paths = _store_message_attachments(message, form.attachments.data or [])
                if dialog.status == DialogStatus.WAITING_CLIENT:
                    dialog.status = (
                        DialogStatus.IN_PROGRESS
                        if dialog.responsible_employee_id is not None
                        else DialogStatus.WAITING_EMPLOYEE
                    )
                db.session.commit()
            except ValueError as error:
                db.session.rollback()
                _remove_saved_attachments(saved_paths)
                if is_ajax:
                    return jsonify(status="error", message=str(error)), 400
                form.text.errors = [*form.text.errors, str(error)]
            except Exception:
                db.session.rollback()
                _remove_saved_attachments(saved_paths)
                raise
            else:
                if not async_moderation:
                    _record_moderation_decision(
                        client_id=current_user.id,
                        dialog_id=dialog.id,
                        message=raw_message,
                        result=moderation,
                        message_id=message.id,
                    )
                destination = url_for("portal.dialog_detail", dialog_id=dialog.id)
                if async_moderation:
                    flash("Сообщение принято. Выполняется проверка.", "info")
                    if is_ajax:
                        return jsonify(
                            status="processing",
                            message="Сообщение принято. Выполняется проверка.",
                            redirect_url=destination,
                            message_id=message.id,
                        ), 202
                    return redirect(destination)
                if is_ajax:
                    flash("Сообщение отправлено специалисту.", "success")
                    return jsonify(
                        status="sent",
                        message="Сообщение отправлено специалисту.",
                        redirect_url=destination,
                    )
                if moderation.classifier_unavailable:
                    flash(
                        "Классификатор временно недоступен; сообщение принято без AI-проверки.",
                        "warning",
                    )
                flash("Сообщение отправлено специалисту.", "success")
                return redirect(destination)

        if is_ajax:
            errors = {
                field: [str(error) for error in field_errors]
                for field, field_errors in form.errors.items()
            }
            return (
                jsonify(status="error", message="Проверьте заполнение формы.", errors=errors),
                400,
            )

    before_message_id = request.args.get("before", type=int)
    message_query = db.select(Message).where(
        Message.dialog_id == dialog.id,
        Message.is_internal.is_(False),
        Message.deleted_at.is_(None),
    )
    if before_message_id:
        message_query = message_query.where(Message.id < before_message_id)
    message_batch = db.session.scalars(message_query.order_by(Message.id.desc()).limit(51)).all()
    has_older_messages = len(message_batch) > 50
    visible_messages = list(reversed(message_batch[:50]))
    dialog_attachments = db.session.scalars(
        db.select(Attachment)
        .join(Message, Attachment.message_id == Message.id)
        .where(
            Message.dialog_id == dialog.id,
            Message.is_internal.is_(False),
            Message.deleted_at.is_(None),
        )
        .order_by(Message.id.desc(), Attachment.id.desc())
    ).all()
    client_dialogs = db.session.scalars(
        db.select(Dialog)
        .where(Dialog.client_id == current_user.id)
        .order_by(Dialog.updated_at.desc())
    ).all()
    return render_template(
        "portal/dialog_detail.html",
        dialog=dialog,
        messages=visible_messages,
        form=form,
        client_dialogs=client_dialogs,
        dialog_attachments=dialog_attachments,
        has_older_messages=has_older_messages,
    )


@clients_bp.get("")
@login_required
@permission_required("clients.view")
def client_list() -> ResponseReturnValue:
    """Search and paginate the customer directory on the database side."""
    search = (request.args.get("q") or "").strip()[:100]
    linked_filter = request.args.get("linked", "")
    if linked_filter not in {"linked", "standalone", ""}:
        linked_filter = ""
    status_filter = request.args.get("status", "")
    if status_filter not in {"active", "inactive", ""}:
        status_filter = ""
    page = max(request.args.get("page", 1, type=int) or 1, 1)
    per_page = 25

    statement = db.select(Client)
    count_statement = db.select(func.count()).select_from(Client)
    if search:
        pattern = f"%{search.casefold()}%"
        search_clause = (
            func.lower(Client.name).like(pattern)
            | func.lower(func.coalesce(Client.login, "")).like(pattern)
            | func.lower(func.coalesce(Client.email, "")).like(pattern)
            | func.lower(func.coalesce(Client.phone, "")).like(pattern)
        )
        statement = statement.where(search_clause)
        count_statement = count_statement.where(search_clause)
    if linked_filter == "linked":
        statement = statement.where(Client.external_id.is_not(None))
        count_statement = count_statement.where(Client.external_id.is_not(None))
    elif linked_filter == "standalone":
        statement = statement.where(Client.external_id.is_(None))
        count_statement = count_statement.where(Client.external_id.is_(None))
    if status_filter == "active":
        statement = statement.where(Client.is_active.is_(True))
        count_statement = count_statement.where(Client.is_active.is_(True))
    elif status_filter == "inactive":
        statement = statement.where(Client.is_active.is_(False))
        count_statement = count_statement.where(Client.is_active.is_(False))

    total = db.session.scalar(count_statement) or 0
    total_pages = max((total + per_page - 1) // per_page, 1)
    page = min(page, total_pages)
    clients = db.session.scalars(
        statement.order_by(Client.name, Client.id).offset((page - 1) * per_page).limit(per_page)
    ).all()
    return render_template(
        "clients/list.html",
        clients=clients,
        search=search,
        linked_filter=linked_filter,
        status_filter=status_filter,
        page=page,
        total_pages=total_pages,
        total=total,
        page_numbers=range(max(1, page - 2), min(total_pages, page + 2) + 1),
    )


@clients_bp.route("/create", methods=["GET", "POST"])
@login_required
@permission_required("clients.create")
def client_create() -> ResponseReturnValue:
    form = ClientForm()
    if form.validate_on_submit():
        assert form.name.data is not None
        assert form.email.data is not None

        client_service.create_client(
            form.name.data,
            form.email.data,
            form.phone.data,
        )
        flash("Клиент создан.", "success")
        return redirect(url_for("clients.client_list"))
    return render_template("clients/create.html", form=form)


@clients_bp.get("/<int:client_id>")
@login_required
@permission_required("clients.view")
def client_detail(client_id: int) -> ResponseReturnValue:
    return render_template("clients/detail.html", client=db.get_or_404(Client, client_id))


@clients_bp.route("/<int:client_id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("clients.edit")
def client_edit(client_id: int) -> ResponseReturnValue:
    client = db.get_or_404(Client, client_id)
    form = ClientForm(obj=client)
    if form.validate_on_submit():
        assert form.name.data is not None
        assert form.email.data is not None

        client_service.update_client(
            client,
            form.name.data,
            form.email.data,
            form.phone.data,
        )
        flash("Клиент изменен.", "success")
        return redirect(url_for("clients.client_detail", client_id=client.id))
    return render_template("clients/edit.html", form=form, client=client)


@clients_bp.post("/<int:client_id>/deactivate")
@login_required
@permission_required("clients.delete")
def client_delete(client_id: int) -> ResponseReturnValue:
    client_service.deactivate_client(db.get_or_404(Client, client_id))
    flash("Клиент отключен. История обращений сохранена.", "info")
    return redirect(url_for("clients.client_list"))


@clients_bp.post("/<int:client_id>/activate")
@login_required
@permission_required("clients.edit")
def client_activate(client_id: int) -> ResponseReturnValue:
    client_service.set_client_active_state(db.get_or_404(Client, client_id), True)
    flash("Клиент снова активен.", "success")
    return redirect(url_for("clients.client_list"))


@employees_bp.get("")
@login_required
@permission_required("employees.view")
def employee_list() -> ResponseReturnValue:
    """Search, filter, and paginate the employee directory."""
    search = (request.args.get("q") or "").strip()[:100]
    status_filter = request.args.get("status", "")
    if status_filter not in {"active", "inactive", ""}:
        status_filter = ""
    role_filter = request.args.get("role", type=int)
    if role_filter is not None and role_filter < 1:
        role_filter = None
    page = max(request.args.get("page", 1, type=int) or 1, 1)
    per_page = 25

    statement = db.select(Employee)
    count_statement = db.select(func.count()).select_from(Employee)
    if search:
        pattern = f"%{search.casefold()}%"
        search_clause = (
            func.lower(Employee.name).like(pattern)
            | func.lower(Employee.email).like(pattern)
            | func.lower(Employee.position).like(pattern)
        )
        statement = statement.where(search_clause)
        count_statement = count_statement.where(search_clause)
    if status_filter == "active":
        statement = statement.where(Employee.is_active.is_(True))
        count_statement = count_statement.where(Employee.is_active.is_(True))
    elif status_filter == "inactive":
        statement = statement.where(Employee.is_active.is_(False))
        count_statement = count_statement.where(Employee.is_active.is_(False))
    if role_filter is not None:
        role_clause = Employee.roles.any(Role.id == role_filter)
        statement = statement.where(role_clause)
        count_statement = count_statement.where(role_clause)

    total = db.session.scalar(count_statement) or 0
    total_pages = max((total + per_page - 1) // per_page, 1)
    page = min(page, total_pages)
    employees = db.session.scalars(
        statement.order_by(Employee.name, Employee.id).offset((page - 1) * per_page).limit(per_page)
    ).all()
    roles = db.session.scalars(db.select(Role).where(Role.is_active).order_by(Role.name)).all()
    return render_template(
        "employees/list.html",
        employees=employees,
        search=search,
        status_filter=status_filter,
        role_filter=role_filter,
        roles=roles,
        page=page,
        total_pages=total_pages,
        total=total,
        page_numbers=range(max(1, page - 2), min(total_pages, page + 2) + 1),
    )


@auth_bp.route("/accept-invitation/<token>", methods=["GET", "POST"])
def accept_employee_invitation_route(token: str) -> ResponseReturnValue:
    """Activate a staff account using a valid single-use invitation."""
    if current_user.is_authenticated:
        if isinstance(current_user._get_current_object(), Client):
            logout_user()
        else:
            return redirect(url_for("main.index"))

    try:
        invitation = get_valid_employee_invitation(token)
    except InvalidEmployeeInvitation:
        abort(410, description="Приглашение недействительно или срок его действия истёк.")

    form = EmployeeInvitationAcceptForm()
    if form.validate_on_submit():
        assert form.password.data is not None
        try:
            employee = accept_employee_invitation(token, form.password.data)
        except InvalidEmployeeInvitation:
            abort(410, description="Приглашение уже использовано или отозвано.")
        except EmployeeInvitationConflict as error:
            db.session.rollback()
            flash(str(error), "danger")
        else:
            login_user(employee, fresh=True)
            flash("Учётная запись создана. Добро пожаловать в Support Desk!", "success")
            return redirect(url_for("main.index"))

    response = make_response(
        render_template("auth/accept_employee_invitation.html", form=form, invitation=invitation)
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@employees_bp.route("/invitations", methods=["GET", "POST"])
@login_required
@permission_required("employees.create")
def employee_invitations() -> ResponseReturnValue:
    """List pending invitations and issue new single-use invitation links."""
    form = EmployeeInvitationForm()
    available_roles = db.session.scalars(
        db.select(Role)
        .where(Role.is_active, Role.role_type == "MAIN", Role.code != "administrator")
        .order_by(Role.name)
    ).all()
    form.role_id.choices = [(role.id, role.name) for role in available_roles]
    if form.validate_on_submit():
        assert form.email.data is not None
        assert form.name.data is not None
        assert form.position.data is not None
        try:
            invitation, token = create_employee_invitation(
                email=form.email.data,
                name=form.name.data,
                position=form.position.data,
                invited_by_employee_id=current_user.id,
                role_id=form.role_id.data,
            )
            try:
                send_employee_invitation_email(invitation, token)
            except Exception:
                revoke_employee_invitation(invitation)
                current_app.logger.exception(
                    "Не удалось отправить приглашение сотруднику id=%s", invitation.id
                )
                flash("Не удалось отправить приглашение. Проверьте настройки SMTP.", "danger")
            else:
                flash(f"Приглашение отправлено на {invitation.email}.", "success")
            return redirect(url_for("employees.employee_invitations"))
        except EmployeeInvitationConflict as error:
            db.session.rollback()
            form.email.errors = [*form.email.errors, str(error)]
        except ValueError as error:
            db.session.rollback()
            form.role_id.errors = [*form.role_id.errors, str(error)]

    invitations = db.session.scalars(
        db.select(EmployeeInvitation)
        .where(
            EmployeeInvitation.accepted_at.is_(None),
            EmployeeInvitation.revoked_at.is_(None),
            EmployeeInvitation.expires_at > datetime.now(UTC),
        )
        .order_by(EmployeeInvitation.created_at.desc())
        .limit(100)
    ).all()
    return render_template(
        "employees/invitations.html",
        form=form,
        invitations=invitations,
    )


@employees_bp.post("/invitations/<int:invitation_id>/revoke")
@login_required
@permission_required("employees.create")
def employee_invitation_revoke(invitation_id: int) -> ResponseReturnValue:
    invitation = db.get_or_404(EmployeeInvitation, invitation_id)
    try:
        revoke_employee_invitation(invitation)
        flash("Приглашение отозвано.", "success")
    except InvalidEmployeeInvitation:
        db.session.rollback()
        flash("Это приглашение уже использовано.", "warning")
    return redirect(url_for("employees.employee_invitations"))


@employees_bp.route("/create", methods=["GET", "POST"])
@login_required
@permission_required("employees.create")
def employee_create() -> ResponseReturnValue:
    form = EmployeeForm()
    if form.validate_on_submit():
        if not form.password.data:
            form.password.errors = [
                *form.password.errors,
                "Укажите пароль.",
            ]
        else:
            assert form.name.data is not None
            assert form.email.data is not None
            assert form.position.data is not None

            employee_service.create_employee(
                form.name.data,
                form.email.data,
                form.position.data,
                form.password.data,
                form.is_active.data,
            )
            flash("Сотрудник создан.", "success")
            return redirect(url_for("employees.employee_list"))
    return render_template("employees/create.html", form=form)


@employees_bp.get("/<int:employee_id>")
@login_required
@permission_required("employees.view")
def employee_detail(employee_id: int) -> ResponseReturnValue:
    return render_template("employees/detail.html", employee=db.get_or_404(Employee, employee_id))


@employees_bp.route("/<int:employee_id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("employees.edit")
def employee_edit(employee_id: int) -> ResponseReturnValue:
    employee = db.get_or_404(Employee, employee_id)
    form = EmployeeForm(obj=employee)
    if form.validate_on_submit():
        assert form.name.data is not None
        assert form.email.data is not None
        assert form.position.data is not None
        try:
            employee_service.update_employee(
                employee,
                form.name.data,
                form.email.data,
                form.position.data,
                form.is_active.data,
            )
            flash("Сотрудник изменен.", "success")
            return redirect(url_for("employees.employee_detail", employee_id=employee.id))
        except ValueError as error:
            db.session.rollback()
            form.is_active.errors = [
                *form.is_active.errors,
                str(error),
            ]
    return render_template("employees/edit.html", form=form, employee=employee)


@employees_bp.post("/<int:employee_id>/delete")
@login_required
@permission_required("employees.deactivate")
def employee_delete(employee_id: int) -> ResponseReturnValue:
    employee = db.get_or_404(Employee, employee_id)
    if employee.id == current_user.id:
        flash("Нельзя отключить текущего пользователя.", "danger")
    else:
        try:
            update_employee_active_state(employee, False)
            flash("Сотрудник отключен.", "info")
        except ValueError as error:
            db.session.rollback()
            flash(str(error), "danger")
    return redirect(url_for("employees.employee_list"))


@dialogs_bp.get("")
@login_required
@permission_required("dialogs.view")
def dialog_list() -> ResponseReturnValue:
    """Show only the employee's own dialogs and queues belonging to their roles."""
    own_dialogs = db.session.scalars(
        db.select(Dialog)
        .where(Dialog.responsible_employee_id == current_user.id)
        .order_by(Dialog.updated_at.desc())
        .limit(50)
    ).all()
    queue_roles = [
        role
        for role in current_user.roles
        if role.is_active and role.role_type == "MAIN" and role.code != "administrator"
    ]
    queue_dialogs = {}
    queue_stats = {}
    for role in queue_roles:
        queue_dialogs[role.id] = db.session.scalars(
            db.select(Dialog)
            .where(
                Dialog.assigned_role_id == role.id,
                Dialog.responsible_employee_id.is_(None),
                Dialog.status.in_([DialogStatus.OPEN, DialogStatus.WAITING_EMPLOYEE]),
                ~exists().where(
                    Message.dialog_id == Dialog.id,
                    Message.moderation_status.in_(["PENDING", "PROCESSING", "REJECTED"]),
                    Message.deleted_at.is_(None),
                ),
            )
            .order_by(Dialog.updated_at.asc())
            .limit(50)
        ).all()
        queue_stats[role.id] = {
            "waiting": db.session.scalar(
                db.select(func.count())
                .select_from(Dialog)
                .where(
                    Dialog.assigned_role_id == role.id,
                    Dialog.responsible_employee_id.is_(None),
                    Dialog.status.in_([DialogStatus.OPEN, DialogStatus.WAITING_EMPLOYEE]),
                    ~exists().where(
                        Message.dialog_id == Dialog.id,
                        Message.moderation_status.in_(["PENDING", "PROCESSING", "REJECTED"]),
                        Message.deleted_at.is_(None),
                    ),
                )
            )
            or 0,
            "active": db.session.scalar(
                db.select(func.count())
                .select_from(Dialog)
                .where(
                    Dialog.assigned_role_id == role.id,
                    Dialog.status == DialogStatus.IN_PROGRESS,
                )
            )
            or 0,
        }
    return render_template(
        "dialogs/list.html",
        own_dialogs=own_dialogs,
        queue_roles=queue_roles,
        queue_dialogs=queue_dialogs,
        queue_stats=queue_stats,
    )


@dialogs_bp.get("/<int:dialog_id>")
@login_required
@permission_required("dialogs.view")
def dialog_detail(dialog_id: int) -> ResponseReturnValue:
    dialog = db.get_or_404(Dialog, dialog_id)
    if not can_access_dialog(current_user, dialog):
        abort(403)
    message_form, status_form, assign_form = MessageForm(), StatusForm(), AssignForm()
    status_form.status.data = dialog.status.value
    assign_form.responsible_employee_id.data = dialog.responsible_employee_id or 0
    _assign_form(assign_form)
    can_view_notes = has_permission(current_user, "dialogs.add_internal_note")
    before_message_id = request.args.get("before", type=int)
    message_query = db.select(Message).where(
        Message.dialog_id == dialog.id,
        Message.is_internal.is_(False),
        Message.deleted_at.is_(None),
        Message.moderation_status.in_(["ACCEPTED", "BYPASSED"]),
    )
    if before_message_id:
        message_query = message_query.where(Message.id < before_message_id)
    message_batch = db.session.scalars(message_query.order_by(Message.id.desc()).limit(51)).all()
    has_older_messages = len(message_batch) > 50
    visible_messages = list(reversed(message_batch[:50]))
    internal_notes = (
        db.session.scalars(
            db.select(Message)
            .where(
                Message.dialog_id == dialog.id,
                Message.is_internal.is_(True),
                Message.deleted_at.is_(None),
            )
            .order_by(Message.id.desc())
            .limit(50)
        ).all()
        if can_view_notes
        else []
    )
    attachment_query = (
        db.select(Attachment)
        .join(Message, Attachment.message_id == Message.id)
        .where(
            Message.dialog_id == dialog.id,
            Message.deleted_at.is_(None),
            Message.moderation_status.in_(["ACCEPTED", "BYPASSED"]),
        )
    )
    if not can_view_notes:
        attachment_query = attachment_query.where(Message.is_internal.is_(False))
    dialog_attachments = db.session.scalars(
        attachment_query.order_by(Message.id.desc(), Attachment.id.desc())
    ).all()
    own_dialogs = db.session.scalars(
        db.select(Dialog)
        .where(Dialog.responsible_employee_id == current_user.id)
        .order_by(Dialog.updated_at.desc())
        .limit(30)
    ).all()
    client_dialogs = db.session.scalars(
        db.select(Dialog)
        .where(Dialog.client_id == dialog.client_id)
        .order_by(Dialog.updated_at.desc())
    ).all()
    queue_roles = [
        role
        for role in current_user.roles
        if role.is_active and role.role_type == "MAIN" and role.code != "administrator"
    ]
    queue_stats = {}
    queue_dialogs = {}
    for role in queue_roles:
        queue_dialogs[role.id] = db.session.scalars(
            db.select(Dialog)
            .where(
                Dialog.assigned_role_id == role.id,
                Dialog.responsible_employee_id.is_(None),
                Dialog.status.in_([DialogStatus.OPEN, DialogStatus.WAITING_EMPLOYEE]),
            )
            .order_by(Dialog.updated_at.asc())
            .limit(50)
        ).all()
        queue_stats[role.id] = {
            "waiting": db.session.scalar(
                db.select(func.count())
                .select_from(Dialog)
                .where(
                    Dialog.assigned_role_id == role.id,
                    Dialog.responsible_employee_id.is_(None),
                    Dialog.status.in_([DialogStatus.OPEN, DialogStatus.WAITING_EMPLOYEE]),
                )
            )
            or 0,
            "active": db.session.scalar(
                db.select(func.count())
                .select_from(Dialog)
                .where(
                    Dialog.assigned_role_id == role.id,
                    Dialog.status == DialogStatus.IN_PROGRESS,
                )
            )
            or 0,
        }
    can_claim = (
        dialog.responsible_employee_id is None
        and dialog.assigned_role_id in {role.id for role in queue_roles}
        and dialog.status in {DialogStatus.OPEN, DialogStatus.WAITING_EMPLOYEE}
    )
    route_form = DialogRouteForm()
    if dialog.assigned_role is None:
        route_targets = []
    else:
        assigned_role = dialog.assigned_role
        route_targets = [
            route.target_role
            for route in assigned_role.outgoing_routes
            if route.target_role.is_active
        ]
    route_form.target_role_id.choices = [(item.id, item.name) for item in route_targets]
    return render_template(
        "dialogs/detail.html",
        dialog=dialog,
        messages=visible_messages,
        message_form=message_form,
        status_form=status_form,
        assign_form=assign_form,
        route_form=route_form,
        own_dialogs=own_dialogs,
        client_dialogs=client_dialogs,
        queue_roles=queue_roles,
        queue_stats=queue_stats,
        queue_dialogs=queue_dialogs,
        internal_notes=internal_notes,
        dialog_attachments=dialog_attachments,
        can_view_notes=can_view_notes,
        can_claim=can_claim,
        has_older_messages=has_older_messages,
    )


@dialogs_bp.route("/<int:dialog_id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("dialogs.manage")
def dialog_edit(dialog_id: int) -> ResponseReturnValue:
    dialog = db.get_or_404(Dialog, dialog_id)
    if not can_access_dialog(current_user, dialog):
        abort(403)
    form = DialogEditForm(obj=dialog)
    _dialog_edit_form(form)
    if form.validate_on_submit():
        assert form.client_id.data is not None
        assert form.subject.data is not None
        dialog_service.update_dialog(
            dialog,
            form.client_id.data,
            form.responsible_employee_id.data or None,
            form.subject.data,
            form.channel.data,
        )
        flash("Диалог изменен.", "success")
        return redirect(url_for("dialogs.dialog_detail", dialog_id=dialog.id))
    return render_template("dialogs/edit.html", form=form, dialog=dialog)


@dialogs_bp.post("/<int:dialog_id>/close")
@login_required
@permission_required("dialogs.manage")
def dialog_close(dialog_id: int) -> ResponseReturnValue:
    """Close a dialog without bypassing the configured history-retention policy."""
    dialog = db.get_or_404(Dialog, dialog_id)
    if not can_access_dialog(current_user, dialog):
        abort(403)
    if dialog.status != DialogStatus.CLOSED:
        previous_status = dialog.status
        try:
            dialog_service.change_status(dialog, DialogStatus.CLOSED)
        except ValueError as error:
            db.session.rollback()
            flash(str(error), "danger")
            return redirect(url_for("dialogs.dialog_detail", dialog_id=dialog.id))
        db.session.add(
            Message(
                dialog_id=dialog.id,
                author_type=AuthorType.SYSTEM,
                author_id=None,
                text=(
                    "Обращение закрыто: "
                    f"{previous_status.value.replace('_', ' ').lower()} → закрыто."
                ),
                is_internal=False,
            )
        )
        db.session.commit()
    flash("Обращение закрыто. История сохранена согласно сроку хранения.", "info")
    return redirect(url_for("dialogs.dialog_detail", dialog_id=dialog.id))


@dialogs_bp.post("/<int:dialog_id>/status")
@login_required
@permission_required("dialogs.change_status")
def dialog_status(dialog_id: int) -> ResponseReturnValue:
    dialog, form = db.get_or_404(Dialog, dialog_id), StatusForm()
    if not can_access_dialog(current_user, dialog):
        abort(403)
    if form.validate_on_submit():
        try:
            previous_status = dialog.status
            dialog_service.change_status(dialog, DialogStatus(form.status.data))
            if dialog.status != previous_status:
                db.session.add(
                    Message(
                        dialog_id=dialog.id,
                        author_type=AuthorType.SYSTEM,
                        author_id=None,
                        text=(
                            "Статус изменен: "
                            f"{previous_status.value.replace('_', ' ').lower()} → "
                            f"{dialog.status.value.replace('_', ' ').lower()}."
                        ),
                        is_internal=False,
                    )
                )
                db.session.commit()
            flash("Статус изменен.", "success")
        except ValueError as error:
            flash(str(error), "danger")
    return redirect(url_for("dialogs.dialog_detail", dialog_id=dialog.id))


@dialogs_bp.post("/<int:dialog_id>/route")
@login_required
def dialog_route(dialog_id: int) -> ResponseReturnValue:
    dialog = db.get_or_404(Dialog, dialog_id)
    if not can_access_dialog(current_user, dialog) or not has_permission(
        current_user, "dialogs.route_to_role"
    ):
        abort(403)
    form = DialogRouteForm()
    assigned_role = dialog.assigned_role
    if assigned_role is None:
        targets = []
    else:
        targets = [
            item.target_role for item in assigned_role.outgoing_routes if item.target_role.is_active
        ]
    form.target_role_id.choices = [(item.id, item.name) for item in targets]
    if form.validate_on_submit():
        target = db.get_or_404(Role, form.target_role_id.data)
        try:
            route_dialog_to_role(current_user, dialog, target)
            flash(f"Диалог передан в роль «{target.name}».", "success")
        except ValueError as error:
            db.session.rollback()
            flash(str(error), "danger")
    else:
        flash("Выберите допустимую роль для передачи диалога.", "danger")
    return redirect(url_for("dialogs.dialog_detail", dialog_id=dialog.id))


@dialogs_bp.post("/<int:dialog_id>/assign")
@login_required
@permission_required("dialogs.transfer")
def dialog_assign(dialog_id: int) -> ResponseReturnValue:
    dialog, form = db.get_or_404(Dialog, dialog_id), AssignForm()
    if not can_access_dialog(current_user, dialog):
        abort(403)
    _assign_form(form)
    if form.validate_on_submit():
        employee_id = form.responsible_employee_id.data or None
        employee = db.session.get(Employee, employee_id) if employee_id else None
        previous_employee_id = dialog.responsible_employee_id
        dialog_service.assign_employee(dialog, employee_id)
        if previous_employee_id != employee_id:
            db.session.add(
                Message(
                    dialog_id=dialog.id,
                    author_type=AuthorType.SYSTEM,
                    author_id=None,
                    text=(
                        f"Ответственный назначен: {employee.name}."
                        if employee is not None
                        else "Ответственный сотрудник снят."
                    ),
                    is_internal=False,
                )
            )
            db.session.commit()
        flash("Сотрудник назначен.", "success")
    return redirect(url_for("dialogs.dialog_detail", dialog_id=dialog.id))


@dialogs_bp.post("/<int:dialog_id>/claim")
@login_required
@permission_required("dialogs.view")
def dialog_claim(dialog_id: int) -> ResponseReturnValue:
    """Atomically claim an unassigned dialog from one of the employee's own role queues."""
    dialog = db.get_or_404(Dialog, dialog_id)
    if not can_access_dialog(current_user, dialog):
        abort(403)
    role_ids = [
        role.id
        for role in current_user.roles
        if role.is_active and role.role_type == "MAIN" and role.code != "administrator"
    ]
    if not role_ids:
        abort(403)
    if not dialog_service.claim_dialog(dialog.id, current_user.id, role_ids):
        flash("Обращение уже взял другой сотрудник или оно недоступно в вашей очереди.", "warning")
    else:
        flash("Обращение назначено на вас.", "success")
    return redirect(url_for("dialogs.dialog_detail", dialog_id=dialog.id))


@dialogs_bp.post("/<int:dialog_id>/messages")
@login_required
def message_create(dialog_id: int) -> ResponseReturnValue:
    dialog = db.get_or_404(Dialog, dialog_id)
    if not can_access_dialog(current_user, dialog):
        abort(403)
    form = MessageForm()
    if form.validate_on_submit():
        assert form.text.data is not None

        is_internal = form.is_internal.data
        required_permission = "dialogs.add_internal_note" if is_internal else "dialogs.reply"
        if not has_permission(current_user, "dialogs.view") or not has_permission(
            current_user, required_permission
        ):
            abort(403)
        message = Message(
            dialog_id=dialog.id,
            author_type=AuthorType.EMPLOYEE,
            author_id=current_user.id,
            text=form.text.data,
            is_internal=is_internal,
        )
        db.session.add(message)
        db.session.flush()
        saved_paths: list[Path] = []
        try:
            saved_paths = _store_message_attachments(message, form.attachments.data or [])
            db.session.commit()
        except ValueError as error:
            db.session.rollback()
            _remove_saved_attachments(saved_paths)
            form.text.errors = [*form.text.errors, str(error)]
            flash(str(error), "danger")
            return redirect(url_for("dialogs.dialog_detail", dialog_id=dialog.id))
        except Exception:
            db.session.rollback()
            _remove_saved_attachments(saved_paths)
            raise
        flash(
            "Внутренняя заметка добавлена." if is_internal else "Сообщение отправлено.", "success"
        )
    return redirect(url_for("dialogs.dialog_detail", dialog_id=dialog.id))


@messages_bp.get("/attachments/<int:attachment_id>")
@login_required
def attachment_download(attachment_id: int) -> ResponseReturnValue:
    """Serve private attachments only to users allowed to see the parent message."""
    attachment = db.get_or_404(Attachment, attachment_id)
    message = attachment.message
    if message is None or message.deleted_at is not None or not attachment.storage_key:
        abort(404)

    user = current_user._get_current_object()
    if isinstance(user, Client):
        if message.is_internal or message.dialog.client_id != user.id:
            abort(404)
    else:
        if not can_access_dialog(current_user, message.dialog):
            abort(403)
        if message.moderation_status not in {"ACCEPTED", "BYPASSED"}:
            abort(404)
        if message.is_internal and not has_permission(current_user, "dialogs.add_internal_note"):
            abort(403)

    upload_dir = (Path(current_app.instance_path) / "uploads").resolve()
    file_path = (upload_dir / attachment.storage_key).resolve()
    if upload_dir not in file_path.parents or not file_path.is_file():
        abort(404)

    is_image = attachment.content_type.startswith("image/")
    response = send_file(
        file_path,
        mimetype=attachment.content_type,
        as_attachment=not is_image,
        download_name=attachment.filename,
        conditional=True,
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, no-store"
    return response


@messages_bp.route("/<int:message_id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("dialogs.manage")
def message_edit(message_id: int) -> ResponseReturnValue:
    message = db.get_or_404(Message, message_id)
    if not can_access_dialog(current_user, message.dialog):
        abort(403)
    form = MessageForm(obj=message)
    if form.validate_on_submit():
        assert form.text.data is not None

        message_service.update_message(message, form.text.data)
        flash("Сообщение изменено.", "success")
        return redirect(url_for("dialogs.dialog_detail", dialog_id=message.dialog_id))
    return render_template("messages/edit.html", form=form, message=message)


@messages_bp.post("/<int:message_id>/delete")
@login_required
@permission_required("dialogs.manage")
def message_delete(message_id: int) -> ResponseReturnValue:
    message = db.get_or_404(Message, message_id)
    if not can_access_dialog(current_user, message.dialog):
        abort(403)
    dialog_id = message.dialog_id
    message_service.delete_message(message)
    flash("Сообщение скрыто из истории.", "info")
    return redirect(url_for("dialogs.dialog_detail", dialog_id=dialog_id))


@employees_bp.route("/<int:employee_id>/roles", methods=["GET", "POST"])
@login_required
@permission_required("employees.assign_roles")
def employee_roles_edit(employee_id: int) -> ResponseReturnValue:
    employee = db.get_or_404(Employee, employee_id)
    form = EmployeeRolesForm()
    available_roles = db.session.scalars(
        db.select(Role).where(Role.is_active).order_by(Role.name)
    ).all()
    current_roles = {role.id: role for role in employee.roles}
    editable_roles = [
        role
        for role in available_roles
        if role.id in current_roles
        or can_delegate_permissions(
            current_user,
            {permission.code for permission in role.permissions},
        )
    ]
    role_options = {role.id: role for role in editable_roles}
    role_options.update(current_roles)
    form.roles.choices = [
        (role.id, role.name) for role in sorted(role_options.values(), key=lambda item: item.name)
    ]
    if form.validate_on_submit():
        selected = (
            db.session.scalars(db.select(Role).where(Role.id.in_(form.roles.data))).all()
            if form.roles.data
            else []
        )
        try:
            assign_employee_roles(current_user, employee, selected)
            flash("Роли сотрудника обновлены.", "success")
            return redirect(url_for("employees.employee_detail", employee_id=employee.id))
        except ValueError as error:
            db.session.rollback()
            form.roles.errors = [
                *form.roles.errors,
                str(error),
            ]
    elif not form.is_submitted():
        form.roles.data = [role.id for role in employee.roles if role.is_active]
    return render_template("employees/roles.html", form=form, employee=employee)


@settings_bp.get("/roles")
@login_required
def role_list() -> ResponseReturnValue:
    all_roles = db.session.scalars(
        db.select(Role).where(Role.role_type == "MAIN").order_by(Role.is_system.desc(), Role.name)
    ).all()
    if not has_permission(current_user, "roles.view") and not any(
        can_manage_role_members(current_user, role) for role in all_roles
    ):
        abort(403)
    roles = (
        all_roles
        if has_permission(current_user, "roles.view")
        else [role for role in all_roles if can_manage_role_members(current_user, role)]
    )
    active_employees = db.session.scalars(
        db.select(Employee).where(Employee.is_active).order_by(Employee.name)
    ).all()
    member_forms = {}
    remove_forms = {}
    for role in roles:
        add_form = RoleMemberForm()
        add_form.employee_id.choices = [
            (employee.id, f"{employee.name} — {employee.email}")
            for employee in active_employees
            if role not in employee.roles
        ]
        member_forms[role.id] = add_form
        remove_forms[role.id] = {
            employee.id: RoleMemberRemoveForm(employee_id=str(employee.id))
            for employee in role.employees
        }
    first_line_forms = {role.id: RoleFirstLineForm(obj=role) for role in roles}
    global_hr = db.session.scalar(db.select(Role).where(Role.code == "global_hr"))
    return render_template(
        "settings/roles/list.html",
        roles=roles,
        member_forms=member_forms,
        remove_forms=remove_forms,
        first_line_forms=first_line_forms,
        can_configure_first_line=is_active_administrator(current_user),
        can_assign_special_roles=is_active_administrator(current_user),
        can_manage_role_members=can_manage_role_members,
        global_hr=global_hr,
    )


@settings_bp.post("/roles/<int:role_id>/first-line")
@login_required
def role_first_line_update(role_id: int) -> ResponseReturnValue:
    """Allow an administrator to select the first-line support role."""
    if not is_active_administrator(current_user):
        abort(403)

    role = db.get_or_404(Role, role_id)
    form = RoleFirstLineForm()
    if not form.validate_on_submit():
        abort(400)
    if (
        role.role_type != "MAIN"
        or role.scope_role_id is not None
        or role.code == "administrator"
        or (form.is_first_line.data and not role.is_active)
    ):
        flash("Первым уровнем может быть только активная основная роль.", "danger")
        return redirect(url_for("settings.role_list"))

    try:
        if form.is_first_line.data:
            # Serialize concurrent admin selections before clearing the previous flag.
            db.session.scalars(db.select(Role.id).with_for_update()).all()
            db.session.execute(
                update(Role).where(Role.is_first_line.is_(True)).values(is_first_line=False)
            )
        role.is_first_line = bool(form.is_first_line.data)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    flash(
        (
            f"Роль «{role.name}» назначена первым уровнем поддержки."
            if role.is_first_line
            else f"Роль «{role.name}» больше не является первым уровнем поддержки."
        ),
        "success",
    )
    return redirect(url_for("settings.role_list"))


@settings_bp.post("/roles/<int:role_id>/members/add")
@login_required
def role_member_add(role_id: int) -> ResponseReturnValue:
    role = db.get_or_404(Role, role_id)
    form = RoleMemberForm()
    form.employee_id.choices = [
        (employee.id, employee.name)
        for employee in db.session.scalars(
            db.select(Employee).where(Employee.is_active).order_by(Employee.name)
        )
    ]
    if not form.validate_on_submit():
        flash("Выберите сотрудника для добавления.", "danger")
        return redirect(url_for("settings.role_list"))
    employee = db.get_or_404(Employee, form.employee_id.data)
    try:
        manage_role_members(current_user, employee, role, add=True)
        flash(f"Сотрудник «{employee.name}» добавлен в роль «{role.name}».", "success")
    except ValueError as error:
        db.session.rollback()
        flash(str(error), "danger")
    return redirect(url_for("settings.role_list"))


@settings_bp.post("/roles/<int:role_id>/members/<int:employee_id>/remove")
@login_required
def role_member_remove(role_id: int, employee_id: int) -> ResponseReturnValue:
    role = db.get_or_404(Role, role_id)
    employee = db.get_or_404(Employee, employee_id)
    form = RoleMemberRemoveForm()
    if not form.validate_on_submit() or form.employee_id.data != str(employee.id):
        abort(400)
    try:
        manage_role_members(current_user, employee, role, add=False)
        flash(f"Сотрудник «{employee.name}» исключен из роли «{role.name}».", "success")
    except ValueError as error:
        db.session.rollback()
        flash(str(error), "danger")
    return redirect(url_for("settings.role_list"))


@settings_bp.post("/roles/<int:role_id>/special-members/<int:employee_id>")
@login_required
def role_special_member_update(role_id: int, employee_id: int) -> ResponseReturnValue:
    """Assign or remove a scoped manager/HR role without changing the employee's main role."""
    if not is_active_administrator(current_user):
        abort(403)
    special_role = db.get_or_404(Role, role_id)
    employee = db.get_or_404(Employee, employee_id)
    if (
        special_role.role_type not in {"MANAGER", "HR"}
        or special_role.scope_role_id is None
        or not employee.is_active
        or not special_role.is_active
    ):
        abort(400)
    main_role = special_role.scope_role
    if main_role is None or main_role not in employee.roles:
        flash("Сначала сотрудник должен состоять в основной роли.", "warning")
        return redirect(url_for("settings.role_list"))
    assigned = request.form.get("assigned") == "on"
    if assigned and special_role not in employee.roles:
        employee.roles.append(special_role)
        flash(f"Сотруднику «{employee.name}» назначена роль «{special_role.name}».", "success")
    elif not assigned and special_role in employee.roles:
        employee.roles.remove(special_role)
        flash(f"У сотрудника «{employee.name}» снята роль «{special_role.name}».", "success")
    db.session.commit()
    return redirect(url_for("settings.role_list"))


@settings_bp.get("/roles/<int:role_id>/routing/<string:direction>")
@login_required
def role_routing(role_id: int, direction: str) -> ResponseReturnValue:
    source_role = db.get_or_404(Role, role_id)
    if direction not in {"outgoing", "incoming"}:
        abort(404)
    if source_role.role_type != "MAIN" or source_role.code == "administrator":
        abort(404)
    if direction == "outgoing" and not has_permission(current_user, "roles.manage_routing"):
        abort(403)
    if direction == "incoming" and not (
        has_permission(current_user, "roles.view")
        or has_permission(current_user, "roles.manage_routing")
    ):
        abort(403)
    form = RoleRouteForm()
    main_roles = db.session.scalars(
        db.select(Role)
        .where(Role.role_type == "MAIN", Role.is_active, Role.code != "administrator")
        .order_by(Role.name)
    ).all()
    form.target_role_id.choices = [
        (item.id, item.name) for item in main_roles if item.id != source_role.id
    ]
    routes_for_view = (
        source_role.outgoing_routes if direction == "outgoing" else source_role.incoming_routes
    )
    return render_template(
        "settings/roles/routing.html",
        role=source_role,
        direction=direction,
        routes=routes_for_view,
        route_form=form,
    )


@settings_bp.post("/roles/<int:role_id>/routing/add")
@login_required
def role_routing_add(role_id: int) -> ResponseReturnValue:
    source_role = db.get_or_404(Role, role_id)
    form = RoleRouteForm()
    main_roles = db.session.scalars(
        db.select(Role).where(
            Role.role_type == "MAIN", Role.is_active, Role.code != "administrator"
        )
    ).all()
    form.target_role_id.choices = [
        (item.id, item.name) for item in main_roles if item.id != source_role.id
    ]
    if not form.validate_on_submit():
        flash("Проверьте параметры маршрута.", "danger")
        return redirect(url_for("settings.role_routing", role_id=role_id, direction="outgoing"))
    target = db.get_or_404(Role, form.target_role_id.data)
    try:
        save_role_route(
            current_user,
            source_role=source_role,
            target_role=target,
            is_default=form.is_default.data,
            auto_forward_after_minutes=form.auto_forward_after_minutes.data,
        )
        flash("Маршрут сохранен.", "success")
    except ValueError as error:
        db.session.rollback()
        flash(str(error), "danger")
    return redirect(url_for("settings.role_routing", role_id=role_id, direction="outgoing"))


@settings_bp.post("/roles/<int:role_id>/routing/<int:route_id>/delete")
@login_required
def role_routing_delete(role_id: int, route_id: int) -> ResponseReturnValue:
    source = db.get_or_404(Role, role_id)
    route = db.get_or_404(RoleRoute, route_id)
    if route.source_role_id != source.id:
        abort(404)
    form = RoleRouteDeleteForm()
    if form.validate_on_submit():
        try:
            delete_role_route(current_user, route)
            flash("Маршрут удален.", "success")
        except ValueError as error:
            db.session.rollback()
            flash(str(error), "danger")
    return redirect(url_for("settings.role_routing", role_id=role_id, direction="outgoing"))


@settings_bp.route("/roles/<int:role_id>/permissions", methods=["GET", "POST"])
@login_required
def role_permissions_edit(role_id: int) -> ResponseReturnValue:
    if not (
        is_active_administrator(current_user)
        or has_permission(current_user, "roles.assign_permissions")
    ):
        abort(403)
    role = db.get_or_404(Role, role_id)
    if role.is_system or role.role_type != "MAIN":
        abort(403)

    form = RolePermissionsForm()
    permissions = db.session.scalars(
        db.select(Permission).order_by(Permission.category, Permission.name)
    ).all()
    form.permissions.choices = [(item.code, item.name) for item in permissions]
    current_codes = {item.code for item in role.permissions}
    delegable_codes = {
        item.code for item in permissions if can_delegate_permissions(current_user, {item.code})
    }

    if form.validate_on_submit():
        try:
            save_role(
                current_user,
                role=role,
                code=role.code,
                name=role.name,
                description=role.description,
                permission_codes=(str(code) for code in (form.permissions.data or [])),
                is_active=role.is_active,
            )
            flash("Разрешения роли обновлены.", "success")
            return redirect(url_for("settings.role_list"))
        except ValueError as error:
            db.session.rollback()
            form.permissions.errors = [*form.permissions.errors, str(error)]
    elif not form.is_submitted():
        form.permissions.data = sorted(current_codes)

    categories = {
        "clients": "Клиенты",
        "employees": "Сотрудники",
        "roles": "Роли и доступ",
        "dialogs": "Диалоги",
        "settings": "Настройки",
    }
    grouped_permissions = []
    for category in dict.fromkeys(item.category for item in permissions):
        grouped_permissions.append(
            (
                categories.get(category, category.capitalize()),
                [item for item in permissions if item.category == category],
            )
        )

    return render_template(
        "settings/roles/permissions.html",
        role=role,
        form=form,
        permission_groups=grouped_permissions,
        current_codes=current_codes,
        delegable_codes=delegable_codes,
    )


@settings_bp.route("/roles/create", methods=["GET", "POST"])
@login_required
@permission_required("roles.create")
def role_create() -> ResponseReturnValue:
    form = RoleForm()
    permissions = db.session.scalars(
        db.select(Permission).order_by(Permission.category, Permission.name)
    ).all()
    form.permissions.choices = [(item.code, f"{item.name} ({item.code})") for item in permissions]
    delegable_codes = (
        {item.code for item in permissions}
        if is_active_administrator(current_user)
        else {
            permission.code
            for assigned_role in current_user.roles
            if assigned_role.is_active
            for permission in assigned_role.permissions
        }
    )
    permission_groups = []
    categories = {
        "clients": "Клиенты",
        "employees": "Сотрудники",
        "dialogs": "Обращения",
        "roles": "Роли и управление",
        "settings": "Настройки",
    }
    for category in dict.fromkeys(item.category for item in permissions):
        permission_groups.append(
            (
                categories.get(category, category.capitalize()),
                [item for item in permissions if item.category == category],
            )
        )
    if form.validate_on_submit():
        assert form.name.data is not None
        try:
            save_role(
                current_user,
                role=None,
                code=f"role_{uuid4().hex}",
                name=form.name.data,
                description=form.description.data or None,
                permission_codes=tuple(
                    str(code) for code in (form.permissions.data or []) if code is not None
                ),
                is_active=form.is_active.data,
            )
            flash("Роль создана.", "success")
            return redirect(url_for("settings.role_list"))
        except ValueError as error:
            db.session.rollback()
            form.permissions.errors = [
                *form.permissions.errors,
                str(error),
            ]
    return render_template(
        "settings/roles/form.html",
        form=form,
        role=None,
        permission_groups=permission_groups,
        delegable_codes=delegable_codes,
    )


@settings_bp.route("/roles/<int:role_id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("roles.edit")
def role_edit(role_id: int) -> ResponseReturnValue:
    role = db.get_or_404(Role, role_id)
    if role.is_system:
        flash("Системные роли доступны только для просмотра.", "warning")
        return redirect(url_for("settings.role_list"))
    form = RoleForm(obj=role)
    permissions = db.session.scalars(
        db.select(Permission).order_by(Permission.category, Permission.name)
    ).all()
    form.permissions.choices = [(item.code, f"{item.name} ({item.code})") for item in permissions]
    if form.validate_on_submit():
        assert form.name.data is not None
        try:
            save_role(
                current_user,
                role=role,
                code=role.code,
                name=form.name.data,
                description=form.description.data or None,
                permission_codes=tuple(
                    str(code) for code in (form.permissions.data or []) if code is not None
                ),
                is_active=form.is_active.data,
            )
            flash("Роль обновлена.", "success")
            return redirect(url_for("settings.role_list"))
        except ValueError as error:
            db.session.rollback()
            form.permissions.errors = [
                *form.permissions.errors,
                str(error),
            ]
    elif not form.is_submitted():
        form.permissions.data = [item.code for item in role.permissions]
    return render_template("settings/roles/form.html", form=form, role=role)


@settings_bp.route("/registration", methods=["GET", "POST"])
@login_required
@permission_required("settings.view")
def registration_settings() -> ResponseReturnValue:
    """Configure customer registration modes and contact channels."""
    settings = _get_registration_settings()
    form = RegistrationSettingsForm(obj=settings)

    if form.validate_on_submit():
        if not form.email_enabled.data and not form.phone_enabled.data:
            form.email_enabled.errors = [
                *form.email_enabled.errors,
                "Нужно оставить включенным хотя бы один способ связи.",
            ]
        else:
            settings.automatic_enabled = form.automatic_enabled.data
            settings.manual_enabled = form.manual_enabled.data
            settings.email_enabled = form.email_enabled.data
            settings.phone_enabled = form.phone_enabled.data
            settings.collect_request_details = form.collect_request_details.data
            db.session.commit()
            flash("Настройки регистрации сохранены.", "success")
            return redirect(url_for("settings.registration_settings"))

    return render_template("settings/registration.html", form=form, settings=settings)


def _get_general_settings() -> GeneralSettings:
    """Return the singleton global settings row, creating safe defaults."""
    settings = db.session.get(GeneralSettings, 1)
    if settings is None:
        settings = GeneralSettings(
            id=1,
            ollama_base_url=current_app.config.get("OLLAMA_BASE_URL", "http://localhost:11434"),
            ollama_model=current_app.config.get("OLLAMA_MODEL", "qwen2.5:3b"),
        )
        db.session.add(settings)
        db.session.commit()
    return settings


@settings_bp.route("", methods=["GET", "POST"])
@login_required
@permission_required("settings.view")
def settings_index() -> ResponseReturnValue:
    settings = _get_general_settings()
    form = GeneralSettingsForm()
    if request.method == "GET":
        form.closed_dialog_retention_days.data = (
            ""
            if settings.closed_dialog_retention_days is None
            else str(settings.closed_dialog_retention_days)
        )

    if form.validate_on_submit():
        value = form.closed_dialog_retention_days.data
        settings.closed_dialog_retention_days = int(value) if value else None
        db.session.commit()
        flash("Общие настройки сохранены.", "success")
        return redirect(url_for("settings.settings_index"))

    return render_template("settings/index.html", form=form, settings=settings)


@settings_bp.route("/workflow", methods=["GET", "POST"])
@login_required
def workflow_editor() -> ResponseReturnValue:
    """Manage the configured role-to-role workflow and automatic forwarding rules."""
    if not has_permission(current_user, "roles.manage_routing"):
        abort(403)

    roles = db.session.scalars(
        db.select(Role)
        .where(Role.is_active, Role.role_type == "MAIN", Role.code != "administrator")
        .order_by(Role.name)
    ).all()
    form = WorkflowRouteForm()
    role_choices = [(role.id, role.name) for role in roles]
    form.source_role_id.choices = role_choices
    form.target_role_id.choices = role_choices

    if form.validate_on_submit():
        source_role = db.get_or_404(Role, form.source_role_id.data)
        target_role = db.get_or_404(Role, form.target_role_id.data)
        try:
            save_role_route(
                current_user,
                source_role=source_role,
                target_role=target_role,
                is_default=form.is_default.data,
                auto_forward_after_minutes=form.auto_forward_after_minutes.data,
            )
            flash("Правило рабочего процесса сохранено.", "success")
            return redirect(url_for("settings.workflow_editor"))
        except ValueError as error:
            db.session.rollback()
            form.target_role_id.errors = [*form.target_role_id.errors, str(error)]

    routes = db.session.scalars(
        db.select(RoleRoute).order_by(RoleRoute.source_role_id, RoleRoute.target_role_id)
    ).all()
    return render_template(
        "settings/workflow.html",
        form=form,
        roles=roles,
        routes=routes,
    )


@settings_bp.post("/workflow/routes/<int:route_id>/delete")
@login_required
def workflow_route_delete(route_id: int) -> ResponseReturnValue:
    """Delete a workflow transition after checking routing-management permission."""
    if not has_permission(current_user, "roles.manage_routing"):
        abort(403)
    route = db.get_or_404(RoleRoute, route_id)
    try:
        delete_role_route(current_user, route)
        flash("Правило рабочего процесса удалено.", "success")
    except ValueError as error:
        db.session.rollback()
        flash(str(error), "danger")
    return redirect(url_for("settings.workflow_editor"))


@settings_bp.route("/channels", methods=["GET", "POST"])
@login_required
@permission_required("settings.view")
def channel_settings() -> ResponseReturnValue:
    """Configure the currently implemented Web intake channel."""
    settings = _get_general_settings()
    form = WebChannelSettingsForm()
    if request.method == "GET":
        form.web_channel_enabled.data = settings.web_channel_enabled

    if form.validate_on_submit():
        settings.web_channel_enabled = bool(form.web_channel_enabled.data)
        db.session.commit()
        flash("Настройки Web-канала сохранены.", "success")
        return redirect(url_for("settings.channel_settings"))

    return render_template(
        "settings/channels.html",
        form=form,
        settings=settings,
        active_settings_section="channels",
    )


@settings_bp.route("/moderation", methods=["GET", "POST"])
@login_required
@permission_required("settings.view")
def moderation_settings() -> ResponseReturnValue:
    """Edit blocked terms and examples used by the classifier."""
    if request.method == "POST" and not has_permission(current_user, "settings.edit"):
        abort(403)
    settings = _get_general_settings()
    form = ModerationSettingsForm()
    search = (request.args.get("q") or "").strip()
    kind_filter = request.args.get("kind", "")
    page = max(1, request.args.get("page", 1, type=int) or 1)
    if request.method == "GET":
        form.blocked_words_enabled.data = settings.blocked_words_enabled
        form.classifier_enabled.data = settings.classifier_enabled
        form.classifier_min_confidence.data = settings.classifier_min_confidence
        form.moderation_event_retention_days.data = (
            str(settings.moderation_event_retention_days)
            if settings.moderation_event_retention_days is not None
            else ""
        )
    if form.validate_on_submit():
        settings.blocked_words_enabled = bool(form.blocked_words_enabled.data)
        settings.classifier_enabled = bool(form.classifier_enabled.data)
        settings.classifier_min_confidence = float(
            form.classifier_min_confidence.data
            if form.classifier_min_confidence.data is not None
            else 0.75
        )
        retention_value = form.moderation_event_retention_days.data
        settings.moderation_event_retention_days = int(retention_value) if retention_value else None
        blocked_added, blocked_duplicates = add_entries(
            BLOCKED_TERM,
            form.blocked_entries.data or "",
            (form.blocked_category.data or "").strip() or None,
            form.blocked_match_type.data or "WHOLE_WORD",
        )
        examples_added, examples_duplicates = add_entries(
            INVALID_EXAMPLE,
            form.example_entries.data or "",
            (form.example_category.data or "").strip() or None,
        )
        db.session.commit()
        flash(
            f"Настройки сохранены. Добавлено: {blocked_added + examples_added}; "
            f"дубликатов пропущено: {blocked_duplicates + examples_duplicates}.",
            "success",
        )
        return redirect(url_for("settings.moderation_settings"))
    query = db.select(ModerationEntry).order_by(ModerationEntry.kind, ModerationEntry.id.desc())
    if kind_filter in {BLOCKED_TERM, INVALID_EXAMPLE}:
        query = query.where(ModerationEntry.kind == kind_filter)
    if search:
        pattern = f"%{search}%"
        query = query.where(
            or_(
                ModerationEntry.value.ilike(pattern),
                ModerationEntry.category.ilike(pattern),
            )
        )
    total_entries = db.session.scalar(db.select(func.count()).select_from(query.subquery())) or 0
    per_page = 50
    pages = max(1, (total_entries + per_page - 1) // per_page)
    page = min(page, pages)
    entries = db.session.scalars(
        query.order_by(ModerationEntry.kind, ModerationEntry.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    ).all()
    return render_template(
        "settings/moderation.html",
        form=form,
        import_form=ModerationImportForm(),
        entries=entries,
        search=search,
        kind_filter=kind_filter,
        page=page,
        pages=pages,
        total_entries=total_entries,
        blocked_word_count=db.session.scalar(
            db.select(func.count())
            .select_from(ModerationEntry)
            .where(
                ModerationEntry.kind == BLOCKED_TERM,
                ModerationEntry.is_active.is_(True),
            )
        ),
        example_count=db.session.scalar(
            db.select(func.count())
            .select_from(ModerationEntry)
            .where(
                ModerationEntry.kind == INVALID_EXAMPLE,
                ModerationEntry.is_active.is_(True),
            )
        ),
        active_settings_section="moderation",
    )


@settings_bp.post("/moderation/import")
@login_required
@permission_required("settings.edit")
def moderation_import() -> ResponseReturnValue:
    """Import moderation entries from a UTF-8 CSV or TXT file."""
    form = ModerationImportForm()
    if not form.validate_on_submit():
        flash("Выберите корректный файл для импорта.", "danger")
        return redirect(url_for("settings.moderation_settings"))
    upload = form.file.data
    if upload is None or not upload.filename:
        flash("Файл не выбран.", "danger")
        return redirect(url_for("settings.moderation_settings"))
    extension = upload.filename.rsplit(".", 1)[-1].casefold()
    if extension not in {"csv", "txt"}:
        flash("Поддерживаются только файлы CSV и TXT.", "danger")
        return redirect(url_for("settings.moderation_settings"))
    raw_content = upload.stream.read(2 * 1024 * 1024 + 1)
    if len(raw_content) > 2 * 1024 * 1024:
        flash("Размер файла не должен превышать 2 МБ.", "danger")
        return redirect(url_for("settings.moderation_settings"))
    try:
        content = raw_content.decode("utf-8-sig")
        records = parse_import_content(content, extension, form.default_kind.data or BLOCKED_TERM)
        added, duplicates = import_entries(records)
        db.session.commit()
    except (UnicodeDecodeError, ValueError, csv.Error) as error:
        db.session.rollback()
        flash(f"Импорт отменён: {error}", "danger")
        return redirect(url_for("settings.moderation_settings"))
    flash(
        f"Импорт завершён. Добавлено: {added}; пропущено дубликатов: {duplicates}.",
        "success",
    )
    return redirect(url_for("settings.moderation_settings"))


@settings_bp.get("/moderation/export")
@login_required
@permission_required("settings.view")
def moderation_export() -> ResponseReturnValue:
    """Export moderation entries as CSV or active values as TXT."""
    export_format = (request.args.get("format") or "csv").casefold()
    kind = (request.args.get("kind") or "").strip()
    if kind and kind not in {BLOCKED_TERM, INVALID_EXAMPLE}:
        abort(400)
    query = db.select(ModerationEntry).order_by(ModerationEntry.kind, ModerationEntry.id)
    if kind:
        query = query.where(ModerationEntry.kind == kind)
    entries = db.session.scalars(query).all()
    if export_format == "txt":
        if kind not in {BLOCKED_TERM, INVALID_EXAMPLE}:
            abort(400)
        content = "\n".join(entry.value for entry in entries if entry.is_active)
        if content:
            content += "\n"
        return send_file(
            io.BytesIO(content.encode("utf-8")),
            mimetype="text/plain; charset=utf-8",
            as_attachment=True,
            download_name=f"moderation_{kind.casefold()}.txt",
        )
    if export_format != "csv":
        abort(400)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["kind", "value", "category", "is_active", "match_type"])
    for entry in entries:
        writer.writerow(
            [
                entry.kind,
                entry.value,
                entry.category or "",
                str(entry.is_active).lower(),
                entry.match_type,
            ]
        )
    return send_file(
        io.BytesIO(("\ufeff" + output.getvalue()).encode("utf-8")),
        mimetype="text/csv; charset=utf-8",
        as_attachment=True,
        download_name="moderation_entries.csv",
    )


@settings_bp.post("/moderation/entries/<int:entry_id>/toggle")
@login_required
@permission_required("settings.edit")
def moderation_entry_toggle(entry_id: int) -> ResponseReturnValue:
    """Activate or deactivate one moderation entry."""
    entry = db.get_or_404(ModerationEntry, entry_id)
    entry.is_active = not entry.is_active
    db.session.commit()
    flash("Состояние записи изменено.", "success")
    return redirect(url_for("settings.moderation_settings"))


@settings_bp.post("/moderation/entries/<int:entry_id>/delete")
@login_required
@permission_required("settings.edit")
def moderation_entry_delete(entry_id: int) -> ResponseReturnValue:
    """Delete one moderation entry."""
    entry = db.get_or_404(ModerationEntry, entry_id)
    db.session.delete(entry)
    db.session.commit()
    flash("Запись удалена.", "success")
    return redirect(url_for("settings.moderation_settings"))


@settings_bp.get("/moderation/events")
@login_required
@permission_required("settings.view")
def moderation_events() -> ResponseReturnValue:
    """Show a filterable, paginated moderation decision journal."""
    page = max(1, request.args.get("page", 1, type=int) or 1)
    decision_filter = (request.args.get("decision") or "").strip()
    source_filter = (request.args.get("source") or "").strip()
    query = db.select(ModerationEvent)
    if decision_filter in {"ACCEPTED", "REJECTED", "BYPASSED"}:
        query = query.where(ModerationEvent.decision == decision_filter)
    else:
        decision_filter = ""
    if source_filter in {"blocked_words", "classifier", "none"}:
        query = query.where(ModerationEvent.source == source_filter)
    else:
        source_filter = ""
    total = db.session.scalar(db.select(func.count()).select_from(query.subquery())) or 0
    per_page = 50
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    events = db.session.scalars(
        query.order_by(ModerationEvent.created_at.desc(), ModerationEvent.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    ).all()
    client_ids = {event.client_id for event in events if event.client_id is not None}
    clients: dict[int, Client] = {}
    if client_ids:
        clients = {
            client.id: client
            for client in db.session.scalars(
                db.select(Client).where(Client.id.in_(client_ids))
            ).all()
        }
    return render_template(
        "settings/moderation_events.html",
        events=events,
        clients=clients,
        review_forms={event.id: ModerationReviewForm() for event in events},
        decision_filter=decision_filter,
        source_filter=source_filter,
        page=page,
        pages=pages,
        total=total,
        active_settings_section="moderation",
    )


@settings_bp.post("/moderation/events/<int:event_id>/review")
@login_required
@permission_required("settings.edit")
def moderation_event_review(event_id: int) -> ResponseReturnValue:
    """Save the staff review outcome for one moderation event."""
    event = db.get_or_404(ModerationEvent, event_id)
    if event.decision != "REJECTED":
        abort(400, description="Разбирать можно только отклонённые сообщения.")
    form = ModerationReviewForm()
    if form.validate_on_submit():
        event.review_status = form.review_status.data or "REVIEWED"
        event.review_note = (form.review_note.data or "").strip() or None
        event.reviewed_by_employee_id = current_user.id
        event.reviewed_at = datetime.now(UTC)
        db.session.commit()
        flash("Результат разбора сохранён.", "success")
    else:
        flash("Не удалось сохранить результат разбора.", "danger")
    return redirect(url_for("settings.moderation_events"))


@settings_bp.route("/ai", methods=["GET", "POST"])
@login_required
@permission_required("settings.view")
def ai_settings() -> ResponseReturnValue:
    """Edit Ollama configuration and prompts, or test the API connection."""
    if request.method == "POST" and not has_permission(current_user, "settings.edit"):
        abort(403)
    settings = _get_general_settings()
    form = OllamaSettingsForm()
    if request.method == "GET":
        form.ollama_enabled.data = settings.ollama_enabled
        form.ollama_base_url.data = settings.ollama_base_url
        form.ollama_model.data = settings.ollama_model
        form.ollama_system_prompt.data = settings.ollama_system_prompt
        form.ollama_classification_prompt.data = settings.ollama_classification_prompt
        form.ai_assistant_enabled.data = settings.ai_assistant_enabled
        form.ai_assistant_context.data = settings.ai_assistant_context
        form.ai_assistant_prompt.data = settings.ai_assistant_prompt
    if form.validate_on_submit():
        if form.test_connection.data:
            try:
                client = OllamaClient(
                    form.ollama_base_url.data or "",
                    form.ollama_model.data or "",
                )
                models = client.list_models()
                if form.ollama_model.data not in models:
                    flash(
                        "Ollama доступен, но выбранная модель не найдена. Выполните ollama pull.",
                        "warning",
                    )
                else:
                    flash("Подключение к Ollama и выбранная модель доступны.", "success")
            except (OllamaError, ValueError) as error:
                flash(f"Не удалось подключиться к Ollama: {error}", "danger")
        else:
            if form.ai_assistant_enabled.data and not form.ollama_enabled.data:
                flash(
                    "Для работы AI-помощника необходимо включить использование Ollama.",
                    "danger",
                )
                return render_template(
                    "settings/ai.html",
                    form=form,
                    active_settings_section="ai",
                ), 400
            settings.ollama_enabled = bool(form.ollama_enabled.data)
            settings.ollama_base_url = (form.ollama_base_url.data or "").strip().rstrip("/")
            settings.ollama_model = (form.ollama_model.data or "").strip()
            settings.ollama_system_prompt = form.ollama_system_prompt.data or ""
            settings.ollama_classification_prompt = form.ollama_classification_prompt.data or ""
            settings.ai_assistant_enabled = bool(form.ai_assistant_enabled.data)
            settings.ai_assistant_context = form.ai_assistant_context.data or ""
            settings.ai_assistant_prompt = form.ai_assistant_prompt.data or ""
            db.session.commit()
            flash("Настройки Ollama и AI-помощника сохранены.", "success")
            return redirect(url_for("settings.ai_settings"))
    return render_template(
        "settings/ai.html",
        form=form,
        active_settings_section="ai",
    )


@settings_bp.get("/<string:section>")
@login_required
@permission_required("settings.view")
def settings_stub(section: str) -> ResponseReturnValue:
    labels = {
        "roles": "Роли и права",
        "workflow": "Workflow",
        "channels": "Каналы",
        "integrations": "Интеграции",
        "moderation": "Модерация",
        "ai": "AI",
        "notifications": "Уведомления",
        "company": "Интеграция с корпоративной системой",
    }
    return render_template(
        "settings/stub.html", title=labels.get(section, "Настройки"), section=section
    )
