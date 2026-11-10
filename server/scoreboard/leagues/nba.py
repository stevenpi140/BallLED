"""NBA：ESPN 公開 scoreboard JSON（免金鑰，非官方文件化）。"""

from __future__ import annotations

from datetime import date

import httpx

from ..config import Config
from ..models import Game, TeamLine
from ..teams import nba_team
from .base import last_name, parse_iso, to_int, us_dates_for

URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"


class NBA:
    key = "nba"
    name = "NBA"

    async def fetch(self, client: httpx.AsyncClient, cfg: Config, day: date) -> list[Game]:
        events: list[dict] = []
        for d in us_dates_for(day):
            r = await client.get(URL, params={"dates": d.strftime("%Y%m%d")})
            r.raise_for_status()
            events += r.json().get("events", [])
        return parse({"events": events}, cfg, day)


def _side(c: dict) -> TeamLine:
    t = c.get("team", {})
    code, zh, color = nba_team(t.get("abbreviation", ""), t.get("shortDisplayName", ""))
    return TeamLine(code=code, name=zh, full=t.get("displayName", ""), color=color, score=to_int(c.get("score")))


def _periods(away: dict, home: dict) -> list[tuple[int, int]]:
    """各節比分：competitors[].linescores[].value"""
    a = [to_int(x.get("value")) or 0 for x in away.get("linescores") or []]
    h = [to_int(x.get("value")) or 0 for x in home.get("linescores") or []]
    return list(zip(a, h))


def _series(comp: dict, away: dict, home: dict) -> tuple[tuple[int, int] | None, bool]:
    """季後賽系列戰勝場（客, 主）與是否已分出勝負。例行賽也有 type=season 的對戰紀錄，不算。"""
    s = comp.get("series") or {}
    if s.get("type") != "playoff":
        return None, False
    wins = {str(c.get("id")): to_int(c.get("wins")) for c in s.get("competitors") or []}
    a, h = wins.get(str(away.get("id"))), wins.get(str(home.get("id")))
    if a is None or h is None:
        return None, False
    return (a, h), bool(s.get("completed"))


def _leader(c: dict) -> tuple[str, int] | None:
    """這隊的得分王（姓氏, 分數）。"""
    for cat in c.get("leaders") or []:
        if cat.get("name") == "points" and cat.get("leaders"):
            top = cat["leaders"][0]
            pts = to_int(top.get("value") if top.get("value") is not None else top.get("displayValue"))
            name = last_name((top.get("athlete") or {}).get("fullName", ""))
            return (name, pts) if name and pts is not None else None
    return None


def _label(headline: str) -> str:
    """「NBA Finals - Game 7」→ 總冠軍賽G7；「West Finals - Game 1」→ 西區決賽G1；其他季後賽 → 季後賽G3。"""
    if "Game" in headline:
        h = headline.split(" - ")[0]
        name = ("總冠軍賽" if h.startswith("NBA Finals") else "西區決賽" if h.startswith("West Finals")
                else "東區決賽" if h.startswith("East Finals") else "季後賽")
        num = headline.split("Game")[-1].strip().split(" ")[0]
        return name + (f"G{num}" if num.isdigit() else "")
    return "季中賽" if "Cup" in headline else ""


def parse(data: dict, cfg: Config, day: date) -> list[Game]:
    tz = cfg.tz
    games: list[Game] = []
    seen: set[str] = set()
    for ev in data.get("events", []):
        if ev.get("id") in seen:
            continue
        seen.add(ev.get("id"))
        start = parse_iso(ev["date"], tz)
        if start.date() != day:
            continue
        comp = ev["competitions"][0]
        st = comp.get("status") or ev.get("status") or {}
        stype = st.get("type", {})
        state_raw = stype.get("state", "pre")
        name = stype.get("name", "")
        if name in ("STATUS_POSTPONED", "STATUS_CANCELED"):
            state = "postponed"
        else:
            state = {"pre": "pre", "in": "live", "post": "final"}.get(state_raw, "pre")
        sides = {c.get("homeAway"): c for c in comp.get("competitors", [])}
        if "home" not in sides or "away" not in sides:
            continue
        clock = st.get("displayClock", "")
        if name == "STATUS_HALFTIME":
            clock = "中場"
        elif name == "STATUS_END_PERIOD":
            clock = "節末"
        notes = comp.get("notes") or []
        label = _label(notes[0].get("headline") or "") if notes else ""
        series, series_over = _series(comp, sides["away"], sides["home"])
        leaders = [_leader(sides["away"]), _leader(sides["home"])]
        away, home = _side(sides["away"]), _side(sides["home"])
        if state == "pre":
            away.score = home.score = None
        games.append(
            Game(
                league="NBA",
                id=str(ev.get("id")),
                start=start,
                state=state,  # type: ignore[arg-type]
                away=away,
                home=home,
                venue=(comp.get("venue") or {}).get("fullName", ""),
                label=label,
                period=to_int(st.get("period")) or None,
                clock=clock,
                periods=_periods(sides["away"], sides["home"]),
                leaders=leaders if state == "final" and None not in leaders else [],  # type: ignore[arg-type]
                series=series,
                series_over=series_over,
                detail=stype.get("shortDetail", ""),
            )
        )
    return games
