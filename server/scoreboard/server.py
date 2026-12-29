"""HTTP 伺服器：ESP32 用 GET /frame?page=N 取得一頁 RGB565 畫面。

回應標頭：
  X-Page / X-Pages  這是第幾頁 / 總共幾頁
  X-Page-Id         這頁的穩定編號；看板重抓同一頁用 ?id=，要下一頁用 ?after=（舊韌體的 ?page=N 照樣能用）
  X-Frame-Ver       畫面內容的版本；重抓時帶 &v=，畫面沒變就回 304 空回應，省流量也不用重畫
  X-Hold-Ms         這頁要停留多久（毫秒）
  X-Brightness      建議亮度 0-255
  X-Refresh-Ms      這頁有進行中的比賽時，停留期間每隔多久重抓一次（0 = 不用重抓）
  X-Chime-*         整點報時：距離下一次報時的毫秒數、報時編號、音檔版本、音量（見 chime.py）
  X-Marquee-*       整點跑馬燈 / 主隊贏球慶祝：距離下一次跑的毫秒數、編號（見 marquee.py）

  X-Clip-Id         有全螢幕動畫（全壘打、絕殺）要播：向 /clip.bin?id= 下載（見 clips.py）
  X-Say-Id          有話要說（主隊得分、早安戰報）：向 /say.pcm?id= 下載後用喇叭播放；X-Say-Volume 是音量
  X-Anim            換到這頁時的轉場：left / up / fade（沒有這個標頭 = 直接切換）
  X-Roll            這頁數字的位置「x,y,寬,高;…」：重抓後數字變了，看板讓它往上滾
  X-Time / X-Tz     現在時間（UTC 毫秒）和時區（與 UTC 差幾秒）：看板連不到伺服器時自己顯示時鐘
  X-Temp-Offset     溫度校正值：看板自己顯示時鐘時用

看板帶 fmt=888 時回傳 RGB888（24KB），暗色漸層才不會有色階；舊韌體沒帶，照樣是 RGB565（16KB）。
看板的請求標頭 X-Board-Temp / X-Board-Humidity 是室內溫濕度，X-Board-Heap / X-Board-Clock 是除錯用的狀態。

遙控頁按「勿擾」時，看板拿到的是一張全黑的畫面（不報時、不跑馬燈），舊韌體也適用。
伺服器啟動後會在區網用 mDNS 廣播 _ballled._tcp，看板沒設定伺服器網址時會自己找過來。
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import time
import zlib
from pathlib import Path
from io import BytesIO

from fastapi import Body, FastAPI, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from PIL import ImageDraw

from . import events, homeassistant, playlist, settings
from .aggregator import Aggregator, make_client
from .announcer import Announcer
from .chime import Chime
from .climate import Climate
from .clips import Clips
from .config import Config
from .marquee import Marquee
from .render import Renderer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


class _QuietFrames(logging.Filter):
    """看板在時鐘頁每秒會抓好幾次畫面：成功的 /frame 不寫進存取紀錄（看板狀態改看 /api/status 的 board）。"""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args if isinstance(record.args, tuple) else ()
        return not (len(args) >= 5 and str(args[2]).startswith("/frame") and args[4] in (200, 304))


logging.getLogger("uvicorn.access").addFilter(_QuietFrames())
logging.getLogger("httpx").setLevel(logging.WARNING)  # 每次抓資料都記一行，一天就好幾萬行；抓失敗另外會記
_board: dict = {}  # 看板最後一次來抓畫面的時間與 IP

cfg = Config.load(os.environ.get("SCOREBOARD_CONFIG", "config.yaml"))
agg = Aggregator(cfg)
chime = Chime(cfg)
renderer = Renderer(cfg.display["width"], cfg.display["height"], cfg.display.get("fonts"))
marquee = Marquee(cfg, chime, renderer)
agg.on_win = marquee.celebrate  # 主隊贏球：看板跑慶祝動畫
clips = Clips(cfg, renderer)
agg.on_clip = clips.push  # 全壘打、絕殺：看板播全螢幕動畫
climate = Climate(cfg)
announcer = Announcer(cfg)
agg.on_update = announcer.on_update  # 主隊得分、終場：喇叭播報
log = logging.getLogger("scoreboard")
MDNS_TYPE = "_ballled._tcp.local."
MDNS_CHECK_SECONDS = 15  # 每隔多久看一次電腦的 IP 有沒有變（換 WiFi、路由器重開）


def _lan_ip() -> str:
    """這台電腦在區網的 IP（走預設路由的那張網卡；UDP connect 不會真的送出封包）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
        try:
            sk.connect(("192.168.0.1", 9))
            return sk.getsockname()[0]
        except OSError:
            return "127.0.0.1"


async def _mdns_start(ip: str):
    """在區網廣播「BallLED 伺服器在這裡」，看板不用手動輸入伺服器網址。沒裝 zeroconf 就略過。"""
    port = int(os.environ.get("SCOREBOARD_PORT", "8080"))
    try:
        from zeroconf import ServiceInfo
        from zeroconf.asyncio import AsyncZeroconf
    except ImportError:
        log.info("沒有安裝 zeroconf，看板要手動輸入伺服器網址（pip install zeroconf）")
        return None
    # 名稱不用電腦的主機名稱（不把電腦名字廣播出去）；同一個區網有兩台伺服器時 zeroconf 會自動改名
    info = ServiceInfo(MDNS_TYPE, f"BallLED.{MDNS_TYPE}", addresses=[socket.inet_aton(ip)], port=port,
                       properties={"path": "/frame"}, server=f"ballled-{ip.replace('.', '-')}.local.")
    try:
        zc = AsyncZeroconf()
        await zc.async_register_service(info, allow_name_change=True)
    except Exception as e:  # 網路設定特殊（沒有網卡、權限不足…）時不影響伺服器
        log.warning("mDNS 廣播失敗，看板要手動輸入伺服器網址：%s", e)
        return None
    log.info("mDNS：區網廣播 http://%s:%d（%s）", ip, port, MDNS_TYPE)
    return zc, info


async def _mdns_stop(mdns) -> None:
    if not mdns:
        return
    zc, info = mdns
    try:
        await zc.async_unregister_service(info)
    except Exception:  # 舊網路已經斷了，送不出「服務結束」也沒關係
        pass
    try:
        await zc.async_close()
    except Exception:
        pass


async def _mdns_watch():
    """持續廣播目前的 IP。電腦換 IP 時重新廣播，不然看板會一直被帶去舊的位址（NO SERVER）。"""
    mdns, ip = None, ""
    try:
        while True:
            now = _lan_ip()
            if now != ip and now != "127.0.0.1":  # 127.0.0.1 = 暫時沒有網路，等網路回來再說
                if ip:
                    log.info("電腦的 IP 變了：%s → %s，重新廣播", ip, now)
                old, mdns = mdns, None
                await _mdns_stop(old)  # 連線綁在舊的網卡位址上，要整個重開
                mdns, ip = await _mdns_start(now), now
            await asyncio.sleep(MDNS_CHECK_SECONDS)
    finally:
        await _mdns_stop(mdns)


@asynccontextmanager
async def lifespan(_app):
    agg.start()
    tasks = [asyncio.create_task(homeassistant.watch(cfg, climate)), asyncio.create_task(announcer.watch(agg))]
    if os.environ.get("SCOREBOARD_MDNS", "1") != "0":
        tasks.append(asyncio.create_task(_mdns_watch()))
    yield
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(title="Scoreboard", lifespan=lifespan)


_cache: dict = {"key": None, "pages": None}
_where: dict[str, list[str]] = {}  # 每個頁面編號最後一次出現時的整份頁面清單：那頁消失時，從它原本的位置接下去
_resume: dict[str, str] = {}  # 看板 IP -> 時鐘插播開始前最後顯示的頁：插播結束後從那裡接下去
_jump_back: dict[str, tuple[str, str]] = {}  # 看板 IP -> (插隊的頁, 插隊前顯示的頁)：插隊那頁播完回到原本的位置
_jumped: dict[tuple[str, str], float] = {}  # (看板 IP, 頁面編號) -> 上次插隊（或已經看過）的得分時間
TRANSIENT = ("clock", "idle")
PIN_HOURS = 3  # 遙控頁「固定這頁」最多固定多久，忘了取消也會自己恢復輪播
# 遙控頁的指令：固定某頁、下一次換到某頁、手動亮度（None = 照時段自動）、勿擾到什麼時候
_control: dict = {"pin": None, "pin_until": 0.0, "goto": None, "bright": None, "dnd_until": 0.0}
_cfg_ver = [0]  # 遙控頁改了設定就加一：畫好的頁面要重畫（每頁秒數、主隊順序可能變了）
DND_ID = "dnd"
_black: dict = {}


def _dnd() -> bool:
    return time.time() < _control["dnd_until"]


def _brightness(now: datetime, games) -> int:
    if _control["bright"] is not None:
        return int(_control["bright"])
    return playlist.brightness(cfg, now, _any_live(games))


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
    key = (now.strftime("%Y-%m-%d %H:%M"), tomorrow, clock, repr(games), hl, _cfg_ver[0])  # hl：得分標黃的時間到了要重畫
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


def _clock_image(p, now):
    return renderer.idle(now, msg=playlist.clock_text(p, now), climate=climate.text())


ANIMS = {"overview": "up", "clock": "fade", "idle": "fade"}  # 其他（單場頁、終場摘要）從右邊滑進來


def _anim_headers(p) -> dict[str, str]:
    if not (cfg.raw.get("animation") or {}).get("transition", True):
        return {}
    out = {"X-Anim": ANIMS.get(p.kind, "left")}
    if p.rolls:
        out["X-Roll"] = ";".join(",".join(map(str, r)) for r in p.rolls)
    return out


def _time_headers(now) -> dict[str, str]:
    return {"X-Time": str(int(now.timestamp() * 1000)), "X-Tz": str(int(now.utcoffset().total_seconds())),
            "X-Temp-Offset": str(climate.offset)}


def _board_report(request: Request):
    """看板在請求標頭帶來的溫濕度和狀態。"""
    h = request.headers
    climate.update(h.get("x-board-temp"), h.get("x-board-humidity"))
    for key in ("heap", "clock", "draw", "scan", "fw"):
        v = h.get(f"x-board-{key}")
        if v:
            _board[key] = int(v) if v.isdigit() else v[:20]


def _body(p, now, full: bool = False) -> bytes:
    if p.clock_msg is not None:  # 時鐘頁：用現在的時間重畫（含秒）。一秒抓四次又沒有暗色漸層，一律用比較小的 RGB565
        return Renderer.rgb565(_clock_image(p, now))
    if full:
        return p.image.tobytes()
    if getattr(p, "_rgb565", None) is None:
        p._rgb565 = Renderer.rgb565(p.image)
    return p._rgb565


@app.get("/frame")
def frame(request: Request, page: int = Query(0, ge=0), id: str | None = None, after: str | None = None,
          v: str = "", fmt: str = ""):
    now, games, pages = _pages()
    ip = request.client.host if request.client else ""
    _board_report(request)
    if _dnd():
        return _dnd_frame(ip, id, v)
    idx = _pick(pages, ip, id, after, page, games)
    p = pages[idx]
    _board.update(last_seen=time.time(), ip=ip, page=idx, page_id=p.id)
    body = _body(p, now, fmt == "888")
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
        "X-Brightness": str(_brightness(now, games)),
        "X-Refresh-Ms": str(refresh),
        "Cache-Control": "no-store",
        **_time_headers(now),
        **_anim_headers(p),
        **(clips.headers() if fmt == "888" else {}),
        **announcer.headers(),
        **chime.headers(now),
        **marquee.headers(now),
    }
    if id is not None and id == p.id and v == ver:
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/octet-stream", headers=headers)


def _dnd_frame(ip: str, id: str | None, v: str) -> Response:
    """勿擾中：全黑畫面、不報時不跑馬燈；看板每 2 秒回來問一次，取消勿擾後馬上恢復。"""
    if "body" not in _black:
        _black["body"] = bytes(cfg.display["width"] * cfg.display["height"] * 2)
        _black["ver"] = format(zlib.crc32(_black["body"]), "08x")
    _board.update(last_seen=time.time(), ip=ip, page=0, page_id=DND_ID)
    headers = {"X-Page": "0", "X-Pages": "1", "X-Page-Id": DND_ID, "X-Frame-Ver": _black["ver"],
               "X-Hold-Ms": "5000", "X-Brightness": "1", "X-Refresh-Ms": "2000", "Cache-Control": "no-store",
               **_time_headers(datetime.now(cfg.tz))}
    if id == DND_ID and v == _black["ver"]:
        return Response(status_code=304, headers=headers)
    return Response(content=_black["body"], media_type="application/octet-stream", headers=headers)


@app.get("/marquee.bin")
def marquee_bin(id: str = Query("")):
    """整點跑馬燈的長圖（RGB565，高度等於畫面高度，寬度 = 檔案大小 / 高度 / 2）。"""
    img, params = marquee.strip(id)
    return Response(
        content=Renderer.rgb565(img),
        media_type="application/octet-stream",
        headers={"X-Marquee-Width": str(img.width), "Cache-Control": "no-store", **params},
    )


@app.get("/clip.bin")
def clip_bin(id: str = Query("")):
    """全螢幕動畫：zlib 壓縮的 RGB888 畫面，格數和每格毫秒數在標頭。"""
    got = clips.payload(id)
    if got is None:
        return Response("沒有這個動畫", status_code=404, media_type="text/plain; charset=utf-8")
    return Response(got[0], media_type="application/octet-stream", headers={"Cache-Control": "no-store", **got[1]})


@app.get("/say.pcm")
def say_pcm(id: str = Query("")):
    """語音播報：24kHz、16-bit、單聲道 PCM。"""
    pcm = announcer.payload(id)
    if pcm is None:
        return Response("沒有這段語音", status_code=404, media_type="text/plain; charset=utf-8")
    return Response(pcm, media_type="application/octet-stream", headers={"Cache-Control": "no-store"})


@app.post("/api/announce/test")
async def announce_test(kind: str = "score"):
    """讓看板馬上講一次。kind = score（假的得分播報）/ morning（用真實比分的早安戰報）。"""
    if kind == "morning":
        text = await announcer.morning_report(agg) or "早安！昨天和今天都沒有主隊的比賽。"
        ttl = 120
    elif kind == "score":
        text, ttl = f"測試播報！{_test_game()[1].name}得2分，5比3超前！", 60
    else:
        return JSONResponse({"ok": False, "error": f"沒有這種播報：{kind}"}, status_code=400)
    announcer.say(text, ttl=ttl, force=True)
    return {"ok": True, "text": text}


@app.post("/api/clip/test")
def clip_test(kind: str = "homerun"):
    """讓看板馬上播一次全螢幕動畫（假的打者和比分）。kind = homerun / walkoff。"""
    from .clips import KINDS

    if kind not in KINDS:
        return JSONResponse({"ok": False, "error": f"沒有這種動畫：{kind}"}, status_code=400)
    g, team = _test_game()
    return {"ok": True, "id": clips.push(kind, g, team, "測試" if kind == "homerun" else "", test=True)}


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


@app.post("/api/celebrate/test")
def celebrate_test():
    """讓看板下一次來抓畫面時跑一次主隊贏球的慶祝動畫（用今天比賽裡的主隊；找不到就用設定的第一個主隊）。"""
    if not marquee.celebrate_enabled:
        return JSONResponse({"ok": False, "error": "慶祝動畫還沒打開（設定 → 主隊贏球慶祝）"}, status_code=400)
    g, _ = _test_game()
    marquee.celebrate(g, g.away, test=True)
    return {"ok": True}


def _test_game():
    """測試動畫用的假比賽：客隊是主隊（favorites），5-3 贏球。"""
    from .models import Game, TeamLine

    team = next((t for g in agg.games() for t in (g.away, g.home) if cfg.favorite(t.code, t.name, t.full, league=g.league)), None)
    if team is None:
        fav = next((str(f).partition(":")[2] or str(f) for f in cfg.raw.get("favorites") or []), "主隊")
        team = TeamLine(fav, fav, fav, (255, 210, 60))
    g = Game("TEST", "test", datetime.now(cfg.tz), "final", TeamLine(team.code, team.name, team.full, team.color, 5),
             TeamLine("X", "X", score=3))
    return g, g.away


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
    img = _clock_image(p, now) if p.clock_msg is not None else p.image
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
    if _dnd():  # 看板全黑：預覽圖寫個暗暗的「勿擾中」
        img, d = renderer._canvas()
        msg = "勿擾中"
        renderer.text(d, ((renderer.w - renderer.tw(msg, renderer.small)) // 2, renderer.h // 2 - 6), msg,
                      renderer.small, (70, 70, 70))
        if led:
            img = Renderer.led_preview(img)
        buf = BytesIO()
        img.save(buf, "PNG")
        return Response(buf.getvalue(), media_type="image/png", headers={"Cache-Control": "no-store"})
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
        "celebrate": marquee.celebrate_enabled,
        "climate": climate.status(),
        "announce": {"enabled": announcer.enabled, "error": announcer.error, "last": announcer.last_text},
        "brightness": {"value": _brightness(datetime.now(cfg.tz), games), "manual": _control["bright"] is not None},
        "dnd_left": max(0, round(_control["dnd_until"] - time.time())),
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


@app.post("/api/brightness")
def api_brightness(value: int | None = Query(None, ge=1, le=255)):
    """手動亮度 1-255；不帶 value = 恢復照時段自動調整（白天 / 夜間）。"""
    _control["bright"] = value
    return {"ok": True, "manual": value is not None, "value": _brightness(datetime.now(cfg.tz), agg.games())}


def _morning(now: datetime) -> datetime:
    """下一個夜間結束時間（預設 07:00）：勿擾「到明天早上」用。"""
    h, m = (int(x) for x in str(cfg.raw["brightness"]["night_end"]).split(":"))
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return t if t > now else t + timedelta(days=1)


@app.post("/api/dnd")
def api_dnd(minutes: int | None = Query(None, ge=1, le=24 * 60), until: str = ""):
    """勿擾：看板全黑、不報時、不跑馬燈。minutes=60 關一小時；until=morning 關到明天早上；都不帶 = 取消勿擾。"""
    now = datetime.now(cfg.tz)
    if until == "morning":
        _control["dnd_until"] = _morning(now).timestamp()
    elif minutes:
        _control["dnd_until"] = time.time() + minutes * 60
    else:
        _control["dnd_until"] = 0.0
    left = max(0, round(_control["dnd_until"] - time.time()))
    return {"ok": True, "dnd_left": left,
            "until": datetime.fromtimestamp(_control["dnd_until"], cfg.tz).strftime("%H:%M") if left else None}


@app.get("/api/settings")
def api_settings():
    """遙控頁「設定」分頁：目前的設定值與可以選的球隊。"""
    return {"values": settings.current(cfg), **settings.describe(), "climate": climate.status(), "file": cfg.path or "config.yaml"}


@app.post("/api/settings")
def api_settings_save(data: dict = Body(...)):
    """存檔：檢查格式 → 寫回 config.yaml（保留註解、舊檔備份成 .bak）→ 馬上生效，不用重開伺服器。"""
    try:
        changes = settings.validate(data)
        path = settings.save(cfg, changes)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except OSError as e:
        return JSONResponse({"ok": False, "error": f"寫入設定檔失敗：{e}"}, status_code=500)
    agg.reconfigure()
    _cfg_ver[0] += 1
    log.info("遙控頁更新設定，已寫入 %s", path)
    return {"ok": True, "values": settings.current(cfg)}


@app.post("/api/settings/reload")
def api_settings_reload():
    """重新讀 config.yaml（用指令或編輯器改過設定時用），不用重開伺服器。"""
    try:
        cfg.raw = Config.load(cfg.path or "config.yaml").raw
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"設定檔讀取失敗：{type(e).__name__}"}, status_code=400)
    agg.reconfigure()
    _cfg_ver[0] += 1
    return {"ok": True}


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
        "climate": climate.status(),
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
