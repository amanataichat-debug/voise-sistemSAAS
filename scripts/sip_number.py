#!/usr/bin/env python3
"""
Номера своей SIP-телефонии (оператор O!) — завести на клиента и привязать к агенту из Render Shell.
В кабинете номер добавить нельзя (только администратор, только через API), поэтому — этот скрипт.

  python scripts/sip_number.py agents --email client@mail.com          # агенты клиента
  python scripts/sip_number.py add 0704607607 --email client@mail.com  # завести номер (+ к агенту, если он один)
  python scripts/sip_number.py add 0704607607 --email client@mail.com --agent "Айпери" --label "Суши Юми"
  python scripts/sip_number.py bind 0704607607 --agent <id или имя>     # привязать к агенту (владелец номера)
  python scripts/sip_number.py list [--email client@mail.com]
  python scripts/sip_number.py remove 0704607607                        # удалить номер из Voksy

Прежде чем звонить: номер должен быть заведён у оператора O! на наш SIP-транк (IP шлюза
178.105.79.237, как 0705701707). Шлюз принимает любой номер транка, на VPS ничего менять не нужно.
Номер — любой формат: 0704607607, +996 704 607 607, 996704607607.
"""

import argparse
import os
import sys
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import backend.core.config  # noqa: E402,F401  — первым: иначе циклический импорт backend.db.session

from backend.core.config import settings  # noqa: E402
from backend.db.session import SessionLocal  # noqa: E402
from backend.models.agent_config import AgentConfig  # noqa: E402
from backend.models.sip_gateway import SipPhoneNumber, is_o_number, normalize_sip_number  # noqa: E402
from backend.models.user import User  # noqa: E402
from backend.services.sip_gateway_service import SipGatewayService  # noqa: E402


def _user(db, email: str) -> User:
    user = db.query(User).filter(User.email == (email or "").strip().lower()).first()
    if user is None:
        user = db.query(User).filter(User.email.ilike((email or "").strip())).first()
    if user is None:
        sys.exit(f"Пользователь {email} не найден")
    return user


def _digits(raw: str) -> str:
    digits = normalize_sip_number(raw)
    if len(digits) != 12 or not digits.startswith("996"):
        sys.exit(f"Не понял номер «{raw}»: нужен кыргызский номер, например 0704607607")
    return digits


def _number(db, raw: str) -> SipPhoneNumber:
    number = db.query(SipPhoneNumber).filter(SipPhoneNumber.phone_number == _digits(raw)).first()
    if number is None:
        sys.exit(f"Номер {raw} не заведён (python scripts/sip_number.py add {raw} --email …)")
    return number


def _agents(db, user_id) -> list:
    return db.query(AgentConfig).filter(AgentConfig.user_id == user_id).order_by(AgentConfig.created_at.asc()).all()


def _find_agent(db, user_id, ident: str) -> AgentConfig:
    agents = _agents(db, user_id)
    try:
        aid = uuid.UUID(ident)
        hit = [a for a in agents if a.id == aid]
    except ValueError:
        key = ident.strip().lower()
        hit = [a for a in agents if (a.name or "").strip().lower() == key] or \
              [a for a in agents if key in (a.name or "").lower()]
    if len(hit) != 1:
        names = ", ".join(f"«{a.name}» ({a.id})" for a in agents) or "агентов нет"
        sys.exit(f"Агент «{ident}» не найден однозначно. Агенты владельца номера: {names}")
    return hit[0]


def _bind(number: SipPhoneNumber, agent: AgentConfig) -> None:
    try:
        SipGatewayService.bind_number_to_agent(number, agent)
    except ValueError as exc:
        sys.exit(f"Не привязал к «{agent.name}»: {exc}. Включите агенту голос (настройки агента → «Звонки»).")


def _show(db, number: SipPhoneNumber) -> str:
    d = SipGatewayService.describe_number(db, number)
    owner = db.get(User, number.user_id)
    who = f"агент «{d['agent_name']}»" if d.get("agent_name") else (
        f"ассистент «{d['assistant_name']}»" if d.get("assistant_name") else "НЕ ПРИВЯЗАН — звонки не примет никто")
    flags = [] if number.is_active else ["выключен"]
    if not number.allow_outbound:
        flags.append("без исходящих")
    return (f"+{number.phone_number}  {owner.email if owner else number.user_id}  → {who}"
            + (f"  [{', '.join(flags)}]" if flags else "") + (f"  «{number.label}»" if number.label else ""))


def cmd_agents(db, args):
    user = _user(db, args.email)
    agents = _agents(db, user.id)
    if not agents:
        print(f"У {user.email} нет агентов — сначала создайте агента в кабинете")
    for a in agents:
        voice = a.get_voice_assistant_id()
        print(f"{a.id}  «{a.name}»  голос: {a.assistant_type or '—'} {'есть' if voice else 'НЕТ'}"
              f"  {'активен' if a.is_active else 'выключен'}")


def cmd_add(db, args):
    user = _user(db, args.email)
    digits = _digits(args.phone)
    if not is_o_number(digits):
        print("ВНИМАНИЕ: номер не O! (050, 070) — транк O! его не обслуживает")
    busy = db.query(SipPhoneNumber).filter(SipPhoneNumber.phone_number == digits).first()
    if busy:
        sys.exit("Номер уже заведён: " + _show(db, busy))
    number = SipPhoneNumber(user_id=user.id, phone_number=digits, label=args.label,
                            gateway_id=settings.SIP_GATEWAY_DEFAULT_ID, allow_outbound=not args.no_outbound)
    agent = None
    if args.agent:
        agent = _find_agent(db, user.id, args.agent)
    else:
        ready = [a for a in _agents(db, user.id) if a.get_voice_assistant_id()]
        if len(ready) == 1:
            agent = ready[0]
        elif ready:
            print("У клиента несколько агентов с голосом — номер заведён без привязки. "
                  "Привяжите: --agent <имя> или в кабинете («Телефония» → «Привязать»).")
    if agent:
        _bind(number, agent)
    db.add(number)
    db.commit()
    print("Готово: " + _show(db, number))


def cmd_bind(db, args):
    number = _number(db, args.phone)
    agent = _find_agent(db, number.user_id, args.agent)
    _bind(number, agent)
    db.commit()
    print("Готово: " + _show(db, number))


def cmd_list(db, args):
    query = db.query(SipPhoneNumber)
    if args.email:
        query = query.filter(SipPhoneNumber.user_id == _user(db, args.email).id)
    rows = query.order_by(SipPhoneNumber.created_at.asc()).all()
    if not rows:
        print("Номеров нет")
    for n in rows:
        print(_show(db, n))


def cmd_remove(db, args):
    number = _number(db, args.phone)
    line = _show(db, number)
    db.delete(number)
    db.commit()
    print("Удалён: " + line)


def main():
    p = argparse.ArgumentParser(description="Номера SIP-телефонии O!")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("agents"); s.add_argument("--email", required=True)
    s = sub.add_parser("add"); s.add_argument("phone", nargs="+"); s.add_argument("--email", required=True)
    s.add_argument("--agent"); s.add_argument("--label"); s.add_argument("--no-outbound", action="store_true")
    s = sub.add_parser("bind"); s.add_argument("phone", nargs="+"); s.add_argument("--agent", required=True)
    s = sub.add_parser("list"); s.add_argument("--email")
    s = sub.add_parser("remove"); s.add_argument("phone", nargs="+")
    args = p.parse_args()
    if isinstance(getattr(args, "phone", None), list):
        args.phone = " ".join(args.phone)      # «+996 704 607 607» без кавычек
    db = SessionLocal()
    try:
        {"agents": cmd_agents, "add": cmd_add, "bind": cmd_bind, "list": cmd_list, "remove": cmd_remove}[args.cmd](db, args)
    finally:
        db.close()


if __name__ == "__main__":
    main()
