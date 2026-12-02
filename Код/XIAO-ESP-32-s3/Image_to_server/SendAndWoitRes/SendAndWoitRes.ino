#include "esp_camera.h"
#include <WiFi.h>
#include <WiFiClient.h>
#include "driver/ledc.h"

// --- Типи LED-скрипта: ОГОЛОШЕНІ ДО БУДЬ-ЯКИХ ФУНКЦІЙ ---
enum AnimMode { AM_ON, AM_BLINK, AM_SPARK, AM_STOP };

struct LedStep {
  uint8_t  r, g, b;      // яскравість 0-100
  AnimMode mode;
  uint32_t ms;           // ON/BL: тривалість кроку; SP: тривалість спалаху
  uint32_t gap;          // SP: пауза між спалахами
  uint16_t reps;         // SP: кількість спалахів
};
// Старий скрипт сервера робив паузу як W:ON:1000 (білий!). Відтворювати це
// насправді НЕ можна: плата засвітить червоний+зелений разом і застрягне
// на 10 с (це ще й довга пауза-стоп). Тому під час розбору будь-який W:ON
// перетворюємо на «гаснути й не чекати» — див. PAUSE_STEP_MS нижче.
#define PAUSE_STEP_MS 0xFFFFFFFFUL

// --- Wi-Fi ---
const char* ssid = "WIFI-CONNECTION-4";
const char* password = "ur4lwmur4lwm";

// --- Сервер ---
// Адресу сервера НЕ зашиваємо: телефон-точка доступу після перезапуску
// видає іншу підмережу, тому плата визначає адресу сама:
//   1) UDP-запит "PTB?" на broadcast:5001 -> сервер відповідає "IP ПОРТ";
//   2) якщо ніхто не відповів — GET http://<шлюз>/discover;
//   3) якщо й це не вийшло — остання знайдена адреса (з NVS) або запасна.
const char* SERVER_FALLBACK_HOST = "192.168.141.2";   // крайній випадок
const uint16_t serverPort = 5000;
const char* serverPath = "/upload";
const char* discoverPath = "/discover";
const uint16_t DISCOVER_UDP_PORT = 5001;
const uint16_t DISCOVER_HTTP_PORT = 80;

char     serverHost[40] = "192.168.141.2";  // поточна (робоча) адреса сервера
uint16_t serverPortCur = serverPort;
bool     serverKnown = false;               // адресу вже підтверджено в цій мережі

// --- XIAO ESP32S3 Sense Pins ---
#define PWDN_GPIO_NUM     -1
#define RESET_GPIO_NUM    -1
#define XCLK_GPIO_NUM     10
#define SIOD_GPIO_NUM     40
#define SIOC_GPIO_NUM     39

#define Y9_GPIO_NUM       48
#define Y8_GPIO_NUM       11
#define Y7_GPIO_NUM       12
#define Y6_GPIO_NUM       14
#define Y5_GPIO_NUM       16
#define Y4_GPIO_NUM       18
#define Y3_GPIO_NUM       17
#define Y2_GPIO_NUM       15

#define VSYNC_GPIO_NUM    38
#define HREF_GPIO_NUM     47
#define PCLK_GPIO_NUM     13

// Пін кнопки для XIAO S3 (зазвичай D1 або вбудована, але для EXT0 краще обрати GPIO з підтримкою RTC)
// На XIAO S3 кнопка BOOT підключена до GPIO 0.
//#define WAKEUP_PIN GPIO_NUM_0 
#define WAKEUP_PIN GPIO_NUM_1

// ===========================================================================
//  RGB СВІТЛОДІОДИ — апаратний ШІМ ESP-IDF (як у проєкті Led_test)
// ===========================================================================
#define LED_RED   GPIO_NUM_8
#define LED_GREEN GPIO_NUM_9
#define LED_BLUE  GPIO_NUM_7

#define CH_R LEDC_CHANNEL_1
#define CH_G LEDC_CHANNEL_2
#define CH_B LEDC_CHANNEL_3

static void setup_led_pwm() {
  ledc_timer_config_t t = {};
  t.speed_mode      = LEDC_LOW_SPEED_MODE;   // ESP32-S3: тільки Low Speed
  t.duty_resolution = LEDC_TIMER_8_BIT;      // 0-255
  t.timer_num       = LEDC_TIMER_1;          // TIMER_0 зайнятий камерою
  t.freq_hz         = 5000;
  t.clk_cfg         = LEDC_AUTO_CLK;
  ledc_timer_config(&t);

  const int pins[3] = { LED_RED, LED_GREEN, LED_BLUE };
  const ledc_channel_t chans[3] = { CH_R, CH_G, CH_B };
  for (int i = 0; i < 3; i++) {
    ledc_channel_config_t c = {};   // ОБОВ'ЯЗКОВО нульова ініціалізація
    c.gpio_num   = pins[i];
    c.speed_mode = LEDC_LOW_SPEED_MODE;
    c.channel    = chans[i];
    c.intr_type  = LEDC_INTR_DISABLE;
    c.timer_sel  = LEDC_TIMER_1;
    c.duty       = 0;
    c.hpoint     = 0;
    ledc_channel_config(&c);
  }
}

void set_led_ch(ledc_channel_t ch, int percent) {
  if (percent > 100) percent = 100;
  if (percent < 0)   percent = 0;
  ledc_set_duty(LEDC_LOW_SPEED_MODE, ch, (uint32_t)percent * 255 / 100);
  ledc_update_duty(LEDC_LOW_SPEED_MODE, ch);
}

// Прототипи: викликаються до свого визначення
void set_brightness(int r, int g, int b);
void feed_wdt();

void set_brightness(int r, int g, int b) {
  set_led_ch(CH_R, r);
  set_led_ch(CH_G, g);
  set_led_ch(CH_B, b);
}

// Віддає квант часу системі під час довгих анімацій:
// не дає спрацювати task watchdog, якщо він увімкнений у Tools.
void feed_wdt() {
  yield();
}

// ===========================================================================
// --- Сигнал "кадр зроблено": зовсім короткий блік червоного ---
const unsigned long SHOT_BLINK_MS = 40UL;    // 40 мс = майже мить

static void blink_shot() {
  set_brightness(45, 0, 0);
  delay(SHOT_BLINK_MS);
  set_brightness(0, 0, 0);
}

// --- Сигнал "прокинувся, чекаю на кнопку" ---
// Два короткі зелені блики: колір «дані» (зелений), але ритм 2x = стан,
// не відповідь (сама відповідь завжди починається з 2 СИНІХ). Так після
// пробудження видно, що ручка готова, навіть якщо кадру ще немає.
const unsigned long WAKE_BLINK_MS = 60UL;
const unsigned long WAKE_GAP_MS   = 120UL;

static void blink_wakeup() {
  for (int i = 0; i < 2; i++) {
    set_brightness(0, 100, 0);
    delay(WAKE_BLINK_MS);
    set_brightness(0, 0, 0);
    if (i == 0) delay(WAKE_GAP_MS);
  }
}

// --- Сигнал "є зв'язок" ---
// Один короткий СИНІЙ блимок одразу після підключення до Wi-Fi — щоб було
// видно, що ручка в мережі, не чекаючи на сигнал відповіді. Білий тут не
// годиться: білий = пауза в LED-скрипті, його легко сплутати.
const unsigned long WIFI_BLINK_MS = 70UL;

static void blink_wifi_ok() {
  set_brightness(0, 0, 20);
  delay(WIFI_BLINK_MS);
  set_brightness(0, 0, 0);
}

// ===========================================================================
// --- Таймер бездіяльності ---
const unsigned long IDLE_SLEEP_MS = 60000UL;   // 1 хв без натискань -> deep sleep
const unsigned long DEBOUNCE_MS   = 50;        // антибрязкіт кнопки

// --- Стан ---
bool          wakeup_ready   = false;  // ВАЖЛИВО: вже "розбудились" і обробили одне фото
bool          cameraStarted  = false;
bool          btnStable      = false;  // true = натиснута
bool          btnLastRaw     = false;
unsigned long btnRawChangeMs = 0;
unsigned long lastActivityMs = 0;

void configCamera() {
  camera_config_t config;
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer   = LEDC_TIMER_0;
  config.pin_d0 = Y2_GPIO_NUM;
  config.pin_d1 = Y3_GPIO_NUM;
  config.pin_d2 = Y4_GPIO_NUM;
  config.pin_d3 = Y5_GPIO_NUM;
  config.pin_d4 = Y6_GPIO_NUM;
  config.pin_d5 = Y7_GPIO_NUM;
  config.pin_d6 = Y8_GPIO_NUM;
  config.pin_d7 = Y9_GPIO_NUM;
  config.pin_xclk = XCLK_GPIO_NUM;
  config.pin_pclk = PCLK_GPIO_NUM;
  config.pin_vsync = VSYNC_GPIO_NUM;
  config.pin_href = HREF_GPIO_NUM;
  config.pin_sccb_sda = SIOD_GPIO_NUM;
  config.pin_sccb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn = PWDN_GPIO_NUM;
  config.pin_reset = RESET_GPIO_NUM;
  config.xclk_freq_hz = 20000000;
  config.pixel_format = PIXFORMAT_JPEG;
  config.grab_mode = CAMERA_GRAB_LATEST;

  // Використання OPI PSRAM для максимальної роздільності
  if (psramFound()) {
    // Сенсор OV2640 на модулі XIAO S3: максимум, який він фізично віддає
    // в JPEG, — UXGA 1600x1200. FRAMESIZE_UXGA (а не MAXIMUM) — бо вище
    // сенсор JPEG не робить, а «MAXIMUM» 2560x1920 віддає 4:3 шляхом
    // апскейлу й лише збільшує файл без деталей.
    config.frame_size = FRAMESIZE_UXGA; // 1600x1200
    config.jpeg_quality = 12;           // 0..63, менше = якісніше (12 = майже без втрат)
    config.fb_count = 2;                // UXGA не влазить у 4 кадри PSRAM
    config.fb_location = CAMERA_FB_IN_PSRAM;
  } else {
    Serial.println("PSRAM not found! Check IDE settings.");
    return;
  }

  if (esp_camera_init(&config) != ESP_OK) {
    Serial.println("Camera init failed");
    return;
  }

  // Тонке налаштування сенсора
  sensor_t * s = esp_camera_sensor_get();
  if (s) {
    s->set_brightness(s, 0);   // яскравість 0 (-2..2, 0 = за замовчуванням)
    // компенсацію експозиції задає apply_ae_mode() (центровий замір)
    s->set_raw_gma(s, 0);      // GMA (гама) вимкнена
    s->set_whitebal(s, 1);
    s->set_hmirror(s, 1);      // дзеркально по горизонталі (ліво <-> право)
  }
  apply_ae_mode();             // центрально-зважений замір світла
  cameraStarted = true;
}

// ===========================================================================
//  ЕКСПОЗИЦІЯ: центрально-зважена
// ===========================================================================
// Проблема: OV2640 сам міряє світло по ВСЬОМУ кадру. Коли екран світить
// посередині, а решта кадру темна (ручка, стіл, фон), автоекспозиція
// «бачить» у середньому темряву й витягує яскравість -> центр пересвічений,
// цифри зливаються.
//
// У OV2640 немає справжнього центрально-зваженого заміру (він є в OV5640),
// але є два важелі, які дають той самий практичний ефект:
//   1. «Вікно заміру» (AEW/AEB — ширина/висота зони, по якій сенсор міряє
//      світло). Звужуємо його до центру кадру — тоді експозиція рахується
//      ТІЛЬКИ за вмістом екрана, а не за темними полями навколо.
//   2. AE-рівень (цільова яскравість). Тримаємо трохи нижче нуля, щоб білий
//      екран із чорними цифрами не вигоряв.
// Регістри OV2640 доступні лише через сенсорні функції експозиції, тому
// вікно ставимо «сирими» записами в банк сенсора: 0xFF = 0x01 (банк), далі
// AEW (0x24), AEB (0x25), VV (0x26).
//   AEW/AEB: 8-бітний центр вікна, де 0x40 = центр, 0x20/0x60 = краї 1/4..3/4.
//   VV (0x26): молодші 2 біти меж вікна.
// Значення підібрані під «центр половина кадру по ширині й 60% по висоті».
static const bool     AE_CENTER_WEIGHTED = true;  // false = замір по всьому кадру
static const uint8_t  AE_WIN_AEW = 0x28;   // ліва межа вікна заміру
static const uint8_t  AE_WIN_AEB = 0x58;   // права межа вікна заміру
static const uint8_t  AE_WIN_VV  = 0x00;   // молодші біти / вертикальні межі
static const int      AE_LEVEL   = -2;     // цільова яскравість (-2..2; -2 = найтемніше)
// РЕЖИМ РУЧНОЇ ВИТРИМКИ: автоекспозицію вимикаємо і тримаємо ЖОРСТКО малу
// витримку. Це єдиний важіль, який реально прибирає «пів екрана в засвіті»:
// вікно заміру й AE_LEVEL лише зсувають авто-ціль, а при білому екрані
// сенсор усе одно вибирає найдовшу витримку.
//   AE_MANUAL = true  -> AEC вимкнено, витримка = AE_AEC_VALUE (0..1200, менше = темніше)
//   AE_MANUAL = false -> звичайна автоекспозиція з налаштуваннями нижче
static const bool     AE_MANUAL  = true;
static const int      AE_AEC_VALUE = 1200;  // ручна витримка: сильно коротша за авто

static void apply_ae_mode() {
  sensor_t *s = esp_camera_sensor_get();
  if (!s) return;

  if (!AE_CENTER_WEIGHTED) {
    // Повертаємо заводське вікно заміру (весь кадр)
    s->set_reg(s, 0xFF, 0xFF, 0x01);   // банк сенсора
    s->set_reg(s, 0x24, 0xFF, 0xA0);
    s->set_reg(s, 0x25, 0xFF, 0x50);
    s->set_reg(s, 0x26, 0xFF, 0x00);
    s->set_ae_level(s, -2);
    Serial.println("[AE] full-frame metering");
    return;
  }

  s->set_ae_level(s, AE_LEVEL);
  if (AE_MANUAL) {
    // Ручна витримка: спершу ставимо значення, потім глушимо автоекспозицію
    // (інакше AEC одразу перепише витримку своєю).
    s->set_aec_value(s, AE_AEC_VALUE);
    s->set_exposure_ctrl(s, 0);       // 0 = AEC вимкнено
    s->set_gainceiling(s, GAINCEILING_2X);  // не витягувати яскравість підсиленням
  } else {
    // AE-рівень -2 — це мінімум, який дає сам сенсор. Щоб приглушити ще більше,
    // стискаємо діапазон: коротша «стеля» витримки (AEC) не дає центру вигоряти.
    s->set_aec_value(s, AE_AEC_VALUE);  // 0..1200, менше = коротша витримка
  }
  s->set_reg(s, 0xFF, 0xFF, 0x01);   // банк сенсора
  s->set_reg(s, 0x24, 0xFF, AE_WIN_AEW);
  s->set_reg(s, 0x25, 0xFF, AE_WIN_AEB);
  s->set_reg(s, 0x26, 0xFF, AE_WIN_VV);
  Serial.printf("[AE] center-weighted 0x%02X..0x%02X, level %d, %s, exposure %d\n",
                AE_WIN_AEW, AE_WIN_AEB, AE_LEVEL,
                AE_MANUAL ? "MANUAL" : "AUTO", AE_AEC_VALUE);
}

// ===========================================================================
//  ОБРОБНИК ВІДПОВІДІ СЕРВЕРА + СВІТЛОДІОДНА АНІМАЦІЯ
// ===========================================================================
// Формат рядка (регістр не важливий, пробіли довільні), розділювач кроків ';':
//
//   LED:<колір>:<режим>:<мс>[:<пауза>[:<повтори>]] ; <наступний крок> ; ...
//
//   колір  : R | G | B | W | Y | C | M        (R/G/B = піни 8/9/7, W = всі три)
//   режим  : ON   — світиться постійно протягом <мс>
//            BL   — миготіння із заданим періодом <мс> (повний період)
//            SP   — спалах <мс> світла + <пауза> темряви, повторити <повтори> разів
//   мс     : час у мілісекундах (для SP — тривалість самого спалаху)
//   пауза  : тільки для SP, мс темряви між спалахами (за замовч. = мс)
//   повтори: тільки для SP, скільки разів (за замовч. 1)
//
// Приймається або "LED:..." або коротке "R:ON:500".
// Розмір поза межами 30 мс..30 с обрізається.
//
// Приклад (алгоритм із 4 кроків):
//   LED:R:ON:300;LED:G:ON:300;LED:B:ON:300;LED:W:SP:100:200:3
//
// Будь-який інший текст (наприклад "3" або "1 4 5") просто логується, LED не чіпає.
// ===========================================================================



#define LED_MS_MIN  30UL
#define LED_MS_MAX  30000UL
#define LED_MAX_STEPS 12          // максимум кроків алгоритму за один удар
#define LED_DEFAULT_BRIGHT 100    // яскравість для BL/SP (у Led_test 45/100/20)

bool server_pending_anim = false;     // знайдено валідний LED-рядок -> треба відтворити

LedStep anim[LED_MAX_STEPS];
int     animLen = 0;

static void compute_bounds();   // визначено нижче (межі блоків, як у тренуванні)

static int count_char(const String& s, char what) {
  int n = 0;
  for (int i = 0; i < (int)s.length(); i++) if (s[i] == what) n++;
  return n;
}

void handleServerResponse(String response) {
  Serial.println("Server response:");
  Serial.println(response);
  // Діагностика: скільки байт тіла дійшло і як у ньому закодовані переводи.
  // Монітор порту часто «з'їдає» переводи рядків, тому друкуємо позиції EOL.
  Serial.printf("[RX] %d bytes, CR=%d LF=%d\n", (int)response.length(),
                (int)count_char(response, '\r'), (int)count_char(response, '\n'));

  // Тіло відповіді може йти після заголовків — відрізаємо все до \r\n\r\n
  int hdr_end = response.indexOf("\r\n\r\n");
  String body = (hdr_end >= 0) ? response.substring(hdr_end + 4) : response;

  // Позначка "[ОДНА] " означає: відповідь є, але її не підтвердила інша модель.
  // Для роботи з тілом її знімаємо, в лог виводимо станом.
  if (body.startsWith("[ОДНА] ")) {
    Serial.println("[AI] WARNING: single model answer, not confirmed");
    body.remove(0, strlen("[ОДНА] "));
  }

  if (parse_led_script(body) > 0) {
    compute_bounds();          // зупинки між номерами (тільки де їх кілька)
    server_pending_anim = true;
    Serial.printf("[LED] script parsed, %d steps, will run after upload cycle\n", animLen);
  } else if (body.startsWith("!FAIL")) {
    // Відмова: сам текст відповіді — '!FAIL: причина'.
    // Індикацію світлодіодом задає LED-скрипт від сервера (він є в тому ж тілі).
    Serial.println("[AI] no confident answer (refusal)");
  } else {
    Serial.println("[LED] no LED script in response (answer only)");
  }
}

// --- Розбір ---
static bool parse_color(const String& s, uint8_t* r, uint8_t* g, uint8_t* b) {
  if (s == "R") { *r = 45;  *g = 0;   *b = 0;   }   // яскравості як у Led_test
  else if (s == "G") { *r = 0;   *g = 100; *b = 0; }
  else if (s == "B") { *r = 0;   *g = 0;   *b = 20;  }
  else if (s == "W") { *r = 45;  *g = 100; *b = 20;  }
  else if (s == "Y") { *r = 45;  *g = 100; *b = 0;   }
  else if (s == "C") { *r = 0;   *g = 100; *b = 20;  }
  else if (s == "M") { *r = 45;  *g = 0;   *b = 20;  }
  else return false;
  return true;
}

static void trim_upper(String& s) {
  s.trim();
  s.toUpperCase();
}

static bool parse_step(String tok, LedStep* out) {
  // токен виду "R:ON:300" або з префіксом "LED:"
  trim_upper(tok);
  if (tok.startsWith("LED:")) tok = tok.substring(4);

  // розбиваємо на поля по ':'
  String f[5];
  int nf = 0, from = 0;
  while (nf < 5) {
    int p = tok.indexOf(':', from);
    if (p < 0) { f[nf++] = tok.substring(from); break; }
    f[nf++] = tok.substring(from, p);
    from = p + 1;
  }
  if (nf < 3) return false;

  if (!parse_color(f[0], &out->r, &out->g, &out->b)) return false;

  const String& m = f[1];
  if (m == "ON" || m == "BL") {
    if (m == "ON") out->mode = AM_ON; else out->mode = AM_BLINK;
    out->ms   = f[2].toInt();
    out->gap  = out->ms;
    out->reps = 1;
  } else if (m == "SP") {
    out->mode = AM_SPARK;
    out->ms   = f[2].toInt();
    out->gap  = (nf > 3 && f[3].length()) ? f[3].toInt() : out->ms;
    out->reps = (nf > 4 && f[4].length()) ? f[4].toInt() : 1;
    if (out->reps == 0) out->reps = 1;
  } else {
    return false;
  }

  if (out->ms < LED_MS_MIN) out->ms = LED_MS_MIN;
  if (out->ms > LED_MS_MAX) out->ms = LED_MS_MAX;
  if (out->gap < LED_MS_MIN) out->gap = LED_MS_MIN;
  if (out->gap > LED_MS_MAX) out->gap = LED_MS_MAX;
  return true;
}

// Парсер усього рядка -> anim[]. Повертає кількість кроків (0 = не той формат).
int parse_led_script(const String& text) {
  animLen = 0;

  // У тілі спершу йде сама відповідь, а LED-скрипт - з нового рядка.
  // Нормалізуємо будь-які переводи рядків у ';', щоб "2\r\nLED:..." теж працювало,
  // і прибираємо префікс "[ОДНА] " на початку.
  String norm = text;
  norm.replace("\r\n", ";");
  norm.replace("\r", ";");
  norm.replace("\n", ";");
  norm.trim();
  if (norm.startsWith("[ОДНА] ")) norm.remove(0, 7);

  if (norm.indexOf("LED:") < 0 && norm.indexOf("ON:") < 0 && norm.indexOf("SP:") < 0) {
    return 0;
  }

  int from = 0;
  while (animLen < LED_MAX_STEPS && from <= (int)norm.length()) {
    int p = norm.indexOf(';', from);
    String tok = (p < 0) ? norm.substring(from) : norm.substring(from, p);
    from = (p < 0) ? norm.length() + 1 : p + 1;

    trim_upper(tok);
    if (tok.length() == 0) continue;

    LedStep st;
    if (parse_step(tok, &st)) {
      // Будь-який ON із білим (W) — це пауза, а не колір. Так робить сервер,
      // і так його розуміє верстка: пауза = «нічого не світиться».
      if (st.mode == AM_ON && st.r == 45 && st.g == 100 && st.b == 20) {
        st.r = st.g = st.b = 0;
        st.gap = st.ms;                 // довжина паузи переїжджає в gap
        st.ms  = PAUSE_STEP_MS;         // маркер: пауза, а не біле світло
      }
      // Білий SP, де пауза дорівнює світлу — це маркер межі між номерами
      // (server.py → _stop_ms). Візуально така сама темрява, але зі стопом.
      if (st.mode == AM_SPARK && st.reps == 1 && st.gap == st.ms
          && st.r == 45 && st.g == 100 && st.b == 20) {
        st.mode = AM_STOP;
        st.r = st.g = st.b = 0;
      }
      anim[animLen++] = st;
    } else {
      Serial.printf("[LED] skipped token: %s\n", tok.c_str());
    }
  }
  return animLen;
}

// --- Відтворення ---
// Затримка, яка годує watchdog (анімація може тривати секунди)
void led_delay(uint32_t ms) {
  unsigned long t0 = millis();
  while (millis() - t0 < ms) {
    feed_wdt();
    lastActivityMs = millis();
    delay(5);
  }
}

// Під час відтворення завжди світиться РІВНО ОДИН колір: канали, яких
// немає в кроці, примусово гасяться. Без цього зелений після червоного
// лишався «залиплий» і два діоди горіли разом.
static inline void off_others(uint8_t r, uint8_t g, uint8_t b) {
  if (r == 0) set_led_ch(CH_R, 0);
  if (g == 0) set_led_ch(CH_G, 0);
  if (b == 0) set_led_ch(CH_B, 0);
}

void led_play(const LedStep& st) {
  switch (st.mode) {
    case AM_ON:
      set_brightness(st.r, st.g, st.b);
      off_others(st.r, st.g, st.b);
      led_delay(st.ms);
      break;

    case AM_BLINK: {
      // <мс> = повний період: половина світла, половина темряви
      uint32_t half = st.ms / 2;
      if (half < LED_MS_MIN / 2) half = LED_MS_MIN / 2;
      set_brightness(st.r, st.g, st.b); off_others(st.r, st.g, st.b); led_delay(half);
      set_brightness(0, 0, 0);          led_delay(half);
      break;
    }

    case AM_SPARK:
      for (uint16_t k = 0; k < st.reps; k++) {
        set_brightness(st.r, st.g, st.b); off_others(st.r, st.g, st.b); led_delay(st.ms);
        set_brightness(0, 0, 0);          led_delay(st.gap);
      }
      break;

    case AM_STOP:
      // Маркер межі між номерами: суцільна темрява на <мс>. Світити нічим
      // не можна — цей крок лише займає час паузи й позначає місце стопу
      // (див. is_stop_step()/compute_bounds()).
      set_brightness(0, 0, 0);
      led_delay(st.ms);
      break;
  }
  set_brightness(0, 0, 0);
}

// ---------------------------------------------------------------------------
// Відтворення сигналу з ручним керуванням темпом — рівно як у тренуванні:
// перший блок іде сам, на межі числових блоків сигнал зупиняється й чекає.
//   • 1 натискання  -> продовжити з того самого місця;
//   • 2 натискання  -> відтворити з початку;
//   • 10 с без дій  -> сам продовжує (щоб не застрягти назавжди).
// ---------------------------------------------------------------------------
// У тренуванні сигнал стоїть, доки не натиснуть. Тут таймаут лише як
// страховка, щоб ручка не зависла назавжди без людини: 45 с.
const uint32_t LED_RESUME_IDLE_MS = 45000;
// Подвійне натискання = «спочатку». У тренуванні це 200 мс; на залізі кнопка
// тугіша, тому 400. НАДВАЖЛИВО: тут є пауза між кліками, і чекер у loop()
// не має вважати їх одним «натиснув і відпустив» — інакше на перший же клік
// плата робила б новий кадр замість передачі кліку в led_wait_press().
const uint32_t LED_DBL_MS = 400;

// Чекає натискання кнопки-пробудження (вона на GND, активна LOW).
// Повертає: 1 = продовжити, 2 = повторити з початку, 0 = таймаут.
// Два кліки підряд у межах LED_DBL_MS = повтор спочатку (у тренуванні 200 мс,
// тут 400 через тугішу кнопку). Один клік = продовжити.
uint8_t led_wait_press() {
  set_brightness(0, 0, 0);
  Serial.println("[LED] pause -> press 1x = next, 2x = replay");
  unsigned long t0 = millis();
  bool pressed = false;
  unsigned long pressStart = 0;
  unsigned long firstPressAt = 0;
  bool haveFirst = false;

  while (millis() - t0 < LED_RESUME_IDLE_MS) {
    feed_wdt();
    lastActivityMs = millis();
    bool low = (digitalRead(WAKEUP_PIN) == LOW);

    if (low && !pressed) {                     // натиснули
      delay(DEBOUNCE_MS);
      low = (digitalRead(WAKEUP_PIN) == LOW);
      if (low) {
        pressed = true;
        pressStart = millis();
      }
      continue;
    }
    if (!low && pressed) {                     // відпустили = клік
      if (millis() - pressStart >= 20) {
        if (!haveFirst) {
          haveFirst = true;
          firstPressAt = millis();
        } else if (millis() - firstPressAt <= LED_DBL_MS) {
          Serial.println("[LED] double press -> replay");
          delay(30);
          return 2;
        }
      }
      pressed = false;
      continue;
    }
    // Перший клік уже був — чекаємо, чи не буде другого
    if (haveFirst && !pressed && millis() - firstPressAt > LED_DBL_MS) {
      Serial.println("[LED] press -> next");
      delay(30);
      return 1;
    }
    led_delay(5);
  }
  Serial.println("[LED] idle timeout -> next");
  return 1;
}

// --- Межі блоків (стопи) ----------------------------------------------------
// is_bound[i] = на кроці i треба зупинити сигнал і чекати натискання.
// Заповнюється compute_bounds() за маркером межі між номерами.
static bool is_bound[LED_MAX_STEPS];

// Зупинки сигналу — ЛИШЕ на межах між номерами.
//
// Сервер позначає таку межу окремим кроком `LED:W:SP:<ms>:<ms>:1` — білий
// спалах, що горить безперервно (див. _stop_ms() у server.py). Візуально це
// звичайна темна пауза, але для прошивки — явна ознака «тут закінчився
// номер, далі окремий номер».
//
// ЧОМУ ТАК. Раніше межа визначалася за довжиною паузи (>= 900 мс), як у
// тренуванні. Але в сервері пауза між цифрами ЧИСЛА теж 1000 мс
// (LED_GROUP_GAP_MS), тож «12» і «1 4» давали ІДЕНТИЧНИЙ скрипт, і плата
// зупинялась навіть на простому числі. Тепер жодного вгадування за
// розміром паузи: стоп є рівно там, де його поставив сервер.
//
// Для завдань з ОДНІЄЮ правильною відповіддю (і числових) сервер такого
// маркера не ставить взагалі — сигнал показується один раз від початку до
// кінця, без продовження по кліку.
static bool is_stop_step(const LedStep& x) {
  return x.mode == AM_STOP;
}

static void compute_bounds() {
  for (int i = 0; i < LED_MAX_STEPS; i++) is_bound[i] = false;
  for (int i = 0; i < animLen; i++) {
    if (is_stop_step(anim[i])) is_bound[i] = true;
  }
}

// Відтворює сигнал з зупинками на межах блоків. Повертає true, якщо
// користувач попросив «з початку» (тоді в loop() перезапускаємо).
bool led_play_anim() {
  Serial.printf("[LED] playing %d step(s)\n", animLen);
  for (int i = 0; i < animLen; i++) {
    const LedStep& st = anim[i];

    if ((st.mode == AM_ON && st.ms == PAUSE_STEP_MS) || st.mode == AM_STOP) {
      // Пауза = темрява, як у тренуванні: світло гаситься, темрява триває
      // рівно стільки, скільки сказав сервер.
      set_brightness(0, 0, 0);
      uint32_t hold = (st.mode == AM_STOP) ? st.ms
                    : ((st.gap == LED_MS_MIN) ? 0 : st.gap);
      led_delay(hold);
      // СТОП робимо лише на межі між номерами. Для завдань з однією
      // правильною відповіддю і числових сервер цього маркера не ставить,
      // тож сигнал іде від початку до кінця без зупинок.
      if (is_bound[i]) {
        Serial.println("[LED] block end -> press 1x = next, 2x = replay");
        uint8_t act = led_wait_press();     // 1 = далі, 2 = з початку
        if (act == 2) {
          set_brightness(0, 0, 0);
          Serial.println("[LED] restart");
          return true;
        }
      }
      continue;
    }

    led_play(st);
    // Годуємо watchdog і тримаємо таймер простою живим, поки триває анімація
    feed_wdt();
    lastActivityMs = millis();
  }
  set_brightness(0, 0, 0);
  Serial.println("[LED] done");
  return false;
}



// --- Автопошук адреси сервера ----------------------------------------------
// Зберігаємо робочу адресу в NVS, щоб наступного разу спробувати її першою.
#include <Preferences.h>
#include <WiFiUdp.h>

static void server_addr_save() {
  Preferences p;
  if (p.begin("ptb", false)) {
    p.putString("host", serverHost);
    p.putUShort("port", serverPortCur);
    p.end();
  }
}

static void server_addr_load() {
  Preferences p;
  if (p.begin("ptb", true)) {
    String h = p.getString("host", "");
    unsigned short pt = p.getUShort("port", serverPort);
    p.end();
    if (h.length() >= 7 && h.length() < sizeof(serverHost)) {
      strncpy(serverHost, h.c_str(), sizeof(serverHost) - 1);
      serverHost[sizeof(serverHost) - 1] = 0;
      serverPortCur = pt ? pt : serverPort;
      Serial.printf("[AUTO] last known server: %s:%u\n", serverHost, serverPortCur);
    }
  }
}

static void server_addr_set(const char* ip, uint16_t port) {
  if (!ip || !*ip) return;
  if (strncmp(serverHost, ip, sizeof(serverHost)) != 0 || serverPortCur != port) {
    Serial.printf("[AUTO] server found: %s:%u\n", ip, port);
  }
  strncpy(serverHost, ip, sizeof(serverHost) - 1);
  serverHost[sizeof(serverHost) - 1] = 0;
  serverPortCur = port ? port : serverPort;
  serverKnown = true;
  server_addr_save();
}

// Швидка перевірка «там справді наш сервер?» — TCP-коннект із коротким таймаутом.
static bool tcp_probe(const char* ip, uint16_t port, uint32_t timeoutMs) {
  WiFiClient c;
  c.setTimeout(timeoutMs);
  bool ok = c.connect(ip, port, timeoutMs);
  c.stop();
  return ok;
}

// 1) UDP broadcast-пошук. Сервер у відповідь шле "IP ПОРТ".
static bool server_discover_udp() {
  WiFiUDP udp;
  if (!udp.begin(0)) {
    Serial.println("[AUTO] udp begin failed");
    return false;
  }
  // Широкомовні адреси: загальний broadcast і обчислений для нашої підмережі
  IPAddress bc_a = WiFi.broadcastIP();                    // e.g. 192.168.43.255
  IPAddress ip   = WiFi.localIP();
  IPAddress mask = WiFi.subnetMask();
  IPAddress bc_b;
  for (int i = 0; i < 4; i++) bc_b[i] = (uint8_t)(ip[i] | (uint8_t)~mask[i]);

  const char* msg = "PTB?";
  for (int round = 0; round < 3; round++) {
    for (int t = 0; t < 2; t++) {
      udp.beginPacket(t ? bc_b : bc_a, DISCOVER_UDP_PORT);
      udp.write((const uint8_t*)msg, strlen(msg));
      udp.endPacket();
    }
    uint32_t waitUntil = millis() + 600;
    while ((int32_t)(millis() - waitUntil) < 0) {
      int sz = udp.parsePacket();
      if (sz > 0) {
        char buf[48];
        int n = udp.read(buf, sizeof(buf) - 1);
        if (n > 0) {
          buf[n] = 0;
          char ipbuf[32] = {0};
          unsigned pt = serverPort;
          if (sscanf(buf, "%31s %u", ipbuf, &pt) >= 1) {
            udp.stop();
            server_addr_set(ipbuf, (uint16_t)pt);
            return true;
          }
        }
      }
      delay(5);
    }
  }
  udp.stop();
  return false;
}

// 2) HTTP-пошук через шлюз (тут він же — точка доступу телефона).
static bool server_discover_http() {
  IPAddress gw = WiFi.gatewayIP();
  if ((uint32_t)gw == 0) return false;
  WiFiClient c;
  c.setTimeout(1200);
  if (!c.connect(gw, DISCOVER_HTTP_PORT, 1200)) return false;
  c.printf("GET %s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n",
           discoverPath, gw.toString().c_str());
  String resp;
  uint32_t deadline = millis() + 1500;
  while ((int32_t)(millis() - deadline) < 0) {
    while (c.available()) {
      resp += (char)c.read();
      if (resp.length() > 512) break;
    }
    if (!c.connected() && !c.available()) break;
    delay(5);
  }
  c.stop();
  int he = resp.indexOf("\r\n\r\n");
  if (he < 0) return false;
  String body = resp.substring(he + 4);
  body.trim();
  char ipbuf[32] = {0};
  unsigned pt = serverPort;
  if (sscanf(body.c_str(), "%31s %u", ipbuf, &pt) >= 1 &&
      strchr(ipbuf, '.') != nullptr) {
    server_addr_set(ipbuf, (uint16_t)pt);
    return true;
  }
  return false;
}

// Знайти сервер у поточній мережі. Повертає true, якщо адреса відома й жива.
bool server_ensure() {
  // а) остання відома адреса ще жива — нічого не шукаємо
  if (serverKnown && tcp_probe(serverHost, serverPortCur, 400)) return true;

  // б) UDP broadcast
  if (server_discover_udp() && tcp_probe(serverHost, serverPortCur, 800)) return true;

  // в) HTTP через шлюз
  if (server_discover_http() && tcp_probe(serverHost, serverPortCur, 800)) return true;

  // г) ворінь той самий, що телефон, — часто там і сервер
  IPAddress gw = WiFi.gatewayIP();
  if ((uint32_t)gw != 0 &&
      tcp_probe(gw.toString().c_str(), serverPort, 500)) {
    server_addr_set(gw.toString().c_str(), serverPort);
    return true;
  }

  // д) крайній випадок — запасна адреса з коду
  if (tcp_probe(SERVER_FALLBACK_HOST, serverPort, 500)) {
    server_addr_set(SERVER_FALLBACK_HOST, serverPort);
    return true;
  }

  Serial.println("[AUTO] server not found in this network");
  return false;
}

// Wi-Fi під'єднується один раз і тримається до глибокого сну.
bool wifi_ensure() {
  if (WiFi.status() == WL_CONNECTED) return true;

  Serial.printf("Connecting to %s", ssid);
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);          // без modem-sleep — стабільніше з'єднання
  WiFi.begin(ssid, password);
  unsigned long startTime = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - startTime < 15000) {
    Serial.print(".");
    delay(300);
  }

  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("\nWiFi connection failed! (retry next press)");
    return false;
  }
  Serial.printf("\nWiFi connected! IP: %s, gw %s\n",
                WiFi.localIP().toString().c_str(),
                WiFi.gatewayIP().toString().c_str());
  blink_wifi_ok();               // один короткий синій блимок = «є Wi-Fi»
  server_ensure();
  return true;
}

// Скільки кадрів робити за одне натискання і яка пауза між ними.
// Після переходу на UXGA 1600x1200 + fb_count = 2 у PSRAM тримати 3 кадри
// одночасно замало місця, тому за одне натискання робимо ОДИН кадр
// і його ж відправляємо: серверу цього достатньо.
// ДВА кадри = варіант 1 і варіант 2 (сервер розпізнає кожен окремо й
// ставить між ними паузу-стоп у LED). Один кадр = одне завдання.
const int           SHOT_COUNT = 2;
const unsigned long SHOT_GAP_MS = 70UL;      // мс між кадрами (ледь помітна пауза)

// Один повний цикл: (Wi-Fi вже є) -> фото -> upload.
// Wi-Fi НЕ вимикається: з'єднання живе до глибокого сну.
// Повертає true, якщо досягли кінця (успішно чи ні — не важливо).
// Сам по собі НЕ засинає.
bool do_capture_cycle() {
  // --- Wi-Fi ---
  if (!wifi_ensure()) {
    return false;
  }

  // --- Camera (лише перший раз) ---
  if (!cameraStarted) {
    configCamera();
    Serial.println("Camera ready");
    delay(1000); // Час для автоекспозиції
  }

  // --- Capture (кілька кадрів підряд, усі йдуть на сервер) ---
  camera_fb_t *frames[SHOT_COUNT];
  int shotCount = 0;

  for (int i = 0; i < SHOT_COUNT; i++) {
    if (i > 0) delay(SHOT_GAP_MS);
    camera_fb_t *fb = esp_camera_fb_get();
    if (!fb) {
      Serial.printf("Picture %d/%d failed\n", i + 1, SHOT_COUNT);
      break;
    }
    frames[shotCount++] = fb;
    Serial.printf("Picture %d/%d taken! Size: %zu bytes\n", i + 1, SHOT_COUNT, fb->len);
    blink_shot();   // коротюсінький блік: кадр реально зроблено
  }

  if (shotCount == 0) {
    Serial.println("Camera capture failed");
    return false;
  }

  // Звільняємо всі буфери на будь-якому виході з функції
  auto release_frames = [&]() {
    for (int i = 0; i < shotCount; i++) {
      if (frames[i]) { esp_camera_fb_return(frames[i]); frames[i] = nullptr; }
    }
  };

  // --- Upload (multipart/form-data, усі кадри в одному запиті) ---
  WiFiClient client;
  client.setTimeout(20000); // UXGA-кадр більший за FHD: даємо 20 с

  // Межова лінія multipart і попередній підрахунок Content-Length,
  // щоб надіслати один запит без chunked-кодування.
  String boundary = "----PTB" + String((unsigned long)millis(), HEX);
  size_t bodyLen = 0;
  for (int i = 0; i < shotCount; i++) {
    char head[160];
    int n = snprintf(head, sizeof(head),
                     "--%s\r\nContent-Disposition: form-data; name=\"image%d\"; "
                     "filename=\"shot%d.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n",
                     boundary.c_str(), i, i);
    bodyLen += (size_t)n + frames[i]->len + 2;   // + CRLF після даних
  }
  // "--" + boundary + "--\r\n" = 2 + len + 2 + 2
  size_t tailLen = boundary.length() + 6;
  bodyLen += tailLen;

  // Якщо адреса застаріла (телефон видав нову підмережу) — шукаємо заново.
  // Другий шанс перед відправкою: іноді Wi-Fi щойно піднявся.
  if (!tcp_probe(serverHost, serverPortCur, 400)) {
    serverKnown = false;
    server_ensure();
    delay(200);
    if (!tcp_probe(serverHost, serverPortCur, 600)) server_ensure();
  }
  Serial.printf("[AUTO] using %s:%u\n", serverHost, serverPortCur);

  Serial.printf("Connecting to server %s:%u...\n", serverHost, serverPortCur);
  if (!client.connect(serverHost, serverPortCur)) {
    Serial.println("TCP connect failed!");
  } else {
    client.printf("POST %s HTTP/1.1\r\n", serverPath);
    client.printf("Host: %s:%u\r\n", serverHost, serverPortCur);
    client.printf("Content-Type: multipart/form-data; boundary=%s\r\n", boundary.c_str());
    client.printf("Content-Length: %zu\r\n", bodyLen);
    client.println("Connection: close");
    client.println();

    for (int i = 0; i < shotCount; i++) {
      char head[160];
      int n = snprintf(head, sizeof(head),
                       "--%s\r\nContent-Disposition: form-data; name=\"image%d\"; "
                       "filename=\"shot%d.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n",
                       boundary.c_str(), i, i);
      client.write((const uint8_t *)head, (size_t)n);

      // Передаємо дані прямо з буфера камери без malloc (економимо пам'ять)
      size_t sent = 0;
      uint8_t *buf = frames[i]->buf;
      size_t len = frames[i]->len;
      while (sent < len) {
        size_t toSend = (len - sent > 1024) ? 1024 : (len - sent);
        client.write(buf + sent, toSend);
        sent += toSend;
      }
      client.print("\r\n");
      Serial.printf("Uploaded frame %d/%d (%zu bytes)\n", i + 1, shotCount, len);
    }

    client.printf("--%s--\r\n", boundary.c_str());
    Serial.println("Upload done, waiting for response...");

    String response = "";
    while (client.connected() || client.available()) {
      if (client.available()) {
        char c = client.read();
        response += c;
      }
    }
    handleServerResponse(response);
    client.stop();
  }

  release_frames();

  return true;
}

// ---------------------------------------------------------------------------
void setup() {
  Serial.begin(115200);
  // S3 іноді потребує паузи для ініціалізації USB Serial
  delay(1000); 

  pinMode(WAKEUP_PIN, INPUT_PULLUP);
  btnLastRaw = (digitalRead(WAKEUP_PIN) == LOW);
  btnStable  = btnLastRaw;

  setup_led_pwm();          // RGB LED через ledc
  set_brightness(0, 0, 0);

  // --- BUTTON WAKEUP ---
  // На XIAO S3 кнопка BOOT на GPIO 0
  esp_sleep_enable_ext0_wakeup(WAKEUP_PIN, 0); 

  if (esp_sleep_get_wakeup_cause() != ESP_SLEEP_WAKEUP_EXT0) {
    Serial.println("Normal boot. Entering Deep Sleep (press BOOT button)...");
    Serial.flush();
    delay(100);
    esp_deep_sleep_start();
  }

  Serial.println("Wakeup by button!");
  wakeup_ready = true;

  // Сигнал «прокинувся, чекаю на кнопку»: два короткі зелені блики.
  // Кадр після пробудження НЕ робимо — користувач сам натискає кнопку,
  // коли навів ручку на завдання.
  blink_wakeup();

  // Wi-Fi піднімаємо одразу після пробудження і тримаємо до глибокого сну.
  // Адресу сервера беремо з NVS і підтверджуємо/перенаходимо в цій мережі.
  server_addr_load();
  wifi_ensure();

  Serial.println("[BTN] awake, waiting for press to take a photo");

  // Таймер бездіяльності стартує одразу після пробудження
  lastActivityMs = millis();
  Serial.printf("Idle timer started: sleep after %lu s без натискань; WiFi %s\n",
                IDLE_SLEEP_MS / 1000,
                WiFi.status() == WL_CONNECTED ? "CONNECTED (kept alive)" : "offline");
}

void loop() {
  // --- Кнопка: коротке натискання = ще одне фото (без сну) ---
  bool raw = (digitalRead(WAKEUP_PIN) == LOW);
  unsigned long now = millis();
  if (raw != btnLastRaw) {
    btnLastRaw = raw;
    btnRawChangeMs = now;
  }
  if ((now - btnRawChangeMs) >= DEBOUNCE_MS && raw != btnStable) {
    btnStable = raw;
    if (!btnStable) {
      // Перший клік може бути половиною подвійного. Тому чекаємо все вікно
      // LED_DBL_MS: якщо за нього більше натискань не було — це одиночне
      // натискання «зробити кадр». Якщо було — вважаємо, що людина натиснула
      // двічі (у тренуванні це «повтор спочатку»), і кадр не робимо.
      {
        unsigned long t0 = millis();
        while (millis() - t0 < LED_DBL_MS) {
          feed_wdt();
          if (digitalRead(WAKEUP_PIN) == LOW) {
            Serial.println("[BTN] second click -> not a capture");
            break;
          }
          delay(5);
        }
      }
      // Відпускання = натискання (як у вихідній логіці — кнопка на GND)
      Serial.println("[BTN] pressed -> capture again");
      do_capture_cycle();
      Serial.printf("[NET] WiFi still %s\n",
                    WiFi.status() == WL_CONNECTED ? "connected" : "disconnected");

      // Якщо сервер прислав алгоритм блимання — відтворюємо його
      if (server_pending_anim) {
        server_pending_anim = false;
        while (led_play_anim()) {             // подвійне натискання = з початку
          feed_wdt();
        }
        // Останнє натискання під час сигналу не має летіти в loop() як «ще фото»
        btnLastRaw = (digitalRead(WAKEUP_PIN) == LOW);
        btnStable = btnLastRaw;
        btnRawChangeMs = millis();
        Serial.println("[LED] animation finished");
      }
    }
    lastActivityMs = millis();
  }

  // Якщо зв'язок все ж впав (роутер перезавантажився) — тихо відновлюємо,
  // не чекаючи наступного натискання
  if (WiFi.status() != WL_CONNECTED && (millis() - lastActivityMs) < IDLE_SLEEP_MS) {
    static unsigned long lastRetry = 0;
    if (now - lastRetry > 5000) {
      lastRetry = now;
      Serial.println("[NET] WiFi lost -> reconnect");
      wifi_ensure();
    }
  }

  // Адреса сервера могла протухнути (телефон перезавантажився за нас):
  // раз на 20 с перевіряємо, чи він ще там, де ми думаємо.
  if (WiFi.status() == WL_CONNECTED && (millis() - lastActivityMs) < IDLE_SLEEP_MS) {
    static unsigned long lastSrvCheck = 0;
    if (now - lastSrvCheck > 20000) {
      lastSrvCheck = now;
      if (!tcp_probe(serverHost, serverPortCur, 300)) {
        Serial.println("[AUTO] server moved -> searching again");
        serverKnown = false;
        server_ensure();
      }
    }
  }

  // --- Сон ТІЛЬКИ за таймером бездіяльності ---
  if (millis() - lastActivityMs >= IDLE_SLEEP_MS) {
    Serial.printf("No activity for %lu s -> going to deep sleep...\n", IDLE_SLEEP_MS / 1000);
    Serial.flush();
    delay(50);
    esp_sleep_enable_ext0_wakeup(WAKEUP_PIN, 0);
    esp_deep_sleep_start();
  }

  delay(10);
}
