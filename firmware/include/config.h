#pragma once

// ===== 面板設定 =====
// 兩片 64x64 串接 = 128x64（伺服器 config.yaml 的 display.width/height 要一致）
#define PANEL_RES_X 64
#define PANEL_RES_Y 64
#define PANEL_CHAIN 2

#define FRAME_W (PANEL_RES_X * PANEL_CHAIN)
#define FRAME_H PANEL_RES_Y

// 某些面板（FM6126A 驅動晶片）開機全黑或亂碼時，把這行打開
// #define PANEL_DRIVER_FM6126A
#if defined(BOARD_WAVESHARE_S3)
// 微雪官方範例搭配自家面板都設定 FM6126A；畫面異常時可以註解掉這行試試
#define PANEL_DRIVER_FM6126A
#endif

// 面板時脈。函式庫預設 8MHz，128 點寬要湊到 60Hz 時，會把最暗的 4 個位元用一樣長的時間點亮，暗色忽亮忽暗、
// 漸層變成橘綠紫的色帶。微雪用官方設定的 20MHz，再由 main.cpp 自己控制每個位元的點亮時間和亮度曲線
// （所以微雪的 env 有 -DNO_CIE1931）
#if defined(BOARD_WAVESHARE_S3)
#define PANEL_FAST_CLOCK 1
#else
#define PANEL_FAST_CLOCK 0
#endif
#define PANEL_BITS 9            // 每色 9 位元：暗色的階數是 8 位元的兩倍，漸層才不會一格一格
#define PANEL_MIN_REFRESH 150   // 函式庫用這個決定重複掃描幾次；它的公式算錯，實際約 159Hz（低於 80Hz 肉眼會看到閃）
#define PANEL_BLANKING 8        // 換列前後熄燈幾個時脈，避免殘影（時脈超過 10MHz 時函式庫的建議值）
#define PANEL_MIN_OE 2          // 一次至少亮幾個時脈（約 90ns），再短 LED 來不及亮
// 面板緩衝區配完之後，內部記憶體至少要留這麼多給 WiFi；不夠就退回比較省的 16MHz
#define PANEL_MIN_FREE_HEAP (90 * 1024)

// 畫面左右顛倒或錯位時可試著切換
#define PANEL_CLKPHASE false

// ===== 伺服器 =====
// 留空 = 開機後在區網用 mDNS 自動尋找伺服器（伺服器會廣播 _ballled._tcp）。
// 也可以在第一次開機的 WiFi 設定頁手動填網址（例：http://192.168.1.100:8080）
#define DEFAULT_SERVER_URL ""
// 連不到伺服器時，每隔多久重新在區網找一次（伺服器換了 IP 也能自己接回去）
#define DISCOVER_INTERVAL_MS 30000

// 連續失敗幾次才顯示錯誤畫面（避免偶發斷線就閃錯誤）
#define FAILS_BEFORE_ERROR 3

// 斷線自救：WiFi 顯示已連線、其實不通時自動處理（main.cpp 的 recoverNetwork）
#define WIFI_RETRY_FIRST_MS 60000       // 斷線滿 1 分鐘：重連 WiFi
#define WIFI_RETRY_INTERVAL_MS 300000   // 之後每 5 分鐘再重連一次
#define OUTAGE_REBOOT_MS 600000         // 連著 WiFi 卻不通滿 10 分鐘：重開機（每次斷線最多一次）

// WiFi 發射功率：19.5 dBm 是最大值。2026/12/25 試過降到 11 和 5 dBm，連線沒有比較穩
#define WIFI_TX_POWER WIFI_POWER_19_5dBm

// ===== 按鈕 =====
// 開機後 2 秒內按住 BOOT 鍵 = 清除 WiFi 設定、重新進入設定頁（接電之前就按著會進入燒錄模式）
#define PIN_BTN_RESET 0

#if defined(BOARD_MATRIXPORTAL_S3)
// MatrixPortal S3 板上的 UP / DOWN 鍵：UP = 下一頁，DOWN = 暫停輪播（固定在目前這場）
#define PIN_BTN_NEXT 6
#define PIN_BTN_PAUSE 7
#else
#define PIN_BTN_NEXT -1
#define PIN_BTN_PAUSE -1
#endif

// ===== OTA 無線更新 =====
// 密碼在 platformio.ini 的 [ota] password 設定；這裡只是沒透過 PlatformIO 編譯時的備用值
#ifndef OTA_PASSWORD
#define OTA_PASSWORD "scoreboard"
#endif
// 區網名稱：scoreboard.local
#define OTA_HOSTNAME "scoreboard"

// 看板每次抓畫面都會回報，伺服器 /api/status 看得到現在跑的是哪一版
#define FW_VERSION "2026.12.29a"

// ===== 進階顯示與感測器 =====
#if defined(BOARD_WAVESHARE_S3)
#define RICH_DISPLAY 1  // PSRAM 夠大：RGB888 畫面、轉場、數字滾動、全螢幕動畫、離線時鐘
#define HAS_SENSORS 1   // SHTC3 溫濕度計、PCF85063 時鐘晶片（和音訊晶片同一組 I2C）
#else
#define RICH_DISPLAY 0
#define HAS_SENSORS 0
#endif
#define NTP_SERVER_1 "time.google.com"  // 伺服器沒開時，靠這個知道現在幾點
#define NTP_SERVER_2 "pool.ntp.org"

// ===== 整點報時（喇叭）=====
// 時間表和音檔都在伺服器的 config.yaml（chime 區段）設定；只有板子上有喇叭的才會發聲
#if defined(BOARD_WAVESHARE_S3)
// 微雪 ESP32-S3-RGB-Matrix：ES8311 音訊晶片 + 功放，腳位取自微雪官方範例 09_Music_Player
#define HAS_SPEAKER 1
#define PIN_CODEC_SDA 47
#define PIN_CODEC_SCL 48
#define PIN_I2S_MCLK 12
#define PIN_I2S_BCLK 43
#define PIN_I2S_LRC 38
#define PIN_I2S_DOUT 21
#define PIN_AUDIO_PA 11  // 功放開關，HIGH = 開
#else
#define HAS_SPEAKER 0
#endif
#define CHIME_SAMPLE_RATE 48000               // 伺服器轉好的格式：48kHz、16-bit、單聲道
#define CHIME_MAX_BYTES (4 * 1024 * 1024)     // 最長約 40 秒，放在 PSRAM
