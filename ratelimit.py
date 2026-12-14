"""
Ограничитель частоты запросов к ИИ-шлюзу (скользящее окно 60с), из mattermost-talk-archiver.

Синхронный и потокобезопасный: acquire() блокирует поток, пока не освободится
слот. Зовётся внутри рабочего потока (verify выполняется через asyncio.to_thread),
поэтому event loop не блокируется. RPM берётся из config.AI_RPM.
"""

import collections
import threading
import time

from config import AI_RPM


class RateLimiter:
    def __init__(self, rpm: int):
        self.rpm = max(1, int(rpm))
        self._lock = threading.Lock()
        self._times = collections.deque()

    def acquire(self):
        while True:
            with self._lock:
                now = time.monotonic()
                while self._times and now - self._times[0] >= 60.0:
                    self._times.popleft()
                if len(self._times) < self.rpm:
                    self._times.append(now)
                    return
                wait = 60.0 - (now - self._times[0]) + 0.01
            time.sleep(min(max(wait, 0.0), 5.0))


_limiter: RateLimiter | None = None
_init = threading.Lock()


def get_limiter() -> RateLimiter:
    global _limiter
    if _limiter is None:
        with _init:
            if _limiter is None:
                _limiter = RateLimiter(AI_RPM)
    return _limiter
