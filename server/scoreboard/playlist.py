"""決定要輪播哪些頁面、每頁停多久，以及目前的亮度。"""

from __future__ import annotations

from datetime import datetime, time as dtime

from .config import Config
from .models import Game
from .render import Page, Renderer


def build(r: Renderer, cfg: Config, games: list[Game], now: datetime, note: str = "",
          tomorrow: bool = False, full: bool = False) -> list[Page]:
    """tomorrow=True：今天的比賽都結束了，games 是明天的賽程（標題顯示「明日」）。

    有比賽進行中時：總覽頁（賽程表）照常，單場頁只輪播進行中、和剛結束 10 分鐘內的比賽；
    F1 賽段進行中時：只固定顯示 F1（時鐘插播由 server 另外處理，不受影響）。
    full=True：不套用上面兩條規則，每一場都出一頁（輸出預覽圖用）。
    """
    disp = cfg.display
    hold = int(disp["page_seconds"] * 1000)
    live_hold = int(disp["live_page_seconds"] * 1000)
    if not games:
        msg = note or "今日沒有追蹤的比賽"
        return [Page("idle", 15000, r.idle(now, msg=msg), clock_msg=msg, id="idle", title="時鐘", rolls=r.clock_rolls())]
    if not full:
        f1_live = [g for g in games if g.league == "F1" and g.state == "live"]
        if f1_live:
            return [_game_page(r, g, now, hold, live_hold, tomorrow) for g in f1_live]
    if len(games) == 1:
        g = games[0]
        return _game_pages(r, g, now, hold, live_hold, tomorrow)
    only_started = not full and any(g.state == "live" for g in games)
    # 總覽頁和單場頁穿插：總覽(1-4) → 第1-4場 → 總覽(5-8) → 第5-8場 ...
    # 每一圈每一場都會輪到一次，比賽再多也不會漏掉
    pages: list[Page] = []
    n = r.overview_rows
    chunks = [games[i : i + n] for i in range(0, len(games), n)]
    for i, chunk in enumerate(chunks):
        live = any(g.state == "live" for g in chunk)
        pages.append(Page("overview", hold, r.overview(chunk, now, i + 1, len(chunks), tomorrow), live,
                          id=f"ov:{i}", title=f"總覽 {i + 1}"))
        for g in chunk:
            if not only_started or g.state == "live" or just_final(g, now):
                pages += _game_pages(r, g, now, hold, live_hold, tomorrow)
    return pages


def _game_pages(r: Renderer, g: Game, now: datetime, hold: int, live_hold: int, tomorrow: bool = False) -> list[Page]:
    """單場頁；終場的比賽後面再接一頁終場摘要（逐局比分 / 各節比分）。"""
    pages = [_game_page(r, g, now, hold, live_hold, tomorrow)]
    if r.has_summary(g):
        kind = "逐局" if g.is_baseball else "各節"
        pages.append(Page("summary", hold, r.summary(g), id=page_id(g) + ":sum",
                          title=f"{g.away.name} vs {g.home.name} {kind}"))
    return pages


def _game_page(r: Renderer, g: Game, now: datetime, hold: int, live_hold: int, tomorrow: bool = False) -> Page:
    live = g.state == "live"
    return Page("game", live_hold if live else hold, r.game(g, now, tomorrow), live, id=page_id(g), rolls=r.score_rolls(g),
                title=g.race.gp + " " + g.race.session if g.race else f"{g.away.name} vs {g.home.name}")


JUST_FINAL_SECONDS = 600  # 剛結束的比賽在別場還在比的時候，再輪播單場頁 10 分鐘


def just_final(g: Game, now: datetime) -> bool:
    t = g.extra.get("final_at")
    return g.state == "final" and t is not None and now.timestamp() - t < JUST_FINAL_SECONDS


def page_id(g: Game) -> str:
    return f"g:{g.league}:{g.id}"


def clock_break_ms(cfg: Config, now: datetime, live: bool = False) -> int:
    """現在在時鐘插播時段內的話，回傳離插播結束還有幾毫秒；不在時段內回傳 0。

    預設每小時的 0、10、20、30、40、50 分開始，各顯示 2 分鐘（x0:00～x1:59）；
    live=True（有比賽進行中）時只插播 live_seconds 秒（預設 15 秒），比分才不會被擋太久。
    """
    c = cfg.raw.get("clock_break") or {}
    if not c.get("enabled"):
        return 0
    every = max(1, int(c.get("every_minutes", 10)))
    length = max(0, min(every, int(c.get("minutes", 2)))) * 60
    if live:
        length = max(0, min(length, int(c.get("live_seconds", 15))))
    into = (now.minute % every) * 60 + now.second + now.microsecond / 1e6  # 這個週期開始了幾秒
    if into >= length:
        return 0
    return max(1, int((length - into) * 1000))


def clock_page(r: Renderer, games: list[Game], now: datetime, tomorrow: bool = False) -> Page:
    """時鐘插播頁：大時鐘＋日期，底列是今天（或明天）比賽的簡短摘要；有比賽進行中時輪流顯示即時比分。"""
    live = [g for g in games if g.state == "live"]
    if live:
        msg: str | list[str] = [_score_line(g) for g in live]
    elif games:
        msg = f"{'明日' if tomorrow else '今日'}共 {len(games)} 場比賽"
    else:
        msg = ""
    p = Page("clock", 15000, None, clock_msg=msg, id="clock", title="時鐘插播", rolls=r.clock_rolls())  # type: ignore[arg-type]
    p.image = r.idle(now, msg=clock_text(p, now))
    return p


def _score_line(g: Game) -> str:
    """時鐘頁底列的一行比分：「道奇 3-2 藍鳥 7下」「墨西 VER L34」。"""
    if g.race is not None:
        lead = g.race.drivers[0].code if g.race.drivers else ""
        return f"{g.race.gp[:2]} {lead} {g.short_status()}".strip()
    return f"{g.away.name} {g.away.score or 0}-{g.home.score or 0} {g.home.name} {g.short_status()}"


CLOCK_MSG_SECONDS = 4  # 時鐘頁底列輪流顯示比分，每行停幾秒


def clock_text(p: Page, now: datetime) -> str:
    """時鐘頁現在要顯示的底列文字（多行時每 4 秒換一行）。"""
    m = p.clock_msg
    if isinstance(m, list):
        return m[int(now.timestamp() // CLOCK_MSG_SECONDS) % len(m)] if m else ""
    return m or ""


def _parse_hm(s: str) -> dtime:
    h, m = s.split(":")
    return dtime(int(h), int(m))


def brightness(cfg: Config, now: datetime, any_live: bool) -> int:
    b = cfg.raw["brightness"]
    start, end, t = _parse_hm(b["night_start"]), _parse_hm(b["night_end"]), now.time()
    night = (start <= t or t < end) if start > end else (start <= t < end)
    if night and not any_live:
        return int(b["night"])
    return int(b["day"])
