"""Historical kline cache for research and the autopilot.

Candles are stored per symbol and timeframe as ``.npz`` files under
``<data_dir>/history``. A refresh downloads only the candles that closed
since the last update (one request in normal operation) and falls back to a
full download when the cache is missing, too short, or has a gap. Only
CLOSED candles are ever stored.

Research always uses Binance production public market data (by default the
market-data-only mirror data-api.binance.vision), even under the testnet
profile: testnet price history is not representative of the real market.
"""
from __future__ import annotations

import time
from pathlib import Path

import numpy as np

from ..market.data import TF_SECONDS, Candles

# Bars of history per timeframe (about 1y, 2y, 3y and 5.5y).
HISTORY_BARS = {"15m": 35040, "1h": 17520, "4h": 6570, "1d": 2000}


def save(c: Candles, path: Path) -> None:
    tmp = path.with_name(path.stem + ".tmp.npz")
    np.savez(tmp, ot=c.open_time, o=c.open, h=c.high, l=c.low, c=c.close, v=c.volume, q=c.quote_volume,
             ct=c.close_time)
    tmp.replace(path)


def load(symbol: str, tf: str, path: Path) -> Candles | None:
    if not path.exists():
        return None
    try:
        with np.load(path) as z:
            return Candles(symbol, tf, z["ot"], z["o"], z["h"], z["l"], z["c"], z["v"], z["q"], z["ct"],
                           path.stat().st_mtime)
    except Exception:  # noqa: BLE001 - a corrupt cache file is simply rebuilt
        return None


def _concat(a: Candles, b: Candles) -> Candles:
    f = lambda x, y: np.concatenate([x, y])  # noqa: E731
    return Candles(a.symbol, a.timeframe, f(a.open_time, b.open_time), f(a.open, b.open), f(a.high, b.high),
                   f(a.low, b.low), f(a.close, b.close), f(a.volume, b.volume), f(a.quote_volume, b.quote_volume),
                   f(a.close_time, b.close_time), b.fetched_at)


def _tail(c: Candles, n: int) -> Candles:
    if len(c) <= n:
        return c
    s = slice(len(c) - n, None)
    return Candles(c.symbol, c.timeframe, c.open_time[s], c.open[s], c.high[s], c.low[s], c.close[s],
                   c.volume[s], c.quote_volume[s], c.close_time[s], c.fetched_at)


class HistoryCache:
    """``adapter`` is a SpotAdapter (or anything with the same ``klines``)."""

    def __init__(self, directory: Path, adapter):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.adapter = adapter

    def path(self, symbol: str, tf: str) -> Path:
        return self.dir / f"{symbol}_{tf}.npz"

    def get(self, symbol: str, tf: str) -> Candles | None:
        return load(symbol, tf, self.path(symbol, tf))

    async def update(self, symbol: str, tf: str, bars: int | None = None) -> Candles:
        """Bring the cache up to date and return it (closed candles only)."""
        bars = bars or HISTORY_BARS[tf]
        tf_ms = TF_SECONDS[tf] * 1000
        now_ms = int(time.time() * 1000)
        c = self.get(symbol, tf)
        if c is not None and len(c):
            next_close = int(c.close_time[-1]) + tf_ms
            if now_ms <= next_close:                         # no newer candle has closed yet
                return c
            missing = (now_ms - int(c.close_time[-1])) // tf_ms + 2
            if len(c) >= min(bars, 1000) and missing <= 1000:
                raw = await self.adapter.klines(symbol, tf, limit=int(missing))
                new = Candles.from_raw(symbol, tf, raw, now_ms)
                keep = new.open_time > c.open_time[-1]
                if not keep.any():
                    return c
                new = Candles(symbol, tf, new.open_time[keep], new.open[keep], new.high[keep], new.low[keep],
                              new.close[keep], new.volume[keep], new.quote_volume[keep], new.close_time[keep],
                              new.fetched_at)
                if int(new.open_time[0]) == int(c.open_time[-1]) + tf_ms:   # contiguous: append
                    merged = _tail(_concat(c, new), bars)
                    save(merged, self.path(symbol, tf))
                    return merged
        full = await self._download(symbol, tf, bars)
        if len(full):
            save(full, self.path(symbol, tf))
        return full

    async def _download(self, symbol: str, tf: str, bars: int) -> Candles:
        """Page backwards through klines (1000 per request)."""
        raw: list = []
        end = None
        while len(raw) < bars:
            lim = min(1000, bars - len(raw))
            chunk = await self.adapter.klines(symbol, tf, limit=lim, end_time=end)
            if not chunk:
                break
            raw = chunk + raw
            end = int(chunk[0][0]) - 1
            if len(chunk) < lim:
                break
        return Candles.from_raw(symbol, tf, raw, int(time.time() * 1000))
