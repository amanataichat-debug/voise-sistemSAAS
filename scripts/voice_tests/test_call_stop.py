"""
Звонков нет клиентам в закрытых этапах (services/call_stop.py, 30.11.2026). Без сети и БД.

  python scripts/voice_tests/test_call_stop.py
"""
import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
for _k, _v in (("HOST_URL", "https://t.voksyai.online"), ("DATABASE_URL", "postgresql://u:p@localhost/none"),
               ("JWT_SECRET_KEY", "call-stop-test-secret-0123456789abcdef"), ("OPENAI_API_KEY", "k")):
    os.environ.setdefault(_k, _v)     # без сети и БД: настройки нужны только для импорта
import backend.core.config  # noqa: F401,E402 — первым, против циклического импорта

from backend.services import call_stop  # noqa: E402

FAILS = []


def check(name, cond, info=""):
    print(("OK   " if cond else "FAIL ") + name + ("" if cond else f" — {info}"))
    if not cond:
        FAILS.append(name)


class Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class FakeQuery:
    def __init__(self, row):
        self.row = row

    def filter(self, *a, **k):
        return self

    def first(self):
        return self.row


class FakeDB:
    def __init__(self, row):
        self.row = row

    def query(self, *a):
        return FakeQuery(self.row)


default_agent = Obj(id="a1", pipeline_stages=None)
custom_agent = Obj(id="a2", pipeline_stages=json.dumps([
    {"key": "new", "label": "Новый", "kind": "open"},
    {"key": "paid", "label": "Оплатил", "kind": "won"},
    {"key": "gone", "label": "Пропал", "kind": "lost"},
]))

closed = call_stop.closed_stages(default_agent)
check("стандартная воронка: успех, отказ, не звонить закрыты",
      set(closed) == {"success", "rejected", "do_not_call"}, closed)
closed_c = call_stop.closed_stages(custom_agent)
check("своя воронка: свои won/lost + системные", {"paid", "gone", "success", "do_not_call"} <= set(closed_c), closed_c)
check("открытый этап не закрыт", call_stop.stage_label_if_closed(Obj(status="active"), default_agent) is None)
check("успех закрыт", call_stop.stage_label_if_closed(Obj(status="success"), default_agent) == "Успех")

ctx = {"surface": "postcall", "agent_config": default_agent, "user_id": "u1", "current_contact_id": "c1"}
r = call_stop.tool_refusal("create_agent_task", {"agent_contact_id": "c1"}, ctx, FakeDB(Obj(status="success")))
check("разбор: звонок клиенту в «Успехе» — отказ", r and "Успех" in r, r)
r = call_stop.tool_refusal("trigger_immediate_call", {}, ctx, FakeDB(Obj(status="do_not_call")))
check("разбор: немедленный звонок «Не звонить» (текущий клиент) — отказ", r and "Не звонить" in r, r)
r = call_stop.tool_refusal("create_agent_task", {"agent_contact_id": "c1"}, ctx, FakeDB(Obj(status="active")))
check("разбор: клиенту в работе — можно", r is None, r)
r = call_stop.tool_refusal("create_agent_task", {"agent_contact_id": "c1"},
                           {"agent_config": default_agent, "user_id": "u1"}, FakeDB(Obj(status="success")))
check("чат владельца: можно и клиенту в «Успехе»", r is None, r)
r = call_stop.tool_refusal("create_agent_task", {"agent_contact_id": "c1"},
                           dict(ctx, surface="public"), FakeDB(Obj(status="rejected")))
check("заявка с сайта: клиенту в «Отказе» — отказ", r and "Отказ" in r, r)
r = call_stop.tool_refusal("bulk_schedule_calls", {"stage": "success"}, ctx, FakeDB(None))
check("массовый обзвон этапа «Успех» не из чата владельца — отказ", r and "Успех" in r, r)
r = call_stop.tool_refusal("whatsapp_send_message", {"agent_contact_id": "c1"}, ctx, FakeDB(Obj(status="success")))
check("сообщение клиенту в «Успехе» не запрещается", r is None, r)

# Код подключён в нужных местах
src_tools = open("backend/services/agent_tools.py", encoding="utf-8").read()
src_sched = open("backend/core/task_scheduler.py", encoding="utf-8").read()
src_orch = open("backend/services/agent_orchestrator.py", encoding="utf-8").read()
check("execute_tool проверяет call_stop", "call_stop.tool_refusal(" in src_tools)
check("массовый обзвон пропускает закрытые этапы", "skipped_closed" in src_tools)
check("команда владельца помечается owner_chat", "call_stop.mark_owner_task(" in src_tools)
check("планировщик отменяет звонок клиенту в закрытом этапе",
      "stage_label_if_closed(agent_contact, agent_config)" in src_sched and '"closed_stage"' in src_sched)
check("приём заявок с сайта — surface public", '"surface": "public"' in src_orch)

print(f"\n{'ВСЁ ОК' if not FAILS else f'ПРОВАЛОВ: {len(FAILS)}'}")
sys.exit(1 if FAILS else 0)
