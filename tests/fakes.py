"""Поддельный Mattermost и ИИ для тестов. Импортировать ДО модулей бота."""
import io
import os
import tempfile
import time

_TMP = tempfile.mkdtemp(prefix="votebot_test_")
os.environ.update({
    "URL": "localhost", "BOT_TOKEN": "t", "BOT_USERNAME": "votebot", "MM_SCHEME": "http", "MM_PORT": "8065",
    "ADMIN_USERNAME": "boss", "PROMO_START": "2026-09-01 00:00", "PROMO_END": "2026-09-30 12:00",
    "SELECTION_DELAY_MINUTES": "10", "DB_DSN": os.environ.get("TEST_DSN", ""), "DB_POOL_MAX": "5",
    "PHOTOS_DIR": os.path.join(_TMP, "photos"), "REPORTS_DIR": os.path.join(_TMP, "reports"),
    "BOT_PUBLIC_URL": "http://localhost:18085", "BUTTON_PORT": "18085", "BUTTON_SECRET": "test-secret",
    "WINNERS_COUNT": "3", "MAX_AI_ATTEMPTS": "3", "BROADCAST_DELAY_MS": "0", "MAX_BROADCAST_ATTEMPTS": "5",
    "MAX_PHOTO_MB": "1", "AI_WINDOW_START": "20:00", "AI_WINDOW_END": "03:00", "AI_RPM": "1000", "AI_CONCURRENCY": "2",
    "MAGNIT_API_URL": "http://localhost:1", "MAGNIT_API_KEY": "k", "MAGNIT_MODEL": "m", "MAGNIT_VISION": "true",
    "TEST_PHOTO": "", "PHOTO_WAIT_TIMEOUT_MIN": "10",
})

import mattermostdriver  # noqa: E402
import requests  # noqa: E402
from mattermostdriver.exceptions import NotEnoughPermissions, ResourceNotFound  # noqa: E402
from PIL import Image  # noqa: E402

BOT_ID, ADMIN_ID = "botid", "bossid"
COLORS = {"good": (0, 200, 0), "bad": (200, 0, 0), "odd": (0, 0, 200)}


def photo(kind="good", size=(64, 64), fmt="PNG") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, COLORS[kind]).save(buf, format=fmt)
    return buf.getvalue()


class HTTP429(Exception):
    class response:  # noqa: N801
        status_code = 429
        headers = {"Retry-After": "0.001"}


class MM:
    """Состояние «сервера»: посты, файлы, сбои доставки."""

    def reset(self):
        self.posts, self.files, self.uploads, self.seq = [], {}, [], 0
        self.fail = {}            # user_id -> сколько раз ещё упасть (inf — всегда)
        self.throttle = 0         # сколько следующих отправок ответят 429
        self.users = {"boss": ADMIN_ID}
        self.incoming = {}        # сообщения людей боту
        self.lost = 0             # сколько следующих сообщений создать, но ответить таймаутом
        self.searches = 0         # сколько раз бот искал своё сообщение после ошибки
        self.login_error = None
        self.gate = None          # семафор: сколько запросов к победителям пропустить, остальные ждут
        self.calls = []           # (правка|удаление, post_id) — все попытки

    # driver.users
    def get_user(self, _):
        return {"id": BOT_ID, "username": "votebot"}

    def get_user_by_username(self, name):
        if name in self.users:
            return {"id": self.users[name], "username": name, "first_name": "Имя", "last_name": name}
        raise RuntimeError("404")

    # driver.channels
    def create_direct_message_channel(self, ids):
        return {"id": "dm_" + ids[1]}

    def get_channel(self, cid):
        return {"type": "D" if cid.startswith("dm_") else "O"}

    # driver.posts
    def _request(self, uid):
        if uid == ADMIN_ID:
            return
        if self.gate:
            self.gate.acquire(timeout=10)
        if self.throttle:
            self.throttle -= 1
            raise HTTP429("too many requests")
        if self.fail.get(uid, 0) > 0:
            self.fail[uid] -= 1
            raise RuntimeError("сервер не ответил")

    def create_post(self, options):
        uid = options["channel_id"][3:]
        self._request(uid)
        self.seq += 1
        post = {"id": f"post{self.seq}", "user_id": BOT_ID, "create_at": int(time.time() * 1000), **options}
        self.posts.append(post)
        if uid != ADMIN_ID and self.lost:
            self.lost -= 1
            raise requests.ReadTimeout("ответ потерян")
        return post

    def get_posts_for_channel(self, channel_id, params=None):
        self.searches += 1
        since = (params or {}).get("since", 0)
        found = {p["id"]: p for p in self.posts if p["channel_id"] == channel_id and p["create_at"] >= since}
        return {"order": list(found), "posts": found}

    def _post(self, call, post_id):
        self.calls.append((call, post_id))
        post = next((p for p in self.posts if p["id"] == post_id), None)
        if post:
            self._request(post["channel_id"][3:])
        return post

    def get_post(self, post_id):
        return self.incoming[post_id]

    def patch_post(self, post_id, options):
        post = self._post("edit", post_id)
        if not post:                # так отвечает сервер, если сообщения уже нет
            raise NotEnoughPermissions("нет прав")
        post.update(options)
        return post

    def delete_post(self, post_id):
        post = self._post("delete", post_id)
        if not post:
            raise ResourceNotFound("не найдено")
        self.posts.remove(post)
        return {"status": "OK"}

    # driver.files
    def get_file_metadata(self, fid):
        name, data = self.files[fid]
        return {"extension": name.rsplit(".", 1)[-1], "mime_type": "", "size": len(data)}

    def get_file(self, fid):
        class R:
            content = self.files[fid][1]
        return R()

    def upload_file(self, channel_id, files):
        name, f = files["files"]
        self.uploads.append((name, f.read()))
        return {"file_infos": [{"id": f"up{len(self.uploads)}"}]}

    # удобства тестов
    def to(self, uid):
        """Тексты сообщений, полученных пользователем."""
        return [p.get("message") or p["props"]["attachments"][0].get("text", "")
                for p in self.posts if p["channel_id"] == "dm_" + uid]

    def buttons(self, uid):
        """Кнопки последнего сообщения с кнопками: {надпись: context}."""
        for p in reversed(self.posts):
            if p["channel_id"] == "dm_" + uid and (p.get("props") or {}).get("attachments"):
                return {a["name"]: a["integration"]["context"] for a in p["props"]["attachments"][0]["actions"]}
        return {}


mm = MM()
mm.reset()


class FakeDriver:
    def __init__(self, options):
        self.options = options
        self.users = self.channels = self.posts = self.files = mm
        self.websocket = None

        class C:
            token = "t"
        self.client = C()

    def login(self):
        if mm.login_error:
            raise mm.login_error


mattermostdriver.Driver = FakeDriver


class AI:
    """Ответ зависит от цвета фото: зелёное проходит, красное нет, синее — неразборчиво."""
    def __init__(self):
        self.down = 0
        self.calls = []

    async def verify(self, content, mime):
        import verify
        self.calls.append(mime)
        if self.down:
            self.down -= 1
            raise verify.AIProviderError("шлюз недоступен")
        r, g, b = Image.open(io.BytesIO(content)).convert("RGB").getpixel((5, 5))
        if b > 100:
            raise ValueError("неразборчивый вердикт")
        return (True, "СООТВЕТСТВУЕТ", "") if g > 100 else (False, "НЕ СООТВЕТСТВУЕТ: красное", "красное")
