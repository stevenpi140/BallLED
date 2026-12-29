"""從 Home Assistant 讀室內溫濕度（官方 REST API，只讀不寫）。

config.yaml 的 home_assistant 區段填網址、長期存取權杖、兩個感測器的 entity_id；
用 python -m scoreboard ha-setup 會自動找到 HA、列出感測器讓你選，不用自己查 entity_id。
權杖等於你的 HA 帳號權限：不會出現在遙控頁、不寫進紀錄檔、不會上傳到 git。
"""

from __future__ import annotations

import asyncio
import logging

import httpx

log = logging.getLogger("scoreboard")
POLL_SECONDS = 60


def configured(cfg) -> dict | None:
    c = cfg.raw.get("home_assistant") or {}
    return c if c.get("url") and c.get("token") and c.get("temperature") else None


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def parse_state(s: dict) -> float | None:
    """感測器目前的數值；unavailable / unknown 回傳 None，華氏換成攝氏。"""
    try:
        v = float(s.get("state"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    unit = str((s.get("attributes") or {}).get("unit_of_measurement") or "")
    return (v - 32) * 5 / 9 if "F" in unit else v


async def read(client: httpx.AsyncClient, conf: dict) -> tuple[float | None, float | None]:
    """(溫度, 濕度)。沒設定濕度、或感測器暫時沒資料時是 None。"""
    out = []
    for key in ("temperature", "humidity"):
        entity = conf.get(key)
        if not entity:
            out.append(None)
            continue
        r = await client.get(f"{str(conf['url']).rstrip('/')}/api/states/{entity}", headers=_headers(conf["token"]))
        r.raise_for_status()
        out.append(parse_state(r.json()))
    return out[0], out[1]


def describe_error(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        return {401: "權杖無效或已撤銷", 404: "找不到這個感測器"}.get(code, f"HTTP {code}")
    return f"連不到 Home Assistant（{type(e).__name__}）"


async def watch(cfg, climate):
    """持續每分鐘讀一次。設定改了（或還沒設定）也不用重開伺服器。"""
    last_error = ""
    async with httpx.AsyncClient(timeout=10) as client:
        while True:
            conf = configured(cfg)
            if conf:
                try:
                    climate.update_ha(*await read(client, conf))
                    climate.ha_error = ""
                except Exception as e:  # HA 重開、網路斷線：先沿用看板上的感測器，下一分鐘再試
                    climate.ha_error = describe_error(e)
                if climate.ha_error != last_error:
                    log.info("Home Assistant：%s", climate.ha_error or "恢復正常")
                    last_error = climate.ha_error
            else:
                climate.ha_error = ""
            await asyncio.sleep(POLL_SECONDS if conf else 5)


def sensors(url: str, token: str) -> dict[str, list[dict]]:
    """列出 HA 上所有溫度、濕度感測器：{"temperature": [{id, name, state}], "humidity": [...]}。"""
    r = httpx.get(f"{url.rstrip('/')}/api/states", headers=_headers(token), timeout=15)
    r.raise_for_status()
    out: dict[str, list[dict]] = {"temperature": [], "humidity": []}
    for s in r.json():
        a = s.get("attributes") or {}
        kind = a.get("device_class")
        if str(s.get("entity_id", "")).startswith("sensor.") and kind in out:
            out[kind].append({"id": s["entity_id"], "name": a.get("friendly_name") or s["entity_id"],
                              "state": f"{s.get('state')}{a.get('unit_of_measurement') or ''}"})
    return out


def discover(seconds: float = 3) -> str | None:
    """在區網用 mDNS 找 HA，回傳網址。"""
    try:
        import time

        from zeroconf import ServiceBrowser, Zeroconf
    except ImportError:
        return None
    found: list[str] = []

    class Listener:
        def add_service(self, zc, kind, name):
            info = zc.get_service_info(kind, name, 2000)
            if info and info.parsed_addresses():
                url = (info.properties.get(b"internal_url") or b"").decode()
                found.append(url or f"http://{info.parsed_addresses()[0]}:{info.port}")

        def update_service(self, *a): ...
        def remove_service(self, *a): ...

    zc = Zeroconf()
    try:
        ServiceBrowser(zc, "_home-assistant._tcp.local.", Listener())
        end = time.time() + seconds
        while not found and time.time() < end:
            time.sleep(0.1)
    finally:
        zc.close()
    return found[0] if found else None
