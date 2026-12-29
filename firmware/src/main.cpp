// 點陣比分看板韌體：從伺服器抓 RGB565 畫面，顯示在 HUB75 LED 面板上。
// 中文字型與版面都在伺服器處理，這裡只負責連網、抓圖、畫圖、換頁。

#include <Arduino.h>
#include <ArduinoOTA.h>
#include <ESP32-HUB75-MatrixPanel-I2S-DMA.h>
#include <ESPmDNS.h>
#include <HTTPClient.h>
#include <Preferences.h>
#include <WiFi.h>
#include <WiFiManager.h>
#include <esp_wifi.h>

#include "chime.h"
#include "config.h"
#include "sensors.h"
#include "stage.h"

static MatrixPanel_I2S_DMA *display = nullptr;
static Preferences prefs;
static char serverUrl[128] = DEFAULT_SERVER_URL;
#if RICH_DISPLAY
static const size_t FRAME_BYTES = FRAME_W * FRAME_H * 3;  // RGB888
static uint8_t *frame = nullptr, *rx = nullptr;           // 放在 PSRAM
static uint8_t *stageTmp = nullptr;                       // 動畫和離線時鐘的暫存畫面
#else
static const size_t FRAME_BYTES = FRAME_W * FRAME_H * 2;  // RGB565
static uint8_t frameBuf[FRAME_BYTES] __attribute__((aligned(4)));
static uint8_t *frame = frameBuf;
static uint8_t *rx = frameBuf;  // 下載用的緩衝區：有記憶體就另外配一塊，下載失敗時 frame 才不會被寫壞（才能重畫加上斷線紅點）
#endif
static bool screenValid = false;  // 面板上現在就是 frame 的內容（不是文字訊息、跑馬燈或離線時鐘）：才能從它接著做轉場
static char anim[8] = "";         // 新畫面的轉場種類（X-Anim）
static String rollSpec;           // 新畫面的數字位置（X-Roll）
static String clipId;             // 等著播的全螢幕動畫（X-Clip-Id）
static int32_t tzOffset = 8 * 3600;  // 與 UTC 差幾秒、溫度校正值：伺服器給的，離線時鐘用
static float tempOffset = 0;
static uint32_t drawMs = 0;  // 畫一整張畫面要多久（回報給伺服器，除錯用）

static int page = 0;   // 下一次要抓的頁
static int shown = 0;  // 目前顯示中的頁
static int pageCount = 1;
static uint32_t holdUntil = 0;
static uint32_t refreshMs = 0;    // 伺服器要求的重抓間隔：這頁有進行中的比賽時，停留期間定期更新比分
static uint32_t nextRefresh = 0;
static bool paused = false;
static int fails = 0;
static bool redo = false;       // 下一次抓畫面改成重抓目前這頁（跑馬燈跑完）
static bool offline = false;    // 最近一次抓畫面失敗：右上角畫一個紅點
static char shownId[64] = "";   // 目前顯示中的頁面編號（伺服器的 X-Page-Id），重抓用 ?id=，下一頁用 ?after=
static char frameVer[16] = "";  // 目前畫面的版本（X-Frame-Ver），重抓時帶上，畫面沒變伺服器就回 304
static uint8_t brightness = 128;
static uint32_t panelHz = 0;  // 面板實際使用的時脈
static uint32_t scanHz = 0;   // 每秒掃描幾次整張畫面（算出來的，回報給伺服器）
static uint32_t lastDiscover = 0;  // 上次在區網找伺服器的時間

// 斷線自救：WiFi 有時會「顯示已連線、其實不通」，這時只重試伺服器沒有用，要重連 WiFi 或重開機
static bool outage = false;         // 正在斷線中（從第一次抓不到畫面或 WiFi 斷掉算起，抓到畫面才結束）
static uint32_t outageStart = 0;    // 這次斷線開始的時間
static uint32_t deadSince = 0;      // 從何時起「WiFi 顯示已連線卻不通」；WiFi 真的斷掉時重新計時
static uint32_t lastWifiRetry = 0;  // 這次斷線中，上次重連 WiFi 的時間
static int wifiRetries = 0;         // 這次斷線中，已經重連 WiFi 幾次
static bool everOnline = false;     // 這次開機後抓到過畫面

// 整點跑馬燈：伺服器在畫面回應標頭告訴看板「還有幾毫秒要跑」，時間到再下載長圖、在看板上自己捲動
static String marqueePendingId;  // 等待中的跑馬燈編號
static String marqueeLastId;     // 已經跑過的編號（整點後 30 秒內伺服器會重複告知，靠這個避免重跑）
static uint32_t marqueeDueAt = 0;
static bool marqueeDue = false;

// ---------- 顯示 ----------

#if PANEL_FAST_CLOCK
// 函式庫把最暗的幾個位元都亮一樣久，暗色不準；要準就得多掃很多次，更新率會掉到 44Hz，整片看起來在閃。
// 這裡改成自己控制每個位元的 OE（點亮）時間：暗的位元真的亮短一點，掃描次數少，更新率和暗色都顧得到。
// 函式庫沒有開放寫入緩衝區，用 C++ 允許的「明確實體化」取得它的 getRowDataPtr（所以 platformio.ini 鎖定函式庫版本）
struct RowPtrTag {
  typedef uint16_t *(MatrixPanel_I2S_DMA::*type)(uint8_t, uint8_t) const;
  friend type memberOf(RowPtrTag);
};
template <typename Tag, typename Tag::type M>
struct Expose {
  friend typename Tag::type memberOf(Tag) { return M; }
};
template struct Expose<RowPtrTag, &MatrixPanel_I2S_DMA::getRowDataPtr>;

// 背景緩衝區裡，某一列（0-31，同時管上下兩半）某個位元的資料
static inline uint16_t *planeRow(int row, int bit) { return (display->*memberOf(RowPtrTag()))(row, bit); }

static uint16_t levels[256];             // 0-255 的顏色 → 要點亮哪幾個位元，實際亮度才會最接近人眼感受的曲線
static int transitionBit = 0;            // 這個位元（含）以下，每張畫面只掃一次
static int oeWidth[PANEL_BITS];          // 每個位元一次亮幾個時脈
static uint32_t scanMs = 16;             // 掃完一整張畫面要幾毫秒（無條件進位）
static uint8_t oeVersion = 0;            // 亮度每改一次加一
static struct {
  const uint16_t *buf;
  uint8_t version;
} oeDone[2] = {};                        // 兩塊緩衝區各自套用到哪一版的亮度

// 函式庫開始掃描後呼叫一次：照它的算法求出 transitionBit，再算真正的更新率（它自己的公式少算了重複掃描的部分）
static void measureScan(uint32_t hz, int minRefresh) {
  for (transitionBit = 0; transitionBit < PANEL_BITS - 1; transitionBit++) {
    uint32_t latches = PANEL_BITS;
    for (int i = transitionBit + 1; i < PANEL_BITS; i++) latches += 1u << (i - transitionBit - 1);
    int nsRow = latches * (FRAME_W * (int)(1000000000000ULL / hz) / 1000);
    if ((int)(1000000000UL / (nsRow * (FRAME_H / 2))) >= minRefresh) break;
  }
  uint32_t sweeps = transitionBit + 1;
  for (int i = transitionBit + 1; i < PANEL_BITS; i++) sweeps += 1u << (i - transitionBit);
  uint32_t realHz = hz >= 20000000 ? 160000000 / 7 : 160000000 / 10;  // 函式庫實際設定的除頻
  uint32_t clocks = sweeps * FRAME_W * (FRAME_H / 2);
  scanHz = realHz / clocks;
  scanMs = 1000 / scanHz + 1;
  Serial.printf("panel: %d bits, transition bit %d, %lu Hz\n", PANEL_BITS, transitionBit, (unsigned long)scanHz);
}

// 改亮度：只算好數字，實際在下一次 panelFlip() 寫進緩衝區，所以呼叫端要接著重畫
static void panelBrightness(uint8_t b) {
  const int full = max(PANEL_MIN_OE, (FRAME_W - 2 * PANEL_BLANKING) * b / 255);
  static uint16_t on[1 << PANEL_BITS];  // 每種位元組合合計亮多久
  int weight[PANEL_BITS], total = 0;
  for (int i = 0; i < PANEL_BITS; i++) {
    int below = transitionBit - i;
    oeWidth[i] = below > 0 ? max(PANEL_MIN_OE, (full + (1 << below) / 2) >> below) : full;
    total += weight[i] = below > 0 ? oeWidth[i] : full << -below;
  }
  on[0] = 0;
  for (int p = 1; p < 1 << PANEL_BITS; p++) {
    int low = __builtin_ctz(p);
    on[p] = on[p & (p - 1)] + weight[low];
  }
  for (int v = 0; v < 256; v++) {
    float l = v * 100.0f / 255;
    int want = lroundf((l <= 8 ? l / 903.3f : powf((l + 16) / 116, 3)) * total);  // CIE 1931
    int best = INT32_MAX;
    for (int p = 0; p < 1 << PANEL_BITS; p++) {
      int err = abs(on[p] - want);
      if (err < best) best = err, levels[v] = p;
    }
  }
  oeVersion++;
}

static void panelFlip() {
  const uint16_t *buf = planeRow(0, 0);
  int slot = oeDone[0].buf == buf || !oeDone[0].buf ? 0 : 1;
  if (oeDone[slot].buf != buf || oeDone[slot].version != oeVersion) {
    for (int bit = 0; bit < PANEL_BITS; bit++) {
      // 送出這個位元的資料時，面板上亮的是「前一個」送完的位元，所以點亮時間要錯開一格
      int width = oeWidth[bit ? bit - 1 : PANEL_BITS - 1];
      int from = (FRAME_W - width) / 2, to = from + width;
      for (int row = 0; row < FRAME_H / 2; row++) {
        uint16_t *p = planeRow(row, bit);
        for (int x = 0; x < FRAME_W; x++) p[x] = x >= from && x < to ? p[x] & BITMASK_OE_CLEAR : p[x] | BIT_OE;
      }
    }
    oeDone[slot].buf = buf;
    oeDone[slot].version = oeVersion;
  }
  display->flipDMABuffer();
}

static inline void put(int x, int y, uint16_t c) {
  uint8_t r5 = c >> 11, g6 = c >> 5 & 0x3F, b5 = c & 0x1F;
  uint16_t r = levels[r5 << 3 | r5 >> 2], g = levels[g6 << 2 | g6 >> 4], b = levels[b5 << 3 | b5 >> 2];
  const int shift = y < FRAME_H / 2 ? BITS_RGB1_OFFSET : BITS_RGB2_OFFSET;
  const uint16_t keep = ~(7 << shift);
  for (int bit = 0; bit < PANEL_BITS; bit++) {
    uint16_t *p = planeRow(y % (FRAME_H / 2), bit) + x;
    *p = (*p & keep) | ((r >> bit & 1) | (g >> bit & 1) << 1 | (b >> bit & 1) << 2) << shift;
  }
}

// 整張 RGB888 畫面寫進背景緩衝區
static void putFrame(const uint8_t *rgb) {
  static uint16_t c[6][FRAME_W];
  for (int row = 0; row < FRAME_H / 2; row++) {
    const uint8_t *top = rgb + row * FRAME_W * 3, *low = top + FRAME_H / 2 * FRAME_W * 3;
    for (int x = 0; x < FRAME_W; x++)
      for (int k = 0; k < 3; k++) c[k][x] = levels[*top++], c[k + 3][x] = levels[*low++];
    for (int bit = 0; bit < PANEL_BITS; bit++) {
      uint16_t *p = planeRow(row, bit);
      for (int x = 0; x < FRAME_W; x++) {
        p[x] = (p[x] & BITMASK_RGB12_CLEAR) | (c[0][x] >> bit & 1) | (c[1][x] >> bit & 1) << 1 |
               (c[2][x] >> bit & 1) << 2 | (c[3][x] >> bit & 1) << 3 | (c[4][x] >> bit & 1) << 4 |
               (c[5][x] >> bit & 1) << 5;
      }
    }
  }
}
#else
static void panelBrightness(uint8_t b) { display->setBrightness8(b); }
static void panelFlip() { display->flipDMABuffer(); }
static inline void put(int x, int y, uint16_t c) { display->drawPixel(x, y, c); }
#endif

static void setupDisplay() {
  HUB75_I2S_CFG cfg(PANEL_RES_X, PANEL_RES_Y, PANEL_CHAIN);
#if defined(BOARD_MATRIXPORTAL_S3)
  // R1, G1, B1, R2, G2, B2, A, B, C, D, E, LAT, OE, CLK
  cfg.gpio = {42, 41, 40, 38, 39, 37, 45, 36, 48, 35, 21, 47, 14, 2};
#elif defined(BOARD_WAVESHARE_S3)
  // 微雪 ESP32-S3-RGB-Matrix（腳位依微雪文件；E 腳是 GPIO 9）
  // R1, G1, B1, R2, G2, B2, A, B, C, D, E, LAT, OE, CLK
  cfg.gpio = {4, 5, 6, 7, 15, 16, 18, 8, 3, 42, 9, 40, 2, 41};
#else
  // ESP32 Trinity／一般 ESP32：函式庫預設腳位，64x64 面板的 E 腳接 GPIO 18（Trinity 官方範例同設定）
  cfg.gpio.e = 18;
#endif
#ifdef PANEL_DRIVER_FM6126A
  cfg.driver = HUB75_I2S_CFG::FM6126A;
#endif
  cfg.clkphase = PANEL_CLKPHASE;
  cfg.double_buff = true;  // 先畫在背景緩衝區再切換，換頁不會閃爍
#if PANEL_FAST_CLOCK
  cfg.i2sspeed = HUB75_I2S_CFG::HZ_20M;
  cfg.latch_blanking = PANEL_BLANKING;
  cfg.min_refresh_rate = PANEL_MIN_REFRESH;
  cfg.setPixelColorDepthBits(PANEL_BITS);
#endif
  display = new MatrixPanel_I2S_DMA(cfg);
  bool ok = display->begin();
#if PANEL_FAST_CLOCK
  if (!ok || heap_caps_get_free_size(MALLOC_CAP_INTERNAL) < PANEL_MIN_FREE_HEAP) {
    Serial.printf("panel: only %u bytes left at 20 MHz, using 16 MHz\n",
                  (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL));
    delete display;
    cfg.i2sspeed = HUB75_I2S_CFG::HZ_16M;
    display = new MatrixPanel_I2S_DMA(cfg);
    ok = display->begin();
  }
  panelHz = cfg.i2sspeed;
  measureScan(panelHz, cfg.min_refresh_rate);
#endif
  if (!ok) {
    // 一般 ESP32 只能用內部 RAM（約 200KB），128x64 雙緩衝放不下時改用單緩衝
    Serial.println("double buffer alloc failed, fallback to single buffer");
    delete display;
    cfg.double_buff = false;
    display = new MatrixPanel_I2S_DMA(cfg);
    display->begin();
  }
  panelBrightness(brightness);
  display->clearScreen();
  panelFlip();
  display->clearScreen();
}

// ---------- 離線時鐘 ----------
// 連不到伺服器時，另一條執行緒每 0.25 秒畫一次時鐘：loop() 忙著重連 WiFi、找伺服器時，秒數照樣會走

static volatile bool offlineOn = false;
static SemaphoreHandle_t panelLock = nullptr;

#if RICH_DISPLAY
static uint32_t lastFlip = 0;

void stagePresent(const uint8_t *rgb) {
  // 切換之後，舊的那塊緩衝區還會再掃描一次才換掉，太早畫會看到撕裂
  int32_t early = (int32_t)scanMs - (int32_t)(millis() - lastFlip);
  if (early > 0) delay(early);
  uint32_t t0 = millis();
  putFrame(rgb);
  if (offline) display->fillRect(FRAME_W - 2, 0, 2, 2, 0xF800);
  drawMs = millis() - t0;
  panelFlip();
  lastFlip = millis();
}

static void offlineTask(void *) {
  for (;;) {
    if (offlineOn) {
      xSemaphoreTake(panelLock, portMAX_DELAY);
      if (offlineOn) {
        float t = 0, h = 0;
        bool have = climateRead(t, h);
        if (have) {  // 和伺服器的 climate.py 一樣：溫度校正後，相對濕度跟著換算
          float fixed = t + tempOffset;
          h = constrain(h * expf(17.62f * t / (243.12f + t) - 17.62f * fixed / (243.12f + fixed)), 0.0f, 100.0f);
          t = fixed;
        }
        stageClock(stageTmp, time(nullptr) + tzOffset, have, t, h,
                   WiFi.status() == WL_CONNECTED ? "伺服器離線" : "WiFi 斷線");
        stagePresent(stageTmp);
      }
      xSemaphoreGive(panelLock);
    }
    vTaskDelay(pdMS_TO_TICKS(250));
  }
}
#endif

// 有時間就改顯示時鐘，回傳 true；不行（沒有時間、板子不支援）就回傳 false，呼叫端照舊顯示文字
static bool offlineStart() {
#if RICH_DISPLAY
  if (!panelLock || !timeValid()) return false;
  if (!strcmp(shownId, "dnd")) return true;  // 勿擾中斷線：維持全黑
  screenValid = false;
  offlineOn = true;
  return true;
#else
  return false;
#endif
}

static void offlineStop() {
  if (!offlineOn) return;
  offlineOn = false;
  xSemaphoreTake(panelLock, portMAX_DELAY);  // 等它畫完手上這一格
  xSemaphoreGive(panelLock);
}

static void showText(const char *line1, const char *line2 = nullptr, uint16_t color = 0xFFE0) {
  // 離線時鐘顯示中、或勿擾中斷線（要維持全黑）：不用文字訊息蓋掉
  if (offlineOn || (offline && !strcmp(shownId, "dnd"))) return;
  screenValid = false;
  display->clearScreen();
  display->setTextWrap(false);
  display->setTextSize(1);
  display->setTextColor(color);
  display->setCursor(2, 2);
  display->print(line1);
  if (line2) {
    display->setTextColor(0x8410);
    display->setCursor(2, 14);
    display->print(line2);
  }
  panelFlip();
}

static void drawFrame() {
#if RICH_DISPLAY
  stagePresent(frame);
#else
  const uint16_t *px = reinterpret_cast<const uint16_t *>(frame);
  for (int y = 0; y < FRAME_H; y++) {
    for (int x = 0; x < FRAME_W; x++) put(x, y, *px++);
  }
  if (offline) display->fillRect(FRAME_W - 2, 0, 2, 2, 0xF800);  // 連不到伺服器：右上角紅點
  panelFlip();
#endif
  screenValid = true;
}

void stageIdle() { chimeLoop(serverUrl); }

// 剛下載好的畫面（rx）換到面板上：換頁做轉場、同一頁的數字變了就滾動，最後收進 frame
static void showNewFrame(bool pageChanged) {
#if RICH_DISPLAY
  if (screenValid && !offline) {
    if (pageChanged && anim[0]) {
      stageTransition(frame, rx, stageTmp, anim);
    } else if (!pageChanged && rollSpec.length()) {
      stageRoll(frame, rx, stageTmp, rollSpec.c_str());
    }
  }
#endif
  if (rx != frame) memcpy(frame, rx, FRAME_BYTES);
  drawFrame();
}

// ---------- 設定 ----------

static void loadSettings() {
  prefs.begin("scoreboard", true);
  String s = prefs.getString("server", DEFAULT_SERVER_URL);
  tzOffset = prefs.getInt("tz", tzOffset);
  prefs.end();
  strlcpy(serverUrl, s.c_str(), sizeof(serverUrl));
}

static void saveSettings() {
  prefs.begin("scoreboard", false);
  prefs.putString("server", serverUrl);
  prefs.end();
}

// 全收模式（promiscuous）收到的封包不用處理，正常連線的資料照樣走原本的路
static void ignorePacket(void *, wifi_promiscuous_pkt_type_t) {}

// WiFi 每次啟動（連線、開設定頁、重連）功率都會回到預設值，所以在啟動事件裡設定。
// 全收模式一定要開：2026/12/25 在這塊板子上實測，一般模式常漏掉路由器單獨傳給它的封包（抓伺服器資料 240 次只成功
// 13 次），全收模式 90 次全部成功。換 MAC、省電、頻寬、b/g/n、功率都沒用，換 Arduino-ESP32 3.x（IDF 5.5）的
// 驅動程式也一樣（一般 0/50、全收 50/50），所以多半是這顆晶片的位址過濾有問題。要一直開著，開一下再關沒有用
static void applyWifiRadio(arduino_event_id_t event) {
  bool ok = WiFi.setTxPower(WIFI_TX_POWER);
  wifi_ps_type_t ps = WIFI_PS_NONE;
  esp_wifi_set_ps(WIFI_PS_NONE);
  esp_wifi_get_ps(&ps);
  wifi_promiscuous_filter_t filter = {WIFI_PROMIS_FILTER_MASK_MGMT | WIFI_PROMIS_FILTER_MASK_DATA};
  esp_wifi_set_promiscuous_filter(&filter);
  esp_wifi_set_promiscuous_rx_cb(ignorePacket);
  esp_wifi_set_promiscuous(true);
  bool rxAll = false;
  esp_wifi_get_promiscuous(&rxAll);
  Serial.printf("WiFi radio: %s tx=%.2f dBm (%s) sleep=%s rxall=%s\n", event == ARDUINO_EVENT_WIFI_AP_START ? "AP" : "STA",
                WiFi.getTxPower() / 4.0f, ok ? "ok" : "failed", ps == WIFI_PS_NONE ? "off" : "on", rxAll ? "on" : "off");
}

static void setupWifi() {
  WiFi.setSleep(false);  // 關掉 WiFi 省電模式，抓畫面和無線更新都比較穩（要在 WiFi 啟動前就設好）
  WiFi.onEvent(applyWifiRadio, ARDUINO_EVENT_WIFI_STA_START);
  WiFi.onEvent(applyWifiRadio, ARDUINO_EVENT_WIFI_AP_START);
  WiFi.onEvent(applyWifiRadio, ARDUINO_EVENT_WIFI_STA_CONNECTED);
  WiFiManager wm;
  pinMode(PIN_BTN_RESET, INPUT_PULLUP);
  // 開機後 2 秒內按住 BOOT = 清除 WiFi 設定。
  // 不能在接上電源「之前」就按著：BOOT 是 GPIO0，開機那一刻按著 ESP32 會進入燒錄模式
  bool reset = false;
  for (uint32_t t0 = millis(); millis() - t0 < 2000 && !reset; delay(20)) reset = digitalRead(PIN_BTN_RESET) == LOW;
  if (reset) {
    showText("RESET WIFI");
    wm.resetSettings();
    delay(1000);
  }

  WiFiManagerParameter serverParam("server", "看板伺服器網址（留空 = 自動尋找；例: http://192.168.1.100:8080）",
                                   serverUrl, sizeof(serverUrl) - 1);
  wm.addParameter(&serverParam);
  bool shouldSave = false;
  wm.setSaveParamsCallback([&]() { shouldSave = true; });
  wm.setConfigPortalTimeout(300);
  // 連不上先多試幾次再進設定頁，避免一次失敗就卡在設定頁 5 分鐘
  wm.setConnectTimeout(10);
  wm.setConnectRetries(6);

  char apName[32];
  snprintf(apName, sizeof(apName), "Scoreboard-%04X", (uint16_t)(ESP.getEfuseMac() & 0xFFFF));
  showText("CONNECTING", apName, 0x07FF);
  wm.setAPCallback([&](WiFiManager *) { showText("WiFi SETUP", apName, 0x07FF); });

  if (!wm.autoConnect(apName)) {
    showText("WiFi FAIL", "rebooting");
    delay(3000);
    ESP.restart();
  }
  if (shouldSave) {
    strlcpy(serverUrl, serverParam.getValue(), sizeof(serverUrl));
    // 去掉尾端斜線
    size_t n = strlen(serverUrl);
    while (n > 0 && serverUrl[n - 1] == '/') serverUrl[--n] = 0;
    saveSettings();
  }
  showText("WiFi OK", WiFi.localIP().toString().c_str(), 0x07E0);
  delay(800);
}

// ---------- OTA 無線更新 ----------

static void drawOtaProgress(unsigned int done, unsigned int total) {
  static int lastPct = -1;
  int pct = total ? (int)((uint64_t)done * 100 / total) : 0;
  if (pct == lastPct) return;
  lastPct = pct;
  char line[16];
  snprintf(line, sizeof(line), "%d%%", pct);
  display->clearScreen();
  display->setTextColor(0x07FF);
  display->setCursor(2, 2);
  display->print("OTA UPDATE");
  display->setTextColor(0xFFFF);
  display->setCursor(2, 14);
  display->print(line);
  // 進度條
  const int x = 2, y = 30, w = FRAME_W - 4, h = 6;
  display->drawRect(x, y, w, h, 0x8410);
  display->fillRect(x + 1, y + 1, (w - 2) * pct / 100, h - 2, 0x07E0);
  panelFlip();
}

static void setupOta() {
  ArduinoOTA.setHostname(OTA_HOSTNAME);
  ArduinoOTA.setPassword(OTA_PASSWORD);
  ArduinoOTA.onStart([]() {
    Serial.println("OTA start");
    offlineStop();
    screenValid = false;
    drawOtaProgress(0, 1);
  });
  ArduinoOTA.onProgress(drawOtaProgress);
  ArduinoOTA.onEnd([]() { showText("OTA DONE", "rebooting...", 0x07E0); });
  ArduinoOTA.onError([](ota_error_t err) {
    const char *msg = err == OTA_AUTH_ERROR      ? "wrong password"
                      : err == OTA_BEGIN_ERROR   ? "begin failed"
                      : err == OTA_CONNECT_ERROR ? "connect failed"
                      : err == OTA_RECEIVE_ERROR ? "receive failed"
                                                 : "end failed";
    Serial.printf("OTA error %u: %s\n", err, msg);
    showText("OTA FAIL", msg, 0xF800);
    holdUntil = millis() + 5000;  // 錯誤訊息停 5 秒再回到比分畫面
  });
  ArduinoOTA.begin();
  Serial.printf("OTA ready: %s.local (%s)\n", OTA_HOSTNAME, WiFi.localIP().toString().c_str());
}

// ---------- 自動尋找伺服器（mDNS）----------

// 在區網找廣播 _ballled._tcp 的伺服器；找到就改用它並存起來。ArduinoOTA.begin() 已經啟動 mDNS。
// 查詢最多會卡 3 秒左右，所以只在開機（沒設定網址）和連不到伺服器時才找。
static bool discoverServer() {
  lastDiscover = millis();
  int n = MDNS.queryService("ballled", "tcp");
  if (n <= 0) {
    Serial.println("mDNS: no server found");
    return false;
  }
  char url[sizeof(serverUrl)];
  snprintf(url, sizeof(url), "http://%s:%u", MDNS.IP(0).toString().c_str(), MDNS.port(0));
  Serial.printf("mDNS: found %s (%s)\n", url, MDNS.hostname(0).c_str());
  if (strcmp(url, serverUrl) != 0) {
    strlcpy(serverUrl, url, sizeof(serverUrl));
    saveSettings();
  }
  return true;
}

// ---------- 整點跑馬燈 ----------

static void marqueeOnHeaders(long inMs, const String &id) {
  if (id.isEmpty() || inMs < 0) {
    marqueeDue = false;
    return;
  }
  if (id == marqueeLastId) return;
  marqueePendingId = id;
  marqueeDueAt = millis() + (uint32_t)inMs;  // 每次回應都重新校正倒數
  marqueeDue = true;
}

// 時間到就下載長圖並捲動，捲完回傳 true（呼叫端要重新抓畫面）
static bool runMarquee() {
  if (!marqueeDue || (int32_t)(millis() - marqueeDueAt) < 0) return false;
  marqueeDue = false;
  marqueeLastId = marqueePendingId;
  if ((int32_t)(millis() - marqueeDueAt) > 60000) return false;  // 晚太久就不跑了

  HTTPClient http;
  String url = String(serverUrl) + "/marquee.bin?id=" + marqueeLastId;
  if (!http.begin(url)) return false;
  const char *keys[] = {"X-Marquee-Step-Ms", "X-Marquee-Repeat"};
  http.collectHeaders(keys, 2);
  http.setTimeout(6000);
  int code = http.GET();
  int size = http.getSize();
  const int col = FRAME_H * 2;  // 長圖一欄的位元組數
  if (code != 200 || size < FRAME_W * col || size % col || size > 512 * 1024) {
    Serial.printf("marquee: GET %s -> %d (size %d)\n", url.c_str(), code, size);
    http.end();
    return false;
  }
  uint16_t *strip = (uint16_t *)(psramFound() ? ps_malloc(size) : malloc(size));
  if (!strip) {
    Serial.println("marquee: out of memory");
    http.end();
    return false;
  }
  uint8_t *buf = reinterpret_cast<uint8_t *>(strip);
  WiFiClient *stream = http.getStreamPtr();
  size_t got = 0;
  uint32_t t0 = millis();
  while (got < (size_t)size && millis() - t0 < 6000) {
    size_t avail = stream->available();
    if (avail) {
      got += stream->readBytes(buf + got, min(avail, (size_t)size - got));
    } else {
      delay(1);
    }
  }
  int stepMs = constrain((int)http.header("X-Marquee-Step-Ms").toInt(), 5, 200);
  int repeat = constrain((int)http.header("X-Marquee-Repeat").toInt(), 1, 10);
  http.end();
  if (got != (size_t)size) {
    free(strip);
    return false;
  }

  const int w = size / col;
  offlineStop();
  screenValid = false;
  Serial.printf("marquee: %s, %d px wide, %d ms/step x%d\n", marqueeLastId.c_str(), w, stepMs, repeat);
  for (int r = 0; r < repeat; r++) {
    uint32_t next = millis();
    for (int off = 0; off <= w - FRAME_W; off++) {
      for (int y = 0; y < FRAME_H; y++) {
        const uint16_t *row = &strip[y * w + off];
        for (int x = 0; x < FRAME_W; x++) put(x, y, row[x]);
      }
      panelFlip();
      ArduinoOTA.handle();
      chimeLoop(serverUrl);  // 報時和跑馬燈同時開始，聲音在背景播放
      next += stepMs;
      int32_t wait = (int32_t)(next - millis());
      if (wait > 0) delay(wait);
    }
  }
  free(strip);
  return true;
}

// ---------- 網路 ----------

static String urlEncode(const char *s) {
  String out;
  for (; *s; s++) {
    char c = *s;
    if (isalnum((unsigned char)c) || c == '-' || c == '_' || c == '.' || c == ':') {
      out += c;
    } else {
      char hex[4];
      snprintf(hex, sizeof(hex), "%%%02X", (uint8_t)c);
      out += hex;
    }
  }
  return out;
}

enum FetchResult { FETCH_FAIL, FETCH_NEW, FETCH_SAME };

// refresh = true：重抓目前這頁（畫面沒變伺服器回 304 → FETCH_SAME）；false：要下一頁。
// 成功時更新 frame[]、總頁數 / 停留時間 / 重抓間隔 / 亮度；moved = 伺服器給的是另一頁（原本那頁不見了、被插隊）
static FetchResult fetchFrame(bool refresh, uint32_t &holdMs, bool &moved, bool &pageChanged) {
  pageChanged = false;
  if (!serverUrl[0]) return FETCH_FAIL;  // 還沒找到伺服器
  HTTPClient http;
  // 新伺服器看 id / after，舊伺服器只看 page，兩種都帶
  String url = String(serverUrl) + "/frame?page=" + (refresh ? shown : page);
  if (refresh) {
    url += String("&id=") + urlEncode(shownId) + "&v=" + frameVer;
  } else {
    url += String("&after=") + urlEncode(shownId);
  }
#if RICH_DISPLAY
  url += "&fmt=888";
#endif
  if (!http.begin(url)) return FETCH_FAIL;
  http.addHeader("X-Board-Heap", String(heap_caps_get_free_size(MALLOC_CAP_INTERNAL)));  // 伺服器 /api/status 看得到
  http.addHeader("X-Board-Clock", String(panelHz / 1000000));
  http.addHeader("X-Board-Draw", String(drawMs));
  http.addHeader("X-Board-Scan", String(scanHz));
  http.addHeader("X-Board-Fw", FW_VERSION);
  float temp, hum;
  if (climateRead(temp, hum)) {
    http.addHeader("X-Board-Temp", String(temp, 2));
    http.addHeader("X-Board-Humidity", String(hum, 1));
  }
  const char *keys[] = {"X-Pages",    "X-Hold-Ms",   "X-Brightness",   "X-Refresh-Ms", "X-Chime-In",  "X-Chime-Id",
                        "X-Chime-Ver", "X-Chime-Volume", "X-Marquee-In", "X-Marquee-Id", "X-Page",      "X-Page-Id",
                        "X-Frame-Ver", "X-Anim",     "X-Roll",         "X-Clip-Id",    "X-Time",      "X-Tz",
                        "X-Temp-Offset", "X-Say-Id", "X-Say-Volume"};
  http.collectHeaders(keys, sizeof(keys) / sizeof(keys[0]));
  http.setConnectTimeout(3000);
  http.setTimeout(6000);

  int code = http.GET();
  size_t need = FRAME_BYTES;
#if RICH_DISPLAY
  const size_t need565 = FRAME_W * FRAME_H * 2;  // 時鐘頁一秒抓四次，伺服器給比較小的 RGB565
  if (http.getSize() == (int)need565) need = need565;
#endif
  if (code != 304 && (code != 200 || http.getSize() != (int)need)) {
    Serial.printf("GET %s -> %d (size %d)\n", url.c_str(), code, http.getSize());
    http.end();
    return FETCH_FAIL;
  }

  if (code == 200) {
    // 先讀進 rx，完整收到才換到 frame，讀到一半失敗不會顯示殘缺畫面
    uint8_t *buf = rx + (FRAME_BYTES - need);  // RGB565 先放在後面，再從前面開始展開
    WiFiClient *stream = http.getStreamPtr();
    size_t got = 0;
    uint32_t t0 = millis();
    while (got < need && millis() - t0 < 6000) {
      size_t avail = stream->available();
      if (avail) {
        got += stream->readBytes(buf + got, min(avail, need - got));
      } else {
        delay(1);
      }
    }
    if (got != need) {
      http.end();
      return FETCH_FAIL;
    }
    // ESP32 是 little-endian，與伺服器輸出的 RGB565 位元組順序一致，不用再轉換
#if RICH_DISPLAY
    if (need == need565) {
      uint8_t *out = rx;
      for (const uint8_t *in = buf; in < rx + FRAME_BYTES; in += 2) {
        uint16_t c = in[0] | in[1] << 8;
        uint8_t r = c >> 11, g = c >> 5 & 0x3F, b = c & 0x1F;
        *out++ = r << 3 | r >> 2;
        *out++ = g << 2 | g >> 4;
        *out++ = b << 3 | b >> 2;
      }
    }
#endif
  }

  offlineStop();  // 連上了：離線時鐘收起來，接下來由這裡畫
  String id = http.header("X-Page-Id");
  pageChanged = strcmp(id.c_str(), shownId) != 0;
  moved = refresh && pageChanged;
  strlcpy(anim, http.header("X-Anim").c_str(), sizeof(anim));
  rollSpec = http.header("X-Roll");
  clipId = http.header("X-Clip-Id");
  sayOnHeaders(http.header("X-Say-Id"), http.hasHeader("X-Say-Volume") ? http.header("X-Say-Volume").toInt() : -1);
  if (http.hasHeader("X-Time")) timeFromServer(atoll(http.header("X-Time").c_str()));
  if (http.hasHeader("X-Temp-Offset")) tempOffset = http.header("X-Temp-Offset").toFloat();
  if (http.hasHeader("X-Tz") && http.header("X-Tz").toInt() != tzOffset) {
    tzOffset = http.header("X-Tz").toInt();
    prefs.begin("scoreboard", false);
    prefs.putInt("tz", tzOffset);
    prefs.end();
  }
  strlcpy(shownId, id.c_str(), sizeof(shownId));
  strlcpy(frameVer, http.header("X-Frame-Ver").c_str(), sizeof(frameVer));
  pageCount = max(1L, http.header("X-Pages").toInt());
  shown = http.hasHeader("X-Page") ? (int)http.header("X-Page").toInt() : (refresh ? shown : page);
  holdMs = max(1000L, http.header("X-Hold-Ms").toInt());
  long r = http.header("X-Refresh-Ms").toInt();
  refreshMs = r > 0 ? max(200L, r) : 0;  // 時鐘頁 250ms（秒數才不會跳號），其他頁 2 秒（沒變會回 304）
  String chimeIn = http.header("X-Chime-In");
  chimeOnHeaders(chimeIn.length() ? chimeIn.toInt() : -1, http.header("X-Chime-Id"), http.header("X-Chime-Ver"),
                 http.hasHeader("X-Chime-Volume") ? http.header("X-Chime-Volume").toInt() : -1);
  String marqueeIn = http.header("X-Marquee-In");
  marqueeOnHeaders(marqueeIn.length() ? marqueeIn.toInt() : -1, http.header("X-Marquee-Id"));
  int b = http.header("X-Brightness").toInt();
  if (b > 0 && b != brightness) {
    brightness = b;
    panelBrightness(brightness);
    screenValid = false;  // 畫面沒變（304）也要重畫一次，新亮度才會上面板
  }
  http.end();
  return code == 304 ? FETCH_SAME : FETCH_NEW;
}

static void markOutage() {
  if (outage) return;
  outage = true;
  outageStart = deadSince = millis();
  wifiRetries = 0;
}

// 斷線自救：斷線滿 1 分鐘重連 WiFi，之後每 5 分鐘再試一次；連著 WiFi 卻不通滿 10 分鐘就重開機。
// 有動作時回傳 true（呼叫端重新跑一次 loop）。
static bool recoverNetwork() {
  if (!outage) return false;
  uint32_t down = millis() - outageStart;

  // 重開機只在「WiFi 顯示已連線卻不通」時做：WiFi 真的斷掉（例如路由器重開）時繼續重連就好，
  // 重開機反而會卡在 WiFi 設定頁。這次開機抓到過畫面才重開，伺服器電腦整晚關機時就不會一直重開。
  if (everOnline && millis() - deadSince >= OUTAGE_REBOOT_MS && WiFi.status() == WL_CONNECTED) {
    Serial.println("outage: rebooting");
    showText("NO SERVER", "rebooting...", 0xF800);
    delay(2000);
    ESP.restart();
  }

  bool due = wifiRetries == 0 ? down >= WIFI_RETRY_FIRST_MS : millis() - lastWifiRetry >= WIFI_RETRY_INTERVAL_MS;
  if (!due) return false;
  wifiRetries++;
  Serial.printf("outage: %lu s, reconnecting WiFi (#%d, status %d, RSSI %d)\n", (unsigned long)(down / 1000), wifiRetries,
                (int)WiFi.status(), (int)WiFi.RSSI());
  showText("WiFi RETRY", "reconnecting", 0x07FF);
  WiFi.disconnect();  // 只斷線，不清除存好的 WiFi 帳密
  // 等狀態真的變成斷線再連：begin() 看到還是「已連線」就不會重連
  for (uint32_t t0 = millis(); millis() - t0 < 2000 && WiFi.status() == WL_CONNECTED;) delay(50);
  WiFi.begin();  // 用存好的帳密重連，並重新取得 IP
  for (uint32_t t0 = millis(); millis() - t0 < 15000 && WiFi.status() != WL_CONNECTED;) delay(100);
  Serial.printf("outage: WiFi status %d, IP %s\n", (int)WiFi.status(), WiFi.localIP().toString().c_str());
  lastWifiRetry = millis();
  holdUntil = 0;  // 馬上試著抓畫面
  return true;
}

// 抓完之後更新畫面與斷線紅點
static void afterFetch(FetchResult r, bool pageChanged) {
  bool wasOffline = offline;
  if (r == FETCH_FAIL) {
    offline = true;
    markOutage();
    if (++fails >= FAILS_BEFORE_ERROR) {
      offlineStart();  // 知道現在幾點就顯示時鐘，下面的文字訊息會自動略過
      // 連不到：每 30 秒在區網重找一次伺服器（伺服器換了 IP、或一開始就沒設定網址）
      if (lastDiscover == 0 || millis() - lastDiscover >= DISCOVER_INTERVAL_MS) {
        showText("FIND SERVER", "searching LAN...", 0x07FF);
        if (discoverServer()) {
          fails = 0;
          offline = false;  // 找到了：約 3 秒後的下一次抓畫面就改連新網址
          return;
        }
      }
      // 面板一行只有 21 個字，去掉 http:// 才看得到完整的 IP 和埠號
      const char *shownUrl = strncmp(serverUrl, "http://", 7) == 0 ? serverUrl + 7 : serverUrl;
      showText("NO SERVER", serverUrl[0] ? shownUrl : "not found on LAN", 0xF800);
    } else if (!wasOffline && !offlineOn && rx != frame) {
      drawFrame();  // frame 沒被寫壞：重畫目前畫面，加上紅點
    }
    return;
  }
  fails = 0;
  offline = false;
  outage = false;
  everOnline = true;
  if (r == FETCH_NEW) {
    showNewFrame(pageChanged);
  } else if (wasOffline || !screenValid) {
    drawFrame();
  }
}

// ---------- 按鈕 ----------

static bool pressed(int pin) {
  if (pin < 0) return false;
  static uint32_t last[48] = {0};
  if (digitalRead(pin) == LOW && millis() - last[pin] > 300) {
    last[pin] = millis();
    return true;
  }
  return false;
}

// ---------- 主程式 ----------

void setup() {
  Serial.begin(115200);
  setupDisplay();
#if RICH_DISPLAY
  frame = (uint8_t *)ps_calloc(1, FRAME_BYTES);
  rx = (uint8_t *)ps_calloc(1, FRAME_BYTES);
  stageTmp = (uint8_t *)ps_calloc(1, FRAME_BYTES);
  if (!frame || !rx || !stageTmp) {  // 16MB 的 PSRAM 不可能放不下，除非 PSRAM 沒啟動
    for (;;) {
      showText("NO PSRAM", "check build env", 0xF800);
      delay(5000);
    }
  }
  panelLock = xSemaphoreCreateMutex();
#endif
  showText("SCOREBOARD", "booting...");
  sensorsSetup();
  loadSettings();
  setupWifi();
  setupOta();
  configTime(0, 0, NTP_SERVER_1, NTP_SERVER_2);  // 系統時間一律用 UTC，顯示時才加時區
#if RICH_DISPLAY
  xTaskCreatePinnedToCore(offlineTask, "offline", 6144, nullptr, 1, nullptr, 1);
#endif
  if (!serverUrl[0]) {  // 沒設定伺服器網址：在區網自動尋找
    showText("FIND SERVER", "searching LAN...", 0x07FF);
    discoverServer();
  }
  chimeSetup();
#if !RICH_DISPLAY
  void *b = psramFound() ? ps_malloc(FRAME_BYTES) : malloc(FRAME_BYTES);  // 面板的 DMA 緩衝區先配好，剩下的才給這裡
  if (b) rx = static_cast<uint8_t *>(b);
#endif
  if (PIN_BTN_NEXT >= 0) pinMode(PIN_BTN_NEXT, INPUT_PULLUP);
  if (PIN_BTN_PAUSE >= 0) pinMode(PIN_BTN_PAUSE, INPUT_PULLUP);
  Serial.printf("server: %s\n", serverUrl);
}

void loop() {
  ArduinoOTA.handle();  // 隨時接受無線更新
  sensorsLoop();         // 溫濕度、時鐘晶片
  chimeLoop(serverUrl);  // 整點報時：時間到就在背景播放
#if RICH_DISPLAY
  if (clipId.length() && !offline) {  // 全壘打、絕殺：播完重新抓目前這頁
    static String lastClip;
    String id = clipId;
    clipId = "";
    if (id != lastClip) {
      lastClip = id;
      if (stageClip(serverUrl, id)) {
        screenValid = false;
        redo = true;
        holdUntil = 0;
        frameVer[0] = 0;
        return;
      }
    }
  }
#endif
  if (runMarquee()) {    // 整點跑馬燈：跑完重新抓目前這頁
    redo = true;
    holdUntil = 0;
    frameVer[0] = 0;  // 不帶版本，伺服器一定回整張畫面
    return;
  }

  if (pressed(PIN_BTN_NEXT)) {
    holdUntil = 0;  // 馬上抓下一頁
  }
  if (pressed(PIN_BTN_PAUSE)) {
    paused = !paused;
  }

  if (millis() < holdUntil) {
    if (refreshMs && millis() >= nextRefresh) {
      // 停留期間重抓同一頁：畫面沒變伺服器回 304；伺服器換了一頁（原本那頁不見了）就照新頁的停留時間
      uint32_t holdMs;
      bool moved = false;
      bool pageChanged = false;
      FetchResult r = fetchFrame(true, holdMs, moved, pageChanged);
      afterFetch(r, pageChanged);
      if (r != FETCH_FAIL && moved) holdUntil = millis() + holdMs;
      nextRefresh = millis() + (r == FETCH_FAIL ? 3000 : refreshMs);
    }
    delay(20);
    return;
  }

  if (recoverNetwork()) return;

  if (WiFi.status() != WL_CONNECTED) {
    markOutage();
    deadSince = millis();  // 等 WiFi 回來再重新計時，才不會一連上就馬上重開機
    if (!offlineStart()) showText("WiFi LOST", "reconnecting");
    WiFi.reconnect();
    holdUntil = millis() + 5000;
    return;
  }

  uint32_t holdMs = 8000;
  bool moved = false, pageChanged = false;
  // 暫停時重抓同一頁（比分照樣更新），否則要下一頁
  FetchResult r = fetchFrame(paused || redo, holdMs, moved, pageChanged);
  redo = false;
  afterFetch(r, pageChanged);
  if (r != FETCH_FAIL) {
    if (paused) holdMs = min<uint32_t>(holdMs, 10000);
    page = (shown + 1) % pageCount;  // 舊伺服器用的頁碼
    holdUntil = millis() + holdMs;
    nextRefresh = millis() + refreshMs;
  } else {
    holdUntil = millis() + 3000;
  }
}
