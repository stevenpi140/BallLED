"""遙控頁的「設定」：讀出可以在手機上改的設定、檢查格式、寫回 config.yaml，並且馬上生效。

寫檔用 ruamel.yaml 的 round-trip 模式，config.yaml 裡原本的註解和排版都會保留；
寫之前先把舊檔備份成 config.yaml.bak。F1 的 live_token 這類私人設定不會出現在遙控頁，也不會被改動。
"""

from __future__ import annotations

import io
import re
import shutil
from pathlib import Path

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from .config import DEFAULTS, Config, _merge
from .teams import CPBL_TEAMS, MLB_TEAMS, NBA_TEAMS, PLG_TEAMS, TPBL_TEAMS

LEAGUES = ("cpbl", "mlb", "nba", "tpbl", "plg", "f1")
LEAGUE_NAMES = {"cpbl": "中職", "mlb": "MLB", "nba": "NBA", "tpbl": "TPBL", "plg": "PLG", "f1": "F1"}
F1_SESSIONS = {"race": "正賽", "sprint": "衝刺賽", "qualifying": "排位賽", "sprint_qualifying": "衝刺排位",
               "practice": "練習賽"}
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _tw_options(table) -> list[dict]:
    seen, out = set(), []
    for _, _, short, _ in table:
        if short not in seen:
            seen.add(short)
            out.append({"value": short, "label": short})
    return out


def team_options() -> dict[str, list[dict]]:
    """每個聯盟可以勾選的球隊。美國聯盟存英文縮寫（比對最準），台灣聯盟存中文短名（關鍵字比對）。"""
    return {
        "cpbl": _tw_options(CPBL_TEAMS),
        "mlb": sorted(({"value": c, "label": f"{zh} {c}"} for c, zh, _ in MLB_TEAMS.values()), key=lambda o: o["value"]),
        "nba": [{"value": c, "label": f"{zh} {c}"} for c, (zh, _) in sorted(NBA_TEAMS.items())],
        "tpbl": _tw_options(TPBL_TEAMS),
        "plg": _tw_options(PLG_TEAMS),
    }


VOICES = {"Zhiwei": "志偉（男聲）", "Yating": "雅婷（女聲）", "Hanhan": "涵涵（女聲）"}
CLIP_MODES = ("favorites", "all", "off")


def _clips_mode(v) -> str:
    if v is False:  # YAML 會把沒加引號的 off 讀成 False
        return "off"
    return v if v in CLIP_MODES else "favorites"


def current(cfg: Config) -> dict:
    r = cfg.raw
    leagues = {}
    for k in LEAGUES:
        lg = cfg.league(k)
        entry = {"enabled": bool(lg.get("enabled", True))}
        if k == "f1":
            entry["sessions"] = list(lg.get("sessions") or [])
        else:
            entry["teams"] = [str(t) for t in lg.get("teams") or []]
        leagues[k] = entry
    b, disp, cb = r["brightness"], r["display"], r.get("clock_break") or {}
    mq, cel, ch = r.get("marquee") or {}, r.get("celebrate") or {}, r.get("chime") or {}
    an, cl = r.get("animation") or {}, r.get("climate") or {}
    ann = r.get("announce") or {}
    mo = ann.get("morning") or {}
    return {
        "favorites": [str(t) for t in r.get("favorites") or []],
        "leagues": leagues,
        "brightness": {"day": int(b["day"]), "night": int(b["night"]),
                       "night_start": str(b["night_start"]), "night_end": str(b["night_end"])},
        "display": {"page_seconds": disp["page_seconds"], "live_page_seconds": disp["live_page_seconds"]},
        "clock_break": {"enabled": bool(cb.get("enabled")), "every_minutes": int(cb.get("every_minutes", 10)),
                        "minutes": int(cb.get("minutes", 2))},
        "marquee": {"enabled": bool(mq.get("enabled")), "text": str(mq.get("text") or "")},
        "celebrate": {"enabled": bool(cel.get("enabled")), "text": str(cel.get("text") or "")},
        "chime": {"enabled": bool(ch.get("enabled")), "volume": int(ch.get("volume", 70))},
        "animation": {"transition": bool(an.get("transition", True)), "clips": _clips_mode(an.get("clips"))},
        "climate": {"enabled": bool(cl.get("enabled", True)), "offset": float(cl.get("offset") or 0)},
        "announce": {"enabled": bool(ann.get("enabled")), "volume": int(ann.get("volume", 80)),
                     "voice": str(ann.get("voice") or "Zhiwei"),
                     "morning": {"enabled": bool(mo.get("enabled", True)), "time": str(mo.get("time") or "08:00")}},
    }


def describe() -> dict:
    """給遙控頁畫表單用的選項。"""
    return {"teams": team_options(), "league_names": LEAGUE_NAMES, "f1_sessions": F1_SESSIONS, "voices": VOICES}


# ---------- 檢查 ----------


def _int(v, lo: int, hi: int, name: str) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 要是整數") from None
    if not lo <= n <= hi:
        raise ValueError(f"{name} 要在 {lo}～{hi} 之間")
    return n


def _num(v, lo: float, hi: float, name: str) -> float | int:
    try:
        n = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 要是數字") from None
    if not lo <= n <= hi:
        raise ValueError(f"{name} 要在 {lo:g}～{hi:g} 之間")
    return int(n) if n == int(n) else n


def _names(v, name: str) -> list[str]:
    if not isinstance(v, list):
        raise ValueError(f"{name} 要是清單")
    out = []
    for t in v:
        t = str(t).strip()
        if not t:
            continue
        if len(t) > 20:
            raise ValueError(f"{name}：「{t[:20]}…」太長了")
        if t not in out:
            out.append(t)
    if len(out) > 40:
        raise ValueError(f"{name} 最多 40 個")
    return out


def _text(v, name: str, **sample) -> str:
    t = str(v or "").strip()
    if not t:
        raise ValueError(f"{name} 不能是空的")
    if len(t) > 40:
        raise ValueError(f"{name} 最多 40 個字")
    try:
        t.format(**sample)
    except (KeyError, IndexError, ValueError) as e:
        keys = "、".join("{" + k + "}" for k in sample)
        raise ValueError(f"{name} 的大括號只能用 {keys}（{e}）") from None
    return t


def _bool(v) -> bool:
    return bool(v) if not isinstance(v, str) else v.lower() in ("1", "true", "yes", "on")


def validate(data: dict) -> dict:
    """檢查遙控頁送來的設定，回傳整理過的版本（只含有送來的區段）；格式不對就丟 ValueError。"""
    if not isinstance(data, dict):
        raise ValueError("格式不對")
    out: dict = {}
    if "favorites" in data:
        out["favorites"] = _names(data["favorites"], "主隊")
    if "leagues" in data:
        out["leagues"] = {}
        for k, v in (data["leagues"] or {}).items():
            if k not in LEAGUES or not isinstance(v, dict):
                raise ValueError(f"不認得的聯盟：{k}")
            entry = {}
            if "enabled" in v:
                entry["enabled"] = _bool(v["enabled"])
            if k == "f1" and "sessions" in v:
                bad = [s for s in v["sessions"] if s not in F1_SESSIONS]
                if bad:
                    raise ValueError(f"F1 不認得的賽段：{', '.join(map(str, bad))}")
                entry["sessions"] = [s for s in F1_SESSIONS if s in v["sessions"]]
            elif k != "f1" and "teams" in v:
                entry["teams"] = _names(v["teams"], f"{LEAGUE_NAMES[k]} 追蹤球隊")
            out["leagues"][k] = entry
    if "brightness" in data:
        b = data["brightness"] or {}
        out["brightness"] = {}
        for key, lo in (("day", 1), ("night", 0)):
            if key in b:
                out["brightness"][key] = _int(b[key], lo, 255, "白天亮度" if key == "day" else "夜間亮度")
        for key in ("night_start", "night_end"):
            if key in b:
                if not HHMM.match(str(b[key])):
                    raise ValueError("夜間時段要寫成 23:30 這種格式")
                out["brightness"][key] = str(b[key])
    if "display" in data:
        d = data["display"] or {}
        out["display"] = {}
        if "page_seconds" in d:
            out["display"]["page_seconds"] = _num(d["page_seconds"], 3, 60, "每頁秒數")
        if "live_page_seconds" in d:
            out["display"]["live_page_seconds"] = _num(d["live_page_seconds"], 3, 120, "比賽中每頁秒數")
    if "clock_break" in data:
        c = data["clock_break"] or {}
        out["clock_break"] = {}
        if "enabled" in c:
            out["clock_break"]["enabled"] = _bool(c["enabled"])
        if "every_minutes" in c:
            every = _int(c["every_minutes"], 1, 60, "時鐘插播間隔")
            if 60 % every:
                raise ValueError("時鐘插播間隔要能整除 60（例如 10、15、20、30、60）")
            out["clock_break"]["every_minutes"] = every
        if "minutes" in c:
            out["clock_break"]["minutes"] = _int(c["minutes"], 0, 60, "時鐘插播長度")
        every = out["clock_break"].get("every_minutes")
        if every and out["clock_break"].get("minutes", 0) > every:
            raise ValueError("時鐘插播長度不能比間隔還長")
    if "marquee" in data:
        m = data["marquee"] or {}
        out["marquee"] = {}
        if "enabled" in m:
            out["marquee"]["enabled"] = _bool(m["enabled"])
        if "text" in m:
            out["marquee"]["text"] = _text(m["text"], "跑馬燈文字", hour=15, hour12=3)
    if "celebrate" in data:
        m = data["celebrate"] or {}
        out["celebrate"] = {}
        if "enabled" in m:
            out["celebrate"]["enabled"] = _bool(m["enabled"])
        if "text" in m:
            out["celebrate"]["text"] = _text(m["text"], "慶祝文字", team="中信", score="5-3", league="CPBL")
    if "chime" in data:
        c = data["chime"] or {}
        out["chime"] = {}
        if "enabled" in c:
            out["chime"]["enabled"] = _bool(c["enabled"])
        if "volume" in c:
            out["chime"]["volume"] = _int(c["volume"], 0, 100, "報時音量")
    if "animation" in data:
        a = data["animation"] or {}
        out["animation"] = {}
        if "transition" in a:
            out["animation"]["transition"] = _bool(a["transition"])
        if "clips" in a:
            if a["clips"] not in CLIP_MODES:
                raise ValueError("全螢幕動畫只能選：只有主隊、所有比賽、關掉")
            out["animation"]["clips"] = a["clips"]
    if "climate" in data:
        c = data["climate"] or {}
        out["climate"] = {}
        if "enabled" in c:
            out["climate"]["enabled"] = _bool(c["enabled"])
        if "offset" in c:
            out["climate"]["offset"] = _num(c["offset"], -20, 20, "溫度校正")
    if "announce" in data:
        a = data["announce"] or {}
        out["announce"] = {}
        if "enabled" in a:
            out["announce"]["enabled"] = _bool(a["enabled"])
        if "volume" in a:
            out["announce"]["volume"] = _int(a["volume"], 0, 100, "播報音量")
        if "voice" in a:
            if a["voice"] not in VOICES:
                raise ValueError("沒有這個播報語音")
            out["announce"]["voice"] = a["voice"]
        if "morning" in a:
            m = a["morning"] or {}
            out["announce"]["morning"] = {}
            if "enabled" in m:
                out["announce"]["morning"]["enabled"] = _bool(m["enabled"])
            if "time" in m:
                if not HHMM.match(str(m["time"])):
                    raise ValueError("早安戰報時間要寫成 08:00 這種格式")
                out["announce"]["morning"]["time"] = str(m["time"])
    return out


# ---------- 寫檔 ----------


def _flow(items: list) -> CommentedSeq:
    """清單寫成一行 [中信, 味全]，和 config.example.yaml 的寫法一樣。"""
    s = CommentedSeq(items)
    s.fa.set_flow_style()
    return s


def _apply(node: CommentedMap, changes: dict):
    for k, v in changes.items():
        if isinstance(v, dict):
            child = node.get(k)
            if not isinstance(child, dict):
                child = CommentedMap()
                node[k] = child
            _apply(child, v)
        elif isinstance(v, list):
            node[k] = _flow(v)
        elif isinstance(v, str) and yaml.safe_load(v) != v:
            node[k] = DoubleQuotedScalarString(v)  # 沒加引號的 10:00 會被讀成 600（六十進位）、off 會變成 False
        else:
            node[k] = v


def save(cfg: Config, changes: dict) -> Path:
    """把檢查過的設定寫回 config.yaml（保留註解，舊檔備份成 .bak），並更新正在使用中的設定。"""
    path = Path(cfg.path or "config.yaml")
    ry = YAML()
    ry.preserve_quotes = True
    ry.width = 4096  # 不要自動換行
    original = path.read_bytes() if path.exists() else b""
    crlf = b"\r\n" in original  # Windows 上編輯過的檔案是 CRLF：寫回去也用 CRLF，不然整個檔案每一行都算改過
    doc = ry.load(original.decode("utf-8").replace("\r\n", "\n")) if original else None
    if not isinstance(doc, CommentedMap):
        doc = CommentedMap()
    _apply(doc, changes)
    buf = io.StringIO()
    ry.dump(doc, buf)
    text = buf.getvalue()
    data = yaml.safe_load(text) or {}  # 寫出去的東西要能被一般的 YAML 讀回來
    if path.exists():
        shutil.copyfile(path, path.with_name(path.name + ".bak"))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(text.replace("\n", "\r\n").encode("utf-8") if crlf else text.encode("utf-8"))
    tmp.replace(path)
    cfg.raw = _merge(DEFAULTS, data)
    return path
