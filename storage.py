"""
Хранилище фото: сохранение с ресайзом и шардированием по каталогам.

Для ~300k файлов один каталог недопустим — раскладываем по подпапкам по первым
символам хэша user_id (256 шардов). В БД пишем относительный путь.

Сохраняем ресайзнутую JPEG-копию (для ИИ-vision этого достаточно), но возвращаем
ИСХОДНЫЕ ширину/высоту/размер — их пишем в БД.
"""

import hashlib
import os
import re
from io import BytesIO

from PIL import Image

from config import (
    PHOTOS_DIR, PHOTO_MAX_SIDE, PHOTO_JPEG_QUALITY, PHOTO_TARGET_BYTES, log,
)

# Защита от «декомпрессионной бомбы»: картинка, распаковывающаяся в гигантский
# растр, вызовет DecompressionBombError (ловится ниже как обычная ошибка → фото
# отклоняется), а не съест память процесса.
Image.MAX_IMAGE_PIXELS = 64_000_000  # ~64 Мп


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name) or "user"


def shard_relpath(user_id: str) -> str:
    """Относительный путь файла фото для user_id: '<shard>/<user_id>.jpg'."""
    shard = hashlib.md5(user_id.encode("utf-8")).hexdigest()[:2]
    return os.path.join(shard, f"{_safe(user_id)}.jpg")


def _encode(img, quality: int) -> bytes:
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def _compress_under_target(img) -> bytes:
    """JPEG-байты, уложенные в PHOTO_TARGET_BYTES: сначала снижаем качество, затем
    (если всё ещё велико) уменьшаем геометрию. Практически всегда сходится быстро."""
    quality = PHOTO_JPEG_QUALITY
    data = _encode(img, quality)
    # 1) Снижаем качество до разумного минимума.
    while len(data) > PHOTO_TARGET_BYTES and quality > 40:
        quality = max(40, quality - 12)
        data = _encode(img, quality)
    # 2) Если всё ещё велико — уменьшаем размер (шаг 0.8), не мельче 512px.
    while len(data) > PHOTO_TARGET_BYTES and max(img.size) > 512:
        new_side = int(max(img.size) * 0.8)
        img.thumbnail((new_side, new_side))
        data = _encode(img, max(quality, 60))
    return data


def save_photo(user_id: str, content: bytes) -> dict | None:
    """
    Сохраняет фото (ресайз до PHOTO_MAX_SIDE + сжатие до PHOTO_TARGET_BYTES).
    Возвращает dict(path, width, height, size) или None, если содержимое не
    является распознаваемым изображением.

      path   — относительный путь в PHOTOS_DIR (пишем в БД);
      width/height/size — ИСХОДНЫЕ габариты и размер файла (до ресайза).
    """
    orig_size = len(content)
    try:
        img = Image.open(BytesIO(content))
        # Размер проверяем сами: между лимитом и двойным лимитом Pillow лишь предупреждает и
        # распаковывает всё равно, а фильтр предупреждений может поменять любой код.
        if img.width * img.height > Image.MAX_IMAGE_PIXELS:
            log.warning("Фото %s отклонено: %dx%d пикселей больше лимита", user_id, img.width, img.height)
            return None
        img.load()
        orig_w, orig_h = img.size
        img = img.convert("RGB")
        img.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE))
        data = _compress_under_target(img)
    except Exception as e:
        log.warning("Не удалось обработать изображение (user_id=%s): %s", user_id, e)
        return None

    rel = shard_relpath(user_id)
    abs_path = os.path.join(PHOTOS_DIR, rel)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    try:
        with open(abs_path, "wb") as f:
            f.write(data)
    except Exception as e:
        log.warning("Не удалось сохранить фото %s: %s", abs_path, e)
        return None

    log.info(
        "Фото сохранено: %s (исходно %dx%d, %d КБ → %d КБ)",
        rel, orig_w, orig_h, orig_size // 1024, len(data) // 1024,
    )
    return {"path": rel, "width": orig_w, "height": orig_h, "size": orig_size}


def remove(rel: str):
    """Удаляет сохранённое фото, если оно есть."""
    try:
        os.remove(abs_path(rel))
    except FileNotFoundError:
        pass
    except OSError as e:
        log.warning("Не удалось удалить фото %s: %s", rel, e)


def abs_path(rel: str) -> str:
    """Абсолютный путь по относительному из БД."""
    return os.path.join(PHOTOS_DIR, rel)
