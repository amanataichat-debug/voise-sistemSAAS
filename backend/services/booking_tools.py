"""
Инструменты онлайн-записи для агента (ветка 1811-niche-admin-speed): переписка (PostCall) и чат
владельца. Голосовой агент на звонке использует ту же логику через functions/book_appointment.py.

  find_booking_slots  — ближайшие свободные времена (услуга, мастер, день)
  create_booking      — записать клиента на согласованное время
  reschedule_booking  — перенести запись
  cancel_booking      — отменить запись
  list_bookings       — записи на день / ближайшие записи клиента

Даются агенту, только если у владельца включён модуль «Запись» (профиль бизнеса). В разборе
переписки (surface=postcall) бот записывает ТОЛЬКО клиента, чьё обращение разбирает.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from backend.services import booking_service as bs

logger = logging.getLogger(__name__)

TOOL_NAMES = {"find_booking_slots", "create_booking", "reschedule_booking", "cancel_booking", "list_bookings",
              "add_to_waitlist", "answer_waitlist_offer", "check_prepay_receipt"}
MAX_GUESTS = 4

TOOLS = [
    {
        "type": "function",
        "name": "find_booking_slots",
        "description": (
            "Онлайн-запись: найти свободное время. Вызывай, когда клиент хочет записаться или спрашивает, есть ли "
            "время. Клиент назвал примерное время («в 3», «после 18», «вечером») — передай его в time: вернутся окна "
            "в это время или ближайшие до и после него. Клиент просит показать, что свободно на день, — all_day=true: "
            "вернётся day_list, все свободные часы дня столбиком, отправь их клиенту как есть. Иначе предложи 2–3 "
            "варианта словами, не всю сетку. Услугу и мастера можно назвать словами — система найдёт сама."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "service": {"type": "string", "description": "Услуга словами или id из каталога (например «маникюр с покрытием»)"},
                "services": {"type": "array", "items": {"type": "string"},
                             "description": "Несколько услуг в один визит подряд (маникюр + педикюр) — вместо service"},
                "master": {"type": "string", "description": "Имя мастера, если клиент просит конкретного. Пусто — любой свободный"},
                "date": {"type": "string", "description": "С какого дня искать: YYYY-MM-DD, «сегодня», «завтра», «в субботу». Пусто — с сегодня"},
                "time": {"type": "string", "description": "Примерное время словами клиента: «15:00», «в 3», «после 18», «вечером»"},
                "all_day": {"type": "boolean", "description": "Показать все свободные часы дня из date (список столбиком)"},
                "guests": {"type": "integer", "description": "Сколько человек придут ВМЕСТЕ на одно время (пара, подруги, семья): 2–4. "
                                                             "Вернутся только времена, где свободно столько мастеров"},
                "count": {"type": "integer", "description": "Сколько вариантов вернуть (по умолчанию 3)"},
            },
        },
    },
    {
        "type": "function",
        "name": "create_booking",
        "description": (
            "Онлайн-запись: записать клиента на время из find_booking_slots. В переписке с клиентом — В ДВА ШАГА: "
            "первый вызов (без confirmation_id) ничего не записывает, а проверяет время и возвращает card (итог записи "
            "целиком: услуга, день, время, длительность, цена, предоплата, адрес) и confirmation_id — отправь клиенту "
            "card одним сообщением и спроси, записывать ли. Когда клиент ответит согласием, "
            "вызови create_booking с confirmation_id: запись выполнится (код сам проверит, что клиент сказал «да»). "
            "В чате владельца запись выполняется сразу."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "Начало, ISO по Бишкеку: 2026-11-20T15:00 (или поле start из find_booking_slots)"},
                "service": {"type": "string", "description": "Услуга словами или id"},
                "services": {"type": "array", "items": {"type": "string"},
                             "description": "Несколько услуг в один визит подряд — вместо service"},
                "master": {"type": "string", "description": "Имя мастера (необязательно)"},
                "agent_contact_id": {"type": "string", "description": "Клиент (карточка CRM). В переписке — текущий клиент"},
                "client_name": {"type": "string", "description": "Имя клиента, если карточки нет"},
                "client_phone": {"type": "string", "description": "Телефон клиента, если карточки нет"},
                "note": {"type": "string", "description": "Комментарий к записи (пожелания клиента)"},
                "guests": {"type": "integer", "description": "Сколько человек на одно время (2–4): каждому свой мастер, "
                                                             "одна услуга на всех (или guest_services)"},
                "guest_names": {"type": "array", "items": {"type": "string"},
                                "description": "Имена гостей группы по порядку (первый — сам клиент), если назвал"},
                "guest_services": {"type": "array", "items": {"type": "string"},
                                   "description": "Услуга каждого гостя по порядку, если у гостей разные услуги"},
                "confirmation_id": {"type": "string", "description": "Из первого вызова — когда клиент согласился с итогом"},
            },
        },
    },
    {
        "type": "function",
        "name": "reschedule_booking",
        "description": ("Онлайн-запись: перенести запись клиента на другое время (сначала найди свободное через "
                        "find_booking_slots). В переписке — в два шага, как create_booking: итог клиенту → его «да» → "
                        "вызов с confirmation_id."),
        "parameters": {
            "type": "object",
            "properties": {
                "booking_id": {"type": "string", "description": "Id записи. Пусто — ближайшая запись клиента"},
                "agent_contact_id": {"type": "string", "description": "Клиент, если id записи не знаешь"},
                "new_start": {"type": "string", "description": "Новое время, ISO по Бишкеку: 2026-11-21T12:00"},
                "confirmation_id": {"type": "string", "description": "Из первого вызова — когда клиент согласился"},
            },
        },
    },
    {
        "type": "function",
        "name": "cancel_booking",
        "description": ("Онлайн-запись: отменить запись клиента (когда он сам просит отменить). В переписке — в два шага: "
                        "итог клиенту → его «да» → вызов с confirmation_id."),
        "parameters": {
            "type": "object",
            "properties": {
                "booking_id": {"type": "string", "description": "Id записи. Пусто — ближайшая запись клиента"},
                "agent_contact_id": {"type": "string", "description": "Клиент, если id записи не знаешь"},
                "reason": {"type": "string", "description": "Причина отмены словами клиента"},
                "confirmation_id": {"type": "string", "description": "Из первого вызова — когда клиент согласился"},
            },
        },
    },
    {
        "type": "function",
        "name": "list_bookings",
        "description": "Онлайн-запись: кто записан на день (для владельца) или ближайшие записи клиента.",
        "parameters": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "День: YYYY-MM-DD, «сегодня», «завтра». Пусто — сегодня"},
                "days": {"type": "integer", "description": "Сколько дней показать (по умолчанию 1)"},
                "agent_contact_id": {"type": "string", "description": "Только записи этого клиента (ближайшие)"},
                "unconfirmed_only": {"type": "boolean",
                                     "description": "Только записи, которые клиент ещё не подтвердил (для звонков-подтверждений)"},
            },
        },
    },
    {
        "type": "function",
        "name": "add_to_waitlist",
        "description": (
            "Лист ожидания: свободного времени под клиента нет (find_booking_slots пусто или всё не подходит) — "
            "поставить его в очередь. Освободится подходящее время — клиенту придёт сообщение, ответить «да» можно "
            "30 минут. Спроси, какие дни и время суток подходят, и к какому мастеру (или к любому)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "service": {"type": "string", "description": "Услуга (название из прайса)"},
                "master": {"type": "string", "description": "Мастер; пусто — любой"},
                "date_from": {"type": "string", "description": "С какого дня, YYYY-MM-DD (пусто — сегодня)"},
                "date_to": {"type": "string", "description": "По какой день, YYYY-MM-DD (пусто — две недели)"},
                "time_from": {"type": "string", "description": "Не раньше, ЧЧ:ММ (например, «после 18» → 18:00)"},
                "time_to": {"type": "string", "description": "Не позже, ЧЧ:ММ (начало визита)"},
                "note": {"type": "string", "description": "Пожелание клиента"},
                "agent_contact_id": {"type": "string", "description": "Клиент (в переписке — текущий)"},
            },
            "required": ["service"],
        },
    },
    {
        "type": "function",
        "name": "answer_waitlist_offer",
        "description": (
            "Ответ клиента на предложение из листа ожидания («освободилось время… записать вас?»): accept=true — "
            "записать на это время сразу (итог второй раз не спрашивать), accept=false — не подходит (ждём другое), "
            "stop=true — больше не нужно (убрать из листа)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "accept": {"type": "boolean"},
                "stop": {"type": "boolean"},
                "agent_contact_id": {"type": "string", "description": "Клиент (в переписке — текущий)"},
            },
            "required": ["accept"],
        },
    },
]


from backend.services import prepay_receipt as _prepay_receipt  # noqa: E402

TOOLS.append(_prepay_receipt.TOOL)


def booking_enabled(db: Session, user) -> bool:
    try:
        from backend.services.business_profile import modules_of
        return bool(user is not None and modules_of(user).get("booking"))
    except Exception:
        return False


def augment(tools: list, agent_config, db: Session) -> list:
    """Домешать инструменты записи (Chat Completions формат), если у владельца включена запись."""
    try:
        from backend.models.user import User
        from backend.services.agent_tools import to_chat_completions_tools
        user = db.query(User).filter(User.id == agent_config.user_id).first()
        if not booking_enabled(db, user):
            return tools
        from backend.services import salon_ai_tools
        have = {(t.get("function") or {}).get("name") for t in tools}
        return tools + [t for t in to_chat_completions_tools(TOOLS + salon_ai_tools.TOOLS)
                        if t["function"]["name"] not in have]
    except Exception as e:
        logger.warning(f"[BOOKING-TOOLS] augment skipped: {e}")
        return tools


PROMPT_BLOCK = (
    "\n\n## Онлайн-запись\n"
    "Клиент хочет записаться или спрашивает про время: find_booking_slots → предложи 2–3 ближайших варианта "
    "словами → клиент выбрал → create_booking. Клиент назвал примерное время — передай его в time (найдутся окна "
    "в это время или ближайшие до и после). Просит показать, что свободно на день, — all_day=true и отправь "
    "day_list столбиком. В переписке с клиентом запись, перенос и отмена идут в ДВА шага: первый вызов "
    "возвращает card (итог записи целиком) и confirmation_id — отправь card клиенту одним сообщением как есть "
    "и спроси «Записываю?»; после его согласия вызови тот же инструмент с confirmation_id — только тогда запись "
    "выполнится. "
    "Не выдумывай свободные окна и цены — только из ответов инструментов. Несколько услуг за один визит — "
    "services списком. Перенос — найди новое время и reschedule_booking; отмена по просьбе клиента — "
    "cancel_booking. Напоминание клиенту придёт само. "
    "Цену называй как в поле price_text (диапазон «1 500–2 500 сом» — так и говори, точную назовёт мастер). "
    "Если в ответе create_booking есть prepay — сразу после итога отправь QR из prepay.qr_file_id файлом с "
    "короткой подписью: сумма и «после оплаты пришлите чек» (условия отмены — только если клиент спросит); "
    "нет prepay.qr_file_id — одно короткое сообщение: сумма и как внести (prepay.how). Запись подтвердят после оплаты. "
    "Придут несколько человек ВМЕСТЕ на одно время (пара, подруги, мама с дочкой) — guests=N в find_booking_slots "
    "и в create_booking (имена — guest_names, разные услуги — guest_services): каждому свой мастер, записываешь сам. "
    "Запись сделали на звонке или раньше, а она ждёт предоплату — list_bookings клиента вернёт prepay с "
    "qr_file_id: отправь QR так же, если в переписке его ещё не отправляли. "
    "Клиент прислал чек — check_prepay_receipt(file_id): код сам сверит получателя, сумму и дату. "
    "Нет prepay.qr_file_id — реквизиты только из prepay.how, свои не придумывай. "
    "Нет подходящего времени — предложи лист ожидания (add_to_waitlist): освободится — клиенту придёт сообщение. "
    "Клиент ответил на «освободилось время» из листа ожидания — answer_waitlist_offer. "
    "Подтверждать визиты звонком — только если так сказано в инструкции владельца или он попросил в чате: "
    "list_bookings(unconfirmed_only=true) на нужный день → клиентам с can_call — create_agent_task (в notes — какую "
    "запись подтвердить), остальным — сообщение. На звонке голосовой агент сам подтвердит, перенесёт или отменит "
    "запись (client_bookings, change_booking)."
)


def _listed(b, names: Dict[str, str]) -> Dict[str, Any]:
    """Запись для list_bookings + можно ли ей позвонить (номер O!) — чтобы агент сам решал, кому звонить
    подтвердить визит, а кому написать (шаг 2.6: как у Profi — решает агент по инструкции владельца)."""
    d = bs.booking_to_dict(b, names)
    try:
        from backend.models.sip_gateway import is_o_number, normalize_sip_number
        digits = normalize_sip_number(b.client_phone or "")
        d["can_call"] = bool(len(digits) == 12 and digits.startswith("996") and is_o_number(digits))
    except Exception:
        d["can_call"] = False
    d["confirmed"] = b.status == "confirmed"
    return d


def _match_resource(db: Session, user_id, master: Optional[str]):
    if not master:
        return None
    m = master.strip().lower()
    rows = bs.resources(db, user_id)
    for r in rows:
        if str(r.id) == master.strip():
            return r
    best = None
    for r in rows:
        name = (r.name or "").lower()
        if not name:
            continue
        if m == name or m in name or name.split()[0][:4] == m[:4]:
            best = r
            break
    return best


def _contact_for(context: Dict[str, Any], args: Dict[str, Any]) -> Optional[str]:
    # В разборе переписки — только клиент этого обращения
    if context.get("surface") == "postcall" and context.get("current_contact_id"):
        return str(context["current_contact_id"])
    return args.get("agent_contact_id") or context.get("current_contact_id")


def _contact_booking(db: Session, user, args, context):
    if args.get("booking_id"):
        b = bs.get_booking(db, user.id, args["booking_id"])
        # в разборе переписки бот меняет только записи клиента, с которым говорит
        if context.get("surface") == "postcall" and context.get("current_contact_id") and b is not None \
                and str(b.contact_id or "") != str(context["current_contact_id"]):
            raise bs.BookingError("Это запись другого клиента — менять её нельзя")
        return b
    cid = _contact_for(context, args)
    if not cid:
        raise bs.BookingError("Не указано, чью запись менять")
    rows = bs.upcoming_for_contact(db, user.id, cid, limit=1)
    if not rows:
        raise bs.BookingError("У клиента нет предстоящих записей")
    return rows[0]


async def execute(tool_name: str, args: Dict[str, Any], context: Dict[str, Any], db: Session) -> str:
    # Журнал действий: в разборе переписки — ИИ-администратор, в чате владельца — ИИ по его команде
    from backend.services import activity
    who = "ИИ-администратор" if context.get("surface") == "postcall" else "ИИ по команде владельца"
    with activity.acting("ai", who):
        return await _execute(tool_name, args, context, db)


async def _execute(tool_name: str, args: Dict[str, Any], context: Dict[str, Any], db: Session) -> str:
    from backend.models.user import User
    user = context.get("user")
    if user is None:
        user = db.query(User).filter(User.id == context.get("user_id")).first()
    args = args or {}
    try:
        if not booking_enabled(db, user):
            return json.dumps({"ok": False, "error": "Онлайн-запись выключена у владельца"}, ensure_ascii=False)
        names = {str(r.id): r.name for r in bs.resources(db, user.id, active_only=False)}
        if tool_name == "find_booking_slots":
            res = _match_resource(db, user.id, args.get("master"))
            count = max(1, min(int(args.get("count") or 3), 8))
            guests = _guests(args)
            if len(_service_queries(args)) > 1 and guests == 1:
                return _visit_slots(db, user, args, res, count, names)
            if guests > 1:
                return _group_slots(db, user, args, guests, count)
            service = bs.find_service(db, user.id, None, args.get("service")) if args.get("service") else None
            rid = res.id if res else None
            wish = bs.parse_time_wish(args.get("time"))
            note = None
            if args.get("all_day"):
                slots, note = _day_list(db, user, service, rid, args.get("date"))
            else:
                slots = bs.nearest_slots(db, user, service, rid, args.get("date"), count=count, wish=wish)
                same_day = (not slots or not args.get("date")
                            or bs.to_local(bs.parse_start(slots[0]["start"])).date() == bs.parse_day(args.get("date")))
                if wish and (not slots or not same_day):
                    around = bs.nearest_slots(db, user, service, rid, args.get("date"), count=80)
                    slots = bs.near_wish(around, wish, count)
                    if slots:
                        same = [x for x in around if x.get("day") == around[0].get("day")]
                        note = bs.wish_miss_note(same, wish)
            db.commit()
            out = {"ok": True, "slots": slots,
                   "service": bs.service_to_dict(service) if service else None,
                   "masters": [r.name for r in bs.resources(db, user.id) if bs.bookable_online(r)]}
            if note:
                out["note"] = note
            if args.get("all_day") and slots:
                out["day_list"] = "\n".join(x["time"] for x in slots)
            if args.get("service") and service is None:
                out["note"] = "Такую услугу в каталоге не нашёл — уточни у клиента название (get_services — весь прайс)"
            if service is not None and not bs.service_online(service):
                out["note"] = (f"На «{service.title}» записывает только администратор — скажи это клиенту "
                               "и передай владельцу (notify_owner_handoff), время не ищи")
            elif not slots:
                out["note"] = "Свободного времени в ближайшие 2 недели нет — предложи записаться в лист ожидания или передай владельцу"
            if res is not None and not bs.bookable_online(res):
                out["note"] = (f"К мастеру {res.name} записывает администратор — предложи другого мастера "
                               "или передай владельцу")
            return json.dumps(out, ensure_ascii=False)
        if tool_name == "create_booking":
            return _create(db, user, args, context, names)
        if tool_name == "check_prepay_receipt":
            return _prepay_receipt.run(db, user, args, context)
        if tool_name == "reschedule_booking":
            return _reschedule(db, user, args, context, names)
        if tool_name == "cancel_booking":
            return _cancel(db, user, args, context, names)
        if tool_name in ("add_to_waitlist", "answer_waitlist_offer"):
            return _waitlist_tool(db, user, tool_name, args, context, names)
        if tool_name == "list_bookings":
            if _contact_for(context, args) and (context.get("surface") == "postcall" or args.get("agent_contact_id")):
                rows = bs.upcoming_for_contact(db, user.id, _contact_for(context, args), limit=5)
            else:
                day = bs.parse_day(args.get("date"))
                start, _ = bs.day_bounds(day)
                rows = bs.list_bookings(db, user.id, start, start + timedelta(days=max(1, min(int(args.get("days") or 1), 14))),
                                        include_cancelled=False)
            if args.get("unconfirmed_only"):
                rows = [b for b in rows if b.status == "booked" and bs._aw(b.start_at) > bs.now_utc()]
            out = {"ok": True, "bookings": [_listed(b, names) for b in rows]}
            # 03.12.2026: запись сделали на звонке — после звонка разбор не знал, какой файл QR отправить, и клиент
            # получил только текст про предоплату. Записи клиента, которые ждут предоплату, отдаём вместе с QR.
            if _contact_for(context, args) and (context.get("surface") == "postcall" or args.get("agent_contact_id")):
                due = [b for b in rows if float(b.prepay_amount or 0) > 0 and b.prepaid_at is None
                       and b.status in ("booked", "confirmed") and bs._aw(b.start_at) > bs.now_utc()]
                if due:
                    for d, b in zip(out["bookings"], rows):
                        if b in due:
                            d["prepay_due"] = float(b.prepay_amount)
                    first = bs._aw(min(due, key=lambda b: b.start_at).start_at)
                    total = sum(float(b.prepay_amount or 0) for b in due if bs._aw(b.start_at) == first)
                    out["prepay"] = _prepay_block(db, user, total)
            return json.dumps(out, ensure_ascii=False)
    except bs.BookingError as e:
        db.rollback()
        return json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False)
    except _Refusal as e:
        db.rollback()
        return json.dumps(dict({"ok": False, "error": e.message}, **e.extra), ensure_ascii=False)
    except Exception as e:
        db.rollback()
        logger.error(f"[BOOKING-TOOLS] {tool_name} failed: {e}", exc_info=True)
        return json.dumps({"ok": False, "error": "Не удалось выполнить запись, попробуйте ещё раз"}, ensure_ascii=False)
    return json.dumps({"ok": False, "error": "unknown_tool"}, ensure_ascii=False)


def _waitlist_tool(db: Session, user, tool_name: str, args: Dict[str, Any], context: Dict[str, Any],
                   names: Dict[str, str]) -> str:
    """Лист ожидания (шаг 2.4): в разборе переписки — только клиент этого обращения."""
    from backend.services import waitlist_service as wl
    cid = _contact_for(context, args)
    if not cid:
        return json.dumps({"ok": False, "error": "Не указан клиент"}, ensure_ascii=False)
    try:
        if tool_name == "add_to_waitlist":
            res = _match_resource(db, user.id, args.get("master"))
            if args.get("master") and res is None:
                return json.dumps({"ok": False, "error": f"Мастера «{args['master']}» нет — уточни у клиента"},
                                  ensure_ascii=False)
            source = "bot" if context.get("surface") == "postcall" else "owner"
            e = wl.add(db, user, service_query=args.get("service"), resource_id=res.id if res else None,
                       date_from=args.get("date_from"), date_to=args.get("date_to"), time_from=args.get("time_from"),
                       time_to=args.get("time_to"), contact_id=cid, note=args.get("note"), source=source)
            db.commit()
            return json.dumps({"ok": True, "service": e.service_title, "master": res.name if res else "любой",
                               "period": wl._period_words(e),
                               "next": ("Скажи клиенту одной фразой: он в листе ожидания, освободится время — придёт "
                                        "сообщение, ответить «да» можно 30 минут.")}, ensure_ascii=False)
        e = wl.active_offer(db, user.id, cid)
        if e is None:
            return json.dumps({"ok": False, "error": "Сейчас клиенту ничего не предложено из листа ожидания"},
                              ensure_ascii=False)
        if args.get("accept"):
            from backend.services import booking_confirm
            if booking_confirm.needs_client_confirmation(context) and e.offered_at is not None:
                state, last = booking_confirm.consent_state(booking_confirm.messages_since(db, cid, e.offered_at))
                if state != "yes":
                    db.rollback()
                    why = {"not_shown": "сообщение с предложением ещё не ушло клиенту — подожди его ответа",
                           "wait": "клиент ещё не ответил на предложение",
                           "no": "клиент не согласился (" + (last or "")[:100] + ") — вызови accept=false",
                           }.get(state, "из ответа клиента (" + (last or "")[:100] + ") не ясно, согласен ли он — "
                                        "коротко спроси, записывать ли")
                    return json.dumps({"ok": False, "error": "Не записано: " + why}, ensure_ascii=False)
            out = wl.accept(db, e.id, source="bot")
            return json.dumps(dict(out, next="Подтверди запись одной фразой: день, время, мастер. Напоминание придёт само."),
                              ensure_ascii=False)
        out = wl.decline(db, e.id, stop=bool(args.get("stop")))
        return json.dumps(dict(out, next=("Клиента убрали из листа ожидания — коротко попрощайся." if args.get("stop") else
                                          "Ок, ждём другое время — коротко скажи, что напишешь, когда освободится.")),
                          ensure_ascii=False)
    except wl.WaitlistError as ex:
        db.rollback()
        return json.dumps({"ok": False, "error": str(ex)}, ensure_ascii=False)


# ───────────────────────────── запись в два шага (шаг 1.6а) ─────────────────────────────

class _Refusal(Exception):
    def __init__(self, message: str, **extra):
        super().__init__(message)
        self.message, self.extra = message, extra


def _guests(args: Dict[str, Any]) -> int:
    try:
        n = int(args.get("guests") or 1)
    except (TypeError, ValueError):
        n = 1
    gs = args.get("guest_services")
    if isinstance(gs, list) and len([x for x in gs if str(x).strip()]) > 1:
        n = max(n, len([x for x in gs if str(x).strip()]))
    return max(1, min(n, MAX_GUESTS))


def _group_slots(db: Session, user, args: Dict[str, Any], guests: int, count: int) -> str:
    """Группа на одно время (пара, подруги): только времена, где свободно не меньше guests мастеров.
    Одна услуга на всех — точная проверка у каждого гостя будет на create_booking."""
    queries = _guest_service_queries(args, guests)
    service = bs.find_service(db, user.id, None, queries[0]) if queries and queries[0] else None
    if queries and queries[0] and service is None:
        raise bs.BookingError(f"Не нашёл услугу «{queries[0]}» в прайсе — уточни у клиента (get_services — весь прайс)")
    wish = bs.parse_time_wish(args.get("time"))
    around = bs.nearest_slots(db, user, service, None, args.get("date"), count=200, wish=None)
    fit = [x for x in around if len(x.get("resources") or []) >= guests]
    if args.get("date"):            # клиент назвал день — сначала этот день, иначе ближайшие следующие
        want = bs.parse_day(args.get("date")).isoformat()
        fit = [x for x in fit if str(x.get("day")) == want] or fit
    if args.get("all_day") and fit:
        day = fit[0].get("day")
        slots = [x for x in fit if x.get("day") == day]
    elif wish and fit:
        day = fit[0].get("day")
        same = [x for x in fit if x.get("day") == day]
        slots = [x for x in same if bs.fits_wish(x["start"], wish)][:count] or bs.near_wish(same, wish, count)
    else:
        slots = fit[:count]
    db.commit()
    out = {"ok": True, "guests": guests, "service": bs.service_to_dict(service) if service else None,
           "slots": [{"start": x["start"], "label": x["label"], "time": bs.to_local(bs.parse_start(x["start"])).strftime("%H:%M"),
                      "free_masters": len(x.get("resources") or [])} for x in slots]}
    if args.get("all_day") and slots:
        out["day_list"] = "\n".join(x["time"] for x in out["slots"])
    if not slots:
        out["note"] = (f"Времени, где свободно сразу {guests} мастера, в ближайшие 2 недели нет — предложи другой день "
                       "или передай администратору (notify_owner_handoff)")
    else:
        out["note"] = f"На каждое из этих времён свободно не меньше {guests} мастеров — можно записать всех вместе"
    return json.dumps(out, ensure_ascii=False)


def _guest_service_queries(args: Dict[str, Any], guests: int) -> List[str]:
    """Услуга каждого гостя: guest_services по порядку, иначе одна услуга на всех."""
    gs = [str(x).strip() for x in (args.get("guest_services") or []) if str(x).strip()] \
        if isinstance(args.get("guest_services"), list) else []
    base = _service_queries(args)
    one = base[0] if base else (gs[0] if gs else "")
    return [(gs[i] if i < len(gs) else one) for i in range(guests)]


def _service_queries(args: Dict[str, Any]) -> List[str]:
    raw = args.get("services")
    items = [str(x).strip() for x in raw if str(x).strip()] if isinstance(raw, list) else []
    if not items and args.get("service"):
        items = [str(args["service"]).strip()]
    return items[:bs.MAX_VISIT_ITEMS]


def _resolve_items(db: Session, user, args: Dict[str, Any], res) -> List[Dict[str, Any]]:
    """Услуги словами → [{service_id, resource_id?}]. Мастер ставится там, где он делает эту услугу."""
    out = []
    for q in _service_queries(args):
        svc = bs.find_service(db, user.id, None, q)
        if svc is None:
            raise bs.BookingError(f"Не нашёл услугу «{q}» в прайсе — уточни у клиента (get_services — весь прайс)")
        it: Dict[str, Any] = {"service_id": str(svc.id)}
        if res is not None and bs._resource_does(res, svc):
            it["resource_id"] = str(res.id)
        out.append(it)
    return out


def _visit_slots(db: Session, user, args, res, count: int, names: Dict[str, str]) -> str:
    items = _resolve_items(db, user, args, res)
    wish = bs.parse_time_wish(args.get("time"))
    slots, note = bs.visit_search(db, user, items, args.get("date"), wish, count=count, source="bot")
    db.commit()
    found = [{"start": s["start"], "label": bs.fmt_local(bs.parse_start(s["start"])), "end_time": s["end_time"],
              "masters": [names.get(m) for m in s["masters"]]} for s in slots]
    out = {"ok": True, "visit": True, "slots": found,
           "services": [bs.service_to_dict(bs.find_service(db, user.id, it["service_id"])) for it in items]}
    if note:
        out["note"] = note
    if not found:
        out["note"] = "Весь визит целиком в ближайшие дни не помещается — предложи услуги в разные дни"
    return json.dumps(out, ensure_ascii=False)


def _day_list(db: Session, user, service, rid, date) -> tuple:
    """Все свободные часы одного дня: [{start, time, label, masters}] и подсказка."""
    rows = {str(r.id): r.name for r in bs.resources(db, user.id)}
    day = bs.parse_day(date) if date else bs.to_local(bs.now_utc()).date()
    days = bs.free_slots(db, user, service, rid, day, days=1, online_only=True)
    items = []
    for d in days:
        for x in d["slots"]:
            items.append({"start": x["start"], "time": x["time"], "label": bs.fmt_local(bs.parse_start(x["start"])),
                          "masters": [rows[m] for m in x["resource_ids"] if m in rows]})
    if not items:
        return [], "На этот день свободного времени нет — предложи ближайший другой день (вызови без all_day)"
    return items, f"{_day_words(bs.parse_start(items[0]['start']))}: свободно {len(items)} — отправь day_list столбиком"


_MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
           "ноября", "декабря"]
_WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


def _day_words(dt) -> str:
    loc = bs.to_local(dt)
    today = bs.to_local(bs.now_utc()).date()
    extra = " (сегодня)" if loc.date() == today else " (завтра)" if loc.date() == today + timedelta(days=1) else ""
    return f"{_WEEKDAYS[loc.weekday()].capitalize()}, {loc.day} {_MONTHS[loc.month - 1]}{extra}"


def _is_beauty(user) -> bool:
    try:
        from backend.services.plan_catalog import is_beauty_user
        return is_beauty_user(user)
    except Exception:
        return False


# Салону (Voksy Beauty) итог записи — в оформлении, как пишет администратор: строка на пункт со значком.
_CARD_ICONS = {"Услуга": "💆", "Мастер": "👤", "Стоимость": "💰", "Когда": "📅", "Итого": "💰", "Предоплата": "💳",
               "Адрес": "📍", "Гостей": "👥"}


def _dur_text(b) -> str:
    mins = int((bs._aw(b.end_at) - bs._aw(b.start_at)).total_seconds() // 60)
    return f"{mins // 60} ч {mins % 60} мин" if mins >= 60 and mins % 60 else (f"{mins // 60} ч" if mins >= 60 else f"{mins} мин")


def _price_of(db: Session, user, b) -> str:
    svc = bs.find_service(db, user.id, b.service_entry_id) if b.service_entry_id else None
    same = svc is not None and b.price is not None and svc.price is not None and float(b.price) == float(svc.price)
    return bs.price_text(b.price, getattr(svc, "price_to", None) if same else None,
                         getattr(svc, "currency", None) or "KGS")


def _card(db: Session, user, rows: List[Any], names: Dict[str, str]) -> str:
    """Итог записи целиком — клиенту одним сообщением, строка на пункт."""
    rows = sorted(rows, key=lambda b: b.start_at)
    first, last = rows[0], rows[-1]
    lines: List[tuple] = []
    group = len(rows) > 1 and all(bs._aw(b.start_at) == bs._aw(first.start_at) for b in rows)
    if group:
        lines.append(("Гостей", f"{len(rows)}, все вместе в одно время"))
        titles = {}
        for b in rows:
            key = f"{b.service_title or 'визит'} ({_dur_text(b)})"
            titles[key] = titles.get(key, 0) + 1
        for key, n in titles.items():
            lines.append(("Услуга", key + (f" × {n}" if n > 1 else "")))
        lines.append(("Когда", f"{_day_words(first.start_at)}, {bs.to_local(first.start_at).strftime('%H:%M')}"))
        if any(b.price for b in rows):
            lines.append(("Итого", f"{bs._num(sum(float(b.price or 0) for b in rows))} сом"))
    else:
        for b in rows:
            lines.append(("Услуга", f"{b.service_title or 'визит'} ({_dur_text(b)})"))
            master = names.get(str(b.resource_id)) if b.resource_id else None
            if master and len(rows) > 1:
                lines.append(("Мастер", master))
            price = _price_of(db, user, b)
            if price and len(rows) > 1:
                lines.append(("Стоимость", price))
        lines.append(("Когда", f"{_day_words(first.start_at)}, {bs.to_local(first.start_at).strftime('%H:%M')}–"
                               f"{bs.to_local(last.end_at).strftime('%H:%M')}"))
        if len(rows) == 1:
            master = names.get(str(first.resource_id)) if first.resource_id else None
            if master:
                lines.append(("Мастер", master))
            price = _price_of(db, user, first)
            if price:
                lines.append(("Стоимость", price))
        elif any(b.price for b in rows):
            lines.append(("Итого", f"{bs._num(sum(float(b.price or 0) for b in rows))} сом"))
    prepay = sum(float(b.prepay_amount or 0) for b in rows)
    if prepay:
        lines.append(("Предоплата", f"{bs._num(prepay)} сом"))
    address = bs.settings_of(bs.get_page(db, user, create=False)).get("address") or ""
    if address:
        lines.append(("Адрес", address))
    if _is_beauty(user):
        return "\n".join(f"{_CARD_ICONS.get(k, '▫️')} {k}: {v}" for k, v in lines)
    return "\n".join(f"{k}: {v}" for k, v in lines)


def _channel(context: Dict[str, Any]) -> Optional[str]:
    return (context.get("call_direction") or "").replace("_inbound", "").replace("_outbound", "") or None


def _do_create(db: Session, user, p: Dict[str, Any]) -> List[Any]:
    common = dict(client_name=p.get("client_name"), client_phone=p.get("client_phone"),
                  contact_id=p.get("contact_id"), source="bot", channel=p.get("channel"), note=p.get("note"))
    items = p.get("items") or []
    if p.get("group"):
        # Группа на одно время: каждому гостю — своя запись и свой свободный мастер (всё или ничего:
        # не нашлось мастера одному — BookingError, транзакция откатывается целиком).
        rows, names_in = [], p.get("guest_names") or []
        base = (p.get("client_name") or "").strip()
        for i, it in enumerate(items):
            guest = names_in[i] if i < len(names_in) else (base if i == 0 else (f"{base}, гость {i + 1}" if base else f"Гость {i + 1}"))
            note = f"Группа из {len(items)} — вместе на одно время" + (f". {p.get('note')}" if p.get("note") else "")
            rows.append(bs.create_booking(db, user, start=p["start"], service_id=it.get("service_id"),
                                          resource_id=it.get("resource_id"),
                                          **dict(common, client_name=guest or None, note=note)))
        return rows
    if len(items) > 1:
        return bs.create_visit(db, user, items, p["start"], **common)
    it = items[0] if items else {}
    return [bs.create_booking(db, user, start=p["start"], service_id=it.get("service_id"),
                              resource_id=it.get("resource_id"), **common)]


def _line(b, names: Dict[str, str], db: Session, user_id) -> str:
    svc = bs.find_service(db, user_id, b.service_entry_id) if b.service_entry_id else None
    # Диапазон «от–до» — только если цена записи = цена прайса (у мастера своя цена — она и есть)
    same = svc is not None and b.price is not None and svc.price is not None and float(b.price) == float(svc.price)
    price = bs.price_text(b.price, getattr(svc, "price_to", None) if same else None,
                          getattr(svc, "currency", None) or "KGS")
    parts = [b.service_title or "визит", (names.get(str(b.resource_id)) or "") and f"мастер {names.get(str(b.resource_id))}",
             bs.fmt_local(b.start_at), price]
    return ", ".join(x for x in parts if x)


def _summary(db: Session, user, rows: List[Any], names: Dict[str, str]) -> Dict[str, Any]:
    lines = [_line(b, names, db, user.id) for b in rows]
    prepay = sum(float(b.prepay_amount or 0) for b in rows)
    text_ = "; ".join(lines)
    if prepay:
        text_ += f". Предоплата {bs._num(prepay)} сом"
    try:
        card = _card(db, user, rows, names)
    except Exception as e:
        logger.warning(f"[BOOKING-TOOLS] card failed: {e}")
        card = text_
    return {"text": text_, "card": card, "prepay": prepay or None,
            "bookings": [bs.booking_to_dict(b, names) for b in rows]}


def settings_qr_file(db: Session, user_id):
    """QR, загруженный кнопкой «Загрузить QR-код» в «Настройках записи» (03.12.2026), — строка agent_files."""
    from backend.models.agent_file import AgentFile
    from backend.models.booking import BookingPage
    page = db.query(BookingPage).filter(BookingPage.user_id == user_id).first()
    fid = bs.settings_of(page).get("prepay_qr_file_id") if page is not None else ""
    if not fid:
        return None
    try:
        return (db.query(AgentFile).filter(AgentFile.id == fid, AgentFile.user_id == user_id,
                                           AgentFile.storage_key.isnot(None)).first())
    except Exception:
        db.rollback()
        return None


def prepay_qr_file(db: Session, user_id) -> Optional[Dict[str, Any]]:
    """QR для предоплаты. Сначала — тот, что салон загрузил в «Настройки записи» (кнопка «Загрузить QR-код»);
    нет его — картинка из файлов агента, в названии или описании которой «QR», «кюар», «предоплат» или
    «оплат». Бот отправляет именно этот файл, а не придумывает реквизиты."""
    try:
        row = settings_qr_file(db, user_id)
        if row is not None:
            return {"file_id": str(row.id), "title": row.title or row.filename}
    except Exception as e:
        db.rollback()
        logger.warning(f"[BOOKING-TOOLS] qr from settings failed: {e}")
    try:
        from sqlalchemy import or_
        from backend.models.agent_file import AgentFile
        pats = ["%qr%", "%кюар%", "%предоплат%", "%оплат%"]
        conds = []
        for col in (AgentFile.title, AgentFile.filename, AgentFile.description):
            conds += [col.ilike(p) for p in pats]
        row = (db.query(AgentFile).filter(AgentFile.user_id == user_id, AgentFile.kind.in_(("image", "document")),
                                          AgentFile.source.in_(("library", "upload")), or_(*conds))
               .order_by(AgentFile.created_at.desc()).first())
        if row is None:
            return None
        return {"file_id": str(row.id), "title": row.title or row.filename}
    except Exception as e:
        db.rollback()
        logger.warning(f"[BOOKING-TOOLS] qr lookup failed: {e}")
        return None


def _prepay_block(db: Session, user, amount) -> Dict[str, Any]:
    out: Dict[str, Any] = {"amount": amount, "how": _prepay_how(db, user)}
    qr = prepay_qr_file(db, user.id)
    if qr:
        out["qr_file_id"] = qr["file_id"]
        out["qr_hint"] = ("Отправь клиенту ЭТОТ файл (whatsapp_send_file / telegram_send_file / instagram_send_file, "
                          f"file_id={qr['file_id']}) с короткой подписью: сумма предоплаты и «после оплаты пришлите "
                          "чек». Эта подпись и есть сообщение о предоплате — отдельным текстом её не повторяй. "
                          "Другие реквизиты не придумывай.")
    else:
        out["qr_hint"] = ("QR-файла салона нет (не загружен в «Настройки записи») — одним коротким "
                          "сообщением: сумма предоплаты и как внести (how).")
    return out


def _prepay_how(db: Session, user) -> str:
    return (bs.settings_of(bs.get_page(db, user, create=False)).get("prepay_info")
            or "Реквизиты для оплаты пришлёт администратор")


def _notify_new(user, rows) -> None:
    try:
        from backend.core.spawn import spawn
        from backend.services.booking_notify import notify_owner_new_booking
        spawn(notify_owner_new_booking(user.id, rows[0].id, by="bot"))
    except Exception:
        pass


def _done(db: Session, user, rows, names) -> str:
    summ = _summary(db, user, rows, names)
    out = {"ok": True, "booking": summ["bookings"][0], "bookings": summ["bookings"],
           "say": "Записал: " + summ["text"], "card": summ["card"],
           "next": "Запись создана. Подтверди клиенту одной строкой и отправь card целиком (что, когда, где)."}
    if summ["prepay"]:
        out["prepay"] = _prepay_block(db, user, summ["prepay"])
    return json.dumps(out, ensure_ascii=False)


def _ask(row, summary_text: str, extra: Optional[Dict[str, Any]] = None, card: Optional[str] = None) -> str:
    out = {"ok": True, "needs_confirmation": True, "confirmation_id": str(row.id), "summary": summary_text,
           "next": ("Ещё НЕ выполнено. Отправь клиенту итог одним сообщением"
                    + (" — card целиком, строка в строку, ничего не пропуская," if card else " своими словами")
                    + " и коротко спроси «Записываю?». Когда клиент ответит согласием — вызови этот же инструмент "
                    "с confirmation_id.")}
    if card:
        out["card"] = card
    out.update(extra or {})
    return json.dumps(out, ensure_ascii=False)


def _create(db: Session, user, args, context, names) -> str:
    from backend.services import booking_confirm as bc
    contact_id = _contact_for(context, args)
    two_step = bc.needs_client_confirmation(context)
    if two_step and args.get("confirmation_id"):
        row = bc.find_pending(db, user.id, contact_id, "create", args.get("confirmation_id"))
        if row is None:
            raise _Refusal("Этот итог не найден или устарел — заново вызови create_booking без confirmation_id")
        refusal = bc.check_consent(db, row)
        if refusal:
            raise _Refusal(refusal, needs_confirmation=True)
        rows = _do_create(db, user, row.payload)
        bc.mark_used(row, rows[0].id)
        db.commit()
        _notify_new(user, rows)
        return _done(db, user, rows, names)

    if not args.get("start"):
        raise bs.BookingError("Укажи start — время из find_booking_slots")
    res = _match_resource(db, user.id, args.get("master"))
    guests = _guests(args)
    group = guests > 1
    if group:
        items = []
        for q in _guest_service_queries(args, guests):
            svc = bs.find_service(db, user.id, None, q) if q else None
            if q and svc is None:
                raise bs.BookingError(f"Не нашёл услугу «{q}» в прайсе — уточни у клиента (get_services — весь прайс)")
            items.append({"service_id": str(svc.id) if svc else None})
    else:
        items = _resolve_items(db, user, args, res) if _service_queries(args) else []
    if not items and res is not None:
        items = [{"service_id": None, "resource_id": str(res.id)}]
    names_in = [str(x).strip()[:80] for x in (args.get("guest_names") or []) if str(x).strip()] \
        if isinstance(args.get("guest_names"), list) else []
    payload = {"start": args.get("start"), "items": items, "contact_id": contact_id,
               "client_name": args.get("client_name") or (names_in[0] if names_in else None),
               "client_phone": args.get("client_phone"),
               "note": args.get("note"), "channel": _channel(context), "group": group, "guest_names": names_in}
    if not two_step:
        rows = _do_create(db, user, payload)
        db.commit()
        _notify_new(user, rows)
        return _done(db, user, rows, names)

    # Пробная запись: всё проверяется как по-настоящему (время, мастер, кабинет, цена) и откатывается.
    # Страница записи и мастер по умолчанию создаются ДО отката: иначе у салона без мастеров итог
    # закреплял мастера, которого после отката уже нет, и «да» клиента падало «мастер не делает услугу».
    bs.get_page(db, user)
    bs.ensure_resources(db, user)
    db.flush()
    sp = db.begin_nested()
    try:
        rows = _do_create(db, user, payload)
        summ = _summary(db, user, rows, names)
        pinned = [{"service_id": str(b.service_entry_id) if b.service_entry_id else None,
                   "resource_id": str(b.resource_id)} for b in rows]
        start = rows[0].start_at.isoformat()
    finally:
        sp.rollback()
    payload.update(items=pinned, start=start)
    row = bc.create_pending(db, user.id, contact_id, "create", payload, summ["text"])
    db.commit()
    extra = {"prepay": {"amount": summ["prepay"], "how": _prepay_how(db, user)}} if summ["prepay"] else None
    return _ask(row, summ["text"], extra, card=summ.get("card"))


def _guard_late(db: Session, user, b, context) -> None:
    if context.get("surface") != "postcall":
        return
    msg = bs.change_too_late(b, bs.settings_of(bs.get_page(db, user, create=False)))
    if msg:
        raise _Refusal(msg)


def _move(db: Session, user, b, new_start, source: str = "bot"):
    """Перенос записи; визит из нескольких услуг сдвигается ЦЕЛИКОМ (раньше бот двигал одну услугу,
    и визит разваливался). Возвращает первую часть после переноса."""
    parts = []
    if b.visit_id:
        parts = [x for x in bs.visit_bookings(db, user.id, b.visit_id) if x.status not in ("cancelled",)]
    if len(parts) <= 1:
        return bs.update_booking(db, user, b.id, start=new_start, source=source)
    parts.sort(key=lambda x: x.start_at)
    delta = bs.parse_start(new_start) - bs._aw(parts[0].start_at)
    if not delta:
        raise bs.BookingError("Это то же самое время")
    ids = [x.id for x in parts]
    for x in (reversed(parts) if delta > timedelta(0) else parts):    # части визита не мешают друг другу
        bs.update_booking(db, user, x.id, start=bs._aw(x.start_at) + delta, source=source)
    return min((bs.get_booking(db, user.id, i) for i in ids), key=lambda x: x.start_at)


def _reschedule(db: Session, user, args, context, names) -> str:
    from backend.services import booking_confirm as bc
    contact_id = _contact_for(context, args)
    two_step = bc.needs_client_confirmation(context)
    if two_step and args.get("confirmation_id"):
        row = bc.find_pending(db, user.id, contact_id, "reschedule", args.get("confirmation_id"))
        if row is None:
            raise _Refusal("Этот итог не найден или устарел — заново вызови reschedule_booking без confirmation_id")
        refusal = bc.check_consent(db, row)
        if refusal:
            raise _Refusal(refusal, needs_confirmation=True)
        b = bs.get_booking(db, user.id, row.payload["booking_id"])
        _guard_late(db, user, b, context)
        b = _move(db, user, b, row.payload["new_start"])
        bc.mark_used(row, b.id)
        db.commit()
        return json.dumps({"ok": True, "booking": bs.booking_to_dict(b, names),
                           "say": "Перенёс: " + _line(b, names, db, user.id)}, ensure_ascii=False)
    if not args.get("new_start"):
        raise bs.BookingError("Укажи new_start — новое время из find_booking_slots")
    b = _contact_booking(db, user, args, context)
    _guard_late(db, user, b, context)
    if not two_step:
        b = _move(db, user, b, args.get("new_start"))
        db.commit()
        return json.dumps({"ok": True, "booking": bs.booking_to_dict(b, names)}, ensure_ascii=False)
    was = _line(b, names, db, user.id)
    bid = b.id
    sp = db.begin_nested()
    try:
        moved = _move(db, user, b, args.get("new_start"))
        now_text = _line(moved, names, db, user.id)
        new_start = moved.start_at.isoformat()
    finally:
        sp.rollback()
    summary = f"перенос: {was} → {now_text}"
    row = bc.create_pending(db, user.id, contact_id, "reschedule", {"booking_id": str(bid), "new_start": new_start},
                            summary)
    db.commit()
    return _ask(row, summary)


def _cancel(db: Session, user, args, context, names) -> str:
    from backend.services import booking_confirm as bc
    contact_id = _contact_for(context, args)
    two_step = bc.needs_client_confirmation(context)

    def run(b, reason):
        if b.visit_id:
            rows = bs.cancel_visit(db, user, b.visit_id, reason, source="bot")
        else:
            rows = [bs.cancel_booking(db, user, b.id, reason, source="bot")]
        return rows

    if two_step and args.get("confirmation_id"):
        row = bc.find_pending(db, user.id, contact_id, "cancel", args.get("confirmation_id"))
        if row is None:
            raise _Refusal("Этот итог не найден или устарел — заново вызови cancel_booking без confirmation_id")
        refusal = bc.check_consent(db, row)
        if refusal:
            raise _Refusal(refusal, needs_confirmation=True)
        b = bs.get_booking(db, user.id, row.payload["booking_id"])
        if b.status == "cancelled":
            bc.mark_used(row, b.id)
            db.commit()
            return json.dumps({"ok": True, "booking": bs.booking_to_dict(b, names), "note": "Запись уже отменена"},
                              ensure_ascii=False)
        _guard_late(db, user, b, context)
        rows = run(b, row.payload.get("reason"))
        bc.mark_used(row, b.id)
        db.commit()
        return json.dumps({"ok": True, "booking": bs.booking_to_dict(rows[0], names),
                           "cancelled": len(rows)}, ensure_ascii=False)
    b = _contact_booking(db, user, args, context)
    _guard_late(db, user, b, context)
    if not two_step:
        rows = run(b, args.get("reason"))
        db.commit()
        return json.dumps({"ok": True, "booking": bs.booking_to_dict(rows[0], names), "cancelled": len(rows)},
                          ensure_ascii=False)
    parts = bs.visit_bookings(db, user.id, b.visit_id) if b.visit_id else [b]
    summary = "отмена: " + "; ".join(_line(x, names, db, user.id) for x in parts if x.status != "cancelled")
    row = bc.create_pending(db, user.id, contact_id, "cancel", {"booking_id": str(b.id), "reason": args.get("reason")},
                            summary)
    db.commit()
    return _ask(row, summary)
