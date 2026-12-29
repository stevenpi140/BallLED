from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

DEFAULTS = {
    "timezone": "Asia/Taipei",
    "display": {
        "width": 128,
        "height": 64,
        "page_seconds": 8,
        "live_page_seconds": 12,
        "fonts": {},  # small / large 可指定字型檔
    },
    # 時鐘插播：每小時的 0、10、20…50 分，畫面改成時鐘 2 分鐘（比賽進行中也一樣）
    "clock_break": {"enabled": True, "every_minutes": 10, "minutes": 2, "live_seconds": 15},
    "brightness": {"day": 160, "night": 30, "night_start": "23:30", "night_end": "07:00"},
    "poll": {"live_seconds": 2, "screen_refresh_seconds": 2, "soon_seconds": 60, "idle_seconds": 600},
    "leagues": {
        "cpbl": {"enabled": True, "teams": []},
        "mlb": {"enabled": True, "teams": []},
        "nba": {"enabled": True, "teams": []},
        "tpbl": {"enabled": True, "teams": []},
        "plg": {"enabled": True, "teams": []},
        "f1": {"enabled": True, "teams": [], "sessions": ["race", "sprint", "qualifying", "sprint_qualifying"]},
    },
    # 板上動畫（韌體要更新到有這個功能的版本，舊韌體會忽略）
    "animation": {
        "transition": True,  # 換頁時滑動 / 淡入，比分和時鐘的數字像里程表一樣滾動
        "clips": "favorites",  # 全壘打、絕殺的全螢幕動畫：favorites 只有主隊 / all 所有比賽 / off 關掉
    },
    # 室內溫濕度（微雪驅動板上的 SHTC3）：顯示在時鐘頁。offset = 真實溫度 - 讀到的溫度
    "climate": {"enabled": True, "offset": 0},
    # 從 Home Assistant 讀溫濕度（python -m scoreboard ha-setup 會幫你填）。有設定就優先用它，讀不到才用看板上的感測器
    "home_assistant": {"url": "", "token": "", "temperature": "", "humidity": ""},
    # 語音播報（看板喇叭）：主隊得分、終場講一句話；每天早上播主隊戰報。夜間時段和勿擾時不出聲
    "announce": {
        "enabled": False,
        "volume": 80,
        "voice": "Zhiwei",  # Windows 內建台灣中文語音：Zhiwei 男聲 / Yating、Hanhan 女聲
        "rate": 1.1,  # 語速，1 = 正常
        "morning": {"enabled": True, "time": "08:00"},
    },
    "aliases": {},
    "favorites": [],  # 主隊：比賽排在總覽和輪播的最前面（可以混合各聯盟，寫法同 teams）
    "chime": {
        "enabled": False,
        "file": "chime.mp3",
        "volume": 70,
        "max_seconds": 20,
        "weekday": [9, 20],
        "weekend": [12, 20],
        "holidays": [],
        "workdays": [],
    },
    # 整點跑馬燈：時段沿用 chime 的 weekday / weekend / holidays / workdays（chime 沒打開也會跑）
    "marquee": {
        "enabled": False,
        "text": "{hour}點了!!",  # {hour} = 0-23，{hour12} = 1-12
        "color": "rainbow",  # rainbow 彩虹漸層，或 [R, G, B]
        "step_ms": 15,  # 每往左移 1 點停幾毫秒（越小越快）
        "repeat": 2,  # 跑幾遍
    },
    # 主隊贏球慶祝：favorites 裡的球隊贏球時，看板跑一次隊色大字加煙火（走跑馬燈的機制，不用更新韌體）
    "celebrate": {
        "enabled": True,
        "text": "{team}贏了!! {score}",  # {team} 贏的隊名、{score} 比分（贏的在前）、{league} 聯盟
        "step_ms": 12,
        "repeat": 2,
    },
}


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


@dataclass
class Config:
    raw: dict = field(default_factory=lambda: dict(DEFAULTS))
    path: str | None = None

    @classmethod
    def load(cls, path: str | Path | None) -> "Config":
        data = {}
        path_s = str(path) if path else None
        if path and Path(path).exists():
            data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return cls(_merge(DEFAULTS, data), path=path_s)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.raw["timezone"])

    @property
    def display(self) -> dict:
        return self.raw["display"]

    @property
    def aliases(self) -> dict[str, str]:
        return self.raw.get("aliases") or {}

    def league(self, key: str) -> dict:
        return self.raw["leagues"].get(key, {"enabled": False})

    def follows(self, league_key: str, *names: str) -> bool:
        """teams 為空代表該聯盟全部都看；否則任一隊的代碼 / 中文名有出現在清單即顯示。"""
        teams = self.league(league_key).get("teams") or []
        return not teams or _matches(teams, names)

    def favorite(self, *names: str, league: str = "") -> bool:
        """這隊在 favorites（主隊）清單裡。

        「MLB:PHI」這種有聯盟前綴的只比對那個聯盟（費城人和七六人的縮寫都是 PHI）；
        沒有前綴的「中信」「LAD」照舊比對所有聯盟。
        """
        plain, scoped = [], []
        for f in self.raw.get("favorites") or []:
            lg, sep, team = str(f).partition(":")
            if not sep:
                plain.append(f)
            elif lg.strip().upper() == league.upper():
                scoped.append(team.strip())
        return _matches(plain, names) or _matches(scoped, names)


def _matches(teams: list, names) -> bool:
    """任一隊的代碼 / 中文名有出現在清單即算。英文縮寫要完全相同，中文可以是關鍵字（中信 → 中信兄弟）。"""
    teams = [str(t).upper() for t in teams]
    for n in names:
        if not n:
            continue
        u = n.upper()
        if any(t == u or (len(t) >= 2 and not t.isascii() and t in u) for t in teams):
            return True
    return False
