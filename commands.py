"""
Команды админа в личных сообщениях с ботом. Что доступно, зависит от стадии розыгрыша.
"""

import re

import admin
import answers
import broadcast
import data_request
import db
import interactive
import preflight
import selection
import stage
import texts
from common import post_message
from config import PROMO_END, PROMO_START, WINNERS_COUNT
from promo import to_moscow

_CANCEL_WORDS = {"отмена", "cancel"}
_COMMAND = re.compile(
    r"(?P<name>status|start_selection|write_message|broadcast|cancel_broadcast|delete_broadcast|edit_broadcast"
    r"|retry_broadcast|request_winners|request_all|answers|help|помощь)(?:\s+(?P<arg>\d{1,9}))?"
    r"|(?P<people>request_user)(?:\s+(?P<logins>.+))?"
    r"|change_(?P<user>\S+)",
    re.IGNORECASE | re.DOTALL,
)


async def handle(message: str, channel_id: str, has_files: bool) -> bool:
    """Сообщение админа. False — это не команда, обработать как обычного участника."""
    text = message.strip()
    cmd = _COMMAND.fullmatch(text)

    # Команда, присланная вместо текста, — всегда команда: `status` не станет рассылкой.
    waiting, admin.next_text = admin.next_text, None
    if waiting and not cmd:
        if text.lower() in _CANCEL_WORDS:
            await post_message(channel_id, texts.WRITE_MESSAGE_CANCELLED)
        elif has_files or not text:
            admin.next_text = waiting
            await post_message(channel_id, texts.WRITE_MESSAGE_TEXT_ONLY)
        else:
            await waiting(text, channel_id)
        return True

    if not cmd:
        # Админ может быть и участником: пока идёт приём или если отвечает на запрос данных.
        if stage.current() in (stage.NOT_STARTED, stage.ACTIVE) or await answers.is_answering(admin.ADMIN_ID):
            return False
        await post_message(channel_id, texts.ADMIN_HELP)
        return True

    if cmd["user"]:
        await selection.change(cmd["user"].lstrip("@").lower(), channel_id)
        return True
    if cmd["people"]:
        await data_request.ask_users(channel_id, cmd["logins"] or "")
        return True
    name = cmd["name"].lower()
    number = int(cmd["arg"]) if cmd["arg"] else None
    if name == "status":
        await _post_status(channel_id)
    elif name == "start_selection":
        await selection.start_now(channel_id)
    elif name == "broadcast":
        await broadcast.preview(texts.NEW_MESSAGE, channel_id)
    elif name == "write_message":
        await broadcast.ask_new(channel_id)
    elif name == "cancel_broadcast":
        await broadcast.stop_running(channel_id)
    elif name == "delete_broadcast":
        await broadcast.ask_delete(channel_id, number)
    elif name == "edit_broadcast":
        await broadcast.ask_edit(channel_id, number)
    elif name == "retry_broadcast":
        await broadcast.retry(channel_id, number)
    elif name == "request_winners":
        await data_request.ask_winners(channel_id)
    elif name == "request_all":
        await data_request.ask_all(channel_id)
    elif name == "answers":
        await data_request.show(channel_id, number)
    else:
        await post_message(channel_id, texts.ADMIN_HELP)
    return True


async def _post_status(channel_id: str):
    text, actions = await status(), await broadcast.status_actions()
    if actions:
        await interactive.post_with_actions(channel_id, text, actions)
    else:
        await post_message(channel_id, text)


def _msk(dt) -> str:
    return to_moscow(dt).strftime("%d.%m.%Y %H:%M")


async def status() -> str:
    """Стадия розыгрыша и рассылки, если они были."""
    runs = await broadcast.status_text()
    if db.cached_phase() in ("broadcasting", "done"):
        return runs or texts.BROADCAST_NOT_STARTED
    return await _stage_status() + (f"\n\n{runs}" if runs else "")


async def _stage_status() -> str:
    phase = db.cached_phase()
    if phase == "collecting":
        now = stage.current()
        if now == stage.NOT_STARTED:
            return texts.STATUS_NOT_STARTED.format(start=_msk(PROMO_START))
        template = texts.STATUS_ACTIVE if now == stage.ACTIVE else texts.STATUS_CLOSED
        return template.format(count=await db.count_participants(), end=_msk(PROMO_END),
                               selection=_msk(selection.start_at()))
    approved = await db.count_selection("approved")
    if phase == "verifying" and preflight.selection_problems():
        return texts.STATUS_BLOCKED
    return texts.STATUS_SELECTION[phase].format(approved=approved, target=WINNERS_COUNT,
                                                approve=texts.BTN_APPROVE)
