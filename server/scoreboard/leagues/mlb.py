"""MLB：官方 Stats API（statsapi.mlb.com，免金鑰）。"""

from __future__ import annotations

from datetime import date

import httpx

from ..config import Config
from ..models import Game, TeamLine
from ..teams import mlb_team
from .base import last_name, parse_iso, to_int, us_dates_for

URL = "https://statsapi.mlb.com/api/v1/schedule"

SERIES = {"F": "外卡", "D": "分區", "L": "聯盟冠軍", "W": "世界大賽", "S": "春訓", "E": "表演賽", "A": "明星賽"}


class MLB:
    key = "mlb"
    name = "MLB"

    async def fetch(self, client: httpx.AsyncClient, cfg: Config, day: date) -> list[Game]:
        us = us_dates_for(day)
        # 得分紀錄（看得出全壘打）會讓資料多一倍，有比賽進行中才要
        plays = getattr(self, "_live", False)
        r = await client.get(
            URL,
            params={
                "sportId": 1,
                "startDate": us[0].isoformat(),
                "endDate": us[-1].isoformat(),
                "hydrate": "linescore,probablePitcher,venue,decisions,seriesStatus" + (",scoringplays" if plays else ""),
            },
        )
        r.raise_for_status()
        games = parse(r.json(), cfg, day, plays)
        self._live = any(g.state == "live" for g in games)
        return games


def _homers(g: dict) -> list[tuple]:
    """全壘打清單 [(編號, "away" / "home", 打者)]。"""
    out = []
    for p in g.get("scoringPlays") or []:
        if (p.get("result") or {}).get("event") != "Home Run":
            continue
        about = p.get("about") or {}
        who = last_name(((p.get("matchup") or {}).get("batter") or {}).get("fullName", ""))
        res = p["result"]
        key = f"{about.get('inning')}-{about.get('halfInning')}-{res.get('awayScore')}-{res.get('homeScore')}"
        out.append((key, "away" if about.get("halfInning") == "top" else "home", who))
    return out


def _series(g: dict, gt: str) -> tuple[int, int] | None:
    """季後賽的 leagueRecord 就是這個系列戰的戰績（比賽結束後已含這一場）。"""
    if gt not in "FDLW":
        return None
    recs = [(g["teams"][k].get("leagueRecord") or {}).get("wins") for k in ("away", "home")]
    return (int(recs[0]), int(recs[1])) if None not in recs else None


def _innings(ls: dict) -> list[tuple[int | None, int | None]]:
    return [(to_int((i.get("away") or {}).get("runs")), to_int((i.get("home") or {}).get("runs")))
            for i in ls.get("innings") or []]


def _side(t: dict) -> TeamLine:
    team = t.get("team", {})
    code, zh, color = mlb_team(team.get("id", 0), team.get("name", ""))
    pp = t.get("probablePitcher") or {}
    return TeamLine(
        code=code,
        name=zh,
        full=team.get("name", ""),
        color=color,
        score=to_int(t.get("score")),
        pitcher=pp.get("lastName") or pp.get("fullName"),
    )


def parse(data: dict, cfg: Config, day: date, plays: bool = False) -> list[Game]:
    tz = cfg.tz
    games: list[Game] = []
    for d in data.get("dates", []):
        for g in d.get("games", []):
            start = parse_iso(g["gameDate"], tz)
            if start.date() != day:
                continue
            st = g.get("status", {})
            abstract = st.get("abstractGameState", "")
            coded = st.get("codedGameState", "")
            detailed = st.get("detailedState", "")
            if coded in ("D", "C") or "Postponed" in detailed or "Cancelled" in detailed:
                state = "postponed"
            elif abstract == "Final":
                state = "final"
            elif abstract == "Live":
                state = "live"
            else:
                state = "pre"
            ls = g.get("linescore") or {}
            offense = ls.get("offense") or {}
            label = ""
            gt = g.get("gameType", "R")
            if gt in SERIES:
                label = SERIES[gt]
                if g.get("seriesGameNumber") and gt in "FDLW":
                    label += f"G{g['seriesGameNumber']}"
            inning = to_int(ls.get("currentInning"))
            inning_state = ls.get("inningState", "")
            top = ls.get("isTopInning")
            # 局間攻守交換時，直接顯示即將開始的半局
            between = state == "live" and inning_state in ("Middle", "End")
            if state == "live" and inning_state == "Middle":
                top = False
            elif state == "live" and inning_state == "End" and inning:
                inning, top = inning + 1, True
            defense = ls.get("defense") or {}
            dec = g.get("decisions") or {}
            away, home = _side(g["teams"]["away"]), _side(g["teams"]["home"])
            if state in ("live", "final"):
                for line, key in ((away, "away"), (home, "home")):
                    t = (ls.get("teams") or {}).get(key) or {}
                    line.hits, line.errors = to_int(t.get("hits")), to_int(t.get("errors"))
            games.append(
                Game(
                    league="MLB",
                    id=str(g.get("gamePk")),
                    start=start,
                    state=state,  # type: ignore[arg-type]
                    away=away,
                    home=home,
                    venue=(g.get("venue") or {}).get("name", ""),
                    label=label,
                    inning=inning,
                    top=top,
                    outs=0 if between else to_int(ls.get("outs")),
                    balls=None if state != "live" else (0 if between else to_int(ls.get("balls"))),
                    strikes=None if state != "live" else (0 if between else to_int(ls.get("strikes"))),
                    batter="" if state != "live" or between else last_name((offense.get("batter") or {}).get("fullName", "")),
                    pitcher_now="" if state != "live" or between else last_name((defense.get("pitcher") or {}).get("fullName", "")),
                    win_pitcher=last_name((dec.get("winner") or {}).get("fullName", "")) if state == "final" else "",
                    lose_pitcher=last_name((dec.get("loser") or {}).get("fullName", "")) if state == "final" else "",
                    innings=_innings(ls) if state in ("live", "final") else [],
                    series=_series(g, gt) if gt in SERIES else None,
                    series_over=bool((g.get("seriesStatus") or {}).get("isOver")),
                    bases=(bool(offense.get("first")), bool(offense.get("second")), bool(offense.get("third")))
                    if state == "live"
                    else None,
                    detail="延賽" if state == "postponed" else detailed,
                    extra={"homers": _homers(g)} if plays and state in ("live", "final") else {},
                )
            )
    return games
