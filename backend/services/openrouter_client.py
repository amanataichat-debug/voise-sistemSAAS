"""
OpenRouter API client for Voksy AI Agent orchestrator.
Uses system API key from settings.OPENROUTER_API_KEY.
"""
import asyncio
import json
import time
from typing import Optional, List, Dict, Any, AsyncIterator
import httpx
from backend.core.config import settings
from backend.core.logging import get_logger

logger = get_logger(__name__)

OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"


def _is_anthropic_model(model: str) -> bool:
    return (model or "").lower().startswith("anthropic/")


def _with_cache_control(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Расставить маркеры prompt-кэширования для Anthropic-моделей.

    OpenAI/DeepSeek/Gemini кэшируют префикс автоматически, Anthropic требует
    явные breakpoint'ы cache_control (OpenRouter прокидывает их как есть).
    Ставим два: на system (кэширует tools + system — статичную часть) и на
    последнее сообщение (кэширует растущую историю внутри цикла tool calls).

    Возвращает копию списка — исходные messages оркестратора не мутируются.
    """
    prepared = [dict(m) for m in messages]

    def _mark(msg: Dict[str, Any]) -> bool:
        content = msg.get("content")
        if isinstance(content, str):
            if not content:
                return False
            msg["content"] = [{
                "type": "text",
                "text": content,
                "cache_control": {"type": "ephemeral"},
            }]
            return True
        if isinstance(content, list) and content and isinstance(content[-1], dict):
            new_content = list(content)
            last = dict(new_content[-1])
            last["cache_control"] = {"type": "ephemeral"}
            new_content[-1] = last
            msg["content"] = new_content
            return True
        return False

    for msg in prepared:
        if msg.get("role") == "system":
            _mark(msg)
            break

    for msg in reversed(prepared):
        if msg.get("role") != "system" and _mark(msg):
            break

    return prepared


def _log_usage(model: str, usage: Optional[Dict[str, Any]], provider: Optional[str] = None,
               elapsed: Optional[float] = None) -> None:
    """Лог фактического расхода токенов, включая попадание в кэш провайдера, сервер и цену запроса."""
    if not usage:
        return
    details = usage.get("prompt_tokens_details") or {}
    cached = int(details.get("cached_tokens", 0) or 0)
    prompt = int(usage.get("prompt_tokens", 0) or 0)
    hit = f"{cached * 100 // prompt}%" if prompt and cached else "0%"
    cost = usage.get("cost")
    logger.info(
        f"[OPENROUTER] usage {model}: prompt={prompt} (cached={cached}, hit={hit}), "
        f"completion={int(usage.get('completion_tokens', 0) or 0)}"
        + (f", provider={provider}" if provider else "")
        + (f", cost=${float(cost):.6f}" if isinstance(cost, (int, float)) else "")
        + (f", {elapsed:.1f}s" if elapsed is not None else "")
    )


RETRY_DELAYS = (1.5, 4.0)

# 01.12.2026, «бот в WhatsApp отвечает минутами»: разбор переписки — несколько вызовов модели подряд, и каждый
# открывал новое TLS-соединение, а OpenRouter выбирал провайдера по цене. Теперь вызовы с инструментами идут
# к самому быстрому провайдеру модели (provider.sort, OPENROUTER_PROVIDER_SORT=latency; пусто — как раньше),
# соединение держится тёплым (один клиент httpx на event loop).
import os as _os
import weakref as _weakref
PROVIDER_SORT = (_os.getenv("OPENROUTER_PROVIDER_SORT", "latency") or "").strip().lower()
_CLIENTS: "_weakref.WeakKeyDictionary" = _weakref.WeakKeyDictionary()


def _shared_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    c = _CLIENTS.get(loop)
    if c is None or c.is_closed:
        c = httpx.AsyncClient(timeout=90.0, limits=httpx.Limits(max_keepalive_connections=20, keepalive_expiry=120))
        _CLIENTS[loop] = c
    return c
RETRY_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504, 520, 522, 524}

# 05.12.2026, «ухожу в минус»: provider.sort=latency отправлял запрос на самый быстрый сервер модели, какой бы
# дорогой он ни был. GPT-5.6 Luna: OpenAI $0.10/$0.60 за млн токенов, Amazon Bedrock / Azure $0.20/$1.20,
# OpenAI priority $0.40/$2.40; DeepSeek V4 Pro: Baidu $0.25/$0.50, Azure $1.91/$3.83 — а с клиента кредиты
# списывались по прайсу (agent_models). Теперь потолок цены (provider.max_price, $ за млн токенов, документация
# OpenRouter «provider-selection → Max Price») = прайс модели × OPENROUTER_MAX_PRICE_FACTOR (по умолчанию 1.0;
# 0 — без потолка, как раньше): быстрый сервер выбирается только среди тех, что не дороже прайса. Ни один не
# уложился или сервер ответил ошибкой — следующая попытка уже без потолка: бот не должен молчать из-за цены.
try:
    MAX_PRICE_FACTOR = float(_os.getenv("OPENROUTER_MAX_PRICE_FACTOR", "1.0") or 0)
except ValueError:
    MAX_PRICE_FACTOR = 1.0
RELAX_STATUSES = RETRY_STATUSES | {400, 402, 403, 404}
# Самый дешёвый сервер часто — «flex»-режим (OpenAI flex у GPT-5.6 Luna): вдвое дешевле, но может отвечать
# медленнее. Попытка с потолком ждёт не дольше этого, дальше — повтор без потолка на обычном сервере.
try:
    CAPPED_TIMEOUT = float(_os.getenv("OPENROUTER_CAPPED_TIMEOUT", "40") or 40)
except ValueError:
    CAPPED_TIMEOUT = 40.0


def price_cap(model: str) -> Optional[Dict[str, float]]:
    """Потолок provider.max_price для модели из прайса (`agent_models`); None — без потолка."""
    if MAX_PRICE_FACTOR <= 0 or _is_anthropic_model(model):
        return None
    try:
        from backend.services.agent_models import ORCHESTRATOR_MODELS, resolve_slug
    except Exception:
        return None
    slug = resolve_slug(model or "")
    row = next((m for m in ORCHESTRATOR_MODELS if m.get("slug") == slug), None)
    if not row:
        return None
    usd_in = float(row.get("usd_per_1k_in") or 0) * 1000 * MAX_PRICE_FACTOR
    usd_out = float(row.get("usd_per_1k_out") or 0) * 1000 * MAX_PRICE_FACTOR
    if usd_in <= 0 or usd_out <= 0:  # бесплатная модель / нет цены — потолок не ставим
        return None
    return {"prompt": round(usd_in, 6), "completion": round(usd_out, 6)}


# Долгий кэш правил агента (05.12.2026). GPT-5.6 и новее у OpenAI: запись в кэш стоит 1,25× цены входа, чтение —
# 0,1×, а автоматический кэш живёт минуты — у бизнеса, которому пишут раз в полчаса, почти каждое сообщение
# клиента платило полную запись ~34 тыс. токенов. Системное сообщение (правила + инструменты агента) у одного
# агента одинаково для всех клиентов, поэтому ставим на него точку кэша с TTL 12 ч (запись 2,5× — один раз,
# дальше чтение 0,1×) и prompt_cache_key по его содержимому (тот же сервер и кэш). Документация OpenRouter:
# guides/best-practices/prompt-caching → «Explicit prompt caching». Не принято (4xx) — повтор без этих полей.
LONG_CACHE_TTL = (_os.getenv("OPENROUTER_SYSTEM_CACHE_TTL", "12h") or "").strip().lower()
LONG_CACHE_MODELS = tuple(
    m.strip().lower() for m in (_os.getenv("OPENROUTER_LONG_CACHE_MODELS", "openai/gpt-5.6,openai/gpt-6") or "").split(",")
    if m.strip()
)


def supports_long_cache(model: str) -> bool:
    if LONG_CACHE_TTL not in ("12h", "30m"):
        return False
    m = (model or "").lower()
    return any(m.startswith(prefix) for prefix in LONG_CACHE_MODELS)


def with_long_cache(payload: Dict[str, Any]) -> bool:
    """Поставить точку долгого кэша на системное сообщение. True — поставили."""
    messages = payload.get("messages") or []
    if not messages or not isinstance(messages[0], dict) or messages[0].get("role") != "system":
        return False
    text = messages[0].get("content")
    if not isinstance(text, str) or len(text) < 2000:  # меньше 1024 токенов OpenAI не кэширует
        return False
    import hashlib
    first = dict(messages[0])
    first["content"] = [{"type": "text", "text": text,
                         "prompt_cache_breakpoint": {"mode": "explicit", "ttl": LONG_CACHE_TTL}}]
    payload["messages"] = [first] + list(messages[1:])
    payload["prompt_cache_key"] = "vx-" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:20]
    return True


def drop_long_cache(payload: Dict[str, Any], model: str) -> bool:
    """Убрать долгий кэш из запроса (провайдер его не принял). True — было что убрать."""
    if "prompt_cache_key" not in payload:
        return False
    payload.pop("prompt_cache_key", None)
    messages = payload.get("messages") or []
    if messages and isinstance(messages[0].get("content"), list):
        block = messages[0]["content"][0] if messages[0]["content"] else {}
        first = dict(messages[0])
        first["content"] = block.get("text", "") if isinstance(block, dict) else ""
        payload["messages"] = [first] + list(messages[1:])
    logger.warning(f"[OPENROUTER] {model}: долгий кэш не принят — повтор без него")
    return True


def provider_prefs(model: str, *, tools: bool, capped: bool = True) -> Optional[Dict[str, Any]]:
    """Настройки provider для запроса: быстрый сервер (только с инструментами) + потолок цены."""
    prefs: Dict[str, Any] = {}
    if tools and PROVIDER_SORT in ("latency", "throughput", "price") and not _is_anthropic_model(model):
        prefs["sort"] = PROVIDER_SORT
    cap = price_cap(model) if capped else None
    if cap:
        prefs["max_price"] = cap
    return prefs or None


def _relax_price_cap(payload: Dict[str, Any], model: str, response) -> bool:
    """
    Убрать потолок цены из запроса после неудачной попытки. True — потолок был и снят (надо повторить).
    Ошибка 4xx/5xx при потолке значит: в эту цену сейчас никто не отвечает (или единственный дешёвый сервер
    сбоит) — отвечать клиенту важнее, чем сэкономить на этом запросе.
    """
    prefs = payload.get("provider")
    if not isinstance(prefs, dict) or "max_price" not in prefs:
        return False
    rest = {k: v for k, v in prefs.items() if k != "max_price"}
    if rest:
        payload["provider"] = rest
    else:
        payload.pop("provider", None)
    logger.warning(f"[OPENROUTER] {model}: {getattr(response, 'status_code', 'таймаут')} при потолке цены "
                   f"{prefs.get('max_price')} — повтор без потолка")
    return True


class OpenRouterClient:
    def __init__(self):
        self.api_key = settings.OPENROUTER_API_KEY
        if not self.api_key:
            logger.warning("[OPENROUTER] OPENROUTER_API_KEY not set in env!")

    async def chat_completion(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict]] = None,
        tool_choice: Optional[str] = "auto",
        temperature: float = 0.7,
        max_tokens: int = 4000,
        timeout: float = 90.0,
        extra_payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Returns full response dict from OpenRouter.
        Raises Exception on error.
        extra_payload — дополнительные поля запроса (например plugins для PDF).
        """
        if not self.api_key:
            raise ValueError("OPENROUTER_API_KEY not configured")

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://voksyai.online",
            "X-Title": "Voksy AI Agent",
        }

        if _is_anthropic_model(model):
            messages = _with_cache_control(messages)

        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            # Детальный usage (в т.ч. cached_tokens) для контроля кэша промпта.
            "usage": {"include": True},
        }

        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice
        prefs = provider_prefs(model, tools=bool(tools))
        if prefs:
            payload["provider"] = prefs
        if supports_long_cache(model):
            with_long_cache(payload)
        if extra_payload:
            payload.update(extra_payload)

        # Повтор на временных сбоях (ветка 1111-clean-system): один 429/5xx, обрыв сети или пустой ответ
        # провайдера раньше оставлял клиента в мессенджере без ответа.
        last_error: Optional[Exception] = None
        attempt = 0
        while attempt <= len(RETRY_DELAYS):
            if attempt:
                await asyncio.sleep(RETRY_DELAYS[attempt - 1])
            capped = "max_price" in (payload.get("provider") or {})
            started = time.monotonic()
            try:
                response = await _shared_client().post(
                    OPENROUTER_API_URL, json=payload, headers=headers,
                    timeout=min(timeout, CAPPED_TIMEOUT) if capped else timeout,
                )
                if response.status_code in (400, 422) and drop_long_cache(payload, model):
                    continue  # поле долгого кэша не принято — ещё раз без него (попытка не считается)
                if response.status_code in RELAX_STATUSES and _relax_price_cap(payload, model, response):
                    continue  # сразу ещё раз, уже без потолка цены (попытка не считается)
                if response.status_code in RETRY_STATUSES:
                    last_error = httpx.HTTPStatusError(f"OpenRouter {response.status_code}",
                                                       request=response.request, response=response)
                    logger.warning(f"[OPENROUTER] {model}: {response.status_code}, попытка {attempt + 1}")
                    attempt += 1
                    continue
                response.raise_for_status()
                data = response.json()
                if not data.get("choices"):
                    last_error = RuntimeError(f"OpenRouter: ответ без choices: {str(data.get('error') or data)[:200]}")
                    logger.warning(f"[OPENROUTER] {model}: пустой ответ, попытка {attempt + 1}")
                    attempt += 1
                    continue
                _log_usage(model, data.get("usage"), data.get("provider"), time.monotonic() - started)
                return data
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last_error = e
                logger.warning(f"[OPENROUTER] {model}: сеть ({type(e).__name__}), попытка {attempt + 1}")
                if capped and _relax_price_cap(payload, model, None):
                    continue  # дешёвый сервер не ответил вовремя — сразу на обычный
                attempt += 1
        raise last_error or RuntimeError("OpenRouter: запрос не выполнен")

    async def chat_completion_stream(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict]] = None,
        tool_choice: Optional[str] = "auto",
        temperature: float = 0.7,
        max_tokens: int = 4000,
        timeout: float = 90.0,
    ) -> AsyncIterator[Dict[str, Any]]:
        """
        Streaming version of chat_completion. Async-generator that yields raw
        SSE chunk dicts from OpenRouter (`{"choices":[{"delta":{...},"finish_reason":...}], "usage":...}`).

        Reconstruction of tool_calls from delta fragments is the caller's job —
        this client stays thin and just parses/forwards chunks.

        Raises on network/HTTP errors (caught by the orchestrator).
        """
        if not self.api_key:
            raise ValueError("OPENROUTER_API_KEY not configured")

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://voksyai.online",
            "X-Title": "Voksy AI Agent",
        }

        if _is_anthropic_model(model):
            messages = _with_cache_control(messages)

        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
            # OpenRouter returns usage in the final chunk when this is set.
            "usage": {"include": True},
        }

        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice
        # Стрим (чат владельца) — обычная маршрутизация OpenRouter, но с тем же потолком цены.
        prefs = provider_prefs(model, tools=False)
        if prefs:
            payload["provider"] = prefs

        async with httpx.AsyncClient(timeout=timeout) as client:
            resp_cm = client.stream("POST", OPENROUTER_API_URL, json=payload, headers=headers)
            resp = await resp_cm.__aenter__()
            if resp.status_code in RELAX_STATUSES and _relax_price_cap(payload, model, resp):
                # Ни одного сервера не дороже прайса (или он ответил ошибкой) — ещё раз без потолка.
                await resp_cm.__aexit__(None, None, None)
                resp_cm = client.stream("POST", OPENROUTER_API_URL, json=payload, headers=headers)
                resp = await resp_cm.__aenter__()
            try:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    line = line.strip()
                    if not line:
                        continue
                    # OpenRouter keep-alive comments (e.g. ": OPENROUTER PROCESSING")
                    if line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data = line[len("data:"):].strip()
                    if data == "[DONE]":
                        return
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError as e:
                        logger.warning(f"[OPENROUTER] Stream JSON parse error: {e} | line: {data[:200]}")
                        continue
                    if chunk.get("usage"):
                        _log_usage(model, chunk.get("usage"), chunk.get("provider"))
                    yield chunk
            finally:
                await resp_cm.__aexit__(None, None, None)


_client: Optional[OpenRouterClient] = None


def get_openrouter_client() -> OpenRouterClient:
    global _client
    if _client is None:
        _client = OpenRouterClient()
    return _client
