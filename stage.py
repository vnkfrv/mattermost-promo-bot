"""
На какой стадии розыгрыш прямо сейчас. Единственное место, которое это решает.

Фаза розыгрыша хранится в БД (event_state.phase) и меняется только вперёд:

  collecting    — приём заявок (и ожидание старта отбора после PROMO_END);
  selecting     — случайный выбор кандидатов;
  verifying     — ИИ-проверка их фото;
  report        — готовим и отправляем отчёт админу;
  report_sent   — ждём замен и «Утвердить»;
  broadcasting  — рассылка выигрыша;
  done          — победители оповещены, доступны дополнительные сообщения.

Заявки принимаются, только если совпали оба условия: идёт время акции и отбор ещё не
начат. Поэтому сдвиг PROMO_END в .env после начала отбора приём заново не откроет.
"""

import db
from promo import current_phase

NOT_STARTED = "not_started"   # акция ещё не началась
ACTIVE = "active"             # принимаем заявки
ENDED = "ended"               # приём закрыт, победители ещё не оповещены
ANNOUNCED = "announced"       # победители оповещены


def current() -> str:
    phase = db.cached_phase()
    if phase == "done":
        return ANNOUNCED
    if phase != "collecting":
        return ENDED
    return current_phase()
