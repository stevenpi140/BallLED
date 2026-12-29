"""室內溫濕度：看板上的 SHTC3 每 30 秒量一次，抓畫面時用請求標頭帶過來，時鐘頁顯示出來。

感測器在面板背後，面板和電源會發熱，讀到的溫度會偏高。config.yaml 的 climate.offset 填「真實溫度 - 讀到的溫度」
（通常是負的）；溫度修正後，相對濕度也要跟著換算（同樣的水氣，溫度低相對濕度就高）。
"""

from __future__ import annotations

import math
import time

STALE = 300  # 超過 5 分鐘沒有新讀數就不顯示


def _saturation(t: float) -> float:
    """飽和水氣壓（Magnus 公式），只用來算比例。"""
    return math.exp(17.62 * t / (243.12 + t))


def correct(temp: float, hum: float, offset: float) -> tuple[float, float]:
    t = temp + offset
    return t, max(0.0, min(100.0, hum * _saturation(temp) / _saturation(t)))


class Climate:
    def __init__(self, cfg):
        self.cfg = cfg
        self.raw: tuple[float, float] | None = None
        self.at = 0.0
        self.ha: tuple[float, float | None] | None = None  # Home Assistant 的溫度、濕度
        self.ha_at = 0.0
        self.ha_error = ""

    @property
    def conf(self) -> dict:
        return self.cfg.raw.get("climate") or {}

    def update(self, temp: str | None, hum: str | None):
        """看板送來的讀數（字串）；沒有感測器的板子不會帶，亂碼或不合理的值忽略。"""
        try:
            t, h = float(temp), float(hum)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return
        if -20 <= t <= 85 and 0 <= h <= 100:
            self.raw, self.at = (t, h), time.time()

    def update_ha(self, temp: float | None, hum: float | None):
        if temp is not None:
            self.ha, self.ha_at = (temp, hum), time.time()

    def _ha(self) -> tuple[float, float | None] | None:
        return self.ha if self.ha and time.time() - self.ha_at < STALE else None

    def _raw(self) -> tuple[float, float] | None:
        return self.raw if self.raw and time.time() - self.at < STALE else None

    @property
    def offset(self) -> float:
        """看板感測器的校正值。有 Home Assistant 的讀數時直接拿它當標準答案，看板斷線自己顯示時也會準。"""
        ha, raw = self._ha(), self._raw()
        return round(ha[0] - raw[0], 2) if ha and raw else float(self.conf.get("offset") or 0)

    def reading(self) -> tuple[float, float | None] | None:
        """優先用 Home Assistant；讀不到才用看板上的感測器（校正後）。"""
        ha, raw = self._ha(), self._raw()
        if ha:
            return ha
        return correct(*raw, self.offset) if raw else None

    def text(self) -> str:
        r = self.reading() if self.conf.get("enabled", True) else None
        return "" if r is None else f"{r[0]:.1f}°" + (f" {r[1]:.0f}%" if r[1] is not None else "")

    def status(self) -> dict | None:
        r = self.reading()
        if r is None:
            return None
        raw = self._raw()
        return {"temp": round(r[0], 1), "humidity": None if r[1] is None else round(r[1]),
                "source": "ha" if self._ha() else "board", "ha_error": self.ha_error,
                "raw_temp": round(raw[0], 1) if raw else None, "raw_humidity": round(raw[1]) if raw else None,
                "offset": self.offset}
