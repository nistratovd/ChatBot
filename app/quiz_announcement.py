import re
from string import Formatter

TEMPLATE_FIELDS = {"winners", "count", "threshold", "eligible_count"}
USERNAME = re.compile(r"[A-Za-z0-9_]{1,32}")
MAX_ANNOUNCEMENT_UNITS = 4096
NO_USERNAME = "без публичного ника"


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


def profile_name(winner: dict) -> str:
    name = " ".join(winner.get(field) or "" for field in ("first_name", "last_name"))
    cleaned = "".join(
        " " if char.isspace() else char for char in name if char.isprintable() or char.isspace()
    )
    return " ".join(cleaned.split()).replace("@", "＠")


def format_announcement(template: str, winners: list[dict], threshold: int, eligible: int) -> str:
    validate_announcement(template)
    handles = [
        f"@{winner['username']}" if USERNAME.fullmatch(winner.get("username") or "") else ""
        for winner in winners
    ]
    labels = [handle or f"Участник {NO_USERNAME}" for handle in handles]

    def render(entries):
        lines = [f"{number}. {label}" for number, label in enumerate(entries, start=1)]
        return template.format(
            winners="\n".join(lines) or "Подходящих участников нет.",
            count=len(winners),
            threshold=threshold,
            eligible_count=eligible,
        )

    names = [profile_name(winner) for winner in winners]
    if not any(names):
        return render(labels)

    suffixes = [handle or f"({NO_USERNAME})" for handle in handles]
    entries = [
        f"{name} {suffix}" if name else label
        for name, suffix, label in zip(names, suffixes, labels, strict=True)
    ]
    announcement = render(entries)
    if len(announcement.encode("utf-16-le")) // 2 <= MAX_ANNOUNCEMENT_UNITS:
        return announcement

    # Reserve room for every winner's Telegram handle, even in a long legacy template.
    occurrences = sum(name == "winners" for _, name, _, _ in Formatter().parse(template))
    base_units = len(render(labels).encode("utf-16-le")) // 2
    remaining_units = max(0, (MAX_ANNOUNCEMENT_UNITS - base_units) // occurrences)
    remaining_names = sum(bool(name) for name in names)
    for index, name in enumerate(names):
        if not name:
            continue
        budget = remaining_units // remaining_names
        remaining_names -= 1
        if budget < 2:
            continue
        short_name = (
            name.encode("utf-16-le")[: (budget - 1) * 2].decode("utf-16-le", "ignore").rstrip()
        )
        if short_name:
            labels[index] = f"{short_name} {suffixes[index]}"
            remaining_units -= len(short_name.encode("utf-16-le")) // 2 + 1
    return render(labels)
