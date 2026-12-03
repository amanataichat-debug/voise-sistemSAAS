"""
Интим-намёки в переписке — отказ и закрытый чат КОДОМ (03.12.2026, массажный салон Тай Сабай).

Переписка 02.12.2026: клиент написал «Возбуждение болуп кетсекчи» (а если будет возбуждение), администратор
ответил, что салон оказывает только оздоровительный массаж, клиент подтвердил «Ии, негизи айтам да», а бот
следом подтвердил ему запись: «Эламан, түшүнүктүү. Анда 5-декабрь, саат 19:00 күтөбүз». В инструкции салона
было «повторный намёк — блокировка», модель не справилась. Владелец: «даже намёк, подача на такую тему —
агент сразу отказывается и запрещает; запретные слова — в коде и в промпте».

Как работает (до разбора, модель такое сообщение не видит):
  * группа слов — по нише владельца (`group_for`, 03.12.2026: «недвижимость не будет пополнять интимные слова»):
    «Массаж и СПА» — `massage` (включено по умолчанию), другие салоны (салон, барбершоп, ногти, косметология
    или Beauty-тариф) — `beauty`: без «интим» и «боди-массаж» — там «интимная зона» и body-процедуры обычные
    услуги, включает владелец; остальные ниши — нет группы: защита выключена и блока в настройках нет;
  * включено: настройка агента `intimate_guard` (NULL — по группе: massage — да, beauty — нет);
  * слова: встроенный список группы (русский, кыргызский, латиница) + вопрос «раздеваются ли мастера /
    массажистки» (`_STAFF_UNDRESS_RE`) + свои слова владельца `forbidden_words`;
  * нашлось → ОДНО сообщение клиенту (текст кода, на его языке), пауза бота навсегда во всех мессенджерах,
    карточка в «Не звонить» (spam_guard.block, причина intimate), будущие записи клиента отменены,
    владельцу — Telegram и push: кто, что написал, какие записи отменены.
Модель может сделать то же самое сама: block_spam_contact(reason="intimate") — тот же путь (close_chat).
"""
import re
from typing import List, Optional

from backend.core.logging import get_logger

logger = get_logger(__name__)

AUTO_NICHES = ("massage_spa",)
PAUSE_REASON = "spam"
MAX_WORDS = 100

# Встроенный список: корни слов с левой границей слова. Узкий — чтобы не закрыть чат обычному клиенту
# («массаж всего тела», «нужно ли раздеваться», «можно мастера-женщину?», «своё бельё брать?», «придём с
# девочками» сюда не попадают — это решает модель: на обычный вопрос отвечает, «с девочками» уточняет).
BUILTIN_PATTERNS = (
    r"интим",                                   # интим, интимные услуги, интимчик
    r"секс(?!ен)", r"sex",                      # «сексен» — по-кыргызски «восемьдесят»
    r"эрот", r"erot",
    r"возбу[жд]",                               # возбуждение, возбудиться — и в кыргызской речи
    r"с\s+продолжени",                          # «массаж с продолжением»
    r"(?:happy|хэппи|хеппи|хэпи|хепи)[\s-]*(?:end|энд|енд)",
    r"приятн\w*\s+(?:окончани|финал|завершени)",
    r"(?:боди|body)[\s-]*(?:ту|to|2)[\s-]*(?:боди|body)",
    r"боди[\s-]*массаж",
    r"тантр", r"tantr",
    r"лингам", r"lingam", r"йони\b", r"yoni\b",
    r"оргазм", r"orgasm",
    r"отсос", r"мастурб", r"дроч", r"подроч",   # «минет» — нет: по-кыргызски «(он) сядет (в такси)»
    r"стриптиз", r"striptease",
    r"эскорт", r"escort", r"проститут", r"шлюх",
    r"сиськ", r"титьк",
    r"жыныстык",                                # кырг. «сексуальный»
)
# У салонов красоты «интимная зона» (депиляция) и body-процедуры — обычные услуги
BEAUTY_SKIP = (r"интим", r"боди[\s-]*массаж")
GROUP_PATTERNS = {
    "massage": BUILTIN_PATTERNS,
    "beauty": tuple(p for p in BUILTIN_PATTERNS if p not in BEAUTY_SKIP),
}
_GROUP_RE = {g: re.compile(r"\b(?:" + "|".join(ps) + r")", re.IGNORECASE) for g, ps in GROUP_PATTERNS.items()}
_BUILTIN_RE = _GROUP_RE["massage"]

# «Раздеваются ли мастера / массажистки?» — намёк сразу, кодом (владелец 03.12.2026). Вопрос о СЕБЕ
# («нужно раздеваться?», «я раздеваюсь, а мастер выходит?», «мастер попросит раздеться?») — не намёк:
# ловим только 3-е лицо глагола или «голая / топлес» рядом со словом «мастер» в одной фразе, без
# «я / клиент / жена / пока / когда …» между ними.
_STAFF = (r"(?:мастер\w*|массажист\w*|массажер\w*|персонал\w*|сотрудниц\w*|специалист\w*|терапевт\w*|"
          r"уста(?:лар\w*)?|кызматкер\w*)")
_UNDRESS = (r"(?:раздева(?:ет|ют)ся|разден(?:ет|ут)ся|раздет(?:ая|ые|ы)|гол(?:ая|ые)|голышом|"
            r"обнаженн(?:ая|ые)|топлес\w*|topless|nude|"
            r"(?:работа\w*|будет|будут|ходит|ходят)\s+(?:без\s+одежд\w*|без\s+белья|в\s+(?:нижнем\s+)?белье)|"
            r"чечин(?:ет|ишет|еби|ишеби)|жылаңач\w*)")
_OTHER = (r"(?:я|меня|мне|мы|нас|нам|он|она|они|клиент\w*|гост\w*|жен\w*|муж\w*|подруг\w*|девушк\w*|"
          r"ребен\w*|пока|когда|если|чтобы|мен|мени|биз|бизди|кардар\w*|аял\w*|кыз\w*)")
_STAFF_UNDRESS_RE = re.compile(
    r"\b" + _STAFF + r"\b(?:(?!\b" + _OTHER + r"\b)[^.?!\n,]){0,25}?\b" + _UNDRESS + r"\b"
    r"|\b" + _UNDRESS + r"(?:\s+(?:ли|у|вас|ваши|ваш|там|тоже|сами|сам|сама|при|этом|во|время|массажа|бы|же))*"
    r"\s+" + _STAFF + r"\b",
    re.IGNORECASE)
# Служебные вставки платформы в текст сообщения (карточка рекламы Click-to-WhatsApp) — не слова клиента
_ANNOTATION_RE = re.compile(r"\[Клиент пришёл из рекламы[^\]]*\]", re.IGNORECASE)

REASON_TEXT = "интим-намёки: салон таких услуг не оказывает"


def _norm(text: str) -> str:
    t = _ANNOTATION_RE.sub(" ", str(text or ""))
    return " ".join(t.lower().replace("ё", "е").split())


def clean_words(raw) -> str:
    """Свои слова владельца: через запятую или с новой строки, без повторов, ≤ MAX_WORDS, каждое ≤ 40 символов."""
    out: List[str] = []
    for part in re.split(r"[,;\n]+", str(raw or "")):
        w = " ".join(part.lower().replace("ё", "е").split())[:40].strip()
        if len(w) >= 3 and w not in out:
            out.append(w)
        if len(out) >= MAX_WORDS:
            break
    return ", ".join(out)


def _owner_user(agent):
    try:
        from sqlalchemy.orm import object_session
        from backend.models.user import User
        s = object_session(agent)
        if s is None:
            return None
        return s.query(User).filter(User.id == agent.user_id).first()
    except Exception:
        return None


def group_for(agent) -> Optional[str]:
    """Группа запретных слов по нише владельца: massage | beauty | None (у ниши этой защиты нет)."""
    if agent is None:
        return None
    user = _owner_user(agent)
    if user is None:
        return None
    if (getattr(user, "business_niche", None) or "") in AUTO_NICHES:
        return "massage"
    try:
        from backend.services import plan_catalog
        if plan_catalog.is_beauty_user(user):
            return "beauty"
    except Exception:
        pass
    return None


def _owner_niche(agent) -> str:
    try:
        from sqlalchemy.orm import object_session
        from backend.models.user import User
        s = object_session(agent)
        if s is None:
            return ""
        u = s.query(User.business_niche).filter(User.id == agent.user_id).first()
        return (u[0] or "") if u else ""
    except Exception:
        return ""


def _enabled_in(agent, group: Optional[str]) -> bool:
    if not group:
        return False
    v = getattr(agent, "intimate_guard", None)
    if v is not None:
        return bool(v)
    return group == "massage"


def enabled(agent) -> bool:
    return agent is not None and _enabled_in(agent, group_for(agent))


# Подписи для настроек (Старт и Profi): блок показывается только нишам со своей группой
GROUP_INFO = {
    "massage": {
        "title": "Интим-намёки: отказывать и закрывать чат",
        "list": ("интим, секс, эротика, возбуждение, «с продолжением», хэппи-энд, боди-массаж, тантра, вопрос "
                 "«раздеваются ли мастера / массажистки» и другие, по-русски и по-кыргызски"),
        "default_note": "Для «Массаж и СПА» включено по умолчанию.",
    },
    "beauty": {
        "title": "Интим-намёки: отказывать и закрывать чат",
        "list": ("секс, эротика, возбуждение, «с продолжением», хэппи-энд, тантра, вопрос «раздеваются ли "
                 "мастера» и другие, по-русски и по-кыргызски. «Интимная зона» и боди-процедуры — обычные "
                 "услуги салона, их в списке нет"),
        "default_note": "",
    },
}


def group_info(agent) -> Optional[dict]:
    g = group_for(agent)
    return dict(GROUP_INFO[g], key=g) if g else None


def _words(agent) -> List[str]:
    return [x.strip() for x in (getattr(agent, "forbidden_words", None) or "").split(",") if x.strip()]


def matcher(agent):
    """Проверка текста для агента (группа и свои слова считаются один раз) или None — защита выключена."""
    if agent is None:
        return None
    group = group_for(agent)
    if not _enabled_in(agent, group):
        return None
    builtin = _GROUP_RE[group]
    own = [re.compile(r"\b" + re.escape(w)) for w in _words(agent)]

    def check(text: str) -> Optional[str]:
        t = _norm(text)
        if not t:
            return None
        m = builtin.search(t) or _STAFF_UNDRESS_RE.search(t)
        if m:
            return m.group(0)
        for w, rx in zip(_words(agent), own):
            if rx.search(t):
                return w
        return None
    return check


def match(agent, text: str) -> Optional[str]:
    """Сработавшее слово (как в тексте) или None. Свои слова владельца действуют, только когда защита включена."""
    check = matcher(agent)
    return check(text) if check else None


RECENT_HOURS = 24


def match_recent(db, agent, contact, hours: int = RECENT_HOURS):
    """(слово, сообщение) в недавних сообщениях клиента или (None, None).

    Переписка 02.12.2026: намёк пришёл, администратор ответил сам (бот на паузе 30 мин), а после паузы бот
    разбирал только «Ии / Негизи айтам да» — без запретных слов — и подтвердил запись. Поэтому смотрим и
    сообщения клиента за последние сутки — кроме тех, что были до того, как владелец сам включил бота."""
    check = matcher(agent) if contact is not None else None
    if check is None:
        return None, None
    from datetime import datetime, timedelta
    since = datetime.utcnow() - timedelta(hours=hours)
    mem = contact.memory if isinstance(contact.memory, dict) else {}
    cleared = mem.get("guard_cleared_at")
    if cleared:
        try:
            since = max(since, datetime.fromisoformat(str(cleared)))
        except ValueError:
            pass
    from backend.services.silence_call import _models
    for _, model in _models():
        try:
            rows = (db.query(model.body).filter(model.agent_contact_id == contact.id, model.direction == "inbound",
                                                model.created_at >= since)
                    .order_by(model.created_at.desc()).limit(30).all())
        except Exception:
            db.rollback()
            continue
        for (body,) in rows:
            hit = check(body or "")
            if hit:
                return hit, body
    return None, None


def refusal_text(agent, lang: str) -> str:
    massage = _owner_niche(agent) in AUTO_NICHES
    if lang == "ky":
        if massage:
            return ("Биздин салондо ден соолук үчүн, классикалык жана SPA-массаж гана жасалат. "
                    "Интим кызмат жок, ошондуктан сизди жазып коё албайбыз. Жакшы калыңыз.")
        return "Биз интим мүнөздөгү кызмат көрсөтпөйбүз, ошондуктан жардам бере албайбыз. Жакшы калыңыз."
    if massage:
        return ("Наш салон оказывает только оздоровительный, классический и SPA-массаж. "
                "Интимных услуг у нас нет, поэтому записать вас не сможем. Всего доброго.")
    return "Мы не оказываем услуг интимного характера, поэтому помочь вам не сможем. Всего доброго."


# Частые кыргызские слова и окончания в коротких сообщениях без букв ң/ө/ү («болуп кетсекчи»)
_KY_MARK_RE = re.compile(
    r"\b(?:болуп|болот|болобу|барбы|жокпу|кетсек\w*|эмне|эмнеге|кандай|керек|негизи|айтам|ооба|азыр|мага|"
    r"сага|деп|менен|канча|жакшы|рахмат|кечиресиз|салам|бизге|сизге|келем|барам)\b|\w+(?:секчи|сакчы|сокчу)\b"
)


def _lang(text: str) -> str:
    try:
        from backend.services.agent_voice_service import detect_language
        if detect_language(text or "", default="ru") == "ky":
            return "ky"
    except Exception:
        pass
    return "ky" if _KY_MARK_RE.search(_norm(text)) else "ru"


def _cancel_future_bookings(db, user, contact) -> List[str]:
    """Будущие записи клиента — отменить (бот ему отказал). Возвращает «5 дек 19:00 — Массаж» для владельца."""
    out: List[str] = []
    try:
        from backend.services import booking_service as bs
        rows = bs.upcoming_for_contact(db, user.id, contact.id, limit=10)
        for b in rows:
            try:
                bs.cancel_booking(db, user, b.id, reason="Бот закрыл чат: интим-намёки в переписке", source="bot")
                out.append(f"{bs.fmt_local(b.start_at)}" + (f" — {b.service_title}" if b.service_title else ""))
            except Exception as e:  # noqa: BLE001 — одна запись не мешает остальным
                logger.warning(f"[INTIMATE-GUARD] cancel booking {b.id}: {e}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[INTIMATE-GUARD] bookings of {contact.id}: {e}")
    return out


def _who(contact) -> str:
    name = (contact.name or "").strip()
    phone = (getattr(contact, "phone", "") or "").strip()
    if ":" in phone:
        phone = ""
    return " · ".join(x for x in (name, phone) if x) or "клиент"


def _clip(s: str, n: int = 160) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


async def close_chat(db, agent, user, contact, channel: Optional[str], client_text: str,
                     hit: Optional[str] = None, by: str = "code") -> dict:
    """
    Одно сообщение-отказ → пауза навсегда + «Не звонить» → отмена будущих записей → владельцу.
    Повторно (клиент уже закрыт) ничего не шлёт. by: code — сработало слово, model — решила модель.
    """
    from backend.services import agent_pause, notify_queue, spam_guard
    already = agent_pause.is_paused(contact) and (contact.ai_pause_reason or "") == PAUSE_REASON
    sent = False
    if not already and channel:
        text = refusal_text(agent, _lang(client_text))
        try:
            sent = await notify_queue.send_via(db, user, contact, text, channel, agent=agent)
        except Exception as e:  # noqa: BLE001 — отправка не мешает закрыть чат
            logger.warning(f"[INTIMATE-GUARD] refusal to {channel} failed: {e}")
    detail = _clip(client_text, 200)
    spam_guard.block(contact, agent, "intimate", detail)
    cancelled = [] if already else _cancel_future_bookings(db, user, contact)
    db.commit()
    logger.info(f"[INTIMATE-GUARD] contact {contact.id}: чат закрыт ({by}, слово «{hit or '—'}»), "
                f"отменено записей: {len(cancelled)}")
    if not already:
        lines = [f"🚫 Бот отказал и закрыл чат: {_who(contact)}.",
                 f"Клиент написал: «{_clip(client_text)}» — интим-намёк."]
        if cancelled:
            lines.append("Отменили его записи: " + "; ".join(cancelled) + ".")
        lines.append("Бот ему больше не отвечает и не звонит. Если это ошибка — включите бота в карточке клиента.")
        await _notify_owner(db, agent, contact, "\n".join(lines))
    return {"already": already, "sent": sent, "cancelled": cancelled}


async def _notify_owner(db, agent, contact, text_: str) -> None:
    try:
        from backend.services.owner_notifications import _send
        await _send(agent, db, text_)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[INTIMATE-GUARD] telegram to owner failed: {e}")
    try:
        from backend.services import push_service
        await push_service.send_to_user(agent.user_id, "Бот закрыл чат", _clip(text_, 180),
                                        url=f"/static/inbox.html?contact={contact.id}", tag=f"intimate-{contact.id}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[INTIMATE-GUARD] push to owner failed: {e}")
