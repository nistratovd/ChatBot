import re
from string import Formatter

TEMPLATE_FIELDS = {"winners", "count", "threshold", "eligible_count"}
USERNAME = re.compile(r"[A-Za-z0-9_]{1,32}")


def validate_announcement(template: str) -> None:
    fields = set()
    for _, name, format_spec, conversion in Formatter().parse(template):
        if name is None:
            continue
        if name not in TEMPLATE_FIELDS or format_spec or conversion:
            raise ValueError("Допустимы только {winners}, {count}, {threshold} и {eligible_count}.")
        fields.add(name)
    if "winners" not in fields:
        raise ValueError("Добавьте {winners} в шаблон, чтобы в сообщение попали победители.")


def format_announcement(template: str, winners: list[dict], threshold: int, eligible: int) -> str:
    validate_announcement(template)
    lines = []
    for number, winner in enumerate(winners, start=1):
        username = winner["username"] or ""
        label = f"@{username}" if USERNAME.fullmatch(username) else "Участник без публичного ника"
        lines.append(f"{number}. {label}")
    return template.format(
        winners="\n".join(lines) or "Подходящих участников нет.",
        count=len(winners),
        threshold=threshold,
        eligible_count=eligible,
    )
