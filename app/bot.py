import asyncio
import importlib
import importlib.util
import logging
import signal
from contextlib import suppress

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.methods import GetUpdates
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    InaccessibleMessage,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from app.bot_health import readiness_file
from app.config import get_settings
from app.database import create_pool
from app.keyboards import (
    RESTART_BUTTON_TEXT,
    question_keyboard,
    remove_restart_keyboard,
    restart_keyboard,
)
from app.models import AnswerOption, Question
from app.quiz_access import MEMBERSHIP_UNAVAILABLE, AccessPolicyChanged
from app.quiz_publication import confirm_channel_publication
from app.quiz_run import QuizClosed, run_automatic_draws
from app.repository import QuizRepository, apply_schema
from app.security import escape_html_text
from app.telegram_access import denial_reason, record_bot_membership

router = Router(name="quiz")
router.message.filter(F.chat.type == ChatType.PRIVATE)
router.my_chat_member.register(record_bot_membership)
router.channel_post.register(confirm_channel_publication)
logger = logging.getLogger(__name__)

BOT_COMMANDS = [BotCommand(command="start", description="Перезапуск")]


@router.message(CommandStart())
async def start_quiz(message: Message, repo: QuizRepository) -> None:
    if message.from_user is None:
        return

    await clear_chat_on_restart(message, repo)

    policy = await repo.access_policy(message.from_user.id)
    denied = await denial_reason(message.bot, repo, message.from_user.id, policy)
    if denied:
        await send_access_notice(message, repo, message.from_user.id, denied)
        return
    await repo.sync_allowed_user_profile(message.from_user)

    try:
        attempt = await repo.get_or_create_active_attempt(message.from_user, verified_policy=policy)
    except AccessPolicyChanged:
        await send_access_notice(message, repo, message.from_user.id, MEMBERSHIP_UNAVAILABLE)
        return
    except QuizClosed as exc:
        await send_access_notice(message, repo, message.from_user.id, str(exc))
        return
    if attempt is None:
        sent = await message.answer(
            "Вы уже завершили этот квиз.",
            reply_markup=restart_keyboard(),
            protect_content=True,
        )
        await remember_bot_message(repo, sent, message.from_user.id)
        return

    if policy.welcome_message:
        sent = await message.answer(escape_html_text(policy.welcome_message), protect_content=True)
        await remember_bot_message(repo, sent, message.from_user.id)

    await hide_restart_keyboard_for_active_quiz(message, repo, message.from_user.id)

    await send_next_question(
        message,
        repo,
        attempt.id,
        user_id=message.from_user.id,
    )


async def send_access_notice(
    message: Message, repo: QuizRepository, user_id: int, text: str
) -> None:
    sent = await message.answer(
        escape_html_text(text),
        reply_markup=restart_keyboard(),
        protect_content=True,
    )
    await remember_bot_message(repo, sent, user_id)


async def clear_chat_on_restart(message: Message, repo: QuizRepository) -> None:
    if message.from_user is None:
        return

    message_ids = await repo.list_bot_messages(
        chat_id=message.chat.id,
        user_id=message.from_user.id,
    )
    for message_id in message_ids:
        with suppress(TelegramBadRequest, TelegramForbiddenError):
            await message.bot.delete_message(chat_id=message.chat.id, message_id=message_id)

    await repo.clear_bot_messages(chat_id=message.chat.id, user_id=message.from_user.id)


async def remember_bot_message(repo: QuizRepository, message: Message, user_id: int) -> None:
    await repo.remember_bot_message(
        chat_id=message.chat.id,
        message_id=message.message_id,
        user_id=user_id,
    )


@router.message(Command("help"))
async def help_command(message: Message, repo: QuizRepository) -> None:
    sent = await message.answer(
        "Команды:\n/start — начать или продолжить опрос\n/help — показать подсказку",
        reply_markup=await restart_keyboard_if_idle(message, repo),
        protect_content=True,
    )
    if message.from_user is not None:
        await remember_bot_message(repo, sent, message.from_user.id)


@router.callback_query(F.data.startswith("answer:v2:"))
async def process_answer(callback: CallbackQuery, repo: QuizRepository) -> None:
    if (
        callback.message is None
        or isinstance(callback.message, InaccessibleMessage)
        or callback.message.chat.type != ChatType.PRIVATE
        or callback.data is None
    ):
        await callback.answer("Некорректный запрос", show_alert=True)
        return

    try:
        _, _, attempt_id_raw, option_id_raw = callback.data.split(":", maxsplit=3)
        attempt_id = int(attempt_id_raw)
        option_id = int(option_id_raw)
        if not (0 < attempt_id < 2**63 and 0 < option_id < 2**63):
            raise ValueError
    except ValueError:
        await callback.answer("Некорректный ответ", show_alert=True)
        return

    policy = await repo.access_policy(callback.from_user.id)
    denied = await denial_reason(callback.bot, repo, callback.from_user.id, policy)
    if denied:
        await callback.answer()
        await send_access_notice(callback.message, repo, callback.from_user.id, denied)
        return
    await repo.sync_allowed_user_profile(callback.from_user)

    try:
        saved = await repo.save_answer(
            attempt_id=attempt_id,
            user=callback.from_user,
            option_id=option_id,
            verified_policy=policy,
        )
    except AccessPolicyChanged:
        await callback.answer()
        await send_access_notice(
            callback.message, repo, callback.from_user.id, MEMBERSHIP_UNAVAILABLE
        )
        return
    except QuizClosed as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    if saved is None:
        await callback.answer("Ответ уже сохранён или вопрос устарел", show_alert=True)
        return

    await callback.answer("Ответ сохранён")
    await remove_answered_question(callback.message, repo)

    if saved.completed:
        sent = await callback.message.answer(
            escape_html_text(
                await repo.completion_message(attempt_id=attempt_id, user_id=callback.from_user.id)
            ),
            reply_markup=restart_keyboard(),
            protect_content=True,
        )
        await remember_bot_message(repo, sent, callback.from_user.id)
        return

    await send_next_question(callback.message, repo, attempt_id, user_id=callback.from_user.id)


@router.callback_query(F.data.startswith("answer:"))
async def expired_answer(callback: CallbackQuery) -> None:
    await callback.answer("Кнопка устарела. Нажмите /start, чтобы продолжить.", show_alert=True)


async def remove_answered_question(message: Message, repo: QuizRepository) -> None:
    try:
        await message.delete()
        await repo.forget_bot_message(chat_id=message.chat.id, message_id=message.message_id)
    except TelegramBadRequest:
        with suppress(TelegramBadRequest):
            await message.edit_reply_markup(reply_markup=None)


@router.message(F.text == RESTART_BUTTON_TEXT)
async def restart_button(message: Message, repo: QuizRepository) -> None:
    await start_quiz(message, repo)


@router.message(F.chat.type == "private", F.forward_origin.type == "channel")
async def forwarded_channel_post(message: Message, repo: QuizRepository) -> None:
    await confirm_channel_publication(message, repo)


@router.message()
async def fallback(message: Message, repo: QuizRepository) -> None:
    sent = await message.answer(
        "Нажмите /start, чтобы начать или продолжить опрос.",
        reply_markup=await restart_keyboard_if_idle(message, repo),
        protect_content=True,
    )
    if message.from_user is not None:
        await remember_bot_message(repo, sent, message.from_user.id)


async def restart_keyboard_if_idle(
    message: Message,
    repo: QuizRepository,
) -> ReplyKeyboardMarkup | ReplyKeyboardRemove:
    if message.from_user is None:
        return restart_keyboard()

    if await repo.is_user_voting(message.from_user.id):
        return remove_restart_keyboard()

    return restart_keyboard()


async def send_next_question(
    message: Message,
    repo: QuizRepository,
    attempt_id: int,
    intro_text: str | None = None,
    user_id: int | None = None,
) -> None:
    question = await repo.get_next_question(attempt_id)
    if question is None:
        sent = await message.answer(
            escape_html_text(await repo.completion_message(attempt_id=attempt_id, user_id=user_id)),
            reply_markup=restart_keyboard(),
            protect_content=True,
        )
        if user_id is not None:
            await remember_bot_message(repo, sent, user_id)
        return

    options = await repo.get_options(question.id)
    if not options:
        logger.warning("Question %s has no answer options", question.id)
        sent = await message.answer(
            "Вопрос временно недоступен. Обратитесь к администратору.",
            reply_markup=remove_restart_keyboard(),
            protect_content=True,
        )
        if user_id is not None:
            await remember_bot_message(repo, sent, user_id)
        return

    await _send_question(
        message, question, options, repo, user_id, attempt_id, intro_text=intro_text
    )


async def hide_restart_keyboard_for_active_quiz(
    message: Message,
    repo: QuizRepository,
    user_id: int,
) -> None:
    with suppress(TelegramBadRequest, TelegramForbiddenError):
        sent = await message.answer(
            "\u2063",
            reply_markup=remove_restart_keyboard(),
            protect_content=True,
        )
        try:
            await sent.delete()
        except (TelegramBadRequest, TelegramForbiddenError):
            await remember_bot_message(repo, sent, user_id)


async def _send_question(
    message: Message,
    question: Question,
    options: list[AnswerOption],
    repo: QuizRepository,
    user_id: int | None,
    attempt_id: int,
    intro_text: str | None = None,
) -> None:
    if question.display_number is None:
        text = escape_html_text(question.text)
    else:
        text = f"Вопрос {question.display_number}:\n{escape_html_text(question.text)}"

    if intro_text:
        text = f"{escape_html_text(intro_text)}\n\n{text}"

    keyboard = question_keyboard(options, attempt_id)
    media = question.photo_file_id or question.photo_url
    if question.media_data is not None:
        media = BufferedInputFile(question.media_data, filename=f"question.{question.media_format}")

    if media:
        try:
            attachment_options = {
                "caption": text,
                "reply_markup": keyboard,
                "protect_content": True,
            }
            if question.media_format == "mp4":
                sent = await message.answer_video(
                    video=media, supports_streaming=True, **attachment_options
                )
            else:
                sent = await message.answer_photo(photo=media, **attachment_options)
        except TelegramBadRequest:
            logger.warning("Telegram rejected media for question %s", question.id)
        else:
            if user_id is not None:
                await remember_bot_message(repo, sent, user_id)
            return

    sent = await message.answer(text, reply_markup=keyboard, protect_content=True)
    if user_id is not None:
        await remember_bot_message(repo, sent, user_id)


async def record_poll(make_request, bot, method):
    response = await make_request(bot, method)
    if isinstance(method, GetUpdates) and (path := readiness_file()) is not None:
        path.touch()
    return response


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if (path := readiness_file()) is not None:
        path.unlink(missing_ok=True)
    settings = get_settings()
    pool = await create_pool()
    await apply_schema(pool)

    bot = Bot(
        token=settings.bot_token.get_secret_value(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    bot.session.middleware(record_poll)
    dispatcher = Dispatcher(repo=QuizRepository(pool))
    dispatcher.include_router(router)
    await bot.set_my_commands(BOT_COMMANDS)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)

    polling_task = asyncio.create_task(
        dispatcher.start_polling(
            bot, allowed_updates=dispatcher.resolve_used_update_types(), tasks_concurrency_limit=64
        )
    )
    stop_task = asyncio.create_task(stop_event.wait())
    draw_task = asyncio.create_task(run_automatic_draws(pool, bot))
    tasks = {polling_task, stop_task, draw_task}
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await bot.session.close()
        await pool.close()


if __name__ == "__main__":
    if importlib.util.find_spec("uvloop") is not None:
        importlib.import_module("uvloop").install()
    asyncio.run(main())
