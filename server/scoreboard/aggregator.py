"""定時向各聯盟抓資料。比賽進行中縮短間隔（預設 2 秒），沒比賽時拉長（預設 10 分鐘）。

當天所有聯盟的比賽都結束（終場或延賽）之後，改成輪播明天的比賽預告；
某個聯盟當天的比賽都結束了，就開始每 10 分鐘抓一次它明天的賽程備用。

聯盟可以用 min_live_seconds 設定自己的最短間隔（例如資料量很大的來源），
config.yaml 的 leagues.<聯盟>.live_seconds 也可以個別覆蓋。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import httpx

from .config import Config
from .leagues import ALL
from .events import late_lead, new_homers, scoring_event, walkoff
from .leagues.base import UA
from .models import Game

log = logging.getLogger("scoreboard")


@dataclass
class LeagueState:
    league: object
    games: list[Game] = field(default_factory=list)
    next_due: float = 0.0
    last_ok: float = 0.0
    error: str = ""
    tomorrow: list[Game] = field(default_factory=list)  # 明天的賽程（當天比賽都結束後才抓）
    tomorrow_due: float = 0.0

    @property
    def day_done(self) -> bool:
        """這個聯盟今天的比賽都結束了（沒有比賽也算）。"""
        return all(g.state in DONE for g in self.games)


DONE = ("final", "postponed")
STALE_DOT = 30  # 比賽進行中的聯盟超過幾秒沒更新成功：畫面亮紅點
STALE_DIM = 300  # 超過幾秒：比分變暗、顯示「資料延遲」


class Aggregator:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.states = [LeagueState(cls()) for cls in ALL if cfg.league(cls.key).get("enabled", True)]
        self.updated_at = 0.0
        self._task: asyncio.Task | None = None
        self.events: dict[str, dict] = {}  # "MLB:12345" -> {"side": "away", "at": 時間}：最近一次值得插隊的得分
        self.final_at: dict[str, float] = {}  # "MLB:12345" -> 看到它變成終場的時間
        self.late: dict[str, str] = {}  # "NBA:123" -> 最後幾秒超前的那一隊（終場時用來判斷絕殺）
        self.on_clip = None  # 全壘打 / 絕殺時呼叫 on_clip(種類, game, 那一隊, 球員)：看板播全螢幕動畫
        self.on_update = None  # 每場更新時呼叫 on_update(上一次, 這次, 得分的那一隊, 最後幾秒超前的那一隊)：語音播報
        self.on_win = None  # 主隊贏球時呼叫 on_win(game, 贏的那隊)：看板跑慶祝動畫

    def reconfigure(self):
        """設定改了（遙控頁存檔）：聯盟開關照新設定增減，所有聯盟馬上重抓（追蹤球隊可能變了）。"""
        old = {s.league.key: s for s in self.states}
        states = []
        for cls in ALL:
            if not self.cfg.league(cls.key).get("enabled", True):
                continue
            st = old.get(cls.key) or LeagueState(cls())
            st.next_due = st.tomorrow_due = 0
            states.append(st)
        self.states = states

    def today(self):
        return datetime.now(self.cfg.tz).date()

    def showing_tomorrow(self) -> bool:
        """今天所有聯盟的比賽都結束了，而且明天有比賽：輪播明天的預告。"""
        return all(s.day_done for s in self.states) and any(s.tomorrow for s in self.states)

    def games(self) -> list[Game]:
        # 沒有比賽的聯盟就不會出現在輪播裡，不用另外判斷季節
        tomorrow = self.showing_tomorrow()
        out = [g for s in self.states for g in (s.tomorrow if tomorrow else s.games)]
        # 固定用開打時間排序，不因比賽狀態改變而重排，這樣輪播一圈每一場都一定會輪到
        self._mark_stale(tomorrow)
        # 主隊（favorites）的比賽排最前面
        out.sort(key=lambda g: (not self.is_favorite(g), g.start, g.league, g.id))
        return out

    def _mark_stale(self, tomorrow: bool):
        """比賽進行中的聯盟太久沒更新成功：extra["stale"] = 1（30 秒，畫面亮紅點）/ 2（5 分鐘，比分變暗、顯示資料延遲）。"""
        now = time.time()
        for s in self.states:
            level = 0
            if not tomorrow and s.last_ok and any(g.state == "live" for g in s.games):
                age = now - s.last_ok
                level = 2 if age > STALE_DIM else 1 if age > STALE_DOT else 0
            for g in s.games:
                if level:
                    g.extra["stale"] = level
                else:
                    g.extra.pop("stale", None)

    def is_favorite(self, g: Game) -> bool:
        return g.race is None and any(self.cfg.favorite(t.code, t.name, t.full, league=g.league) for t in (g.away, g.home))

    def _track(self, old: list[Game], new: list[Game]):
        """和上一次的資料比較：記下得分（插隊、標黃用）和剛變成終場的時間，寫進每場的 extra。"""
        prev = {g.id: g for g in old}
        now = time.time()
        for g in new:
            key, before = f"{g.league}:{g.id}", prev.get(g.id)
            side = scoring_event(before, g)
            if side:
                self.events[key] = {"side": side, "at": now}
            if before is not None and self.on_update is not None:
                try:
                    self.on_update(before, g, side, self.late.get(key))
                except Exception as e:  # 播報失敗不影響比分更新
                    log.warning("語音播報失敗：%s", e)
            self._clips(key, before, g)
            if g.state == "final" and before is not None and before.state != "final":
                self.final_at[key] = now
                self._celebrate(g)
            if key in self.events:
                g.extra["scored"] = self.events[key]
            if key in self.final_at:
                g.extra["final_at"] = self.final_at[key]

    def _clips(self, key: str, before: Game | None, g: Game):
        """全壘打、絕殺：通知看板播動畫。再見全壘打只播絕殺。"""
        if self.on_clip is None:
            return
        try:
            won = walkoff(before, g, self.late.get(key))
            if won:
                self.on_clip("walkoff", g, getattr(g, won), "")
            else:
                for side, who in new_homers(before, g)[-1:]:
                    self.on_clip("homerun", g, getattr(g, side), who)
            side = late_lead(before, g)
            if side:
                self.late[key] = side
        except Exception as e:  # 動畫失敗不影響比分更新
            log.warning("全螢幕動畫失敗：%s", e)

    def _celebrate(self, g: Game):
        """比賽剛變成終場，而且贏的是主隊（favorites）：通知看板慶祝。"""
        if self.on_win is None or g.race is not None or g.away.score is None or g.home.score is None:
            return
        if g.away.score == g.home.score:
            return
        winner = g.away if g.away.score > g.home.score else g.home
        if self.cfg.favorite(winner.code, winner.name, winner.full, league=g.league):
            try:
                self.on_win(g, winner)
            except Exception as e:  # 慶祝失敗不影響比分更新
                log.warning("慶祝動畫失敗：%s", e)

    def _interval(self, lg, games: list[Game]) -> float:
        p = self.cfg.raw["poll"]
        now = datetime.now(self.cfg.tz)
        if any(g.state == "live" for g in games):
            live = self.cfg.league(lg.key).get("live_seconds", p["live_seconds"])
            return max(live, getattr(lg, "min_live_seconds", 0))
        if any(g.state == "pre" and g.start - now < timedelta(minutes=30) for g in games):
            return p["soon_seconds"]
        return p["idle_seconds"]

    def _filter(self, key: str, games: list[Game]) -> list[Game]:
        return [
            g for g in games
            if g.race is not None  # F1 這類比賽用 sessions 篩選，不看球隊
            or self.cfg.follows(key, g.away.code, g.away.name, g.away.full)
            or self.cfg.follows(key, g.home.code, g.home.name, g.home.full)
        ]

    async def refresh(self, client: httpx.AsyncClient, st: LeagueState, day=None):
        lg = st.league
        try:
            games = await lg.fetch(client, self.cfg, day or self.today())
            games = self._filter(lg.key, games)
            self._track(st.games, games)
            st.games = games
            st.last_ok, st.error = time.time(), ""
            st.next_due = time.time() + self._interval(lg, st.games)
            log.info("%s：%d 場（下次 %ds 後更新）", lg.name, len(st.games), st.next_due - time.time())
        except Exception as e:  # 單一聯盟失敗不影響其他聯盟，保留上次成功的資料
            st.error = f"{type(e).__name__}: {e}"
            st.next_due = time.time() + 60
            log.warning("%s 更新失敗：%s", lg.name, st.error)
        self.updated_at = time.time()

    async def fetch_day(self, day: date) -> list[Game]:
        """另外抓某一天的比賽（早安戰報用），不影響正在輪播的資料。抓不到的聯盟略過。"""
        async with make_client() as client:
            # 用新的 adapter：有些會記住上一次的狀態（例如 MLB 要不要抓逐球紀錄），不能混在一起
            got = await asyncio.gather(*(type(s.league)().fetch(client, self.cfg, day) for s in self.states),
                                       return_exceptions=True)
        return [g for r in got if isinstance(r, list) for g in r]

    async def refresh_tomorrow(self, client: httpx.AsyncClient, st: LeagueState):
        lg = st.league
        day: date = self.today() + timedelta(days=1)
        try:
            st.tomorrow = self._filter(lg.key, await lg.fetch(client, self.cfg, day))
            log.info("%s 明天：%d 場", lg.name, len(st.tomorrow))
        except Exception as e:  # 明天的預告抓不到不影響今天的比分，保留上次成功的資料
            log.warning("%s 明天賽程更新失敗：%s: %s", lg.name, type(e).__name__, e)
        st.tomorrow_due = time.time() + self.cfg.raw["poll"]["idle_seconds"]

    async def refresh_all(self, client: httpx.AsyncClient, day=None):
        await asyncio.gather(*(self.refresh(client, s, day) for s in self.states))

    async def run(self):
        day = self.today()
        async with make_client() as client:
            while True:
                if self.today() != day:  # 過午夜：換日，全部重抓
                    day = self.today()
                    self.events.clear()
                    self.final_at.clear()
                    self.late.clear()
                    for s in self.states:
                        s.games, s.next_due = [], 0
                        s.tomorrow, s.tomorrow_due = [], 0
                due = [s for s in self.states if time.time() >= s.next_due]
                if due:
                    await asyncio.gather(*(self.refresh(client, s) for s in due))
                # 今天的比賽都結束（且今天的資料至少抓成功過一次）的聯盟，才去抓明天的賽程
                later = [s for s in self.states
                         if s.last_ok and s.day_done and time.time() >= s.tomorrow_due]
                if later:
                    await asyncio.gather(*(self.refresh_tomorrow(client, s) for s in later))
                await asyncio.sleep(0.5)

    def start(self):
        self._task = asyncio.create_task(self.run())

    def status(self) -> list[dict]:
        return [
            {
                "league": s.league.name,
                "games": len(s.games),
                "last_ok": s.last_ok,
                "error": s.error,
                "next_in": max(0, round(s.next_due - time.time())),
                "tomorrow": len(s.tomorrow),
            }
            for s in self.states
        ]


def make_client(**kwargs) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=20,
        follow_redirects=True,
        headers={"User-Agent": UA, "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"},
        **kwargs,
    )
