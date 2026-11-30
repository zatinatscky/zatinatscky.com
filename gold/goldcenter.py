"""Ежедневный Telegram-алерт о золотых слитках в наличии на goldcenter.am.

Источник — витрина https://goldcenter.am/bullion. Сайт (Next.js) кладёт в
страницу каталог в формате schema.org: блок JSON-LD ``ItemList``, где у каждого
товара есть ссылка, название, категория (Bullions / Coins), металл, вес, цена
в USD и наличие. Разбираем именно его, а не вёрстку карточек: этот блок сделан
для поисковиков и меняется реже. Вес берём только из JSON-LD — адреса товаров
не всегда совпадают с содержимым (по ссылке ``munze-gold-bar-20g-…`` продаётся
Pamp на 100 г).

В алерт попадают золотые слитки в наличии; порядок — вес по убыванию, внутри
одного веса цена за грамм по возрастанию. Монеты и серебро не берём: у монет
своя проба и нумизматическая наценка, у серебра цена за грамм в десятки раз
ниже — в общей сортировке они только мешают.

Скрипт обходится стандартной библиотекой: systemd-таймер запускает его прямо
на хосте (``deploy/gold-alert.timer``), без отдельного образа и БД. Окружение —
из корневого ``.env``: ``TELEGRAM_BOT_TOKEN`` (тот же бот, что у IVAN) и
``GOLD_CHANNEL_ID`` (числовой id приватного канала, ``-100…``).

Запуск:
    python3 gold/goldcenter.py             # собрать и отправить в канал
    python3 gold/goldcenter.py --dry-run   # только напечатать сообщение
"""

from __future__ import annotations

import argparse
import html
import itertools
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterator
from zoneinfo import ZoneInfo

_log = logging.getLogger("gold.goldcenter")

# --- Источник и получатель --------------------------------------------------

CATALOG_URL = "https://goldcenter.am/bullion"
# Стандартный User-Agent urllib («Python-urllib/3.x») сайт отсекает с 403,
# поэтому представляемся явно — как и остальные сборщики проекта.
USER_AGENT = "zatinatscky-gold/1.0 (+https://zatinatscky.com)"
TELEGRAM_API = "https://api.telegram.org"

# --- Оформление сообщения ---------------------------------------------------

# Время в подписи — московское, как и расписание в deploy/gold-alert.timer.
DISPLAY_TZ = ZoneInfo("Europe/Moscow")
# Telegram принимает до 4096 символов видимого текста; держим запас.
MESSAGE_LIMIT = 3800
# Неразрывный пробел: Telegram не перенесёт строку посреди «12 895 $».
NBSP = "\u00a0"
CURRENCY_SIGNS = {"USD": "$", "AMD": "֏", "RUB": "₽", "EUR": "€"}
MONTHS_RU = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)

# Единицы веса schema.org (коды UN/CEFACT) → граммы. Сейчас сайт отдаёт только
# GRM; килограммы и тройские унции — на случай, если появятся крупные слитки.
GRAMS_PER_UNIT = {"GRM": 1.0, "KGM": 1000.0, "APZ": 31.1034768}

# Блоки <script type="application/ld+json"> (с любыми другими атрибутами).
LD_JSON_RE = re.compile(
    r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    flags=re.S | re.I,
)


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


def fetch_catalog_page() -> str:
    """HTML витрины слитков."""
    request = urllib.request.Request(CATALOG_URL, headers={"User-Agent": USER_AGENT})
    return _http(request, idempotent=True).decode("utf-8", errors="replace")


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
    """Золотые слитки в наличии, отсортированные для алерта."""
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


# --- Текст сообщения --------------------------------------------------------


def _number(value: float, decimals: int) -> str:
    """12895 → «12 895», 128.95 → «128,95» (русская запись)."""
    return f"{value:,.{decimals}f}".replace(",", NBSP).replace(".", ",")


def _money(value: float, currency: str, decimals: int = 0) -> str:
    return f"{_number(value, decimals)}{NBSP}{CURRENCY_SIGNS.get(currency, currency)}"


def _weight(grams: float) -> str:
    """100.0 → «100 г», 31.1 → «31,1 г»."""
    return f"{grams:.2f}".rstrip("0").rstrip(".").replace(".", ",") + f"{NBSP}г"


def _bar_line(bar: Bar) -> str:
    """«• Pamp 100 — 12 895 $ · 128,95 $/г», название — ссылка на товар."""
    # Цены на сайте целые; центы показываем, только если они есть.
    decimals = 0 if bar.price == int(bar.price) else 2
    link = f'<a href="{html.escape(bar.url)}">{html.escape(bar.name, quote=False)}</a>'
    return (
        f"• {link} — {_money(bar.price, bar.currency, decimals)}"
        f" · {_money(bar.price_per_gram, bar.currency, 2)}/г"
    )


def _visible_len(text: str) -> int:
    """Длина текста так, как её считает Telegram: без HTML-тегов и сущностей."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))


def build_messages(bars: list[Bar], now: datetime) -> list[str]:
    """Алерт в HTML-разметке Telegram; если не влезает в лимит — несколько сообщений."""
    footer = (
        f'→ <a href="{CATALOG_URL}">Весь каталог на goldcenter.am</a>\n'
        "——\n"
        f"IVAN · Gold Center · {now.day} {MONTHS_RU[now.month - 1]} {now.year}, {now:%H:%M} МСК"
    )
    if not bars:
        return [f"🥇 <b>Золотых слитков в наличии нет</b>\n\n{footer}"]

    # Блоки по весу: заголовок «100 г», под ним слитки этого веса — список уже
    # отсортирован, поэтому groupby собирает каждый вес ровно в один блок.
    blocks = [
        f"<b>{_weight(grams)}</b>\n" + "\n".join(_bar_line(bar) for bar in group)
        for grams, group in itertools.groupby(bars, key=lambda bar: bar.grams)
    ]

    # Склеиваем шапку, блоки и подпись в сообщения, не переходя лимит Telegram.
    messages: list[str] = []
    current = f"🥇 <b>Золотые слитки в наличии · {len(bars)} шт.</b>"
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
    parser.add_argument("--dry-run", action="store_true", help="только напечатать сообщение, ничего не отправлять")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    # Куда слать — проверяем до похода на сайт; для --dry-run не нужно.
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("GOLD_CHANNEL_ID", "").strip()
    if not args.dry_run and not (token and chat_id):
        _log.error("не заданы TELEGRAM_BOT_TOKEN и/или GOLD_CHANNEL_ID (корневой .env)")
        return 2

    try:
        # 1) Витрина → золотые слитки в наличии в нужном порядке → текст алерта.
        products = catalog_products(fetch_catalog_page())
        bars = gold_bars_in_stock(products)
        _log.info("товаров на витрине: %d, золотых слитков в наличии: %d", len(products), len(bars))
        messages = build_messages(bars, datetime.now(DISPLAY_TZ))

        # 2) Dry-run — печатаем как есть, иначе отправляем части по порядку.
        if args.dry_run:
            for number, text in enumerate(messages, start=1):
                print(f"--- сообщение {number}/{len(messages)}, {_visible_len(text)} симв. ---\n{text}")
            return 0
        for number, text in enumerate(messages, start=1):
            if number > 1:
                time.sleep(1.5)  # пауза между частями, чтобы не упереться в лимиты Telegram
            message_id = send_message(token, chat_id, text)
            _log.info("часть %d/%d отправлена, message_id=%s", number, len(messages), message_id)
    except Exception:
        # Любой сбой — в журнал с трейсбеком и ненулевой код выхода (systemd покажет failed).
        _log.exception("алерт не отправлен")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
