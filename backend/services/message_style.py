"""
Текст клиенту в мессенджер — как пишет живой менеджер (ветка 0311-call-guard).

Владелец 04.11.2026: «не надо длинные черточки, спецсимволы, звёздочки».
Модели ставят их, сколько ни запрещай в промпте, поэтому чистим в коде перед
отправкой в WhatsApp / Telegram / Instagram:
  * длинное и среднее тире → запятая (между словами) или дефис (в числах);
  * **жирный**, __подчёркнутый__, `код`, заголовки «# …» → просто текст;
  * маркеры списков «- », «• », «* », «1) », «1. » в начале строки → убираются;
  * смайлов не больше одного на сообщение;
  * лишние пробелы и пустые строки.
Владелец 10.11.2026: «без кавычек, спецсимволов, чёрточек, не ставил несколько вопросительных знаков —
просто человеческий стиль». Дополнительно:
  * кавычки « » “ ” „ " → убираются (апостроф в «WhatsApp'ка» остаётся);
  * дефис с пробелами между словами («цена - 500») → запятая, диапазон «10 - 15» → «10-15»;
  * стрелки → ⇒ ←, вертикальная черта, «•» посреди строки → запятая;
  * «??», «!!», «?!», «!?» → один знак.
Текст, который владелец пишет сам из инбокса (sent_by="owner"), не чистим — это его слова.
Ссылки, номера телефонов, цены и переносы строк не трогаем.

Салонам (Voksy Beauty, владелица Тай Сабай 01.12.2026: «ответы сухие, список услуг одним предложением,
хочу абзацы, смайлики и прайс списком») — rich=True: нумерованные списки «1) …» остаются, маркеры
«-», «*», «•» в начале строки становятся «• », смайлик в начале строки (значок пункта) остаётся у
каждой строки, внутри текста — до трёх. Звёздочки, решётки, кавычки, тире между словами — так же убираем.
"""

import re

_EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F2FF\U0001F900-\U0001F9FF]️?"
)
_URL_RE = re.compile(r"https?://\S+|www\.\S+")


# Часовой пояс клиенту не пишем: все клиенты в Кыргызстане (ветка 1111-chat-live).
_TZ_PAREN_RE = re.compile(
    r"\s*\(\s*(?:по\s+)?(?:времени\s+)?(?:бишкек\w*|bishkek|utc\s*\+?\s*6?|gmt\s*\+?\s*6?)"
    r"(?:\s+времени)?\s*(?:,\s*utc\s*\+?\s*6)?\s*\)",
    re.IGNORECASE,
)
_TZ_WORDS_RE = re.compile(
    r",?\s+(?:по\s+бишкек\w*(?:\s+времени)?|по\s+времени\s+бишкека|по\s+местному\s+времени)(?=[\s.,!?]|$)",
    re.IGNORECASE,
)
# Строка прайса «Название — цена»: двоеточие вместо тире (тире ниже превращается в запятую).
_PRICE_LINE_RE = re.compile(r"^([^,:\n—–]{1,40}?)\s+[—–-]\s+(?=(?:от\s+)?\d)", re.IGNORECASE)


def _clean_line(line: str, rich: bool = False) -> str:
    s = line
    s = re.sub(r"^\s{0,3}#{1,6}\s+", "", s)                    # заголовки
    if rich:
        num = re.match(r"^\s*(\d{1,2})[.)]\s+", s)
        s = re.sub(r"^\s*(?:[-•*·▪►✓✔]|\d{1,2}[.)])\s+", "", s)
        body = _clean_line(s, rich=False) if s.strip() else s
        if num:
            return f"{num.group(1)}) {body}" if body else body
        if re.match(r"^\s*[-•*·▪►✓✔]\s+", line) and body:
            return f"• {body}"
        return body
    s = re.sub(r"^\s*(?:[-•*·▪►✓✔]|\d{1,2}[.)])\s+", "", s)     # маркеры списков
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s)                       # **жирный**
    s = re.sub(r"__(.+?)__", r"\1", s)
    s = re.sub(r"(?<!\w)\*(\S.*?\S|\S)\*(?!\w)", r"\1", s)        # *курсив*
    s = s.replace("`", "")
    s = _TZ_PAREN_RE.sub("", s)                                  # «в 18:00 (Бишкек)» → «в 18:00»
    s = _TZ_WORDS_RE.sub("", s)                                  # «по бишкекскому времени»
    s = re.sub(r"\(\s*\)", "", s)
    s = _PRICE_LINE_RE.sub(r"\1: ", s)                            # «Profi — 12 500» → «Profi: 12 500»
    s = re.sub(r"(\d)\s*[—–]\s*(\d)", r"\1-\2", s)               # 10–15 → 10-15
    s = re.sub(r"\s+[—–]\s+", ", ", s)                           # слово — слово → слово, слово
    s = re.sub(r"^[—–]\s*", "", s)
    s = re.sub(r"[—–]", "-", s)
    s = re.sub(r"[«»“”„\"]", "", s)                              # кавычки
    s = re.sub(r"(\d)\s+-\s+(\d)", r"\1-\2", s)                    # 10 - 15 → 10-15
    s = re.sub(r"(?<=\S)\s+-\s+(?=\S)", ", ", s)                     # цена - 500 → цена, 500
    s = re.sub(r"\s*(?:→|⇒|⟶|➜|➝|←|⇐|\||•|·)\s*", ", ", s)        # стрелки, черта, точка-маркер
    s = re.sub(r"^,\s*|,\s*$", "", s)
    s = re.sub(r"([?!])[?!]+", r"\1", s)                           # ?? !! ?! → один знак
    s = re.sub(r",\s*,", ",", s)
    s = re.sub(r"([.!?:;]),\s", r"\1 ", s)                       # «привет!, как» → «привет! как»
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


def rich_for(db, user_id) -> bool:
    """Салон (Voksy Beauty): писать клиенту в оформлении — списки, абзацы, смайлики."""
    try:
        from backend.models.user import User
        from backend.services.plan_catalog import is_beauty_user
        user = db.query(User).filter(User.id == user_id).first()
        return is_beauty_user(user)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return False


RICH_INLINE_EMOJI = 3


def clean_client_text(text: str, rich: bool = False) -> str:
    """Почистить текст клиенту. Пустой/None возвращает как есть."""
    if not text:
        return text
    # Ссылки прячем, чтобы не испортить в них «_», «*», «-».
    urls = []

    def _keep(m):
        urls.append(m.group(0))
        return f"\x00{len(urls) - 1}\x00"

    body = _URL_RE.sub(_keep, text)
    lines = [_clean_line(l, rich) for l in body.splitlines()]
    seen = [0]
    limit = RICH_INLINE_EMOJI if rich else 1

    def _emoji(m):
        seen[0] += 1
        return m.group(0) if seen[0] <= limit else ""

    if rich:
        # значок в начале строки («📅 Когда: …») — у каждой строки; внутри текста — до трёх
        kept = []
        for l in lines:
            head = re.match(r"^((?:\d{1,2}\) |• )?)((?:" + _EMOJI_RE.pattern + r")\s*)", l)
            if head:
                kept.append(head.group(0) + _EMOJI_RE.sub(_emoji, l[head.end():]))
            else:
                kept.append(_EMOJI_RE.sub(_emoji, l))
        out = "\n".join(kept)
    else:
        out = _EMOJI_RE.sub(_emoji, "\n".join(lines))
    out = "\n".join(l.strip() for l in out.split("\n"))
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r" +([,.!?])", r"\1", out)
    for i, u in enumerate(urls):
        out = out.replace(f"\x00{i}\x00", u)
    return out.strip()
