"""語音播報的句子、時機，以及從 Home Assistant 讀溫濕度。樣本都是手寫的，不是真實比賽；不會真的合成語音或連線。"""

import asyncio
import os
import time
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("SCOREBOARD_CONFIG", "does-not-exist.yaml")
os.environ["SCOREBOARD_MDNS"] = "0"

from scoreboard import homeassistant as ha  # noqa: E402
from scoreboard import settings  # noqa: E402
from scoreboard.announcer import Announcer, morning_text, result_text, score_text, spoken_time  # noqa: E402
from scoreboard.climate import Climate  # noqa: E402
from scoreboard.config import Config  # noqa: E402
from scoreboard.models import Game, TeamLine  # noqa: E402

BASE = Config.load(None)
NOON = datetime(2026, 12, 25, 12, 0, tzinfo=BASE.tz)


def _cfg(**over):
    return Config({**BASE.raw, "favorites": ["MLB:LAD", "NBA:LAL"], **over})


def _g(league, state, a, h, **kw):
    names = {"MLB": (("LAD", "道奇"), ("TOR", "藍鳥")), "NBA": (("GSW", "勇士"), ("LAL", "湖人"))}[league]
    (ac, an), (hc, hn) = names
    return Game(league, "1", kw.pop("start", NOON), state, TeamLine(ac, an, an, score=a), TeamLine(hc, hn, hn, score=h), **kw)


def _ann(cfg=None, now=NOON, monkeypatch=None):
    """不開執行緒、不合成語音的播報器；said 是講過的句子。"""
    ann = Announcer(cfg or _cfg(announce={"enabled": True, "morning": {"enabled": True, "time": "08:00"}}), synth=lambda *a: b"\0\0")
    said = []
    ann.say = lambda text, ttl=45, force=False: said.append(text)
    return ann, said


# ---------- 句子 ----------


def test_baseball_sentences():
    before = _g("MLB", "live", 3, 3, inning=7, top=True)
    after = _g("MLB", "live", 5, 3, inning=7, top=True)
    assert score_text(before, after, "away") == "7局上，道奇得2分，5比3超前藍鳥！"
    before.extra["homers"], after.extra["homers"] = [], [("k", "away", "大谷")]
    assert score_text(before, after, "away").startswith("大谷全壘打！7局上，道奇得2分")
    assert score_text(after, _g("MLB", "live", 6, 3), "away").endswith("道奇得1分，6比3領先藍鳥。")
    assert score_text(_g("MLB", "live", 0, 3), _g("MLB", "live", 1, 3), "away").endswith("1比3落後藍鳥。")
    assert score_text(_g("MLB", "live", 2, 3), _g("MLB", "live", 3, 3), "away").endswith("3比3追平！")


def test_basketball_sentences():
    a = _g("NBA", "live", 90, 89, period=4, clock="1:43")
    b = _g("NBA", "live", 90, 92, period=4, clock="1:20")
    assert score_text(a, b, "home") == "第四節剩1分20秒，湖人92比90超前勇士！"
    assert score_text(b, _g("NBA", "live", 90, 94, period=5, clock="45.2"), "home") == "延長賽，湖人94比90領先勇士。"


def test_result_and_time():
    assert result_text(_g("NBA", "final", 101, 98), "home") == "比賽結束，湖人98比101輸給勇士。"
    champ = _g("MLB", "final", 5, 3, series=(4, 2), series_over=True, label="世界大賽G6")
    assert result_text(champ, "away") == "比賽結束，道奇5比3擊敗藍鳥，道奇奪冠！"
    at = [spoken_time(NOON.replace(hour=h, minute=m)) for h, m in ((3, 0), (8, 5), (12, 30), (18, 35), (0, 10))]
    assert at == ["凌晨3點", "早上8點5分", "中午12點半", "晚上6點35分", "凌晨0點10分"]


def test_morning_report():
    now = NOON.replace(hour=8)
    todo = _g("NBA", "pre", None, None, start=now + timedelta(hours=2, minutes=30))
    text = morning_text(_cfg(), [_g("MLB", "final", 5, 3)], [todo], now)
    assert text == "早安！昨天到今早的主隊戰報。道奇5比3擊敗藍鳥。今天的比賽，早上10點半，勇士對湖人。"
    assert morning_text(_cfg(favorites=["CPBL:中信"]), [_g("MLB", "final", 5, 3)], [todo], now) == ""


# ---------- 時機 ----------


def test_only_favorites_are_announced():
    ann, said = _ann()
    ann.on_update(_g("MLB", "live", 3, 3), _g("MLB", "live", 3, 4), "home")  # 對手得分
    ann.on_update(_g("NBA", "live", 90, 89), _g("NBA", "live", 93, 89), None)  # 不值得插隊的得分
    assert said == []
    ann.on_update(_g("MLB", "live", 3, 3), _g("MLB", "live", 4, 3), "away")
    ann.on_update(_g("MLB", "live", 4, 3), _g("MLB", "final", 4, 3), None)
    ann.on_update(_g("MLB", "final", 4, 3), _g("MLB", "final", 4, 3), None)  # 本來就終場
    assert len(said) == 2 and said[1].startswith("比賽結束")


def test_basketball_cooldown_but_lead_change_always():
    ann, said = _ann()
    ann.on_update(_g("NBA", "live", 90, 92), _g("NBA", "live", 90, 94), "home")
    ann.on_update(_g("NBA", "live", 90, 94), _g("NBA", "live", 90, 96), "home")
    assert len(said) == 1
    ann.on_update(_g("NBA", "live", 97, 96), _g("NBA", "live", 97, 98), "home")
    assert len(said) == 2 and "超前" in said[1]


def test_quiet_at_night_and_morning_once():
    ann, _ = _ann()
    assert ann.quiet(NOON.replace(hour=2)) and ann.quiet(NOON.replace(hour=23, minute=40)) and not ann.quiet(NOON)
    assert not ann.morning_due(NOON.replace(hour=7, minute=59))
    assert ann.morning_due(NOON.replace(hour=8, minute=3))
    assert not ann.morning_due(NOON.replace(hour=8, minute=11))  # 伺服器太晚啟動：不補播
    ann._morning_day = NOON.date()
    assert not ann.morning_due(NOON.replace(hour=8, minute=3))


def test_say_queue(monkeypatch):
    ann = Announcer(_cfg(announce={"enabled": True, "volume": 66}), synth=lambda *a: b"\1\0" * 10)
    monkeypatch.setattr(ann, "quiet", lambda now: False)
    sid = ann.say("測試")
    for _ in range(100):
        if ann.headers():
            break
        time.sleep(0.01)
    assert ann.headers() == {"X-Say-Id": sid, "X-Say-Volume": "66"}
    assert ann.payload(sid) == b"\1\0" * 10 and ann.headers() == {}  # 下載過就不再通知
    monkeypatch.setattr(ann, "quiet", lambda now: True)
    assert ann.say("夜間") is None and ann.say("測試按鈕", force=True)
    assert Announcer(_cfg(announce={"enabled": False})).say("沒打開") is None


def test_synth_failure_is_reported(monkeypatch):
    def boom(*a):
        raise RuntimeError("no voice")

    ann = Announcer(_cfg(announce={"enabled": True}), synth=boom)
    ann.say("x", force=True)
    for _ in range(100):
        if ann.error:
            break
        time.sleep(0.01)
    assert "no voice" in ann.error and ann.headers() == {}


# ---------- Home Assistant ----------

HA = {"url": "http://ha.test/", "token": "t0ken", "temperature": "sensor.t", "humidity": "sensor.h"}


def _read(states, conf=HA, code=200):
    def handler(req):
        assert req.headers["authorization"] == "Bearer t0ken"
        return httpx.Response(code, json=states.get(req.url.path.rsplit("/", 1)[1], {}))

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await ha.read(c, conf)

    return asyncio.run(go())


def test_ha_read_values():
    t = {"state": "24.6", "attributes": {"unit_of_measurement": "°C"}}
    assert _read({"sensor.t": t, "sensor.h": {"state": "55"}}) == (24.6, 55.0)
    assert _read({"sensor.t": t, "sensor.h": {"state": "unavailable"}}) == (24.6, None)
    assert _read({"sensor.t": {"state": "77", "attributes": {"unit_of_measurement": "°F"}}}, {**HA, "humidity": ""}) == (25.0, None)
    with pytest.raises(httpx.HTTPStatusError) as e:
        _read({}, code=401)
    assert ha.describe_error(e.value) == "權杖無效或已撤銷"


def test_climate_prefers_ha_and_calibrates_board():
    c = Climate(_cfg())
    c.update("31.8", "33")
    assert c.text() == "31.8° 33%" and c.offset == 0
    c.update_ha(25.0, 52.0)
    assert c.text() == "25.0° 52%" and c.offset == -6.8 and c.status()["source"] == "ha"
    c.ha_at -= 600  # HA 太久沒回應：退回看板上的感測器
    assert c.status()["source"] == "board"
    c.update_ha(None, 50)
    assert c.status()["source"] == "board"


def test_token_never_leaves_settings():
    cfg = _cfg(home_assistant=HA)
    assert "t0ken" not in repr(settings.current(cfg))
    assert ha.configured(cfg) and not ha.configured(_cfg())


def test_announce_settings():
    ok = settings.validate({"announce": {"enabled": True, "volume": 50, "voice": "Yating", "morning": {"time": "07:30"}}})
    assert ok["announce"]["morning"] == {"time": "07:30"} and ok["announce"]["voice"] == "Yating"
    for bad in ({"voice": "x"}, {"volume": 200}, {"morning": {"time": "8點"}}):
        with pytest.raises(ValueError):
            settings.validate({"announce": bad})


def test_say_endpoints(monkeypatch):
    from scoreboard import server

    monkeypatch.setattr(server.agg, "start", lambda: None)
    monkeypatch.setattr(server.agg, "games", lambda: [])
    monkeypatch.setattr(server.announcer, "synth", lambda *a: b"\2\0" * 100)
    with TestClient(server.app) as c:
        assert c.post("/api/announce/test?kind=nope").status_code == 400
        assert c.post("/api/announce/test").json()["ok"]
        for _ in range(100):
            h = c.get("/frame?after=").headers
            if "X-Say-Id" in h:
                break
            time.sleep(0.01)
        r = c.get(f"/say.pcm?id={h['X-Say-Id']}")
        assert r.content == b"\2\0" * 100
        assert c.get("/say.pcm?id=nope").status_code == 404
