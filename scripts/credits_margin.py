"""
Реальная наценка на кредиты бота: сколько списали с клиентов против того, сколько заплатили OpenRouter.

С 05.12.2026 каждое списание оркестратора пишет в заметку себестоимость запроса («cost $0.009938»,
CreditService.charge). Скрипт складывает это по моделям и по владельцам за период.

Render Shell (только чтение):
    python scripts/credits_margin.py            # последние 7 дней
    python scripts/credits_margin.py --days 30
    python scripts/credits_margin.py --days 7 --top 20   # владельцы с самым большим расходом

Как читать:
  «себестоимость» — сколько мы заплатили OpenRouter за эти запросы;
  «списано» — кредиты, переведённые в $ по цене самого выгодного пакета (500 000 кр. за 29 990 сом, курс
  WALLET_KGS_USD_RATE): это нижняя граница выручки — на пакетах поменьше и в тарифах кредит дороже;
  «наценка» — списано / себестоимость. Меньше 1 — модель работает в минус.
"""
import argparse
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import backend.core.config  # noqa: E402,F401
from sqlalchemy import text  # noqa: E402

from backend.core.config import settings  # noqa: E402
from backend.db.session import SessionLocal  # noqa: E402

COST_RE = re.compile(r"cost \$([0-9.]+)")
SOM_PER_CREDIT = 29990 / 500000          # самый выгодный пакет (Enterprise)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--top", type=int, default=10)
    args = ap.parse_args()
    usd_per_som = settings.WALLET_KGS_USD_RATE or 0.01143392

    db = SessionLocal()
    try:
        rows = db.execute(text("""
            SELECT t.user_id, u.email, t.model_slug, -t.amount AS credits, t.notes
            FROM credit_transactions t JOIN users u ON u.id = t.user_id
            WHERE t.type = 'spend' AND t.created_at > NOW() - make_interval(days => :d)
              AND t.notes LIKE '%cost $%'
        """), {"d": args.days}).fetchall()
    finally:
        db.close()
    if not rows:
        print(f"За {args.days} дн. нет списаний с записанной себестоимостью (пишется с 05.12.2026).")
        return

    by_model: dict = {}
    by_owner: dict = {}
    for user_id, email, model, credits, notes in rows:
        m = COST_RE.search(notes or "")
        cost = float(m.group(1)) if m else 0.0
        for bucket, key in ((by_model, model or "?"), (by_owner, email or str(user_id))):
            agg = bucket.setdefault(key, [0, 0.0, 0])
            agg[0] += int(credits or 0)
            agg[1] += cost
            agg[2] += 1

    def show(title, data, limit=None):
        print(f"\n{title}")
        print(f"{'':<42}{'запросов':>9}{'кредитов':>10}{'себест. $':>11}{'списано $':>11}{'наценка':>9}")
        items = sorted(data.items(), key=lambda kv: -kv[1][1])[:limit]
        for key, (credits, cost, n) in items:
            revenue = credits * SOM_PER_CREDIT * usd_per_som
            ratio = f"×{revenue / cost:.2f}" if cost else "—"
            flag = "  ← в минус" if cost and revenue < cost else ""
            print(f"{key[:41]:<42}{n:>9}{credits:>10}{cost:>11.4f}{revenue:>11.4f}{ratio:>9}{flag}")

    show(f"По моделям, {args.days} дн.:", by_model)
    show(f"Владельцы с самым большим расходом, {args.days} дн.:", by_owner, args.top)
    total_cost = sum(v[1] for v in by_model.values())
    total_rev = sum(v[0] for v in by_model.values()) * SOM_PER_CREDIT * usd_per_som
    print(f"\nИтого: себестоимость ${total_cost:.4f}, списано не меньше ${total_rev:.4f}"
          + (f", наценка ×{total_rev / total_cost:.2f}" if total_cost else ""))


if __name__ == "__main__":
    main()
