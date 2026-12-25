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

static MatrixPanel_I2S_DMA *display = nullptr;
static Preferences prefs;
static char serverUrl[128] = DEFAULT_SERVER_URL;
static uint16_t frame[FRAME_W * FRAME_H];
static uint16_t *rx = frame;  // 下載用的緩衝區：有記憶體就另外配一塊，下載失敗時 frame[] 才不會被寫壞（才能重畫加上斷線紅點）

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
  display = new MatrixPanel_I2S_DMA(cfg);
  if (!display->begin()) {
    // 一般 ESP32 只能用內部 RAM（約 200KB），128x64 雙緩衝放不下時改用單緩衝
    Serial.println("double buffer alloc failed, fallback to single buffer");
    delete display;
    cfg.double_buff = false;
    display = new MatrixPanel_I2S_DMA(cfg);
    display->begin();
  }
  display->setBrightness8(brightness);
  display->clearScreen();
  display->flipDMABuffer();
  display->clearScreen();
}

static void showText(const char *line1, const char *line2 = nullptr, uint16_t color = 0xFFE0) {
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
  display->flipDMABuffer();
}

static void drawFrame() {
  for (int y = 0; y < FRAME_H; y++) {
    const uint16_t *row = &frame[y * FRAME_W];
    for (int x = 0; x < FRAME_W; x++) {
      display->drawPixel(x, y, row[x]);
    }
  }
  if (offline) display->fillRect(FRAME_W - 2, 0, 2, 2, 0xF800);  // 連不到伺服器：右上角紅點
  display->flipDMABuffer();
}

// ---------- 設定 ----------

static void loadSettings() {
  prefs.begin("scoreboard", true);
  String s = prefs.getString("server", DEFAULT_SERVER_URL);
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
  display->flipDMABuffer();
}

static void setupOta() {
  ArduinoOTA.setHostname(OTA_HOSTNAME);
  ArduinoOTA.setPassword(OTA_PASSWORD);
  ArduinoOTA.onStart([]() {
    Serial.println("OTA start");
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
  Serial.printf("marquee: %s, %d px wide, %d ms/step x%d\n", marqueeLastId.c_str(), w, stepMs, repeat);
  for (int r = 0; r < repeat; r++) {
    uint32_t next = millis();
    for (int off = 0; off <= w - FRAME_W; off++) {
      for (int y = 0; y < FRAME_H; y++) {
        const uint16_t *row = &strip[y * w + off];
        for (int x = 0; x < FRAME_W; x++) display->drawPixel(x, y, row[x]);
      }
      display->flipDMABuffer();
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
static FetchResult fetchFrame(bool refresh, uint32_t &holdMs, bool &moved) {
  if (!serverUrl[0]) return FETCH_FAIL;  // 還沒找到伺服器
  HTTPClient http;
  // 新伺服器看 id / after，舊伺服器只看 page，兩種都帶
  String url = String(serverUrl) + "/frame?page=" + (refresh ? shown : page);
  if (refresh) {
    url += String("&id=") + urlEncode(shownId) + "&v=" + frameVer;
  } else {
    url += String("&after=") + urlEncode(shownId);
  }
  if (!http.begin(url)) return FETCH_FAIL;
  const char *keys[] = {"X-Pages",    "X-Hold-Ms",   "X-Brightness",   "X-Refresh-Ms", "X-Chime-In",  "X-Chime-Id",
                        "X-Chime-Ver", "X-Chime-Volume", "X-Marquee-In", "X-Marquee-Id", "X-Page",      "X-Page-Id",
                        "X-Frame-Ver"};
  http.collectHeaders(keys, sizeof(keys) / sizeof(keys[0]));
  http.setTimeout(6000);

  int code = http.GET();
  const size_t need = sizeof(frame);
  if (code != 304 && (code != 200 || http.getSize() != (int)need)) {
    Serial.printf("GET %s -> %d (size %d)\n", url.c_str(), code, http.getSize());
    http.end();
    return FETCH_FAIL;
  }

  if (code == 200) {
    // 先讀進 rx，完整收到才複製到 frame[]，讀到一半失敗不會顯示殘缺畫面
    uint8_t *buf = reinterpret_cast<uint8_t *>(rx);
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
    if (rx != frame) memcpy(frame, rx, need);
  }

  String id = http.header("X-Page-Id");
  moved = refresh && strcmp(id.c_str(), shownId) != 0;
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
    display->setBrightness8(brightness);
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
static void afterFetch(FetchResult r) {
  bool wasOffline = offline;
  if (r == FETCH_FAIL) {
    offline = true;
    markOutage();
    if (++fails >= FAILS_BEFORE_ERROR) {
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
    } else if (!wasOffline && rx != frame) {
      drawFrame();  // frame[] 沒被寫壞：重畫目前畫面，加上紅點
    }
    return;
  }
  fails = 0;
  offline = false;
  outage = false;
  everOnline = true;
  if (r == FETCH_NEW || wasOffline) drawFrame();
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
  showText("SCOREBOARD", "booting...");
  loadSettings();
  setupWifi();
  setupOta();
  if (!serverUrl[0]) {  // 沒設定伺服器網址：在區網自動尋找
    showText("FIND SERVER", "searching LAN...", 0x07FF);
    discoverServer();
  }
  chimeSetup();
  void *b = psramFound() ? ps_malloc(sizeof(frame)) : malloc(sizeof(frame));  // 面板的 DMA 緩衝區先配好，剩下的才給這裡
  if (b) rx = static_cast<uint16_t *>(b);
  if (PIN_BTN_NEXT >= 0) pinMode(PIN_BTN_NEXT, INPUT_PULLUP);
  if (PIN_BTN_PAUSE >= 0) pinMode(PIN_BTN_PAUSE, INPUT_PULLUP);
  Serial.printf("server: %s\n", serverUrl);
}

void loop() {
  ArduinoOTA.handle();  // 隨時接受無線更新
  chimeLoop(serverUrl);  // 整點報時：時間到就在背景播放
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
      FetchResult r = fetchFrame(true, holdMs, moved);
      afterFetch(r);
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
    showText("WiFi LOST", "reconnecting");
    WiFi.reconnect();
    holdUntil = millis() + 5000;
    return;
  }

  uint32_t holdMs = 8000;
  bool moved = false;
  // 暫停時重抓同一頁（比分照樣更新），否則要下一頁
  FetchResult r = fetchFrame(paused || redo, holdMs, moved);
  redo = false;
  afterFetch(r);
  if (r != FETCH_FAIL) {
    if (paused) holdMs = min<uint32_t>(holdMs, 10000);
    page = (shown + 1) % pageCount;  // 舊伺服器用的頁碼
    holdUntil = millis() + holdMs;
    nextRefresh = millis() + refreshMs;
  } else {
    holdUntil = millis() + 3000;
  }
}
