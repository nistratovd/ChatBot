from django.urls import path, register_converter

from app.web import views


class PositiveID:
    regex = "[1-9][0-9]{0,18}"

    def to_python(self, value):
        number = int(value)
        if number > 2**63 - 1:
            raise ValueError
        return number

    def to_url(self, value):
        return str(value)


register_converter(PositiveID, "dbid")

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("login/", views.login, name="login"),
    path("logout/", views.logout, name="logout"),
    path("assets/panel.css", views.style, name="style"),
    path("assets/editor.js", views.editor_js, name="editor-js"),
    path("quiz/", views.quiz_schedule, name="quiz-schedule"),
    path("quiz/close/", views.close_quiz, name="close-quiz"),
    path("quiz/publish-draft/", views.publish_draft, name="publish-draft"),
    path("quiz/retry-publication/", views.retry_publication, name="retry-publication"),
    path("archives/", views.archive_list, name="archive-list"),
    path("archives/<uuid:archive_id>/", views.archive_export, name="archive-export"),
    path("questions/", views.questions, name="questions"),
    path("questions/new/", views.question_editor, name="question-new"),
    path("questions/import/", views.question_import, name="question-import"),
    path("questions/export/", views.question_export, name="question-export"),
    path("questions/<dbid:question_id>/export/", views.question_export, name="question-export-one"),
    path("questions/<dbid:question_id>/", views.question_editor, name="question-edit"),
    path("questions/<dbid:question_id>/photo/", views.question_photo, name="question-photo"),
    path("questions/<dbid:question_id>/delete/", views.question_remove, name="question-remove"),
    path("access/", views.access, name="access"),
    path("access/telegram/", views.telegram_access, name="telegram-access"),
    path("access/new/", views.access_editor, name="access-new"),
    path("access/open/", views.access_clear, name="access-clear"),
    path("access/<dbid:user_id>/", views.access_editor, name="access-edit"),
    path("access/<dbid:user_id>/remove/", views.access_remove, name="access-remove"),
    path("reports/<slug:kind>/", views.report, name="report"),
    path("reports/<slug:kind>/export/", views.export, name="export"),
    path("maintenance/", views.maintenance, name="maintenance"),
    path("maintenance/<slug:scope>/", views.reset, name="reset"),
]

handler404 = views.not_found
handler500 = views.server_error
