"""Пробный период: салон (Voksy Beauty) — 7 дней, остальные ниши — 3 (решение владельца 02.12.2026).

Нишу клиент выбирает уже после регистрации, когда пробный период на 3 дня включён, — при выборе ниши Beauty
срок дотягивается до 7 дней от начала (plan_catalog.extend_beauty_trial). Без сети и БД.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.setdefault("HOST_URL", "https://t.voksyai.online")
os.environ.setdefault("DATABASE_URL", "postgresql://u:p@localhost/none")
os.environ.setdefault("JWT_SECRET_KEY", "beauty-trial-test-secret-0123456789")
os.environ.setdefault("OPENAI_API_KEY", "k")
import logging  # noqa: E402
logging.disable(logging.CRITICAL)
import warnings  # noqa: E402
warnings.filterwarnings("ignore")
import backend.core.config  # noqa: E402,F401
import backend.models  # noqa: E402,F401
from backend.models.user import User  # noqa: E402
from backend.models.subscription import SubscriptionPlan  # noqa: E402
from backend.services import plan_catalog as pc  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


now = datetime.now(timezone.utc)
free = SubscriptionPlan(code="free", name="Free Trial", price=0, max_assistants=1, description="t", is_active=True)
start = SubscriptionPlan(code="start", name="Старт", price=4000, max_assistants=1, description="s", is_active=True)


def user(niche, plan=free, started_days_ago=1.0, length=3):
    u = User(email="t@t.kg", password_hash="x")
    u.business_niche = niche
    u.subscription_plan_rel = plan
    u.subscription_start_date = now - timedelta(days=started_days_ago)
    u.subscription_end_date = u.subscription_start_date + timedelta(days=length)
    return u


check("салон — 7 дней, автосервис — 3", user("beauty_salon").trial_days() == 7 and user("car_service").trial_days() == 3
      and user("barbershop").trial_days() == 7 and user(None).trial_days() == 3)

u = user("nails")
check("салон выбрал нишу на 2-й день — пробный период до 7 дней от начала", pc.extend_beauty_trial(u)
      and abs((u.subscription_end_date - (u.subscription_start_date + timedelta(days=7))).total_seconds()) < 1)
check("…и повторный выбор ниши срок не двигает", not pc.extend_beauty_trial(u))

u = user("massage_spa", started_days_ago=5)
check("3 дня уже кончились, но 7 с начала ещё нет — продлеваем до 7", pc.extend_beauty_trial(u)
      and u.base_trial_active())

u = user("beauty_salon", started_days_ago=9)
check("7 дней с начала уже прошли — не продлеваем", not pc.extend_beauty_trial(u) and not u.base_trial_active())

u = user("car_service")
end0 = u.subscription_end_date
check("не салон — срок прежний (3 дня)", not pc.extend_beauty_trial(u) and u.subscription_end_date == end0)

u = user("beauty_salon", plan=start, length=30)
end0 = u.subscription_end_date
check("оплаченный тариф не трогаем", not pc.extend_beauty_trial(u) and u.subscription_end_date == end0)

ref = SubscriptionPlan(code="referral_trial", name="Referral", price=0, max_assistants=3, description="r", is_active=True)
u = user("cosmetology", plan=ref, length=5)
check("пробный по реферальной ссылке (5 дней) — салону тоже 7", pc.extend_beauty_trial(u)
      and (u.subscription_end_date - u.subscription_start_date).days == 7)

u = user("beauty_salon")
u.agent_trial_started_at = now - timedelta(days=5)
check("окно бота при создании агента у салона — тоже 7 дней", u.agent_trial_active())
u.business_niche = "car_service"
check("…у остальных — 3", not u.agent_trial_active())

src = open(os.path.join(ROOT, "backend/services/subscription_service.py"), encoding="utf-8").read()
check("включение пробного периода учитывает нишу (салон — 7 дней)", "user.trial_days()" in src)
src = open(os.path.join(ROOT, "backend/services/business_profile.py"), encoding="utf-8").read()
check("выбор ниши салона дотягивает пробный период до 7 дней", "extend_beauty_trial(user)" in src)
land = open(os.path.join(ROOT, "frontend/src/seo/services.js"), encoding="utf-8").read()
check("страница салонов на сайте: «7 дней бесплатно» / «7 күн акысыз», остальные страницы — 3 дня",
      "cta_note_beauty: '7 дней бесплатно" in land and "cta_note_beauty: '7 күн акысыз" in land
      and "cta_note: '3 дня бесплатно" in land and "cta_note: '3 күн акысыз" in land and "Первые 7 дней" in land)
built = lambda rel: open(os.path.join(ROOT, "backend/static/landing", rel, "index.html"), encoding="utf-8").read()
check("собранный сайт: салоны — 7 дней, CRM — 3 дня",
      "7 дней бесплатно" in built("ru/beauty-salon") and "7 күн акысыз" in built("beauty-salon")
      and "3 дня бесплатно" in built("ru/crm") and "7 дней бесплатно" not in built("ru/crm"))

print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
