"""電腦的 IP 改變時，mDNS 要改成廣播新的位址。"""

import asyncio
import os

os.environ["SCOREBOARD_CONFIG"] = "does-not-exist.yaml"  # 用預設設定

from scoreboard import server  # noqa: E402


def _run(monkeypatch, ips):
    """依序給出 ips 當作這台電腦的 IP，回傳廣播的開始 / 停止紀錄。"""
    calls, left = [], list(ips)

    async def start(ip):
        calls.append(("start", ip))
        return ip

    async def stop(mdns):
        if mdns:
            calls.append(("stop", mdns))

    monkeypatch.setattr(server, "_lan_ip", lambda: left.pop(0) if len(left) > 1 else left[0])
    monkeypatch.setattr(server, "_mdns_start", start)
    monkeypatch.setattr(server, "_mdns_stop", stop)
    monkeypatch.setattr(server, "MDNS_CHECK_SECONDS", 0)

    async def go():
        t = asyncio.create_task(server._mdns_watch())
        for _ in range(50):
            await asyncio.sleep(0)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)

    asyncio.run(go())
    return calls


def test_ip_change_readvertises(monkeypatch):
    assert _run(monkeypatch, ["10.0.0.1", "10.0.0.1", "10.0.0.2"]) == [
        ("start", "10.0.0.1"), ("stop", "10.0.0.1"), ("start", "10.0.0.2"), ("stop", "10.0.0.2")]


def test_network_down_keeps_waiting(monkeypatch):
    # 開機時還沒有網路：等拿到 IP 才廣播；中途斷線再回到同一個 IP：不用重新廣播
    assert _run(monkeypatch, ["127.0.0.1", "10.0.0.1", "127.0.0.1", "10.0.0.1"]) == [
        ("start", "10.0.0.1"), ("stop", "10.0.0.1")]
