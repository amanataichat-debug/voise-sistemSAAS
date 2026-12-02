#!/usr/bin/env python3
"""
Почему бот не ответил клиенту в WhatsApp — разбор одного номера из Render Shell (только чтение).

  python scripts/wa_why_silent.py 996705555070
  python scripts/wa_why_silent.py +996 705 555 070 --limit 30

Печатает: настройки номера WhatsApp агента (кому отвечать, автоответ, статус), чат и его сообщения
(кто написал: клиент / бот / владелец / автоответ, время, была ли карточка рекламы), карточку клиента
(пауза бота и почему), разборы агента по этому клиенту (ошибка, «ответ не ушёл», вызванные инструменты)
и вывод — на каком шаге ответ потерялся.
"""

import argparse
import os
import sys
from datetime import timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import backend.core.config  # noqa: E402,F401  — первым: иначе циклический импорт backend.db.session

from backend.db.session import SessionLocal  # noqa: E402
from backend.models.agent_call import AgentCall  # noqa: E402
from backend.models.agent_contact import AgentContact  # noqa: E402
from backend.models.agent_whatsapp import AgentWhatsAppAccount, AgentWhatsAppChat, AgentWhatsAppMessage as M  # noqa: E402
from backend.services import agent_pause  # noqa: E402

AD_MARK = "[Клиент пришёл из рекламы"
WHO = {None: "бот", "owner": "ВЛАДЕЛЕЦ", "auto": "автоответ"}


def fmt(dt):
    return (dt + timedelta(hours=6)).strftime("%d.%m %H:%M:%S") if dt else "—"   # время Бишкека


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("phone", nargs="+")
    ap.add_argument("--limit", type=int, default=20)
    a = ap.parse_args()
    digits = "".join(ch for ch in " ".join(a.phone) if ch.isdigit())
    if len(digits) < 7:
        print("Нужен номер клиента (хотя бы 7 цифр)")
        return 2
    tail = digits[-9:]
    db = SessionLocal()
    try:
        chats = (db.query(AgentWhatsAppChat)
                 .filter((AgentWhatsAppChat.phone.like(f"%{tail}")) | (AgentWhatsAppChat.remote_jid.like(f"%{tail}@%")))
                 .all())
        if not chats:
            print(f"Чата WhatsApp с номером …{tail} нет: сообщение не дошло от шлюза (вебхук) — смотреть логи [WA-IN] "
                  "и номер в WhatsApp шлюзе.")
            return 1
        for chat in chats:
            acc = db.query(AgentWhatsAppAccount).filter(AgentWhatsAppAccount.id == chat.account_id).first()
            print("=" * 78)
            print(f"Номер агента: {acc.wa_phone if acc else '?'}  статус={acc.status if acc else '?'}  "
                  f"кому отвечать={acc.reply_scope if acc else '?'}  автоответ={'вкл' if acc and acc.auto_reply_enabled else 'ВЫКЛ'}  "
                  f"пауза после владельца={agent_pause.owner_pause_minutes(acc) if acc else '?'} мин  "
                  f"отвечать через={agent_pause.reply_delay_seconds(acc) if acc else '?'} с")
            print(f"Чат {chat.id}  jid={chat.remote_jid}  имя={chat.push_name!r}  создан={fmt(chat.created_at)} "
                  f"({chat.created_via})  передан боту до={fmt(chat.last_dispatched_at)}")
            msgs = (db.query(M).filter(M.chat_id == chat.id).order_by(M.created_at.desc()).limit(a.limit).all())[::-1]
            print("-- сообщения (время Бишкека: написано / сохранено):")
            for m in msgs:
                who = "КЛИЕНТ" if m.direction == "inbound" else WHO.get(m.sent_by, m.sent_by)
                ad = " [реклама]" if (m.body or "").startswith(AD_MARK) else ""
                card = "" if m.agent_contact_id else " (без карточки)"
                body = (m.body or "").replace("\n", " ⏎ ")[:110]
                print(f"   {fmt(m.sent_at)} / {fmt(m.created_at)}  {who:9}{ad}{card}: {body}")
            reasons = []
            contact = (db.query(AgentContact).filter(AgentContact.id == chat.agent_contact_id).first()
                       if chat.agent_contact_id else None)
            if contact is None:
                print("-- карточки клиента НЕТ")
                if acc and acc.reply_scope != "all":
                    reasons.append("режим «Отвечать только знакомым», а реклама в сообщении не распознана — бот молчит. "
                                   "Включите «Всем, кто напишет» в настройках WhatsApp агента.")
            else:
                print(f"-- карточка {contact.id}: {contact.name!r} {contact.phone}  этап={contact.status}  "
                      f"пауза бота до={fmt(contact.ai_paused_until)} ({contact.ai_pause_reason or '—'})")
                owner_msgs = [m for m in msgs if m.direction == "outbound" and m.sent_by == "owner"]
                if contact.ai_paused_until and agent_pause.is_paused(contact):
                    reasons.append(f"бот на паузе ({contact.ai_pause_reason}) до {fmt(contact.ai_paused_until)}: "
                                   "сообщения клиента в это время только записываются, ответа не будет")
                elif contact.ai_paused_until:
                    reasons.append(f"бот был на паузе ({contact.ai_pause_reason}) до {fmt(contact.ai_paused_until)}: "
                                   "сообщения клиента в то время записались без ответа (после паузы бот на них не "
                                   "отвечает сам — ответьте из Инбокса)")
                if owner_msgs and not any(m.direction == "outbound" and m.sent_by is None for m in msgs):
                    reasons.append("сообщение с телефона записано как ответ ВЛАДЕЛЬЦА (поставило паузу) — если это было "
                                   "автоприветствие WhatsApp Business / рекламы, это та самая ошибка (исправлена 02.12.2026)")
                calls = (db.query(AgentCall).filter(AgentCall.agent_contact_id == contact.id)
                         .order_by(AgentCall.created_at.desc()).limit(8).all())
                print("-- разборы агента по клиенту (последние):")
                if not calls:
                    print("   нет ни одного — до бота сообщение не дошло")
                for c in calls:
                    log = c.postcall_log or {}
                    tools = [t.get("tool") for t in (log.get("tool_calls") or []) if isinstance(t, dict)]
                    print(f"   {fmt(c.created_at)} {log.get('call_direction') or c.direction:18} статус={c.status} "
                          f"ответ ушёл={log.get('reply_sent', '—')} ошибка={log.get('error') or '—'} "
                          f"предупр.={log.get('warning') or '—'} инструменты={tools}")
                last_in = next((m for m in reversed(msgs) if m.direction == "inbound"), None)
                if last_in is not None:
                    answered = any(m.direction == "outbound" and m.sent_by is None and m.created_at > last_in.created_at
                                   for m in msgs)
                    ran = [c for c in calls if c.created_at >= last_in.created_at - timedelta(seconds=5)]
                    if not answered:
                        if not ran and not reasons:
                            reasons.append("после последнего сообщения клиента разбор не запускался: проверить, включён ли "
                                           "агент, тариф, кредиты, ключ OpenAI, статус номера (логи [AGENT-WA], [WA-IN])")
                        for c in ran:
                            log = c.postcall_log or {}
                            if log.get("error"):
                                reasons.append(f"разбор упал: {log['error'][:200]}")
                            elif log.get("warning") == "no_reply_to_client":
                                reasons.append("модель разобрала сообщение, но не отправила ответ (warning no_reply_to_client)")
            print("-- вывод:")
            for r in reasons or ["явной причины в базе не видно — смотреть логи Render по номеру чата"]:
                print("   • " + r)
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
