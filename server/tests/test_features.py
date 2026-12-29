"""系列戰比數、終場摘要頁、主隊贏球慶祝、亮度 / 勿擾、遙控頁設定。樣本都是手寫的最小資料，不是真實比賽。"""

import os
from datetime import date, datetime, timedelta

from fastapi.testclient import TestClient

os.environ.setdefault("SCOREBOARD_CONFIG", "does-not-exist.yaml")
os.environ["SCOREBOARD_MDNS"] = "0"

from scoreboard import playlist, settings  # noqa: E402
from scoreboard.aggregator import Aggregator  # noqa: E402
from scoreboard.chime import Chime  # noqa: E402
from scoreboard.config import Config  # noqa: E402
from scoreboard.leagues import cpbl, mlb, nba, rebas  # noqa: E402
from scoreboard.marquee import Marquee  # noqa: E402
from scoreboard.models import Game, TeamLine  # noqa: E402
from scoreboard.render import Renderer  # noqa: E402

CFG = Config.load(None)
TZ = CFG.tz
R = Renderer(128, 64)


def _team(code, name, score=None):
    return TeamLine(code, name, name, (255, 255, 255), score)


# ---------- 系列戰 ----------


def _mlb_game(state="Final", gt="W", away_w=3, home_w=3, over=False, innings=None):
    return {"dates": [{"games": [{
        "gamePk": 9, "gameDate": "2026-11-01T00:08:00Z", "gameType": gt, "seriesGameNumber": 6,
        "status": {"abstractGameState": state, "codedGameState": "F", "detailedState": state},
        "teams": {"away": {"team": {"id": 119}, "score": 3, "leagueRecord": {"wins": away_w, "losses": home_w}},
                  "home": {"team": {"id": 141}, "score": 1, "leagueRecord": {"wins": home_w, "losses": away_w}}},
        "seriesStatus": {"isOver": over, "wins": max(away_w, home_w)},
        "linescore": {"innings": innings or [{"num": 1, "away": {"runs": 2}, "home": {"runs": 0}},
                                             {"num": 2, "away": {"runs": 1}, "home": {"runs": 1}}],
                      "teams": {"away": {"hits": 6, "errors": 0}, "home": {"hits": 4, "errors": 1}}},
    }]}]}


def test_mlb_series_from_league_record_and_innings():
    g = mlb.parse(_mlb_game(), CFG, date(2026, 11, 1))[0]
    assert g.series == (3, 3) and not g.series_over
    assert g.innings == [(2, 0), (1, 1)]
    assert g.series_result() == ""


def test_mlb_series_over_says_champion():
    g = mlb.parse(_mlb_game(away_w=4, home_w=3, over=True), CFG, date(2026, 11, 1))[0]
    assert g.series == (4, 3) and g.series_over
    assert g.series_result() == "道奇奪冠"  # 世界大賽 → 奪冠


def test_mlb_regular_season_has_no_series():
    g = mlb.parse(_mlb_game(gt="R", away_w=90, home_w=70), CFG, date(2026, 11, 1))[0]
    assert g.series is None


def _nba_event(series_type="playoff", headline="NBA Finals - Game 7", completed=True):
    return {"events": [{
        "id": "1", "date": "2026-06-22T00:00Z",
        "competitions": [{
            "status": {"type": {"state": "post", "name": "STATUS_FINAL"}, "period": 4},
            "notes": [{"headline": headline}],
            "series": {"type": series_type, "completed": completed,
                       "competitors": [{"id": "25", "wins": 4}, {"id": "11", "wins": 3}]},
            "competitors": [
                {"id": "11", "homeAway": "away", "score": "91", "team": {"abbreviation": "IND"},
                 "leaders": [{"name": "points", "leaders": [{"value": 24.0, "athlete": {"fullName": "Pascal Siakam"}}]}]},
                {"id": "25", "homeAway": "home", "score": "103", "team": {"abbreviation": "OKC"},
                 "leaders": [{"name": "points", "leaders": [{"value": 29.0, "athlete": {"fullName": "Shai Gilgeous-Alexander"}}]}]},
            ],
        }],
    }]}


def test_nba_playoff_series_label_and_leaders():
    g = nba.parse(_nba_event(), CFG, date(2026, 6, 22))[0]
    assert g.label == "總冠軍賽G7"
    assert g.series == (3, 4) and g.series_over
    assert g.series_result() == "雷霆奪冠"
    assert g.leaders == [("Siakam", 24), ("Gilgeous-Alexander", 29)]


def test_nba_regular_season_series_ignored_and_conference_label():
    g = nba.parse(_nba_event(series_type="season", headline="West Finals - Game 1"), CFG, date(2026, 6, 22))[0]
    assert g.series is None and g.label == "西區決賽G1"


def test_cpbl_board_innings():
    board = [{"InningSeq": 1, "VisitingHomeType": 1, "ScoreCnt": 2}, {"InningSeq": 1, "VisitingHomeType": 2, "ScoreCnt": 0},
             {"InningSeq": 2, "VisitingHomeType": 1, "ScoreCnt": 0}]
    assert cpbl.board_innings(board) == [(2, 0), (0, None)]


def test_cpbl_taiwan_series_counts_earlier_games():
    now = datetime(2026, 11, 2, 22, 0, tzinfo=TZ)

    def row(sno, away, home, a, h, day):
        return {"GameSno": sno, "VisitingTeamName": away, "HomeTeamName": home, "VisitingScore": a, "HomeScore": h,
                "GameDate": day, "PreExeDate": day + "T18:35:00", "GameDateTimeE": day + "T21:30:00"}

    rows = [row(1, "中信兄弟", "味全龍", 3, 1, "2026-10-28"), row(2, "中信兄弟", "味全龍", 0, 2, "2026-10-29"),
            row(3, "味全龍", "中信兄弟", 1, 4, "2026-10-31"), row(4, "味全龍", "中信兄弟", 2, 3, "2026-11-01"),
            row(5, "味全龍", "中信兄弟", 0, 0, "2026-11-02")]  # 第 5 場就是現在這場（還沒打完）
    g = Game("CPBL", "2026-C-5", now, "live", _team("WCD", "味全", 2), _team("CTBC", "中信", 5),
             label="台灣大賽G5", extra={"kind": "C", "sno": 5})
    cpbl.apply_series(g, rows, CFG, now)
    assert g.series == (1, 3) and not g.series_over
    g.state = "final"
    cpbl.apply_series(g, rows, CFG, now)
    assert g.series == (1, 4) and g.series_over and g.series_result() == "中信奪冠"


def test_rebas_innings_pad_unplayed_bottom():
    assert rebas._innings({"scores": ["1", "0", "2"]}, {"scores": ["0", "3"]}) == [(1, 0), (0, 3), (2, None)]


# ---------- 終場摘要頁 ----------


def _final_baseball(innings):
    return Game("MLB", "77", datetime.now(TZ) - timedelta(hours=3), "final", _team("LAD", "道奇", 5),
                _team("TOR", "藍鳥", 4), innings=innings, series=(4, 3), series_over=True, label="世界大賽G7")


def test_summary_page_follows_final_game():
    now = datetime.now(TZ)
    g = _final_baseball([(0, 0)] * 8 + [(5, 4)])
    pages = playlist.build(R, CFG, [g], now)
    assert [p.id for p in pages] == ["g:MLB:77", "g:MLB:77:sum"]
    assert pages[1].kind == "summary" and pages[1].image.getbbox() is not None


def test_summary_only_when_data():
    g = _final_baseball([])
    assert not R.has_summary(g)
    g.innings = [(1, 0)]
    g.state = "live"
    assert not R.has_summary(g)  # 只有終場才有


def test_summary_renders_extra_innings_and_basketball():
    extra = _final_baseball([(0, 0)] * 9 + [(0, 0), (12, None)])  # 延長到 11 局、兩位數得分
    assert R.summary(extra).size == (128, 64)
    hoops = Game("NBA", "1", datetime.now(TZ), "final", _team("IND", "溜馬", 120), _team("OKC", "雷霆", 118),
                 periods=[(30, 28)] * 4 + [(10, 8), (0, 2), (10, 4)], leaders=[("Haliburton", 41), ("Gilgeous-Alexander", 40)])
    assert R.has_summary(hoops)
    assert R.summary(hoops).getbbox() is not None


def test_game_page_with_series_renders():
    g = _final_baseball([(1, 0)])
    assert R.game(g, datetime.now(TZ)).getbbox() is not None


# ---------- 主隊贏球慶祝 ----------


def _cfg(**over):
    return Config({**CFG.raw, **over})


def test_aggregator_calls_on_win_only_for_favorite_winner():
    agg = Aggregator(_cfg(favorites=["中信"]))
    got = []
    agg.on_win = lambda g, t: got.append(t.name)
    live = Game("CPBL", "1", datetime.now(TZ), "live", _team("CTBC", "中信", 3), _team("WCD", "味全", 2))
    final = Game("CPBL", "1", datetime.now(TZ), "final", _team("CTBC", "中信", 3), _team("WCD", "味全", 2))
    agg._track([live], [final])
    assert got == ["中信"]
    lost = Game("CPBL", "2", datetime.now(TZ), "final", _team("CTBC", "中信", 1), _team("WCD", "味全", 2))
    agg._track([Game("CPBL", "2", datetime.now(TZ), "live", _team("CTBC", "中信", 1), _team("WCD", "味全", 2))], [lost])
    agg._track([final], [final])  # 本來就是終場：不會再慶祝一次
    assert got == ["中信"]


def test_favorite_league_prefix_separates_same_code():
    cfg = _cfg(favorites=["MLB:PHI", "中信"])
    assert cfg.favorite("PHI", "費城人", league="MLB")
    assert not cfg.favorite("PHI", "七六人", league="NBA")  # 七六人的縮寫也是 PHI
    assert cfg.favorite("CTBC", "中信", league="CPBL")  # 沒有前綴的舊寫法照舊比對所有聯盟
    plg = _cfg(favorites=["PLG:勇士"])
    assert plg.favorite("BRAVES", "勇士", league="PLG")
    assert not plg.favorite("ATL", "勇士", league="MLB")
    assert not plg.favorite("GSW", "勇士", league="NBA")


def test_marquee_celebration_announced_until_downloaded():
    cfg = _cfg()
    m = Marquee(cfg, Chime(cfg), R)
    g = Game("CPBL", "2026-C-7", datetime.now(TZ), "final", _team("CTBC", "中信", 5), _team("WCD", "味全", 3))
    mid = m.celebrate(g, g.away)
    assert mid == "win-CPBL2026C7"
    now = datetime.now(TZ)
    assert m.headers(now) == {"X-Marquee-In": "0", "X-Marquee-Id": mid}
    img, params = m.strip(mid)
    assert img.height == 64 and img.width > 128 * 2 and params["X-Marquee-Repeat"] == "2"
    assert m.headers(now).get("X-Marquee-Id") != mid  # 下載過就不再通知


def test_celebration_disabled():
    cfg = _cfg(celebrate={"enabled": False})
    m = Marquee(cfg, Chime(cfg), R)
    g = Game("CPBL", "1", datetime.now(TZ), "final", _team("CTBC", "中信", 5), _team("WCD", "味全", 3))
    assert m.celebrate(g, g.away) is None and m.headers(datetime.now(TZ)) == {}


# ---------- 設定 ----------


def test_settings_validate_rejects_bad_values():
    import pytest

    for bad in ({"brightness": {"day": 300}}, {"clock_break": {"every_minutes": 7}},
                {"marquee": {"text": "{oops}"}}, {"leagues": {"xyz": {}}}, {"brightness": {"night_start": "25:00"}}):
        with pytest.raises(ValueError):
            settings.validate(bad)
    ok = settings.validate({"favorites": [" 中信 ", "中信", "LAD"], "leagues": {"mlb": {"enabled": False, "teams": ["LAD"]}}})
    assert ok == {"favorites": ["中信", "LAD"], "leagues": {"mlb": {"enabled": False, "teams": ["LAD"]}}}


def test_settings_save_keeps_comments_and_secrets(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("# 我的設定\nbrightness:\n  day: 160            # 0-255\n  night_start: \"23:30\"\n"
                 "leagues:\n  f1:\n    live_token: \"secret\"\n  cpbl:\n    teams: []   # 例：[中信]\n", encoding="utf-8")
    cfg = Config.load(p)
    settings.save(cfg, settings.validate({"brightness": {"day": 120}, "leagues": {"cpbl": {"teams": ["中信", "味全"]}},
                                          "favorites": ["中信"]}))
    text = p.read_text(encoding="utf-8")
    assert "# 我的設定" in text and "# 0-255" in text and "# 例：[中信]" in text
    assert "teams: [中信, 味全]" in text and 'live_token: "secret"' in text
    assert (tmp_path / "config.yaml.bak").exists()
    assert cfg.raw["brightness"]["day"] == 120 and cfg.raw["favorites"] == ["中信"]
    assert cfg.raw["brightness"]["night_start"] == "23:30"


def test_settings_save_quotes_times(tmp_path):
    """沒加引號的 10:00 會被 YAML 讀成 600，off 會變成 False。"""
    cfg = Config.load(tmp_path / "config.yaml")
    settings.save(cfg, settings.validate({"announce": {"morning": {"time": "10:00"}}, "animation": {"clips": "off"},
                                          "brightness": {"night_start": "22:15", "night_end": "07:00"}}))
    raw = Config.load(tmp_path / "config.yaml").raw
    assert raw["announce"]["morning"]["time"] == "10:00" and raw["animation"]["clips"] == "off"
    assert raw["brightness"]["night_start"] == "22:15" and raw["brightness"]["night_end"] == "07:00"


def test_settings_save_keeps_crlf(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_bytes("# c\r\nbrightness:\r\n  day: 160   # x\r\n".encode("utf-8"))
    settings.save(Config.load(p), {"brightness": {"day": 90}})
    assert p.read_bytes() == "# c\r\nbrightness:\r\n  day: 90    # x\r\n".encode("utf-8")


# ---------- 伺服器：亮度、勿擾、設定 API ----------


def _client(monkeypatch, tmp_path=None):
    from scoreboard import server

    monkeypatch.setattr(server.agg, "start", lambda: None)
    monkeypatch.setattr(server.agg, "games", lambda: [])
    monkeypatch.setitem(server.cfg.raw, "clock_break", {"enabled": False})
    if tmp_path is not None:
        monkeypatch.setattr(server.cfg, "path", str(tmp_path / "config.yaml"))
    return server, TestClient(server.app)


def test_brightness_override_and_auto(monkeypatch):
    server, c = _client(monkeypatch)
    with c:
        assert c.post("/api/brightness?value=42").json()["manual"] is True
        assert c.get("/frame?after=").headers["X-Brightness"] == "42"
        assert c.post("/api/brightness").json()["manual"] is False
        assert c.get("/frame?after=").headers["X-Brightness"] != "42"


def test_dnd_black_frame_then_resume(monkeypatch):
    server, c = _client(monkeypatch)
    with c:
        assert c.post("/api/dnd?minutes=60").json()["dnd_left"] > 3500
        r = c.get("/frame?after=")
        assert r.headers["X-Page-Id"] == "dnd" and set(r.content) == {0}
        assert "X-Marquee-In" not in r.headers and "X-Chime-In" not in r.headers
        r2 = c.get(f"/frame?id=dnd&v={r.headers['X-Frame-Ver']}")
        assert r2.status_code == 304
        assert c.post("/api/dnd?until=morning").json()["until"] == server.cfg.raw["brightness"]["night_end"]
        c.post("/api/dnd")
        r3 = c.get("/frame?id=dnd&v=" + r.headers["X-Frame-Ver"])
        assert r3.status_code == 200 and r3.headers["X-Page-Id"] != "dnd"


def test_settings_api_round_trip(monkeypatch, tmp_path):
    server, c = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(server.cfg, "raw", dict(server.cfg.raw))
    with c:
        j = c.get("/api/settings").json()
        assert "cpbl" in j["teams"] and j["values"]["leagues"]["f1"]["sessions"]
        bad = c.post("/api/settings", json={"brightness": {"day": 0}})
        assert bad.status_code == 400 and "白天亮度" in bad.json()["error"]
        ok = c.post("/api/settings", json={"favorites": ["中信"], "display": {"page_seconds": 10}})
        assert ok.status_code == 200 and ok.json()["values"]["favorites"] == ["中信"]
        assert server.cfg.raw["display"]["page_seconds"] == 10
        assert "page_seconds: 10" in (tmp_path / "config.yaml").read_text(encoding="utf-8")


def test_celebrate_test_endpoint(monkeypatch):
    server, c = _client(monkeypatch)
    with c:
        assert c.post("/api/celebrate/test").json()["ok"]
        h = c.get("/frame?after=").headers
        assert h["X-Marquee-In"] == "0" and h["X-Marquee-Id"].startswith("win-test")
        assert c.get(f"/marquee.bin?id={h['X-Marquee-Id']}").status_code == 200


def test_dim_keeps_hue():
    """底板調暗時不能變色（以前湖人紫的暗端會變藍、火箭紅會變紫）。"""
    import colorsys

    from scoreboard.render import _dim, _light

    def hue(c):
        return colorsys.rgb_to_hsv(*(_light(v) for v in c))[0] * 360

    for color in [(206, 17, 65), (85, 37, 130), (29, 66, 138)]:
        assert _dim(color, 1.0) == color
        for k in (0.7, 0.5, 0.3):
            assert abs(hue(_dim(color, k)) - hue(color)) < 3
    assert _dim((0, 0, 0), 0.5) == (0, 0, 0)
