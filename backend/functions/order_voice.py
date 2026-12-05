"""
Заказ на ЗВОНКЕ (ветка 0312-2026, 05.12.2026, суши-доставка «Суши Юми»): place_order.

До этого голосовой агент собирал заказ на звонке (блюда, доставка или самовывоз, адрес, время), а оформить
его не мог: функции заказа на звонке не было, разбор после звонка заказ тоже не создавал — заказ оставался
только в стенограмме, владелец его не видел в «Заказах», клиенту не уходили итог и QR.

Как у переписки (services/order_tools.py), правила одни — services/order_service.py (только меню и наличие,
доставка — с адресом). Два шага, как change_booking: первый вызов проверяет позиции по меню и считает сумму
с доставкой (ничего не пишет в базу) и возвращает итог; агент называет его клиенту; второй вызов с
client_agreed=true оформляет заказ, только если ПОСЛЕ итога клиент что-то ответил (по стенограмме звонка) —
модель не может оформить заказ, не назвав клиенту сумму. Номер клиента — из звонка, карточку CRM находит
или заводит booking_service.resolve_contact. Владельцу — то же сообщение в Telegram, что у заказа бота.

На карточку голоса функция включается В ПАМЯТИ перед звонком, только если у владельца включены заказы
(agent_voice_context.apply_live_order_functions).

Звонок c03e8773 (05.12.2026): итог назван, клиент трижды сказал «да» («оо, болот»), агент ответил «Заказыңыз
кабыл алынды» — а второй вызов с client_agreed=true так и не сделал: заказа нет. Теперь первый шаг запоминает
позиции, адрес и номер, и в конце звонка finalize_call (SIP-роут, до разбора звонка) оформляет заказ сам, если
ПОСЛЕ итога клиент согласился (booking_confirm.client_consent — те же «да / ооба / болот / макул», «нет» последним
побеждает), а заказ на этом звонке ещё не оформлен. В заметке заказа — «оформлен по согласию клиента в конце
звонка», в журнале звонка — строка.
"""

import copy
import hashlib
import json
import time as _time
from typing import Any, Dict, List, Optional

from backend.core.logging import get_logger
from backend.functions.base import FunctionBase
from backend.functions.booking_voice import _call_channel, _call_key, _call_phone, _owner, _user_turns
from backend.functions.registry import register_function

logger = get_logger(__name__)

_PENDING: Dict[tuple, Dict[str, Any]] = {}
_PLACED: Dict[str, float] = {}      # звонок → когда агент сам оформил заказ (конец звонка его не дублирует)
PENDING_TTL = 900
AUTO_NOTE = "Оформлен по согласию клиента в конце звонка — сверьте с записью звонка"


def _raw_items(arguments: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for it in (arguments.get("items") or [])[:50]:
        if isinstance(it, str):
            it = {"product": it}
        if not isinstance(it, dict):
            continue
        out.append({"title": it.get("product") or it.get("title") or it.get("name"),
                    "entry_id": it.get("product_id") or it.get("id"),
                    "qty": it.get("qty") or it.get("quantity") or 1,
                    "size": it.get("size"), "color": it.get("color")})
    return out


# Голосом блюдо называют «как слышат»: «кола» вместо «Coca-Cola 1 л», «филадельфия» вместо «Филадельфия лайт».
# Кириллица → латиница и сведение похожих букв (c/k, w/v, y/i), чтобы «кола» и «Coca-Cola» совпали.
_TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "j", "з": "z", "и": "i",
    "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "ң": "n", "о": "o", "ө": "o", "п": "p", "р": "r",
    "с": "s", "т": "t", "у": "u", "ү": "u", "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sh",
    "ъ": "", "ы": "i", "ь": "", "э": "e", "ю": "yu", "я": "ya",
})


def _fold(text: str) -> str:
    import re
    s = (text or "").lower().translate(_TRANSLIT)
    s = s.replace("c", "k").replace("q", "k").replace("w", "v").replace("y", "i").replace("x", "ks")
    return " ".join(re.split(r"[^a-z0-9]+", s)).strip()


def _menu_match(db, user, name: str):
    """(позиция, None) — одна подходящая по звучанию; (None, [названия]) — уточнить у клиента."""
    import difflib
    from backend.models.agent_knowledge import AgentKnowledgeEntry
    q = _fold(name)
    if not q:
        return None, []
    rows = (db.query(AgentKnowledgeEntry)
            .filter(AgentKnowledgeEntry.user_id == user.id, AgentKnowledgeEntry.kind == "product",
                    AgentKnowledgeEntry.is_active.is_(True)).limit(2000).all())
    words = [w for w in q.split() if len(w) >= 3]
    hits, scored = [], []
    for e in rows:
        t = _fold(e.title)
        tw = t.split()
        joined = t.replace(" ", "")
        # каждое слово запроса — начало слова названия или кусок слитного названия («kola» в «kokakola»)
        if words and all(any(x.startswith(w) for x in tw) or w in joined for w in words):
            hits.append(e)
        scored.append((difflib.SequenceMatcher(None, q, t).ratio(), e))
    if len(hits) == 1:
        return hits[0], []
    if hits:
        return None, [e.title for e in hits[:6]]
    scored.sort(key=lambda x: -x[0])
    return None, [e.title for r, e in scored[:5] if r >= 0.45]


def _resolve_names(db, user, osvc, raw: List[Dict[str, Any]]) -> None:
    """Названия, которых нет в меню дословно, — по звучанию; не нашли или похожих несколько — OrderError с вариантами."""
    for it in raw:
        if it.get("entry_id") or not it.get("title"):
            continue
        if osvc.find_product(db, user.id, None, it["title"]) is not None:
            continue
        row, options = _menu_match(db, user, it["title"])
        if row is not None:
            it["entry_id"] = str(row.id)
            continue
        if options:
            raise osvc.OrderError(f"«{it['title']}» в меню нет дословно. Похожие: " + "; ".join(options)
                                  + " — уточни у клиента, что из этого")
        raise osvc.OrderError(f"«{it['title']}» нет в меню — скажи клиенту и предложи похожее из меню")


def _fingerprint(items: List[Dict[str, Any]], delivery_type: str) -> str:
    """Что определяет сумму: позиции и доставка. Адрес, время, имя и оплату клиент может поправить после итога."""
    rows = sorted(f"{i.get('entry_id') or ''}|{i.get('title')}|{i.get('size') or ''}|{i.get('color') or ''}|{i.get('qty')}"
                  for i in items)
    return hashlib.sha1(json.dumps([rows, delivery_type], ensure_ascii=False).encode()).hexdigest()[:16]


def _delivery_type(arguments: Dict[str, Any]) -> str:
    return "pickup" if str(arguments.get("delivery_type") or "").lower() in ("pickup", "самовывоз") else "delivery"


def _delivery_text(osvc, delivery_type: str, fee, cfg: Optional[Dict[str, Any]]) -> str:
    """Звонок c03e8773: «Доставка — Яндекс, оплачивается отдельно» в базе знаний, а в «Заказы → Настройки» доставка
    0 сом — итог говорил «доставка бесплатно», и агент так и сказал клиенту. Есть «Условия доставки» — они."""
    if delivery_type == "pickup":
        return "самовывоз"
    if fee:
        return f"доставка {osvc.money(fee)}"
    note = str((cfg or {}).get("delivery_note") or "").strip()
    if note:
        return f"доставка: {note}"
    return "доставка бесплатно"


def _summary(osvc, clean, delivery_type, fee, total, arguments, cfg=None) -> Dict[str, Any]:
    lines = []
    for it in clean:
        qty = int(it.get("qty") or 1)
        var = ", ".join(x for x in (it.get("size"), it.get("color")) if x)
        lines.append(f"{it['title']}" + (f" ({var})" if var else "") + (f" × {qty}" if qty > 1 else "")
                     + f": {osvc.money(float(it.get('price') or 0) * qty)}")
    out = {"items": lines, "total": osvc.money(total), "delivery": _delivery_text(osvc, delivery_type, fee, cfg)}
    if delivery_type == "delivery" and arguments.get("address"):
        out["address"] = str(arguments["address"])[:300]
    if arguments.get("delivery_when"):
        out["when"] = str(arguments["delivery_when"])[:120]
    return out


def _place(db, user, osvc, raw, args: Dict[str, Any], phone, dtype: str, channel: str, note_extra: str = ""):
    note = " · ".join(x for x in (str(args.get("note") or "").strip(), note_extra) if x) or None
    o = osvc.create_order(db, user, items=copy.deepcopy(raw), client_name=args.get("client_name"), client_phone=phone,
                          delivery_type=dtype, address=args.get("address"), delivery_when=args.get("delivery_when"),
                          payment_method=args.get("payment_method"), note=note, source="bot", channel=channel)
    db.commit()
    osvc.schedule(osvc.notify_owner_new_order(user.id, o.id))
    return o


def finalize_call(call_key: str, transcript) -> Optional[Dict[str, Any]]:
    """Конец звонка: итог назван, клиент согласился, а агент не сделал второй вызов — оформить заказ кодом.

    None — на звонке заказа не собирали. Иначе {"line": строка журнала, "level", "order_number"?}."""
    key = str(call_key or "")
    pending = [(k, v) for k, v in list(_PENDING.items()) if k[0] == key]
    for k, _v in pending:
        _PENDING.pop(k, None)
    placed = _PLACED.pop(key, None)
    if not pending:
        return None
    if placed is not None:
        return {"line": "Заказ на звонке уже оформлен агентом; более поздний итог без подтверждения не оформляем — "
                        "разбор после звонка сверит заказ со стенограммой", "level": "warning"}
    _k, p = max(pending, key=lambda kv: kv[1]["at"])
    if not p.get("user_id") or p.get("turns") is None:
        return None
    from backend.services.booking_confirm import client_consent
    users = [t for t in (getattr(transcript, "turns", None) or [])
             if t.get("role") == "user" and (t.get("text") or "").strip()]
    verdict, said = None, ""
    for t in users[p["turns"]:]:
        v = client_consent(t["text"])
        if v is not None:
            verdict, said = v, t["text"].strip()
    if verdict != "yes":
        why = "клиент отказался или передумал" if verdict == "no" else "клиент на итог не ответил согласием"
        return {"line": f"Итог заказа назван, но заказ не оформлен: {why} — разбор после звонка проверит стенограмму",
                "level": "warning"}
    from backend.db.session import SessionLocal
    from backend.models.user import User
    from backend.services import order_service as osvc
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.id == p["user_id"]).first()
        if user is None or not osvc.orders_enabled(user):
            return None
        o = _place(db, user, osvc, p["raw"], p["args"], p.get("phone"), p["dtype"], p.get("channel") or "call",
                   note_extra=AUTO_NOTE)
        logger.warning(f"[VOICE-ORDER] call {key}: client agreed («{said[:60]}»), model skipped client_agreed — "
                       f"order №{o.number} placed by code")
        return {"line": f"Заказ № {o.number} на {osvc.money(o.total)} оформлен кодом: клиент согласился с итогом "
                        f"(«{said[:80]}»), а агент не вызвал place_order с client_agreed", "level": "warning",
                "order_number": o.number}
    except osvc.OrderError as e:
        db.rollback()
        return {"line": f"Заказ в конце звонка не оформлен: {e} — разбор после звонка проверит стенограмму",
                "level": "warning"}
    except Exception as e:
        db.rollback()
        logger.error(f"[VOICE-ORDER] finalize failed for call {key}: {e}", exc_info=True)
        return {"line": "Заказ в конце звонка не оформлен (сбой) — разбор после звонка проверит стенограмму",
                "level": "warning"}
    finally:
        db.close()


@register_function
class PlaceOrderFunction(FunctionBase):
    """Оформить заказ клиента на звонке (доставка или самовывоз)."""

    @classmethod
    def get_name(cls) -> str:
        return "place_order"

    @classmethod
    def get_display_name(cls) -> str:
        return "Заказы: оформить заказ со звонка"

    @classmethod
    def get_description(cls) -> str:
        # Звонок d639b60a (05.12.2026): бэкенд перед place_order искал блюда через find_products («названия как в меню
        # (find_products)» в описании) — лишний круг, а при сбое поиска итог не считался минуту. place_order сам находит
        # блюдо по названию «как сказал клиент». Пожелания («без соуса», «не острое») — в note: владелец видит их в заказе.
        return ("Оформить заказ клиента. Два шага. Когда знаешь блюда и количество, доставка или самовывоз и адрес "
                "для доставки — СРАЗУ вызови без client_agreed (find_products перед этим не нужен: функция сама найдёт "
                "блюдо по названию, как его сказал клиент): система сверит позиции с меню и наличием и вернёт итог с "
                "точной суммой и доставкой. Назови клиенту этот итог своими словами и спроси, всё ли верно и как "
                "оплатит. Согласился — вызови ещё раз с теми же позициями и client_agreed=true: только тогда заказ "
                "оформлен, до этого не говори, что оформила. Поправил заказ — вызови заново без client_agreed. "
                "Все пожелания клиента к заказу (без соуса, не острое, без лука, приборы, домофон) — в note. "
                "Номер телефона система возьмёт из звонка — не спрашивай его. Клиент просит «как в прошлый раз» / "
                "«то же самое» — repeat_last=true (items — только то, что он добавляет).")

    @classmethod
    def get_parameters(cls) -> Dict[str, Any]:
        return {"type": "object", "properties": {
            "items": {"type": "array", "description": "Позиции заказа — названия как в прайсе или как сказал клиент",
                      "items": {"type": "object", "properties": {
                          "product": {"type": "string", "description": "Название блюда или товара из меню"},
                          "product_id": {"type": "string", "description": "id из find_products, если есть"},
                          "qty": {"type": "integer", "description": "Сколько штук (порций)"},
                          "size": {"type": "string", "description": "Размер, если у позиции есть размеры"},
                          "color": {"type": "string", "description": "Цвет, если у позиции есть цвета"},
                      }, "required": ["product"]}},
            "delivery_type": {"type": "string", "enum": ["delivery", "pickup"],
                              "description": "delivery — доставка, pickup — самовывоз"},
            "address": {"type": "string", "description": "Адрес доставки: улица, дом, квартира, подъезд, этаж"},
            "delivery_when": {"type": "string", "description": "К какому времени: «как можно скорее» или время"},
            "payment_method": {"type": "string", "enum": ["cash", "qr", "card", "transfer"],
                               "description": "Как оплатит: cash — наличными, qr — по QR"},
            "client_name": {"type": "string", "description": "Как зовут клиента"},
            "client_phone": {"type": "string", "description": "Номер клиента — только если система ответила, "
                                                              "что номер звонка не определился"},
            "note": {"type": "string", "description": "Пожелания клиента к заказу словами клиента: без соуса, не острое, "
                                                      "без лука, соус отдельно, приборы на сколько человек, домофон, "
                                                      "подъезд — всё, что важно кухне и курьеру"},
            "client_agreed": {"type": "boolean", "description": "true — клиент согласился с названным итогом"},
            "repeat_last": {"type": "boolean", "description": "true — клиент хочет то же, что в прошлый раз: позиции, "
                                                              "адрес, оплата и пожелания возьмутся из его прошлого "
                                                              "заказа; items — только добавки (можно пусто)"},
        }, "required": ["items", "delivery_type"]}

    @staticmethod
    async def execute(arguments: Dict[str, Any], context: Dict[str, Any] = None) -> Dict[str, Any]:
        from backend.db.session import SessionLocal
        from backend.services import order_service as osvc
        context = context or {}
        args = dict(arguments or {})
        db = SessionLocal()
        try:
            user = _owner(db, context.get("assistant_config"))
            if user is None or not osvc.orders_enabled(user):
                return {"ok": False, "error": "Заказы выключены — скажи, что администратор перезвонит и оформит заказ"}
            raw = _raw_items(args)
            dtype = _delivery_type(args)
            phone = _call_phone(db, context)
            on_call = context.get("websocket") is not None and getattr(context.get("websocket"), "call_id", None)
            if not phone and on_call:
                # звонок WhatsApp со скрытого номера: без телефона курьер не дозвонится
                from backend.utils.phone import normalize_phone_e164
                phone = normalize_phone_e164(args.get("client_phone") or "") if args.get("client_phone") else None
                if not phone:
                    return {"ok": False, "error": "Номер звонка не определился — спроси номер телефона клиента и "
                                                  "вызови place_order ещё раз с client_phone"}
            last = None
            if args.get("repeat_last"):
                # «как в прошлый раз» (05.12.2026): позиции, адрес, оплата и пожелания прошлого заказа этого номера
                raw, args, last = osvc.apply_repeat(db, user.id, args, raw, phone=phone)
                dtype = _delivery_type(args)
            _resolve_names(db, user, osvc, raw)
            clean = osvc.clean_items(db, user, raw, strict=True)
            if dtype == "delivery" and not str(args.get("address") or "").strip():
                db.rollback()
                return {"ok": False, "error": "Для доставки нужен адрес — спроси улицу, дом и квартиру"}
            cfg = osvc.get_settings(db, user.id)
            _sub, fee, total = osvc.totals(clean, dtype, cfg, address=args.get("address"))
            short = osvc.min_order_error(_sub, dtype, cfg)
            if short:
                db.rollback()
                return {"ok": False, "error": short}
            key = (_call_key(context), _fingerprint(clean, dtype))
            now = _time.time()
            for k in [k for k, v in _PENDING.items() if now - v["at"] > PENDING_TTL]:
                _PENDING.pop(k, None)
            for k in [k for k, at in _PLACED.items() if now - at > PENDING_TTL]:
                _PLACED.pop(k, None)
            pend = _PENDING.get(key)
            turns = _user_turns(context)
            if not args.get("client_agreed") or pend is None:
                db.rollback()
                _PENDING[key] = {"at": now, "turns": turns, "user_id": str(user.id), "raw": copy.deepcopy(raw),
                                 "args": {k: args.get(k) for k in ("client_name", "address", "delivery_when",
                                                                   "payment_method", "note")},
                                 "phone": phone, "dtype": dtype, "channel": _call_channel(db, context)}
                summary = _summary(osvc, clean, dtype, fee, total, args, cfg)
                zone = osvc.zone_for(cfg, args.get("address")) if dtype == "delivery" else None
                if zone and zone.get("eta"):
                    summary["delivery_time"] = f"{zone['name']}: доставка обычно {zone['eta']}"
                if last is not None:
                    summary["repeated_from"] = f"как заказ № {last.number} ({osvc.fmt_local(osvc._aware(last.created_at))})"
                    if args.get("note"):
                        summary["note"] = str(args["note"])[:200]
                if dtype == "pickup" and cfg.get("pickup_address"):
                    summary["pickup_address"] = cfg["pickup_address"]
                return {"ok": False, "needs_client_answer": True, "summary": summary,
                        "next": "Заказ ЕЩЁ НЕ оформлен. Сразу скажи клиенту итог одной-двумя фразами: что в заказе, "
                                "сумма, доставка или самовывоз, время — и спроси, всё ли верно и как оплатит. Цены — "
                                "только эти; если раньше называла другие, поправься этими. Не объявляй, что сейчас "
                                "назовёшь итог или будешь считать, — просто назови. Согласился — СРАЗУ вызови "
                                "place_order с теми же позициями и client_agreed=true и только после ответа системы "
                                "скажи, что заказ принят. Поправил — вызови заново без client_agreed."}
            if turns is not None and pend.get("turns") is not None and turns <= pend["turns"]:
                db.rollback()
                return {"ok": False, "needs_client_answer": True,
                        "error": "Клиент ещё не ответил на итог — сначала назови его и дождись ответа"}
            if turns is None and now - pend["at"] < 2:
                db.rollback()
                return {"ok": False, "needs_client_answer": True,
                        "error": "Сначала назови клиенту итог и дождись ответа"}
            o = _place(db, user, osvc, raw, args, phone, dtype, _call_channel(db, context))
            _PENDING.pop(key, None)
            _PLACED[key[0]] = now
            out = {"ok": True, "done": "ordered", "order_number": o.number, "total": osvc.money(o.total),
                   "next": "Подтверди одной фразой: заказ принят, сумма и время. Итог и всё для оплаты клиенту "
                           "придут в мессенджер сразу после звонка — реквизиты и номер карты не диктуй."}
            if (o.payment_method or "") in ("qr", "transfer"):
                # 05.12.2026: QR уходит в мессенджер после звонка (разбор звонка или страховка order_payment),
                # чек клиент присылает туда же — агент переписки проверит его сам
                out["next"] = ("Подтверди одной фразой: заказ принят, сумма и время. QR для оплаты придёт в WhatsApp "
                               "сразу после звонка — после оплаты пусть пришлёт чек туда же. Реквизиты не диктуй.")
                if cfg.get("pay_first"):
                    # «сначала оплата»: кухня возьмёт заказ после проверки чека — «принят» не говорим
                    out["next"] = ("Скажи одной фразой: заказ оформлен, сумма; QR для оплаты придёт в WhatsApp сразу после "
                                   "звонка — после оплаты пусть пришлёт чек туда же, и заказ сразу уйдёт на кухню. "
                                   "Не говори, что заказ уже принят или готовится. Реквизиты не диктуй.")
            if o.delivery_type == "pickup" and cfg.get("pickup_address"):
                out["pickup_address"] = cfg["pickup_address"]
            return out
        except osvc.OrderError as e:
            db.rollback()
            return {"ok": False, "error": f"{e}. Уточни у клиента и вызови place_order заново без client_agreed."}
        except Exception as e:
            db.rollback()
            logger.error(f"[VOICE-ORDER] place failed: {e}", exc_info=True)
            return {"ok": False, "error": "Не получилось оформить заказ — скажи, что администратор перезвонит и "
                                          "подтвердит заказ"}
        finally:
            db.close()
