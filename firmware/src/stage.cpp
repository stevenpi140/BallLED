#include "stage.h"

#include "config.h"

#if RICH_DISPLAY

#include <HTTPClient.h>
#include <rom/miniz.h>

#include "glyphs.h"

static const int W = FRAME_W, H = FRAME_H;
static const size_t ROW = W * 3, BYTES = ROW * H;

static float easeOut(float t) {
  t = 1 - constrain(t, 0.0f, 1.0f);
  return 1 - t * t * t;
}

// ---------- 轉場 ----------

void stageTransition(const uint8_t *from, const uint8_t *to, uint8_t *tmp, const char *type) {
  const bool up = !strcmp(type, "up"), fade = !strcmp(type, "fade");
  const uint32_t ms = fade ? 450 : 420, t0 = millis();
  for (;;) {
    float t = (float)(millis() - t0) / ms;
    if (t >= 1) break;
    float e = easeOut(t);
    if (fade) {
      int k = e * 256;
      for (size_t i = 0; i < BYTES; i++) tmp[i] = from[i] + (((int)to[i] - from[i]) * k >> 8);
    } else if (up) {
      int off = e * H;
      memcpy(tmp, from + off * ROW, (H - off) * ROW);
      memcpy(tmp + (H - off) * ROW, to, off * ROW);
    } else {
      size_t off = (size_t)(e * W) * 3;
      for (int y = 0; y < H; y++) {
        memcpy(tmp + y * ROW, from + y * ROW + off, ROW - off);
        memcpy(tmp + y * ROW + ROW - off, to + y * ROW, off);
      }
    }
    stagePresent(tmp);
    stageIdle();
  }
}

void stageRoll(const uint8_t *from, const uint8_t *to, uint8_t *tmp, const char *spec) {
  struct Cell {
    int x, y, w, h;
  } cells[12];
  int n = 0;
  for (const char *p = spec; p && *p && n < 12;) {
    Cell c;
    if (sscanf(p, "%d,%d,%d,%d", &c.x, &c.y, &c.w, &c.h) != 4) break;
    p = strchr(p, ';');
    if (p) p++;
    if (c.x < 0 || c.y < 0 || c.w < 1 || c.h < 1 || c.x + c.w > W || c.y + c.h > H) continue;
    for (int y = c.y; y < c.y + c.h; y++) {
      size_t at = y * ROW + c.x * 3;
      if (memcmp(from + at, to + at, c.w * 3)) {
        cells[n++] = c;
        break;
      }
    }
  }
  if (!n) return;
  const uint32_t ms = 380, t0 = millis();
  memcpy(tmp, to, BYTES);
  for (;;) {
    float t = (float)(millis() - t0) / ms;
    if (t >= 1) break;
    float e = easeOut(t);
    for (int i = 0; i < n; i++) {
      const Cell &c = cells[i];
      int off = e * c.h;
      for (int y = 0; y < c.h; y++) {
        const uint8_t *src = y + off < c.h ? from : to;
        int sy = c.y + (y + off) % c.h;
        memcpy(tmp + (c.y + y) * ROW + c.x * 3, src + sy * ROW + c.x * 3, c.w * 3);
      }
    }
    stagePresent(tmp);
    stageIdle();
  }
}

// ---------- 全螢幕動畫 ----------

static bool inflateInto(uint8_t *out, size_t outLen, const uint8_t *in, size_t inLen) {
  // 解壓縮器約 11KB，放在堆疊會爆掉，所以另外配
  tinfl_decompressor *d = (tinfl_decompressor *)ps_malloc(sizeof(tinfl_decompressor));
  if (!d) return false;
  tinfl_init(d);
  size_t inBytes = inLen, outBytes = outLen;
  tinfl_status st = tinfl_decompress(d, in, &inBytes, out, out, &outBytes,
                                     TINFL_FLAG_PARSE_ZLIB_HEADER | TINFL_FLAG_USING_NON_WRAPPING_OUTPUT_BUF);
  free(d);
  return st == TINFL_STATUS_DONE && outBytes == outLen;
}

bool stageClip(const char *serverUrl, const String &id) {
  HTTPClient http;
  if (!http.begin(String(serverUrl) + "/clip.bin?id=" + id)) return false;
  const char *keys[] = {"X-Clip-Frames", "X-Clip-Step-Ms"};
  http.collectHeaders(keys, 2);
  http.setConnectTimeout(3000);
  http.setTimeout(6000);
  int code = http.GET(), size = http.getSize();
  int frames = http.header("X-Clip-Frames").toInt();
  int stepMs = constrain((int)http.header("X-Clip-Step-Ms").toInt(), 20, 500);
  if (code != 200 || size <= 0 || size > 1024 * 1024 || frames < 1 || frames > 200) {
    Serial.printf("clip: %s -> %d (size %d, %d frames)\n", id.c_str(), code, size, frames);
    http.end();
    return false;
  }
  uint8_t *packed = (uint8_t *)ps_malloc(size), *movie = (uint8_t *)ps_malloc(frames * BYTES);
  size_t got = 0;
  if (packed && movie) {
    WiFiClient *stream = http.getStreamPtr();
    for (uint32_t t0 = millis(); got < (size_t)size && millis() - t0 < 8000;) {
      size_t avail = stream->available();
      if (avail) {
        got += stream->readBytes(packed + got, min(avail, (size_t)size - got));
      } else {
        delay(1);
      }
    }
  }
  http.end();
  bool ok = got == (size_t)size && inflateInto(movie, frames * BYTES, packed, size);
  free(packed);
  if (ok) {
    uint32_t t0 = millis();
    for (;;) {  // 照時間挑該播的那一格：畫得比較慢時會跳格，不會變慢動作
      uint32_t i = (millis() - t0) / stepMs;
      if (i >= (uint32_t)frames) break;
      stagePresent(movie + i * BYTES);
      stageIdle();
      int32_t wait = (int32_t)(t0 + (i + 1) * stepMs - millis());
      if (wait > 0) delay(wait);
    }
  }
  Serial.printf("clip: %s, %d frames, %s\n", id.c_str(), frames, ok ? "played" : "failed");
  free(movie);
  return ok;
}

// ---------- 離線時鐘 ----------

struct Rgb {
  float r, g, b;
};

static Rgb mix(const Rgb &a, const Rgb &b, float t) {
  return {a.r + (b.r - a.r) * t, a.g + (b.g - a.g) * t, a.b + (b.b - a.b) * t};
}

static void dot(uint8_t *out, int x, int y, const Rgb &c) {
  if (x < 0 || y < 0 || x >= W || y >= H) return;
  uint8_t *p = out + y * ROW + x * 3;
  p[0] = c.r;
  p[1] = c.g;
  p[2] = c.b;
}

// 一天的天色，和伺服器 render.py 的 SKY 一樣
static void sky(float h, Rgb &top, Rgb &bottom) {
  static const struct {
    float h;
    Rgb a, b;
  } S[] = {{0, {120, 110, 255}, {70, 80, 220}},     {5, {140, 120, 255}, {255, 130, 170}},
           {7, {255, 170, 190}, {255, 200, 90}},    {10, {255, 255, 255}, {110, 200, 255}},
           {15, {255, 255, 255}, {110, 200, 255}},  {17.5, {255, 210, 110}, {255, 100, 90}},
           {19, {255, 130, 160}, {150, 100, 255}},  {22, {150, 170, 255}, {100, 100, 255}},
           {24, {120, 110, 255}, {70, 80, 220}}};
  int i = 0;
  while (h > S[i + 1].h) i++;
  float t = (h - S[i].h) / (S[i + 1].h - S[i].h);
  top = mix(S[i].a, S[i + 1].a, t);
  bottom = mix(S[i].b, S[i + 1].b, t);
}

static void bigDigit(uint8_t *out, int x, int y, int n, int scale, const Rgb &top, const Rgb &bottom) {
  for (int ry = 0; ry < 14 * scale; ry++) {
    Rgb c = mix(top, bottom, ry / (14.0f * scale - 1));
    for (int rx = 0; rx < 8 * scale; rx++)
      if (BOLD_DIGITS[n][ry / scale] >> (7 - rx / scale) & 1) dot(out, x + rx, y + ry, c);
  }
}

static const SmallGlyph *glyph(uint16_t code) {
  for (const SmallGlyph &g : SMALL_GLYPHS)
    if (g.code == code) return &g;
  return nullptr;
}

// 畫一行 UTF-8 小字，回傳寬度；out = nullptr 時只量寬度
static int smallText(uint8_t *out, int x, int y, const char *s, const Rgb &c) {
  int x0 = x;
  while (*s) {
    uint8_t b = *s++;
    uint16_t code = b;
    if (b >= 0xE0 && s[0] && s[1]) {
      code = (b & 0x0F) << 12 | (s[0] & 0x3F) << 6 | (s[1] & 0x3F);
      s += 2;
    } else if (b >= 0xC0 && s[0]) {
      code = (b & 0x1F) << 6 | (s[0] & 0x3F);
      s += 1;
    }
    const SmallGlyph *g = glyph(code);
    if (!g) continue;
    if (out)
      for (int ry = 0; ry < 14; ry++)
        for (int rx = 0; rx < 16; rx++)
          if (g->rows[ry] >> (15 - rx) & 1) dot(out, x + rx, y + ry, c);
    x += g->advance;
  }
  return x - x0;
}

void stageClock(uint8_t *out, time_t local, bool hasClimate, float temp, float hum, const char *note) {
  static const char *DAYS[] = {"日", "一", "二", "三", "四", "五", "六"};
  memset(out, 0, BYTES);
  struct tm t;
  gmtime_r(&local, &t);  // local 已經加上時區
  Rgb top, bottom;
  sky(t.tm_hour + t.tm_min / 60.0f, top, bottom);
  const int total = 84 + 6 + 18, x = (W - total) / 2, y = 2;  // 和伺服器的時鐘頁同一個位置
  const int dx[] = {0, 20, 48, 68}, n[] = {t.tm_hour / 10, t.tm_hour % 10, t.tm_min / 10, t.tm_min % 10};
  for (int i = 0; i < 4; i++) bigDigit(out, x + dx[i], y, n[i], 2, top, bottom);
  for (int ry = 0; ry < 28; ry++)
    if (ry / 2 == 3 || ry / 2 == 4 || ry / 2 == 9 || ry / 2 == 10)
      for (int rx = 0; rx < 4; rx++) dot(out, x + 40 + rx, y + ry, mix(top, bottom, ry / 27.0f));
  Rgb sec = mix(bottom, {0, 0, 0}, 0.25f);
  bigDigit(out, x + 90, y + 14, t.tm_sec / 10 % 10, 1, sec, sec);
  bigDigit(out, x + 100, y + 14, t.tm_sec % 10, 1, sec, sec);
  for (int i = 0; i < total; i++) dot(out, x + i, 33, i <= (total - 1) * t.tm_sec / 59 ? bottom : Rgb{40, 40, 46});

  char date[32], env[24] = "";
  snprintf(date, sizeof(date), "%d/%d 週%s", t.tm_mon + 1, t.tm_mday, DAYS[t.tm_wday]);
  if (hasClimate) snprintf(env, sizeof(env), "%.1f° %.0f%%", temp, hum);
  int dw = smallText(nullptr, 0, 0, date, top), ew = smallText(nullptr, 0, 0, env, top);
  int at = (W - dw - (ew ? 8 + ew : 0)) / 2;
  smallText(out, at, 35, date, {190, 190, 190});
  if (ew) smallText(out, at + dw + 8, 35, env, mix(bottom, {255, 255, 255}, 0.3f));
  smallText(out, (W - smallText(nullptr, 0, 0, note, top)) / 2, H - 14, note, {150, 60, 60});
}

#endif
