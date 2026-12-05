"""
Google Таблица агента (Старт и Profi): запись заявок и импорт прайса в каталог.

Владелец вставляет ссылку на свою таблицу и даёт доступ «Редактор» служебному
адресу платформы (service account из GOOGLE_SERVICE_ACCOUNT_JSON).

  Заявки: новый клиент → строка на листе «Заявки» (создаётся сам):
          дата, канал, имя, телефон, стадия, первое сообщение.
  Каталог: все листы таблицы (кроме «Заявки») читаются как прайс тем же разбором,
          что Excel/CSV из каталога (services/catalog_import.py): колонки по названиям
          (Название / Цена / Описание / Наличие / Коллекция / Размеры / Количество …),
          лист = коллекция, строка-заголовок («Мужская обувь») = коллекция строк под ней.
          Повторный импорт обновляет позиции из таблицы и не трогает добавленные вручную.

Все вызовы Google API синхронные — снаружи их зовут через asyncio.to_thread.
"""

import json
import logging
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

LEADS_SHEET_TITLE = "Заявки"
LEADS_HEADER = ["Дата (Бишкек)", "Канал", "Имя", "Телефон", "Стадия", "Сообщение"]
# 10.11.2026: 1000 → 10 000 — каталог автозапчастей у клиента на тысячи позиций
CATALOG_MAX_ROWS = 10000
CATALOG_MAX_EXTRA_COLUMNS = 15
CATALOG_SOURCE = "google_sheet"  # attributes["_source"] у импортированных позиций

_ID_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9_-]{20,})")

COLUMN_ALIASES = {
    # «цена до скидки» начинается с «цена» — поэтому старая цена проверяется раньше цены
    "old_price": ("старая цена", "цена до скидки", "цена без скидки", "old price", "эски баа"),
    "collection": ("коллекция", "категория", "раздел", "collection", "category", "коллекциясы"),
    "sizes": ("размеры", "размер", "sizes", "size", "өлчөм"),
    "stock_qty": ("количество", "кол-во", "штук", "остаток шт", "qty", "quantity", "саны"),
    # услуги салонов и клиник: «Длительность, мин» (05.12.2026, импорт из Excel/CSV — catalog_import.py)
    "duration_min": ("длительность", "продолжительность", "время, мин", "время (мин", "минут", "мин", "duration"),
    "title": ("название", "наименование", "товар", "услуга", "позиция", "name", "title", "аталышы"),
    "price": ("цена", "стоимость", "price", "баасы", "баа", "сом"),
    "body": ("описание", "характеристики", "description", "сүрөттөмө"),
    "in_stock": ("наличие", "в наличии", "остаток", "stock", "бар"),
    "keywords": ("ключевые слова", "синонимы", "keywords", "теги"),
    "photo": ("фото", "фотография", "photo", "image", "картинка", "изображение", "сүрөт"),
}


class SheetError(Exception):
    """Понятная владельцу ошибка (текст — для интерфейса)."""


def parse_sheet_id(value: str) -> Optional[str]:
    value = (value or "").strip()
    m = _ID_RE.search(value)
    if m:
        return m.group(1)
    return value if re.fullmatch(r"[a-zA-Z0-9_-]{20,}", value) else None


def service_account_email() -> Optional[str]:
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not raw:
        return None
    try:
        return json.loads(raw).get("client_email")
    except Exception:
        return None


def _service():
    from backend.services.google_sheets_service import GoogleSheetsService
    try:
        service = GoogleSheetsService._get_sheets_service()
    except Exception:
        service = None
    if service is None:
        raise SheetError("Google Таблицы не настроены на сервере. Напишите в поддержку.")
    return service


def _http_error(e) -> SheetError:
    status = getattr(getattr(e, "resp", None), "status", None)
    email = service_account_email() or "служебному адресу платформы"
    if status == 403:
        return SheetError(f"Нет доступа. Откройте таблицу для {email} с правом «Редактор».")
    if status == 404:
        return SheetError("Таблица не найдена. Проверьте ссылку.")
    return SheetError("Google не ответил. Попробуйте ещё раз через минуту.")


def check_access(sheet_id: str) -> Dict[str, Any]:
    """Название таблицы и её листы; SheetError, если доступа нет."""
    from googleapiclient.errors import HttpError
    try:
        meta = _service().spreadsheets().get(
            spreadsheetId=sheet_id, fields="properties.title,sheets.properties.title"
        ).execute()
    except HttpError as e:
        raise _http_error(e)
    return {
        "title": meta.get("properties", {}).get("title") or "Без названия",
        "sheets": [s["properties"]["title"] for s in meta.get("sheets", [])],
    }


# ---------------------------------------------------------------- заявки

def _ensure_leads_sheet(service, sheet_id: str) -> None:
    meta = service.spreadsheets().get(spreadsheetId=sheet_id, fields="sheets.properties.title").execute()
    titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
    if LEADS_SHEET_TITLE in titles:
        return
    service.spreadsheets().batchUpdate(spreadsheetId=sheet_id, body={
        "requests": [{"addSheet": {"properties": {"title": LEADS_SHEET_TITLE, "gridProperties": {"frozenRowCount": 1}}}}]
    }).execute()
    service.spreadsheets().values().update(
        spreadsheetId=sheet_id, range=f"'{LEADS_SHEET_TITLE}'!A1",
        valueInputOption="RAW", body={"values": [LEADS_HEADER]},
    ).execute()


def append_lead(sheet_id: str, channel: str, name: str, phone: str, stage: str, message: str) -> None:
    from googleapiclient.errors import HttpError
    from backend.core.timezone_utils import now_bishkek
    service = _service()
    try:
        _ensure_leads_sheet(service, sheet_id)
        row = [now_bishkek().strftime("%d.%m.%Y %H:%M"), channel, name, phone, stage, (message or "")[:1000]]
        service.spreadsheets().values().append(
            spreadsheetId=sheet_id, range=f"'{LEADS_SHEET_TITLE}'!A:F",
            valueInputOption="RAW", insertDataOption="INSERT_ROWS", body={"values": [row]},
        ).execute()
    except HttpError as e:
        raise _http_error(e)


# ---------------------------------------------------------------- каталог

def _norm(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().replace("ё", "е").split())


def map_columns(header: List[Any]) -> Dict[str, int]:
    """Номера колонок по названиям из первой строки. Без «Название» импорт невозможен."""
    found: Dict[str, int] = {}
    for idx, cell in enumerate(header):
        name = _norm(cell)
        if not name:
            continue
        for field, aliases in COLUMN_ALIASES.items():
            if field in found:
                continue
            if any(name == a or name.startswith(a + " ") or name.startswith(a + ",") or name.startswith(a + "(") for a in aliases):
                found[field] = idx
                break
    return found


def _parse_qty(value: Any) -> Optional[int]:
    digits = re.sub(r"[^\d]", "", str(value or ""))
    return int(digits[:9]) if digits else None


def parse_price(value: Any) -> Optional[float]:
    text = str(value or "").replace(" ", " ")
    digits = re.sub(r"[^\d,.]", "", text).replace(",", ".")
    if digits.count(".") > 1:  # 1.500.000 → тысячи
        digits = digits.replace(".", "")
    try:
        price = float(digits) if digits else None
    except ValueError:
        return None
    return price if price is not None and price >= 0 else None


def parse_in_stock(value: Any) -> bool:
    text = _norm(value)
    if not text:
        return True
    if text in ("нет", "no", "0", "false", "закончился", "под заказ", "жок"):
        return False
    try:
        return float(text.replace(",", ".")) > 0
    except ValueError:
        return True


def extra_columns(header: List[Any], cols: Dict[str, int]) -> List[tuple]:
    """Остальные подписанные колонки (артикул, марка, модель, год, OEM, бренд…) — характеристики позиции.
    Раньше они молча выбрасывались, и агент не находил запчасть по артикулу или по машине (10.11.2026).
    Колонка порядкового номера («№», «п/п») — не характеристика."""
    used = set(cols.values())
    out = []
    for idx, cell in enumerate(header):
        label = " ".join(str(cell or "").split())[:60]
        if idx in used or not label or _NUMBER_COL_RE.match(label):
            continue
        out.append((idx, label))
    return out[:CATALOG_MAX_EXTRA_COLUMNS]


_NUMBER_COL_RE = re.compile(r"^(№|#|n|nn|no\.?|п/п|№\s*п/п|№\s*пп)$", re.IGNORECASE)


def row_to_product(row: List[Any], cols: Dict[str, int], extra_cols: List[tuple]) -> Optional[Dict[str, Any]]:
    """Строка таблицы → позиция каталога (None — строка без названия).
    fields — какие колонки есть в таблице: повторный импорт меняет только их, остальное владельца не трогает."""
    get = lambda field: row[cols[field]] if field in cols and cols[field] < len(row) else ""  # noqa: E731
    title = " ".join(str(get("title")).split())[:500]
    if not title:
        return None
    extras = {}
    for idx, label in extra_cols:
        value = " ".join(str(row[idx] if idx < len(row) else "").split())[:300]
        if value:
            extras[label] = value
    # Одно название у разных позиций — норма для запчастей («Колодки передние» на Camry и на Corolla):
    # повтором считаем только совпадение названия И характеристик.
    key = "|".join([_norm(title)] + [_norm(v) for v in extras.values()])
    photo = str(get("photo") or "").strip()
    duration = _parse_qty(get("duration_min")) if "duration_min" in cols else None
    return {
        "title": title,
        "price": parse_price(get("price")),
        "body": str(get("body") or "").strip(),
        "in_stock": parse_in_stock(get("in_stock")),
        "keywords": str(get("keywords") or "").strip() or None,
        "attributes": extras,
        "photo_url": photo if photo.startswith(("http://", "https://")) else None,
        "key": key,
        "collection": " ".join(str(get("collection") or "").split())[:120] or None,
        "sizes": [x.strip()[:20] for x in re.split(r"[,;/]+", str(get("sizes") or "")) if x.strip()][:40] or None,
        "stock_qty": _parse_qty(get("stock_qty")) if "stock_qty" in cols else None,
        "old_price": parse_price(get("old_price")) if "old_price" in cols else None,
        "duration_min": duration if duration and 0 < duration <= 24 * 60 else None,
        "fields": sorted(set(cols) | ({"attributes"} if extra_cols else set())),
    }


def rows_to_products(values: List[List[Any]]) -> List[Dict[str, Any]]:
    """Один лист, подписи колонок в первой строке (как было). Excel, CSV и несколько листов —
    catalog_import.parse_sheets: он сам находит строку подписей и коллекции."""
    if not values:
        raise SheetError("Таблица пустая.")
    cols = map_columns(values[0])
    if "title" not in cols:
        raise SheetError("В первой строке нет колонки «Название». Подпишите колонки: Название, Цена, Описание, Наличие.")
    extra_cols = extra_columns(values[0], cols)
    products, seen = [], set()
    for row in values[1:CATALOG_MAX_ROWS + 1]:
        p = row_to_product(row, cols, extra_cols)
        if not p or p["key"] in seen:
            continue
        seen.add(p["key"])
        products.append(p)
    if not products:
        raise SheetError("В таблице нет строк с названием товара или услуги.")
    return products


def read_all_sheets(sheet_id: str) -> List[tuple]:
    """Все листы таблицы через служебный аккаунт: [(название листа, строки)]."""
    from googleapiclient.errors import HttpError
    service = _service()
    try:
        meta = service.spreadsheets().get(spreadsheetId=sheet_id, fields="sheets.properties.title").execute()
        titles = [s["properties"]["title"] for s in meta.get("sheets", [])
                  if s["properties"]["title"] != LEADS_SHEET_TITLE][:30]
        if not titles:
            raise SheetError("В таблице нет листа с прайсом.")
        res = service.spreadsheets().values().batchGet(
            spreadsheetId=sheet_id,
            ranges=[f"'{t}'!A1:Z{CATALOG_MAX_ROWS + 50}" for t in titles],
            valueRenderOption="FORMATTED_VALUE",
        ).execute()
    except HttpError as e:
        raise _http_error(e)
    ranges = res.get("valueRanges", [])
    return [(t, (ranges[i].get("values", []) if i < len(ranges) else [])) for i, t in enumerate(titles)]


def read_catalog(sheet_id: str) -> List[Dict[str, Any]]:
    from backend.services import catalog_import
    parsed = catalog_import.parse_sheets(read_all_sheets(sheet_id))
    return parsed["products"]


def import_catalog(db, agent, user_id, products: List[Dict[str, Any]]) -> Dict[str, int]:
    """Подключённая таблица из настроек («Загрузить прайс в каталог»): создать или обновить позиции,
    позиции прошлой загрузки, которых больше нет в таблице, выключить. Ручные позиции не трогаются."""
    from backend.services import catalog_import
    res = catalog_import.apply(db, agent, user_id, products, source=CATALOG_SOURCE, hide_missing=True)
    db.commit()
    return {"created": res["created"], "updated": res["updated"], "hidden": res["hidden"]}
