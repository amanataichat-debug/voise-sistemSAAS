"""
WalletService — кошелёк пользователя в сомах: минуты голосовых моделей.

Баланс — users.wallet_balance в тыйынах (1 сом = 100 тыйын), история —
wallet_transactions. Все изменения баланса идут через SELECT ... FOR UPDATE.

Тариф минуты (сом) = себестоимость минуты в USD × WALLET_MARKUP / WALLET_KGS_USD_RATE
(курс — сколько долларов стоит 1 сом). Сейчас оба движка по $0,05/мин, наценка 25 %:
0,05 × 1,25 / 0,01143392 ≈ 5,47 сом/мин. Списание посекундное, вверх до тыйына.

Кто платит: владелец ассистента (у агента обзвона — владелец агента). Админ и
служебный аккаунт не платят (как с подпиской). Подарка при регистрации и на пробном
периоде нет (06.11.2026: тестовые аккаунты тратили минуты на серверных ключах). После
первой оплаты тарифа из WALLET_PAID_BONUS_PLANS (по умолчанию Старт) один раз
зачисляется WALLET_PAID_BONUS сом (150) — grant_paid_plan_bonus. Остальным владелец
пополняет кошелёк сам в админке.

Подписка остаётся доступом к кабинету; минуты связи оператора пока не списываются.
"""

import math
import uuid
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from backend.core.config import settings
from backend.core.logging import get_logger
from backend.models.user import User
from backend.models.wallet_transaction import WalletTransaction, WalletTransactionType

logger = get_logger(__name__)

FREE_EMAILS = {"amanat.aichat@gmail.com"}

# Себестоимость минуты по движку голоса карточки (eleven_assistant_configs.voice_engine)
ENGINE_TITLES = {"eleven": "Voksy Voice", "gpt_live": "Voksy Live", "gemini_live": "Voksy Live Go"}  # white-label: клиент видит наши названия


def _engine_cost_usd(engine: str) -> float:
    if engine == "gpt_live":
        return settings.VOICE_COST_USD_PER_MIN_GPT_LIVE
    if engine == "gemini_live":
        return settings.VOICE_COST_USD_PER_MIN_GEMINI_LIVE
    return settings.VOICE_COST_USD_PER_MIN_ELEVEN


def operator_out_tyiyn_per_minute() -> float:
    """Надбавка за минуту оператора на исходящем звонке (тыйын)."""
    return max(0.0, settings.WALLET_OPERATOR_OUT_SOM_PER_MIN) * 100


def tyiyn_per_minute(engine: str, outbound: bool = False) -> float:
    """Цена минуты в тыйынах (дробная — округляем только итог списания).
    outbound=True — исходящий звонок: к голосу добавляется минута оператора."""
    rate = settings.WALLET_KGS_USD_RATE or 0.01143392
    price = _engine_cost_usd(engine) * settings.WALLET_MARKUP / rate * 100
    return price + (operator_out_tyiyn_per_minute() if outbound else 0.0)


def som_per_minute(engine: str) -> float:
    return round(tyiyn_per_minute(engine) / 100, 2)


# Звонок (телефон, WhatsApp) начинаем, только если денег хватит хотя бы на столько секунд разговора.
CALL_MIN_SECONDS = 60


def cost_tyiyn(engine: str, seconds: float, outbound: bool = False) -> int:
    if seconds <= 0:
        return 0
    return int(math.ceil(seconds * tyiyn_per_minute(engine, outbound) / 60 - 1e-9))


def tariffs() -> List[Dict[str, Any]]:
    return [{"engine": e, "title": t, "som_per_minute": som_per_minute(e)} for e, t in ENGINE_TITLES.items()]


def is_free_user(user: Optional[User]) -> bool:
    return bool(user and (getattr(user, "is_admin", False)
                          or (getattr(user, "email", None) or "").lower() in FREE_EMAILS))


def to_som(tyiyn: int) -> float:
    return round((tyiyn or 0) / 100, 2)


class WalletService:

    @staticmethod
    def _lock_user(db: Session, user_id) -> Optional[User]:
        uid = user_id if isinstance(user_id, uuid.UUID) else uuid.UUID(str(user_id))
        return db.query(User).filter(User.id == uid).with_for_update().first()

    @staticmethod
    def _add(db: Session, user: User, tx_type: str, amount: int, **fields) -> WalletTransaction:
        user.wallet_balance = int(user.wallet_balance or 0) + int(amount)
        tx = WalletTransaction(user_id=user.id, type=tx_type, amount=int(amount),
                               balance_after=user.wallet_balance, **fields)
        db.add(tx)
        return tx

    # ------------------------------------------------------------------ подарок
    @classmethod
    def ensure_welcome_bonus(cls, db: Session, user_id) -> bool:
        """Один раз зачислить подарок на тест. True — зачислено сейчас."""
        bonus = int(settings.WALLET_WELCOME_BONUS or 0) * 100
        user = cls._lock_user(db, user_id)
        if user is None or user.wallet_bonus_granted:
            db.rollback()
            return False
        user.wallet_bonus_granted = True
        if bonus > 0:
            cls._add(db, user, WalletTransactionType.BONUS, bonus, note="Подарок на тест")
        db.commit()
        logger.info(f"[WALLET] welcome bonus {bonus / 100} KGS → user {user.id}")
        return bonus > 0

    # ------------------------------------------------------------------ баланс
    @classmethod
    def get_balance(cls, db: Session, user_id) -> int:
        uid = user_id if isinstance(user_id, uuid.UUID) else uuid.UUID(str(user_id))
        user = db.query(User).filter(User.id == uid).first()
        if user is None:
            return 0
        if not user.wallet_bonus_granted and int(settings.WALLET_WELCOME_BONUS or 0) > 0:
            cls.ensure_welcome_bonus(db, uid)  # только если подарок включён в env (по умолчанию 0)
            db.refresh(user)
        return int(user.wallet_balance or 0)

    @classmethod
    def grant_paid_plan_bonus(cls, db: Session, user_id, plan_code: str) -> bool:
        """Один раз зачислить бонус после оплаты тарифа (Старт). True — зачислено сейчас.
        Флаг wallet_bonus_granted общий с прежним подарком: кто уже получал 120 сом, второй
        раз не получит."""
        plans = {p.strip() for p in (settings.WALLET_PAID_BONUS_PLANS or "").split(",") if p.strip()}
        bonus = int(settings.WALLET_PAID_BONUS or 0) * 100
        if plan_code not in plans or bonus <= 0:
            return False
        user = cls._lock_user(db, user_id)
        if user is None or user.wallet_bonus_granted:
            db.rollback()
            return False
        user.wallet_bonus_granted = True
        cls._add(db, user, WalletTransactionType.BONUS, bonus, note=f"Бонус за оплату тарифа {plan_code}")
        db.commit()
        logger.info(f"[WALLET] paid-plan bonus {bonus / 100} KGS ({plan_code}) → user {user.id}")
        return True

    @classmethod
    def can_start_call(cls, db: Session, user_id, min_seconds: float = 0, outbound: bool = False) -> bool:
        """Есть ли чем платить за разговор (бесплатным пользователям — всегда).
        min_seconds — звонку нужно хотя бы столько секунд (звонок e5e932f4: приняли с балансом на 2 минуты,
        и трубку положили посреди фразы агента)."""
        uid = user_id if isinstance(user_id, uuid.UUID) else uuid.UUID(str(user_id))
        user = db.query(User).filter(User.id == uid).first()
        if user is None or is_free_user(user):
            return True
        balance = cls.get_balance(db, uid)
        if min_seconds > 0:
            return balance >= max(1, cost_tyiyn("gpt_live", min_seconds, outbound))
        return balance > 0

    # ------------------------------------------------------------------ зачисления
    @classmethod
    def credit(cls, db: Session, user_id, amount_tyiyn: int, tx_type: str, *, note: Optional[str] = None,
               admin_id=None, payment_transaction_id=None) -> WalletTransaction:
        """Зачисление (или корректировка со знаком минус от админа). Коммитит сам."""
        user = cls._lock_user(db, user_id)
        if user is None:
            db.rollback()
            raise ValueError("user_not_found")
        tx = cls._add(db, user, tx_type, amount_tyiyn, note=note, admin_id=admin_id,
                      payment_transaction_id=payment_transaction_id)
        db.commit()
        db.refresh(tx)
        logger.info(f"[WALLET] {tx_type} {amount_tyiyn / 100:+.2f} KGS → user {user.id}, balance {user.wallet_balance / 100:.2f}")
        return tx

    # ------------------------------------------------------------------ списание
    @classmethod
    def charge_call(cls, db: Session, user_id, *, engine: str, seconds: float, session_id: Optional[str] = None,
                    assistant_id: Optional[str] = None, channel: Optional[str] = None,
                    outbound: bool = False) -> Tuple[int, int]:
        """
        Списать разговор (посекундно). Возвращает (списано тыйын, баланс после).
        Бесплатным пользователям — (0, баланс) без записи. Баланс может уйти в небольшой минус:
        звонок уже состоялся, следующий не начнётся, пока кошелёк не пополнен.
        """
        user = cls._lock_user(db, user_id)
        if user is None:
            db.rollback()
            return 0, 0
        amount = cost_tyiyn(engine, seconds, outbound)
        if is_free_user(user) and amount > 0:
            # Аудит 05.12.2026: разговоры бесплатных аккаунтов (админ, свой агент платформы) нигде не
            # записывались — платформа платила OpenAI/Google и оператору, а сколько, никто не видел. Пишем
            # строку на 0 сом с секундами и ценой по тарифу: баланс не меняется, расход виден в истории.
            cls._add(db, user, WalletTransactionType.CHARGE, 0, engine=engine, seconds=int(round(seconds)),
                     session_id=(session_id or None) and str(session_id)[:100],
                     assistant_id=assistant_id and str(assistant_id), channel=channel,
                     note=f"Бесплатный аккаунт: по тарифу {amount / 100:.2f} сом"
                          + (" (исходящий: голос + оператор)" if outbound else ""))
            db.commit()
            return 0, int(user.wallet_balance or 0)
        if is_free_user(user) or amount <= 0:
            balance = int(user.wallet_balance or 0)
            db.rollback()
            return 0, balance
        cls._add(db, user, WalletTransactionType.CHARGE, -amount, engine=engine, seconds=int(round(seconds)),
                 session_id=(session_id or None) and str(session_id)[:100],
                 assistant_id=assistant_id and str(assistant_id), channel=channel,
                 note="Исходящий: голос + оператор" if outbound else None)
        db.commit()
        logger.info(f"[WALLET] charge {amount / 100:.2f} KGS ({engine}{', outbound' if outbound else ''}, {seconds:.0f}s) → user {user.id}, "
                    f"balance {user.wallet_balance / 100:.2f}")
        return amount, int(user.wallet_balance)

    @classmethod
    def charge_amount(cls, db: Session, user_id, amount_tyiyn: int, *, note: str, channel: Optional[str] = None,
                      engine: Optional[str] = None, seconds: Optional[float] = None,
                      session_id: Optional[str] = None) -> Tuple[int, int]:
        """Списать готовую сумму (тыйын): голосовой помощник владельца, его запросы к агенту, когда кредиты
        кончились. Как charge_call — может уйти в небольшой минус; бесплатным — ничего. Коммитит сам."""
        user = cls._lock_user(db, user_id)
        if user is None:
            db.rollback()
            return 0, 0
        amount = int(math.ceil(amount_tyiyn or 0))
        if is_free_user(user) or amount <= 0:
            balance = int(user.wallet_balance or 0)
            db.rollback()
            return 0, balance
        cls._add(db, user, WalletTransactionType.CHARGE, -amount, engine=engine,
                 seconds=int(round(seconds)) if seconds else None,
                 session_id=(session_id or None) and str(session_id)[:100], channel=channel, note=note[:200])
        db.commit()
        logger.info(f"[WALLET] charge {amount / 100:.2f} KGS ({note}) → user {user.id}, balance {user.wallet_balance / 100:.2f}")
        return amount, int(user.wallet_balance)

    # ------------------------------------------------------------------ история
    @staticmethod
    def get_transactions(db: Session, user_id, limit: int = 50, offset: int = 0):
        q = db.query(WalletTransaction).filter(WalletTransaction.user_id == user_id)
        total = q.count()
        rows = q.order_by(WalletTransaction.created_at.desc()).offset(offset).limit(limit).all()
        return rows, total
