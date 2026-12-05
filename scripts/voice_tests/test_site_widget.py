"""«Голос на сайте» (04.12.2026): виджет для сайта клиента у агента Старта и Profi.

Без сети и без БД. Посетитель сайта говорит с голосом агента через /static/widget.js и
/ws/eleven/<карточка голоса агента>; раньше код для сайта был только у отдельных «Голосовых
ассистентов» (карточки агентов там скрыты), и у агента его негде было взять.
- общий модуль js/site-voice-widget.js подключён на agent.html и start-bot.html, есть раздел;
- код содержит widget.js, карточку, data-server, /ws/eleven/, позицию;
- сервер отдаёт widget.js и страницу проверки без X-Frame-Options на скрипте, сокет /ws/eleven/{id};
- карточка агента в виджете получает знания агента (handler_eleven._apply_agent_knowledge);
- клиент не видит названий провайдеров на странице проверки.
Браузерная проверка (виджет на чужом домене подключается и шлёт звук) — вручную Playwright.
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


def read(p):
    with open(os.path.join(ROOT, p), encoding="utf-8") as f:
        return f.read()


mod = read("backend/static/js/site-voice-widget.js")
check("модуль: window.VoksySiteWidget с mount и code", "window.VoksySiteWidget = { mount: mount, code: code }" in mod)
for frag in ("/static/widget.js", "data-assistantId=", "data-server=", 'data-ws-path="/ws/eleven/"', "data-position=", "async></"):
    check(f"код для сайта содержит {frag}", frag in mod)
check("проверка открывает страницу теста с карточкой", "/static/eleven-test.html?id=" in mod)

agent_html = read("backend/static/agent.html")
check("Profi: пункт «Голос на сайте» в настройках", 'data-section="site-widget"' in agent_html and "Голос на сайте" in agent_html)
check("Profi: контейнер раздела", 'id="i-site-widget"' in agent_html)
check("Profi: модуль подключён до init.js",
      0 < agent_html.find("/static/js/site-voice-widget.js") < agent_html.find("/static/agent/init.js"))
iv = read("backend/static/agent/instructions-voice.js")
check("Profi: раздел монтирует виджет с карточкой голоса агента",
      "name === 'site-widget'" in iv and "agentData.eleven_assistant_id" in iv)

bot_html = read("backend/static/start-bot.html")
check("Старт: модуль подключён до bot.js",
      0 < bot_html.find("/static/js/site-voice-widget.js") < bot_html.find("/static/start/bot.js"))
bot = read("backend/static/start/bot.js")
check("Старт: раздел в меню, на странице и в загрузке",
      "['s-widget', 'globe', 'Голос на сайте']" in bot and "sec('s-widget'" in bot and "'s-widget': loadWidget" in bot)
check("Старт: виджет с карточкой голоса бота", "A.eleven_assistant_id" in bot and "function loadWidget" in bot)
check("Старт: ссылка #widget открывает раздел", "widget: 's-widget'" in bot)

ws = read("backend/api/eleven_ws.py")
check("сервер: сокет /ws/eleven/{assistant_id}", '@router.websocket("/ws/eleven/{assistant_id}")' in ws)
he = read("backend/websockets/handler_eleven.py")
check("виджет: карточка агента получает знания агента (не телефон)",
      re.search(r"if not getattr\(assistant, \"telephony_mode\", False\):\s+_apply_agent_knowledge\(db, assistant\)", he) is not None)
check("виджет: выключенная карточка не говорит", "assistant_inactive" in he)
check("виджет: пустой кошелёк — разговор не начинается", "WALLET_EMPTY" in he)

wj = read("backend/static/widget.js")
check("widget.js: ошибка без старого бренда", "WellcomeAI Widget Error" not in wj)
test_page = read("backend/static/eleven-test.html")
for word in ("Scribe", "OpenAI", "ElevenLabs", "connection_status", "input.transcription"):
    check(f"страница проверки без «{word}»", word not in test_page)
check("страница проверки показывает полный код с /ws/eleven/", 'data-ws-path="/ws/eleven/"' in test_page and "data-server" in test_page)

# Отдача статики: скрипт и страница проверки доступны (без БД)
try:
    os.environ.setdefault("DATABASE_URL", "postgresql://u:p@127.0.0.1:1/none")
    os.environ.update(HOST_URL="https://t.voksyai.online", PRODUCTION="true", OPENAI_API_KEY="k",
                      JWT_SECRET_KEY="site-widget-test-secret-0123456789")
    import logging
    logging.disable(logging.CRITICAL)
    import warnings
    warnings.filterwarnings("ignore")
    import backend.core.config  # noqa: F401
    from fastapi.testclient import TestClient
    import app as app_module

    cl = TestClient(app_module.app, raise_server_exceptions=False)
    r = cl.get("/static/widget.js")
    check("сервер отдаёт /static/widget.js", r.status_code == 200 and "VoksySiteWidget" not in r.text and "WS_PATH" in r.text,
          str(r.status_code))
    check("widget.js можно грузить с чужого сайта (без X-Frame-Options)", "x-frame-options" not in {k.lower() for k in r.headers})
    r = cl.get("/static/js/site-voice-widget.js")
    check("сервер отдаёт модуль кабинета", r.status_code == 200, str(r.status_code))
    r = cl.get("/static/eleven-test.html?id=11111111-2222-3333-4444-555555555555")
    check("сервер отдаёт страницу проверки", r.status_code == 200, str(r.status_code))
except ModuleNotFoundError as e:
    print(f"SKIP отдача статики: нет зависимости {e.name}")

print(f"\nПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
