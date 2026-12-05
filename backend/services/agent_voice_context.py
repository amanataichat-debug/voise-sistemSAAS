"""
Знания агента на звонке (ветка 1610-kb-calls).

ЗАЧЕМ. До этой ветки голосовая модель на звонке получала только общие правила
разговора и дополнительные инструкции владельца — 1535 символов против 11619
у оркестратора (замер: печать настоящего промпта на живой базе). Ни документов
агента, ни пар «вопрос — ответ», ни секций «о компании», ни каталога в промпте
не было. Единственным знанием был инструмент search_pinecone, который ищет по
документам в Pinecone и в принципе не видит ни пар «вопрос — ответ», ни секций,
ни позиций каталога. На входящем звонке агент не знал даже названия компании.

ЧТО ЗДЕСЬ. Блок, который голосовой агент получает ДО первого слова и поэтому
отвечает без вызова функции:

  1. КТО МЫ      — выжимка из документов агента (doc_who_am_i и остальные)
  2. ЗНАНИЯ      — пары «вопрос — ответ» и короткие секции базы знаний
  3. ПРАЙС       — названия и цены позиций каталога; для маленького каталога
                   (≤6 позиций) — ещё и короткое описание каждой, целиком
  4. МАТЕРИАЛЫ   — что лежит в библиотеке файлов агента

ПОЧЕМУ ИМЕННО В ПРОМПТ, А НЕ ПОИСКОМ. По логу звонка владельца один поход за
функцией стоит ≈4 секунды: голосовая модель GPT-Live передаёт запрос в
делегирующий бэкенд и ждёт ответа. Знание в промпте стоит 0 секунд. Минуты
звонка тарифицируются фиксированно (5,47 сом/мин), поэтому длинный промпт
звонок не удорожает, а секунды ожидания — удорожают: в разобранном звонке
~59 с из 179 с ушло в тишину. Отсюда правило: всё частое — в промпт, поиском
достаём только то, что в промпт не влезает (документы, характеристики и фото
позиций).

БЮДЖЕТ. Голосовому слою GPT-Live достаётся только НАЧАЛО промпта — первые
LIVE_VOICE_INSTRUCTIONS_MAX_CHARS символов (16000, см.
backend/websockets/live_client.py; по документам OpenAI instructions допускают
до 16 384 токенов); остальное видит лишь делегирующий бэкенд, то есть снова
через функцию и снова ≈4 секунды. Блоки собираются по приоритету и режутся по
бюджету: сначала «кто мы» (без него входящий звонок бессмыслен), потом готовые
ответы, потом цены (с описаниями позиций — там номера и условия), потом материалы.

Карточки ElevenLabs на каскадном движке жёсткого лимита не имеют (промпт целиком
уходит текстовому «мозгу»), но бюджет общий — чтобы поведение на обоих движках
было одинаковым и предсказуемым.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import or_

from backend.core.logging import get_logger

logger = get_logger(__name__)

# Сколько символов знаний максимум уходит в промпт звонка.
# Лимит голосового слоя GPT-Live поднят до 16000 (LIVE_VOICE_INSTRUCTIONS_MAX_CHARS,
# по документам OpenAI instructions допускают до 16 384 токенов). Базовые правила
# (~1300) + контекст звонка (~350) + 9000 знаний = ~10 650 < 16000, то есть всё
# знание доезжает до голосовой модели без обрезки (trimmed) — ровно то, чего не
# хватало на живом звонке 17.10.2026 (прайс и тестовые номера обрезались).
# 10.11.2026 (звонок af6e4d6a): 9000 → 12000, вопрос-ответ 4000 → 6500. Пакет проверенных фактов Анри
# (docs/anri_knowledge.json, 26 пар «вопрос — ответ») — 6,3 тыс. символов: при 4000 половина фактов (сроки,
# номера, CRM, регистрация) уходила бы из промпта в поиск, то есть в паузу «одну секунду». Промпт звонка
# остаётся в пределах LIVE_VOICE_INSTRUCTIONS_MAX_CHARS (24000) — его соблюдает build_call_system_prompt.
# 02.12.2026 (звонок салона «20 человек с рекламы пишут и пропадают»): 12000 → 16000, вопрос-ответ 6500 → 12000.
# Пакет Анри вырос до 31 пары (8,9 тыс.), при 6500 последние 9 — все про Voksy Beauty (что это, тарифы салона,
# запись и напоминания, приложение, звонки WhatsApp) — уходили в «Есть ещё в базе» одними заголовками: салону агент
# предложил Старт «специально для салонов», на «а записи и уведомления?» сказал «сейчас уточню» и отправил к
# администратору. Лимит 24000 касается только промпта карточки (слой платформы ≈8,5 тыс. — сверху, вне его), так
# что место есть; при нехватке первой уступает история клиента, потом хвост знаний (build_call_system_prompt).
VOICE_KNOWLEDGE_BUDGET = 16000

# Доли внутри бюджета. Сумма намеренно больше целого: блоки берут своё по
# очереди, и если один короткий — остаток достаётся следующим. Прайс получает
# самую большую долю: именно в описаниях позиций лежат номера, условия и детали,
# которые клиент спрашивает чаще всего, и держать их в промпте дешевле, чем
# гонять модель за find_products (≈4 с тишины на каждый такой вопрос).
COMPANY_BUDGET = 2500
QA_BUDGET = 12000
PRICE_BUDGET = 3500
FILES_BUDGET = 1000
MASTERS_BUDGET = 1500   # салон: кто из мастеров что делает и когда работает (без похода к функции)

# Сколько знаний звонок получает минимум, даже если промпт карточки и контекст звонка
# (история знакомого клиента) уже съели лимит голосового слоя. Живой звонок 21.10.2026
# (сессия 46bb1565): промпт вышел 16001 символ, знания выброшены целиком, а журнал
# написал «база не заполнена» — агент уходил за каждым ответом в поиск. Теперь первой
# уступает история клиента (до CONTEXT_FLOOR символов), а не знания.
MIN_CALL_KNOWLEDGE = 3500
CONTEXT_FLOOR = 1500

# Сколько позиций каталога показываем в прайсе. Больше — промпт раздувается,
# а длинные перечисления на звонке всё равно бесполезны: остальное агент
# достанет инструментом find_products.
# 05.12.2026 (звонок d639b60a, суши «Суши Юми», 52 блюда): при 40 последние 12 по порядку — супы, салаты, напитки —
# в прайс не попадали, а поиск сломался; агент сказал «колы нет», хотя кола в меню. Строка ~35 символов, 3500
# символов бюджета вмещают ~90 позиций — потолок теперь ставит бюджет, а не число.
PRICE_MAX_ITEMS = 120

# Сколько файлов библиотеки перечисляем.
FILES_MAX_ITEMS = 15

# Документы агента в порядке важности для разговора: кто мы и что предлагаем
# нужны в любом звонке, «кому звоним» и «как говорим» — реже и короче.
_COMPANY_DOCS: Tuple[Tuple[str, str, int], ...] = (
    ("Кто мы", "doc_who_am_i", 450),
    ("Что предлагаем", "doc_what_we_offer", 450),
    ("Правила и цели", "doc_rules_and_goals", 300),
    ("Как говорим", "doc_how_we_talk", 200),
    ("Кому звоним", "doc_who_we_call", 200),
)

# Колонки AgentConfig со ссылкой на голосовую карточку — по ним находим агента
# по ассистенту, который сейчас на линии.
_VOICE_ASSISTANT_COLUMNS = (
    "eleven_assistant_id", "fish_assistant_id", "openai_assistant_id",
    "gemini_assistant_id", "cascade_assistant_id", "cartesia_assistant_id",
    "yandex_assistant_id",
)


# ============================================================================
# КТО ЗВОНИТ: АГЕНТ ПО ГОЛОСОВОЙ КАРТОЧКЕ
# ============================================================================

def resolve_agent_for_voice(db, assistant_id) -> Optional[Any]:
    """
    Агент обзвона, которому принадлежит эта голосовая карточка.

    Ищем по самой карточке, а не по номеру и не по задаче: так один и тот же
    код работает и на входящем звонке, и на исходящем, и в браузерном тесте
    агента. У каждого агента своя карточка голоса, поэтому совпадение одно.
    """
    if not assistant_id:
        return None
    try:
        from backend.models.agent_config import AgentConfig
        conditions = [
            getattr(AgentConfig, name) == assistant_id
            for name in _VOICE_ASSISTANT_COLUMNS
            if hasattr(AgentConfig, name)
        ]
        if not conditions:
            return None
        return db.query(AgentConfig).filter(or_(*conditions)).first()
    except Exception as e:
        logger.warning(f"[VOICE-KB] агент по карточке {assistant_id} не найден: {e}")
        return None


def resolve_agent_for_functions(db, assistant_config) -> Optional[Any]:
    """
    Чат-бот, чьи знания и клиентов видит функция голосового ассистента.

    Карточка голоса агента → её агент (как resolve_agent_for_voice). Обычный голосовой
    ассистент со страницы «Голосовые ассистенты» → первый бот владельца: так функции
    «Поиск в базе знаний», «Каталог», «Узнать клиента» работают с той же базой, что и чат-бот.
    В промпт звонка эти знания сами не подмешиваются — только когда функция включена.
    """
    agent = resolve_agent_for_voice(db, getattr(assistant_config, "id", None))
    if agent is not None:
        return agent
    uid = getattr(assistant_config, "user_id", None)
    if not uid:
        return None
    try:
        from backend.models.agent_config import AgentConfig
        return db.query(AgentConfig).filter(AgentConfig.user_id == uid).order_by(AgentConfig.created_at.asc()).first()
    except Exception as e:
        logger.warning(f"[VOICE-KB] бот владельца {uid} не найден: {e}")
        return None


# ============================================================================
# ХЕЛПЕРЫ
# ============================================================================

def _clip_lines(text: str, limit: int) -> str:
    """Обрезать многострочный текст до limit символов по границе строки (переносы сохраняем)."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    nl = cut.rfind("\n")
    return (cut[:nl] if nl > limit * 0.5 else cut).rstrip() + "\n…"


def _clip(text: str, limit: int) -> str:
    """
    Обрезать текст до limit символов по границе слова.

    Рубить посреди слова нельзя: модель читает это как опечатку и начинает
    переспрашивать. Многоточие показывает, что продолжение есть в поиске.
    """
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    if space > limit * 0.6:
        cut = cut[:space]
    return cut.rstrip(" ,.;:—-") + "…"


class _Budget:
    """Счётчик символов: блоки берут своё по очереди, пока бюджет не кончился."""

    def __init__(self, total: int):
        self.left = max(0, int(total))

    def take(self, want: int) -> int:
        """Сколько символов доступно блоку, который хочет want."""
        return max(0, min(want, self.left))

    def spend(self, text: str) -> None:
        self.left = max(0, self.left - len(text or ""))


# ============================================================================
# БЛОК 1: КТО МЫ (ДОКУМЕНТЫ АГЕНТА)
# ============================================================================

def build_company_block(agent, budget: int = COMPANY_BUDGET) -> str:
    """
    Выжимка из инструкций агента (бывшие «документы агента»).

    Эти пять текстов владелец заполняет при создании агента, и до сих они
    уходили только оркестратору. На звонке без них агент не знает даже, как
    называется компания, — что и ловилось на входящих.
    """
    if agent is None or budget <= 0:
        return ""
    bud = _Budget(budget)
    lines: List[str] = []
    for label, field, cap in _COMPANY_DOCS:
        raw = (getattr(agent, field, None) or "").strip()
        if not raw:
            continue
        room = bud.take(cap)
        if room < 60:          # меньше строки — смысла нет
            continue
        piece = f"{label}: {_clip(raw, room)}"
        lines.append(piece)
        bud.spend(piece)
    if not lines:
        return ""
    return "\n\n# О КОМПАНИИ И ЗАДАЧЕ\n" + "\n".join(lines)


# ============================================================================
# БЛОК 2: ПРАЙС КАТАЛОГА
# ============================================================================

# Каталог из стольких позиций или меньше — описание каждой позиции уходит
# в промпт ВМЕСТЕ с ценой, не только название. Решение не полагаться на то,
# что модель сама решит вызвать find_products за деталью: живой тест
# (позиция «тестовая SIM-карта», номер — в описании) показал, что даже
# прямая инструкция «ищи любую подробность функцией» не гарантия — языковая
# модель может просто не сообразить искать, особенно когда с виду «и так всё
# ясно» (есть название и цена). Для маленького каталога (большинство заведений
# на платформе — несколько услуг/товаров) дешевле положить описание сразу в
# промпт, чем держать это на усмотрение модели. Для большого каталога это
# по-прежнему непозволительно дорого по бюджету — там остаётся find_products.
PRICE_INLINE_DESC_MAX_ITEMS = 25
# Сколько символов описания добавлять к каждой строке при маленьком каталоге.
# 220 символов вмещают номер, условие и короткую характеристику целиком — на
# живом звонке 17.10.2026 при 110 символах хвост описания (где был тестовый
# номер) не всегда помещался, и агент уходил искать функцией.
PRICE_INLINE_DESC_CHARS = 220


_PORTION_KEYS = ("порция", "вес", "объём", "объем", "размер порции", "выход")


def _portion(row) -> str:
    """Порция / вес / объём из характеристик позиции (еда, напитки). «Количество» и «Штук» — остаток склада, не порция."""
    attrs = getattr(row, "attributes", None)
    if not isinstance(attrs, dict):
        return ""
    for key, value in attrs.items():
        if str(key).startswith("_") or str(key).strip().lower() not in _PORTION_KEYS:
            continue
        text = " ".join(str(value or "").split())
        if text:
            return _clip(text, 24)
    return ""


def build_price_block(db, agent_config_id, budget: int = PRICE_BUDGET) -> str:
    """
    Прайс каталога в промпте звонка.

    Цена — самое частое, что спрашивают, и самое дорогое для поиска: пока
    агент ходит за функцией, в трубке 4 секунды тишины. Строка «Название —
    цена» стоит ~40 символов, поэтому весь прайс небольшого магазина
    укладывается в промпт целиком и называется мгновенно.

    Каталог из PRICE_INLINE_DESC_MAX_ITEMS позиций или меньше — короткое
    описание каждой позиции ТОЖЕ уходит в промпт (не только название и цена):
    для маленького каталога это не разоряет бюджет, а деталь находится сразу,
    без необходимости полагаться на то, что модель сама решит искать.
    Для большого каталога описания остаются за find_products — иначе бюджет
    промпта раздуется, а характеристики и фото там всё равно не поместятся.
    """
    if not agent_config_id or budget <= 0:
        return ""
    try:
        from backend.models.agent_knowledge import AgentKnowledgeEntry
        from backend.services import agent_knowledge_service as kb_fmt
        rows = (
            db.query(AgentKnowledgeEntry)
            .filter(AgentKnowledgeEntry.agent_config_id == agent_config_id,
                    AgentKnowledgeEntry.kind == "product",
                    AgentKnowledgeEntry.is_active.is_(True))
            .order_by(AgentKnowledgeEntry.position.asc(),
                      AgentKnowledgeEntry.created_at.asc())
            .limit(PRICE_MAX_ITEMS + 1)
            .all()
        )
    except Exception as e:
        logger.warning(f"[VOICE-KB] прайс не собран: {e}")
        return ""
    if not rows:
        return ""

    total = (
        db.query(AgentKnowledgeEntry.id)
        .filter(AgentKnowledgeEntry.agent_config_id == agent_config_id,
                AgentKnowledgeEntry.kind == "product",
                AgentKnowledgeEntry.is_active.is_(True))
        .count()
    )

    # Маленький каталог целиком — описание видно модели сразу, без поиска.
    inline_desc = total <= PRICE_INLINE_DESC_MAX_ITEMS

    bud = _Budget(budget)
    lines: List[str] = []
    shown = 0
    # Коллекции (13.11.2026): прайс разбит по ним — «мужская / женская» модель видит сразу.
    picked = rows[:PRICE_MAX_ITEMS]
    grouped = any(getattr(r, "collection", None) for r in picked)
    if grouped:
        picked = sorted(picked, key=lambda r: (getattr(r, "collection", None) is None,
                                               (getattr(r, "collection", None) or "").lower()))
    current = object()
    for row in picked:
        title = (row.title or "").strip()
        if not title:
            continue
        if grouped and getattr(row, "collection", None) != current:
            current = getattr(row, "collection", None)
            head = f"## {current or 'Без коллекции'}"
            if bud.take(len(head) + 1) < len(head) + 1:
                break
            lines.append(head)
            bud.spend(head + "\n")
        price = kb_fmt.format_price_range(row)
        mark = "" if row.in_stock else " (нет в наличии)"
        prepay = getattr(row, "prepay", None)
        if isinstance(prepay, dict) and prepay.get("value"):
            mark += (f" (предоплата {prepay['value']:g}%)" if prepay.get("type") == "percent"
                     else f" (предоплата {kb_fmt.format_price(prepay['value'], row.currency)})")
        from backend.services.catalog_service import sizes_in_stock
        sizes = sizes_in_stock(row)
        if row.in_stock and sizes:
            mark += " (размеры " + ", ".join(str(x) for x in sizes[:8]) + ")"
        portion = _portion(row)
        if portion:
            mark += f" ({portion})"   # «Сет ЮМИ — 1 340 сом (24 шт)»: на сколько человек — без поиска
        piece = f"- {_clip(title, 70)} — {price}{mark}"
        desc = (row.body or "").strip()
        if inline_desc and desc:
            piece += f" — {_clip(desc, PRICE_INLINE_DESC_CHARS)}"
        if bud.take(len(piece) + 1) < len(piece) + 1:
            # Не влезло с описанием — пробуем без него, оно всё равно
            # достаётся find_products.
            piece = f"- {_clip(title, 70)} — {price}{mark}"
            if bud.take(len(piece) + 1) < len(piece) + 1:
                break
        lines.append(piece)
        bud.spend(piece + "\n")
        shown += 1
    if not lines:
        return ""

    tail = ""
    if total > shown:
        tail = (f"\nПоказаны {shown} позиций из {total}. Остальные, а также "
                f"характеристики и фото — инструментом find_products.")
    elif not inline_desc:
        tail = "\nПодробности и фото каждой позиции — инструментом find_products."
    title_hint = "цены и описания" if inline_desc else "цены"
    return (f"\n\n# ПРАЙС ({title_hint} знаешь наизусть, называй сразу)\n"
            + "\n".join(lines) + tail)


# ============================================================================
# БЛОК 3: МАТЕРИАЛЫ (ФАЙЛЫ АГЕНТА)
# ============================================================================

def build_masters_block(db, agent, budget: int = MASTERS_BUDGET) -> str:
    """Мастера салона для звонка: кто, кем работает, график и услуги. Свободное время сюда не кладём —
    оно меняется каждую минуту, его даёт find_booking_slots. Раньше голосовой агент не знал мастеров
    вовсе и на «кто делает окрашивание / работает ли Айгуль в субботу» гадал."""
    try:
        from backend.models.user import User
        from backend.services import booking_service as bs
        from backend.services.booking_tools import booking_enabled
        user = db.query(User).filter(User.id == agent.user_id).first()
        if user is None or not booking_enabled(db, user):
            return ""
        rows = bs.resources(db, user.id)
        if not rows:
            return ""
        svc = {str(e.id): e.title for e in bs.services(db, user.id) if e.is_active is not False}
        lines = []
        for r in rows:
            does = [t for sid, t in svc.items() if not r.service_ids or sid in {str(x) for x in r.service_ids}]
            line = f"- {r.name}" + (f" ({r.role})" if r.role else "") + f": {bs.schedule_text(r.schedule)}"
            if r.service_ids and does:
                line += "; делает: " + ", ".join(does[:8]) + (" и др." if len(does) > 8 else "")
            if not bs.bookable_online(r):
                line += "; записывает только администратор"
            lines.append(line)
        body = ("\n\n## Мастера\nСвободное время мастера знаешь только из find_booking_slots — не угадывай.\n"
                + "\n".join(lines))
        return _clip_lines(body, budget)
    except Exception as e:
        logger.warning(f"[VOICE-KB] мастера не собраны: {e}")
        try:
            db.rollback()
        except Exception:
            pass
        return ""


def build_files_block(db, agent_config_id, budget: int = FILES_BUDGET) -> str:
    """
    Что лежит в библиотеке агента: прайсы, презентации, договоры.

    На звонке агент сам файл отправить не может (в трубку файл не положишь),
    но должен знать, что материалы есть, и уметь это пообещать — отправит их
    после звонка разбор звонка или переписка в мессенджере. Содержимое файлов
    достаётся поиском, здесь только названия.
    """
    if not agent_config_id or budget <= 0:
        return ""
    try:
        from backend.models.agent_file import AgentFile
        rows = (
            db.query(AgentFile)
            .filter(AgentFile.agent_config_id == agent_config_id,
                    AgentFile.source == "library")
            .order_by(AgentFile.created_at.asc())
            .limit(FILES_MAX_ITEMS)
            .all()
        )
    except Exception as e:
        logger.warning(f"[VOICE-KB] список файлов не собран: {e}")
        return ""
    if not rows:
        return ""

    bud = _Budget(budget)
    lines: List[str] = []
    for row in rows:
        name = (row.title or row.filename or "").strip()
        if not name:
            continue
        note = (row.description or "").strip()
        piece = f"- {_clip(name, 60)}" + (f" — {_clip(note, 70)}" if note else "")
        if bud.take(len(piece) + 1) < len(piece) + 1:
            break
        lines.append(piece)
        bud.spend(piece + "\n")
    if not lines:
        return ""
    return ("\n\n# МАТЕРИАЛЫ, КОТОРЫЕ МОЖНО ОТПРАВИТЬ КЛИЕНТУ\n"
            + "\n".join(lines)
            + "\nЕсли клиент просит прислать подробности — скажи, что отправим "
              "в WhatsApp или Telegram, и уточни, куда удобнее. Сам файл в "
              "разговоре не зачитывай.")


# ============================================================================
# СБОРКА БЛОКА ЗНАНИЙ ДЛЯ ЗВОНКА
# ============================================================================

def _salon_hours_block(db, agent) -> str:
    """Режим работы (онлайн-запись): клиенты часто спрашивают «до скольки работаете»."""
    try:
        from backend.models.user import User
        from backend.services.business_profile import modules_of
        user = db.query(User).filter(User.id == agent.user_id).first()
        if user is None or not modules_of(user).get("booking"):
            return ""
        from backend.services.salon_page import hours_for_agent
        line = hours_for_agent(db, user.id)
        return f"\n\n## Режим работы\n{line}" if line else ""
    except Exception as e:
        logger.warning(f"[VOICE-KB] режим работы не добавлен: {e}")
        return ""


def _delivery_block(db, agent) -> str:
    """Доставка (заказы, 05.12.2026): цена, бесплатно от, минимальный заказ, зоны по районам, самовывоз — клиенты
    спрашивают «сколько доставка в Джал?» до заказа. Только при включённых заказах и только то, что задано."""
    try:
        from backend.models.user import User
        from backend.services import order_service as osvc
        user = db.query(User).filter(User.id == agent.user_id).first()
        if user is None or not osvc.orders_enabled(user):
            return ""
        return osvc.delivery_text(osvc.get_settings(db, user.id))
    except Exception as e:
        logger.warning(f"[VOICE-KB] доставка не добавлена: {e}")
        try:
            db.rollback()
        except Exception:
            pass
        return ""


def build_voice_knowledge_block(db, agent, budget: int = VOICE_KNOWLEDGE_BUDGET
                                ) -> Tuple[str, Dict[str, int]]:
    """
    Всё, что агент знает на звонке наизусть. Возвращает блок и его состав
    (для журнала звонка — владельцу видно, что именно уехало в промпт).

    Порядок — он же приоритет при нехватке бюджета: компания → готовые ответы
    и секции → прайс → материалы.
    """
    if agent is None:
        return "", {}

    agent_id = getattr(agent, "id", None)
    bud = _Budget(budget)
    parts: List[str] = []
    stats: Dict[str, int] = {}

    company = build_company_block(agent, bud.take(COMPANY_BUDGET))
    if company:
        parts.append(company)
        bud.spend(company)
        stats["company"] = len(company)

    hours = _salon_hours_block(db, agent)
    if hours:
        parts.append(hours)
        bud.spend(hours)
        stats["hours"] = len(hours)

    delivery = _delivery_block(db, agent)
    if delivery:
        parts.append(delivery)
        bud.spend(delivery)
        stats["delivery"] = len(delivery)

    if agent_id is not None:
        try:
            from backend.services.agent_knowledge_service import build_prompt_block
            kb = build_prompt_block(db, agent_id, budget=bud.take(QA_BUDGET))
        except Exception as e:
            logger.warning(f"[VOICE-KB] знания не собраны: {e}")
            kb = ""
        if kb:
            parts.append(kb)
            bud.spend(kb)
            stats["knowledge"] = len(kb)

        price = build_price_block(db, agent_id, bud.take(PRICE_BUDGET))
        if price:
            parts.append(price)
            bud.spend(price)
            stats["price"] = len(price)

        masters = build_masters_block(db, agent, bud.take(MASTERS_BUDGET))
        if masters:
            parts.append(masters)
            bud.spend(masters)
            stats["masters"] = len(masters)

        files = build_files_block(db, agent_id, bud.take(FILES_BUDGET))
        if files:
            parts.append(files)
            bud.spend(files)
            stats["files"] = len(files)

    if not parts:
        return "", {}

    # Главное правило: то, что ниже, уже у тебя в голове. Голосовой слой
    # GPT-Live по умолчанию делегирует бэкенду всё «про базу знаний», поэтому
    # исключение проговариваем прямо — и В НАЧАЛЕ блока. Звонок af6e4d6a
    # (10.11.2026): блок стоял в конце промпта после 14 тыс. символов правил,
    # агент на цену и «нужен ли пароль» говорил «одну секунду» и шёл к бэкенду.
    head = (
        f"# {KNOWLEDGE_HEADING}\n"
        "Это ты знаешь наизусть: отвечай отсюда сразу, первой фразой, своими "
        "словами — без поиска, без бэкенда и без «одну секунду». Если в разделах "
        "ниже есть старое и новое значение одного факта (цена, тариф) — верь "
        "разделу «вопрос — ответ». Деталь позиции прайса, которой здесь нет "
        "(условия, характеристики, фото), — find_products; другой факт, которого "
        "здесь нет вообще, — search_knowledge_base. Нигде нет — не выдумывай: "
        "скажи, что точный ответ пришлёшь после звонка, и назови когда."
    )
    block = head + "".join(parts)
    stats["total"] = len(block)
    return block, stats


# Заголовок раздела знаний в промпте звонка. На него ссылаются подсказки голосу
# (live_client.LIVE_VOICE_RULES, VOICE_CONVERSATION_HEAD) — менять вместе.
KNOWLEDGE_HEADING = "ЧТО ТЫ ЗНАЕШЬ НАИЗУСТЬ"
# Между знаниями (теперь в начале) и правилами карточки; входит в бюджет max_chars.
_SEP = "\n\n"

# Первая строка VOICE_AGENT_PROMPT_BASE: по ней узнаём промпт карточки, собранный
# кодом (build_voice_agent_prompt), а не написанный владельцем вручную.
# Старая строка (до 14.11.2026) остаётся: такие промпты лежат в карточках и тоже пересобираются по текущему коду.
_GENERATED_PROMPT_MARKS = (
    "Ты разговариваешь с человеком по телефону от имени компании",
    "Ты — голосовой AI-агент. Перед каждым звонком",
)


# Инструкция для звонков длиннее этого — модель держит её хуже (Анри до 10.11.2026: ~10 тыс. символов, правила
# противоречили друг другу, агент монологизировал). Шаблон кабинета — ~1,5 тыс., сценарий Анри — ~5 тыс.
VOICE_INSTRUCTIONS_SOFT_LIMIT = 6000
_TEMPLATE_GAP = re.compile(r"<[^<>\n]{2,80}>")


# Фраза в кавычках из трёх и больше слов — готовая реплика; столько их в инструкции — уже шаблонная речь.
_QUOTED = re.compile(r"«([^«»\n]{8,160})»")
QUOTED_PHRASES_WARN = 4
_KY_MARK = re.compile(r"[ңөүҢӨҮ]|саламат|салам\b", re.IGNORECASE)


def _ky_line_greeting_warning(agent) -> str:
    """Линия кыргызская (язык карточки ky), а первая фраза входящего только по-русски — агент начнёт по-русски."""
    try:
        card = getattr(agent, "eleven_assistant", None)
        lang = str(getattr(card, "language", "") or "").strip().lower()
        if lang != "ky":
            return ""
        phrase = (getattr(agent, "inbound_first_phrase", None) or getattr(card, "greeting_message", None) or "")
        phrase = " ".join(str(phrase).split())
        if not phrase or _KY_MARK.search(phrase):
            return ""
        return (f"Линия кыргызская, а первая фраза входящего звонка только по-русски («{phrase[:70]}»): агент начнёт "
                f"разговор по-русски. Добавьте кыргызское приветствие, например «Саламатсызбы!» в начало")
    except Exception:  # предупреждение не должно ломать звонок
        return ""


def instruction_warnings(agent) -> List[str]:
    """
    Что в инструкциях владельца мешает звонку — строки для журнала звонка (видны владельцу).
    Платформа не правит текст владельца, но говорит, где он себе вредит: незаполненные места шаблона
    кабинета («Ты — <имя>» агент произнёс бы дословно) и слишком длинная инструкция.
    """
    if agent is None:
        return []
    out: List[str] = []
    voice = (getattr(agent, "voice_additional_instructions", None) or "").strip()
    chat = (getattr(agent, "additional_instructions", None) or "").strip()
    if not isinstance(voice, str) or not isinstance(chat, str):
        return []
    for label, text in (("для звонков", voice), ("переписки", chat)):
        gaps = _TEMPLATE_GAP.findall(text)
        if gaps:
            out.append(f"В инструкции {label} остались места шаблона {', '.join(gaps[:3])} — агент скажет их "
                       f"дословно; замените своим текстом")
    # 22.11.2026 (звонок a128fccf): образец «Саат бештерде чалсам болобу?» из инструкции агент сказал почти дословно.
    quotes = [q for q in _QUOTED.findall(voice) if len(q.split()) >= 3]
    if len(quotes) >= QUOTED_PHRASES_WARN:
        out.append(f"В инструкции для звонков {len(quotes)} готовых фраз в кавычках (например «{quotes[0][:60]}») — "
                   f"агент произносит их дословно и звучит по шаблону у каждого клиента. Опишите смысл, что нужно "
                   f"сказать или узнать, — слова он подберёт сам")
    greeting_note = _ky_line_greeting_warning(agent)
    if greeting_note:
        out.append(greeting_note)
    if len(voice) > VOICE_INSTRUCTIONS_SOFT_LIMIT:
        out.append(f"Инструкция для звонков длинная: {len(voice)} симв. (лучше до {VOICE_INSTRUCTIONS_SOFT_LIMIT}). "
                   f"Чем длиннее, тем хуже модель держит правила; цены и факты держите в базе знаний, а не в инструкции")
    return out


def fresh_card_prompt(assistant, agent) -> str:
    """
    Промпт карточки звонка по ТЕКУЩЕМУ коду.

    Карточка агента хранит system_prompt, собранный в момент сохранения
    инструкций (api/agent.py → build_voice_agent_prompt). Правка базовых правил
    в коде (agent_prompts.VOICE_AGENT_PROMPT_BASE) до уже созданных агентов не
    доходила, пока владелец не пересохранит инструкции: у Анри 10.11.2026 на
    звонке всё ещё стояло правило про send_sms, которого давно нет. Теперь
    собранный кодом промпт пересобирается на каждом звонке из текущей базы и
    инструкций агента. Промпт, написанный владельцем руками, не трогаем.
    """
    stored = (getattr(assistant, "system_prompt", None) or "").strip()
    if agent is None or not stored.startswith(_GENERATED_PROMPT_MARKS):
        return stored
    try:
        from backend.services.agent_prompts import build_voice_agent_prompt
        extra = getattr(agent, "voice_additional_instructions", None)
        return build_voice_agent_prompt(extra if isinstance(extra, str) else None).strip()
    except Exception as e:  # промпт звонка важнее свежести правил
        logger.warning(f"[VOICE-KB] промпт карточки не пересобран, берём сохранённый: {e}")
        return stored


# ── Цель звонка (27.11.2026, звонок f9b4a269) ───────────────────────────────────────────────────────────────
# Демо суши-кафе: агент 4 минуты рассказывал о роллах и соусах, но так и не спросил ни адреса, ни времени, ни
# оплаты — заказа не было, в конце «скину меню в ватсап». Владелец: «должна быть цель, к чему ведёт, чтобы
# универсально настроить всю платформу». Цель у каждой ниши уже есть (niche_presets: goal + ask), но до звонка она
# доходила, только если владелец оставил инструкцию пустой при выборе ниши. Теперь — отдельный раздел в начале
# промпта звонка: цель владельца (agent_configs.voice_goal, поле «Цель звонка» в кабинете) или цель его ниши + что
# узнать. Это поведение и данные бизнеса, без готовых фраз (docs/voice_live_standard.md).
GOAL_HEADING = "ЦЕЛЬ ЗВОНКА"
VOICE_GOAL_MAX = 600


def default_call_goal(db, agent) -> Tuple[str, List[str]]:
    """Цель ниши владельца и что узнать у клиента; ("", []) — ниша не выбрана."""
    try:
        from backend.models.user import User
        from backend.services import niche_presets
        uid = getattr(agent, "user_id", None)
        user = db.query(User).filter(User.id == uid).first() if (db is not None and uid) else None
        niche = getattr(user, "business_niche", None)
        if not niche:
            return "", []
        p = niche_presets.preset(niche)
        return str(p.get("goal") or ""), [str(x) for x in (p.get("ask") or [])]
    except Exception as e:  # цель — подсказка, звонок важнее
        logger.warning(f"[VOICE-KB] цель ниши не прочитана: {e}")
        return "", []


def call_goal_block(db, agent) -> str:
    """Раздел «ЦЕЛЬ ЗВОНКА» для промпта звонка; пусто — нет ни своей цели, ни ниши."""
    if agent is None:
        return ""
    own = getattr(agent, "voice_goal", None)
    own = " ".join(own.split())[:VOICE_GOAL_MAX] if isinstance(own, str) else ""
    goal, ask = (own, []) if own else default_call_goal(db, agent)
    goal = goal.strip().rstrip(".")
    if not goal:
        return ""
    lines = [f"# {GOAL_HEADING}", f"Звонок должен закончиться результатом: {goal}."]
    if ask:
        lines.append("Для этого по ходу разговора узнай — по одному вопросу и только то, чего ещё не знаешь: "
                     + "; ".join(ask) + ".")
    lines.append("Каждая реплика — ответ по сути и шаг к результату. Всё собрал — одной фразой подтверди итог (что, "
                 "когда, сколько) и что будет дальше, затем попрощайся. Не готов — договорись о следующем шаге со "
                 "временем или спокойно отпусти. Если в контексте звонка дана своя задача этого звонка — она главнее.")
    return "\n".join(lines)


def build_call_system_prompt(db, assistant, agent, call_context: str = "",
                             max_chars: Optional[int] = None,
                             budget: int = VOICE_KNOWLEDGE_BUDGET
                             ) -> Tuple[str, Dict[str, int]]:
    """
    Итоговый system_prompt звонка: промпт карточки + знания агента + контекст.

    max_chars — жёсткий предел для всего промпта (для GPT-Live это
    LIVE_VOICE_INSTRUCTIONS_MAX_CHARS: длиннее голосовой слой не увидит).
    Режем при нехватке только знания: правила разговора и контекст звонка
    обязательны.

    Порядок (10.11.2026): знания → правила карточки → контекст звонка. Голосовая
    модель держит начало инструкций лучше середины; факты в начале она отвечает
    сама, а не делегирует бэкенду с «одну секунду».
    """
    base = fresh_card_prompt(assistant, agent)
    context = (call_context or "").strip()
    tail = f"\n\n[Контекст звонка] {context}" if context else ""
    # Цель звонка — первым разделом (обязательна, как правила): модель держит начало промпта лучше середины
    goal = call_goal_block(db, agent)
    head = f"{goal}{_SEP}" if goal else ""

    block, stats = build_voice_knowledge_block(db, agent, budget=budget)

    if max_chars and block:
        room = max_chars - len(head) - len(base) - len(tail) - len(_SEP)
        want = min(len(block), MIN_CALL_KNOWLEDGE)
        if room < want and len(tail) > CONTEXT_FLOOR:
            keep = max(CONTEXT_FLOOR, max_chars - len(head) - len(base) - want - len(_SEP))
            if keep < len(tail):
                logger.warning(
                    f"[VOICE-KB] контекст звонка урезан с {len(tail)} до {keep} символов, "
                    f"чтобы знания влезли (правила {len(base)}, лимит {max_chars})"
                )
                stats["context_clipped"] = len(tail) - keep
                tail = _clip_lines(tail, keep)
                room = max_chars - len(head) - len(base) - len(tail) - len(_SEP)
        if room < len(block):
            if room < 400:
                # Промпт карточки сам съел бюджет (длинные доп. инструкции
                # владельца). Знания не влезают — честно пишем в лог, иначе
                # потом не понять, почему агент «забыл» базу.
                logger.warning(
                    f"[VOICE-KB] знания не влезли в {max_chars} символов: "
                    f"правила {len(base)}, контекст {len(tail)}; "
                    f"сократите дополнительные инструкции агента"
                )
                block, stats = "", {"dropped": 1, "base": len(base), "context": len(tail)}
            else:
                logger.warning(
                    f"[VOICE-KB] знания обрезаны с {len(block)} до {room} символов "
                    f"(лимит голосового слоя {max_chars})"
                )
                block = _clip(block, room)
                stats["total"] = len(block)
                stats["trimmed"] = 1

    if goal:
        stats["goal"] = len(goal)
    if block:
        return f"{head}{block.strip()}{_SEP}{base}{tail}".strip(), stats
    return f"{head}{base}{tail}".strip(), stats


# ============================================================================
# ФУНКЦИИ ЗНАНИЙ НА КАРТОЧКЕ ГОЛОСА — СЧИТАЕМ ЖИВЬЁМ НА КАЖДОМ ЗВОНКЕ
# ============================================================================
#
# ЗАЧЕМ ЭТОТ БЛОК ПОЯВИЛСЯ. Раньше список функций (search_knowledge_base,
# find_products) синхронизировался с составом базы только РЕАКТИВНО — при
# каждой правке базы через кабинет (api/agent.py:_voice_sync_kb_functions).
# Это хрупко: любая запись в agent_configs.eleven_assistant_configs.functions,
# сделанная в обход этого кода пути — старые данные, оставшиеся с прошлых
# версий (search_pinecone), ручная правка в БД, миграция, — так и останется
# неисправленной до следующей правки базы владельцем. На живом звонке
# (сессия 40049857, 16.10.2026) это проявилось ровно так: в списке функций
# был только старый search_pinecone, хотя search_knowledge_base/find_products
# уже существовали в коде — колонка functions этой карточки просто ни разу
# не пересчитывалась после того, как агент обзавёлся базой знаний.
#
# Поэтому функции знаний считаются заново ПРЯМО ПЕРЕД звонком (там же, где
# подменяется system_prompt — sip_gateway.py и handler_eleven.py) и
# подставляются в память, как и промпт: хранимая колонка значения не имеет,
# правильный список гарантирован на каждом звонке независимо от истории.
# Реактивный пересчёт в api/agent.py при правке базы остаётся — это только
# для того, чтобы кабинет и раздел «Функции» показывали актуальную картину
# сразу, без ожидания следующего звонка.

# Какие функции знаний вообще существуют и их описания для карточки.
KB_VOICE_FUNCTIONS = {
    "search_knowledge_base": "Ищет ответ в базе знаний компании: вопросы-ответы, "
                             "разделы о компании и содержимое документов.",
    "find_products": "Подбирает позиции каталога по названию, характеристикам и цене, "
                     "возвращает цену, наличие и id фото.",
}
# Старое имя снимаем с карточек везде, где пересчитываем функции: модель не
# должна выбирать между двумя разными инструментами поиска.
KB_VOICE_LEGACY = ("search_pinecone",)


def kb_function_names(db, agent) -> set:
    """
    Какие функции знаний нужны агенту ПРЯМО СЕЙЧАС, по текущему состоянию базы.

    Лишний инструмент не бесплатен: на каждом ответе модель перебирает весь
    список, и это одна из причин задержки на звонке. Поэтому каталог
    подключаем только когда в базе есть позиции, а поиск — когда в базе есть
    хоть что-то (записи или документы в Pinecone).
    """
    names = set()
    agent_id = getattr(agent, "id", None)
    if agent_id is None:
        return names
    try:
        from backend.models.agent_knowledge import AgentKnowledgeEntry
        kinds = {
            row[0] for row in
            db.query(AgentKnowledgeEntry.kind)
            .filter(AgentKnowledgeEntry.agent_config_id == agent_id,
                    AgentKnowledgeEntry.is_active.is_(True))
            .distinct().all()
        }
    except Exception as e:
        logger.warning(f"[VOICE-KB] состав базы не прочитан: {e}")
        kinds = set()
    if kinds or getattr(agent, "kb_namespace", None):
        names.add("search_knowledge_base")
    if "product" in kinds:
        names.add("find_products")
    return names


def merge_kb_functions(functions, wanted: set):
    """
    Чистая функция: список/словарь функций карточки → тот же формат, но с
    KB_VOICE_LEGACY и чужими KB_VOICE_FUNCTIONS выброшенными и `wanted`
    добавленными. Общая реализация для реактивной правки кабинета
    (api/agent.py) и живого пересчёта на звонке (ниже).
    """
    drop = set(KB_VOICE_FUNCTIONS) | set(KB_VOICE_LEGACY)
    if isinstance(functions, dict) and "enabled_functions" in functions:
        names = [n for n in list(functions.get("enabled_functions", [])) if n not in drop]
        names.extend(sorted(wanted))
        return {"enabled_functions": names}
    items = list(functions) if isinstance(functions, list) else []
    items = [f for f in items if (f.get("name") if isinstance(f, dict) else f) not in drop]
    items.extend({"name": n, "description": KB_VOICE_FUNCTIONS[n]} for n in sorted(wanted))
    return items


def apply_live_kb_functions(db, assistant, agent) -> None:
    """
    Подставить в карточку голоса (В ПАМЯТИ, не в базу) функции знаний,
    пересчитанные по текущему состоянию базы — вызывать прямо перед стартом
    звонка/сессии, рядом с подменой system_prompt.

    Использует set_committed_value, тот же приём, что и для system_prompt и
    greeting_message в api/sip_gateway.py: карточка в БД не меняется, сессия
    получает верные функции независимо от того, что хранится в колонке.
    """
    if agent is None:
        return
    try:
        from sqlalchemy.orm.attributes import set_committed_value
        wanted = kb_function_names(db, agent)
        merged = merge_kb_functions(getattr(assistant, "functions", None), wanted)
        set_committed_value(assistant, "functions", merged)
    except Exception as e:
        logger.warning(f"[VOICE-KB] функции знаний не пересчитаны: {e}")


# ============================================================================
# Онлайн-запись на звонке (ветка 1811-niche-admin-speed)
# ============================================================================

BOOKING_VOICE_FUNCTIONS = {
    "find_booking_slots": "Находит ближайшее свободное время для записи по услуге, мастеру и дню.",
    "book_appointment": "Записывает клиента на согласованное время; номер берёт из звонка.",
    "client_bookings": "Предстоящие записи клиента по номеру звонка: когда, что, подтверждена ли, можно ли менять.",
    "change_booking": "Подтверждает, переносит или отменяет запись клиента (перенос и отмена — после его согласия).",
}


def _apply_live_set(assistant, catalog: Dict[str, str], enabled: bool) -> None:
    """Включить (enabled) или снять на карточке голоса В ПАМЯТИ набор функций catalog {имя: описание}."""
    from sqlalchemy.orm.attributes import set_committed_value
    functions = getattr(assistant, "functions", None)
    names = set(catalog)
    if isinstance(functions, dict) and "enabled_functions" in functions:
        items = [n for n in list(functions.get("enabled_functions", [])) if n not in names]
        if enabled:
            items.extend(sorted(names))
        merged = {"enabled_functions": items}
    else:
        items = list(functions) if isinstance(functions, list) else []
        items = [f for f in items if (f.get("name") if isinstance(f, dict) else f) not in names]
        if enabled:
            items.extend({"name": n, "description": d} for n, d in sorted(catalog.items()))
        merged = items
    set_committed_value(assistant, "functions", merged)


def apply_live_booking_functions(db, assistant, owner_user_id) -> None:
    """
    Включить на карточке голоса В ПАМЯТИ функции записи, если у владельца включён модуль «Запись»
    (тот же приём, что apply_live_kb_functions: в базе карточка не меняется). Нет записи — снять.
    """
    try:
        from backend.models.user import User
        from backend.services.business_profile import modules_of
        user = db.query(User).filter(User.id == owner_user_id).first() if owner_user_id else None
        _apply_live_set(assistant, BOOKING_VOICE_FUNCTIONS, bool(user is not None and modules_of(user).get("booking")))
    except Exception as e:
        logger.warning(f"[VOICE-BOOKING] функции записи не применены: {e}")


# Заказ на звонке (05.12.2026, суши-доставка): голосовой агент собирал заказ, а оформить его не мог —
# заказ оставался в стенограмме. place_order — functions/order_voice.py.
ORDER_VOICE_FUNCTIONS = {
    "place_order": "Оформляет заказ со звонка: сверяет позиции с меню, считает сумму с доставкой, "
                   "оформляет после согласия клиента; номер берёт из звонка.",
}


def apply_live_order_functions(db, assistant, owner_user_id) -> None:
    """Включить на карточке голоса В ПАМЯТИ оформление заказа, если у владельца включены «Заказы». Нет — снять."""
    try:
        from backend.models.user import User
        from backend.services.order_service import orders_enabled
        user = db.query(User).filter(User.id == owner_user_id).first() if owner_user_id else None
        _apply_live_set(assistant, ORDER_VOICE_FUNCTIONS, orders_enabled(user))
    except Exception as e:
        logger.warning(f"[VOICE-ORDER] функции заказа не применены: {e}")


# ============================================================================
# Узнавание клиента на звонке (ветка 2110-client-memory)
# ============================================================================

CLIENT_VOICE_FUNCTIONS = {
    "find_client": "Находит клиента в базе по имени, компании, нише или прежнему номеру "
                   "и возвращает его карточку с историей общения.",
}


def apply_live_client_functions(assistant, enabled: bool) -> None:
    """
    Включить (или снять) на карточке голоса В ПАМЯТИ функцию узнавания клиента
    find_client — тем же приёмом, что apply_live_kb_functions. Включаем только
    там, где она нужна: входящий с незнакомого номера и браузерный тест агента.
    На исходящем и на входящем со знакомого номера клиент уже известен, а
    лишний инструмент удлиняет каждый ответ модели.
    """
    try:
        from sqlalchemy.orm.attributes import set_committed_value
        functions = getattr(assistant, "functions", None)
        names = set(CLIENT_VOICE_FUNCTIONS)
        if isinstance(functions, dict) and "enabled_functions" in functions:
            items = [n for n in list(functions.get("enabled_functions", [])) if n not in names]
            if enabled:
                items.extend(sorted(names))
            merged = {"enabled_functions": items}
        else:
            items = list(functions) if isinstance(functions, list) else []
            items = [f for f in items if (f.get("name") if isinstance(f, dict) else f) not in names]
            if enabled:
                items.extend({"name": n, "description": d} for n, d in sorted(CLIENT_VOICE_FUNCTIONS.items()))
            merged = items
        set_committed_value(assistant, "functions", merged)
    except Exception as e:
        logger.warning(f"[VOICE-KB] функция узнавания клиента не применена: {e}")
