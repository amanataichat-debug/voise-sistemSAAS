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
    # «Стоп-лист» (05.12.2026, общепит): отметка в колонке — позиции сегодня нет, агент её не продаёт
    "stop": ("стоп-лист", "стоп лист", "стоплист", "стоп", "stop list", "stop"),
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


def stopped(value: Any) -> bool:
    """Отметка в колонке «Стоп-лист»: да, +, x, стоп, 1 — позиции нет. Пусто, «нет», 0 — есть."""
    text = _norm(value)
    return bool(text) and text not in ("нет", "no", "0", "false", "-", "жок")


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
        # «Стоп-лист» (05.12.2026, общепит): любая отметка — позиции сегодня нет, агент её не продаёт
        "in_stock": parse_in_stock(get("in_stock")) and not stopped(get("stop")),
        "keywords": str(get("keywords") or "").strip() or None,
        "attributes": extras,
        "photo_url": photo if photo.startswith(("http://", "https://")) else None,
        "key": key,
        "collection": " ".join(str(get("collection") or "").split())[:120] or None,
        "sizes": [x.strip()[:20] for x in re.split(r"[,;/]+", str(get("sizes") or "")) if x.strip()][:40] or None,
        "stock_qty": _parse_qty(get("stock_qty")) if "stock_qty" in cols else None,
        "old_price": parse_price(get("old_price")) if "old_price" in cols else None,
        "duration_min": duration if duration and 0 < duration <= 24 * 60 else None,
        "fields": sorted(set(cols) | ({"attributes"} if extra_cols else set())
                         | ({"in_stock"} if "stop" in cols else set())),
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


def read_all_sheets(sheet_id: str, gid: Optional[str] = None) -> List[tuple]:
    """Листы таблицы через служебный аккаунт: [(название листа, строки)]. gid — только лист из ссылки."""
    from googleapiclient.errors import HttpError
    service = _service()
    try:
        meta = service.spreadsheets().get(spreadsheetId=sheet_id, fields="sheets.properties(title,sheetId)").execute()
        props = [s["properties"] for s in meta.get("sheets", []) if s["properties"].get("title") != LEADS_SHEET_TITLE]
        if gid is not None and any(str(p.get("sheetId")) == str(gid) for p in props):
            props = [p for p in props if str(p.get("sheetId")) == str(gid)]
        titles = [p["title"] for p in props][:30]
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


PASTE_MAX_CHARS = 2_000_000


def parse_pasted_table(text: str) -> List[List[str]]:
    """Лист, скопированный из Google Таблицы или Excel (Ctrl+A → Ctrl+C): строки через перевод строки,
    ячейки через табуляцию; ячейка с переводом строки приходит в кавычках — её держит csv.
    Пустые строки пропускаются. Без шапки «Название» rows_to_products откажет понятным текстом."""
    import csv
    import io
    text = str(text or "")
    if len(text) > PASTE_MAX_CHARS:
        raise SheetError("Слишком большая таблица для вставки. Разбейте её на части или подключите Google Таблицу.")
    if "\t" not in text:
        raise SheetError("Скопируйте лист целиком вместе с первой строкой (Название, Цена, …): "
                         "в таблице выделите всё (Ctrl+A), скопируйте (Ctrl+C) и вставьте сюда.")
    rows = []
    for row in csv.reader(io.StringIO(text.replace("\r\n", "\n").replace("\r", "\n")), delimiter="\t"):
        if any(str(c).strip() for c in row):
            rows.append([str(c).strip() for c in row])
    return rows


IMPORT_FILE_MAX_BYTES = 5 * 1024 * 1024
_GID_RE = re.compile(r"[#?&]gid=(\d+)")


def _cell_text(value: Any) -> str:
    """Ячейка Excel → текст: 1340.0 → «1340», дата → ДД.ММ.ГГГГ, пусто → «»."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y")
    return str(value).strip()


def _csv_rows(text: str) -> List[List[str]]:
    """CSV/TSV любого вида: разделитель — табуляция, «;» или «,» (по первой строке)."""
    import csv
    import io
    text = (text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    head = text.split("\n", 1)[0]
    delim = max(("\t", ";", ","), key=head.count)
    if not head.count(delim):
        delim = ","
    rows = []
    for row in csv.reader(io.StringIO(text), delimiter=delim):
        if any(str(c).strip() for c in row):
            rows.append([str(c).strip() for c in row])
    return rows


def rows_from_file(filename: str, data: bytes) -> List[List[str]]:
    """Файл меню / прайса (05.12.2026): Excel .xlsx — первый лист (кроме «Заявки»), CSV / TSV / TXT —
    в UTF-8 или Windows-1251. Дальше строки идут в тот же rows_to_products, что у Google Таблицы."""
    name = (filename or "").lower()
    if not data:
        raise SheetError("Файл пустой.")
    if len(data) > IMPORT_FILE_MAX_BYTES:
        raise SheetError("Файл больше 5 МБ. Уберите из него лишние листы и картинки или разбейте на части.")
    if name.endswith(".xls") or data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise SheetError("Старый формат Excel (.xls). Сохраните файл как .xlsx («Файл → Сохранить как → Книга Excel») "
                         "или как CSV и загрузите ещё раз.")
    if name.endswith((".xlsx", ".xlsm")) or data[:2] == b"PK":
        import io
        try:
            from openpyxl import load_workbook
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception:
            raise SheetError("Не получилось открыть файл Excel. Сохраните его ещё раз как .xlsx или CSV.")
        try:
            sheet = next((ws for ws in wb.worksheets if ws.title != LEADS_SHEET_TITLE), None)
            if sheet is None:
                raise SheetError("В файле нет листа с меню или прайсом.")
            rows = []
            for row in sheet.iter_rows(values_only=True):
                cells = [_cell_text(v) for v in row]
                if any(cells):
                    rows.append(cells)
                if len(rows) > CATALOG_MAX_ROWS + 1:
                    break
            return rows
        finally:
            wb.close()
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return _csv_rows(data.decode(enc))
        except UnicodeDecodeError:
            continue
    raise SheetError("Не получилось прочитать файл. Сохраните его как CSV (UTF-8) или .xlsx.")


def fetch_public_sheet(url: str) -> List[List[str]]:
    """Google Таблица по ссылке БЕЗ ключа на сервере (05.12.2026): лист, открытый «Все, у кого есть ссылка»,
    Google отдаёт файлом CSV (export?format=csv). Адрес собираем сами из id таблицы — запрос уходит
    только на docs.google.com. Закрытая таблица → понятная подсказка, как открыть доступ."""
    import httpx
    sheet_id = parse_sheet_id(url)
    if not sheet_id:
        raise SheetError("Это не ссылка на Google Таблицу. Скопируйте адрес из браузера: docs.google.com/spreadsheets/d/…")
    gid = _GID_RE.search(url or "")
    export = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv"
    if gid:
        export += f"&gid={gid.group(1)}"
    closed = SheetError("Таблица закрыта. В Google Таблице нажмите «Настройки доступа» → «Все, у кого есть ссылка» → "
                        "«Читатель» и вставьте ссылку ещё раз. Или скачайте её файлом (Файл → Скачать → Excel) и загрузите файл.")
    try:
        with httpx.Client(timeout=20.0, follow_redirects=True, max_redirects=5) as client:
            r = client.get(export, headers={"User-Agent": "Mozilla/5.0 (Voksy catalog import)"})
    except httpx.HTTPError:
        raise SheetError("Google не ответил. Попробуйте ещё раз через минуту.")
    host = (r.url.host or "").lower()
    if not (host.endswith(".google.com") or host.endswith(".googleusercontent.com")):
        raise closed
    if r.status_code in (401, 403):
        raise closed
    if r.status_code == 404:
        raise SheetError("Таблица не найдена. Проверьте ссылку.")
    if r.status_code != 200:
        raise SheetError("Google не отдал таблицу. Попробуйте ещё раз через минуту.")
    ctype = (r.headers.get("content-type") or "").lower()
    if "html" in ctype or (r.text or "").lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        raise closed   # вместо файла — страница входа в Google
    if len(r.content) > IMPORT_FILE_MAX_BYTES:
        raise SheetError("Таблица больше 5 МБ. Разбейте её на части.")
    return _csv_rows(r.content.decode("utf-8-sig", errors="replace"))


def import_catalog(db, agent, user_id, products: List[Dict[str, Any]], hide_missing: bool = True) -> Dict[str, int]:
    """Создать или обновить позиции каталога из таблицы (services/catalog_import.apply). Ручные позиции не дублируются.
    hide_missing=True (подключённая таблица, меню по ссылке): позиции прошлой загрузки, которых больше нет
    в таблице, выключаются. False (вставка листа, файл): остаются — можно загружать меню частями."""
    from backend.services import catalog_import
    res = catalog_import.apply(db, agent, user_id, products, source=CATALOG_SOURCE, hide_missing=hide_missing)
    db.commit()
    return {"created": res["created"], "updated": res["updated"], "hidden": res["hidden"]}
