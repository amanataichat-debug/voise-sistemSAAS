"""
WidgetGuard — сторож голосового разговора в ВИДЖЕТЕ (сайт клиента, тест агента в кабинете).

Аудит 05.12.2026: у телефона есть сторож (api/sip_gateway._call_watchdog: предел длины и «на линии
давно никто не говорит»), а у виджета не было ничего. Виджет шлёт микрофон непрерывно, GPT-Live и Gemini
считают минуты, пока сокет открыт, — забытая вкладка с открытым виджетом стоила ≈ $3 в час (кошелёк
владельца, а у бесплатных аккаунтов — платформа), и никто этого не видел.

Обёртка над браузерным сокетом: всё пропускает как есть, по отправляемым событиям хендлера (та же
стенограмма, что у телефона — services/call_transcript.CallTranscript) видит, когда кто-то говорил, и
закрывает разговор:
  • дольше WIDGET_MAX_SECONDS (900 с = 15 мин);
  • никто не сказал ни слова WIDGET_IDLE_SECONDS (120 с).
0 — выключить предел. Телефон сюда не попадает (у него свой сторож).
"""

import asyncio
import json
import os
import time
from typing import Any, Optional

from backend.core.logging import get_logger
from backend.services.call_transcript import CallTranscript
from backend.websockets.call_log import CallLogRecorder

logger = get_logger(__name__)


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, str(default)) or 0))
    except ValueError:
        return default


WIDGET_MAX_SECONDS = _env_int("WIDGET_MAX_SECONDS", 900)
WIDGET_IDLE_SECONDS = _env_int("WIDGET_IDLE_SECONDS", 120)
CHECK_SEC = 5

TIME_MESSAGE = "Разговор длился слишком долго и завершён. Нажмите на кнопку, чтобы начать новый."
IDLE_MESSAGE = "Разговор завершён: долго никто не говорил. Нажмите на кнопку, чтобы начать снова."


class WidgetGuard:
    """Прозрачная обёртка сокета виджета со сторожем длины и тишины."""

    def __init__(self, websocket: Any, label: str = "") -> None:
        self._ws = websocket
        self._label = label
        self._transcript = CallTranscript()
        self._started = time.monotonic()
        self._task: Optional[asyncio.Task] = None
        self.closed_reason: Optional[str] = None

    # всё, чего нет здесь (receive_*, close, client_state, headers, …), — у настоящего сокета
    def __getattr__(self, name: str) -> Any:
        return getattr(self._ws, name)

    def _observe(self, data: Any) -> None:
        if isinstance(data, dict):
            try:
                self._transcript.on_event(data)
            except Exception:
                pass

    async def send_json(self, data: Any, *args: Any, **kwargs: Any) -> Any:
        self._observe(data)
        return await self._ws.send_json(data, *args, **kwargs)

    async def send_text(self, data: str, *args: Any, **kwargs: Any) -> Any:
        if isinstance(data, str) and data.startswith("{") and ("transcri" in data or "response.text" in data):
            try:
                self._observe(json.loads(data))
            except (ValueError, TypeError):
                pass
        return await self._ws.send_text(data, *args, **kwargs)

    # ------------------------------------------------------------------ сторож
    def start(self) -> None:
        if (WIDGET_MAX_SECONDS or WIDGET_IDLE_SECONDS) and self._task is None:
            self._started = time.monotonic()
            self._transcript.last_activity_at = time.time()
            self._task = asyncio.create_task(self._watch())

    def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()

    def reason_now(self) -> Optional[str]:
        """'time' | 'idle' | None — пора ли закрывать разговор."""
        if WIDGET_MAX_SECONDS and time.monotonic() - self._started >= WIDGET_MAX_SECONDS:
            return "time"
        if WIDGET_IDLE_SECONDS and time.time() - self._transcript.last_activity_at >= WIDGET_IDLE_SECONDS:
            return "idle"
        return None

    async def _watch(self) -> None:
        try:
            while True:
                await asyncio.sleep(CHECK_SEC)
                reason = self.reason_now()
                if reason is None:
                    continue
                self.closed_reason = reason
                elapsed = time.monotonic() - self._started
                text = (f"Виджет: разговор длится {elapsed:.0f} с — предел {WIDGET_MAX_SECONDS} с, завершён"
                        if reason == "time" else
                        f"Виджет: {WIDGET_IDLE_SECONDS} с никто не говорил — разговор завершён, чтобы не платить "
                        "за открытую вкладку")
                log = CallLogRecorder.current()
                if log is not None:
                    log.add("session", text, level="warning")
                logger.warning(f"[WIDGET-GUARD] {self._label}: {text}")
                try:
                    await self._ws.send_json({"type": "error", "error": {
                        "code": "SESSION_TIME_LIMIT" if reason == "time" else "SESSION_IDLE",
                        "message": TIME_MESSAGE if reason == "time" else IDLE_MESSAGE}})
                except Exception:
                    pass
                try:
                    await self._ws.close(code=1000)
                except Exception:
                    pass
                return
        except asyncio.CancelledError:
            pass
