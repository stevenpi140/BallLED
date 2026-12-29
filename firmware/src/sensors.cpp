#include "sensors.h"

#include <sys/time.h>
#include <time.h>

#include "config.h"

bool timeValid() { return time(nullptr) > 1767225600; }  // 2026-01-01 之後才算有設好

static bool rtcDirty = false;  // 時間剛改過，要寫回時鐘晶片

void timeFromServer(int64_t utcMs) {
  if (utcMs < 1767225600000LL) return;
  struct timeval tv;
  gettimeofday(&tv, nullptr);
  int64_t now = (int64_t)tv.tv_sec * 1000 + tv.tv_usec / 1000;
  if (timeValid() && llabs(now - utcMs) < 5000) return;
  tv.tv_sec = utcMs / 1000;
  tv.tv_usec = (utcMs % 1000) * 1000;
  settimeofday(&tv, nullptr);
  rtcDirty = true;
}

#if HAS_SENSORS

#include <Wire.h>

static const uint8_t SHTC3 = 0x70, RTC = 0x51;
static float lastTemp = 0, lastHum = 0;
static uint32_t lastRead = 0;  // 0 = 還沒讀到過
static bool haveRtc = false;

static uint8_t crc8(const uint8_t *d) {  // SHTC3 每兩個位元組附一個檢查碼：多項式 0x31、初值 0xFF
  uint8_t crc = 0xFF;
  for (int i = 0; i < 2; i++) {
    crc ^= d[i];
    for (int b = 0; b < 8; b++) crc = crc & 0x80 ? crc << 1 ^ 0x31 : crc << 1;
  }
  return crc;
}

static bool shtCommand(uint16_t cmd) {
  Wire.beginTransmission(SHTC3);
  Wire.write(cmd >> 8);
  Wire.write(cmd & 0xFF);
  return Wire.endTransmission() == 0;
}

static bool readClimate() {
  if (!shtCommand(0x3517)) return false;  // 喚醒
  delay(1);
  bool ok = shtCommand(0x7866);  // 一般精度，先溫度後濕度
  uint8_t d[6];
  if (ok) {
    delay(15);  // 規格書：最長 12.1ms
    ok = Wire.requestFrom(SHTC3, (uint8_t)6) == 6;
    for (int i = 0; ok && i < 6; i++) d[i] = Wire.read();
  }
  shtCommand(0xB098);  // 休眠，減少自己發熱
  if (!ok || crc8(d) != d[2] || crc8(d + 3) != d[5]) return false;
  lastTemp = -45 + 175.0f * (d[0] << 8 | d[1]) / 65536;
  lastHum = 100.0f * (d[3] << 8 | d[4]) / 65536;
  lastRead = max(1UL, millis());
  return true;
}

static uint8_t bcd(int v) { return v / 10 << 4 | v % 10; }
static int unbcd(uint8_t v) { return (v >> 4) * 10 + (v & 0x0F); }

static bool rtcRead() {  // 時鐘晶片存的是 UTC
  Wire.beginTransmission(RTC);
  Wire.write(0x04);
  if (Wire.endTransmission(false) != 0 || Wire.requestFrom(RTC, (uint8_t)7) != 7) return false;
  uint8_t d[7];
  for (uint8_t &b : d) b = Wire.read();
  haveRtc = true;
  if (d[0] & 0x80) return false;  // 最高位元 = 停過電，時間不可信
  struct tm t = {};
  t.tm_sec = unbcd(d[0] & 0x7F);
  t.tm_min = unbcd(d[1] & 0x7F);
  t.tm_hour = unbcd(d[2] & 0x3F);
  t.tm_mday = unbcd(d[3] & 0x3F);
  t.tm_mon = unbcd(d[5] & 0x1F) - 1;
  t.tm_year = unbcd(d[6]) + 100;
  time_t v = mktime(&t);  // 沒有設定時區，mktime 就是 UTC
  if (v < 1767225600) return false;
  struct timeval tv = {v, 0};
  settimeofday(&tv, nullptr);
  return true;
}

static void rtcWrite() {
  time_t now = time(nullptr);
  struct tm t;
  gmtime_r(&now, &t);
  Wire.beginTransmission(RTC);
  Wire.write(0x04);
  Wire.write(bcd(t.tm_sec));  // 最高位元寫 0：清掉「停過電」的記號
  Wire.write(bcd(t.tm_min));
  Wire.write(bcd(t.tm_hour));
  Wire.write(bcd(t.tm_mday));
  Wire.write(t.tm_wday);
  Wire.write(bcd(t.tm_mon + 1));
  Wire.write(bcd(t.tm_year % 100));
  if (Wire.endTransmission() == 0) haveRtc = true;
}

void sensorsSetup() {
  if (!Wire.begin(PIN_CODEC_SDA, PIN_CODEC_SCL, 400000)) {
    Serial.println("sensors: I2C init failed");
    return;
  }
  bool t = !timeValid() && rtcRead();
  Serial.printf("sensors: climate %s, clock %s\n", readClimate() ? "ok" : "not found",
                t ? "restored" : (haveRtc ? "not set" : "skipped"));
}

void sensorsLoop() {
  static uint32_t lastTry = 0, lastWrite = 0;
  static bool written = false;
  if (millis() - lastTry >= 30000) {
    lastTry = millis();
    readClimate();
  }
  if (timeValid() && (!written || rtcDirty || millis() - lastWrite >= 3600000)) {
    written = true;
    rtcDirty = false;
    lastWrite = millis();
    rtcWrite();
  }
}

bool climateRead(float &temp, float &hum) {
  if (!lastRead || millis() - lastRead > 300000) return false;
  temp = lastTemp;
  hum = lastHum;
  return true;
}

#else

void sensorsSetup() {}
void sensorsLoop() {}
bool climateRead(float &, float &) { return false; }

#endif
