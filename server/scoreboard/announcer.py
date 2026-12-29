"""語音播報：主隊得分、終場時，看板的喇叭講一句話；每天早上播一次主隊戰報。

句子全部由實際比分組出來（不靠語言模型，不會講錯比分）。流程：
比分更新 → 組句子 → 背景合成語音（tts.py）→ 看板下次抓畫面時從 X-Say-Id 知道有話要說 → 下載 /say.pcm 播放。
夜間時段（和亮度共用 night_start / night_end）與勿擾時不出聲；太舊的消息直接丟掉，不會補播。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import datetime, timedelta
from datetime import time as dtime

from . import tts
from .config import Config
from .events import new_homers, walkoff
from .models import Game, TeamLine

log = logging.getLogger("scoreboard")

LIVE_TTL = 45  # 比分播報過幾秒就算舊聞
MORNING_TTL = 600  # 早安戰報：時間到之後 10 分鐘內都還會播
HOOPS_COOLDOWN = 45  # 籃球最後兩分鐘得分很密集：同一場至少隔幾秒才再播（領先易主除外）


# ---------- 句子 ----------


def _versus(us: TeamLine, them: TeamLine) -> str:
    a, b = us.score or 0, them.score or 0
    if a == b:
        return f"{a}比{b}平手"
    return f"{us.name}{a}比{b}{'領先' if a > b else '落後'}{them.name}"


def _sides(g: Game, side: str) -> tuple[TeamLine, TeamLine]:
    return (g.away, g.home) if side == "away" else (g.home, g.away)


def score_text(before: Game, g: Game, side: str) -> str:
    """得分那一隊（side）的播報：「大谷全壘打！道奇得2分，5比3超前藍鳥！」"""
    us, them = _sides(g, side)
    was_us, was_them = _sides(before, side)
    old, new = (was_us.score or 0) - (was_them.score or 0), (us.score or 0) - (them.score or 0)
    if old <= 0 < new:
        result = f"{us.score}比{them.score}超前{them.name}！"
    elif old < 0 == new:
        result = f"{us.score}比{them.score}追平！"
    else:
        result = _versus(us, them) + "。"
    if g.is_baseball:
        homers = [who for s, who in new_homers(before, g) if s == side]
        runs = (us.score or 0) - (was_us.score or 0)
        head = f"{homers[-1]}全壘打！" if homers else ""
        when = f"{before.inning}局{'上' if before.top else '下'}，" if before.inning else ""
        return f"{head}{when}{us.name}得{runs}分，{result.removeprefix(us.name)}"
    n = g.period or 0
    when = "延長賽" if n > 4 else f"第{'一二三四'[n - 1]}節" if n else ""
    if when and ":" in (g.clock or ""):
        m, _, s = g.clock.partition(":")
        if m.isdigit() and s.isdigit():
            when += "剩" + (f"{int(m)}分" if int(m) else "") + (f"{int(s)}秒" if int(s) else "")
    return (f"{when}，" if when else "") + (result if result.startswith(us.name) else us.name + result)


def result_text(g: Game, fav: str, short: bool = False) -> str:
    """終場：以主隊（fav）的角度講。"""
    us, them = _sides(g, fav)
    a, b = us.score or 0, them.score or 0
    body = f"{us.name}{a}比{b}" + (f"擊敗{them.name}" if a > b else f"輸給{them.name}" if a < b else f"和{them.name}打成平手")
    champion = g.series_result()
    return f"{'' if short else '比賽結束，'}{body}{'，' + champion + '！' if champion else '。'}"


def spoken_time(t: datetime) -> str:
    h = t.hour
    part = "凌晨" if h < 5 else "早上" if h < 12 else "中午" if h == 12 else "下午" if h < 18 else "晚上"
    minute = "半" if t.minute == 30 else f"{t.minute}分" if t.minute else ""
    return f"{part}{h if h <= 12 else h - 12}點{minute}"


def morning_text(cfg: Config, yesterday: list[Game], today: list[Game], now: datetime) -> str:
    """早安戰報。沒有主隊的比賽就回傳空字串（不用特地吵人）。"""

    def fav(g: Game) -> str | None:
        if g.race is not None:
            return None
        return next((s for s in ("away", "home") for t in (getattr(g, s),)
                     if cfg.favorite(t.code, t.name, t.full, league=g.league)), None)

    done = [(g, s) for g in yesterday + today if g.state == "final" and g.away.score is not None and (s := fav(g))]
    live = [(g, s) for g in today if g.state == "live" and (s := fav(g))]
    todo = sorted((g for g in today if g.state == "pre" and g.start > now and fav(g)), key=lambda g: g.start)
    if not (done or live or todo):
        return ""
    parts = ["早安！"]
    if done:
        parts += ["昨天到今早的主隊戰報。", *(result_text(g, s, short=True) for g, s in done)]
    if live:
        parts += ["現在正在比賽，", *(_versus(*_sides(g, s)) + "。" for g, s in live)]
    if todo:
        parts.append("今天的比賽，" + "；".join(f"{spoken_time(g.start)}，{g.away.name}對{g.home.name}" for g in todo) + "。")
    return "".join(parts)


# ---------- 排隊、合成 ----------


class Announcer:
    def __init__(self, cfg: Config, synth=tts.synthesize):
        self.cfg = cfg
        self.synth = synth
        self.error = ""
        self.last_text = ""
        self._items: dict[str, dict] = {}
        self._hoops_at: dict[str, float] = {}
        self._morning_day = None

    @property
    def conf(self) -> dict:
        return self.cfg.raw.get("announce") or {}

    @property
    def enabled(self) -> bool:
        return bool(self.conf.get("enabled"))

    @property
    def morning(self) -> dict:
        return self.conf.get("morning") or {}

    def quiet(self, now: datetime) -> bool:
        """夜間時段不出聲（和自動調暗用同一組時間；有比賽進行中也一樣安靜）。"""
        b = self.cfg.raw["brightness"]
        start, end = (dtime(*map(int, str(b[k]).split(":"))) for k in ("night_start", "night_end"))
        t = now.time()
        return (start <= t or t < end) if start > end else (start <= t < end)

    def say(self, text: str, ttl: float = LIVE_TTL, force: bool = False) -> str | None:
        """排一句話，回傳編號。force：遙控頁的測試按鈕，沒打開或夜間也會播。"""
        if not text or not force and (not self.enabled or self.quiet(datetime.now(self.cfg.tz))):
            return None
        now = time.time()
        self._items = {k: v for k, v in self._items.items() if now - v["at"] < 1800}
        sid = f"say-{int(now * 1000)}-{len(self._items)}"
        self._items[sid] = {"text": text, "at": now, "ttl": ttl, "pcm": None, "done": False}
        self.last_text = text
        threading.Thread(target=self._make, args=(sid,), daemon=True).start()  # 合成要 1 秒左右，不能卡住比分更新
        return sid

    def _make(self, sid: str):
        item = self._items[sid]
        try:
            item["pcm"] = self.synth(item["text"], str(self.conf.get("voice") or "Zhiwei"), float(self.conf.get("rate") or 1.1))
            self.error = ""
        except Exception as e:
            item["done"] = True
            self.error = f"語音合成失敗：{e}"
            log.warning("%s", self.error)

    def headers(self) -> dict[str, str]:
        now = time.time()
        for sid, v in self._items.items():
            if v["pcm"] and not v["done"] and now - v["at"] < v["ttl"]:
                return {"X-Say-Id": sid, "X-Say-Volume": str(int(self.conf.get("volume", 80)))}
        return {}

    def payload(self, sid: str) -> bytes | None:
        """看板來下載：給過就不再通知。"""
        item = self._items.get(sid)
        if not item or not item["pcm"]:
            return None
        item["done"] = True
        return item["pcm"]

    # ---------- 比分更新 ----------

    def on_update(self, before: Game, g: Game, side: str | None, late: str | None = None):
        """aggregator 每次更新呼叫。side：這次得分、值得插隊的那一隊（和畫面標黃同一套規則）。"""
        if g.race is not None or before.state != "live":
            return
        favs = [s for s in ("away", "home") if self._favorite(g, getattr(g, s))]
        if not favs:
            return
        if g.state == "final" and g.away.score is not None and g.home.score is not None:
            won = walkoff(before, g, late)
            self.say(("絕殺！" if won in favs else "") + result_text(g, favs[0]))
        elif g.state == "live" and side in favs:
            key, now = f"{g.league}:{g.id}", time.time()
            if not g.is_baseball:
                us, them = _sides(g, side)
                was_us, was_them = _sides(before, side)
                flipped = (was_us.score or 0) <= (was_them.score or 0) and (us.score or 0) > (them.score or 0)
                if not flipped and now - self._hoops_at.get(key, 0) < HOOPS_COOLDOWN:
                    return
                self._hoops_at[key] = now
            self.say(score_text(before, g, side))

    def _favorite(self, g: Game, t: TeamLine) -> bool:
        return self.cfg.favorite(t.code, t.name, t.full, league=g.league)

    # ---------- 早安戰報 ----------

    def morning_due(self, now: datetime) -> bool:
        if not self.enabled or not self.morning.get("enabled", True) or self._morning_day == now.date():
            return False
        h, m = map(int, str(self.morning.get("time") or "08:00").split(":"))
        at = now.replace(hour=h, minute=m, second=0, microsecond=0)
        return at <= now < at + timedelta(seconds=MORNING_TTL)

    async def morning_report(self, agg) -> str:
        now = datetime.now(self.cfg.tz)
        yesterday = await agg.fetch_day(now.date() - timedelta(days=1))
        today = [g for s in agg.states for g in s.games]
        return morning_text(self.cfg, yesterday, today, now)

    async def watch(self, agg):
        while True:
            await asyncio.sleep(15)
            now = datetime.now(self.cfg.tz)
            try:
                if self.morning_due(now):
                    self._morning_day = now.date()
                    self.say(await self.morning_report(agg), ttl=MORNING_TTL)
            except Exception as e:  # 設定寫錯、資料來源失敗：不能讓這個迴圈停掉
                log.warning("早安戰報失敗：%s", e)
