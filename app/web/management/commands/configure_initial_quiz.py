from django.core.management.base import BaseCommand, CommandError

from app.web import quiz
from app.web.forms import QuizScheduleForm, TelegramAccessForm


class Command(BaseCommand):
    help = "Apply the explicitly selected quiz options using the same checks as the web panel."

    def add_arguments(self, parser):
        parser.add_argument("--starts-at")
        parser.add_argument("--ends-at")
        parser.add_argument("--threshold", type=int, default=100)
        parser.add_argument("--winners", type=int, default=1)
        parser.add_argument("--membership-chat", type=int)
        parser.add_argument("--publication-channel", type=int)

    def handle(self, **options):
        schedule_requested = options["starts_at"] or options["ends_at"]
        publication = options["publication_channel"]
        membership = options["membership_chat"]
        try:
            with quiz.cursor(lock_quiz=True) as db:
                if schedule_requested or publication is not None:
                    current, _, _ = quiz.quiz_schedule()
                    fields = {key: current[key] for key in quiz.SCHEDULE_FIELDS}
                    if schedule_requested:
                        fields.update(
                            starts_at=options["starts_at"],
                            ends_at=options["ends_at"],
                            automatic_draw=True,
                            min_correct_percent=options["threshold"],
                            winner_count=options["winners"],
                        )
                    if publication is not None:
                        fields["publication_chat_id"] = str(publication)
                    elif current["publication_chat_id"] is not None:
                        fields["publication_chat_id"] = str(current["publication_chat_id"])
                    form = QuizScheduleForm(
                        fields, channels=quiz.publication_channels(current["publication_chat_id"])
                    )
                    if not form.is_valid():
                        raise CommandError(
                            "Проверьте расписание, критерии и право бота публиковать в канале."
                        )
                    ends_at = form.cleaned_data["ends_at"]
                    saved = all(
                        str(current[key] or "") == value
                        if key == "publication_chat_id"
                        else current[key] == value
                        for key, value in form.cleaned_data.items()
                    )
                    if not saved and not quiz.save_quiz_schedule(
                        form.cleaned_data, expected_revision=current["revision"]
                    ):
                        raise CommandError("Текущий раунд уже начался или права бота изменились.")
                if membership is not None:
                    settings, chats = quiz.telegram_access_settings()
                    form = TelegramAccessForm(
                        {**settings, "chat_id": str(membership)},
                        chats=chats,
                        selected=settings["chat_id"],
                    )
                    if not form.is_valid() or not quiz.save_telegram_access(form.cleaned_data):
                        raise CommandError(
                            "Бот должен быть администратором выбранного канала или группы."
                        )
                if schedule_requested:
                    db.execute(
                        "SELECT %s::timestamptz > clock_timestamp()",
                        (ends_at,),
                    )
                    if not db.fetchone()[0]:
                        raise CommandError(
                            "Период квиза истёк. Укажите новые даты через --starts-at и --ends-at."
                        )
                    quiz.finish_initial_schedule()
        except quiz.QuizBusy as exc:
            raise CommandError("Квиз занят. Повторите запуск установки позже.") from exc
        self.stdout.write("Выбранные настройки квиза применены.")
