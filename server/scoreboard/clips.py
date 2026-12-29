"""全螢幕動畫：全壘打、絕殺。伺服器先把每一格畫好、壓縮成一包，看板下載到 PSRAM 再自己播，所以很順。

- 每次看板來抓畫面，有動畫等著播就在回應標頭帶 X-Clip-Id；看板向 /clip.bin?id=編號 下載
- 內容是 zlib 壓縮的 RGB888 畫面，一格接一格；格數、每格毫秒數在回應標頭
- 要改動畫或加新的，只改這個檔案，不用重新燒錄韌體
"""

from __future__ import annotations

import math
import random
import time
import zlib
from collections.abc import Callable

from PIL import Image, ImageDraw

from .config import Config
from .render import WHITE, YELLOW, Renderer, _mix
from .settings import _clips_mode

STEP_MS = 40  # 每秒 25 格
PENDING_SECONDS = 60  # 事件發生後多久內，看板來抓都還會播


class Clips:
    def __init__(self, cfg: Config, renderer: Renderer):
        self.cfg = cfg
        self.r = renderer
        self._items: dict[str, dict] = {}

    @property
    def conf(self) -> dict:
        return self.cfg.raw.get("animation") or {}

    def wants(self, g, team) -> bool:
        """這隊的事件要不要播：clips = favorites（只有主隊）/ all（所有比賽）/ off。"""
        mode = _clips_mode(self.conf.get("clips"))
        if mode == "all":
            return True
        return mode == "favorites" and self.cfg.favorite(team.code, team.name, team.full, league=g.league)

    def push(self, kind: str, g, team, who: str = "", test: bool = False) -> str | None:
        if not test and not self.wants(g, team):
            return None
        now = time.time()
        self._items = {k: v for k, v in self._items.items() if now - v["at"] < 600}
        cid = f"{kind}-{int(now * 1000)}"
        score = f"{g.away.score or 0}-{g.home.score or 0}"
        self._items[cid] = {"kind": kind, "team": team.name, "color": team.color, "who": who, "score": score,
                            "at": now, "done": False}
        return cid

    def pending(self) -> str | None:
        now = time.time()
        for cid, c in self._items.items():
            if not c["done"] and now - c["at"] < PENDING_SECONDS:
                return cid
        return None

    def headers(self) -> dict[str, str]:
        cid = self.pending()
        return {"X-Clip-Id": cid} if cid else {}

    def frames(self, cid: str) -> list[Image.Image] | None:
        c = self._items.get(cid)
        return KINDS[c["kind"]](self.r, c) if c else None

    def payload(self, cid: str) -> tuple[bytes, dict[str, str]] | None:
        """看板下載：壓縮後的內容和標頭。下載過就不再通知。"""
        frames = self.frames(cid)
        if not frames:
            return None
        self._items[cid]["done"] = True
        raw = b"".join(f.tobytes() for f in frames)
        return zlib.compress(raw, 6), {"X-Clip-Frames": str(len(frames)), "X-Clip-Step-Ms": str(STEP_MS)}


# ---------- 畫面 ----------


def _big(r: Renderer, text: str, scale: int = 2) -> Image.Image:
    """16px 大字放大成遮罩（"1" 模式）。"""
    x0, y0, x1, y1 = r.large.getbbox(text, mode="1")
    m = Image.new("1", (x1 - x0, y1 - y0), 0)
    d = ImageDraw.Draw(m)
    d.fontmode = "1"
    d.text((-x0, -y0), text, font=r.large, fill=1)
    return m.resize((m.width * scale, m.height * scale), Image.NEAREST)


def _shine(size: tuple[int, int], color, t: float) -> Image.Image:
    """大字的填色：隊色往下漸亮，一道白光斜斜掃過去。"""
    w, h = size
    img = Image.new("RGB", size)
    px = img.load()
    band = -20 + (w + h + 40) * t
    for y in range(h):
        base = _mix(_mix(color, WHITE, 0.55), color, y / max(1, h - 1))
        for x in range(w):
            k = max(0.0, 1 - abs(x + y - band) / 9)
            px[x, y] = _mix(base, WHITE, k) if k else base
    return img


class _Sparks:
    """煙火：在 start 那一格炸開，火花往外飛、受重力下墜、慢慢變暗。"""

    def __init__(self, rnd: random.Random, x: float, y: float, start: int, color, n: int = 30, life: int = 20):
        self.start, self.life, self.color = start, life, color
        self.parts = []
        for i in range(n):
            a = 2 * math.pi * i / n + rnd.uniform(-0.15, 0.15)
            v = rnd.uniform(1.0, 2.4)
            self.parts.append((x, y, math.cos(a) * v, math.sin(a) * v))

    def draw(self, img: Image.Image, i: int):
        t = i - self.start
        if not 0 <= t < self.life:
            return
        px = img.load()
        fade = 1 - t / self.life
        c = _mix((0, 0, 0), _mix(self.color, WHITE, max(0.0, 0.8 - t / 5)), fade)
        for x, y, vx, vy in self.parts:
            drag = (1 - 0.9 ** t) / 0.1
            px_, py_ = int(x + vx * drag), int(y + vy * drag + 0.03 * t * t)
            if 0 <= px_ < img.width and 0 <= py_ < img.height:
                px[px_, py_] = tuple(max(a, b) for a, b in zip(px[px_, py_], c))


def _caption(r: Renderer, d, text: str, y: int, color):
    while text and r.tw(text, r.small) > r.w - 2:
        text = text[:-1]
    r.center(d, r.w // 2, y, text, r.small, color)


def homerun(r: Renderer, c: dict) -> list[Image.Image]:
    """球從左下飛出夜空的全壘打牆 → 隊色閃光 → 「全壘打」大字加煙火，底下是打者和比分。"""
    rnd = random.Random(c["who"] + c["score"])
    w, h, color = r.w, r.h, c["color"]
    stars = [(rnd.randrange(w), rnd.randrange(h - 22), rnd.random()) for _ in range(26)]
    out: list[Image.Image] = []
    fly = 26
    path = [(4 + (w + 4) * (i / fly), h - 14 - 104 * (i / fly) * (1 - 0.52 * i / fly)) for i in range(fly + 1)]
    for i in range(fly):
        img, d = r._canvas()
        for x, y, p in stars:
            v = int(60 + 60 * math.sin(i / 3 + p * 6))
            d.point((x, y), fill=(v, v, v + 20))
        d.rectangle([0, h - 9, w - 1, h - 1], fill=(8, 52, 20))  # 外野草皮和全壘打牆
        d.rectangle([w - 46, h - 17, w - 1, h - 10], fill=(18, 44, 96))
        d.line([(w - 46, h - 18), (w - 1, h - 18)], fill=YELLOW)
        for k in range(12, 0, -1):  # 尾巴
            if i - k * 0.5 >= 0:
                j = i - k * 0.5
                a, b = path[int(j)], path[min(fly, int(j) + 1)]
                f = j - int(j)
                x, y = a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f
                d.point((int(x) + 1, int(y) + 1), fill=_mix(YELLOW, (60, 10, 0), k / 12))
        x, y = path[i]
        d.rectangle([int(x), int(y), int(x) + 2, int(y) + 2], fill=WHITE)
        out.append(img)
    for k in (0.45, 0.28, 0.12):  # 閃光不要用全亮：刺眼，兩片面板全白也很耗電
        out.append(Image.new("RGB", (w, h), _mix((0, 0, 0), _mix(color, WHITE, 0.3), k)))
    mask = _big(r, "全壘打")
    x0, y0, total = (w - mask.width) // 2, 5, 52
    palette = [color, YELLOW, WHITE, _mix(color, WHITE, 0.5)]
    sparks = [_Sparks(rnd, rnd.randint(8, w - 8), rnd.randint(6, 40), s, rnd.choice(palette)) for s in range(0, total - 8, 3)]
    caption = " ".join(x for x in (c["who"], c["score"]) if x)
    for i in range(total):
        img, d = r._canvas()
        for s in sparks:
            s.draw(img, i)
        drop = int(18 * max(0, 1 - i / 5) ** 2)  # 大字從上面掉下來
        img.paste(_shine(mask.size, color, (i % 26) / 18), (x0, y0 - drop), mask)
        if i > 5:
            _caption(r, d, caption, h - 14, YELLOW)
        out.append(img)
    return out


def walkoff(r: Renderer, c: dict) -> list[Image.Image]:
    """絕殺：速度線往中間收 → 「絕殺」大字震動 → 隊名和比分。"""
    rnd = random.Random(c["team"] + c["score"])
    w, h, color = r.w, r.h, c["color"]
    lines = [(rnd.uniform(0, 2 * math.pi), rnd.uniform(0, 1), rnd.uniform(0.6, 1.4)) for _ in range(46)]
    mask = _big(r, "絕殺")
    x0, y0, total = (w - mask.width) // 2, 5, 70
    out = []
    for i in range(total):
        img, d = r._canvas()
        energy = max(0.25, 1 - i / total)
        for a, p, sp in lines:  # 從外往內的速度線
            t = 1 - (p + i * 0.05 * sp) % 1
            r0, r1 = 20 + 62 * t, 28 + 74 * t
            col = _mix((0, 0, 0), color, energy * (0.35 + 0.65 * t))
            d.line([(w / 2 + math.cos(a) * r0, h / 2 - 6 + math.sin(a) * r0 * 0.6),
                    (w / 2 + math.cos(a) * r1, h / 2 - 6 + math.sin(a) * r1 * 0.6)], fill=col)
        shake = max(0, 14 - i) / 14
        dx, dy = (round(rnd.uniform(-3, 3) * shake), round(rnd.uniform(-2, 2) * shake))
        halo = Image.new("L", (mask.width + 6, mask.height + 6), 0)  # 大字周圍留黑邊，才不會和速度線糊在一起
        ImageDraw.Draw(halo).rectangle([0, 0, *halo.size], fill=255)
        img.paste((0, 0, 0), (x0 - 3 + dx, y0 - 3 + dy), halo)
        img.paste(_shine(mask.size, color, (i % 28) / 20), (x0 + dx, y0 + dy), mask)
        if i < 3:
            img = Image.blend(img, Image.new("RGB", img.size, WHITE), 0.4 - i * 0.13)
            d = ImageDraw.Draw(img)
            d.fontmode = "1"
        d.rectangle([0, h - 15, w - 1, h - 1], fill=(0, 0, 0))
        _caption(r, d, f"{c['team']}贏了 {c['score']}", h - 14, YELLOW)
        out.append(img)
    return out


KINDS: dict[str, Callable] = {"homerun": homerun, "walkoff": walkoff}
