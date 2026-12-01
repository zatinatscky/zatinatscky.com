"""Ежедневный Telegram-алерт о золотых слитках от 20 г в наличии на goldcenter.am.

Источник — витрина https://goldcenter.am/bullion. Сайт (Next.js) кладёт в
страницу каталог в формате schema.org: блок JSON-LD ``ItemList``, где у каждого
товара есть ссылка, название, категория (Bullions / Coins), металл, вес, цена
в USD и наличие. Разбираем именно его, а не вёрстку карточек: этот блок сделан
для поисковиков и меняется реже. Вес берём только из JSON-LD — адреса товаров
не всегда совпадают с содержимым (по ссылке ``munze-gold-bar-20g-…`` продаётся
Pamp на 100 г).

В алерт попадают золотые слитки весом от 20 г в наличии; порядок — вес по
убыванию, внутри одного веса цена за грамм по возрастанию. Монеты и серебро не
берём: у монет своя проба и нумизматическая наценка, у серебра цена за грамм в
десятки раз ниже — в общей сортировке они только мешают. У слитка рубли стоят
в скобках рядом с долларами. В подписи — итог по всем слиткам поста: общий вес,
сумма в долларах и в рублях.

Цены — в долларах (как на сайте) и в рублях по официальному курсу ЦБ РФ на
день алерта. В шапке — биржевая цена золота за грамм на момент алерта, чтобы
глазами оценить премию слитка к бирже: спот XAU/USD из публичной ленты
котировок Swissquote (середина между bid и ask). Свой спот GoldCenter отдаёт
только через закрытый API по ключу, поэтому рядом показываем то, что сайт
публикует открыто: цену магазина за грамм золота 999.9 в Ереване (покупка /
продажа) с главной страницы. Сбой любого из этих источников алерт не
останавливает — пропадает только соответствующая строка.

Журнал цен — SQLite-файл ``gold/data/goldcenter.sqlite3`` (путь можно
переопределить через ``GOLD_DB_PATH``): на каждую дату обновления в нём лежат
слитки от 20 г с ценами в долларах. Алерт сравнивает витрину с прошлой датой
журнала и помечает слитки: «подешевел» / «подорожал» (на сколько) или «новый».

Скрипт обходится стандартной библиотекой (urllib, sqlite3, xml): systemd-таймер
запускает его прямо на хосте (``deploy/gold-alert.timer``), без отдельного
образа и контейнера БД. Окружение — из корневого ``.env``:
``TELEGRAM_BOT_TOKEN`` (тот же бот, что у IVAN) и ``GOLD_CHANNEL_ID``
(числовой id приватного канала, ``-100…``).

Запуск:
    python3 gold/goldcenter.py             # собрать, записать в журнал, отправить
    python3 gold/goldcenter.py --dry-run   # только напечатать сообщение, журнал не меняется
    python3 gold/goldcenter.py --journal   # показать журнал за последние 14 дат
"""

from __future__ import annotations

import argparse
import html
import itertools
import json
import logging
import os
import re
import sqlite3
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

_log = logging.getLogger("gold.goldcenter")

# --- Источник и получатель --------------------------------------------------

CATALOG_URL = "https://goldcenter.am/bullion"
# Стандартный User-Agent urllib («Python-urllib/3.x») сайт отсекает с 403,
# поэтому представляемся явно — как и остальные сборщики проекта.
USER_AGENT = "zatinatscky-gold/1.0 (+https://zatinatscky.com)"
TELEGRAM_API = "https://api.telegram.org"

# Слитки легче этого веса не попадают ни в алерт, ни в журнал.
MIN_GRAMS = 20.0

# --- Рынок: биржа, курс ЦБ, цена GoldCenter ---------------------------------

# Публичная лента котировок Swissquote: bid/ask спота XAU/USD по профилям спреда.
SPOT_URL = "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/XAU/USD"
# Официальные курсы ЦБ РФ (XML в windows-1251) и запасное зеркало в JSON.
# Зеркало отдаёт последний опубликованный курс: в 12:00 МСК это курс на сегодня
# (курс на завтра ЦБ публикует после обеда).
CBR_DAILY_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
CBR_MIRROR_URL = "https://www.cbr-xml-daily.ru/daily_json.js"
# Главная GoldCenter: в данных страницы лежат цены магазина за грамм по пробам.
HOME_URL = "https://goldcenter.am/"
# Плоские JSON-объекты с ценой по пробе в RSC-данных Next.js на главной;
# объект лежит внутри JS-строки, поэтому кавычки в нём экранированы (\").
LOCAL_PRICE_RE = re.compile(r'\{[^{}]*\\"purity\\"[^{}]*\}')
TROY_OUNCE_GRAMS = 31.1034768

# --- Оформление сообщения ---------------------------------------------------

# Время в подписи и даты журнала — московские, как и расписание в
# deploy/gold-alert.timer.
DISPLAY_TZ = ZoneInfo("Europe/Moscow")
# Telegram принимает до 4096 символов видимого текста; держим запас.
MESSAGE_LIMIT = 3800
# Неразрывный пробел: Telegram не перенесёт строку посреди «12 895 $».
NBSP = "\u00a0"
# Отступ второй строки слитка (цена за грамм) — под названием, а не под точкой.
INDENT = NBSP * 3
CURRENCY_SIGNS = {"USD": "$", "AMD": "֏", "RUB": "₽", "EUR": "€"}
MONTHS_RU = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)

# Единицы веса schema.org (коды UN/CEFACT) → граммы. Сейчас сайт отдаёт только
# GRM; килограммы и тройские унции — на случай, если появятся крупные слитки.
GRAMS_PER_UNIT = {"GRM": 1.0, "KGM": 1000.0, "APZ": TROY_OUNCE_GRAMS}

# Блоки <script type="application/ld+json"> (с любыми другими атрибутами).
LD_JSON_RE = re.compile(
    r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    flags=re.S | re.I,
)

# --- Журнал цен -------------------------------------------------------------

# journal_dates — даты обновления: одна строка на день, когда скрипт записал
# витрину (даже если слитков в тот день не было). journal_bars — слитки от
# MIN_GRAMS, которые были в наличии в этот день. Повторный запуск в тот же
# день перезаписывает день целиком, поэтому ручные прогоны не сбивают
# сравнение «с прошлым алертом».
JOURNAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS journal_dates (
    obs_date    TEXT PRIMARY KEY,  -- YYYY-MM-DD по Москве
    recorded_at TEXT NOT NULL      -- момент последней записи за день, UTC
);
CREATE TABLE IF NOT EXISTS journal_bars (
    obs_date TEXT NOT NULL,        -- дата из journal_dates
    url      TEXT NOT NULL,        -- ссылка на товар — идентификатор слитка
    name     TEXT NOT NULL,
    grams    REAL NOT NULL,
    price    REAL NOT NULL,
    currency TEXT NOT NULL,
    PRIMARY KEY (obs_date, url)
);
"""


@dataclass(frozen=True)
class Bar:
    """Слиток с витрины — всё, что нужно для строки алерта."""

    name: str
    url: str
    grams: float
    price: float
    currency: str

    @property
    def price_per_gram(self) -> float:
        return self.price / self.grams


@dataclass(frozen=True)
class Spot:
    """Биржевая (спотовая) цена золота XAU/USD."""

    usd_per_oz: float
    quoted_at: datetime  # время котировки, UTC

    @property
    def usd_per_gram(self) -> float:
        return self.usd_per_oz / TROY_OUNCE_GRAMS


@dataclass(frozen=True)
class LocalPrice:
    """Цена GoldCenter за грамм золота 999.9 в Ереване, $."""

    buy: float   # магазин покупает
    sell: float  # магазин продаёт


@dataclass(frozen=True)
class Market:
    """Рыночные данные для шапки алерта; источник, который не ответил, — None."""

    spot: Spot | None
    usd_rub: float | None  # официальный курс ЦБ РФ, ₽ за $
    local: LocalPrice | None


# --- HTTP -------------------------------------------------------------------


def _http(request: urllib.request.Request, *, idempotent: bool, attempts: int = 3) -> bytes:
    """Выполняет запрос с повторами при 429/5xx и сбоях соединения.

    Таймаут чтения повторяем только для идемпотентных запросов: если
    sendMessage уже дошёл до Telegram, повтор продублировал бы пост в канале.
    """
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=45) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            # 4xx (кроме 429) повтором не лечится — отдаём ошибку сразу.
            if (exc.code != 429 and exc.code < 500) or attempt == attempts:
                raise
            _log.warning("HTTP %s, повтор %d/%d", exc.code, attempt, attempts - 1)
        except urllib.error.URLError as exc:
            # DNS, отказ или таймаут подключения — запрос до сервера не дошёл.
            if attempt == attempts:
                raise
            _log.warning("сеть: %s, повтор %d/%d", exc.reason, attempt, attempts - 1)
        except TimeoutError:
            if not idempotent or attempt == attempts:
                raise
            _log.warning("таймаут ответа, повтор %d/%d", attempt, attempts - 1)
        time.sleep(5 * attempt)
    raise AssertionError("unreachable")


def _get(url: str) -> bytes:
    """GET с нашим User-Agent и повторами."""
    return _http(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), idempotent=True)


def fetch_catalog_page() -> str:
    """HTML витрины слитков."""
    return _get(CATALOG_URL).decode("utf-8", errors="replace")


# --- Разбор каталога --------------------------------------------------------


def _ld_objects(page: str) -> Iterator[dict[str, Any]]:
    """Все JSON-объекты из блоков JSON-LD страницы (блок бывает и массивом)."""
    for raw in LD_JSON_RE.findall(page):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            _log.warning("пропускаю нечитаемый блок JSON-LD")
            continue
        for obj in data if isinstance(data, list) else [data]:
            if isinstance(obj, dict):
                yield obj


def catalog_products(page: str) -> list[dict[str, Any]]:
    """Товары из JSON-LD ItemList витрины."""
    lists = [obj for obj in _ld_objects(page) if obj.get("@type") == "ItemList"]
    # Пустой или пропавший каталог — это поломка на стороне сайта, а не
    # «слитков нет»: такой алерт в канал слать нельзя.
    if not lists:
        raise RuntimeError("на странице нет JSON-LD ItemList — похоже, сайт поменял разметку")
    products = [
        element["item"]
        for item_list in lists
        for element in item_list.get("itemListElement") or []
        if isinstance(element, dict) and isinstance(element.get("item"), dict)
    ]
    if not products:
        raise RuntimeError("каталог JSON-LD пуст — витрина не отдала товары")
    return products


def gold_bars_in_stock(products: list[dict[str, Any]]) -> list[Bar]:
    """Золотые слитки от MIN_GRAMS в наличии, отсортированные для алерта."""
    bars: list[Bar] = []
    for product in products:
        offer = product.get("offers") or {}
        # schema.org допускает и список предложений — берём первое.
        if isinstance(offer, list):
            offer = offer[0] if offer else {}

        # Фильтр: категория Bullions (не Coins), металл — золото, есть в наличии.
        is_bar = "bullion" in str(product.get("category", "")).lower()
        is_gold = str(product.get("material", "")).lower() == "gold"
        in_stock = str(offer.get("availability", "")).rsplit("/", 1)[-1] == "InStock"
        if not (is_bar and is_gold and in_stock):
            continue

        # Вес и цена; товар с непонятными значениями пропускаем, но пишем в лог.
        url = urllib.parse.urljoin(CATALOG_URL, str(product.get("url") or offer.get("url") or ""))
        weight = product.get("weight") or {}
        try:
            grams = float(weight["value"]) * GRAMS_PER_UNIT[weight.get("unitCode") or "GRM"]
            price = float(offer["price"])
        except (KeyError, TypeError, ValueError):
            _log.warning("пропускаю %s: не разобрать вес %r или цену %r", url, weight, offer.get("price"))
            continue
        if grams <= 0 or price <= 0:
            _log.warning("пропускаю %s: вес %s г, цена %s", url, grams, price)
            continue

        # Лёгкие слитки отсеиваем уже после разбора веса — по фактическим граммам.
        if grams < MIN_GRAMS:
            continue

        bars.append(Bar(
            name=str(product.get("name") or "").strip() or "Без названия",
            url=url,
            grams=grams,
            price=price,
            currency=str(offer.get("priceCurrency") or "USD").upper(),
        ))

    # Вес по убыванию, затем цена за грамм по возрастанию; название — для стабильного порядка.
    bars.sort(key=lambda bar: (-bar.grams, bar.price_per_gram, bar.name))
    return bars


# --- Рынок: биржа, курс ЦБ, цена GoldCenter ---------------------------------


def fetch_spot() -> Spot:
    """Спот XAU/USD: медиана середин bid/ask по всем профилям ленты Swissquote."""
    feed = json.loads(_get(SPOT_URL))
    mids: list[float] = []
    stamps: list[int] = []
    for platform in feed:
        for quote in platform.get("spreadProfilePrices") or []:
            bid, ask = float(quote["bid"]), float(quote["ask"])
            if 0 < bid <= ask:
                mids.append((bid + ask) / 2)
        if platform.get("ts"):
            stamps.append(int(platform["ts"]))
    if not mids or not stamps:
        raise RuntimeError("лента Swissquote не отдала котировку XAU/USD")
    spot = Spot(
        usd_per_oz=statistics.median(mids),
        quoted_at=datetime.fromtimestamp(max(stamps) / 1000, timezone.utc),
    )
    # Защита от мусора в ленте: цена унции вне разумных пределов — не котировка.
    if not 100 < spot.usd_per_oz < 100_000:
        raise RuntimeError(f"подозрительная котировка XAU/USD: {spot.usd_per_oz}")
    return spot


def _cbr_usd_rub(day: date) -> float:
    """Курс доллара из XML ЦБ РФ на дату (в XML десятичная запятая и номинал)."""
    root = ET.fromstring(_get(f"{CBR_DAILY_URL}?date_req={day:%d/%m/%Y}"))
    for valute in root.iter("Valute"):
        if valute.findtext("CharCode") == "USD":
            value = float((valute.findtext("Value") or "").replace(",", "."))
            return value / int(valute.findtext("Nominal") or 1)
    raise RuntimeError("в ответе ЦБ нет доллара")


def fetch_usd_rub(day: date) -> float:
    """Официальный курс ЦБ РФ (₽ за $), действующий в day; при сбое cbr.ru — зеркало."""
    try:
        rate = _cbr_usd_rub(day)
    except Exception as exc:  # блокировка, HTML вместо XML, нет доллара в ответе
        _log.warning("cbr.ru не отдал курс (%s), беру зеркало cbr-xml-daily.ru", exc)
        usd = json.loads(_get(CBR_MIRROR_URL))["Valute"]["USD"]
        rate = float(usd["Value"]) / int(usd["Nominal"])
    if not 1 < rate < 1000:
        raise RuntimeError(f"подозрительный курс USD/RUB: {rate}")
    return rate


def fetch_local_price() -> LocalPrice:
    """Цена GoldCenter за грамм золота 999.9 в Ереване из данных главной страницы."""
    page = _get(HOME_URL).decode("utf-8", errors="replace")
    for chunk in LOCAL_PRICE_RE.findall(page):
        try:
            item = json.loads(chunk.replace('\\"', '"'))
        except ValueError:
            continue
        if (item.get("city"), item.get("metal"), item.get("purity")) == ("Yerevan", "gold", "999.9"):
            return LocalPrice(buy=float(item["buy_price"]), sell=float(item["sell_price"]))
    raise RuntimeError("на главной goldcenter.am нет цены золота 999.9 для Еревана")


def fetch_market(day: date) -> Market:
    """Биржа, курс ЦБ и цена GoldCenter для шапки.

    Это дополнение к списку слитков, поэтому сбой источника не валит алерт:
    вместо данных — None, а в сообщении не будет соответствующей строки.
    """
    def safely(what: str, load: Callable[[], Any]) -> Any:
        try:
            return load()
        except Exception as exc:
            _log.warning("%s: нет данных (%s)", what, exc)
            return None

    return Market(
        spot=safely("спот XAU/USD", fetch_spot),
        usd_rub=safely("курс ЦБ", lambda: fetch_usd_rub(day)),
        local=safely("цена GoldCenter 999.9", fetch_local_price),
    )


# --- Журнал цен (SQLite) ----------------------------------------------------


def journal_path() -> Path:
    """gold/data/goldcenter.sqlite3 рядом со скриптом; GOLD_DB_PATH — свой путь."""
    custom = os.environ.get("GOLD_DB_PATH", "").strip()
    return Path(custom) if custom else Path(__file__).resolve().parent / "data" / "goldcenter.sqlite3"


def open_journal(path: Path, *, read_only: bool) -> sqlite3.Connection | None:
    """Подключение к журналу.

    read_only — для --dry-run и --journal: файл не создаём и не меняем; если
    журнала ещё нет, возвращаем None (сравнивать не с чем).
    """
    if read_only:
        if not path.exists():
            return None
        return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(JOURNAL_SCHEMA)
    return conn


def previous_snapshot(
    conn: sqlite3.Connection | None, day: date
) -> tuple[date | None, dict[str, tuple[float, float]]]:
    """Последняя дата журнала раньше day и слитки на неё: url → (вес, цена)."""
    if conn is None:
        return None, {}
    (last_date,) = conn.execute(
        "SELECT MAX(obs_date) FROM journal_dates WHERE obs_date < ?", (day.isoformat(),)
    ).fetchone()
    if last_date is None:
        return None, {}
    rows = conn.execute("SELECT url, grams, price FROM journal_bars WHERE obs_date = ?", (last_date,))
    return date.fromisoformat(last_date), {url: (grams, price) for url, grams, price in rows}


def save_snapshot(conn: sqlite3.Connection, day: date, bars: list[Bar]) -> None:
    """Записывает витрину за day; повторный запуск в тот же день перезаписывает день целиком."""
    with conn:  # одна транзакция: день записывается либо целиком, либо никак
        conn.execute("DELETE FROM journal_bars WHERE obs_date = ?", (day.isoformat(),))
        conn.execute(
            "INSERT INTO journal_dates (obs_date, recorded_at) VALUES (?, ?) "
            "ON CONFLICT(obs_date) DO UPDATE SET recorded_at = excluded.recorded_at",
            (day.isoformat(), datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )
        conn.executemany(
            "INSERT OR REPLACE INTO journal_bars (obs_date, url, name, grams, price, currency) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(day.isoformat(), bar.url, bar.name, bar.grams, bar.price, bar.currency) for bar in bars],
        )


def print_journal(conn: sqlite3.Connection | None, dates: int) -> None:
    """Печатает последние даты журнала: на каждую — слитки с ценами."""
    if conn is None:
        print(f"журнала ещё нет ({journal_path()}): он появится после первой отправки алерта")
        return
    days = [row[0] for row in conn.execute(
        "SELECT obs_date FROM journal_dates ORDER BY obs_date DESC LIMIT ?", (dates,)
    )]
    for day in days:
        rows = conn.execute(
            "SELECT grams, name, price, currency, url FROM journal_bars WHERE obs_date = ? "
            "ORDER BY grams DESC, price / grams, name",
            (day,),
        ).fetchall()
        print(f"{day} · слитков: {len(rows)}")
        for grams, name, price, currency, url in rows:
            print(f"  {_weight(grams):>7}  {name:<16} {_money(price, currency, _decimals(price)):>10}  "
                  f"{url.rsplit('/', 1)[-1]}")


# --- Текст сообщения --------------------------------------------------------


def _decimals(value: float) -> int:
    """Цены на сайте целые: центы показываем, только если они есть."""
    return 0 if abs(value - round(value)) < 0.005 else 2


def _number(value: float, decimals: int) -> str:
    """12895 → «12 895», 128.95 → «128,95» (русская запись)."""
    return f"{value:,.{decimals}f}".replace(",", NBSP).replace(".", ",")


def _money(value: float, currency: str, decimals: int = 0) -> str:
    return f"{_number(value, decimals)}{NBSP}{CURRENCY_SIGNS.get(currency, currency)}"


def _weight(grams: float) -> str:
    """100.0 → «100 г», 31.1 → «31,1 г»."""
    return f"{grams:.2f}".rstrip("0").rstrip(".").replace(".", ",") + f"{NBSP}г"


def _day(value: date) -> str:
    """date(2026, 11, 30) → «30 ноября»."""
    return f"{value.day} {MONTHS_RU[value.month - 1]}"


def _rub(value: float) -> str:
    """1058042.3 → «1 058 042 ₽» (рубли без копеек)."""
    return f"{_number(value, 0)}{NBSP}₽"


def _with_rub(dollars: str, rubles: float | None) -> str:
    """«12 835 $ (1 057 209 ₽)»; без курса ЦБ скобки не добавляем."""
    return dollars if rubles is None else f"{dollars} ({_rub(rubles)})"


def _clock(moment: datetime, now: datetime) -> str:
    """Время по Москве; дата — только если не сегодня (в выходные котировка пятничная)."""
    local = moment.astimezone(DISPLAY_TZ)
    if local.date() == now.date():
        return f"{local:%H:%M} МСК"
    return f"{_day(local)}, {local:%H:%M} МСК"


def _market_lines(market: Market, now: datetime) -> list[str]:
    """Строки шапки: биржевая цена грамма, цена GoldCenter 999.9 и курс ЦБ."""
    lines: list[str] = []
    spot, rate = market.spot, market.usd_rub

    # Биржа — главный ориентир для премии слитка, поэтому жирным.
    if spot is None:
        lines.append("📊 Биржа: котировка спота сейчас недоступна")
    else:
        per_gram = f"{_money(spot.usd_per_gram, 'USD', 2)}/г"
        if rate:
            per_gram += f" · {_rub(spot.usd_per_gram * rate)}/г"
        lines.append(f"📊 <b>Биржа: {per_gram}</b>")
        lines.append(
            f"<i>спот XAU/USD {_money(spot.usd_per_oz, 'USD', 2)} за унцию · "
            f"Swissquote, {_clock(spot.quoted_at, now)}</i>"
        )

    # Цена самого магазина за грамм 999.9 — та, что в таблице на главной goldcenter.am.
    if market.local is not None:
        lines.append(
            f"🏪 GoldCenter, золото 999.9: продажа {_money(market.local.sell, 'USD', 2)}/г"
            f" · покупка {_money(market.local.buy, 'USD', 2)}/г"
        )

    if rate:
        lines.append(f"💱 Курс ЦБ на {_day(now)}: {_number(rate, 2)}{NBSP}₽ за $")
    else:
        lines.append("💱 Курс ЦБ недоступен — цены только в $")
    return lines


def price_marks(bars: list[Bar], previous: dict[str, tuple[float, float]]) -> dict[str, str]:
    """Пометки к строкам слитков относительно прошлой даты журнала: url → текст.

    «новый» — этой ссылки не было на витрине в прошлый раз или у неё сменился
    вес (под старым адресом теперь другой слиток). Цена не изменилась — без
    пометки.
    """
    marks: dict[str, str] = {}
    for bar in bars:
        before = previous.get(bar.url)
        if before is None or abs(before[0] - bar.grams) > 1e-6:
            marks[bar.url] = "🆕 новый"
            continue
        delta = bar.price - before[1]
        if abs(delta) < 0.005:
            continue
        verb = "📈 подорожал" if delta > 0 else "📉 подешевел"
        marks[bar.url] = f"{verb} на {_money(abs(delta), bar.currency, _decimals(delta))}"
    return marks


def _bar_line(bar: Bar, mark: str | None, usd_rub: float | None) -> str:
    """Слиток в две строки, название — ссылка на товар. Рубли — в скобках:

    • Pamp 100 — 12 845 $ (1 058 032 ₽)
       128,45 $/г (10 580 ₽/г) · 📉 подешевел на 10 $
    """
    link = f'<a href="{html.escape(bar.url)}">{html.escape(bar.name, quote=False)}</a>'
    price = _money(bar.price, bar.currency, _decimals(bar.price))
    per_gram = f"{_money(bar.price_per_gram, bar.currency, 2)}/г"
    # Рубли — по курсу ЦБ и только для долларовых цен (других на витрине нет).
    # У цены за грамм «/г» остаётся и у рублей в скобках: «128,35 $/г (10 572 ₽/г)».
    if usd_rub and bar.currency == "USD":
        price = _with_rub(price, bar.price * usd_rub)
        per_gram = f"{per_gram} ({_rub(bar.price_per_gram * usd_rub)}/г)"
    details = f"{per_gram} · {mark}" if mark else per_gram
    return f"• {link} — {price}\n{INDENT}{details}"


def _totals_line(bars: list[Bar], usd_rub: float | None) -> str:
    """Итог всех слитков поста: вес, доллары и рубли в скобках.

    «Итого: 514,4 г — 66 715 $ (5 495 291 ₽)». Сумма в деньгах — по ценам
    витрины, а не сложением уже округлённых строк, поэтому на рубль-другой
    может разойтись с суммой рублей в строках. Считаем её, только когда все
    цены долларовые: иначе доллары и рубли были бы суммой не всего списка.
    """
    grams = sum(bar.grams for bar in bars)
    line = f"Итого: {_weight(grams)}"
    if bars and all(bar.currency == "USD" for bar in bars):
        usd = sum(bar.price for bar in bars)
        line += f" — {_with_rub(_money(usd, 'USD', _decimals(usd)), usd * usd_rub if usd_rub else None)}"
    return line


def _visible_len(text: str) -> int:
    """Длина текста так, как её считает Telegram: без HTML-тегов и сущностей."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))


def build_messages(
    bars: list[Bar],
    now: datetime,
    *,
    baseline: date | None,
    marks: dict[str, str],
    market: Market,
) -> list[str]:
    """Алерт в HTML-разметке Telegram; если не влезает в лимит — несколько сообщений.

    baseline — прошлая дата журнала, с которой сравниваются цены (None — журнал
    только начат), marks — пометки из price_marks, market — биржа и курс для шапки.
    """
    # Подпись: итог по слиткам поста (его нет, если витрина пустая), ссылка на
    # каталог и время. Итог в том же блоке, что и подпись, чтобы при разбиении
    # длинного алерта он остался в последнем сообщении.
    footer_lines = []
    if bars:
        footer_lines.append(_totals_line(bars, market.usd_rub))
    footer_lines += [
        f'→ <a href="{CATALOG_URL}">Весь каталог на goldcenter.am</a>',
        "——",
        f"IVAN · Gold Center · {_day(now)} {now.year}, {now:%H:%M} МСК",
    ]
    footer = "\n".join(footer_lines)
    market_block = "\n".join(_market_lines(market, now))
    if not bars:
        return [f"🥇 <b>Золотых слитков от {_weight(MIN_GRAMS)} в наличии нет</b>\n\n{market_block}\n\n{footer}"]

    # Шапка: сколько слитков, рынок (биржа, GoldCenter, курс) и с какой датой сравниваем цены.
    if baseline is None:
        note = "🗓 Журнал цен начат сегодня: «подешевел», «подорожал» и «новый» появятся со следующего алерта."
    else:
        note = f"🗓 Изменения — по сравнению с {_day(baseline)}."
    header = (
        f"🥇 <b>Золотые слитки от {_weight(MIN_GRAMS)} в наличии · {len(bars)} шт.</b>\n\n"
        f"{market_block}\n{note}"
    )

    # Блоки по весу: заголовок «100 г», под ним слитки этого веса — список уже
    # отсортирован, поэтому groupby собирает каждый вес ровно в один блок.
    blocks = [
        f"<b>{_weight(grams)}</b>\n"
        + "\n".join(_bar_line(bar, marks.get(bar.url), market.usd_rub) for bar in group)
        for grams, group in itertools.groupby(bars, key=lambda bar: bar.grams)
    ]

    # Склеиваем шапку, блоки и подпись в сообщения, не переходя лимит Telegram.
    messages: list[str] = []
    current = header
    for block in [*blocks, footer]:
        candidate = f"{current}\n\n{block}"
        if _visible_len(candidate) > MESSAGE_LIMIT:
            messages.append(current)
            candidate = block
        current = candidate
    messages.append(current)
    return messages


# --- Telegram ---------------------------------------------------------------


def send_message(token: str, chat_id: str, text: str) -> int:
    """Отправляет сообщение через Bot API и возвращает его message_id."""
    body = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        # Без превью: иначе под постом развернётся карточка первой ссылки.
        "link_preview_options": json.dumps({"is_disabled": True}),
    }).encode()
    request = urllib.request.Request(f"{TELEGRAM_API}/bot{token}/sendMessage", data=body)
    try:
        payload = json.loads(_http(request, idempotent=False))
    except urllib.error.HTTPError as exc:
        # Причину отказа Telegram пишет в description («chat not found» и т.п.).
        try:
            reason = json.loads(exc.read()).get("description")
        except (ValueError, OSError):
            reason = exc.reason
        raise RuntimeError(f"Telegram sendMessage: HTTP {exc.code}: {reason}") from None
    return int(payload["result"]["message_id"])


# --- Точка входа ------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Алерт о золотых слитках goldcenter.am в Telegram.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="только напечатать сообщение: ничего не отправлять и не писать в журнал")
    mode.add_argument("--journal", type=int, nargs="?", const=14, metavar="DATES",
                      help="напечатать журнал цен за последние DATES дат (по умолчанию 14) и выйти")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    # Просмотр журнала — без похода на сайт и в Telegram.
    if args.journal is not None:
        print_journal(open_journal(journal_path(), read_only=True), args.journal)
        return 0

    # Куда слать — проверяем до похода на сайт; для --dry-run не нужно.
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("GOLD_CHANNEL_ID", "").strip()
    if not args.dry_run and not (token and chat_id):
        _log.error("не заданы TELEGRAM_BOT_TOKEN и/или GOLD_CHANNEL_ID (корневой .env)")
        return 2

    conn: sqlite3.Connection | None = None
    try:
        # 1) Витрина → золотые слитки от MIN_GRAMS в наличии в нужном порядке.
        products = catalog_products(fetch_catalog_page())
        bars = gold_bars_in_stock(products)
        _log.info("товаров на витрине: %d, золотых слитков от %g г в наличии: %d",
                  len(products), MIN_GRAMS, len(bars))

        # 2) Рынок для шапки: биржа на этот момент, курс ЦБ на сегодня, цена GoldCenter 999.9.
        now = datetime.now(DISPLAY_TZ)
        market = fetch_market(now.date())
        _log.info(
            "спот XAU/USD: %s $/oz, курс ЦБ: %s ₽/$, GoldCenter 999.9: %s",
            f"{market.spot.usd_per_oz:.2f}" if market.spot else "нет",
            f"{market.usd_rub:.4f}" if market.usd_rub else "нет",
            f"{market.local.buy}/{market.local.sell} $/г" if market.local else "нет",
        )

        # 3) Журнал: пометки считаем относительно прошлой даты; в --dry-run файл только читаем.
        conn = open_journal(journal_path(), read_only=args.dry_run)
        baseline, previous = previous_snapshot(conn, now.date())
        marks = price_marks(bars, previous) if baseline else {}
        messages = build_messages(bars, now, baseline=baseline, marks=marks, market=market)

        # 4) Dry-run — печатаем как есть и выходим.
        if args.dry_run:
            for number, text in enumerate(messages, start=1):
                print(f"--- сообщение {number}/{len(messages)}, {_visible_len(text)} симв. ---\n{text}")
            return 0

        # 5) Сначала журнал (что было на витрине — факт, даже если Telegram
        #    сейчас недоступен), затем отправка частей по порядку.
        save_snapshot(conn, now.date(), bars)
        _log.info("журнал %s: записано слитков за %s — %d", journal_path(), now.date(), len(bars))
        for number, text in enumerate(messages, start=1):
            if number > 1:
                time.sleep(1.5)  # пауза между частями, чтобы не упереться в лимиты Telegram
            message_id = send_message(token, chat_id, text)
            _log.info("часть %d/%d отправлена, message_id=%s", number, len(messages), message_id)
    except Exception:
        # Любой сбой — в журнал systemd с трейсбеком и ненулевой код выхода (таймер покажет failed).
        _log.exception("алерт не отправлен")
        return 1
    finally:
        if conn is not None:
            conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
