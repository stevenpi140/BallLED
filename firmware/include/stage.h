#pragma once
#include <Arduino.h>

// 板上動畫（只有 PSRAM 夠大的板子，RICH_DISPLAY = 1）。畫面都是 RGB888，一列接一列。

// 把一張畫面畫到背景緩衝區並切換上去（main.cpp 提供）
void stagePresent(const uint8_t *rgb);
void stageIdle();  // 動畫的每一格之間呼叫：處理報時（main.cpp 提供）

// 換頁轉場：type = "left"（從右邊滑進來）/ "up"（從下面升上來）/ "fade"（淡入）。tmp 是暫存畫面
void stageTransition(const uint8_t *from, const uint8_t *to, uint8_t *tmp, const char *type);
// 數字滾動：spec 是「x,y,寬,高;…」，只有內容變了的那幾格會往上滾
void stageRoll(const uint8_t *from, const uint8_t *to, uint8_t *tmp, const char *spec);
// 全螢幕動畫：向伺服器下載並播放，回傳有沒有播
bool stageClip(const char *serverUrl, const String &id);

// 離線時鐘的畫面：local = 當地時間（秒）。hasClimate 時顯示溫濕度；note 是底列文字
void stageClock(uint8_t *out, time_t local, bool hasClimate, float temp, float hum, const char *note);
