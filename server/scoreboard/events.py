"""比分變化偵測：哪些變化值得在畫面上標出來、讓輪播插隊跳過去。

- 棒球：每次得分
- 籃球：領先易主，或第四節（含延長賽）最後 2 分鐘內的得分（不然每 20 秒就插隊一次）
- F1：領先車手換人

另外找出值得播全螢幕動畫的事件：全壘打、絕殺（見 clips.py）。
"""

from __future__ import annotations

import re

from .models import Game

HIGHLIGHT_SECONDS = 15  # 得分那隊的比分標黃多久
INTERRUPT_WINDOW = 30  # 得分後多久內，看板換頁時會插隊跳過去
INTERRUPT_COOLDOWN = 60  # 同一場最短多久插隊一次


def new_homers(prev: Game | None, new: Game) -> list[tuple[str, str]]:
    """這次更新多出來的全壘打 [("away" / "home", 打者)]。來源沒有逐球紀錄、或第一次看到這場比賽時回傳空的。"""
    before = prev.extra.get("homers") if prev is not None and prev.state == "live" else None
    after = new.extra.get("homers")
    if before is None or after is None:
        return []
    return [tuple(h[1:]) for h in after if h not in before]  # type: ignore[misc]


BUZZER_SECONDS = 3  # 籃球：最後幾秒內才超前並贏球，算絕殺


def _diff(g: Game) -> int | None:
    return None if g.away.score is None or g.home.score is None else g.away.score - g.home.score


def late_lead(prev: Game | None, new: Game) -> str | None:
    """籃球：第四節或延長賽最後 3 秒內超前的那一隊。看板每 2 秒更新一次，先記下來，等終場再決定是不是絕殺。"""
    if prev is None or prev.state != "live" or new.is_baseball or new.race is not None:
        return None
    a, b = _diff(prev), _diff(new)
    left = _clock_seconds(new.clock) if new.state == "live" else 0
    if a is None or b is None or b == 0 or (new.period or prev.period or 0) < 4 or left is None or left > BUZZER_SECONDS:
        return None
    side = "away" if b > 0 else "home"
    return side if _sign(a) != _sign(b) else None


def walkoff(prev: Game | None, new: Game, late: str | None = None) -> str | None:
    """剛變成終場，而且是絕殺（再見安打 / 壓哨）贏的那一隊；不是就回傳 None。late 是 late_lead 記下來的那一隊。"""
    if prev is None or prev.state != "live" or new.state != "final" or new.race is not None:
        return None
    a, b = _diff(prev), _diff(new)
    if a is None or not b:
        return None
    if new.is_baseball:  # 九局下（含）以後，主隊從平手或落後變成贏
        return "home" if b < 0 <= a and (prev.inning or 0) >= 9 and prev.top is False else None
    side = "away" if b > 0 else "home"
    return side if late == side or late_lead(prev, new) == side else None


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
