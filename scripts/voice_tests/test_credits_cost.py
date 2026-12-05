"""Кредиты по реальной цене OpenRouter, потолок цены сервера и долгий кэш правил агента (05.12.2026).

Владелец: «ухожу в минус». В логах OpenRouter запросы GPT-5.6 Luna шли через Amazon Bedrock — вдвое дороже
сервера OpenAI ($0.20/$1.20 против $0.10/$0.60 за млн токенов), а кредиты списывались по прайсу OpenAI.
Без сети и без базы: расчёт кредитов, provider.max_price, повтор без потолка, долгий кэш, запись цены в историю.
"""
import asyncio
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.update(HOST_URL="https://t.voksyai.online", DATABASE_URL="sqlite://", PRODUCTION="true",
                  OPENAI_API_KEY="k", OPENROUTER_API_KEY="or-test", JWT_SECRET_KEY="credits-cost-secret-0123456789")
os.environ.pop("OPENROUTER_MAX_PRICE_FACTOR", None)
os.environ.pop("OPENROUTER_SYSTEM_CACHE_TTL", None)
import logging  # noqa: E402
logging.disable(logging.CRITICAL)

import httpx  # noqa: E402

import backend.core.config  # noqa: E402,F401
from backend.services import openrouter_client as orc  # noqa: E402
from backend.services.agent_models import _CREDITS_PER_USD  # noqa: E402
from backend.services.credit_service import CreditService, real_cost_credits, usage_cost_usd  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


LUNA = "openai/gpt-5.6-luna"
DEEPSEEK = "deepseek/deepseek-v4-pro"

# ── 1. цена ответа ──
check("usage.cost читается", usage_cost_usd({"cost": 0.00898}) == 0.00898)
check("нет usage / нет цены / мусор → 0",
      usage_cost_usd(None) == 0 and usage_cost_usd({}) == 0 and usage_cost_usd({"cost": "x"}) == 0
      and usage_cost_usd({"cost": -1}) == 0)
check("реальная цена → кредиты с той же наценкой", abs(real_cost_credits(1.0) - _CREDITS_PER_USD) < 1e-6)

# ── 2. кредиты = больше из «по прайсу» и «по реальной цене» (пара запросов со скриншота владельца) ──
by_table = CreditService.calculate_cost(LUNA, 33736 + 34287, 457 + 121)
by_real = CreditService.calculate_cost(LUNA, 33736 + 34287, 457 + 121, cost_usd=0.00898 + 0.000958)
check("по прайсу пара Luna = 14 кредитов (как было)", by_table == 14, by_table)
check("Bedrock дороже прайса → списываем по реальной цене (19)", by_real == 19, by_real)
cheap = CreditService.calculate_cost(LUNA, 33736, 457, cost_usd=0.0001)
check("кэш дешевле прайса → клиенту не дешевле прайса", cheap == CreditService.calculate_cost(LUNA, 33736, 457), cheap)
check("минимум 1 кредит", CreditService.calculate_cost(LUNA, 1, 1, cost_usd=0) == 1)
check("неизвестная модель → прайс модели по умолчанию, цена учитывается",
      CreditService.calculate_cost("x/unknown", 1000, 100, cost_usd=0.01) == 20)

# ── 3. история: цена запроса пишется в заметку ──


class _Res:
    def __init__(self, v):
        self.v = v

    def scalar_one_or_none(self):
        return self.v


class _User:
    id = "u1"
    credits_balance = 1000


class _DB:
    def __init__(self):
        self.added = []

    def execute(self, *_a, **_k):
        return _Res(_User)

    def add(self, x):
        self.added.append(x)

    def commit(self):
        pass

    def refresh(self, _x):
        pass


db = _DB()
tx = CreditService.charge(db=db, user_id="u1", model_slug=LUNA, prompt_tokens=68023, completion_tokens=578,
                          ref_type="postcall", notes="whatsapp", cost_usd=0.009938)
check("списано 19 кредитов", tx.amount == -19 and _User.credits_balance == 981, (tx.amount, _User.credits_balance))
check("в истории видна себестоимость", "cost $0.009938" in (tx.notes or ""), tx.notes)
_User.credits_balance = 1000
tx = CreditService.charge(db=db, user_id="u1", model_slug=LUNA, prompt_tokens=68023, completion_tokens=578,
                          ref_type="postcall")
check("без цены — как раньше, по прайсу", tx.amount == -14 and not tx.notes, (tx.amount, tx.notes))

# ── 4. потолок цены сервера ──
cap = orc.price_cap(LUNA)
check("Luna: потолок = прайс OpenAI ($0.10/$0.60 за млн)", cap == {"prompt": 0.1, "completion": 0.6}, cap)
check("DeepSeek V4 Pro: потолок = прайс ($0.435/$0.87)",
      orc.price_cap(DEEPSEEK) == {"prompt": 0.435, "completion": 0.87}, orc.price_cap(DEEPSEEK))
check("Anthropic, неизвестная и бесплатная модель — без потолка",
      orc.price_cap("anthropic/claude-sonnet-4.6") is None and orc.price_cap("x/unknown") is None
      and orc.price_cap("nvidia/nemotron-3-ultra-550b-a55b:free") is None)
prefs = orc.provider_prefs(LUNA, tools=True)
check("с инструментами: быстрый сервер, но не дороже прайса",
      prefs == {"sort": "latency", "max_price": {"prompt": 0.1, "completion": 0.6}}, prefs)
check("без инструментов: только потолок", orc.provider_prefs(LUNA, tools=False) == {"max_price": cap})
saved = orc.MAX_PRICE_FACTOR
orc.MAX_PRICE_FACTOR = 0
check("OPENROUTER_MAX_PRICE_FACTOR=0 — как раньше, без потолка",
      orc.provider_prefs(LUNA, tools=True) == {"sort": "latency"})
orc.MAX_PRICE_FACTOR = 1.5
check("множитель потолка", orc.price_cap(DEEPSEEK) == {"prompt": 0.6525, "completion": 1.305}, orc.price_cap(DEEPSEEK))
orc.MAX_PRICE_FACTOR = saved

# ── 5. запрос: повтор без потолка, долгий кэш ──


class _Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body or {}
        self.request = httpx.Request("POST", orc.OPENROUTER_API_URL)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("x", request=self.request, response=self)


OK = {"choices": [{"message": {"content": "ok"}}], "provider": "OpenAI",
      "usage": {"prompt_tokens": 10, "completion_tokens": 2, "cost": 0.000001}}


class _Client:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    async def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"payload": __import__("copy").deepcopy(json), "timeout": timeout})
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def run(script, model, messages, tools=None):
    client = _Client(script)
    saved_client, saved_sleep = orc._shared_client, orc.asyncio.sleep
    orc._shared_client = lambda: client

    async def no_sleep(_s):
        return None
    orc.asyncio.sleep = no_sleep
    try:
        try:
            out = asyncio.run(orc.OpenRouterClient().chat_completion(model, messages, tools=tools))
        except Exception as e:  # noqa: BLE001
            out = e
    finally:
        orc._shared_client, orc.asyncio.sleep = saved_client, saved_sleep
    return out, client.calls


SYSTEM = "Правила агента. " * 300   # > 2000 символов — как настоящий промпт оркестратора
MSGS = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": "Здравствуйте"}]
TOOLS = [{"type": "function", "function": {"name": "whatsapp_send_message", "parameters": {}}}]

out, calls = run([_Resp(200, OK)], LUNA, MSGS, TOOLS)
p = calls[0]["payload"]
check("Luna: потолок цены в запросе", p.get("provider", {}).get("max_price") == cap, p.get("provider"))
check("Luna: точка долгого кэша на правилах агента (12 ч)",
      isinstance(p["messages"][0]["content"], list)
      and p["messages"][0]["content"][0].get("prompt_cache_breakpoint") == {"mode": "explicit", "ttl": "12h"}
      and p["messages"][0]["content"][0]["text"] == SYSTEM, p["messages"][0]["content"][0].keys())
check("Luna: ключ кэша по содержимому правил", str(p.get("prompt_cache_key", "")).startswith("vx-"))
check("исходные сообщения оркестратора не изменены", isinstance(MSGS[0]["content"], str))
check("попытка с потолком ждёт не дольше 40 с", calls[0]["timeout"] == 40.0, calls[0]["timeout"])
_, calls2 = run([_Resp(200, OK)], LUNA, MSGS, TOOLS)
check("тот же агент — тот же ключ кэша", calls2[0]["payload"]["prompt_cache_key"] == p["prompt_cache_key"])
_, calls3 = run([_Resp(200, OK)], LUNA, [{"role": "system", "content": SYSTEM + "другой"}, MSGS[1]], TOOLS)
check("другие правила — другой ключ", calls3[0]["payload"]["prompt_cache_key"] != p["prompt_cache_key"])

out, calls = run([_Resp(200, OK)], DEEPSEEK, MSGS, TOOLS)
p = calls[0]["payload"]
check("DeepSeek: долгого кэша нет (только OpenAI GPT-5.6+)",
      "prompt_cache_key" not in p and isinstance(p["messages"][0]["content"], str))
check("DeepSeek: потолок цены есть", p["provider"]["max_price"] == {"prompt": 0.435, "completion": 0.87})

out, calls = run([_Resp(404, {"error": {"message": "No endpoints found"}}), _Resp(200, OK)], DEEPSEEK, MSGS, TOOLS)
check("в эту цену никто не ответил → сразу повтор без потолка", isinstance(out, dict) and len(calls) == 2,
      type(out).__name__)
check("повтор: потолка нет, «быстрый сервер» остался",
      calls[1]["payload"].get("provider") == {"sort": "latency"} and calls[1]["timeout"] == 90.0,
      calls[1]["payload"].get("provider"))

out, calls = run([_Resp(429), _Resp(200, OK)], DEEPSEEK, MSGS, TOOLS)
check("429 дешёвого сервера → повтор без потолка", isinstance(out, dict) and "max_price" not in
      (calls[1]["payload"].get("provider") or {}))

out, calls = run([httpx.ReadTimeout("slow"), _Resp(200, OK)], LUNA, MSGS, TOOLS)
check("дешёвый сервер не ответил за 40 с → обычный сервер",
      isinstance(out, dict) and "max_price" not in (calls[1]["payload"].get("provider") or {}))

out, calls = run([_Resp(400, {"error": "unknown field prompt_cache_breakpoint"}), _Resp(200, OK)], LUNA, MSGS, TOOLS)
second = calls[1]["payload"]
check("400 на поле кэша → повтор без долгого кэша, потолок остаётся",
      isinstance(out, dict) and "prompt_cache_key" not in second
      and second["messages"][0]["content"] == SYSTEM and "max_price" in second["provider"],
      json.dumps(second.get("provider")))

out, calls = run([_Resp(500)] * 6, DEEPSEEK, MSGS, TOOLS)
check("сбой не превращается в бесконечные повторы", isinstance(out, Exception) and len(calls) <= 4, len(calls))

short = [{"role": "system", "content": "коротко"}, MSGS[1]]
_, calls = run([_Resp(200, OK)], LUNA, short, TOOLS)
check("короткие правила (< 1024 токенов) — без долгого кэша", "prompt_cache_key" not in calls[0]["payload"])
_, calls = run([_Resp(200, OK)], "anthropic/claude-sonnet-4.6", MSGS, TOOLS)
check("Anthropic: без потолка и без сортировки (у него свой кэш)", "provider" not in calls[0]["payload"])

print(f"\nИТОГО: провалов {failures}")
sys.exit(1 if failures else 0)
