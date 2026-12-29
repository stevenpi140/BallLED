"""把比賽資料畫成點陣圖（預設 128x64），輸出 RGB565 給 ESP32，或放大成 LED 預覽 PNG。

為什麼在伺服器畫而不是在 ESP32 畫？繁體中文字型很大，ESP32 放不下完整字集；
在伺服器用 Pillow 畫好整張圖再傳過去（128x64x2 = 16KB），韌體就能非常單純。
"""

from __future__ import annotations

import glob
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .events import HIGHLIGHT_SECONDS, _clock_seconds as events_clock
from .glyphs import BOLD, BOLD_H
from .models import LEAGUE_COLORS, Game, TeamLine
from .teams import plate_color

WHITE = (255, 255, 255)
DIM = (110, 110, 110)
DARK = (50, 50, 50)
LIGHT = (190, 190, 190)
YELLOW = (255, 210, 60)
RED = (255, 50, 50)
GREEN = (60, 230, 90)
SOFT_YELLOW = (170, 140, 40)  # 總覽頁的開打倒數
WEEKDAYS = "一二三四五六日"
OVERVIEW_TOP = 12  # 總覽頁標題列高度
OVERVIEW_ROW_H = 12  # 12px 字型剛好一列
VIOLET = (170, 140, 255)  # 「明日」
# 單場頁：左邊兩塊隊伍底板（寬 86、高 18），右邊 x 88 起是狀態面板，y 51 起是最下面一列
SLAB_Y, SLAB_H, SLAB_W = (13, 32), 18, 86
PANEL_X, PANEL_CX, FOOT_Y = 88, 108, 51
RHE_X = 53  # 底板上 H / E 小字的位置：左邊是三個字的隊名（到 x 51），右邊是兩位數比分（x 67 起）

HERE = Path(__file__).resolve().parent.parent / "fonts"

# 依序尋找可用的點陣中文字型。(路徑 glob, 大小, ttc index)
SMALL_CANDIDATES = [
    (str(HERE / "*fusion-pixel-12px*zh_hant*.otf"), 12, 0),
    (str(HERE / "*fusion-pixel-12px*zh_hant*.ttf"), 12, 0),
    ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 12, 1),  # 文泉驛點陣正黑（內嵌 12px 點陣）
    (str(HERE / "wqy-zenhei.ttc"), 12, 1),  # Windows / macOS：把字型檔放在 server/fonts/
    ("/usr/share/fonts/opentype/unifont/unifont.otf", 16, 0),
]
LARGE_CANDIDATES = [
    ("/usr/share/fonts/opentype/unifont/unifont.otf", 16, 0),  # GNU Unifont 16px
    (str(HERE / "unifont*.otf"), 16, 0),
    ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 16, 1),
    (str(HERE / "wqy-zenhei.ttc"), 16, 1),
]

# 5x7 點陣數字（比分、時鐘用），每列 5 bit
DIGITS = {
    "0": ["01110", "10001", "10011", "10101", "11001", "10001", "01110"],
    "1": ["00100", "01100", "00100", "00100", "00100", "00100", "01110"],
    "2": ["01110", "10001", "00001", "00010", "00100", "01000", "11111"],
    "3": ["11111", "00010", "00100", "00010", "00001", "10001", "01110"],
    "4": ["00010", "00110", "01010", "10010", "11111", "00010", "00010"],
    "5": ["11111", "10000", "11110", "00001", "00001", "10001", "01110"],
    "6": ["00110", "01000", "10000", "11110", "10001", "10001", "01110"],
    "7": ["11111", "00001", "00010", "00100", "01000", "01000", "01000"],
    "8": ["01110", "10001", "10001", "01110", "10001", "10001", "01110"],
    "9": ["01110", "10001", "10001", "01111", "00001", "00010", "01100"],
    ":": ["00000", "01100", "01100", "00000", "01100", "01100", "00000"],
    "-": ["00000", "00000", "00000", "11111", "00000", "00000", "00000"],
    " ": ["00000"] * 7,
}

# 4x7 窄數字（逐局比分用：每局只有 7px 寬，12px 字型的數字會黏在一起）
NARROW = {
    "0": [".##.", "#..#", "#..#", "#..#", "#..#", "#..#", ".##."],
    "1": [".#..", "##..", ".#..", ".#..", ".#..", ".#..", "###."],
    "2": [".##.", "#..#", "...#", "..#.", ".#..", "#...", "####"],
    "3": ["###.", "...#", "...#", ".##.", "...#", "...#", "###."],
    "4": ["..#.", ".##.", "#.#.", "#.#.", "####", "..#.", "..#."],
    "5": ["####", "#...", "###.", "...#", "...#", "#..#", ".##."],
    "6": [".##.", "#...", "#...", "###.", "#..#", "#..#", ".##."],
    "7": ["####", "...#", "..#.", "..#.", ".#..", ".#..", ".#.."],
    "8": [".##.", "#..#", "#..#", ".##.", "#..#", "#..#", ".##."],
    "9": [".##.", "#..#", "#..#", ".###", "...#", "...#", ".##."],
    "X": ["#..#", "#..#", ".##.", ".##.", ".##.", "#..#", "#..#"],
}

# 3x5 迷你點陣字（安打 H、失誤 E 的小字用）
MINI = {
    "0": ["111", "101", "101", "101", "111"],
    "1": ["010", "110", "010", "010", "111"],
    "2": ["111", "001", "111", "100", "111"],
    "3": ["111", "001", "111", "001", "111"],
    "4": ["101", "101", "111", "001", "001"],
    "5": ["111", "100", "111", "001", "111"],
    "6": ["111", "100", "111", "101", "111"],
    "7": ["111", "001", "010", "010", "010"],
    "8": ["111", "101", "111", "101", "111"],
    "9": ["111", "101", "111", "001", "111"],
    "H": ["101", "101", "111", "101", "101"],
    "E": ["111", "100", "111", "100", "111"],
    "B": ["110", "101", "110", "101", "110"],
    "S": ["011", "100", "010", "001", "110"],
    "O": ["010", "101", "101", "101", "010"],
    "R": ["110", "101", "110", "101", "101"],
    "T": ["111", "010", "010", "010", "010"],
}


def _load(candidates, override: str | None, size: int | None):
    if override:
        return ImageFont.truetype(override, size or 12)
    for pattern, sz, idx in candidates:
        for path in sorted(glob.glob(pattern)):
            if os.path.exists(path):
                return ImageFont.truetype(path, size or sz, index=idx)
    return ImageFont.load_default()


@dataclass
class Page:
    kind: str  # overview / game / idle
    hold_ms: int
    image: Image.Image
    live: bool = False  # 這頁有進行中的比賽：看板停留期間會定期重抓，比分才會即時更新
    clock_msg: str | list[str] | None = None  # 時鐘頁（idle / clock）的底列文字（多行就輪流顯示）：每次請求都用當下時間重畫，秒數才會走
    title: str = ""  # 遙控頁上顯示的名稱（總覽 1、道奇 vs 藍鳥）
    rolls: list[tuple[int, int, int, int]] = field(default_factory=list)  # 每個數字的位置 (x, y, 寬, 高)：重抓時數字變了，看板讓它滾動
    id: str = ""  # 穩定的頁面編號（ov:0、g:MLB:12345、idle、clock）：看板用它重抓同一頁、要下一頁


class Renderer:
    def __init__(self, width: int = 128, height: int = 64, fonts: dict | None = None):
        fonts = fonts or {}
        self.w, self.h = width, height
        self.small = _load(SMALL_CANDIDATES, fonts.get("small"), fonts.get("small_size"))
        self.large = _load(LARGE_CANDIDATES, fonts.get("large"), fonts.get("large_size"))
        self._ink: dict = {}

    # ---------- 基本繪圖 ----------
    def _canvas(self):
        img = Image.new("RGB", (self.w, self.h), (0, 0, 0))
        d = ImageDraw.Draw(img)
        d.fontmode = "1"  # 不要反鋸齒，LED 上才會銳利
        return img, d

    def tw(self, text: str, font) -> int:
        return int(font.getlength(text))

    def ink_w(self, text: str, font) -> int:
        """實際畫出來的右緣（點陣字型的「Q2」「OT」會比 getlength 多 1～2px，靠右對齊時會被切掉）。"""
        key = (id(font), text)
        if key not in self._ink:
            bb = font.getmask(text, mode="1").getbbox() if text else None
            off = font.getbbox(text, mode="1")[0] if text else 0
            self._ink[key] = max(self.tw(text, font), (bb[2] + off) if bb else 0)
        return self._ink[key]

    def text(self, d, xy, text, font, fill, max_w: int | None = None, anchor_right=False):
        if max_w is not None:
            while text and self.tw(text, font) > max_w:
                text = text[:-1]
        x, y = xy
        if anchor_right:
            x -= self.ink_w(text, font)
        d.text((x, y), text, font=font, fill=fill)
        return self.tw(text, font)

    def digits(self, d, x, y, s: str, scale: int, fill, right=False) -> int:
        cw = 5 * scale + scale  # 字寬 + 間距
        width = len(s) * cw - scale
        if right:
            x -= width
        for i, ch in enumerate(s):
            rows = DIGITS.get(ch, DIGITS[" "])
            for ry, row in enumerate(rows):
                for rx, bit in enumerate(row):
                    if bit == "1":
                        px, py = x + i * cw + rx * scale, y + ry * scale
                        d.rectangle([px, py, px + scale - 1, py + scale - 1], fill=fill)
        return width

    def mini(self, d, x, y, s: str, fill, right=False) -> int:
        """3x5 迷你字，每字寬 3、間距 1。"""
        width = len(s) * 4 - 1
        if right:
            x -= width
        for i, ch in enumerate(s):
            for ry, row in enumerate(MINI.get(ch, ["000"] * 5)):
                for rx, bit in enumerate(row):
                    if bit == "1":
                        d.point((x + i * 4 + rx, y + ry), fill=fill)
        return width

    def _overview_layout(self, rows) -> dict | None:
        """總覽頁的共用欄位位置；放不下就回傳 None。"""
        f = self.small
        st_w = max((self.ink_w(st, f) + 3 for *_, st, _ in rows if st), default=0)
        away_w = max((self.tw(a, f) for _, a, *_ in rows), default=0)
        home_w = max((self.tw(h, f) for _, _, h, *_ in rows), default=0)
        home_right = self.w - st_w
        lo, hi = 4 + away_w + 2, home_right - home_w - 2  # 比分可以用的範圍（左右各留 2px）
        need_l = need_r = sep_w = 0
        for _, _, _, mid, *_ in rows:
            left, sep, right = _split_mid(mid)
            if sep:
                need_l, need_r = max(need_l, self.tw(left, f)), max(need_r, self.tw(right, f))
                sep_w = max(sep_w, self.tw(sep, f))
            else:
                half = self.tw(mid, f) // 2 + 1
                need_l, need_r = max(need_l, half), max(need_r, half)
        if need_l + sep_w + need_r > hi - lo:
            return None
        sep_x = (lo + hi - (need_l + sep_w + need_r)) // 2 + need_l
        return {"home_right": home_right, "sep_x": sep_x}

    def _ov_status(self, g: Game, now: datetime, tomorrow: bool) -> tuple[str, tuple]:
        """總覽頁最右邊的狀態欄：進行中「7下」「Q3」、60 分鐘內開打「17分」；終場、延賽不顯示（整列變暗 / 中間寫延賽）。"""
        if g.state == "live":
            return g.short_status(), GREEN
        if g.state == "pre" and not tomorrow:
            mins = int((g.start - now).total_seconds() // 60)
            if 0 < mins <= 60:
                return f"{mins}分", SOFT_YELLOW
        return "", DIM

    # ---------- 色塊與大字 ----------
    def bold_w(self, s: str, scale: int = 1, gap: int = 2) -> int:
        return sum(len(BOLD[c][0]) for c in s if c in BOLD) * scale + gap * scale * max(0, len(s) - 1)

    def bold(self, d, x: int, y: int, s: str, fill, scale: int = 1, right: bool = False, gap: int = 2) -> int:
        """8x14 粗體數字。fill 可以是一個顏色，或 (上, 下) 兩個顏色的直向漸層。"""
        width = self.bold_w(s, scale, gap)
        if right:
            x -= width
        grad = isinstance(fill[0], tuple)
        for ch in s:
            rows = BOLD.get(ch)
            if rows is None:
                continue
            for ry, row in enumerate(rows):
                for k in range(scale):
                    py = y + ry * scale + k
                    c = _mix(fill[0], fill[1], (ry * scale + k) / (BOLD_H * scale - 1)) if grad else fill
                    for rx, bit in enumerate(row):
                        if bit == "#":
                            d.line([(x + rx * scale, py), (x + (rx + 1) * scale - 1, py)], fill=c)
            x += (len(rows[0]) + gap) * scale
        return width

    def narrow(self, d, x: int, y: int, s: str, fill) -> int:
        """4x7 窄數字，間距 1（「-」只有 3px 寬）。回傳寬度。"""
        x0 = x
        for ch in s:
            if ch == "-":
                d.line([(x, y + 3), (x + 2, y + 3)], fill=fill)
                x += 4
                continue
            for ry, row in enumerate(NARROW.get(ch, ["...."] * 7)):
                for rx, bit in enumerate(row):
                    if bit == "#":
                        d.point((x + rx, y + ry), fill=fill)
            x += 5
        return x - x0 - 1

    def plate(self, d, x0: int, y0: int, x1: int, y1: int, color, strong: float = 1.0, weak: float = 0.3,
              flip: bool = False):
        """隊色底板：橫向漸層，一端濃、一端淡（flip=True 時濃的在右邊），白字疊在上面才看得清楚。"""
        n = max(1, x1 - x0)
        for x in range(x0, x1 + 1):
            t = (x1 - x if flip else x - x0) / n
            d.line([(x, y0), (x, y1)], fill=_dim(color, strong + (weak - strong) * t))

    def center(self, d, cx: int, y: int, s: str, font, fill):
        self.text(d, (cx - self.ink_w(s, font) // 2, y), s, font, fill)

    def _tag(self, d, s: str, color) -> int:
        """左上角的標籤：左緣亮條＋暗色底＋白字（細字用黑字壓亮底，在 LED 上會糊掉）。回傳寬度。"""
        w = 4 + self.ink_w(s, self.small) + 2
        d.rectangle([0, 0, w - 1, 11], fill=_tint(color, 105))
        d.rectangle([0, 0, 1, 11], fill=color)
        self.text(d, (4, 0), s, self.small, WHITE)
        return w

    def _header(self, d, g: Game) -> int:
        """標題列：聯盟標籤＋賽事名稱。回傳用到的 x。"""
        x = self._tag(d, g.league, LEAGUE_COLORS.get(g.league, WHITE))
        if g.label:
            x += 4 + self.text(d, (x + 4, 0), g.label, self.small, YELLOW)
        return x

    # ---------- 頁面 ----------
    def overview(self, games: list[Game], now: datetime, page: int = 1, pages: int = 1,
                 tomorrow: bool = False) -> Image.Image:
        img, d = self._canvas()
        f = self.small
        day = now + timedelta(days=1) if tomorrow else now
        # 標題：今日 / 明日色塊＋日期
        tag = "明日" if tomorrow else "今日"
        tag_w = self._tag(d, tag, VIOLET if tomorrow else YELLOW)
        tx = tag_w + 4 + self.text(d, (tag_w + 4, 0), f"{day.month}/{day.day} {WEEKDAYS[day.weekday()]}", f, LIGHT)
        clock_w = self.text(d, (self.w - 1, 0), now.strftime("%H:%M"), f, WHITE, anchor_right=True)
        if pages > 1:  # 第幾頁：標題和時間中間的小點，目前這頁亮
            dots_w = pages * 4 - 2
            x0 = (tx + self.w - 1 - clock_w) // 2 - dots_w // 2
            for i in range(pages):
                d.rectangle([x0 + i * 4, 5, x0 + i * 4 + 1, 6], fill=WHITE if i + 1 == page else DARK)
        shown = games[: self.overview_rows]
        if any(g.extra.get("stale") for g in shown):
            d.rectangle([self.w - 2, 0, self.w - 1, 1], fill=RED)  # 有聯盟的資料太久沒更新
        rows = []
        for g in shown:
            stale = g.extra.get("stale", 0) >= 2
            if g.state == "pre":
                mid, mid_color = g.start.strftime("%H:%M"), LIGHT
            elif g.race is not None and g.state != "postponed":
                # F1：中間放領先（或冠軍）車手的代碼
                lead = g.race.drivers[0] if g.race.drivers else None
                mid = lead.code if lead else "--"
                mid_color = (lead.color if lead else WHITE) if g.state == "live" and not stale else DIM
            elif g.state == "postponed":
                mid, mid_color = "延賽", DIM
            else:
                mid = f"{g.away.score or 0}-{g.home.score or 0}"
                mid_color = WHITE if g.state == "live" and not stale else DIM
            away = g.away.name[:2] if g.race is not None else _tiny(g.away.name)  # F1 分站名取前 2 字，不撐寬整欄
            st, st_color = self._ov_status(g, now, tomorrow)
            rows.append((g, away, _tiny(g.home.name), mid, mid_color, st, st_color))
        # 固定欄位：每一列共用同一個「主隊右緣」和「比分中心」，上下才會對齊
        layout = self._overview_layout(rows)
        away_w = max((self.tw(r[1], f) for r in rows), default=0)
        home_w = max((self.tw(r[2], f) for r in rows), default=0)
        for i, (g, away, home, mid, mid_color, st, st_color) in enumerate(rows):
            y = OVERVIEW_TOP + i * OVERVIEW_ROW_H
            aw, hw = self.tw(away, f), self.tw(home, f)
            if layout:
                home_right, sx = layout["home_right"], layout["sep_x"]
            else:  # 真的放不下：退回每列各自置中
                home_right = self.w - (self.ink_w(st, f) + 3 if st else 0)
                sx = (4 + aw + home_right - hw) // 2 - self.tw(mid, f) // 2 + self.tw(_split_mid(mid)[0], f)
                away_w, home_w = aw, hw
            win_a, win_h = _winner(g)
            done = g.state in ("final", "postponed")
            # 兩隊隊色從左右兩端往中間淡出；終場只有贏的那隊保留底色
            top, bot = y + 1, y + OVERVIEW_ROW_H - 1
            d.rectangle([0, top, 1, bot], fill=LEAGUE_COLORS.get(g.league, WHITE))
            if g.race is None:
                if not done or win_a:
                    self.plate(d, 3, top, 4 + away_w, bot, plate_color(g.league, g.away.code, g.away.color), 1.0, 0.25)
                if not done or win_h:
                    self.plate(d, home_right - home_w - 1, top, home_right, bot,
                               plate_color(g.league, g.home.code, g.home.color), 1.0, 0.25, flip=True)
            self.text(d, (4, y), away, f, DIM if done and not win_a else WHITE)
            self.text(d, (home_right, y), home, f, DIM if done and not win_h else WHITE, anchor_right=True)
            left, sep, right = _split_mid(mid)
            if layout and not sep:
                sx -= self.tw(mid, f) // 2  # 「延賽」這種沒有分隔符號的，以中心對齊
            hot = _scored_side(g, now) if sep == "-" else None  # 剛得分的那一邊標黃
            self.text(d, (sx, y), left, f, YELLOW if hot == "away" else mid_color, anchor_right=True)
            sw = self.text(d, (sx, y), sep, f, DIM if sep == "-" else mid_color) if sep else 0
            self.text(d, (sx + sw, y), right, f, YELLOW if hot == "home" else mid_color)
            if st:
                self.text(d, (self.w, y), st, f, st_color, anchor_right=True)
        return img

    @property
    def overview_rows(self) -> int:
        return (self.h - OVERVIEW_TOP) // OVERVIEW_ROW_H

    def game(self, g: Game, now: datetime, tomorrow: bool = False) -> Image.Image:
        """單場頁。左邊兩塊隊色底板（隊名＋比分），右邊 40px 是狀態面板，最下面一列是補充資訊。"""
        if g.race is not None:
            return self.race(g, now, tomorrow)
        img, d = self._canvas()
        stale = g.extra.get("stale", 0)
        x = self._header(d, g)
        if g.series and self._series_mark(d, g, x + 6):
            pass  # 季後賽：右上角放系列戰比數，取代場地
        elif g.venue and x + 8 < self.w and not (g.state == "pre" and not (g.away.pitcher or g.home.pitcher)):
            self.text(d, (self.w - 1, 0), _short_venue(g.venue, self.w - x - 8, self), self.small, DIM, anchor_right=True)
        if stale:
            d.rectangle([self.w - 2, 0, self.w - 1, 1], fill=RED)  # 資料太久沒更新

        win_a, win_h = _winner(g)
        hot = _scored_side(g, now)
        live_bb = g.state == "live" and g.is_baseball
        for t, y, win, lose, side, batting in (
            (g.away, SLAB_Y[0], win_a, win_h, "away", live_bb and g.top is True),
            (g.home, SLAB_Y[1], win_h, win_a, "home", live_bb and g.top is False),
        ):
            self._slab(d, g, t, y, lose, hot == side, batting, stale >= 2)

        # 右邊的狀態面板
        if stale >= 2 and g.state == "live":
            self.center(d, PANEL_CX, 19, "資料", self.small, RED)
            self.center(d, PANEL_CX, 32, "延遲", self.small, RED)
        elif live_bb:
            self._panel_baseball(d, g)
        elif g.state == "live":
            self._panel_hoops(d, g)
        elif g.state == "pre":
            self._panel_pre(d, g, now, tomorrow)
        else:
            self._panel_done(d, g, win_a, win_h)

        # 最下面一列
        if g.state == "pre":
            self._pre_row(d, g)
        elif live_bb:
            self._matchup_row(d, g)
        elif g.is_baseball and g.state == "final":
            self._final_row(d, g, FOOT_Y, status="" if g.inning in (None, 9) else f"{g.inning}局")
        elif g.state in ("live", "final"):
            self._hoops_row(d, g)
        return img

    def score_rolls(self, g: Game) -> list[tuple[int, int, int, int]]:
        """單場頁兩隊比分每一位數的位置：比賽中得分時，看板讓變了的數字往上滾。"""
        if g.state != "live" or g.race is not None:
            return []
        places = 2 if g.is_baseball else 3  # 棒球百位數的位置是 H / E 小字
        return [(SLAB_W - 10 - 10 * k, y, 10, SLAB_H) for y in SLAB_Y for k in range(places)]

    def clock_rolls(self) -> list[tuple[int, int, int, int]]:
        """時鐘頁「時:分」四個數字的位置。"""
        cw = self.bold_w("00:00", 2)
        if cw + 6 + self.bold_w("00") > self.w:
            return []
        x = (self.w - cw - 6 - self.bold_w("00")) // 2
        return [(x + dx, 2, 16, BOLD_H * 2) for dx in (0, 20, 48, 68)]

    def _slab(self, d, g: Game, t: TeamLine, y: int, lose: bool, hot: bool, batting: bool, stale: bool):
        """一隊的底板：左緣亮色條＋隊色漸層＋隊名，右端是比分。"""
        y1 = y + SLAB_H - 1
        if lose:
            self.plate(d, 0, y, SLAB_W - 1, y1, (44, 44, 48), 1.0, 0.4)
            d.rectangle([0, y, 2, y1], fill=tuple(c // 2 for c in t.color))
        else:
            self.plate(d, 0, y, SLAB_W - 1, y1, plate_color(g.league, t.code, t.color))
            d.rectangle([0, y, 2, y1], fill=t.color)
        self.text(d, (4, y), t.name, self.large, DIM if lose else WHITE, max_w=48 if t.score is not None else 78)
        if g.state in ("pre", "postponed") or t.score is None:
            return
        s = str(t.score)
        color = DIM if lose or stale else WHITE
        if hot:  # 剛得分：比分反白成黃底黑字
            d.rectangle([SLAB_W - 3 - self.bold_w(s), y, SLAB_W - 1, y1], fill=YELLOW)
            color = (0, 0, 0)
        self.bold(d, SLAB_W - 1, y + 2, s, color, right=True)
        if g.is_baseball and t.hits is not None:
            # 安打 H、失誤 E：兩行小字，固定放在兩位數比分的左邊，上下兩隊才會對齊
            num = DIM if lose else LIGHT
            for dy, letter, n in ((3, "H", t.hits), (10, "E", t.errors or 0)):
                self.mini(d, RHE_X, y + dy, letter, DIM)
                self.mini(d, RHE_X + 11, y + dy, str(n), num, right=True)
        if batting:  # 進攻方：底板下緣一條黃線
            d.line([(3, y1), (SLAB_W - 1, y1)], fill=YELLOW)

    # ---------- 右邊的狀態面板 ----------
    def _panel_baseball(self, d, g: Game):
        """壘包大圖示；下面是局數、好壞球數和出局燈。"""
        if g.bases is not None:
            for on, (bx, by) in zip(g.bases, ((PANEL_CX + 10, 28), (PANEL_CX, 18), (PANEL_CX - 10, 28))):
                poly = [(bx, by - 6), (bx + 6, by), (bx, by + 6), (bx - 6, by)]
                d.polygon(poly, fill=YELLOW if on else (34, 34, 38), outline=YELLOW if on else (90, 90, 96))
        y = 36
        if g.inning:
            half = "上" if g.top else "下"
            if g.inning < 10:
                self.bold(d, PANEL_X, y, str(g.inning), GREEN)
                self.text(d, (PANEL_X + 10, y + 1), half, self.small, GREEN)
            else:
                self.text(d, (PANEL_X - 1, y + 1), f"{g.inning}{half}", self.small, GREEN)
        else:
            self.text(d, (PANEL_X, y + 1), g.status_text(), self.small, GREEN, max_w=self.w - PANEL_X)
            return
        if g.balls is not None or g.strikes is not None:  # 好球數 / 壞球數：綠 = 壞球，黃 = 好球
            cx = self.w - 13
            self.narrow(d, cx, y, str(g.balls or 0), GREEN)
            self.narrow(d, cx + 5, y, "-", DIM)
            self.narrow(d, cx + 9, y, str(g.strikes or 0), YELLOW)
        if g.outs is not None:
            for i in range(2):
                ox = self.w - 11 + i * 6
                on = i < g.outs
                d.rectangle([ox, y + 10, ox + 3, y + 13], fill=RED if on else None, outline=RED if on else (70, 70, 70))

    def _panel_hoops(self, d, g: Game):
        """節次、剩餘時間；下面四格是四節的進度。"""
        n = g.period
        if not n:
            self.center(d, PANEL_CX, 25, g.status_text(), self.small, GREEN)
            return
        q = f"Q{n}" if n <= 4 else ("OT" if n == 5 else f"{n - 4}OT")
        self.center(d, PANEL_CX, 12, q, self.large, GREEN)
        if g.clock:
            self.center(d, PANEL_CX, 29, g.clock, self.small, WHITE)
        left = events_clock(g.clock)
        length = 300 if n > 4 else (720 if g.league == "NBA" else 600)
        for i in range(4):
            x = PANEL_X + i * 10
            d.rectangle([x, 46, x + 8, 48], fill=(40, 40, 44))
            if i + 1 < n:
                part = 1.0
            elif i + 1 == n:
                part = 1.0 if g.clock in ("中場", "節末") else (1 - min(1.0, left / length) if left is not None else 0.5)
            else:
                part = 0.0
            if part > 0:
                d.rectangle([x, 46, x + max(0, round(9 * part) - 1), 48], fill=GREEN)

    def _panel_pre(self, d, g: Game, now: datetime, tomorrow: bool):
        """大字開打時間；下面是倒數，或「今日」「明日」。"""
        s = g.start.strftime("%H:%M")
        self.bold(d, self.w - 1, 17, s, YELLOW, right=True, gap=1)
        mins = int((g.start - now).total_seconds() // 60)
        hint = ""
        if not tomorrow and 0 < mins < 180:  # 面板只有 40px 寬：一小時以上寫「2:05後」
            hint = f"{mins}分後" if mins < 60 else f"{mins // 60}:{mins % 60:02d}後"
        self.center(d, PANEL_CX, 35, hint or ("明日" if tomorrow else "今日"), self.small,
                    GREEN if hint else (VIOLET if tomorrow else LIGHT))

    def _panel_done(self, d, g: Game, win_a: bool, win_h: bool):
        if g.state == "postponed":
            self.center(d, PANEL_CX, 23, g.status_text()[:2], self.large, RED)
            return
        self.center(d, PANEL_CX, 14, "終場", self.large, LIGHT)
        w = g.away if win_a else (g.home if win_h else None)
        if w is not None:
            self.center(d, PANEL_CX, 35, _tiny(w.name)[:2] + "勝", self.small, w.color)
        elif g.away.score is not None:
            self.center(d, PANEL_CX, 35, "和局", self.small, LIGHT)

    # ---------- 最下面一列 ----------
    def _pre_row(self, d, g: Game):
        """未開打：棒球是兩隊先發投手（左客右主），其他是場地。"""
        f, a, h = self.small, g.away.pitcher or "", g.home.pitcher or ""
        if not (a or h):
            if g.venue:
                self.text(d, (1, FOOT_Y), _short_venue(g.venue, self.w - 2, self), f, DIM)
            return
        a, h = a or "未定", h or "未定"
        aw = self.text(d, (1, FOOT_Y), a, f, g.away.color, max_w=60)
        while self.tw(h, f) > 60:
            h = h[:-1]
        hw = self.tw(h, f)
        self.text(d, (self.w - 1, FOOT_Y), h, f, g.home.color, anchor_right=True)
        for word in ("先發投手", "先發", "-"):
            if aw + hw + self.tw(word, f) + 10 <= self.w:
                self.center(d, (1 + aw + self.w - 1 - hw) // 2, FOOT_Y, word, f, DIM)
                break

    def _matchup_row(self, d, g: Game):
        """棒球比賽中：左邊投手、右邊打者。換局時兩個都沒有，改放場地。"""
        f = self.small
        if not (g.pitcher_now or g.batter):
            if g.venue:
                self.text(d, (1, FOOT_Y), _short_venue(g.venue, self.w - 2, self), f, DIM)
            return
        p, b = g.pitcher_now, g.batter
        pad = 13  # 「投」「打」小標的寬度；兩個名字都很長時拿掉小標（黃字、黃線那邊就是打者）
        if self.tw(p, f) + self.tw(b, f) + pad * (bool(p) + bool(b)) + 4 > self.w:
            pad = 0
        while self.tw(p, f) + self.tw(b, f) + 4 > self.w:  # 還是放不下：縮比較長的那個名字
            if self.tw(p, f) >= self.tw(b, f):
                p = p[:-1]
            else:
                b = b[:-1]
        if p:
            if pad:
                self.text(d, (0, FOOT_Y), "投", f, DIM)
            self.text(d, (pad, FOOT_Y), p, f, LIGHT)
        if b:
            x = self.w - self.ink_w(b, f)
            self.text(d, (x, FOOT_Y), b, f, YELLOW)
            if pad:
                self.text(d, (x - pad, FOOT_Y), "打", f, DIM)

    def _hoops_row(self, d, g: Game):
        """籃球：各節比分（那一節贏的隊用隊色），最下緣是兩隊得分的拔河條。"""
        a, h = g.away.score or 0, g.home.score or 0
        ca, ch = _pair_colors(g)
        if g.periods:
            shown = g.periods[-4:]
            for i, (pa, ph) in enumerate(shown):
                x = i * 32 + 4
                x += self.narrow(d, x, FOOT_Y + 1, str(pa), ca if pa > ph else DIM) + 1
                x += self.narrow(d, x, FOOT_Y + 1, "-", DARK) + 1
                self.narrow(d, x, FOOT_Y + 1, str(ph), ch if ph > pa else DIM)
        elif a + h:  # 沒有各節比分的聯盟（TPBL、PLG）：寫領先幾分
            t, c = (g.away, ca) if a > h else (g.home, ch)
            if a == h:
                self.text(d, (1, FOOT_Y - 1), "平手", self.small, LIGHT)
            else:
                x = 1 + self.text(d, (1, FOOT_Y - 1), t.name, self.small, c) + 4
                verb = "贏" if g.state == "final" else "領先"
                self.text(d, (x, FOOT_Y - 1), f"{verb} {abs(a - h)} 分", self.small, LIGHT)
        if a + h:
            # 籃球兩隊得分很接近，照比例畫幾乎都在正中間：把差距放大，領先 20 分就到底
            cut = self.w // 2 + max(-1.0, min(1.0, (a - h) / 20)) * (self.w // 2 - 6)
            k = 0.45 if g.state == "final" else 1
            d.rectangle([0, 62, int(cut) - 2, 63], fill=tuple(int(c * k) for c in ca))
            d.rectangle([int(cut) + 1, 62, self.w - 1, 63], fill=tuple(int(c * k) for c in ch))

    def _final_row(self, d, g: Game, y: int, status: str | None = None):
        """終場的底列：棒球補勝投 / 敗投，籃球補最後一節比分，放得下才放。"""
        parts: list[tuple[str, str]] = []
        if g.is_baseball:
            parts = [(k, v) for k, v in (("勝", g.win_pitcher), ("敗", g.lose_pitcher)) if v]
        elif g.periods:
            n = len(g.periods)
            a, h = g.periods[-1]
            parts = [(f"Q{n}" if n <= 4 else ("OT" if n == 5 else f"{n - 4}OT"), f"{a}-{h}")]
        x = 1
        if status is None:
            status = "終場"
        if status:
            x += self.text(d, (x, y), status, self.small, DIM) + 6
        result = g.series_result()  # 系列戰分出勝負：「道奇奪冠」
        if result and x + self.tw(result, self.small) <= self.w:
            x += self.text(d, (x, y), result, self.small, YELLOW) + 6
        for label, value in parts:
            if x + self.tw(label, self.small) + 2 + self.tw(value, self.small) > self.w:
                break
            x += self.text(d, (x, y), label, self.small, DIM) + 2
            x += self.text(d, (x, y), value, self.small, LIGHT) + 6

    def _series_mark(self, d, g: Game, min_x: int) -> bool:
        """右上角的系列戰比數「系列 3-2」：客隊勝場用客隊顏色、主隊用主隊顏色（和比分一樣客左主右）。放不下回傳 False。"""
        a, h = (str(n) for n in g.series)  # type: ignore[union-attr]
        f = self.small
        for prefix in ("系列", ""):
            w = (self.tw(prefix, f) + 2 if prefix else 0) + self.tw(a, f) + self.tw("-", f) + self.ink_w(h, f)
            x = self.w - 1 - w
            if x < min_x:
                continue
            if prefix:
                x += self.text(d, (x, 0), prefix, f, DIM) + 2
            x += self.text(d, (x, 0), a, f, g.away.color)
            x += self.text(d, (x, 0), "-", f, DIM)
            self.text(d, (x, 0), h, f, g.home.color)
            return True
        return False

    # ---------- 終場摘要 ----------
    def has_summary(self, g: Game) -> bool:
        return g.state == "final" and g.race is None and bool(g.innings if g.is_baseball else g.periods)

    def summary(self, g: Game) -> Image.Image:
        """終場摘要頁：棒球是逐局比分（最多顯示最後 9 局）＋ R H E，籃球是各節比分＋得分王。"""
        img, d = self._canvas()
        x = self._header(d, g)
        status = g.status_text()
        if x + 6 + self.tw(status, self.small) <= self.w:
            self.text(d, (self.w - 1, 0), status, self.small, DIM, anchor_right=True)
        if g.is_baseball:
            self._line_score(d, g)
            self._final_row(d, g, 51)
        else:
            self._period_score(d, g)
            self._leaders_row(d, g, 51)
        return img

    def _team_cells(self, d, g: Game, y0: int, name_w: int = 24):
        """摘要頁左邊兩列隊名（輸的那隊變暗），回傳 [(TeamLine, y, 這隊贏了嗎)]。"""
        win_a, win_h = _winner(g)
        out = []
        for row, (t, win, lose) in enumerate(((g.away, win_a, win_h), (g.home, win_h, win_a))):
            y = y0 + row * 14
            c = (44, 44, 48) if lose else plate_color(g.league, t.code, t.color)
            self.plate(d, 0, y, self.w - 1, y + 12, c, 1.0, 0.35)
            d.rectangle([0, y, 1, y + 12], fill=tuple(v // 2 for v in t.color) if lose else t.color)
            self.text(d, (3, y), t.name, self.small, DIM if lose else WHITE, max_w=name_w)
            out.append((t, y, win))
        return out

    def _cell(self, d, cx: int, y: int, s: str, fill):
        """以 cx 為中心畫一格數字（12px 字型）。"""
        self.text(d, (cx - self.tw(s, self.small) // 2, y), s, self.small, fill)

    def _inning_cell(self, d, cx: int, y: int, s: str, fill):
        """逐局比分的一格：一位數用 4x7 窄數字，兩位數改用 3x5 迷你字才塞得進 7px。"""
        if len(s) == 1 and s in NARROW:
            for ry, row in enumerate(NARROW[s]):
                for rx, bit in enumerate(row):
                    if bit == "#":
                        d.point((cx - 2 + rx, y + 3 + ry), fill=fill)
        else:
            self.mini(d, cx - (len(s) * 4 - 1) // 2, y + 4, s, fill)

    def _line_score(self, d, g: Game):
        x0, cw = 28, 7  # 逐局欄：從 x=28 開始，每局 7px
        rx = x0 + 9 * cw + 1  # R H E 三欄，每欄 12px
        start = max(0, len(g.innings) - 9)
        shown = g.innings[start:]
        last = len(g.innings) - 1
        for i in range(len(shown)):
            n = str(start + i + 1)
            self.mini(d, x0 + i * cw + 3 - (len(n) * 4 - 1) // 2, 14, n, DIM)
        for k, letter in enumerate("RHE"):
            self.mini(d, rx + k * 12 + 5, 14, letter, DIM)
        d.line([(rx - 2, 14), (rx - 2, 46)], fill=DARK)
        for side, (t, y, win) in enumerate(self._team_cells(d, g, 21)):
            for i, inn in enumerate(shown):
                runs = inn[side]
                if runs is None:
                    # 主隊最後一局不用打：X
                    if side == 1 and start + i == last and g.state == "final":
                        self._inning_cell(d, x0 + i * cw + 3, y, "X", DIM)
                    continue
                self._inning_cell(d, x0 + i * cw + 3, y, str(runs), LIGHT if runs else DIM)
            self._cell(d, rx + 6, y, str(t.score if t.score is not None else ""), WHITE if win else LIGHT)
            for k, n in ((1, t.hits), (2, t.errors)):
                if n is not None:
                    self._cell(d, rx + k * 12 + 6, y, str(n), DIM)

    def _period_score(self, d, g: Game):
        x0, x1 = 28, 100  # 各節欄的範圍，右邊 100～127 放總分
        periods = g.periods[-6:]  # 延長太多次時只顯示最後 6 節
        first = len(g.periods) - len(periods)
        cw = min(18, (x1 - x0) // max(1, len(periods)))
        for i in range(len(periods)):
            n = first + i + 1
            lab = str(n) if n <= 4 else ("OT" if n == 5 else f"{n - 4}OT")
            self.mini(d, x0 + i * cw + cw // 2 - (len(lab) * 4 - 1) // 2, 14, lab, DIM)
        d.line([(x1 + 1, 14), (x1 + 1, 46)], fill=DARK)
        for side, (t, y, win) in enumerate(self._team_cells(d, g, 21)):
            for i, p in enumerate(periods):
                self._cell(d, x0 + i * cw + cw // 2, y, str(p[side]), LIGHT)
            total = str(t.score if t.score is not None else sum(p[side] for p in g.periods))
            self.text(d, (self.w - 1, y), total, self.small, WHITE if win else DIM, anchor_right=True)

    def _leaders_row(self, d, g: Game, y: int):
        """籃球摘要頁底列：兩隊得分王「Curry 38」（左客右主）；沒有資料就顯示一般的終場列。"""
        if len(g.leaders) != 2:
            self._final_row(d, g, y)
            return
        half = (self.w - 6) // 2
        for (name, pts), t, right in ((g.leaders[0], g.away, False), (g.leaders[1], g.home, True)):
            num = f" {pts}"
            room = half - self.tw(num, self.small)
            while name and self.tw(name, self.small) > room:
                name = name[:-1]
            label = name + num
            if right:
                self.text(d, (self.w - 1, y), label, self.small, t.color, anchor_right=True)
            else:
                self.text(d, (1, y), label, self.small, t.color)

    def race(self, g: Game, now: datetime, tomorrow: bool = False) -> Image.Image:
        """F1 單場頁：分站、賽段、前三名（名次色塊、車手代碼、車隊或時間差），最下緣是圈數進度條。"""
        img, d = self._canvas()
        r, f = g.race, self.small
        x = self._tag(d, "F1", LEAGUE_COLORS["F1"])
        sw = self.tw(r.session, f)
        self.text(d, (x + 4, 0), r.gp, f, YELLOW, max_w=self.w - x - 10 - sw)
        self.text(d, (self.w - 1, 0), r.session, f, WHITE, anchor_right=True)

        rows = r.drivers[:3]
        for i, drv in enumerate(rows):
            y = 13 + i * 12
            self.plate(d, 0, y, self.w - 1, y + 10, _tint(drv.color), 1.0, 0.12)
            d.rectangle([0, y, 2, y + 10], fill=drv.color)
            podium = g.state == "final" and r.session in ("正賽", "衝刺賽") and i == 0
            self.narrow(d, 6, y + 2, str(drv.pos), YELLOW if podium else WHITE)
            self.text(d, (16, y - 1), drv.code, f, WHITE)
            self.text(d, (self.w - 2, y - 1), drv.gap or drv.team, f, LIGHT, anchor_right=True)
        if not rows:
            msg = "名次開始後顯示" if g.state != "final" else "沒有名次資料"
            self.center(d, self.w // 2, 25, msg, f, DIM)

        y = 49
        color = GREEN if g.state == "live" else (YELLOW if g.state == "pre" else DIM)
        status = g.status_text()
        if tomorrow and g.state == "pre":
            status = "明日 " + status
        self.text(d, (1, y), status, f, color)
        if g.state == "pre" and not tomorrow:
            mins = int((g.start - now).total_seconds() // 60)
            if 0 < mins < 24 * 60:
                hint = f"{mins}分後" if mins < 60 else f"{mins // 60}時{mins % 60:02d}分後"
                self.text(d, (self.w - 1, y), hint, f, DIM, anchor_right=True)
        if g.state == "live" and r.lap and r.laps:  # 圈數進度，終點是方格旗
            d.rectangle([0, 62, self.w - 1, 63], fill=(40, 40, 44))
            d.rectangle([0, 62, max(1, round((self.w - 8) * min(1.0, r.lap / r.laps))), 63], fill=GREEN)
            for k in range(6):
                for j in range(2):
                    d.point((self.w - 6 + k, 62 + j), fill=WHITE if (k + j) % 2 == 0 else (0, 0, 0))
        return img

    def idle(self, now: datetime, note: str = "", msg: str | None = None, climate: str = "") -> Image.Image:
        """大時鐘＋日期。climate 是室內溫濕度（「24.3° 58%」），有的話放在日期右邊。msg 指定底列文字（時鐘插播用）；沒指定時顯示 note 或「今日沒有追蹤的比賽」。

        時間的漸層顏色跟著一天的時段慢慢變（清晨粉橘、白天天藍、傍晚橘紅、深夜靛紫），下面的細條是這一分鐘的秒數。
        """
        img, d = self._canvas()
        hhmm = now.strftime("%H:%M")
        sky = _sky(now)
        scale = 2 if self.bold_w(hhmm, 2) + 6 + self.bold_w("00") <= self.w else 1
        cw, ss = self.bold_w(hhmm, scale), now.strftime("%S")
        sw = self.bold_w(ss)
        total = cw + 6 + sw
        if total <= self.w:
            x = (self.w - total) // 2
            self.bold(d, x, 2, hhmm, sky, scale)
            self.bold(d, x + cw + 6, 2 + BOLD_H * (scale - 1), ss, _mix(sky[1], (0, 0, 0), 0.25))
        else:  # 太窄放不下秒數：只顯示時:分
            x, total = (self.w - cw) // 2, cw
            self.bold(d, x, 2, hhmm, sky, scale)
        y = 2 + BOLD_H * scale + 3
        d.line([(x, y), (x + total - 1, y)], fill=(40, 40, 46))
        d.line([(x, y), (x + round((total - 1) * now.second / 59), y)], fill=sky[1])
        if climate and self.w >= 128:
            date = f"{now.month}/{now.day} 週{WEEKDAYS[now.weekday()]}"
            gap = 8
            dx = (self.w - self.tw(date, self.small) - gap - self.ink_w(climate, self.small)) // 2
            dx += self.text(d, (dx, y + 2), date, self.small, LIGHT) + gap
            self.text(d, (dx, y + 2), climate, self.small, _mix(sky[1], WHITE, 0.3))
        else:
            self.center(d, self.w // 2, y + 2, f"{now.month}月{now.day}日 週{WEEKDAYS[now.weekday()]}", self.small, LIGHT)
        msg = (note or "今日沒有追蹤的比賽") if msg is None else msg
        self.text(d, ((self.w - min(self.tw(msg, self.small), self.w)) // 2, self.h - 14), msg, self.small, DIM, max_w=self.w)
        return img

    # ---------- 輸出 ----------
    @staticmethod
    def rgb565(img: Image.Image) -> bytes:
        """RGB565 little-endian，ESP32 直接 memcpy 就能用。"""
        rgb = img.convert("RGB").tobytes()
        out = bytearray(len(rgb) // 3 * 2)
        for i in range(0, len(rgb) // 3):
            r, g, b = rgb[i * 3], rgb[i * 3 + 1], rgb[i * 3 + 2]
            v = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
            out[i * 2] = v & 0xFF
            out[i * 2 + 1] = v >> 8
        return bytes(out)

    @staticmethod
    def led_preview(img: Image.Image, pitch: int = 6) -> Image.Image:
        """模擬 LED 點陣的放大圖，方便沒有硬體時先看效果。"""
        w, h = img.size
        out = Image.new("RGB", (w * pitch, h * pitch), (12, 12, 12))
        d = ImageDraw.Draw(out)
        px = img.load()
        for y in range(h):
            for x in range(w):
                c = px[x, y]
                if c == (0, 0, 0):
                    c = (28, 28, 28)
                d.ellipse([x * pitch + 1, y * pitch + 1, x * pitch + pitch - 2, y * pitch + pitch - 2], fill=c)
        return out


def _pair_colors(g: Game):
    """拔河條用的兩隊顏色：主色太像（勇士、湖人都是金黃）時，其中一隊改用底板的第二代表色。"""
    a, h = g.away.color, g.home.color

    def far(x, y):
        return sum(abs(i - j) for i, j in zip(x, y)) >= 150

    if far(a, h):
        return a, h
    h2, a2 = (plate_color(g.league, t.code, t.color, 230) for t in (g.home, g.away))
    if far(a, h2):
        return a, h2
    return (a2, h) if far(a2, h) else (a, LIGHT)


def _mix(a, b, t: float):
    return tuple(int(x + (y - x) * t) for x, y in zip(a, b))


def _light(v: float) -> float:
    """色碼 0-255 → LED 實際光量 0-1（CIE 1931，和韌體 panelBrightness() 同一條曲線）。"""
    lum = v * 100 / 255
    return lum / 903.3 if lum <= 8 else ((lum + 16) / 116) ** 3


def _code(y: float) -> int:
    lum = y * 903.3 if y <= 8 / 903.3 else 116 * y ** (1 / 3) - 16
    return max(0, min(255, round(lum * 2.55)))


def _dim(rgb, k: float):
    """調暗到 k 倍但不變色：三個顏色的「光量」一起等比例縮小。直接把色碼乘 k，暗的時候會偏色（紅變紫、紫變藍）。"""
    m = max(rgb)
    if not m or k <= 0:
        return (0, 0, 0)
    s = _light(m * k) / _light(m)
    return tuple(_code(_light(c) * s) for c in rgb)


def _tint(rgb, peak: int = 120):
    """把顏色等比例調到最亮通道 = peak：當底板用，亮度一致，不會搶過上面的白字。"""
    m = max(rgb) or 1
    return tuple(int(c * peak / m) for c in rgb)


# 一天的天色：(幾點, 上緣顏色, 下緣顏色)，中間的時間用內插
SKY = [
    (0, (120, 110, 255), (70, 80, 220)), (5, (140, 120, 255), (255, 130, 170)), (7, (255, 170, 190), (255, 200, 90)),
    (10, (255, 255, 255), (110, 200, 255)), (15, (255, 255, 255), (110, 200, 255)), (17.5, (255, 210, 110), (255, 100, 90)),
    (19, (255, 130, 160), (150, 100, 255)), (22, (150, 170, 255), (100, 100, 255)), (24, (120, 110, 255), (70, 80, 220)),
]


def _sky(now: datetime):
    h = now.hour + now.minute / 60
    for (h0, a0, b0), (h1, a1, b1) in zip(SKY, SKY[1:]):
        if h0 <= h <= h1:
            t = (h - h0) / (h1 - h0)
            return _mix(a0, a1, t), _mix(b0, b1, t)
    return SKY[0][1], SKY[0][2]


def _countdown(g: Game, now: datetime) -> str:
    """開打前 3 小時內：「16分後」「2時59分後」。"""
    mins = int((g.start - now).total_seconds() // 60)
    if not 0 < mins < 180:
        return ""
    return f"{mins}分後" if mins < 60 else f"{mins // 60}時{mins % 60:02d}分後"


def _scored_side(g: Game, now: datetime) -> str | None:
    """剛得分（15 秒內）的那一隊："away" / "home"；沒有就是 None。"""
    ev = g.extra.get("scored")
    if g.state != "live" or not ev or now.timestamp() - ev["at"] >= HIGHLIGHT_SECONDS:
        return None
    return ev["side"] if ev["side"] in ("away", "home") else None


def _winner(g: Game) -> tuple[bool, bool]:
    if g.state != "final" or g.away.score is None or g.home.score is None:
        return False, False
    return g.away.score > g.home.score, g.home.score > g.away.score


def _split_mid(mid: str) -> tuple[str, str, str]:
    """把「88-91」「19:05」拆成左、分隔符號、右；「延賽」沒有分隔符號。"""
    for sep in ("-", ":"):
        if sep in mid:
            return mid.partition(sep)
    return "", "", mid


def _tiny(name: str) -> str:
    return name[:2] if len(name) > 3 else name


VENUE_SUFFIXES = ("棒球場", "體育館", "球場", " Stadium", " Field", " Park", " Arena", " Center")


def _short_venue(v: str, max_w: int, r: Renderer) -> str:
    """場地名稱放得下就顯示，太長先去掉「棒球場」之類的字尾，還是太長就不顯示。"""
    if r.tw(v, r.small) <= max_w:
        return v
    for suffix in VENUE_SUFFIXES:
        if v.endswith(suffix):
            v = v[: -len(suffix)]
            break
    return v if r.tw(v, r.small) <= max_w else ""
