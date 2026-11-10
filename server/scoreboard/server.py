"""HTTP 伺服器：ESP32 用 GET /frame?page=N 取得一頁 RGB565 畫面。

回應標頭：
  X-Page / X-Pages  這是第幾頁 / 總共幾頁
  X-Page-Id         這頁的穩定編號；看板重抓同一頁用 ?id=，要下一頁用 ?after=（舊韌體的 ?page=N 照樣能用）
  X-Frame-Ver       畫面內容的版本；重抓時帶 &v=，畫面沒變就回 304 空回應，省流量也不用重畫
  X-Hold-Ms         這頁要停留多久（毫秒）
  X-Brightness      建議亮度 0-255
  X-Refresh-Ms      這頁有進行中的比賽時，停留期間每隔多久重抓一次（0 = 不用重抓）
  X-Chime-*         整點報時：距離下一次報時的毫秒數、報時編號、音檔版本、音量（見 chime.py）
  X-Marquee-*       整點跑馬燈：距離下一次跑馬燈的毫秒數、編號（見 marquee.py）
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime
import time
import zlib
from pathlib import Path
from io import BytesIO

from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from . import events, playlist
from .aggregator import Aggregator, make_client
from .chime import Chime
from .config import Config
from .marquee import Marquee
from .render import Renderer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


class _QuietFrames(logging.Filter):
    """看板在時鐘頁每秒會抓好幾次畫面：成功的 /frame 不寫進存取紀錄（看板狀態改看 /api/status 的 board）。"""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args if isinstance(record.args, tuple) else ()
        return not (len(args) >= 5 and str(args[2]).startswith("/frame") and args[4] == 200)


logging.getLogger("uvicorn.access").addFilter(_QuietFrames())
_board: dict = {}  # 看板最後一次來抓畫面的時間與 IP

cfg = Config.load(os.environ.get("SCOREBOARD_CONFIG", "config.yaml"))
agg = Aggregator(cfg)
chime = Chime(cfg)
renderer = Renderer(cfg.display["width"], cfg.display["height"], cfg.display.get("fonts"))
marquee = Marquee(cfg, chime, renderer)


@asynccontextmanager
async def lifespan(_app):
    agg.start()
    yield


app = FastAPI(title="Scoreboard", lifespan=lifespan)


_cache: dict = {"key": None, "pages": None}
_where: dict[str, list[str]] = {}  # 每個頁面編號最後一次出現時的整份頁面清單：那頁消失時，從它原本的位置接下去
_resume: dict[str, str] = {}  # 看板 IP -> 時鐘插播開始前最後顯示的頁：插播結束後從那裡接下去
_jump_back: dict[str, tuple[str, str]] = {}  # 看板 IP -> (插隊的頁, 插隊前顯示的頁)：插隊那頁播完回到原本的位置
_jumped: dict[tuple[str, str], float] = {}  # (看板 IP, 頁面編號) -> 上次插隊（或已經看過）的得分時間
TRANSIENT = ("clock", "idle")
PIN_HOURS = 3  # 遙控頁「固定這頁」最多固定多久，忘了取消也會自己恢復輪播
_control: dict = {"pin": None, "pin_until": 0.0, "goto": None}  # 遙控頁的指令：固定某頁、下一次換到某頁


def _pinned() -> str | None:
    if _control["pin"] and time.time() > _control["pin_until"]:
        _control["pin"] = None
    return _control["pin"]


def _pages():
    now = datetime.now(cfg.tz)
    games = agg.games()
    # 看板每 2 秒就會來抓一次：比賽資料沒變、又在同一分鐘內（開打倒數以分鐘為單位），就沿用上次畫好的頁面
    tomorrow = agg.showing_tomorrow()  # 今天的比賽都結束了：輪播明天的預告
    clock = playlist.clock_break_ms(cfg, now, _any_live(games)) > 0 and not _pinned()  # 每 10 分鐘的時鐘插播（固定某頁時不插播）
    hl = tuple(g.id for g in games if (g.extra.get("scored") or {}).get("at", 0) > now.timestamp() - events.HIGHLIGHT_SECONDS)
    key = (now.strftime("%Y-%m-%d %H:%M"), tomorrow, clock, repr(games), hl)  # hl：得分標黃的時間到了要重畫
    if _cache["key"] != key:
        note = ""
        if not games and agg.states and all(s.error and not s.last_ok for s in agg.states):
            note = "資料來源連線失敗"
        if clock:
            pages = [playlist.clock_page(renderer, games, now, tomorrow)]
        else:
            pages = playlist.build(renderer, cfg, games, now, note, tomorrow)
        _cache["key"], _cache["pages"] = key, pages
        ids = [p.id for p in pages]
        if not set(ids) & set(TRANSIENT):
            for i in ids:
                _where[i] = ids
    return now, games, _cache["pages"]


def _any_live(games) -> bool:
    return any(g.state == "live" for g in games)


CLOCK_REFRESH_MS = 250  # 比 1 秒短很多，抓圖本身的延遲才不會讓秒數跳號（舊韌體最快 1 秒）


def _hold_ms(p, now) -> int:
    """時鐘插播頁停到插播結束為止（最多 15 秒就回來重抓一次，時鐘的分鐘數才會更新）。"""
    if p.kind == "clock":
        return min(p.hold_ms, max(1000, playlist.clock_break_ms(cfg, now, _any_live(agg.games())) or 1000))
    return p.hold_ms


def _jump(pages, games, ip: str, after: str, natural: int) -> int | None:
    """有比賽剛得分：換頁時插隊跳過去。同一場 60 秒內最多一次，同一次得分只跳一次。"""
    ids = [p.id for p in pages]
    now = time.time()
    best = None
    for g in games:
        ev = g.extra.get("scored")
        pid = playlist.page_id(g)
        if not ev or now - ev["at"] > events.INTERRUPT_WINDOW or pid not in ids:
            continue
        last = _jumped.get((ip, pid), 0)
        if pid == after or ids.index(pid) == natural:
            _jumped[(ip, pid)] = max(last, ev["at"])  # 本來就在看 / 本來就要輪到：不用插隊
            continue
        if ev["at"] <= last or now - last < events.INTERRUPT_COOLDOWN:
            continue
        if best is None or ev["at"] > best[1]:
            best = (pid, ev["at"])
    if best is None:
        return None
    _jumped[(ip, best[0])] = now
    _jump_back[ip] = (best[0], after)
    return ids.index(best[0])


def _pick(pages, ip: str, id: str | None, after: str | None, page: int, games=()) -> int:
    """決定這次要給哪一頁。

    id：重抓同一頁（那頁不見了，就給它原本位置的下一頁）；after：給這頁的下一頁；兩個都沒有：舊韌體的頁碼。
    """
    ids = [p.id for p in pages]
    pin, goto = _pinned(), _control["goto"]
    if pin in ids:  # 遙控頁固定了這頁
        _control["goto"] = None
        return ids.index(pin)
    if goto in ids:  # 遙控頁按了上一頁 / 下一頁 / 點了某頁：不管看板要什麼，先給這頁
        _control["goto"] = None
        return ids.index(goto)
    if id is not None:
        if id in ids:
            return ids.index(id)
        after = id
    if after is None:
        return page % len(pages)
    if ids[0] in TRANSIENT:  # 時鐘插播中：記住插播前播到哪
        if after and after not in TRANSIENT:
            _resume[ip] = after
        return 0
    if after in TRANSIENT and ip in _resume:
        after = _resume.pop(ip)
    back = _jump_back.get(ip)
    if back and back[0] == after:  # 插隊的頁播完了：回到插隊前的位置
        del _jump_back[ip]
        after = back[1]
    if after in ids:
        natural = (ids.index(after) + 1) % len(ids)
        if id is None:  # 換頁時才插隊（重抓同一頁不插隊）
            j = _jump(pages, games, ip, after, natural)
            if j is not None:
                return j
        return natural
    snap = _where.get(after)
    if snap:
        k = snap.index(after)
        for nid in snap[k + 1 :] + snap[:k]:
            if nid in ids:
                return ids.index(nid)
    return 0


def _body(p, now) -> bytes:
    if p.clock_msg is not None:  # 時鐘頁：用現在的時間重畫（含秒）
        return Renderer.rgb565(renderer.idle(now, msg=playlist.clock_text(p, now)))
    if getattr(p, "_rgb565", None) is None:
        p._rgb565 = Renderer.rgb565(p.image)
    return p._rgb565


@app.get("/frame")
def frame(request: Request, page: int = Query(0, ge=0), id: str | None = None, after: str | None = None,
          v: str = ""):
    now, games, pages = _pages()
    ip = request.client.host if request.client else ""
    idx = _pick(pages, ip, id, after, page, games)
    p = pages[idx]
    _board.update(last_seen=time.time(), ip=ip, page=idx, page_id=p.id)
    body = _body(p, now)
    ver = format(zlib.crc32(body), "08x")
    # 停留期間看板每 2 秒來問一次（畫面沒變就回 304）；時鐘頁 0.25 秒一次，秒數才會走
    refresh = int(cfg.raw["poll"]["screen_refresh_seconds"] * 1000)
    if p.clock_msg is not None:
        refresh = CLOCK_REFRESH_MS
    elif id is None and after is None and not p.live:
        refresh = 0  # 舊韌體不會帶版本，非比賽頁不用整張重抓
    headers = {
        "X-Page": str(idx),
        "X-Pages": str(len(pages)),
        "X-Page-Id": p.id,
        "X-Frame-Ver": ver,
        "X-Hold-Ms": str(_hold_ms(p, now)),
        "X-Brightness": str(playlist.brightness(cfg, now, any(g.state == "live" for g in games))),
        "X-Refresh-Ms": str(refresh),
        "Cache-Control": "no-store",
        **chime.headers(now),
        **marquee.headers(now),
    }
    if id is not None and id == p.id and v == ver:
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/octet-stream", headers=headers)


@app.get("/marquee.bin")
def marquee_bin(id: str = Query("")):
    """整點跑馬燈的長圖（RGB565，高度等於畫面高度，寬度 = 檔案大小 / 高度 / 2）。"""
    img, params = marquee.strip(id)
    return Response(
        content=Renderer.rgb565(img),
        media_type="application/octet-stream",
        headers={"X-Marquee-Width": str(img.width), "Cache-Control": "no-store", **params},
    )


@app.post("/api/marquee/test")
def marquee_test():
    """讓看板下一次來抓畫面時馬上跑一次跑馬燈（不會播聲音）。"""
    if not marquee.enabled:
        return JSONResponse({"ok": False, "error": "config.yaml 的 marquee.enabled 還沒打開"}, status_code=400)
    now = datetime.now(cfg.tz)
    marquee.test(now)
    return {"ok": True, "text": marquee.text_for(now.strftime("%Y%m%d%H%M%S"))}


@app.get("/preview/marquee.png")
def preview_marquee(led: bool = True):
    img, _ = marquee.strip(datetime.now(cfg.tz).strftime("%Y%m%d%H0000"))
    if led:
        img = Renderer.led_preview(img)
    buf = BytesIO()
    img.save(buf, "PNG")
    return Response(buf.getvalue(), media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/chime.pcm")
def chime_pcm():
    pcm = chime.pcm()
    if not pcm:
        return Response(chime.error or "整點報時沒有設定音檔", status_code=404, media_type="text/plain; charset=utf-8")
    return Response(pcm, media_type="application/octet-stream", headers={"X-Chime-Ver": chime.version()})


@app.post("/api/chime/test")
def chime_test():
    """讓看板馬上播一次（下一次來抓畫面時就會播），用來測試音量。"""
    if not chime.enabled:
        return JSONResponse({"ok": False, "error": "config.yaml 的 chime.enabled 還沒打開"}, status_code=400)
    if not chime.pcm():
        return JSONResponse({"ok": False, "error": chime.error}, status_code=400)
    chime.test(datetime.now(cfg.tz))
    return {"ok": True, "seconds": round(len(chime.pcm() or b"") / 2 / 48000, 1)}


@app.get("/preview/{page:int}.png")
def preview_png(page: int, led: bool = True):
    _, _, pages = _pages()
    p = pages[page % len(pages)]
    now = datetime.now(cfg.tz)
    img = renderer.idle(now, msg=playlist.clock_text(p, now)) if p.clock_msg is not None else p.image
    if led:
        img = Renderer.led_preview(img)
    buf = BytesIO()
    img.save(buf, "PNG")
    return Response(buf.getvalue(), media_type="image/png", headers={"Cache-Control": "no-store"})


REMOTE_HTML = Path(__file__).with_name("remote.html")


@app.get("/", response_class=HTMLResponse)
def index():
    """手機遙控頁：看板目前的畫面、各聯盟狀態、上一頁 / 下一頁 / 固定這頁、所有頁面縮圖。"""
    return HTMLResponse(REMOTE_HTML.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


def _current(pages) -> int:
    """看板現在顯示的是第幾頁（看板還沒連過來就當第 0 頁）。"""
    ids = [p.id for p in pages]
    cur = _board.get("page_id")
    return ids.index(cur) if cur in ids else 0


@app.get("/preview/current.png")
def preview_current(led: bool = True):
    _, _, pages = _pages()
    return preview_png(_current(pages), led)


@app.get("/api/remote")
def api_remote():
    _, games, pages = _pages()
    pin = _pinned()
    return {
        "board": {**_board, "seconds_ago": round(time.time() - _board["last_seen"], 1)} if _board else None,
        "current": _current(pages),
        "pages": [{"i": i, "id": p.id, "kind": p.kind, "title": p.title, "live": p.live, "hold": p.hold_ms // 1000}
                  for i, p in enumerate(pages)],
        "pin": pin,
        "pin_left": max(0, round(_control["pin_until"] - time.time())) if pin else 0,
        "showing": "tomorrow" if agg.showing_tomorrow() else "today",
        "leagues": agg.status(),
        "chime": chime.enabled,
        "marquee": marquee.enabled,
    }


@app.post("/api/remote/{action}")
def api_remote_action(action: str, id: str | None = None):
    """next / prev：從看板目前那頁往後 / 往前一頁；goto?id=：跳到某頁；pin：固定目前（或 id 指定的）那頁；unpin：取消固定。"""
    _, _, pages = _pages()
    ids = [p.id for p in pages]
    cur = _current(pages)
    if action in ("next", "prev"):
        _control["pin"] = None
        _control["goto"] = ids[(cur + (1 if action == "next" else -1)) % len(ids)]
    elif action == "goto" and id in ids:
        _control["pin"] = None
        _control["goto"] = id
    elif action == "pin":
        target = id if id in ids else ids[cur]
        _control["pin"], _control["pin_until"] = target, time.time() + PIN_HOURS * 3600
        _control["goto"] = target
    elif action == "unpin":
        _control["pin"] = _control["goto"] = None
    else:
        return JSONResponse({"ok": False, "error": f"不認得的指令：{action}"}, status_code=400)
    return {"ok": True, "goto": _control["goto"], "pin": _pinned()}


@app.get("/api/games")
def api_games():
    return JSONResponse([g.to_dict() for g in agg.games()])


@app.get("/api/status")
def api_status():
    _, games, pages = _pages()
    return {
        "updated_at": agg.updated_at,
        "games": len(games),
        "showing": "tomorrow" if agg.showing_tomorrow() else "today",
        "clock_break": playlist.clock_break_ms(cfg, datetime.now(cfg.tz), _any_live(games)) > 0,  # 正在時鐘插播
        "board": {**_board, "seconds_ago": round(time.time() - _board["last_seen"], 1)} if _board else None,  # tomorrow = 今天比賽都結束，輪播明日預告
        "pages": len(pages),
        "cycle_seconds": sum(p.hold_ms for p in pages) // 1000,  # 輪播一圈多久，每一場都會在這段時間內出現一次
        "leagues": agg.status(),
        "chime": _chime_status(),
        "marquee": _marquee_status(),
    }


def _chime_status() -> dict:
    if not chime.enabled:
        return {"enabled": False}
    nxt = chime.next_chime(datetime.now(cfg.tz))
    return {"enabled": True, "next": nxt.isoformat() if nxt else None, "error": chime.error,
            "seconds": round(len(chime.pcm() or b"") / 2 / 48000, 1)}


def _marquee_status() -> dict:
    if not marquee.enabled:
        return {"enabled": False}
    nxt = marquee.next_at(datetime.now(cfg.tz))
    return {"enabled": True, "next": nxt.isoformat() if nxt else None,
            "text": marquee.text_for(nxt.strftime("%Y%m%d%H%M%S")) if nxt else None}


@app.post("/api/refresh")
async def api_refresh():
    async with make_client() as client:
        await agg.refresh_all(client)
    return api_status()
