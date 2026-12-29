"""serve.log 有大小上限，高頻率的成功請求不寫進去。"""

import logging
import os

os.environ.setdefault("SCOREBOARD_CONFIG", "does-not-exist.yaml")
os.environ["SCOREBOARD_MDNS"] = "0"

from scoreboard.__main__ import _log_to_file  # noqa: E402


def test_log_file_rotates(tmp_path):
    root = logging.getLogger()
    old, level = root.handlers[:], root.level
    path = tmp_path / "serve.log"
    h = _log_to_file(str(path), max_bytes=2000, backups=2)
    try:
        for i in range(500):
            logging.getLogger("scoreboard").info("第 %d 行", i)
    finally:
        h.close()
        root.handlers[:] = old
        root.setLevel(level)
    files = list(tmp_path.iterdir())
    assert len(files) == 3 and all(f.stat().st_size <= 2100 for f in files)
    assert "第 499 行" in path.read_text(encoding="utf-8")


def test_successful_frames_not_logged():
    from scoreboard.server import _QuietFrames

    def rec(path, code):
        return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "", ("ip", "GET", path, "1.1", code), None)

    f = _QuietFrames()
    assert not f.filter(rec("/frame?id=x", 200)) and not f.filter(rec("/frame?id=x", 304))
    assert f.filter(rec("/frame?id=x", 500)) and f.filter(rec("/api/status", 200))
