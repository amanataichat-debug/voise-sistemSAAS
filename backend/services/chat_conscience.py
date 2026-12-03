"""
«Сознание» агента в переписке (ветка 1111-chat-live, 11.11.2026).

Владелец о живых чатах WhatsApp: агент звучит как бот. Клиент сказал «после 18:00
позвоните» — агент переспрашивает «будет удобно в 18:00 (Бишкек)?» и ставит звонок
на завтра; клиент «я на работе / поговорю с менеджером» — агент в каждом сообщении
снова «сегодня после работы или завтра?»; согласие на звонок — «точно сейчас?».

Три части, общие для всех агентов платформы (не шаблон одного владельца):

1. CHAT_MIND — как думать перед ответом. Принципы, а не готовые фразы: модель сама
   подбирает слова, но понимает, на каком шаге разговор.
2. situation() — разбор переписки КОДОМ перед ответом: последнее сообщение клиента,
   согласие на звонок, названное время, отказ «не сейчас», сколько раз агент уже
   предлагал созвон, какие вопросы уже задавал. Модель получает это готовым
   выводом («клиент согласился, время 18:00 — сделай, не переспрашивай»), а не
   догадывается сама по длинной хронологии.
3. send_refusal() — проверка в коде перед отправкой: тот же вопрос второй раз,
   «вам удобно?» после согласия, повторное предложение созвона клиенту, который
   ушёл от ответа. Отказ объясняет модели, что сделать вместо этого.

Без БД и сети: на вход — строки треда (direction, body, sent_by, sent_at/created_at).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import List, Optional

CHAT_MIND = """
   КАК ТЫ ДУМАЕШЬ И ПИШЕШЬ В ПЕРЕПИСКЕ (главнее похожих пунктов инструкции владельца):
   Ты живой продавец этой компании в мессенджере, не бот и не анкета. Перед ответом
   прочитай переписку и РАЗБОР ПЕРЕПИСКИ ниже и пойми: что человек сейчас сказал, чего
   хочет, о чём вы уже договорились. Ответь именно на это, своими словами, как толковый
   менеджер, которому не всё равно. Слова подбирай сам, заготовок нет.
   - Спросил — ответь по сути в этом же сообщении. Созвон не замена ответу.
   - Согласился или назвал время — вопрос решён. Сделай (задача на звонок, звонок,
     отправка) и подтверди одной короткой фразой. Не переспрашивай «вам удобно?»,
     «точно сейчас?» и не пересказывай его слова обратно.
   - Занят, «подумаю», «посоветуюсь», «поговорю с …», «спасибо, понятно» — отпусти
     по-человечески одной фразой. Нового предложения и вопроса в этом сообщении нет.
     Давление сливает клиента.
   - Созвон или демо предлагай один раз. Снова — только по новому поводу: клиент сам
     вернулся к теме или спросил то, что проще показать голосом.
   - Не задавай вопрос, который уже задавал. Вопросов в сообщении ноль или один. О деле
     клиента спрашивай только то, без чего не ответишь ему, по ходу, не допросом.
   - Пиши разными словами: не повторяй свои прошлые фразы и концовки.
   - Длина и тон — как у собеседника: коротко написал — коротко ответь.
   - Время: «в 18:00», «сегодня после шести», «завтра в 10». Без часового пояса,
     без «по Бишкеку», без скобок — вы с клиентом в одной стране.
   - Оформление: без скобок, тире, звёздочек и решёток. Цены и тарифы — столбцом,
     каждая позиция с новой строки «Название: цена», например:
     Базовый: 1 990 сом в месяц
     Расширенный: 7 500 сом в месяц"""

# «Агент сам звонит только один раз» (call_policy.silence_only, 03.12.2026). Правила переписки выше писались под
# агента, который звонит сам: «предложи, что позвонишь», «подробности — на звонке». В этом режиме звонка по
# решению агента нет — консультировать приходится текстом, а созвон предлагать нечем. Пункты заменяются
# (agent_orchestrator → silence_only_rules), текст нейтральный — у агентов любых клиентов платформы.
SILENCE_SHORT_RULE = (
    "   - КОРОТКО И ПО ДЕЛУ: обычно 1–3 строки. Спросил, как это работает, что входит, подойдёт ли\n"
    "     ему — объясни сам здесь, под его дело: до 5–6 коротких строк, что увидит его клиент и что\n"
    "     получит он сам. Не откладывай ответ «на созвон». Не перечисляй все возможности подряд и не\n"
    "     пиши простыню: хочет почитать больше — ссылка или файл.\n"
)
SILENCE_CALL_RULE = (
    "   - ЗВОНКИ: по своему решению ты клиенту не звонишь и созвон не навязываешь. Предложить короткий\n"
    "     созвон можно, только если так написано в инструкции владельца, и один раз. Клиент САМ просит\n"
    "     позвонить, согласился на созвон или назвал время — позвони ОДИН раз: «сейчас» —\n"
    "     trigger_immediate_call, на его время — create_agent_task ровно на это время, и подтверди одной\n"
    "     фразой. «Я сам позвоню», «попозже», «подумаю», «я на работе» — ничего не ставь, созвон снова\n"
    "     не предлагай, просто жди. Просит позвонить «попозже» без времени — один раз спроси, во сколько\n"
    "     удобно. Не взял трубку — больше не звонишь и не пишешь, ждёшь, пока напишет сам.{auto}\n"
    "     Хочет позвонить сам — номер компании из базы знаний.\n"
)
SILENCE_AUTO_NOTE = " Замолчит после твоего ответа — система сама позвонит ему один раз, ты ему об этом не пишешь."


def _replace_bullet(rule: str, mark: str, new: str) -> str:
    """Заменить пункт «   - …» правил целиком (до следующего пункта). Нет пункта — без изменений."""
    start = rule.find(mark)
    if start < 0:
        return rule
    nxt = rule.find("\n   - ", start + len(mark))
    end = nxt + 1 if nxt >= 0 else len(rule)
    return rule[:start] + new + rule[end:]


def silence_only_rules(rule: str, agent=None) -> str:
    from backend.services import silence_call
    auto = SILENCE_AUTO_NOTE if agent is not None and silence_call.minutes_of(agent) else ""
    rule = _replace_bullet(rule, "   - КОРОТКО: 1–3 короткие строки.", SILENCE_SHORT_RULE)
    rule = rule.replace("так и скажи одной строкой и предложи созвон.",
                        "так и скажи одной строкой: уточнишь у администратора.")
    return _replace_bullet(rule, "   - ЗВОНОК КЛИЕНТУ:", SILENCE_CALL_RULE.replace("{auto}", auto))


# Салоны (Voksy Beauty) — стиль администратора салона, а не продавца B2B. Владелица Тай Сабай 01.12.2026:
# «ответы сухие, неполноценные; список услуг одним предложением; ознакомление странное — хочу абзацы,
# смайлики, полный список с прайсом». Её собственная переписка (видео) — тёплое приветствие от салона,
# акция с составом, длительностью и ценой, нумерованный состав программы, итог записи строками со значками.
# Ставится ВМЕСТО пунктов «одно сообщение / коротко / стиль человека» правил переписки (agent_orchestrator).
BEAUTY_CHAT_STYLE = """
   СТИЛЬ САЛОНА (ты администратор салона красоты; главнее пунктов о краткости и оформлении выше):
   - Пиши тепло и понятно, как заботливый администратор: вежливо, на «вы».
   - КОРОТКИЕ СООБЩЕНИЯ, как пишет человек в мессенджере. Ответ — 1–3 коротких сообщения,
     между ними строка «---». В каждом одна мысль, 5–9 слов, предел 12. Простой ответ —
     одним сообщением. Суть — в первом, вопрос — один и в последнем. Не больше трёх.
   - Перечень (услуги, состав программы, что взять с собой) — каждая позиция с новой строки,
     нумерованным списком «1) …»; итог записи и прайс — одним сообщением целиком, их не дели.
     Прайс — столбцом: «1) Тайский массаж, 60 мин: 1 500 сом». Просят виды массажа или прайс —
     дай ПОЛНЫЙ список из get_services с длительностью и ценой, не одним предложением.
   - Смайлики к месту: 1–2 на ответ (🌿 😊 💆‍♀️ 🔥 🙏), у итога записи — значки строк.
     Без звёздочек, решёток, кавычек и сложной пунктуации.
   - Знакомство: на первое сообщение (даже «как дела?» или «здравствуйте») — приветствие от
     имени салона (название из инструкции), спроси, как обращаться к гостю, и ответь на его вопрос.
     Не отвечай «хорошо, спасибо», как другу.
   - Язык — как у гостя: пишет по-русски — по-русски, по-кыргызски — на простом бишкекском
     кыргызском (названия услуг можно по-русски). Не смешивай два языка в одной фразе.
   - Ответ на вопрос + один шаг к записи. Не пересказывай и не повторяй то, что уже писал."""

# ── распознавание ────────────────────────────────────────────────────────────

_WORD_RE = re.compile(r"[a-zа-яёңөү0-9]+", re.IGNORECASE)

_CALL_OFFER_RE = re.compile(
    r"(созвон|позвон|перезвон|звонок|звякн|набер|наберу|демо|\b2\s*минут|две\s+минут|поговорить|поговорим|"
    r"послушает|услышите|чалып|чалайын|чалсам|чалсак)",
    re.IGNORECASE,
)
_CONSENT_RE = re.compile(
    r"^\s*(да|ага|ок|окей|ok|okay|хорошо|давайте|давай|можно|конечно|удобно|норм|согласен|"
    r"согласна|звоните|позвоните|набирайте|ооба|макул|мейли|болот|жарайт)\b"
    r"|\b(звоните|позвоните|перезвоните|набирайте|наберите|чалыңыз|чалсаңыз)\b"
    r"|\bможно\s+(сейчас|позвонить)\b|\bсейчас\s+удобно\b"
    r"|^\s*(супер|отлично|класс|го|окей|ладно)\b"
    r"|\b(давайте|давай)\s+(созвон\w*|позвон\w*|поговорим|звоните|наберите)",
    re.IGNORECASE,
)
_NEGATIVE_START_RE = re.compile(r"^\s*(нет|не\s+надо|не\s+нужно|не\s+звоните|жок|керек\s+эмес)\b",
                                re.IGNORECASE)
_DEFLECT_RE = re.compile(
    r"(на\s+работе|занят|занята|некогда|не\s+могу\s+(сейчас|говорить)|не\s+сейчас|подумаю|"
    r"подумать|посоветуюсь|поговорю\s+с|обсужу|спрошу\s+у|потом|позже\s+(напишу|свяжусь)|"
    r"сама?\s+напишу|сам\s+свяжусь|сама\s+свяжусь|ойлонуп|кийин|азыр\s+бош\s+эмес)",
    re.IGNORECASE,
)
# Клиент сам просит человека: только тогда созвон уходит менеджеру, а не агенту.
_HUMAN_RE = re.compile(
    r"(менеджер|живо\w*\s+человек|с\s+человеком|оператор|сотрудник|специалист|руководител|"
    r"директор|админ\w*|владел\w*|адам\s+менен|кызматкер)",
    re.IGNORECASE,
)
_THANKS_ONLY_RE = re.compile(r"^\s*(спасибо|благодарю|рахмат|понятно|ясно|хорошо,?\s*понятно)[\s.!]*$",
                             re.IGNORECASE)
_HOUR_WORDS = r"(час|два|две|три|четыре|пять|шесть|семь|восемь|девять|десять|одиннадцать|двенадцать)"
_TIME_RE = re.compile(
    r"(\b\d{1,2}[:.]\d{2}\b|\b(после|до|в|к|около|с)\s+\d{1,2}\b|"
    r"\b(после|в|к|около)\s+" + _HOUR_WORDS + r"\b|"
    r"\bчерез\s+(\d+|час|полчаса|пару|полтора|" + _HOUR_WORDS[1:-1] + r"|десять|пятнадцать|двадцать|тридцать|сорок)(?:\s+(?:час\w*|мин\w*))?|"
    r"\b(утром|вечером|днём|днем|после\s+обеда|в\s+обед|завтра|послезавтра|сегодня|"
    r"в\s+понедельник|во\s+вторник|в\s+среду|в\s+четверг|в\s+пятницу|в\s+субботу)\b|"
    # кыргызский: «саат бештерде», «эки сааттан кийин», «эртең», «кечинде», «түштөн кийин»
    r"\bсаат\s*\w+|\b\w+\s+сааттан\s+кийин|\bмүнөттөн\s+кийин|\b(эртең|кечинде|түштөн\s+кийин|эртең\s+менен)\b)",
    re.IGNORECASE,
)
# Клиент сам выйдет на связь: «я сам позвоню», «напишу сам», «өзүм чалам» — ждём, звонок не ставим.
_SELF_CONTACT_RE = re.compile(
    r"(\bя\s+(?:сам\w*\s+)?(?:вам\s+)?(?:позвоню|наберу|перезвоню|напишу|свяжусь|отпишусь)\b"
    r"|\bсам\w*\s+(?:вам\s+)?(?:позвоню|наберу|перезвоню|напишу|свяжусь|отпишусь)\b"
    r"|\b(?:позвоню|наберу|перезвоню|напишу|свяжусь|отпишусь)\s+(?:вам\s+)?сам\w*\b"
    r"|\bөзүм\s+(?:чалам|жазам|байланышам)\b|\b(?:кийин\s+)?(?:чалам|жазам)\b)",
    re.IGNORECASE,
)
# Не сейчас: «попозже», «подумаю», «я на работе», «кийин» — ждём, пока клиент вернётся сам.
_LATER_RE = re.compile(
    r"(\b(?:позже|попозже|потом)\b|\bподумаю\b|\bподумать\b|\bпосоветуюсь\b|\bобсужу\b|\bне\s+сейчас\b"
    r"|\bна\s+работе\b|\bзанят[аы]?\b|\bнекогда\b|\bза\s+рул[её]м\b|\bна\s+встрече\b"
    r"|\bкийин\b|\bойлонуп\b|\bазыр\s+бош\s+эмес\b)",
    re.IGNORECASE,
)
# Клиент сам просит позвонить ему
_CALL_ASK_RE = re.compile(
    r"\b(звоните|позвоните|перезвоните|наберите|набирайте|звякните|чалыңыз|чалсаңыз|чалып\s+коюңуз)\b",
    re.IGNORECASE,
)
_CALL_NEGATION_RE = re.compile(
    r"\bне\s+(?:надо\s+|нужно\s+)?(?:мне\s+)?(?:звон|позвон|перезвон|набир|набер)|\bчалба", re.IGNORECASE)
_NOW_RE = re.compile(r"\b(сейчас|прямо\s+сейчас|азыр)\b", re.IGNORECASE)
_RECONFIRM_RE = re.compile(
    r"(удобно\s*(ли|будет|сейчас|в|\?)|вам\s+удобно|будет\s+удобно|точно\s+сейчас|"
    r"подтвердите|подходит\s+ли|устроит\s+ли|вам\s+подходит|сейчас\s+можно\s*\?)",
    re.IGNORECASE,
)
_QUESTION_WORD_RE = re.compile(r"\b(как|сколько|какая|какой|какие|цена|стоимость|где|когда|что|почему|"
                               r"можно\s+ли|есть\s+ли|канча|кандай|кайда)\b", re.IGNORECASE)


def _words(text: str) -> List[str]:
    return _WORD_RE.findall((text or "").lower())


def _ts(m):
    return getattr(m, "sent_at", None) or getattr(m, "created_at", None)


def _dir(m) -> str:
    return (getattr(m, "direction", None) or "inbound").lower()


def _is_agent(m) -> bool:
    return _dir(m) == "outbound" and getattr(m, "sent_by", None) != "owner"


def _body(m) -> str:
    return (getattr(m, "body", None) or "").strip()


def _questions(text: str) -> List[str]:
    """Вопросительные предложения текста."""
    out = []
    for part in re.split(r"(?<=[?])|\n|(?<=[.!])\s", text or ""):
        part = part.strip()
        if part.endswith("?") and len(_words(part)) >= 2:
            out.append(part)
    return out


def _similar(a: str, b: str) -> bool:
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return False
    ratio = SequenceMatcher(None, " ".join(wa), " ".join(wb)).ratio()
    sa, sb = set(wa), set(wb)
    overlap = len(sa & sb) / max(1, min(len(sa), len(sb)))
    return ratio >= 0.72 or (overlap >= 0.8 and min(len(sa), len(sb)) >= 3)


def is_call_offer(text: str) -> bool:
    return bool(_CALL_OFFER_RE.search(text or "")) and "?" in (text or "")


def _clip(text: str, n: int = 160) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


# ── разбор переписки ─────────────────────────────────────────────────────────

class Situation:
    def __init__(self):
        self.client_last: str = ""          # сообщения клиента после последнего ответа агента
        self.agent_last: str = ""           # последнее сообщение агента до них
        self.consent: bool = False          # согласился на звонок / предложение
        self.time_named: Optional[str] = None
        self.wants_now: bool = False
        self.deflected: bool = False        # занят / подумаю / поговорю с …
        self.asked_question: bool = False
        self.call_offers: List[str] = []    # предложения созвона агента без согласия
        self.agent_questions: List[str] = []
        self.agent_offered_call_recently: bool = False
        self.client_mentions_call: bool = False

    @property
    def call_settled(self) -> bool:
        """Клиент согласился именно на звонок (на наше предложение или сам попросил)."""
        return self.consent and (self.agent_offered_call_recently or self.client_mentions_call)


def situation(rows, now: Optional[datetime] = None) -> Situation:
    """Разбор треда (старые → новые)."""
    s = Situation()
    rows = [m for m in (rows or []) if _body(m)]
    if not rows:
        return s
    now = now or datetime.utcnow()
    # Хвост клиента: его сообщения после последнего сообщения с нашей стороны.
    tail = []
    i = len(rows) - 1
    while i >= 0 and _dir(rows[i]) == "inbound":
        tail.append(_body(rows[i]))
        i -= 1
    tail.reverse()
    s.client_last = "\n".join(tail)
    prev_agent = [m for m in rows[: i + 1] if _is_agent(m)]
    if prev_agent:
        s.agent_last = _body(prev_agent[-1])
        s.agent_offered_call_recently = bool(_CALL_OFFER_RE.search(s.agent_last))

    client = s.client_last
    if client:
        s.client_mentions_call = bool(_CALL_OFFER_RE.search(client)) or bool(
            re.search(r"\b(звоните|позвоните|перезвоните|наберите|набирайте)\b", client, re.IGNORECASE))
        negative = bool(_NEGATIVE_START_RE.search(client))
        s.consent = bool(_CONSENT_RE.search(client)) and not negative
        m = _TIME_RE.search(client)
        if m and (s.agent_offered_call_recently or _CALL_OFFER_RE.search(client)):
            s.time_named = m.group(0).strip()
            s.consent = s.consent or not negative
        s.wants_now = bool(_NOW_RE.search(client)) and s.consent
        s.deflected = (bool(_DEFLECT_RE.search(client)) or bool(_THANKS_ONLY_RE.search(client))) \
            and not s.time_named and not (s.consent and s.agent_offered_call_recently
                                          and not _DEFLECT_RE.search(client))
        if s.deflected:
            s.consent = False
        s.asked_question = "?" in client or bool(_QUESTION_WORD_RE.search(client.split("\n")[-1]))

    # Предложения созвона и вопросы агента за последние сутки, после последнего
    # согласия клиента (согласие «обнуляет» счёт — дальше уже другой разговор).
    since = now - timedelta(hours=24)
    for m in rows:
        ts = _ts(m)
        if ts is not None and getattr(ts, "tzinfo", None) is not None:
            ts = ts.replace(tzinfo=None)
        if ts is not None and ts < since:
            continue
        body = _body(m)
        if _dir(m) == "inbound":
            if _CONSENT_RE.search(body) and not _NEGATIVE_START_RE.search(body):
                s.call_offers = []
            continue
        if not _is_agent(m):
            continue
        if is_call_offer(body):
            s.call_offers.append(body)
        s.agent_questions.extend(_questions(body))
    s.agent_questions = s.agent_questions[-6:]
    return s


def client_asked_human(rows, last_n: int = 6) -> bool:
    """В последних сообщениях клиента есть просьба о человеке / менеджере."""
    inbound = [_body(m) for m in (rows or []) if _dir(m) == "inbound" and _body(m)]
    return any(_HUMAN_RE.search(t) for t in inbound[-last_n:])


# ── просьба клиента о звонке (03.12.2026) ────────────────────────────────────
# Владелец: «агент не достаёт клиента. Один звонок — и ждём. „Давайте я попозже“, „я сам позвоню“ —
# ждём. Клиент назвал время („позвоните через 2 часа“) — агент ставит звонок ровно на это время;
# не взял — всё, ждём, пока клиент сам напишет или позвонит». При «агент сам звонит только один раз»
# (call_policy.silence_only) звонок по решению агента запрещён, а звонок по просьбе клиента — можно:
# код проверяет, что клиент действительно попросил (переписка или стенограмма звонка).

def call_turn(client: str, agent_before: str = "") -> dict:
    """Одна реплика клиента (и наша реплика перед ней) о звонке:
    asked — просит позвонить / согласился на наше предложение / назвал время звонка;
    time — названное время; now — «сейчас»; self_contact — «я сам позвоню / напишу»;
    later — «попозже / подумаю / занят» без времени."""
    c = (client or "").strip()
    out = {"asked": False, "time": None, "now": False, "self_contact": False, "later": False, "text": c}
    if not c:
        return out
    offered = is_call_offer(agent_before or "")
    mentions = bool(_CALL_ASK_RE.search(c)) or bool(_CALL_OFFER_RE.search(c))
    negative = bool(_NEGATIVE_START_RE.search(c)) or bool(_CALL_NEGATION_RE.search(c))
    if _SELF_CONTACT_RE.search(c):
        out["self_contact"] = True
        return out
    m = _TIME_RE.search(c)
    time_named = m.group(0).strip() if m and (mentions or offered) else None
    consent = bool(_CONSENT_RE.search(c)) and (mentions or offered)
    if negative and not time_named:
        return out
    if time_named:
        out.update(asked=True, time=time_named)
        return out
    if _LATER_RE.search(c):
        out["later"] = True       # «позвоните попозже» без времени — тоже ждём (спросить время можно один раз)
        return out
    if consent:
        out.update(asked=True, now=True)
    return out


def call_request(rows, max_age_hours: float = 12.0, now: Optional[datetime] = None) -> dict:
    """Последняя реплика клиента в переписке (его сообщения подряд) — даже если агент уже ответил на неё.
    Старше max_age_hours — не считается."""
    rows = [m for m in (rows or []) if _body(m)]
    last_in = None
    for i in range(len(rows) - 1, -1, -1):
        if _dir(rows[i]) == "inbound":
            last_in = i
            break
    if last_in is None:
        return call_turn("")
    ts = _ts(rows[last_in])
    if ts is not None:
        if getattr(ts, "tzinfo", None) is not None:
            ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
        if (now or datetime.utcnow()) - ts > timedelta(hours=max_age_hours):
            return call_turn("")
    j = last_in
    while j - 1 >= 0 and _dir(rows[j - 1]) == "inbound":
        j -= 1
    before = next((_body(m) for m in reversed(rows[:j]) if _is_agent(m)), "")
    # Решает последнее сказанное о звонке: «я сам позвоню… хотя нет, позвоните через 2 часа» — просьба
    for m in reversed(rows[j:last_in + 1]):
        r = call_turn(_body(m), before)
        if r["asked"] or r["self_contact"] or r["later"]:
            return r
    return call_turn("\n".join(_body(m) for m in rows[j:last_in + 1]), before)


def call_request_in_transcript(transcript: str, last_turns: int = 8) -> dict:
    """Стенограмма звонка («Клиент: …» / «Агент: …»): клиент в разговоре попросил перезвонить или назвал время?"""
    turns = []
    for line in (transcript or "").splitlines():
        line = line.strip()
        role = None
        for label, r in (("Клиент:", "client"), ("Агент:", "agent")):
            if line.startswith(label):
                role, line = r, line[len(label):].strip()
                break
        if role is None:
            if turns and line:
                turns[-1][1] += " " + line
            continue
        if turns and turns[-1][0] == role:
            turns[-1][1] += " " + line
        else:
            turns.append([role, line])
    found = call_turn("")
    client_seen = 0
    for i in range(len(turns) - 1, -1, -1):
        role, text = turns[i]
        if role != "client":
            continue
        client_seen += 1
        if client_seen > last_turns:
            break
        before = next((t for r, t in reversed(turns[:i]) if r == "agent"), "")
        r = call_turn(text, before)
        if r["self_contact"] or r["later"]:
            if not found["asked"]:
                return r          # последнее слово клиента — «я сам / попозже»: ждём
            break
        if r["asked"]:
            found = r
            break
    return found


def client_waits(req: dict) -> bool:
    """Клиент сказал «я сам позвоню / попозже / подумаю» или сам назвал время звонка — автоматический
    звонок «клиент замолчал» ему не нужен."""
    return bool(req.get("self_contact") or req.get("later") or req.get("time"))


def call_ability_line(can_call: Optional[bool], reason: str = "") -> str:
    """Строка разбора: может ли агент сам позвонить этому клиенту."""
    if can_call is True:
        return (
            "- Ты МОЖЕШЬ сам позвонить этому клиенту (его номер на O!, тариф позволяет). Захотел созвон,"
            " демо, «позвоните» — звони САМ: сейчас — trigger_immediate_call, на время — create_agent_task."
            " Не передавай это менеджеру (notify_owner_handoff) и не давай номер, чтобы он звонил сам:"
            " твой звонок и есть демо. Человеку передавай, только если клиент прямо просит менеджера"
            " или готов оплачивать."
        )
    if can_call is False and reason:
        from backend.services import call_policy
        if reason == call_policy.REASON_SILENCE_ONLY:
            return ("- По своему решению ты этому клиенту НЕ звонишь и созвон не навязываешь: замолчит — система"
                    " сама позвонит ему один раз. Позвонить можно, только если клиент САМ попросил, согласился на"
                    " созвон или назвал время: тогда один звонок — сейчас trigger_immediate_call, на его время"
                    " create_agent_task. «Я сам позвоню / попозже / подумаю» — ничего не ставь, просто жди.")
        if reason == call_policy.REASON_CLIENT_ASKED:
            return ("- Клиент просил ему не звонить (а может, и не писать). Не предлагай созвон. Ответь только"
                    " на то, что он написал сам, коротко и без уговоров.")
    if can_call is False:
        return (
            f"- Сам позвонить этому клиенту ты не можешь ({reason or 'звонок недоступен'}). Хочет услышать"
            " агента — дай демо-номер из базы знаний; просит человека — notify_owner_handoff."
        )
    return ""


def situation_block(rows, now: Optional[datetime] = None, can_call: Optional[bool] = None,
                    call_reason: str = "") -> str:
    """Готовый вывод для события переписки (пусто — нечего подсказать)."""
    try:
        s = situation(rows, now)
    except Exception:
        return ""
    lines = []
    ability = call_ability_line(can_call, call_reason)
    if ability:
        lines.append(ability)
    if s.client_last:
        lines.append(f"- Клиент сейчас написал: «{_clip(s.client_last, 240)}».")
    if s.asked_question and not s.call_settled:
        lines.append("- В его сообщении вопрос: сначала ответь на него по сути.")
    if s.call_settled:
        when = f" Время: «{s.time_named}»." if s.time_named else ""
        now_note = " Просит сейчас — звони сейчас (trigger_immediate_call), если система разрешит." \
            if s.wants_now else ""
        lines.append(
            "- КЛИЕНТ СОГЛАСИЛСЯ на созвон." + when + now_note + " Вопрос решён: поставь звонок ровно"
            " на это время (сегодня, если оно сегодня ещё не наступило) и коротко подтверди одной фразой."
            " Не переспрашивай «удобно ли», «точно ли» и не повторяй ему его время с уточнениями."
        )
    elif s.deflected:
        if s.asked_question:
            lines.append(
                "- Клиент сейчас занят или не готов к созвону, но задал вопрос. Ответь на вопрос коротко и"
                " понятно, созвон в этом сообщении не предлагай."
            )
        else:
            lines.append(
                "- Клиент сейчас не готов (занят, подумает, посоветуется, поблагодарил). Ответь по-человечески"
                " одной фразой, без нового предложения созвона и без вопроса."
            )
    if s.call_offers and not s.call_settled:
        lines.append(
            f"- Созвон ты уже предлагал ({len(s.call_offers)} раз за сутки), последний раз:"
            f" «{_clip(s.call_offers[-1])}». Больше не предлагай, пока клиент сам не вернётся к этому."
        )
    if s.agent_questions:
        asked = "; ".join(f"«{_clip(q, 90)}»" for q in s.agent_questions[-4:])
        lines.append(f"- Ты уже спрашивал: {asked}. Эти вопросы не повторяй, даже другими словами.")
    if not lines:
        return ""
    return "\n\nРАЗБОР ПЕРЕПИСКИ (сделан системой по последним сообщениям, опирайся на него):\n" + "\n".join(lines)


# ── проверка перед отправкой ─────────────────────────────────────────────────

def send_refusal(rows, text: str, now: Optional[datetime] = None, booking_summary: bool = False) -> Optional[str]:
    """
    Текст отказа модели или None (можно отправлять). Проверяет только то, что
    надёжно видно кодом: повтор вопроса, переспрос после согласия, повторное
    предложение созвона тому, кто ушёл от ответа или уже получил его.
    """
    text = (text or "").strip()
    if not text or not rows:
        return None
    s = situation(rows, now)
    new_questions = _questions(text)
    if not new_questions:
        return None
    # итог записи «…, записываю?» ждёт «да» клиента — его вопрос похож на прошлые («Всё верно?»), но без него
    # клиент не подтвердит, и запись не выполнится; такой вопрос не считаем повтором
    for q in ([] if booking_summary else new_questions):
        for old in s.agent_questions:
            if _similar(q, old):
                return (
                    f"Этот вопрос ты уже задавал клиенту: «{_clip(old, 120)}». Не повторяй его, даже другими"
                    " словами. Ответь на то, что клиент написал последним, и отправь сообщение без этого"
                    " вопроса (вопрос не обязателен)."
                )
    if s.call_settled and any(_RECONFIRM_RE.search(q) for q in new_questions):
        return (
            "Клиент уже согласился на созвон" + (f" и назвал время «{s.time_named}»" if s.time_named else "")
            + ". Не переспрашивай «удобно ли» — поставь звонок (create_agent_task / trigger_immediate_call)"
            " и подтверди одной фразой без вопроса."
        )
    offer_q = [q for q in new_questions if _CALL_OFFER_RE.search(q)]
    if offer_q and not s.call_settled and (s.deflected or s.call_offers):
        why = ("клиент сейчас не готов" if s.deflected
               else f"ты уже предлагал созвон: «{_clip(s.call_offers[-1], 100)}»")
        return (
            f"Не предлагай созвон снова: {why}. Ответь на его сообщение по-человечески, без вопроса про"
            " звонок. Предложишь снова, только если клиент сам вернётся к этому."
        )
    return None


def handoff_refusal(rows, reason: str, can_call: bool) -> Optional[str]:
    """
    Передача владельцу вместо своего звонка (11.11.2026, +996 507…: клиент «давайте созвонимся»,
    агент ответил «передал живому менеджеру», хотя мог позвонить сам). Отказ, если агент может
    позвонить, повод — демо / «человек», а клиент человека не просил.
    """
    if not can_call or reason not in ("demo", "requested_human"):
        return None
    if client_asked_human(rows):
        return None
    return (
        "Клиент не просил менеджера — он хочет созвон, а позвонить ты можешь сам (номер O!). Позвони сам:"
        " сейчас — trigger_immediate_call, на названное время — create_agent_task, и коротко напиши"
        " клиенту, что звонишь. Твой звонок и есть демонстрация. Владельцу передавай, только когда"
        " клиент прямо просит человека или готов подключаться (ready_to_connect)."
    )
