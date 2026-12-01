"""Validate a local upload before it becomes an attachment sent to Telegram."""

from io import BytesIO
from struct import unpack_from

from PIL import Image, ImageOps

MAX_MEDIA_BYTES = 10 * 1024 * 1024
MAX_QUESTION_REQUEST_BYTES = MAX_MEDIA_BYTES + 64 * 1024
MAX_IMPORT_QUESTIONS = 100
MAX_QUESTION_IMPORT_BYTES = 16 * 1024 * 1024
MAX_QUESTION_IMPORT_REQUEST_BYTES = MAX_QUESTION_IMPORT_BYTES + 64 * 1024
QUESTION_IMPORT_PATH = "/questions/import/"
QUESTION_MULTIPART_PATH = r"^/questions/(new|import|[1-9][0-9]{0,18})/$"
QUESTION_EDITOR_PATH = r"^/questions/(new|[1-9][0-9]{0,18})/$"


def read_media(upload):
    if upload.size > MAX_MEDIA_BYTES:
        raise ValueError("Размер файла не должен превышать 10 МиБ.")
    content = upload.read(MAX_MEDIA_BYTES + 1)
    if len(content) > MAX_MEDIA_BYTES:
        raise ValueError("Размер файла не должен превышать 10 МиБ.")
    if content[4:8] == b"ftyp":
        try:
            validate_video(content)
        except ValueError as exc:
            raise ValueError("Выберите корректное видео MP4 с видеодорожкой.") from exc
        return "mp4", content

    try:
        with Image.open(BytesIO(content), formats=("JPEG", "PNG")) as image:
            width, height = image.size
            if (
                width * height > 16_000_000
                or width + height > 10_000
                or max(width, height) > 20 * min(width, height)
            ):
                raise ValueError("Размер или пропорции изображения превышают допустимые.")
            if getattr(image, "is_animated", False):
                raise ValueError("Выберите обычное изображение JPEG или PNG.")
            image_format = image.format
            mode = "RGB" if image_format == "JPEG" else "RGBA"
            normalized = ImageOps.exif_transpose(image).convert(mode)
            # Drop embedded metadata before storing and forwarding the image.
            normalized.info.clear()
            result = BytesIO()
            normalized.save(result, format=image_format)
    except (OSError, Image.DecompressionBombError, SyntaxError) as exc:
        raise ValueError("Выберите корректное изображение JPEG или PNG либо видео MP4.") from exc
    if result.tell() > MAX_MEDIA_BYTES:
        raise ValueError("После обработки изображение превышает 10 МиБ. Уменьшите его размер.")
    return image_format.lower(), result.getvalue()


def mp4_boxes(data):
    """Yield bounded ISO BMFF boxes without copying their payloads."""
    offset = 0
    for _ in range(4096):
        remaining = len(data) - offset
        if not remaining:
            return
        if remaining < 8:
            raise ValueError
        size, name = unpack_from(">I4s", data, offset)
        header = 8
        if size == 1:
            if remaining < 16:
                raise ValueError
            size = unpack_from(">Q", data, offset + 8)[0]
            header = 16
        elif size == 0:
            size = remaining
        if not header <= size <= remaining:
            raise ValueError
        yield name, data[offset + header : offset + size]
        offset += size
    raise ValueError


def validate_video(content):
    boxes = list(mp4_boxes(memoryview(content)))
    if not boxes or boxes[0][0] != b"ftyp" or len(boxes[0][1]) < 8:
        raise ValueError
    has_data = any(name == b"mdat" and payload for name, payload in boxes)
    has_video = False
    for name, movie in boxes:
        if name != b"moov":
            continue
        for track_name, track in mp4_boxes(movie):
            if track_name != b"trak":
                continue
            for media_name, media in mp4_boxes(track):
                if media_name != b"mdia":
                    continue
                for field, value in mp4_boxes(media):
                    if field == b"hdlr" and value[8:12] == b"vide":
                        has_video = True
    if not (has_data and has_video):
        raise ValueError
