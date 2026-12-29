"""板上動畫、室內溫濕度：事件偵測、動畫內容、給看板的標頭。樣本都是手寫的最小資料，不是真實比賽。"""

import copy
import os
import time
import zlib
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("SCOREBOARD_CONFIG", "does-not-exist.yaml")
os.environ["SCOREBOARD_MDNS"] = "0"

from scoreboard import playlist, settings  # noqa: E402
from scoreboard.aggregator import Aggregator  # noqa: E402
from scoreboard.climate import Climate, correct  # noqa: E402
from scoreboard.clips import Clips  # noqa: E402
from scoreboard.config import Config  # noqa: E402
from scoreboard.demo import demo_games  # noqa: E402
from scoreboard.events import late_lead, new_homers, walkoff  # noqa: E402
from scoreboard.leagues import mlb  # noqa: E402
from scoreboard.models import Game, TeamLine  # noqa: E402
from scoreboard.render import Renderer  # noqa: E402

CFG = Config.load(None)
R = Renderer(128, 64)


def _g(league, state, a, h, **kw):
    return Game(league, "1", datetime.now(CFG.tz), state, TeamLine("LAD", "道奇", "道奇", (30, 127, 214), a),
                TeamLine("TOR", "藍鳥", "藍鳥", (59, 125, 216), h), **kw)


# ---------- 事件 ----------


def test_new_homers_only_after_first_sight():
    old, new = _g("MLB", "live", 0, 0), _g("MLB", "live", 1, 0)
    new.extra["homers"] = [("a", "away", "Ohtani")]
    assert new_homers(old, new) == []  # 上一次沒有逐球紀錄：分不出是不是新的，不播
    old.extra["homers"] = []
    assert new_homers(old, new) == [("away", "Ohtani")]
    assert new_homers(new, copy.deepcopy(new)) == []


def test_baseball_walkoff():
    tied = _g("MLB", "live", 3, 3, inning=9, top=False)
    assert walkoff(tied, _g("MLB", "final", 3, 4, inning=9)) == "home"
    assert walkoff(_g("MLB", "live", 3, 4, inning=9, top=True), _g("MLB", "final", 3, 4, inning=9)) is None  # 守住而已
    assert walkoff(_g("MLB", "live", 5, 3, inning=9, top=False), _g("MLB", "final", 5, 3, inning=9)) is None


def test_buzzer_beater():
    behind = _g("NBA", "live", 100, 99, period=4, clock="2.1")
    ahead = _g("NBA", "live", 100, 101, period=4, clock="0.4")
    final = _g("NBA", "final", 100, 101, period=4)
    assert walkoff(behind, final) == "home"  # 直接從落後變終場
    assert late_lead(behind, ahead) == "home"
    assert walkoff(ahead, final, "home") == "home"  # 先看到超前，再看到終場
    assert walkoff(ahead, final) is None
    assert late_lead(_g("NBA", "live", 100, 99, period=4, clock="0:45"), _g("NBA", "live", 100, 101, period=4, clock="0:40")) is None


def test_aggregator_notifies_clip():
    agg, got = Aggregator(CFG), []
    agg.on_clip = lambda kind, g, team, who: got.append((kind, team.name, who))
    a, b = _g("MLB", "live", 0, 0, inning=3, top=True), _g("MLB", "live", 2, 0, inning=3, top=True)
    a.extra["homers"], b.extra["homers"] = [], [("k", "away", "Ohtani")]
    agg._track([a], [b])
    agg._track([b], [copy.deepcopy(b)])
    assert got == [("homerun", "道奇", "Ohtani")]


def test_mlb_parses_home_runs():
    play = {"result": {"event": "Home Run", "awayScore": 2, "homeScore": 0}, "about": {"halfInning": "top", "inning": 3},
            "matchup": {"batter": {"fullName": "Shohei Ohtani"}}}
    single = {**play, "result": {"event": "Single", "awayScore": 3, "homeScore": 0}}
    data = {"dates": [{"games": [{
        "gamePk": 9, "gameDate": "2026-08-15T00:08:00Z", "gameType": "R",
        "status": {"abstractGameState": "Live", "codedGameState": "I", "detailedState": "In Progress"},
        "teams": {"away": {"team": {"id": 119}, "score": 3}, "home": {"team": {"id": 141}, "score": 0}},
        "linescore": {}, "scoringPlays": [play, single]}]}]}
    assert mlb.parse(data, CFG, date(2026, 8, 15), True)[0].extra["homers"] == [("3-top-2-0", "away", "Ohtani")]
    assert "homers" not in mlb.parse(data, CFG, date(2026, 8, 15))[0].extra


# ---------- 動畫 ----------


@pytest.mark.parametrize("kind", ["homerun", "walkoff"])
def test_clip_payload(kind):
    c = Clips(CFG, R)
    g = _g("MLB", "live", 3, 2)
    cid = c.push(kind, g, g.away, "Ohtani", test=True)
    assert c.headers() == {"X-Clip-Id": cid}
    body, h = c.payload(cid)
    raw = zlib.decompress(body)
    assert len(raw) == int(h["X-Clip-Frames"]) * 128 * 64 * 3
    assert len(body) < 512 * 1024 and int(h["X-Clip-Frames"]) <= 200  # 韌體的上限
    assert c.headers() == {}  # 下載過就不再通知


def test_clips_mode():
    g = _g("MLB", "live", 3, 2)
    assert Clips(Config({**CFG.raw, "favorites": ["MLB:LAD"]}), R).push("homerun", g, g.away)
    assert not Clips(Config({**CFG.raw, "favorites": ["MLB:LAD"]}), R).push("homerun", g, g.home)  # 對手打的不播
    assert Clips(Config({**CFG.raw, "animation": {"clips": "all"}}), R).push("homerun", g, g.home)
    assert not Clips(Config({**CFG.raw, "favorites": ["MLB:LAD"], "animation": {"clips": False}}), R).push("homerun", g, g.away)


def test_roll_cells_cover_exactly_what_changes():
    """得分後，兩張圖不一樣的地方（比分那一塊）都要在滾動的格子裡面，不然會看到數字瞬間跳掉。"""
    now = datetime.now(CFG.tz)
    for g in (x for x in demo_games(CFG) if x.state == "live" and x.race is None):
        g.periods, new = [], copy.deepcopy(g)
        new.home.score += 9
        a, b = R.game(g, now), R.game(new, now)
        cells = R.score_rolls(g)
        inside = [any(x <= px < x + w and y <= py < y + h for x, y, w, h in cells)
                  for py in range(13, 50) for px in range(86) if a.getpixel((px, py)) != b.getpixel((px, py))]
        assert inside and all(inside)


def test_clock_roll_cells():
    a, b = (R.idle(datetime(2026, 12, 25, h, m, 30, tzinfo=CFG.tz)) for h, m in ((9, 59), (10, 0)))
    cells = R.clock_rolls()
    diff = [(x, y) for y in range(30) for x in range(90) if (a.getpixel((x, y)) == (0, 0, 0)) != (b.getpixel((x, y)) == (0, 0, 0))]
    assert diff and all(any(x <= px < x + w and y <= py < y + h for x, y, w, h in cells) for px, py in diff)


# ---------- 溫濕度 ----------


def test_climate_correction_and_expiry():
    t, h = correct(30.0, 40.0, -5.0)
    assert t == 25.0 and 52 < h < 55  # 溫度低 5 度，同樣的水氣相對濕度變高
    c = Climate(Config({**CFG.raw, "climate": {"enabled": True, "offset": -5}}))
    c.update("abc", None)
    c.update("999", "40")
    assert c.text() == ""
    c.update("30.0", "40.0")
    assert c.text().startswith("25.0°")
    c.at = time.time() - 600
    assert c.text() == "" and c.status() is None


def test_settings_validate_animation_and_climate():
    ok = settings.validate({"animation": {"transition": False, "clips": "all"}, "climate": {"offset": "-3.5"}})
    assert ok == {"animation": {"transition": False, "clips": "all"}, "climate": {"offset": -3.5}}
    for bad in ({"animation": {"clips": "maybe"}}, {"climate": {"offset": 50}}):
        with pytest.raises(ValueError):
            settings.validate(bad)


# ---------- 給看板的回應 ----------


def test_frame_formats_and_headers(monkeypatch):
    from scoreboard import server

    game = next(g for g in demo_games(server.cfg) if g.league == "MLB")
    monkeypatch.setattr(server.agg, "start", lambda: None)
    monkeypatch.setattr(server.agg, "games", lambda: [game])
    monkeypatch.setitem(server.cfg.raw, "clock_break", {"enabled": False})
    server._cache["key"] = None
    with TestClient(server.app) as c:
        old = c.get("/frame?after=")
        assert len(old.content) == 128 * 64 * 2
        new = c.get("/frame?after=&fmt=888", headers={"X-Board-Temp": "28.5", "X-Board-Humidity": "50", "X-Board-Heap": "90000"})
        assert len(new.content) == 128 * 64 * 3
        assert new.headers["X-Anim"] == "left" and new.headers["X-Roll"].count(";") == 3
        assert abs(int(new.headers["X-Time"]) / 1000 - time.time()) < 5 and new.headers["X-Tz"] == "28800"
        st = c.get("/api/status").json()
        assert st["climate"]["raw_temp"] == 28.5 and st["board"]["heap"] == 90000
        cid = c.post("/api/clip/test?kind=walkoff").json()["id"]
        assert "X-Clip-Id" not in c.get("/frame?after=").headers  # 舊韌體不會播，不用通知
        assert c.get("/frame?after=&fmt=888").headers["X-Clip-Id"] == cid
        assert c.get(f"/clip.bin?id={cid}").headers["X-Clip-Step-Ms"] == "40"
        assert c.get("/clip.bin?id=nope").status_code == 404
        assert c.post("/api/clip/test?kind=nope").status_code == 400
    server.climate.raw = None
    server._cache["key"] = None


def test_clock_page_stays_small():
    p = playlist.clock_page(R, [], datetime.now(CFG.tz))
    from scoreboard import server

    assert len(server._body(p, datetime.now(CFG.tz), True)) == 128 * 64 * 2
