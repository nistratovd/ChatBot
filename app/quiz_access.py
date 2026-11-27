from dataclasses import dataclass

DEFAULT_DENIED_MESSAGE = "Опрос доступен только участникам закрытого тестирования."
DEFAULT_MEMBERSHIP_MESSAGE = (
    "Для участия в квизе вступите в нужный канал или группу и снова нажмите /start."
)
MEMBERSHIP_UNAVAILABLE = (
    "Не удалось проверить доступ к квизу. Попробуйте позже или обратитесь к организатору."
)


class AccessPolicyChanged(Exception):
    pass


@dataclass(frozen=True, slots=True)
class AccessPolicy:
    allowed_by_list: bool
    chat_id: int | None
    bot_is_admin: bool
    denied_message: str
    welcome_message: str
