"""產生 include/glyphs.h：看板連不到伺服器時自己畫時鐘用的字（粗體數字＋幾個 12px 中文字）。

    server/.venv/Scripts/python firmware/tools/make_glyphs.py

字型和伺服器用的是同一套（server/fonts/），離線時鐘才會和平常的時鐘長得一樣。要加字就改 CHARS 再跑一次。
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "server"))

from scoreboard.glyphs import BOLD  # noqa: E402
from scoreboard.render import SMALL_CANDIDATES, _load  # noqa: E402

CHARS = "0123456789/.%° -月日週一二三四五六伺服器離線WiFi斷"
H = 14


def main():
    font = _load(SMALL_CANDIDATES, None, None)
    from PIL import Image, ImageDraw

    out = ["// 由 firmware/tools/make_glyphs.py 產生，不要手動改", "#pragma once", "#include <stdint.h>", "",
           "// 8x14 粗體數字 0-9：每列一個位元組，最左邊的點是最高位元", "static const uint8_t BOLD_DIGITS[10][14] = {"]
    for n in "0123456789":
        rows = [int(row.replace("#", "1").replace(".", "0"), 2) for row in BOLD[n]]
        out.append("    {" + ", ".join(f"0x{r:02X}" for r in rows) + f"}},  // {n}")
    out += ["};", "", "// 12px 小字：每列 16 位元，最左邊的點是最高位元",
            f"struct SmallGlyph {{\n  uint16_t code;\n  uint8_t advance;\n  uint16_t rows[{H}];\n}};",
            "static const SmallGlyph SMALL_GLYPHS[] = {"]
    for ch in sorted(set(CHARS), key=ord):
        img = Image.new("1", (16, H), 0)
        d = ImageDraw.Draw(img)
        d.fontmode = "1"
        d.text((0, 0), ch, font=font, fill=1)
        rows = [sum(1 << (15 - x) for x in range(16) if img.getpixel((x, y))) for y in range(H)]
        out.append(f"    {{0x{ord(ch):04X}, {int(font.getlength(ch))}, {{" + ", ".join(f"0x{r:04X}" for r in rows) + f"}}}},  // {ch}")
    out += ["};", ""]
    path = ROOT / "firmware" / "include" / "glyphs.h"
    path.write_text("\n".join(out), encoding="utf-8", newline="\n")
    print(f"已輸出 {path}（{len(set(CHARS))} 個小字）")


if __name__ == "__main__":
    main()
