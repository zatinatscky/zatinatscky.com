"""
Coin Metrics Community API — дневные on-chain ряды Bitcoin. Бесплатно, без ключа.

    GET https://community-api.coinmetrics.io/v4/timeseries/asset-metrics
        ?assets=btc&metrics=CapMrktCurUSD,CapMVRVCur&frequency=1d&page_size=10000

История с июля 2010 года (~6000 точек, около 1 МБ), обновляется раз в сутки с
задержкой в один день. CapMrktCurUSD — рыночная капитализация, CapMVRVCur — её
отношение к реализованной капитализации (MVRV). Сам ряд реализованной
капитализации (CapRealUSD) в бесплатном тарифе закрыт, но восстанавливается из
этих двух: realized = market / MVRV.

Из них считаются оба on-chain индекса терминала:
- nupl — Net Unrealized Profit/Loss: (market − realized) / market = 1 − 1 / MVRV;
- mvrv — MVRV Z-Score: (market − realized) / стандартное отклонение market.

Готовые NUPL и MVRV Z-Score с bitcoin-data.com не используются: на бесплатном
тарифе он отдаёт их с задержкой в 7 дней, а в Telegram публикуются только
наблюдения не старше трёх дней (telegram_feed/publish.py).
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from .http import TOOL_UA, get_json

_log = logging.getLogger(__name__)

ASSET_METRICS_URL = "https://community-api.coinmetrics.io/v4/timeseries/asset-metrics"

# Сколько последних лет ряда отдаём в БД: окну терминала (365 дней) хватает с запасом.
HISTORY_YEARS = 4

Point = tuple[str, float]


def _market_cap_and_mvrv() -> list[tuple[str, float, float]]:
    """Полная дневная история BTC как [(YYYY-MM-DD, market_cap_usd, mvrv)] по возрастанию даты."""
    url: str | None = ASSET_METRICS_URL
    params: dict | None = {
        "assets": "btc",
        "metrics": "CapMrktCurUSD,CapMVRVCur",
        "frequency": "1d",
        "page_size": 10000,
    }
    rows: list[tuple[str, float, float]] = []

    # Сейчас вся история помещается в одну страницу, но API режет ответ до
    # page_size строк — поэтому идём по next_page_url, пока он есть.
    while url:
        payload = get_json(url, params=params, headers={"User-Agent": TOOL_UA})
        for item in payload.get("data") or []:
            day = str(item.get("time") or "")[:10]
            try:
                market = float(item["CapMrktCurUSD"])
                mvrv = float(item["CapMVRVCur"])
            except (KeyError, TypeError, ValueError):
                continue
            if day and market > 0 and mvrv > 0:
                rows.append((day, market, mvrv))
        url = payload.get("next_page_url")
        # В next_page_url параметры запроса уже зашиты.
        params = None

    if not rows:
        raise RuntimeError("Coin Metrics: пустой ряд CapMrktCurUSD/CapMVRVCur")

    rows.sort(key=lambda r: r[0])
    _log.info("Coin Metrics BTC: %s дней, %s … %s", len(rows), rows[0][0], rows[-1][0])
    return rows


def _recent(points: list[Point]) -> list[Point]:
    """Хвост ряда глубиной HISTORY_YEARS лет от последней точки."""
    cutoff = (date.fromisoformat(points[-1][0]) - timedelta(days=365 * HISTORY_YEARS)).isoformat()
    return [p for p in points if p[0] >= cutoff]


def nupl() -> list[Point]:
    """NUPL = (market − realized) / market; при realized = market / MVRV это 1 − 1 / MVRV."""
    points = [(day, 1.0 - 1.0 / mvrv) for day, _, mvrv in _market_cap_and_mvrv()]
    return _recent(points)


def mvrv_zscore() -> list[Point]:
    """
    MVRV Z-Score = (market − realized) / std(market).

    Стандартное отклонение берётся по всей истории до текущего дня включительно
    (расширяющееся окно), поэтому значение за прошлую дату не меняется с приходом
    новых наблюдений. Отсюда и полная история с 2010 года, хотя в БД уходит
    только хвост.
    """
    points: list[Point] = []
    # Алгоритм Уэлфорда: среднее и сумма квадратов отклонений обновляются за один
    # проход, без вычитания огромных близких сумм (капитализация доходит до 10^12).
    mean = 0.0
    m2 = 0.0
    for n, (day, market, mvrv) in enumerate(_market_cap_and_mvrv(), start=1):
        delta = market - mean
        mean += delta / n
        m2 += delta * (market - mean)
        if n < 2 or m2 <= 0:
            continue
        std = (m2 / (n - 1)) ** 0.5
        realized = market / mvrv
        points.append((day, (market - realized) / std))
    return _recent(points)
