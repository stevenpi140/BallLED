#pragma once
#include <Arduino.h>

// 微雪驅動板上、和音訊晶片共用同一組 I2C 的兩顆晶片：
//   SHTC3 溫濕度計（0x70）、PCF85063 時鐘（0x51，重開機後不用等網路就有時間；接上 RTC 電池的話停電也會記得）
// 沒有這些晶片的板子（HAS_SENSORS = 0）這些函式什麼都不做。只能在 loop() 那條執行緒呼叫。

void sensorsSetup();                         // 啟動 I2C，時鐘晶片有時間就設成系統時間
void sensorsLoop();                          // 每 30 秒量一次溫濕度；每小時把系統時間寫回時鐘晶片
bool climateRead(float &temp, float &hum);   // 最近一次的讀數（還沒校正）；5 分鐘沒讀到就回傳 false
bool timeValid();                            // 系統時間設好了沒
void timeFromServer(int64_t utcMs);          // 伺服器給的時間：還沒有時間、或差超過 5 秒才採用（平常靠網路校時）
