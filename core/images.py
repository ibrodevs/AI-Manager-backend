"""Canonical, size-limited private images; never serve the uploaded bytes."""
from io import BytesIO
import warnings

from django.http import HttpResponse
from PIL import Image, ImageOps, UnidentifiedImageError
from rest_framework.exceptions import ValidationError

MAX_IMAGE_BYTES = 1024 * 1024
MAX_IMAGE_SIDE = 1024


def normalize_image(uploaded):
    if (
        uploaded is None
        or not 0 < uploaded.size <= MAX_IMAGE_BYTES
        or uploaded.content_type not in {"image/png", "image/jpeg"}
    ):
        raise ValidationError("Загрузите PNG или JPEG размером до 1 МБ.")
    try:
        raw = uploaded.read(MAX_IMAGE_BYTES + 1)
        if not 0 < len(raw) <= MAX_IMAGE_BYTES:
            raise ValidationError("Размер изображения превышает 1 МБ.")
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(raw), formats=("PNG", "JPEG")) as source:
                if (
                    Image.MIME[source.format] != uploaded.content_type
                    or not all(0 < side <= MAX_IMAGE_SIDE for side in source.size)
                    or getattr(source, "is_animated", False)
                ):
                    raise ValidationError("Разрешено одно PNG/JPEG изображение до 1024 × 1024.")
                source.verify()
            with Image.open(BytesIO(raw), formats=("PNG", "JPEG")) as source:
                prepared = ImageOps.exif_transpose(source).convert("RGBA")
                clean = Image.frombytes("RGBA", prepared.size, prepared.tobytes())
                out = BytesIO()
                clean.save(out, format="PNG")
        if out.tell() > MAX_IMAGE_BYTES:
            raise ValidationError("Уменьшите размер изображения.")
        return out.getvalue()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning,
            UnidentifiedImageError, OSError, SyntaxError, ValueError, KeyError, EOFError) as exc:
        raise ValidationError("Не удалось прочитать PNG или JPEG.") from exc


def protected_image_response(content):
    return HttpResponse(
        bytes(content),
        content_type="image/png",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )
