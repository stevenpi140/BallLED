"""端對端測試：用假資料跑整個 HTTP 伺服器，確認 ESP32 拿到的畫面格式正確。"""

import os
import time

from fastapi.testclient import TestClient

os.environ["SCOREBOARD_CONFIG"] = "does-not-exist.yaml"  # 用預設設定
os.environ["SCOREBOARD_MDNS"] = "0"  # 測試時不在區網廣播

from scoreboard import server  # noqa: E402
from scoreboard.demo import demo_games  # noqa: E402


def _no_f1():
    return [g for g in demo_games(server.cfg) if g.league != "F1"]  # F1 進行中會固定在 F1，輪播測試先拿掉


def _client(monkeypatch, games):
    # 不啟動背景抓資料，直接塞入比賽
    monkeypatch.setattr(server.agg, "start", lambda: None)
    monkeypatch.setattr(server.agg, "games", lambda: games)
    monkeypatch.setitem(server.cfg.raw, "clock_break", {"enabled": False})  # 時鐘插播看實際時間，另外測
    return TestClient(server.app)


def test_frame_endpoint(monkeypatch):
    games = _no_f1()
    with _client(monkeypatch, games) as c:
        r = c.get("/frame?page=0")
        assert r.status_code == 200
        assert len(r.content) == 128 * 64 * 2
        pages = int(r.headers["X-Pages"])
        assert pages == 4  # 2 頁總覽 + 2 場進行中（未開打的 2 場、早就結束的 1 場沒有單場頁）
        assert int(r.headers["X-Hold-Ms"]) >= 1000
        assert 0 < int(r.headers["X-Brightness"]) <= 255
        # 頁碼超過總頁數會自動繞回
        r2 = c.get(f"/frame?page={pages}")
        assert r2.headers["X-Page"] == "0"


def test_status_and_preview(monkeypatch):
    with _client(monkeypatch, _no_f1()) as c:
        s = c.get("/api/status").json()
        assert s["games"] == 5 and s["pages"] == 4 and s["cycle_seconds"] > 0
        assert c.get("/preview/1.png").headers["content-type"] == "image/png"
        assert "比分看板" in c.get("/").text
        assert len(c.get("/api/games").json()) == 5


def test_idle_when_no_games(monkeypatch):
    with _client(monkeypatch, []) as c:
        r = c.get("/frame")
        assert r.headers["X-Pages"] == "1"
        assert len(r.content) == 128 * 64 * 2


def test_live_pages_ask_for_refresh(monkeypatch):
    games = _no_f1()
    with _client(monkeypatch, games) as c:
        heads = [c.get(f"/frame?page={i}").headers for i in range(4)]
    live = [h["X-Refresh-Ms"] for h in heads]
    assert "2000" in live and "0" in live  # 進行中的比賽要求每 2 秒重抓，其他頁不用


def test_chime_endpoints(monkeypatch, tmp_path):
    import wave

    from scoreboard.chime import Chime
    from scoreboard.config import Config

    wav = tmp_path / "c.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(b"\x10\x00" * 4800)  # 0.1 秒
    cfg = Config({**server.cfg.raw, "chime": {**server.cfg.raw["chime"], "enabled": True, "file": str(wav)}})
    monkeypatch.setattr(server, "chime", Chime(cfg))
    with _client(monkeypatch, demo_games(server.cfg)) as c:
        assert c.post("/api/chime/test").json()["ok"]
        h = c.get("/frame").headers
        assert h["X-Chime-In"] == "0" and h["X-Chime-Ver"]
        r = c.get("/chime.pcm")
        assert r.status_code == 200 and len(r.content) == 9600
        assert c.get("/api/status").json()["chime"]["enabled"]


def test_marquee_endpoints(monkeypatch):
    from scoreboard.chime import Chime
    from scoreboard.config import Config
    from scoreboard.marquee import Marquee

    cfg = Config({**server.cfg.raw, "marquee": {**server.cfg.raw["marquee"], "enabled": True}})
    monkeypatch.setattr(server, "marquee", Marquee(cfg, Chime(cfg), server.renderer))
    with _client(monkeypatch, demo_games(server.cfg)) as c:
        assert c.post("/api/marquee/test").json()["ok"]
        h = c.get("/frame").headers
        assert h["X-Marquee-In"] == "0" and len(h["X-Marquee-Id"]) == 14
        r = c.get("/marquee.bin", params={"id": h["X-Marquee-Id"]})
        w = int(r.headers["X-Marquee-Width"])
        assert r.status_code == 200 and len(r.content) == w * 64 * 2
        assert r.headers["X-Marquee-Step-Ms"] == "15" and r.headers["X-Marquee-Repeat"] == "2"
        assert c.get("/preview/marquee.png").status_code == 200
        assert c.get("/api/status").json()["marquee"]["enabled"]


def test_clock_break_endpoint(monkeypatch):
    from scoreboard import playlist

    with _client(monkeypatch, _no_f1()) as c:
        monkeypatch.setitem(server.cfg.raw, "clock_break", {"enabled": True, "every_minutes": 10, "minutes": 2})
        monkeypatch.setattr(playlist, "clock_break_ms", lambda cfg, now, live=False: 45_000)
        server._cache["key"] = None
        r = c.get("/frame", params={"page": 5})
        assert r.headers["X-Pages"] == "1" and r.headers["X-Hold-Ms"] == "15000"
        assert c.get("/api/status").json()["clock_break"] is True
        monkeypatch.setattr(playlist, "clock_break_ms", lambda cfg, now, live=False: 3_000)
        server._cache["key"] = None
        assert c.get("/frame").headers["X-Hold-Ms"] == "3000"  # 快結束時只停到插播結束
        monkeypatch.setattr(playlist, "clock_break_ms", lambda cfg, now, live=False: 0)
        assert int(c.get("/frame").headers["X-Pages"]) > 1  # 插播結束回到比賽輪播


def test_clock_pages_tick_every_request(monkeypatch):
    from datetime import datetime as real_dt

    with _client(monkeypatch, []) as c:  # 沒有比賽：時鐘頁
        r1 = c.get("/frame")
        assert r1.headers["X-Refresh-Ms"] == "250"  # 看板停留期間每 0.25 秒重抓，秒數才會走
        t = [real_dt(2026, 11, 6, 9, 5, 1, tzinfo=server.cfg.tz)]

        class FakeDT(real_dt):
            @classmethod
            def now(cls, tz=None):
                return t[0]

        monkeypatch.setattr(server, "datetime", FakeDT)
        a = c.get("/frame").content
        t[0] = t[0].replace(second=2)
        b = c.get("/frame").content
        assert a != b  # 同一分鐘內，秒數不同畫面就不同
        board = c.get("/api/status").json()["board"]
        assert board["seconds_ago"] < 5
    # 有比賽、不在插播時段：比賽頁不重抓
    with _client(monkeypatch, [g for g in demo_games(server.cfg) if g.state == "final"]) as c:
        assert c.get("/frame").headers["X-Refresh-Ms"] == "0"


def test_page_ids_follow_after_and_refresh(monkeypatch):
    games = _no_f1()
    with _client(monkeypatch, games) as c:
        server._cache["key"] = None
        first = c.get("/frame", params={"after": ""}).headers
        ids = [first["X-Page-Id"]]
        for _ in range(int(first["X-Pages"]) - 1):
            ids.append(c.get("/frame", params={"after": ids[-1]}).headers["X-Page-Id"])
        assert ids[0] == "ov:0" and len(set(ids)) == len(ids)  # 一圈每頁剛好一次
        assert c.get("/frame", params={"after": ids[-1]}).headers["X-Page-Id"] == ids[0]  # 繞回第一頁
        # 重抓同一頁：版本相同就回 304，不帶畫面
        r = c.get("/frame", params={"id": ids[1]})
        assert r.headers["X-Page-Id"] == ids[1] and r.headers["X-Refresh-Ms"] == "2000"
        r2 = c.get("/frame", params={"id": ids[1], "v": r.headers["X-Frame-Ver"]})
        assert r2.status_code == 304 and r2.content == b""
        assert c.get("/frame", params={"id": ids[1], "v": "old"}).status_code == 200


def test_page_disappears_mid_hold(monkeypatch):
    """看板正停在某場的單場頁，那場的頁面因為輪播規則被拿掉：從它原本的位置接下去，不會跳到別的地方。"""
    import copy

    games = copy.deepcopy(_no_f1())  # 道奇(live)、勇士(live)、中信(pre)、國王(pre)、PLG(final)
    with _client(monkeypatch, games) as c:
        server._cache["key"] = None
        ids = []
        h = c.get("/frame", params={"after": ""}).headers
        while h["X-Page-Id"] not in ids:
            ids.append(h["X-Page-Id"])
            h = c.get("/frame", params={"after": ids[-1]}).headers
        nba = "g:NBA:d2"
        after_nba = ids[(ids.index(nba) + 1) % len(ids)]
        games[1].state = "pre"  # 假裝 NBA 這場的單場頁不見了（未開打不出單場頁）
        server._cache["key"] = None
        r = c.get("/frame", params={"id": nba})
        assert r.headers["X-Page-Id"] == after_nba


def test_clock_break_resumes_where_it_left(monkeypatch):
    from scoreboard import playlist

    with _client(monkeypatch, _no_f1()) as c:
        server._cache["key"] = None
        a = c.get("/frame", params={"after": "ov:0"}).headers["X-Page-Id"]
        b = c.get("/frame", params={"after": a}).headers["X-Page-Id"]
        monkeypatch.setitem(server.cfg.raw, "clock_break", {"enabled": True})
        monkeypatch.setattr(playlist, "clock_break_ms", lambda cfg, now, live=False: 45_000)
        server._cache["key"] = None
        assert c.get("/frame", params={"after": a}).headers["X-Page-Id"] == "clock"
        assert c.get("/frame", params={"after": "clock"}).headers["X-Page-Id"] == "clock"
        monkeypatch.setattr(playlist, "clock_break_ms", lambda cfg, now, live=False: 0)
        server._cache["key"] = None
        assert c.get("/frame", params={"id": "clock"}).headers["X-Page-Id"] == b  # 插播結束：接著播 a 的下一頁


def test_score_interrupt_jumps_then_returns(monkeypatch):
    import time as _t

    games = _no_f1()
    with _client(monkeypatch, games) as c:
        server._cache["key"] = None
        server._jumped.clear()
        server._jump_back.clear()
        ids = ["ov:0"]
        for _ in range(3):
            ids.append(c.get("/frame", params={"after": ids[-1]}).headers["X-Page-Id"])
        assert ids == ["ov:0", "g:MLB:d1", "g:NBA:d2", "ov:1"]
        games[0].extra["scored"] = {"side": "home", "at": _t.time()}  # 道奇那場剛得分
        server._cache["key"] = None
        # 看板正從勇士那頁要換頁：本來該輪到總覽(5-8)，先插隊到道奇那場
        assert c.get("/frame", params={"after": "g:NBA:d2"}).headers["X-Page-Id"] == "g:MLB:d1"
        # 插隊那頁播完：回到原本要播的總覽(5-8)
        assert c.get("/frame", params={"after": "g:MLB:d1"}).headers["X-Page-Id"] == "ov:1"
        # 同一次得分不會再插隊
        assert c.get("/frame", params={"after": "g:NBA:d2"}).headers["X-Page-Id"] == "ov:1"


def test_remote_controls(monkeypatch):
    with _client(monkeypatch, _no_f1()) as c:
        server._cache["key"] = None
        server._control.update(pin=None, goto=None)
        cur = c.get("/frame", params={"after": ""}).headers["X-Page-Id"]  # 看板正在第 0 頁
        r = c.get("/api/remote").json()
        assert r["pages"][r["current"]]["id"] == cur and r["pages"][1]["title"] == "道奇 vs 藍鳥"
        assert c.get("/preview/current.png").headers["content-type"] == "image/png"
        # 下一頁：看板下一次來問（就算只是重抓同一頁）就換過去
        assert c.post("/api/remote/next").json()["goto"] == "g:MLB:d1"
        assert c.get("/frame", params={"id": cur}).headers["X-Page-Id"] == "g:MLB:d1"
        assert c.get("/frame", params={"id": "g:MLB:d1"}).headers["X-Page-Id"] == "g:MLB:d1"  # 只換一次
        # 固定這頁：換頁時一直給同一頁
        assert c.post("/api/remote/pin").json()["pin"] == "g:MLB:d1"
        for _ in range(3):
            assert c.get("/frame", params={"after": "g:MLB:d1"}).headers["X-Page-Id"] == "g:MLB:d1"
        assert c.get("/api/remote").json()["pin_left"] > 3 * 3600 - 10
        c.post("/api/remote/unpin")
        assert c.get("/frame", params={"after": "g:MLB:d1"}).headers["X-Page-Id"] == "g:NBA:d2"
        # 點縮圖跳頁
        c.post("/api/remote/goto", params={"id": "ov:1"})
        assert c.get("/frame", params={"after": "g:NBA:d2"}).headers["X-Page-Id"] == "ov:1"
        assert c.post("/api/remote/nope").status_code == 400


def test_pin_expires(monkeypatch):
    with _client(monkeypatch, _no_f1()) as c:
        server._cache["key"] = None
        server._control.update(pin="g:NBA:d2", pin_until=time.time() - 1, goto=None)
        assert c.get("/frame", params={"after": "ov:0"}).headers["X-Page-Id"] == "g:MLB:d1"
        assert server._control["pin"] is None
