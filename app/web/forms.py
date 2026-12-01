import json
import re
from base64 import b64decode
from datetime import datetime
from urllib.parse import urlsplit

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile

from app.quiz_announcement import MAX_ANNOUNCEMENT_UNITS, format_announcement, validate_announcement
from app.web.question_media import (
    MAX_IMPORT_QUESTIONS,
    MAX_MEDIA_BYTES,
    MAX_QUESTION_IMPORT_BYTES,
    read_media,
)

MAX_OPTIONS = 10


class LoginForm(forms.Form):
    username = forms.CharField(
        label="Логин",
        max_length=150,
        widget=forms.TextInput(attrs={"autocomplete": "username", "autofocus": True}),
    )
    password = forms.CharField(
        label="Пароль",
        max_length=256,
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
    )
    code = forms.RegexField(
        r"\A[0-9]{6}\Z",
        label="Код из приложения",
        min_length=6,
        max_length=6,
        widget=forms.TextInput(attrs={"autocomplete": "one-time-code", "inputmode": "numeric"}),
    )


class QuestionForm(forms.Form):
    version = forms.RegexField(r"\A[0-9]{1,10}\Z", required=False, widget=forms.HiddenInput)
    sort_order = forms.IntegerField(label="Порядок", min_value=1, max_value=100_000)
    text = forms.CharField(
        label="Текст вопроса", max_length=1000, widget=forms.Textarea(attrs={"rows": 3})
    )
    photo_url = forms.CharField(label="HTTPS-ссылка на фото", required=False, max_length=1000)
    photo_file_id = forms.RegexField(
        r"\A[A-Za-z0-9_-]+\Z", label="Telegram file ID", max_length=256, required=False
    )
    is_active = forms.BooleanField(label="Показывать в квизе", required=False, initial=True)

    def clean_photo_url(self):
        value = self.cleaned_data["photo_url"]
        if not value:
            return ""
        try:
            url = urlsplit(value)
            allowed = (
                url.scheme == "https"
                and url.hostname in settings.WEB_PHOTO_HOSTS
                and url.netloc.lower() == url.hostname
                and not url.fragment
                and not any(char.isspace() or char == "\\" for char in value)
            )
        except ValueError:
            allowed = False
        if not allowed:
            raise ValidationError(
                "Укажите HTTPS-ссылку на разрешённый хост или используйте Telegram file ID."
            )
        return value

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("photo_url") and cleaned.get("photo_file_id"):
            raise ValidationError("Выберите один источник изображения.")
        return cleaned


class QuestionEditorForm(QuestionForm):
    media = forms.FileField(
        label="Загрузить фото или видео",
        required=False,
        max_length=255,
        help_text="JPEG, PNG или видео MP4 до 10 МиБ. Для загрузки файла оставьте ссылку и Telegram file ID пустыми.",
        widget=forms.FileInput(attrs={"accept": "image/jpeg,image/png,video/mp4"}),
    )
    remove_media = forms.BooleanField(label="Удалить загруженный файл", required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.initial.get("media_format"):
            self.fields.pop("remove_media")

    def clean_media(self):
        upload = self.cleaned_data["media"]
        if upload is None:
            return None
        try:
            return read_media(upload)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("media") and (
            cleaned.get("photo_url") or cleaned.get("photo_file_id") or cleaned.get("remove_media")
        ):
            self.add_error("media", "Выберите одно действие с вложением.")
        return cleaned


class OptionForm(forms.Form):
    text = forms.CharField(label="Вариант ответа", max_length=120)
    is_correct = forms.BooleanField(label="Верный", required=False)


class OptionsFormSet(forms.BaseFormSet):
    def clean(self):
        if any(self.errors):
            return
        options = [
            form.cleaned_data
            for form in self.forms
            if form.cleaned_data and not form.cleaned_data.get("DELETE")
        ]
        if not 2 <= len(options) <= MAX_OPTIONS:
            raise ValidationError("Добавьте от 2 до 10 вариантов ответа.")
        if not any(option["is_correct"] for option in options):
            raise ValidationError("Отметьте хотя бы один правильный ответ.")


OptionSet = forms.formset_factory(
    OptionForm,
    formset=OptionsFormSet,
    extra=0,
    max_num=MAX_OPTIONS,
    validate_max=True,
    absolute_max=MAX_OPTIONS,
    can_delete=True,
)


class AccessLookupForm(forms.Form):
    user_id = forms.IntegerField(
        label="Telegram ID",
        required=False,
        min_value=1,
        max_value=2**63 - 1,
        widget=forms.TextInput(attrs={"inputmode": "numeric"}),
    )


class AccessForm(forms.Form):
    user_id = forms.IntegerField(
        label="Telegram ID",
        min_value=1,
        max_value=2**52 - 1,
        widget=forms.TextInput(attrs={"inputmode": "numeric"}),
    )
    username = forms.RegexField(
        r"\A@?[A-Za-z0-9_]{1,32}\Z", label="Имя пользователя", max_length=33, required=False
    )
    first_name = forms.CharField(label="Имя", max_length=64, required=False)
    last_name = forms.CharField(label="Фамилия", max_length=64, required=False)
    note = forms.CharField(label="Заметка", max_length=200, required=False)

    def clean_username(self):
        return self.cleaned_data["username"].removeprefix("@")


class ScheduleDateTimeInput(forms.DateTimeInput):
    input_type = "datetime-local"
    supports_microseconds = True

    def format_value(self, value):
        if isinstance(value, datetime):
            return value.isoformat(timespec="milliseconds")
        return super().format_value(value)


class QuizScheduleForm(forms.Form):
    active = forms.BooleanField(label="Квиз активен", required=False)
    starts_at = forms.DateTimeField(
        label="Начало",
        required=False,
        widget=ScheduleDateTimeInput(attrs={"step": "0.001"}),
    )
    ends_at = forms.DateTimeField(
        label="Окончание",
        required=False,
        widget=ScheduleDateTimeInput(attrs={"step": "0.001"}),
    )
    automatic_draw = forms.BooleanField(label="Автоматически выбрать победителей", required=False)
    min_correct_percent = forms.IntegerField(
        label="Минимум правильных ответов, %", min_value=0, max_value=100
    )
    winner_count = forms.IntegerField(label="Количество победителей", min_value=1, max_value=100)
    announcement_template = forms.CharField(
        label="Шаблон сообщения",
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 5}),
        help_text="Вставьте {winners} для списка победителей. Также доступны {count}, {threshold} и {eligible_count}.",
    )

    completion_message = forms.CharField(
        label="Сообщение участнику после прохождения",
        required=False,
        max_length=1000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    show_participant_statistics = forms.BooleanField(
        label="Показывать участнику его результат",
        help_text="После последнего ответа бот сообщит количество правильных и неправильных ответов участника.",
        required=False,
    )

    publication_chat_id = forms.ChoiceField(
        label="Канал для публикации итогов",
        required=False,
        help_text="Доступны каналы, где у бота есть право публиковать сообщения.",
    )

    def __init__(self, *args, channels=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["publication_chat_id"].choices = [
            ("", "Оставить итог в панели"),
            *(
                (
                    str(chat_id),
                    f"{title} ({chat_id})"
                    if can_post
                    else f"{title} ({chat_id}) — ожидает права публикации",
                )
                for chat_id, title, can_post in channels
            ),
        ]

    def clean_completion_message(self):
        return (
            self.cleaned_data["completion_message"]
            or "Вы ответили на все вопросы. Спасибо за участие!"
        )

    def clean_announcement_template(self):
        template = self.cleaned_data["announcement_template"]
        try:
            validate_announcement(template)
        except ValueError as exc:
            raise forms.ValidationError(
                "Проверьте шаблон. Используйте {winners} и только перечисленные поля."
            ) from exc
        return template

    def clean(self):
        data = super().clean()
        # datetime-local inputs round-trip milliseconds. Preserve any finer stored precision.
        for field in ("starts_at", "ends_at"):
            original = self.initial.get(field)
            if original and data.get(field) == original.replace(
                microsecond=original.microsecond // 1000 * 1000
            ):
                data[field] = original
        starts, ends = data.get("starts_at"), data.get("ends_at")
        if (starts is None) != (ends is None):
            raise forms.ValidationError("Укажите и начало, и окончание квиза.")
        if starts and ends and starts >= ends:
            raise forms.ValidationError("Окончание должно быть позже начала.")
        if data.get("automatic_draw") and ends is None:
            raise forms.ValidationError(
                "Для автоматического розыгрыша укажите время начала и окончания."
            )
        template = data.get("announcement_template")
        count = data.get("winner_count")
        if template and count:
            sample = format_announcement(template, [{"username": "x" * 32}] * count, 100, 2**63 - 1)
            if len(sample.encode("utf-16-le")) // 2 > MAX_ANNOUNCEMENT_UNITS:
                self.add_error(
                    "announcement_template", "Сократите шаблон для выбранного числа победителей."
                )
        return data


class TelegramAccessForm(forms.Form):
    chat_id = forms.ChoiceField(label="Канал или группа для проверки", required=False)
    denied_message = forms.CharField(
        label="Сообщение при отказе",
        required=False,
        max_length=1000,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Если оставить пустым, бот отправит стандартное сообщение. Используйте обычный текст.",
    )
    welcome_message = forms.CharField(
        label="Приветствие после /start",
        required=False,
        max_length=1000,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Отправляется перед вопросом. Если оставить пустым, квиз начнётся как раньше.",
    )

    def __init__(self, *args, chats, selected, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["chat_id"].choices = [
            ("", "Без проверки по Telegram"),
            *(
                (
                    str(chat_id),
                    f"{title} ({chat_id})"
                    if status == "administrator"
                    else f"{title} ({chat_id}) — проверка недоступна",
                )
                for chat_id, title, _, status in chats
                if status == "administrator" or chat_id == selected
            ),
        ]


class PublicationResultForm(forms.Form):
    drawn_at = forms.DateTimeField(widget=forms.HiddenInput)


class PublicationChannelForm(PublicationResultForm):
    channel = forms.ChoiceField(label="Канал для публикации")

    def __init__(self, *args, channels, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["channel"].choices = [(chat_id, title) for chat_id, title, _ in channels]


class ConfirmationForm(forms.Form):
    token = forms.CharField(max_length=350, widget=forms.HiddenInput)
    confirmation = forms.CharField(label="Подтверждение", strip=False, max_length=30)

    def __init__(self, *args, phrase, **kwargs):
        super().__init__(*args, **kwargs)
        self.phrase = phrase

    def clean_confirmation(self):
        if self.cleaned_data["confirmation"] != self.phrase:
            raise ValidationError("Введите указанную фразу точно.")
        return self.phrase


class ImportForm(forms.Form):
    document = forms.FileField(
        label="Файл с вопросами",
        max_length=150,
        widget=forms.ClearableFileInput(attrs={"accept": ".json,application/json"}),
    )

    def clean_document(self):
        document = self.cleaned_data["document"]
        if document.size > MAX_QUESTION_IMPORT_BYTES:
            raise ValidationError("Размер JSON-файла не должен превышать 16 МиБ.")
        try:
            raw = json.loads(document.read().decode("utf-8-sig"), object_pairs_hook=unique_keys)
        except (ValueError, RecursionError):
            raise ValidationError("Загрузите корректный JSON в кодировке UTF-8.") from None
        if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_IMPORT_QUESTIONS:
            raise ValidationError("В файле должно быть от 1 до 100 вопросов.")
        questions = []
        orders = set()
        media_bytes = 0
        for number, item in enumerate(raw, start=1):
            try:
                question, options = parse_question(item)
                if question["sort_order"] in orders:
                    raise ValueError
                orders.add(question["sort_order"])
            except (ValueError, TypeError):
                raise ValidationError(
                    f"Проверьте поля, порядковый номер и варианты ответа у вопроса {number}."
                ) from None
            if question.get("media"):
                media_bytes += len(question["media"][1])
                if media_bytes > MAX_QUESTION_IMPORT_BYTES:
                    raise ValidationError(
                        "Вложения слишком велики. Разделите вопросы на несколько JSON-файлов."
                    )
            questions.append((question, options))
        return questions


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def parse_question(item):
    allowed = {"sort_order", "text", "photo_url", "photo_file_id", "is_active", "options", "media"}
    if (
        not isinstance(item, dict)
        or item.keys() - allowed
        or type(item.get("sort_order")) is not int
        or not isinstance(item.get("text"), str)
        or type(item.get("is_active", True)) is not bool
        or any(
            item.get(field) is not None and not isinstance(item[field], str)
            for field in ("photo_url", "photo_file_id")
        )
    ):
        raise ValueError
    form = QuestionForm({**item, "is_active": item.get("is_active", True)})
    options = item.get("options")
    if not form.is_valid() or not isinstance(options, list) or not 2 <= len(options) <= MAX_OPTIONS:
        raise ValueError
    cleaned_options = {}
    for index, option in enumerate(options, start=1):
        if (
            not isinstance(option, dict)
            or option.keys() - {"text", "is_correct", "sort_order"}
            or not isinstance(option.get("text"), str)
            or type(option.get("is_correct")) is not bool
        ):
            raise ValueError
        order = option.get("sort_order", index)
        option_form = OptionForm(option)
        if type(order) is not int or not 0 <= order <= 100_000 or order in cleaned_options:
            raise ValueError
        if not option_form.is_valid():
            raise ValueError
        cleaned_options[order] = option_form.cleaned_data
    if not any(option["is_correct"] for option in cleaned_options.values()):
        raise ValueError
    question = form.cleaned_data
    if "media" in item:
        question["media"] = parse_question_media(item["media"])
        if question["media"] and (question["photo_url"] or question["photo_file_id"]):
            raise ValueError
    return question, [cleaned_options[key] for key in sorted(cleaned_options)]


def parse_question_media(media):
    if media is None:
        return None
    if (
        not isinstance(media, dict)
        or set(media) != {"format", "base64"}
        or media["format"] not in ("jpeg", "png", "mp4")
        or not isinstance(media["base64"], str)
        or len(media["base64"]) > 4 * ((MAX_MEDIA_BYTES + 2) // 3)
    ):
        raise ValueError
    content = b64decode(media["base64"], validate=True)
    media_format, content = read_media(SimpleUploadedFile("attachment", content))
    if media_format != media["format"]:
        raise ValueError
    return media_format, content


def parse_page(value):
    return int(value) if re.fullmatch(r"[1-9][0-9]{0,2}", value) else 1
