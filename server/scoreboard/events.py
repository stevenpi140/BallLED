"""比分變化偵測：哪些變化值得在畫面上標出來、讓輪播插隊跳過去。

- 棒球：每次得分
- 籃球：領先易主，或第四節（含延長賽）最後 2 分鐘內的得分（不然每 20 秒就插隊一次）
- F1：領先車手換人
"""

from __future__ import annotations

import re

from .models import Game

HIGHLIGHT_SECONDS = 15  # 得分那隊的比分標黃多久
INTERRUPT_WINDOW = 30  # 得分後多久內，看板換頁時會插隊跳過去
INTERRUPT_COOLDOWN = 60  # 同一場最短多久插隊一次


def _clock_seconds(clock: str) -> float | None:
    """「1:23」「05:21」「45.2」→ 秒數。"""
    m = re.fullmatch(r"\s*(?:(\d+):)?(\d+(?:\.\d+)?)\s*", clock or "")
    if not m:
        return None
    return int(m.group(1) or 0) * 60 + float(m.group(2))


def _sign(x: int) -> int:
    return (x > 0) - (x < 0)


def scoring_event(prev: Game | None, new: Game) -> str | None:
    """回傳 "away" / "home"（哪一隊得分值得標出來），F1 領先換人回傳 "lead"；不值得插隊回傳 None。"""
    if prev is None or new.state != "live":
        return None
    if new.race is not None:
        a = prev.race.drivers[0].code if prev.race and prev.race.drivers else None
        b = new.race.drivers[0].code if new.race.drivers else None
        return "lead" if a and b and a != b else None
    pa, ph, na, nh = prev.away.score, prev.home.score, new.away.score, new.home.score
    if None in (pa, ph, na, nh) or (na, nh) == (pa, ph):
        return None
    side = "away" if na - pa >= nh - ph else "home"
    if new.is_baseball:
        return side
    lead_change = _sign(pa - ph) * _sign(na - nh) < 0
    left = _clock_seconds(new.clock)
    crunch = (new.period or 0) >= 4 and left is not None and left <= 120
    return side if lead_change or crunch else None
