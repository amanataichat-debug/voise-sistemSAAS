"""
Импорт каталога из Excel, CSV или ссылки на Google Таблицу (05.12.2026).

Владелец (Старт, Profi, Beauty) или сотрудник с разделом «Каталог» в каталоге нажимает
«Загрузить из Excel / Google Таблицы», выбирает файл или вставляет ссылку — система сама
разбирает прайс и раскладывает позиции по коллекциям. Раньше это было только через
подключение Google Таблицы в настройках (доступ «Редактор» служебному адресу, только
первый лист), а Excel-файла не было ни на одном тарифе.

Что понимает:
  • файл .xlsx / .xlsm (все листы), .csv / .tsv / .txt (разделитель «;», «,», табуляция;
    UTF-8 или Windows-1251); старый .xls / .ods — просим сохранить как .xlsx;
  • ссылку на Google Таблицу: открытую «Всем, у кого есть ссылка» (без листа в ссылке — вся таблица
    файлом .xlsx; с «#gid=…» — только этот лист, как у автообновления меню catalog_sync),
    опубликованную в интернете (…/d/e/…/pubhtml) или закрытую, но с доступом служебному адресу
    платформы (через Google Sheets API);
  • вставку листа (Ctrl+A → Ctrl+C) — api/agent.py → /knowledge/products/import-table.

Разбор (parse_sheets):
  • строка подписей колонок ищется в первых 20 строках («Название», «Наименование», «Товар»,
    «Услуга», «Цена»… — sheets_leads.COLUMN_ALIASES); подписей нет — колонка названий и колонка
    цен угадываются по содержимому;
  • коллекция позиции: колонка «Коллекция / Категория / Раздел» → строка-заголовок над
    позициями («Мужская обувь», объединённая ячейка во всю ширину) → название листа, если
    листов с позициями несколько («Женская», «Детская»; «Лист1» не считается). Два заголовка
    подряд и лист + заголовок дают «Женская / Обувь» — тот же формат, что категории услуг;
  • строки «Итого / Всего» и примечания длиннее 60 символов в одной ячейке пропускаются.

Запись (apply): позиция прошлой загрузки (любой — файл или таблица) находится по ключу
(название + характеристики), иначе единственная ручная позиция с тем же названием обновляется,
а не дублируется. Меняются только поля, колонки которых есть в таблице: фото, остаток по
размерам и цветам, ручные характеристики владельца остаются. Позиции прошлой загрузки, которых
нет в новой таблице, выключаются только по галочке (hide_missing) — у подключённой таблицы
в настройках так было всегда.
"""

import csv
import io
import logging
import re
from datetime import date, datetime, time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from backend.services import sheets_leads as sl
from backend.services.sheets_leads import SheetError

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 15 * 1024 * 1024
MAX_SHEETS = 30
MAX_COLUMNS = 40
HEADER_SCAN_ROWS = 20
NOTE_MAX_CHARS = 60
SOURCE_FILE = "table_file"            # attributes["_source"] позиций из файла
SOURCE_LINK = sl.CATALOG_SOURCE       # из ссылки — как у подключённой таблицы («google_sheet»)
IMPORT_SOURCES = (sl.CATALOG_SOURCE, SOURCE_FILE)
GOOGLE_TIMEOUT = 25

FIELD_LABELS = {
    "title": "Название", "price": "Цена", "old_price": "Цена до скидки", "collection": "Коллекция",
    "sizes": "Размеры", "stock_qty": "Количество", "in_stock": "Наличие", "body": "Описание",
    "keywords": "Ключевые слова", "photo": "Фото", "duration_min": "Длительность", "stop": "Стоп-лист",
}

_GENERIC_SHEET_RE = re.compile(r"^(лист|sheet|page|страница|барак|таблица|list|data|прайс|прайс-лист|price|pricelist)\s*\d*$",
                               re.IGNORECASE)
_TOTAL_RE = re.compile(r"^(итого|всего|total|сумма|жалпы)\b", re.IGNORECASE)
_PUB_RE = re.compile(r"/spreadsheets/d/e/([a-zA-Z0-9_-]{20,})")
_GID_RE = re.compile(r"[#?&]gid=(\d+)")
_LETTER_RE = re.compile(r"[A-Za-zА-Яа-яЁёӨөҮүҢң]")


# ════════════════════════════════════════════════════════════ чтение файла и ссылки

def _cell_text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "да" if v else "нет"
    if isinstance(v, float):
        if v != v:  # NaN
            return ""
        if v.is_integer():
            return str(int(v))
        return ("%.4f" % v).rstrip("0").rstrip(".")
    if isinstance(v, datetime):
        return v.strftime("%d.%m.%Y") if v.time() == time(0, 0) else v.strftime("%d.%m.%Y %H:%M")
    if isinstance(v, date):
        return v.strftime("%d.%m.%Y")
    if isinstance(v, time):
        return v.strftime("%H:%M")
    return " ".join(str(v).split())


def _trim_rows(rows: Iterable[Iterable[Any]]) -> List[List[str]]:
    """Строки → текст, без пустого хвоста; не больше предела строк и колонок."""
    out: List[List[str]] = []
    limit = sl.CATALOG_MAX_ROWS + 50
    for row in rows:
        cells = [_cell_text(v) for v in list(row)[:MAX_COLUMNS]]
        while cells and not cells[-1]:
            cells.pop()
        out.append(cells)
        if len(out) >= limit:
            break
    while out and not out[-1]:
        out.pop()
    return out


def _read_xlsx(data: bytes) -> List[Tuple[str, List[List[str]]]]:
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:
        logger.info(f"[CAT-IMPORT] xlsx не открылся: {e}")
        raise SheetError("Не получилось открыть файл Excel. Сохраните его заново как «Книга Excel (.xlsx)» и загрузите ещё раз.")
    sheets = []
    try:
        for ws in wb.worksheets[:MAX_SHEETS]:
            if getattr(ws, "sheet_state", "visible") != "visible":
                continue  # скрытые листы — служебные (формулы, справочники)
            sheets.append((ws.title, _trim_rows(ws.iter_rows(values_only=True))))
    finally:
        try:
            wb.close()
        except Exception:
            pass
    return sheets


def _decode_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _read_csv(data: bytes) -> List[Tuple[str, List[List[str]]]]:
    text = _decode_text(data)
    sample = text[:8192]
    delim = None
    try:
        delim = csv.Sniffer().sniff(sample, delimiters=";,\t|").delimiter
    except csv.Error:
        first = next((ln for ln in sample.splitlines() if ln.strip()), "")
        counts = {d: first.count(d) for d in (";", "\t", ",", "|")}
        best = max(counts, key=counts.get)
        delim = best if counts[best] else ";"
    rows = csv.reader(io.StringIO(text), delimiter=delim)
    return [("CSV", _trim_rows(rows))]


def read_file(filename: str, data: bytes) -> List[Tuple[str, List[List[str]]]]:
    """Файл владельца → [(название листа, строки текста)]."""
    if not data:
        raise SheetError("Файл пустой.")
    if len(data) > MAX_FILE_BYTES:
        raise SheetError(f"Файл больше {MAX_FILE_BYTES // (1024 * 1024)} МБ. Уберите из него картинки или разбейте на несколько файлов.")
    name = (filename or "").lower().strip()
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    if data[:4] == b"PK\x03\x04" and ext not in ("ods", "numbers"):
        return _read_xlsx(data)
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" or ext in ("xls", "ods", "numbers"):
        raise SheetError("Это старый формат таблицы. Откройте файл и сохраните как «Книга Excel (.xlsx)» или CSV, затем загрузите ещё раз.")
    if ext in ("xlsx", "xlsm"):
        raise SheetError("Не получилось открыть файл Excel. Сохраните его заново как «Книга Excel (.xlsx)» и загрузите ещё раз.")
    head = data[:2048].lstrip().lower()
    if head.startswith(b"<!doctype") or head.startswith(b"<html") or b"%pdf" in data[:8]:
        raise SheetError("Это не таблица. Загрузите файл Excel (.xlsx) или CSV.")
    return _read_csv(data)


def _http_get(url: str) -> Tuple[int, str, bytes]:
    """GET с переходами по редиректам; не больше MAX_FILE_BYTES. Подменяется в тестах."""
    import httpx
    with httpx.Client(follow_redirects=True, timeout=GOOGLE_TIMEOUT,
                      headers={"User-Agent": "Mozilla/5.0 (Voksy AI catalog import)"}) as client:
        with client.stream("GET", url) as r:
            chunks, size = [], 0
            for chunk in r.iter_bytes():
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise SheetError(f"Таблица больше {MAX_FILE_BYTES // (1024 * 1024)} МБ.")
                chunks.append(chunk)
            return r.status_code, r.headers.get("content-type", ""), b"".join(chunks)


def _looks_html(body: bytes) -> bool:
    head = body[:512].lstrip().lower()
    return head.startswith(b"<!doctype") or head.startswith(b"<html")


def _closed_text() -> str:
    email = sl.service_account_email()
    tail = (f" Или добавьте адрес {email} в «Настройки доступа» как читателя." if email else "")
    return ("Таблица закрыта. В Google Таблице нажмите «Настройки доступа» → «Все, у кого есть ссылка» → "
            "«Читатель» и вставьте ссылку ещё раз." + tail)


def fetch_google(url: str) -> Tuple[str, List[Tuple[str, List[List[str]]]]]:
    """Ссылка на Google Таблицу → (название, листы). SheetError с понятным текстом, если не открыть."""
    url = (url or "").strip()
    if not url:
        raise SheetError("Вставьте ссылку на Google Таблицу.")
    pub = _PUB_RE.search(url)
    sid = None if pub else sl.parse_sheet_id(url)
    if not pub and not sid:
        if url.startswith(("http://", "https://")):
            raise SheetError("Пока понимаем ссылки Google Таблиц. Файл Excel загрузите кнопкой «Выбрать файл».")
        raise SheetError("Не похоже на ссылку на Google Таблицу.")
    # Лист в ссылке (…#gid=123) — читаем только его: так понимает ссылку и автообновление меню
    # (catalog_sync), «что открыто по ссылке, то и загрузится». Без gid («Копировать ссылку» в окне
    # доступа) — вся таблица файлом .xlsx, каждый лист с позициями — своя коллекция.
    gm = _GID_RE.search(url)
    gid = gm.group(1) if gm else None
    if gid is not None and not pub:
        # тот же путь, что у загрузки меню (sheets_leads.fetch_public_sheet): CSV листа, проверка хоста,
        # страница входа Google = «таблица закрыта»
        try:
            return "Google Таблица", [("Google Таблица", sl.fetch_public_sheet(url))]
        except SheetError as e:
            if sl.service_account_email():
                try:
                    info = sl.check_access(sid)
                    return info.get("title") or "Google Таблица", sl.read_all_sheets(sid, gid=gid)
                except Exception as e2:
                    logger.info(f"[CAT-IMPORT] служебный доступ к таблице не подошёл: {e2}")
            raise e
    if pub:
        export = (f"https://docs.google.com/spreadsheets/d/e/{pub.group(1)}/pub?gid={gid}&single=true&output=csv" if gid
                  else f"https://docs.google.com/spreadsheets/d/e/{pub.group(1)}/pub?output=xlsx")
    else:
        export = f"https://docs.google.com/spreadsheets/d/{sid}/export?format=xlsx"
    try:
        status, _ctype, body = _http_get(export)
    except SheetError:
        raise
    except Exception as e:
        logger.warning(f"[CAT-IMPORT] Google не ответил: {e}")
        status, body = 0, b""
    if status == 200 and body[:4] == b"PK\x03\x04":
        return "Google Таблица", _read_xlsx(body)
    if status == 200 and gid is not None and body and not _looks_html(body):
        return "Google Таблица", [("Google Таблица", _read_csv(body)[0][1])]
    if status == 404 and pub:
        raise SheetError("Таблица не найдена. Проверьте ссылку.")
    # Закрытая таблица: может, её уже открыли служебному адресу (подключали в настройках)
    if sid and sl.service_account_email():
        try:
            info = sl.check_access(sid)
            return info.get("title") or "Google Таблица", sl.read_all_sheets(sid, gid=gid)
        except SheetError as e:
            logger.info(f"[CAT-IMPORT] служебный доступ к таблице не подошёл: {e}")
        except Exception as e:
            logger.warning(f"[CAT-IMPORT] Google Sheets API: {e}")
    if status == 0:
        raise SheetError("Google не ответил. Попробуйте ещё раз через минуту или загрузите таблицу файлом.")
    if status == 404:
        raise SheetError("Таблица не найдена. Проверьте ссылку.")
    raise SheetError(_closed_text())


# ════════════════════════════════════════════════════════════ разбор

def _nonempty(row: List[str]) -> List[int]:
    return [i for i, c in enumerate(row) if str(c).strip()]


def _texty(v: str) -> bool:
    """Похоже на название: есть буквы и это не цена («1 500 сом»), либо букв много."""
    letters = len(_LETTER_RE.findall(v or ""))
    return letters >= 3 or (letters > 0 and sl.parse_price(v) is None)


def _numeric(v: str) -> bool:
    v = (v or "").strip()
    if not v or not re.search(r"\d", v):
        return False
    letters = _LETTER_RE.findall(v)
    return len(letters) <= 4 and sl.parse_price(v) is not None   # «1 500 сом», «$25»


def _find_header(rows: List[List[str]]) -> Tuple[int, Dict[str, int]]:
    for i, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        cols = sl.map_columns(row)
        if "title" in cols and (len(cols) >= 2 or len(_nonempty(row)) >= 2):
            return i, cols
    # список из одной колонки с подписью «Название» / «Услуга»
    for i, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        cols = sl.map_columns(row)
        if "title" in cols and len(_nonempty(row)) == 1:
            return i, cols
    return -1, {}


def _guess_columns(rows: List[List[str]]) -> Dict[str, int]:
    """Подписей колонок нет: колонка названий — где почти везде текст, колонка цен — где почти везде числа."""
    data = [r for r in rows if len(_nonempty(r)) >= 2][:300]
    if len(data) < 2:
        # список одних названий без подписи: все строки — одна ячейка с текстом в одной колонке
        singles = [(_nonempty(r)[0], r[_nonempty(r)[0]]) for r in rows if len(_nonempty(r)) == 1][:300]
        if len(singles) >= 2 and len({c for c, _ in singles}) == 1 and all(_texty(v) for _, v in singles):
            return {"title": singles[0][0]}
        return {}
    width = max(len(r) for r in data)
    title_col = price_col = None
    for c in range(width):
        vals = [r[c] for r in data if c < len(r) and r[c].strip()]
        if len(vals) < len(data) * 0.5:
            continue
        if title_col is None and sum(1 for v in vals if _texty(v)) >= len(vals) * 0.6:
            title_col = c
    if title_col is None:
        return {}
    for c in range(width):
        if c == title_col:
            continue
        vals = [r[c] for r in data if c < len(r) and r[c].strip()]
        if len(vals) >= len(data) * 0.4 and sum(1 for v in vals if _numeric(v)) >= len(vals) * 0.6:
            price_col = c
            break
    cols = {"title": title_col}
    if price_col is not None:
        cols["price"] = price_col
    return cols


def _parse_sheet(title: str, rows: List[List[str]], allow_guess: bool = True) -> Dict[str, Any]:
    """Один лист → позиции с коллекцией из колонки или строк-заголовков (без названия листа)."""
    info: Dict[str, Any] = {"title": title, "products": [], "columns": [], "extra": [], "guessed": False, "skipped": None}
    if not any(rows):
        info["skipped"] = "пустой лист"
        return info
    header_idx, cols = _find_header(rows)
    if header_idx < 0:
        cols = _guess_columns(rows) if allow_guess else {}
        if not cols:
            info["skipped"] = "не нашли колонку с названием"
            return info
        info["guessed"] = True
        extra_cols: List[tuple] = []
    else:
        extra_cols = sl.extra_columns(rows[header_idx], cols)
    info["columns"] = [FIELD_LABELS[f] for f in FIELD_LABELS if f in cols]
    info["extra"] = [label for _, label in extra_cols]
    title_col = cols["title"]

    items: List[Tuple[str, Any]] = []   # ("lone", текст) | ("full", позиция)
    for row in rows[header_idx + 1:]:
        filled = _nonempty(row)
        if not filled:
            continue
        name = row[title_col].strip() if title_col < len(row) else ""
        if len(filled) == 1:
            text = row[filled[0]].strip()
            if _TOTAL_RE.match(text) or len(text) > NOTE_MAX_CHARS or not _LETTER_RE.search(text):
                continue
            items.append(("lone", text))
            continue
        if not name or _TOTAL_RE.match(name):
            continue
        p = sl.row_to_product(row, cols, extra_cols)
        if p:
            items.append(("full", p))

    has_full = any(kind == "full" for kind, _ in items)
    products: List[Dict[str, Any]] = []
    section, pending, last = None, [], None
    for kind, val in items:
        if kind == "lone" and has_full:
            # заголовок раздела: «Мужская» → «Обувь» подряд = «Мужская / Обувь»
            pending = [val] if last == "full" or not pending else pending + [val]
            last = "lone"
            continue
        if kind == "lone":
            # на листе только названия (список услуг без цен) — каждая строка позиция
            val = sl.row_to_product([val], {"title": 0}, []) or None
            if not val:
                continue
        if pending:
            section = " / ".join(pending[-2:])[:120]
            pending = []
        last = "full"
        val["section"] = section
        products.append(val)
        if len(products) >= sl.CATALOG_MAX_ROWS:
            break
    info["products"] = products
    if not products and not info["skipped"]:
        info["skipped"] = "нет строк с названием"
    return info


def parse_sheets(sheets: List[Tuple[str, List[List[str]]]]) -> Dict[str, Any]:
    """Листы → позиции с коллекциями + сводка для предпросмотра. SheetError, если позиций нет."""
    sheets = [(t, rows) for t, rows in sheets[:MAX_SHEETS] if t != sl.LEADS_SHEET_TITLE]
    # Колонки «на глаз» угадываем, только если ни на одном листе нет подписей: иначе лист «Заказы»
    # или «Расчёты» рядом с прайсом превратился бы в позиции каталога.
    parsed = [_parse_sheet(t, rows, allow_guess=False) for t, rows in sheets]
    if not any(p["products"] for p in parsed):
        parsed = [_parse_sheet(t, rows, allow_guess=True) for t, rows in sheets]
    with_items = [s for s in parsed if s["products"]]
    use_sheet_names = len(with_items) > 1
    products: List[Dict[str, Any]] = []
    seen = set()
    for sh in with_items:
        sheet_col = None
        if use_sheet_names and not _GENERIC_SHEET_RE.match(sh["title"].strip()):
            sheet_col = " ".join(sh["title"].split())[:120]
        for p in sh["products"]:
            section = p.pop("section", None)
            if not p.get("collection"):
                p["collection"] = (" / ".join(x for x in (sheet_col, section) if x)[:120]) or None
            if p.get("collection") and "collection" not in p["fields"]:
                p["fields"] = sorted(set(p["fields"]) | {"collection"})
            # одно название в разных коллекциях («Футболка» мужская и женская) — разные позиции
            key = p["key"]
            if key in seen:
                key = key + "|" + sl._norm(p.get("collection") or "")
                if key in seen:
                    continue
                p["key"] = key
            seen.add(key)
            products.append(p)
            if len(products) >= sl.CATALOG_MAX_ROWS:
                break
        if len(products) >= sl.CATALOG_MAX_ROWS:
            break
    if not products:
        reasons = "; ".join(f"«{s['title']}»: {s['skipped']}" for s in parsed if s.get("skipped"))
        raise SheetError("Не нашли в таблице ни одной позиции. Подпишите колонки в первой строке: "
                         "Название, Цена, Описание (можно ещё Коллекция, Размеры, Количество, Фото)."
                         + (f" ({reasons})" if reasons else ""))
    return {"products": products, "sheets": parsed}


def set_collection_mode(products: List[Dict[str, Any]], mode: str, name: Optional[str] = None) -> None:
    """Выбор владельца в окне: «table» — коллекции из таблицы, «one» — всё в одну, «none» — не трогать коллекции."""
    if mode == "one":
        col = " ".join(str(name or "").split())[:120] or None
        for p in products:
            p["collection"] = col
            if col:
                p["fields"] = sorted(set(p["fields"]) | {"collection"})
    elif mode == "none":
        for p in products:
            p["collection"] = None
            p["fields"] = [f for f in p["fields"] if f != "collection"]


def _plural(n: int, one: str, few: str, many: str) -> str:
    a, b = abs(n) % 100, abs(n) % 10
    if 10 < a < 20:
        return many
    return one if b == 1 else few if 2 <= b <= 4 else many


def summary(parsed: Dict[str, Any], sample: int = 8) -> Dict[str, Any]:
    products = parsed["products"]
    cols: Dict[str, int] = {}
    for p in products:
        c = p.get("collection")
        if c:
            cols[c] = cols.get(c, 0) + 1
    columns, extra = [], []
    for sh in parsed["sheets"]:
        for c in sh.get("columns") or []:
            if c not in columns:
                columns.append(c)
        for c in sh.get("extra") or []:
            if c not in extra:
                extra.append(c)
    warnings = []
    no_price = sum(1 for p in products if p.get("price") is None)
    if no_price == len(products):
        warnings.append("Колонку с ценой не нашли — позиции загрузятся без цены. Подпишите колонку «Цена», если она есть.")
    elif no_price:
        warnings.append(f"Без цены: {no_price} {_plural(no_price, 'позиция', 'позиции', 'позиций')} — бот не назовёт цену клиенту. "
                        "Допишете потом прямо в таблице каталога.")
    if any(sh.get("guessed") for sh in parsed["sheets"] if sh["products"]):
        warnings.append("Подписей колонок не нашли — название и цену определили сами. Проверьте примеры ниже.")
    skipped = [f"«{sh['title']}» — {sh['skipped']}" for sh in parsed["sheets"] if sh.get("skipped") and sh["skipped"] != "пустой лист"]
    if skipped:
        warnings.append("Пропущены листы: " + "; ".join(skipped[:5]))
    if len(products) >= sl.CATALOG_MAX_ROWS:
        warnings.append(f"Загружаем первые {sl.CATALOG_MAX_ROWS} позиций — больше за раз нельзя.")
    return {
        "total": len(products),
        "collections": [{"name": k, "count": v} for k, v in cols.items()],
        "no_collection": sum(1 for p in products if not p.get("collection")),
        "columns": columns,
        "extra_columns": extra[:15],
        "with_price": len(products) - no_price,
        "with_photo": sum(1 for p in products if p.get("photo_url")),
        "sheets": [{"title": sh["title"], "products": len(sh["products"]), "skipped": sh.get("skipped")}
                   for sh in parsed["sheets"]],
        "sample": [{
            "title": p["title"], "price": p.get("price"), "old_price": p.get("old_price"),
            "collection": p.get("collection"), "sizes": p.get("sizes"), "stock_qty": p.get("stock_qty"),
            "duration_min": p.get("duration_min"), "in_stock": p.get("in_stock"),
            "attributes": dict(list((p.get("attributes") or {}).items())[:3]),
        } for p in products[:sample]],
        "warnings": warnings,
    }


# ════════════════════════════════════════════════════════════ запись в каталог

def _existing(db, agent) -> Dict[str, Any]:
    from backend.models.agent_knowledge import AgentKnowledgeEntry as E
    by_key: Dict[str, Any] = {}
    imported: Dict[str, List[Any]] = {}
    manual: Dict[str, List[Any]] = {}
    for row in db.query(E).filter(E.agent_config_id == agent.id, E.kind == "product").all():
        attrs = row.attributes if isinstance(row.attributes, dict) else {}
        title = sl._norm(row.title)
        if attrs.get("_source") in IMPORT_SOURCES:
            # до 10.11.2026 позиции сопоставлялись по названию — у старых ключа «_key» нет
            by_key.setdefault(attrs.get("_key") or title, row)
            imported.setdefault(title, []).append(row)
        else:
            manual.setdefault(title, []).append(row)
    return {"by_key": by_key, "imported": imported, "manual": manual}


def _match_all(ex: Dict[str, Any], products: List[Dict[str, Any]]) -> Tuple[List[Any], List[bool], List[Any]]:
    """Какая позиция каталога соответствует каждой строке таблицы. Проходы по очереди, чтобы строка с
    точным ключом не отдала «свою» позицию соседке с тем же названием:
      1) точный ключ (название + характеристики);  2) старая позиция без ключа — по названию;
      3) единственная оставшаяся позиция прошлой загрузки с тем же названием (владелец убрал колонку);
      4) единственная ручная позиция с тем же названием — обновляем её, а не задваиваем.
    Возвращает (позиции, «была ручной», позиции прошлых загрузок без пары)."""
    n = len(products)
    rows: List[Any] = [None] * n
    manual_flag = [False] * n
    used: set = set()
    keys = [p.get("key") or sl._norm(p["title"]) for p in products]
    titles = [sl._norm(p["title"]) for p in products]

    def take(i, row, was_manual=False):
        rows[i] = row
        manual_flag[i] = was_manual
        used.add(id(row))

    for i in range(n):
        row = ex["by_key"].get(keys[i])
        if row is not None and id(row) not in used:
            take(i, row)
    for i in range(n):
        if rows[i] is None:
            row = ex["by_key"].get(titles[i])
            if row is not None and id(row) not in used:
                take(i, row)
    for i in range(n):
        if rows[i] is None:
            free = [r for r in ex["imported"].get(titles[i], []) if id(r) not in used]
            if len(free) == 1:
                take(i, free[0])
    for i in range(n):
        if rows[i] is None:
            same = ex["manual"].get(titles[i], [])
            if len(same) == 1 and id(same[0]) not in used:
                take(i, same[0], True)
    stale = [r for lst in ex["imported"].values() for r in lst if id(r) not in used]
    return rows, manual_flag, stale


def plan(db, agent, products: List[Dict[str, Any]]) -> Dict[str, int]:
    """Сколько позиций будет новых, а сколько обновится (для предпросмотра, без записи)."""
    rows, _flags, stale = _match_all(_existing(db, agent), products)
    update = sum(1 for r in rows if r is not None)
    return {"create": len(rows) - update, "update": update, "stale": sum(1 for r in stale if r.is_active)}


def _signature(row) -> tuple:
    """Что влияет на поиск по смыслу: изменилось — позицию надо переиндексировать."""
    attrs = row.attributes if isinstance(row.attributes, dict) else {}
    return (row.title, row.body, row.price, row.collection, row.keywords,
            tuple(sorted((k, str(v)) for k, v in attrs.items() if not k.startswith("_"))))


def apply(db, agent, user_id, products: List[Dict[str, Any]], *, source: str = SOURCE_FILE,
          hide_missing: bool = False) -> Dict[str, Any]:
    """Создать / обновить позиции (без commit). Возвращает счётчики и коллекции, которые встретились."""
    from backend.models.agent_knowledge import AgentKnowledgeEntry as E

    matched, manual_flags, stale = _match_all(_existing(db, agent), products)
    created = updated = 0
    collections: List[str] = []
    for p, row, was_manual in zip(products, matched, manual_flags):
        fields = set(p.get("fields") or [])
        new = row is None
        if new:
            row = E(user_id=user_id, agent_config_id=agent.id, kind="product", currency="KGS",
                    in_prompt=False, is_active=True, position=0, body="")
            db.add(row)
            created += 1
        else:
            updated += 1
        key = p.get("key") or sl._norm(p["title"])
        before = None if new else _signature(row)
        old_attrs = row.attributes if isinstance(row.attributes, dict) else {}
        if new:
            attrs: Dict[str, Any] = {}
        elif was_manual:
            attrs = dict(old_attrs)                 # характеристики, которые владелец вписал сам, остаются
        else:
            attrs = {k: v for k, v in old_attrs.items() if k.startswith("_")} if "attributes" in fields else dict(old_attrs)
        attrs.update({"_source": source, "_key": key})
        attrs.update(p.get("attributes") or {})
        if p.get("photo_url"):
            attrs["_photo_url"] = p["photo_url"]
        elif "photo" in fields:
            attrs.pop("_photo_url", None)
        row.attributes = attrs
        row.title = p["title"]
        if new or "body" in fields:
            row.body = p.get("body") or ""
            row.char_count = len(row.body)
        if new or "price" in fields:
            row.price = p.get("price")
        if "old_price" in fields:
            row.old_price = p.get("old_price") or None
        if "keywords" in fields:
            row.keywords = p.get("keywords")
        if "duration_min" in fields and p.get("duration_min"):
            row.duration_min = p["duration_min"]
        if p.get("collection"):
            row.collection = p["collection"]
            if p["collection"] not in collections:
                collections.append(p["collection"])
        # остаток по размерам и цветам, заведённый в кабинете, точнее таблицы — его не трогаем
        if not (row.variants or []):
            if new or "in_stock" in fields:
                row.in_stock = p.get("in_stock", True)
            if "sizes" in fields:
                row.sizes = p.get("sizes")
            if "stock_qty" in fields:
                row.stock_qty = p.get("stock_qty")
            if row.stock_qty is not None:
                row.in_stock = row.stock_qty > 0
        # поиск по смыслу пересчитываем только у новых и изменившихся (10 000 позиций — это деньги)
        if new or not row.is_active or before != _signature(row) or row.vector_status not in ("ready", "skipped"):
            row.vector_status = "pending"
        row.is_active = True
    hidden = 0
    if hide_missing:
        # Позиции прошлой загрузки, которых нет в новой таблице, выключаем (не удаляем — вдруг вернутся)
        for row in stale:
            if row.is_active:
                row.is_active = False
                hidden += 1
    db.flush()
    return {"created": created, "updated": updated, "hidden": hidden, "collections": collections}
