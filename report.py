"""
Файлы для админа: список победителей и ответы на запросы данных — CSV и ZIP с фото.

Фото — уже сжатые JPEG, поэтому пакуем БЕЗ сжатия (ZIP_STORED): размер части предсказуем
(≈ сумма файлов), и её удобно держать под лимитом загрузки Mattermost (MAX_UPLOAD_MB).
"""

import csv
import glob
import os
import re
import zipfile

import storage
from config import REPORTS_DIR, MAX_UPLOAD_BYTES, log

# Запас на служебные структуры ZIP (локальные/центральные заголовки) на файл.
_ENTRY_OVERHEAD = 128
# Работаем под 97% лимита — небольшой буфер под неточность оценки.
_SAFETY = 0.97


# Что Excel испортит при открытии: формулы (= + - @), ведущие нули и номера длиннее 11 цифр —
# у номера карты он заменит последние цифры нулями.
_EXCEL_BREAKS = re.compile(r"[=+\-@\t\r]|(0\d+|\d{12,})$")


def _csv_safe(value) -> str:
    """Апостроф перед значением, которое Excel принял бы за формулу или исказил."""
    s = "" if value is None else str(value)
    return "'" + s if _EXCEL_BREAKS.match(s) else s


def _clean_old():
    for p in glob.glob(os.path.join(REPORTS_DIR, "winners_photos*.zip")):
        try:
            os.remove(p)
        except OSError:
            pass


def write_csv(path: str, header: list, rows, delimiter: str = ",") -> str:
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f, delimiter=delimiter)
        writer.writerow(header)
        writer.writerows([_csv_safe(v) for v in row] for row in rows)
    return path


def photo_name(username: str, suffix: str = "") -> str:
    """Имя фото внутри архива: без странных символов и путей."""
    return f"{storage._safe(username)}{suffix}.jpg"


def pack_photos(prefix: str, photos) -> tuple[list[str], int]:
    """Раскладывает фото по архивам prefix_partNN.zip.

    photos — пары (имя в архиве, относительный путь). Возвращает (архивы, скольких фото нет)."""
    limit = int(MAX_UPLOAD_BYTES * _SAFETY)
    parts: list[str] = []
    missing = cur = 0
    zf: zipfile.ZipFile | None = None
    try:
        for name, rel in photos:
            src = storage.abs_path(rel)
            try:
                entry = os.path.getsize(src) + _ENTRY_OVERHEAD + 2 * len(name)
                # Новая часть, если текущая переполнится. Один слишком большой файл всё равно
                # кладём в отдельную часть.
                if zf is None or (cur > 0 and cur + entry > limit):
                    if zf is not None:
                        zf.close()
                    parts.append(f"{prefix}_part{len(parts) + 1:02d}.zip")
                    zf = zipfile.ZipFile(parts[-1], "w", zipfile.ZIP_STORED)
                    cur = 0
                zf.write(src, arcname=name)
                cur += entry
            except Exception as e:  # noqa: BLE001 — один исчезнувший файл не рвёт весь отчёт
                missing += 1
                log.warning("Пропускаю фото в отчёте (%s): %s", src, e)
    finally:
        if zf is not None:
            zf.close()
    return parts, missing


def build_report(approved_rows) -> tuple[str, list[str]]:
    """Список победителей и архивы их фото: (csv, [zip, …])."""
    os.makedirs(REPORTS_DIR, exist_ok=True)
    _clean_old()
    csv_path = write_csv(os.path.join(REPORTS_DIR, "winners.csv"), ["username", "full_name"],
                         ((r["username"], r["full_name"]) for r in approved_rows))
    parts, missing = pack_photos(
        os.path.join(REPORTS_DIR, "winners_photos"),
        ((photo_name(r["username"]), r["photo_path"]) for r in approved_rows),
    )
    log.info("Отчёт сформирован: %s (%d победителей), архивов ZIP: %d, нет файла у %d",
             csv_path, len(approved_rows), len(parts), missing)
    return csv_path, parts
