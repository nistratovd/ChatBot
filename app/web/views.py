import csv
import time
from pathlib import Path

import django_otp
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate
from django.contrib.auth import login as start_session
from django.contrib.auth import logout as end_session
from django.db import DatabaseError, IntegrityError
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django_otp.plugins.otp_totp.models import TOTPDevice

from app.security import sanitize_csv_cell
from app.web import quiz
from app.web.forms import (
    MAX_OPTIONS,
    AccessForm,
    ConfirmationForm,
    ImportForm,
    LoginForm,
    OptionSet,
    QuestionForm,
    QuizScheduleForm,
    TelegramAccessForm,
    parse_page,
)
from app.web.protection import (
    audit,
    client_address,
    consume_confirmation,
    issue_confirmation,
    rate_limited,
    take_request_slot,
)

READ_WRITE = ("GET", "POST")
ACCESS_RESET = {
    "clear": (
        "Открыть доступ всем",
        "ДОСТУП",
        "Список будет очищен. Любой пользователь Telegram сможет начать опрос.",
    ),
}
RESULT_RESETS = {
    "results": (
        "Очистить результаты",
        "РЕЗУЛЬТАТЫ",
        "Попытки, ответы и список победителей будут удалены. Вопросы и список доступа сохранятся.",
    ),
    "all": (
        "Удалить вопросы и результаты",
        "ОЧИСТИТЬ",
        "Вопросы, варианты, попытки, ответы и победители будут удалены. Список доступа сохранится.",
    ),
}


@require_http_methods(READ_WRITE)
def login(request):
    if (
        request.user.is_authenticated
        and request.user.is_staff
        and request.user.is_verified()
        and request.user.otp_device.confirmed
        and time.time() - request.session.get("authenticated_at", 0) < settings.SESSION_ABSOLUTE_AGE
    ):
        return redirect("dashboard")
    form = LoginForm(request.POST if request.method == "POST" else None)
    if request.method == "POST":
        if not take_request_slot("login", client_address(request), limit=8, seconds=300):
            audit("login_limited", request)
            return rate_limited(300)
        if form.is_valid():
            user = authenticate(
                request,
                username=form.cleaned_data["username"],
                password=form.cleaned_data["password"],
            )
            if user is not None and user.is_staff:
                device = TOTPDevice.objects.filter(user=user, confirmed=True).order_by("pk").first()
                verified = (
                    django_otp.verify_token(user, device.persistent_id, form.cleaned_data["code"])
                    if device
                    else None
                )
                if verified and verified.confirmed:
                    start_session(request, user)
                    django_otp.login(request, verified)
                    request.session["authenticated_at"] = int(time.time())
                    audit("login_ok", request)
                    return redirect("dashboard")
        form.add_error(None, "Проверьте логин, пароль и одноразовый код.")
        audit("login_failed", request)
    return render(request, "login.html", {"form": form, "title": "Вход"})


@require_POST
def logout(request):
    audit("logout", request)
    end_session(request)
    return redirect("login")


def csrf_failure(request, reason=""):
    audit("csrf_denied", request)
    return render(
        request,
        "error.html",
        {"title": "Запрос отклонён", "description": "Обновите страницу и повторите действие."},
        status=403,
    )


def server_error(request):
    audit("server_error", detail=getattr(request.resolver_match, "url_name", "-"))
    return render(
        request,
        "error.html",
        {
            "title": "Панель временно недоступна",
            "description": "Повторите попытку через несколько секунд.",
            "public_error": True,
        },
        status=500,
    )


def not_found(request, exception):
    return render(
        request,
        "error.html",
        {"title": "Страница не найдена", "description": "Перейдите в обзор или проверьте адрес."},
        status=404,
    )


@require_GET
def style(request):
    return FileResponse(
        (Path(__file__).parent / "assets" / "panel.css").open("rb"),
        content_type="text/css; charset=utf-8",
    )


@require_GET
def editor_js(request):
    return FileResponse(
        (Path(__file__).parent / "assets" / "editor.js").open("rb"),
        content_type="text/javascript; charset=utf-8",
    )


@require_GET
def dashboard(request):
    return render(
        request, "dashboard.html", {"title": "Обзор", "section": "dashboard", **quiz.dashboard()}
    )


def page_context(request, load_rows):
    page = parse_page(request.GET.get("page", "1"))
    rows = load_rows(page)
    return {
        "rows": rows[: quiz.PAGE_SIZE],
        "page": page,
        "previous": page - 1,
        "following": page + 1 if len(rows) > quiz.PAGE_SIZE and page < 999 else None,
    }


def display_row(row):
    return [
        timezone.localtime(value) if hasattr(value, "tzinfo") and value.tzinfo else value
        for value in row
    ]


@require_GET
def report(request, kind):
    if kind not in quiz.REPORTS:
        raise Http404
    title, columns = quiz.REPORTS[kind]
    context = page_context(request, lambda page: quiz.report_rows(kind, page))
    context["rows"] = [display_row(row) for row in context["rows"]]
    return render(
        request,
        "report.html",
        {
            **context,
            "title": title,
            "section": "reports",
            "kind": kind,
            "reports": quiz.REPORTS,
            "columns": columns,
        },
    )


@require_GET
def export(request, kind):
    if kind not in quiz.REPORTS:
        raise Http404
    page = parse_page(request.GET.get("page", "1"))
    rows = quiz.export_rows(kind, page)
    response = HttpResponse(
        content_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{kind}-{page}.csv"'},
    )
    response.write("\ufeff")
    writer = csv.writer(response)
    writer.writerow(quiz.REPORTS[kind][1])
    writer.writerows([sanitize_csv_cell(value) for value in display_row(row)] for row in rows)
    audit("report_export", request, detail=kind)
    return response


@require_GET
def questions(request):
    return render(
        request,
        "questions.html",
        {"title": "Вопросы", "section": "questions", **page_context(request, quiz.question_list)},
    )


def save_error(form, exc):
    if isinstance(exc, quiz.ContentInUse):
        form.add_error(
            None,
            "Вопросы используются в попытках. Для правки сначала завершите текущий запуск, сохраните результаты и очистите попытки.",
        )
    elif isinstance(exc, quiz.StaleQuestion):
        form.add_error(None, "Вопрос уже изменили. Откройте его заново и повторите правку.")
    elif isinstance(exc, IntegrityError):
        form.add_error(None, "Этот номер уже занят. Укажите другой.")
    else:
        audit("quiz_write_unavailable", detail=type(exc).__name__)
        form.add_error(None, "Данные сейчас заняты. Обновите страницу и повторите действие.")


@require_http_methods(READ_WRITE)
def question_editor(request, question_id=None):
    initial, options = ({"is_active": True}, [{"text": ""}, {"text": ""}])
    if question_id is not None:
        initial, options = quiz.get_question(question_id)
        if initial is None:
            raise Http404
    title = "Редактировать вопрос" if question_id else "Новый вопрос"
    if len(options) > MAX_OPTIONS:
        return render(
            request,
            "error.html",
            {
                "title": "Слишком много вариантов",
                "description": "Этот вопрос содержит более 10 вариантов. Измените его через консоль.",
            },
            status=409,
        )
    data = request.POST if request.method == "POST" else None
    form = QuestionForm(data, initial=initial)
    form.fields["version"].required = question_id is not None
    formset = OptionSet(data, initial=options, prefix="options")
    if request.method == "POST":
        valid = form.is_valid()
        if formset.is_valid() and valid:
            cleaned = [
                item.cleaned_data
                for item in formset.forms
                if item.cleaned_data and not item.cleaned_data.get("DELETE")
            ]
            try:
                if not quiz.save_question(form.cleaned_data, cleaned, question_id):
                    raise Http404
            except (DatabaseError, quiz.QuizBusy, quiz.ContentInUse, quiz.StaleQuestion) as exc:
                save_error(form, exc)
            else:
                audit("question_saved", request, detail="edit" if question_id else "new")
                messages.success(request, "Вопрос сохранён.")
                return redirect("questions")
    return render(
        request,
        "question_editor.html",
        {
            "title": title,
            "section": "questions",
            "form": form,
            "formset": formset,
            "question_id": question_id,
        },
    )


@require_http_methods(READ_WRITE)
def question_import(request):
    form = ImportForm(request.POST, request.FILES) if request.method == "POST" else ImportForm()
    if request.method == "POST" and form.is_valid():
        questions_data = form.cleaned_data["document"]
        try:
            quiz.import_questions(questions_data)
        except (DatabaseError, quiz.QuizBusy, quiz.ContentInUse) as exc:
            save_error(form, exc)
        else:
            audit("questions_imported", request, detail=str(len(questions_data)))
            messages.success(request, f"Вопросы импортированы: {len(questions_data)}.")
            return redirect("questions")
    return render(
        request, "import.html", {"title": "Импорт вопросов", "section": "questions", "form": form}
    )


@require_GET
def access(request):
    return render(
        request,
        "access.html",
        {
            "title": "Доступ",
            "section": "access",
            "membership_enabled": quiz.membership_enabled(),
            **page_context(request, quiz.access_list),
        },
    )


@require_http_methods(READ_WRITE)
def quiz_schedule(request):
    current, status, result = quiz.quiz_schedule()
    locked = bool(result) or (status == "ended" and current["automatic_draw"])
    form = QuizScheduleForm(
        request.POST if request.method == "POST" else None,
        initial=current,
        channels=quiz.publication_channels(current["publication_chat_id"]) if not locked else (),
    )
    if request.method == "POST":
        if locked:
            return HttpResponseForbidden("Настройки завершённого розыгрыша зафиксированы.")
        if form.is_valid():
            try:
                saved = quiz.save_quiz_schedule(form.cleaned_data)
            except (DatabaseError, quiz.QuizBusy):
                audit("quiz_schedule_save_failed", request)
                form.add_error(None, "Не удалось сохранить настройки. Попробуйте ещё раз.")
            else:
                if saved:
                    audit("quiz_schedule_saved", request)
                    messages.success(request, "Настройки квиза сохранены.")
                    return redirect("quiz-schedule")
                form.add_error(None, "Расписание или права бота изменились. Обновите страницу.")
    return render(
        request,
        "quiz_schedule.html",
        {
            "title": "Расписание и розыгрыш",
            "section": "schedule",
            "form": form,
            "status": status,
            "current": current,
            "result": result,
            "locked": locked,
            "time_zone": settings.TIME_ZONE,
        },
    )


@require_http_methods(READ_WRITE)
def telegram_access(request):
    settings, chats = quiz.telegram_access_settings()
    form = TelegramAccessForm(
        request.POST if request.method == "POST" else None,
        initial=settings,
        chats=chats,
        selected=settings["chat_id"],
    )
    if request.method == "POST" and form.is_valid():
        try:
            saved = quiz.save_telegram_access(form.cleaned_data)
        except DatabaseError:
            audit("telegram_access_save_failed", request)
            form.add_error(None, "Не удалось сохранить настройки. Попробуйте ещё раз.")
        else:
            if saved:
                audit("telegram_access_saved", request)
                messages.success(request, "Настройки Telegram сохранены.")
                return redirect("telegram-access")
            form.add_error(
                "chat_id", "Права бота изменились. Обновите страницу и проверьте канал или группу."
            )
    return render(
        request,
        "telegram_access.html",
        {
            "title": "Проверка в Telegram",
            "section": "access",
            "form": form,
            "chats": chats,
            "selected": settings["chat_id"],
        },
    )


@require_http_methods(READ_WRITE)
def access_editor(request, user_id=None):
    initial = quiz.get_access(user_id) if user_id is not None else {}
    if initial is None:
        raise Http404
    title = "Редактировать участника" if user_id else "Добавить участника"
    form = AccessForm(request.POST if request.method == "POST" else None, initial=initial)
    if user_id:
        form.fields["user_id"].disabled = True
    if request.method == "POST" and form.is_valid():
        try:
            if not quiz.save_access(form.cleaned_data, original_id=user_id):
                raise Http404
        except IntegrityError:
            form.add_error("user_id", "Пользователь уже в списке.")
        except DatabaseError as exc:
            save_error(form, exc)
        else:
            audit("access_saved", request, detail="edit" if user_id else "new")
            messages.success(request, "Доступ сохранён.")
            return redirect("access")
    return render(
        request,
        "access_editor.html",
        {"title": title, "section": "access", "form": form, "user_id": user_id},
    )


def confirm_action(
    request, *, scope, title, phrase, description, section, back, operation, success
):
    form = ConfirmationForm(
        request.POST if request.method == "POST" else None,
        phrase=phrase,
        initial={"token": issue_confirmation(request, scope)},
    )
    if request.method == "POST" and form.is_valid():
        if not consume_confirmation(request, form.cleaned_data["token"], scope):
            audit("confirmation_rejected", request)
            messages.error(request, "Подтверждение устарело. Повторите действие в новой форме.")
            return redirect(request.path)
        try:
            result = operation()
            if result is False:
                if section != "access":
                    raise Http404
                messages.error(
                    request, "Последнего участника можно удалить через «Открыть доступ всем»."
                )
                return redirect(back)
        except (DatabaseError, quiz.QuizBusy, quiz.ContentInUse) as exc:
            audit("operation_failed", request, detail=section)
            messages.error(
                request,
                "Данные сейчас используются. Повторите действие позже."
                if not isinstance(exc, quiz.ContentInUse)
                else "Вопросы используются в попытках.",
            )
            return redirect(back)
        audit("operation_completed", request, detail=scope.split(":")[0])
        messages.success(request, success)
        return redirect(back)
    return render(
        request,
        "confirm.html",
        {
            "title": title,
            "phrase": phrase,
            "description": description,
            "form": form,
            "section": section,
            "back": back,
        },
    )


@require_http_methods(READ_WRITE)
def question_remove(request, question_id):
    question, _ = quiz.get_question(question_id)
    if question is None:
        raise Http404
    return confirm_action(
        request,
        scope=f"question_remove:{question_id}:{question['version']}",
        title="Удалить вопрос",
        phrase="УДАЛИТЬ",
        description=question["text"],
        section="questions",
        back="questions",
        operation=lambda: quiz.delete_question(question_id),
        success="Вопрос удалён.",
    )


@require_http_methods(READ_WRITE)
def access_remove(request, user_id):
    if quiz.get_access(user_id) is None:
        raise Http404
    return confirm_action(
        request,
        scope=f"access_remove:{user_id}",
        title="Убрать из списка",
        phrase="УБРАТЬ",
        description=f"Удаление доступа для Telegram ID {user_id}.",
        section="access",
        back="access",
        operation=lambda: quiz.remove_access(user_id),
        success="Участник удалён из списка.",
    )


@require_http_methods(READ_WRITE)
def access_clear(request):
    title, phrase, description = ACCESS_RESET["clear"]
    success = "Квиз открыт для всех."
    if quiz.membership_enabled():
        title = "Очистить список по Telegram ID"
        description = "Проверка членства в выбранном канале или группе продолжит действовать."
        success = "Список очищен. Проверка членства активна."
    return confirm_action(
        request,
        scope="access_clear",
        title=title,
        phrase=phrase,
        description=description,
        section="access",
        back="access",
        operation=quiz.clear_access,
        success=success,
    )


@require_GET
def maintenance(request):
    return render(
        request,
        "maintenance.html",
        {
            "title": "Обслуживание",
            "section": "maintenance",
            "reset_enabled": settings.WEB_ALLOW_RESET,
        },
    )


@require_http_methods(READ_WRITE)
def reset(request, scope):
    if not settings.WEB_ALLOW_RESET:
        audit("reset_disabled", request)
        return HttpResponseForbidden("Очистка выключена.")
    if scope not in RESULT_RESETS:
        raise Http404
    title, phrase, description = RESULT_RESETS[scope]
    return confirm_action(
        request,
        scope=f"reset_{scope}",
        title=title,
        phrase=phrase,
        description=description,
        section="maintenance",
        back="maintenance",
        success="Данные очищены.",
        operation=lambda: quiz.reset_results(with_questions=scope == "all"),
    )
