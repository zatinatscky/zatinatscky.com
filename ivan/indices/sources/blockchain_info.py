"""
blockchain.info — дневная эмиссия Bitcoin (число монет в обращении).

    GET https://api.blockchain.info/charts/total-bitcoins?timespan=2years&format=json

Бесплатно, без ключа, около 50 КБ.

Любой ответ API прореживает примерно до 1500 точек. На окне в два года это
несколько точек в сутки, а на окне длиннее часть дней выпадает и последний день
ряда отстаёт от реального на несколько суток. Двух лет хватает расчёту SSR: ему
нужен год плюс месяц запаса (sources/computed.py).

Нужно для расчёта капитализации BTC: капитализация = цена × эмиссия. Цена берётся
из дневных свечей Binance (sources/binance.py).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from .http import TOOL_UA, get_json

_log = logging.getLogger(__name__)

TOTAL_BITCOINS_URL = "https://api.blockchain.info/charts/total-bitcoins"


def circulating_supply(timespan: str = "2years") -> dict[str, float]:
    """Число BTC в обращении по дням как {день UTC: supply}."""
    payload = get_json(
        TOTAL_BITCOINS_URL,
        params={"timespan": timespan, "format": "json"},
        headers={"User-Agent": TOOL_UA},
    )
    values = (payload or {}).get("values") or []
    if not values:
        raise RuntimeError("blockchain.info: пустой ряд total-bitcoins")

    by_day: dict[str, float] = {}
    for point in values:
        ts, supply = point.get("x"), point.get("y")
        if ts is None or not supply:
            continue
        day = datetime.fromtimestamp(int(ts), tz=timezone.utc).date().isoformat()
        by_day[day] = float(supply)

    if not by_day:
        raise RuntimeError("blockchain.info: не удалось разобрать ни одной точки")

    days = sorted(by_day)
    _log.info("blockchain.info эмиссия BTC: %s дней, %s … %s", len(days), days[0], days[-1])
    return by_day
