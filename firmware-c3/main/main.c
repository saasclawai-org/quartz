/**
 * main.c — Quartz ESP32-S3 Miner (Headless Build)
 *
 * Minimal main for first flashable binary.
 * Mining loop + WiFi connection to testnet node.
 * Display/button support added per-board in full build.
 */

#include "quartz.h"
#include "quartz_attest.h"
#include "quartz_pool.h"
#include "quartz_entropy.h"
#include "quartz_supply_chain.h"
#include "quartz_wallet.h"
#include "quartz_display.h"
#include "quartz_wifi.h"
#include "quartz_ota.h"
#include "quartz_puf.h"
#include "quartz_pay.h"
#include "quartz_agent.h"
#include "quartz_ble.h"
#include "quartz_mesh.h"
#include "quartz_qr.h"
#include <string.h>
#include <stdio.h>
#include <strings.h>
#include <ctype.h>
#include <stdlib.h>
#include <unistd.h>

#ifdef ESP_PLATFORM
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_random.h"
#include "esp_mac.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "driver/gpio.h"
#include "driver/adc.h"
#include "nvs_flash.h"
#include "esp_system.h"
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "lwip/sockets.h"
#else
#define ESP_LOGI(tag, fmt, ...)
#define ESP_LOGE(tag, fmt, ...)
#define ESP_LOGW(tag, fmt, ...)
#define vTaskDelay(x)
#define portTICK_PERIOD_MS 1
#endif

/* Runtime scratchpad size — set during init based on available RAM */
int g_scratchpad_size = QUARTZ_SCRATCHPAD_SIZE;

static const char *TAG = "MAIN";
uint32_t g_last_hps = 0;  /* current hashrate, read by mining_submit */

/* === Testnet Configuration ===
 * The real node endpoint lives in quartz_wifi.h (NODE_HOST/NODE_PORT) —
 * override at build time or edit there. */

/* === M5Stack Core Buttons === */
#define BTN_A_PIN   39   /* Left button (SENSOR_VN) */
#define BTN_B_PIN   38   /* Middle button */
#define BTN_C_PIN   37   /* Right button */

/* Button state */
static bool btn_a_pressed = false;
static bool btn_b_pressed = false;
static bool btn_c_pressed = false;
static float s_payment_amount = 0.1f;  /* default QR amount */

/* PIN entry state (M5Stack 3-button input) */
static char s_pin_display[9] = {0};
static int s_pin_len = 0;
static int s_pin_digit = 0;
static uint32_t btn_last_read_sec = 0;
static uint32_t btn_debounce_count = 0;
static int64_t btn_a_low_since_us = 0;  /* timestamp when A first read low */
static int64_t btn_b_low_since_us = 0;
static int64_t btn_c_low_since_us = 0;

#define BTN_DEBOUNCE_US       200000  /* 200ms debounce */
#define BTN_COOLDOWN_SEC       1       /* min 1s between button actions */
#define BTN_STARTUP_GRACE_SEC  10      /* ignore button presses in first 10s after boot */
#define BTN_FLOAT_CHECK_COUNT  5       /* samples for floating-pin detection */
#define BTN_FLOAT_CHECK_US     1000    /* 1ms between samples */

static void init_buttons(void) {
    /* GPIO39 (BTN_A) is shared with light sensor ADC1_CH3.
     * GPIO38/37 are ADC1_CH2/CH1 but work as digital (agent doesn't
     * reconfigure them). We'll read BTN_A via ADC instead. */
    gpio_config_t btn_conf = {
        .pin_bit_mask = (1ULL << BTN_B_PIN) | (1ULL << BTN_C_PIN),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&btn_conf);
    /* GPIO39 is configured as ADC by quartz_agent_init — no digital config needed */
}

/* Distinguish a real button press from a floating pin.
 * For GPIO38/37: digital read with multi-sample.
 * For GPIO39: ADC read (pin is in ADC mode for light sensor).
 * When button pressed → GND → ADC ~0. When unpressed → floats higher. */
static bool btn_is_pressed_digital(int pin) {
    for (int i = 0; i < BTN_FLOAT_CHECK_COUNT; i++) {
        if (gpio_get_level(pin) != 0) return false;
        ets_delay_us(BTN_FLOAT_CHECK_US);
    }
    return true;
}

static bool btn_a_is_pressed(void) {
    /* GPIO39 is ADC1_CHANNEL_3. Read ADC: 0 = pressed (GND), >200 = not pressed */
    int val = adc1_get_raw(ADC1_CHANNEL_3);
    return (val >= 0 && val < 100);  /* threshold: pressed = near 0V */
}

static void poll_buttons(void) {
    uint32_t now = esp_timer_get_time() / 1000000;

    /* Ignore buttons during startup grace period */
    if (now < BTN_STARTUP_GRACE_SEC) return;

    /* Cooldown check (applies to all buttons) */
    if (btn_last_read_sec > 0 && (now - btn_last_read_sec) < BTN_COOLDOWN_SEC) return;

    int64_t now_us = esp_timer_get_time();

    /* Read button states.
     * A: via ADC (GPIO39 is in ADC mode for light sensor)
     * B/C: via digital GPIO (work fine) */
    bool a_raw = btn_a_is_pressed();
    bool b_raw = (gpio_get_level(BTN_B_PIN) == 0);
    bool c_raw = (gpio_get_level(BTN_C_PIN) == 0);

    /* Track when each button first goes active */
    if (a_raw) { if (btn_a_low_since_us == 0) btn_a_low_since_us = now_us; }
    else { btn_a_low_since_us = 0; btn_a_pressed = false; }

    if (b_raw) { if (btn_b_low_since_us == 0) btn_b_low_since_us = now_us; }
    else { btn_b_low_since_us = 0; btn_b_pressed = false; }

    if (c_raw) { if (btn_c_low_since_us == 0) btn_c_low_since_us = now_us; }
    else { btn_c_low_since_us = 0; btn_c_pressed = false; }

    /* BTN A: toggle mining <-> payment screen, or PIN digit+ if locked */
    if (a_raw && !btn_a_pressed && btn_a_low_since_us > 0 &&
        (now_us - btn_a_low_since_us) >= BTN_DEBOUNCE_US) {
        btn_a_pressed = true;
        btn_last_read_sec = now;
        if (quartz_display_get_screen() == QZ_SCREEN_PIN_ENTRY) {
            /* PIN entry: A increments current digit */
            s_pin_digit = (s_pin_digit + 1) % 10;
            quartz_display_pin_entry_m5stack(s_pin_digit, s_pin_len,
                10 - quartz_wallet_pin_attempts());
        } else if (quartz_display_get_screen() == QZ_SCREEN_PAYMENT) {
            quartz_display_set_screen(QZ_SCREEN_MINING);
        } else {
            quartz_display_set_screen(QZ_SCREEN_PAYMENT);
            quartz_display_qr_payment(quartz_wallet_get_address(), s_payment_amount);
        }
        return;
    }

    /* BTN B: payment amount+, or PIN next digit if locked */
    if (b_raw && !btn_b_pressed && btn_b_low_since_us > 0 &&
        (now_us - btn_b_low_since_us) >= BTN_DEBOUNCE_US) {
        if (!btn_is_pressed_digital(BTN_B_PIN)) {
            btn_b_low_since_us = 0;
            return;
        }
        btn_b_pressed = true;
        btn_last_read_sec = now;
        if (quartz_display_get_screen() == QZ_SCREEN_PIN_ENTRY) {
            /* PIN entry: B locks current digit and moves to next */
            if (s_pin_len < 8) {
                s_pin_display[s_pin_len++] = '0' + s_pin_digit;
                s_pin_display[s_pin_len] = '\0';
                s_pin_digit = 0;
            }
            quartz_display_pin_entry_m5stack(s_pin_digit, s_pin_len,
                10 - quartz_wallet_pin_attempts());
        } else if (quartz_display_get_screen() == QZ_SCREEN_PAYMENT) {
            s_payment_amount += 0.1f;
            quartz_display_qr_payment(quartz_wallet_get_address(), s_payment_amount);
        }
        return;
    }

    /* BTN C: payment amount-, or PIN confirm if locked */
    if (c_raw && !btn_c_pressed && btn_c_low_since_us > 0 &&
        (now_us - btn_c_low_since_us) >= BTN_DEBOUNCE_US) {
        if (!btn_is_pressed_digital(BTN_C_PIN)) {
            btn_c_low_since_us = 0;
            return;
        }
        btn_c_pressed = true;
        btn_last_read_sec = now;
        if (quartz_display_get_screen() == QZ_SCREEN_PIN_ENTRY) {
            /* PIN entry: C confirms and submits PIN */
            if (s_pin_len >= 4) {
                if (quartz_wallet_check_pin(s_pin_display) == QZ_WALLET_OK) {
                    quartz_wallet_reset_pin_attempts();
                    ESP_LOGI(TAG, "PIN correct via M5Stack buttons");
                    quartz_display_clear(QZ_COLOR_BLACK);
                    quartz_display_set_screen(QZ_SCREEN_MINING);
                } else {
                    ESP_LOGW(TAG, "Wrong PIN via buttons");
                    quartz_wallet_record_failed_pin();
                    s_pin_len = 0;
                    s_pin_display[0] = '\0';
                    s_pin_digit = 0;
                    quartz_display_pin_entry_m5stack(0, 0,
                        10 - quartz_wallet_pin_attempts());
                }
            }
        } else if (quartz_display_get_screen() == QZ_SCREEN_PAYMENT) {
            if (s_payment_amount > 0.1f) s_payment_amount -= 0.1f;
            quartz_display_qr_payment(quartz_wallet_get_address(), s_payment_amount);
        }
        return;
    }
}

/* === Mining State === */
static volatile bool s_mining = false;
/* mining stats now in quartz.c */
static uint32_t s_start_time = 0;
static uint32_t s_hash_count = 0;
static uint32_t s_blocks_found = 0;

#ifdef ESP_PLATFORM
/* === NVS Init === */
static void init_nvs(void) {
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ESP_ERROR_CHECK(nvs_flash_init());
    }
}

/* ============================================================
 * Serial Console — always-on command interface
 * Runs as its own task; mining keeps running.
 * Commands: help | address | seed | recover <12 words> | pin <d> | setpin <d> | pinstatus | wifi [<ssid> <pass>|status] | portal
 * ============================================================ */
static void console_task(void *pvParameters) {
    static char line[256];
    int pos = 0;

    ESP_LOGI(TAG, "Console ready — type 'help'");

    for (;;) {
        char ch;
        /* v089.14 (GH #2 follow-up): while the wallet is unconfirmed, the
         * mining_task confirm loop owns stdin ('confirm'/'pin'/'wifi'/help
         * all live there). Two readers on one fd split keystrokes between
         * them — serial 'confirm' could never assemble a full line, which
         * blocked first-boot provisioning for anyone without the app.
         * Defer this reader until the seed is confirmed. */
        if (!quartz_wallet_is_backup_confirmed()) {
            vTaskDelay(pdMS_TO_TICKS(200));
            continue;
        }
        int n = read(STDIN_FILENO, &ch, 1);
        if (n != 1) {
            vTaskDelay(pdMS_TO_TICKS(100));
            continue;
        }
        /* Local echo so typed commands are visible between log lines */
        if (ch == '\r' || ch == '\n') {
            putchar('\n'); fflush(stdout);
        } else if (ch == 0x08 || ch == 0x7f) {
            if (pos > 0) { pos--; fputs("\b \b", stdout); fflush(stdout); }
        } else {
            putchar(ch); fflush(stdout);
        }
        if (ch != '\n' && ch != '\r') {
            if (pos < (int)sizeof(line) - 1) line[pos++] = ch;
            continue;
        }
        line[pos] = '\0';
        pos = 0;

        if (strcasecmp(line, "help") == 0) {
            ESP_LOGI(TAG, "Commands:");
            ESP_LOGI(TAG, "  address              show wallet address");
            ESP_LOGI(TAG, "  seed                 show backup phrase (unlocks via PIN if set)");
            ESP_LOGI(TAG, "  recover <12 words>   replace wallet from seed phrase, then reboot");
            ESP_LOGI(TAG, "  send <addr> <amount> sign + broadcast tx (e.g. send Qk... 1.5)");
            ESP_LOGI(TAG, "  pin <digits>         unlock (if PIN set)");
            ESP_LOGI(TAG, "  setpin <digits>      set/change PIN");
            ESP_LOGI(TAG, "  pinstatus            PIN state");
            ESP_LOGI(TAG, "  wifi <ssid> <pass>   set WiFi credentials directly (v089.21)");
            ESP_LOGI(TAG, "  wifi status          WiFi state + stored SSID + last disconnect reason");
            ESP_LOGI(TAG, "  wifi                 wipe WiFi credentials — portal starts immediately");
            ESP_LOGI(TAG, "  portal               reboot into the provisioning portal (creds kept)");
            ESP_LOGI(TAG, "  meshscan             list nearby WiFi networks + channels");
            ESP_LOGI(TAG, "  meshch <1-13|0>      lock/clear portal mesh channel, reboot");
            ESP_LOGI(TAG, "  ble [on|off]          pair-mode BLE window (5 min) for app pairing");
            ESP_LOGI(TAG, "  anchor [on|off]       cluster anchor mode — pause own mining, relay peer finds");
        } else if (strcasecmp(line, "address") == 0) {
            ESP_LOGI(TAG, "Address: %s", quartz_wallet_get_address());
        } else if (strcasecmp(line, "seed") == 0) {
            if (quartz_wallet_has_pin() && !quartz_ble_is_unlocked()) {
                ESP_LOGW(TAG, "PIN set — 'pin <digits>' first");
            } else {
                char words[12][12];
                if (quartz_wallet_get_seed_phrase_for_backup(words, 12) == QZ_WALLET_OK) {
                    ESP_LOGI(TAG, "Seed phrase:");
                    for (int i = 0; i < 12; i += 4) {
                        ESP_LOGI(TAG, "  %2d %-11s %2d %-11s %2d %-11s %2d %s",
                                 i + 1, words[i], i + 2, words[i + 1],
                                 i + 3, words[i + 2], i + 4, words[i + 3]);
                    }
                    if (!quartz_wallet_has_canonical_entropy()) {
                        ESP_LOGW(TAG, "⚠️ LEGACY wallet — this phrase CANNOT restore it.");
                        ESP_LOGW(TAG, "   Use 'recover <12 words>' to migrate to a canonical wallet.");
                    }
                } else {
                    ESP_LOGE(TAG, "No wallet");
                }
            }
        } else if (strncasecmp(line, "recover ", 8) == 0) {
            /* recover word1 word2 ... word12 */
            char words[12][12];
            int wi = 0;
            char *tok = line + 8;
            bool ok = true;
            while (wi < 12 && ok) {
                while (*tok == ' ') tok++;
                if (*tok == '\0') { ok = false; break; }
                char *end = strchr(tok, ' ');
                size_t len = end ? (size_t)(end - tok) : strlen(tok);
                if (len == 0 || len > 11) { ok = false; break; }
                memcpy(words[wi], tok, len);
                words[wi][len] = '\0';
                for (char *p = words[wi]; *p; p++) *p = tolower((unsigned char)*p);
                wi++;
                tok = end ? end + 1 : tok + len;
            }
            if (!ok || wi != 12 || *tok != '\0') {
                ESP_LOGE(TAG, "Usage: recover <12 words>");
            } else if (quartz_wallet_has_pin() && !quartz_ble_is_unlocked()) {
                ESP_LOGW(TAG, "PIN set — 'pin <digits>' first");
            } else {
                bool testnet = quartz_wallet_is_testnet();
                quartz_wallet_err_t rerr = quartz_wallet_restore(words, testnet);
                if (rerr == QZ_WALLET_OK) {
                    ESP_LOGI(TAG, "✅ Wallet restored — new address: %s", quartz_wallet_get_address());
                    ESP_LOGI(TAG, "Rebooting in 2s...");
                    vTaskDelay(pdMS_TO_TICKS(2000));
                    esp_restart();
                } else if (rerr == QZ_WALLET_ERR_INVALID) {
                    ESP_LOGE(TAG, "❌ Invalid seed phrase (bad word or checksum)");
                } else {
                    ESP_LOGE(TAG, "❌ Restore failed (code %d)", rerr);
                }
            }
        } else if (strncasecmp(line, "send ", 5) == 0) {
            /* send <to_address> <amount_qz> — signs on-device, broadcasts via node */
            char to[40];
            long long sats = 0;
            int frac = 0;
            bool dot = false, ok = true;

            const char *p = line + 5;
            while (*p == ' ') p++;
            char *sp = strchr(p, ' ');
            if (!sp) {
                ESP_LOGE(TAG, "Usage: send <address> <amount_qz>  (e.g. send QkAbc... 1.5)");
                goto console_next;
            }
            size_t alen = (size_t)(sp - p);
            if (alen == 0 || alen >= sizeof(to)) {
                ESP_LOGE(TAG, "Bad address");
                goto console_next;
            }
            memcpy(to, p, alen);
            to[alen] = '\0';
            const char *amt = sp + 1;

            /* Parse decimal amount into integer sats (no float math) */
            for (const char *q = amt; *q && *q != ' '; q++) {
                if (*q == '.') {
                    if (dot) { ok = false; break; }
                    dot = true;
                    continue;
                }
                if (*q < '0' || *q > '9') { ok = false; break; }
                if (dot) {
                    if (frac >= 8) { ok = false; break; }  /* max 8 decimals */
                    frac++;
                }
                sats = sats * 10 + (*q - '0');
            }
            for (int i = frac; i < 8; i++) sats *= 10;  /* scale to sats */

            if (!ok || sats <= 0) {
                ESP_LOGE(TAG, "Bad amount (max 8 decimals)");
                goto console_next;
            }
            if (quartz_wallet_has_pin() && !quartz_ble_is_unlocked()) {
                ESP_LOGW(TAG, "PIN set — 'pin <digits>' first");
                goto console_next;
            }
            {
                const char *from = quartz_wallet_get_address();
                const uint8_t *pub = quartz_wallet_get_pubkey();
                if (!from || !pub) {
                    ESP_LOGE(TAG, "No wallet");
                    goto console_next;
                }

                /* message = "<from><to><amount_sats>" — exact node format */
                char sats_str[24], msg[128], msg_hex[257],
                     sig_hex[129], pub_hex[65], amount_qz[32];
                snprintf(sats_str, sizeof(sats_str), "%lld", sats);
                snprintf(msg, sizeof(msg), "%s%s%s", from, to, sats_str);

                uint8_t sig[64];
                if (quartz_wallet_sign((const uint8_t *)msg, strlen(msg), sig) != QZ_WALLET_OK) {
                    ESP_LOGE(TAG, "Signing failed");
                    goto console_next;
                }
                static const char hx[] = "0123456789abcdef";
                for (int i = 0; i < 64; i++) {
                    sig_hex[i * 2] = hx[sig[i] >> 4];
                    sig_hex[i * 2 + 1] = hx[sig[i] & 0xF];
                }
                sig_hex[128] = '\0';
                for (int i = 0; i < 32; i++) {
                    pub_hex[i * 2] = hx[pub[i] >> 4];
                    pub_hex[i * 2 + 1] = hx[pub[i] & 0xF];
                }
                pub_hex[64] = '\0';
                for (size_t i = 0; i < strlen(msg); i++) {
                    msg_hex[i * 2] = hx[(uint8_t)msg[i] >> 4];
                    msg_hex[i * 2 + 1] = hx[(uint8_t)msg[i] & 0xF];
                }
                msg_hex[strlen(msg) * 2] = '\0';

                /* sats -> QZ decimal string, trailing zeros stripped */
                long long whole = sats / 100000000LL, rem = sats % 100000000LL;
                snprintf(amount_qz, sizeof(amount_qz), "%lld.%08lld", whole, rem);
                for (char *e = amount_qz + strlen(amount_qz) - 1; *e == '0'; e--) *e = '\0';
                if (amount_qz[strlen(amount_qz) - 1] == '.') amount_qz[strlen(amount_qz) - 1] = '\0';

                char body[768], response[1024];
                snprintf(body, sizeof(body),
                         "{\"from\":\"%s\",\"to\":\"%s\",\"amount\":%s,"
                         "\"signature\":\"%s\",\"public_key\":\"%s\",\"message\":\"%s\"}",
                         from, to, amount_qz, sig_hex, pub_hex, msg_hex);

                ESP_LOGI(TAG, "Sending %s QZ to %s ...", amount_qz, to);
                int rc = quartz_http_request("POST", "/api/v1/send", body, response, sizeof(response));
                if (rc < 0) {
                    ESP_LOGE(TAG, "Node unreachable (rc=%d) — WiFi connected?", rc);
                } else {
                    ESP_LOGI(TAG, "Node: %s", response);
                    if (strstr(response, "\"txid\"")) {
                        ESP_LOGI(TAG, "✅ Sent — pending in mempool, mined within ~30s");
                    }
                }
            }
        } else if (strncasecmp(line, "pin ", 4) == 0) {
            if (quartz_wallet_check_pin(line + 4) == QZ_WALLET_OK) {
                quartz_wallet_reset_pin_attempts();
                quartz_ble_force_unlock();
                ESP_LOGI(TAG, "✅ PIN correct — device unlocked");
            } else {
                ESP_LOGW(TAG, "❌ Wrong PIN (attempt %d/10)", quartz_wallet_pin_attempts() + 1);
                quartz_wallet_record_failed_pin();
            }
        } else if (strncasecmp(line, "setpin ", 7) == 0) {
            quartz_wallet_set_pin(line + 7);
            ESP_LOGI(TAG, "PIN set");
        } else if (strcasecmp(line, "pinstatus") == 0) {
            ESP_LOGI(TAG, "PIN: %s, attempts: %d/10, unlocked: %s",
                    quartz_wallet_has_pin() ? "SET" : "NONE",
                    quartz_wallet_pin_attempts(),
                    quartz_ble_is_unlocked() ? "YES" : "NO");
        } else if (strcasecmp(line, "meshscan") == 0) {
            quartz_wifi_scan_dump();
        } else if (strcasecmp(line, "devkey") == 0) {
            /* v089.26: parity port from classic v089.21 — prints the eFuse
             * mining key + wallet address for keyed-gate registration.
             * Reads the key on demand (no mining-path state touched). */
            uint8_t mk[32];
            if (quartz_efuse_get_key(mk) == QZ_OK) {
                char khex[65];
                for (int i = 0; i < 32; i++) {
                    snprintf(khex + i * 2, 3, "%02x", mk[i]);
                }
                khex[64] = '\0';
                ESP_LOGI(TAG, "Device mining key: %s", khex);
                const char *waddr = quartz_wallet_get_address();
                ESP_LOGI(TAG, "Wallet address: %s", waddr ? waddr : "(none)");
                ESP_LOGI(TAG, "Register both lines to enable keyed verification.");
            } else {
                ESP_LOGW(TAG, "No device mining key loaded.");
            }
        } else if (strcasecmp(line, "update") == 0) {
            ESP_LOGI(TAG, "Manual OTA check requested — fetching manifest now…");
            quartz_ota_force_check();
        } else if (strncasecmp(line, "meshch ", 7) == 0) {
            int ch = atoi(line + 7);
            if (ch >= 0 && ch <= 13) {
                quartz_wifi_save_mesh_channel((int8_t)ch);
                if (ch)
                    ESP_LOGI(TAG, "Mesh channel locked to %d — rebooting…", ch);
                else
                    ESP_LOGI(TAG, "Mesh channel override cleared (auto-scan) — rebooting…");
                vTaskDelay(pdMS_TO_TICKS(500));
                esp_restart();
            } else {
                ESP_LOGW(TAG, "Usage: meshch <1-13>  (meshch 0 = auto-discover)");
            }
        } else if (strcasecmp(line, "ble on") == 0) {
            if (!quartz_wallet_is_backup_confirmed()) {
                ESP_LOGI(TAG, "BLE already on (setup mode) — pair as \"Quartz-Miner\"");
            } else if (quartz_ble_is_active()) {
                quartz_ble_pair_window_start(300);
                ESP_LOGI(TAG, "Pair window extended — 5 more min as \"Quartz-Miner\"");
            } else {
                quartz_wifi_set_coex_power();
                quartz_ble_set_address(quartz_wallet_get_address());
                quartz_ble_init();
                quartz_ble_pair_window_start(300);
                ESP_LOGI(TAG, "Pair window open (5 min) — pair as \"Quartz-Miner\"; 'ble off' closes early");
            }
        } else if (strcasecmp(line, "ble off") == 0) {
            if (quartz_ble_is_active() && quartz_wallet_is_backup_confirmed()) {
                quartz_ble_stop();
                quartz_wifi_set_full_power();
            } else {
                ESP_LOGI(TAG, "BLE setup mode stays on until seed confirmed");
            }
        } else if (strcasecmp(line, "ble") == 0 || strcasecmp(line, "ble status") == 0) {
            ESP_LOGI(TAG, "BLE: %s%s", quartz_ble_is_active() ? "on — pair as \"Quartz-Miner\"" : "off ('ble on' = 5-min pair window)",
                     quartz_ble_is_active() && quartz_wallet_is_backup_confirmed() ? " (window)" : " (setup)");
        } else if (strcasecmp(line, "anchor on") == 0) {
            quartz_mesh_set_anchor(true);
        } else if (strcasecmp(line, "anchor off") == 0) {
            quartz_mesh_set_anchor(false);
        } else if (strcasecmp(line, "anchor") == 0 || strcasecmp(line, "anchor status") == 0) {
            ESP_LOGI(TAG, "Anchor mode: %s", quartz_mesh_anchor_active() ?
                     "ON — own mining paused, serving work + relaying cluster finds" :
                     "off ('anchor on' to serve the cluster)");
        } else if (strcasecmp(line, "portal") == 0) {
            /* v089.21: jump straight into the provisioning portal — no
             * 20-minute BLE-first wait, no wipe needed. Creds preserved. */
            quartz_wifi_request_portal();
            ESP_LOGI(TAG, "Rebooting into the provisioning portal (creds kept)...");
            vTaskDelay(pdMS_TO_TICKS(500));
            esp_restart();
        } else if (strcasecmp(line, "wifi status") == 0) {
            /* v089.21: plain-English WiFi state — no driver-log archaeology */
            char ssid[33] = {0};
            bool have_ssid = quartz_wifi_get_stored_ssid(ssid, sizeof(ssid));
            int lr = quartz_wifi_last_disconnect_reason();
            ESP_LOGI(TAG, "WiFi: %s | stored SSID: %s | node %s:%d",
                     quartz_wifi_is_connected() ? "CONNECTED" :
                     (g_wifi_state == QZ_WIFI_PORTAL_ACTIVE ? "PORTAL ACTIVE" :
                      (g_wifi_state == QZ_WIFI_CONNECTING ? "CONNECTING (retrying)" :
                       g_wifi_state == QZ_WIFI_UNPROVISIONED ? "NOT SET UP" : "IDLE")),
                     have_ssid ? ssid : "(none stored)",
                     quartz_wifi_node_host(), quartz_wifi_node_port());
            if (lr >= 0)
                ESP_LOGW(TAG, "Last disconnect: reason %d — %s", lr,
                         quartz_wifi_reason_str(lr));
            else
                ESP_LOGI(TAG, "No disconnects since boot");
        } else if (strncasecmp(line, "wifi ", 5) == 0 &&
                   strchr(line + 5, ' ') != NULL) {
            /* v089.21: direct set — 'wifi <ssid> <password>'. One command
             * replaces the wipe→portal→retype dance for typo fixes.
             * Password may not contain spaces (rare for WPA2). */
            const char *ssid = line + 5;
            const char *sp = strchr(line + 5, ' ');
            size_t ssid_len = (size_t)(sp - ssid);
            const char *pass = sp + 1;
            size_t pass_len = strlen(pass);
            if (ssid_len == 0 || ssid_len > 32 || pass_len < 8 || pass_len > 63) {
                ESP_LOGE(TAG, "Usage: wifi <ssid> <password>  (ssid 1-32 chars, password 8-63 chars, no spaces in password)");
            } else {
                quartz_wifi_save_creds_serial(ssid, pass);
                ESP_LOGI(TAG, "Saved — rebooting to join \"%.*s\"...",
                         (int)ssid_len, ssid);
                vTaskDelay(pdMS_TO_TICKS(500));
                esp_restart();
            }
        } else if (strcasecmp(line, "wifi") == 0) {
            /* v078: wipe WiFi + node settings, reboot into portal */
            nvs_handle_t h;
            if (nvs_open("qz_wifi", NVS_READWRITE, &h) == ESP_OK) {
                nvs_erase_key(h, "ssid");
                nvs_erase_key(h, "pass");
                nvs_erase_key(h, "node");
                nvs_set_i8(h, "wipeflag", 1);   /* v089.21: wipe = portal NOW, skip BLE-first wait */
                nvs_commit(h);
                nvs_close(h);
            }
            ESP_LOGI(TAG, "WiFi cleared — rebooting into portal (Quartz-XXXX AP)");
            vTaskDelay(pdMS_TO_TICKS(500));
            esp_restart();
        } else if (strncasecmp(line, "node ", 5) == 0) {
            /* v078: set node endpoint without wiping anything */
            const char *spec = line + 5;
            size_t slen = strlen(spec);
            bool ok = (slen >= 7 && slen < 64);
            for (size_t i = 0; ok && i < slen; i++) {
                char cc = spec[i];
                if (!((cc >= 'a' && cc <= 'z') || (cc >= 'A' && cc <= 'Z') ||
                      (cc >= '0' && cc <= '9') ||
                      cc == '.' || cc == ':' || cc == '-' || cc == '/'))
                    ok = false;
            }
            if (ok) {
                nvs_handle_t h;
                if (nvs_open("qz_wifi", NVS_READWRITE, &h) == ESP_OK) {
                    nvs_set_str(h, "node", spec);
                    nvs_commit(h);
                    nvs_close(h);
                    ESP_LOGI(TAG, "Node endpoint set to %s — rebooting…", spec);
                    vTaskDelay(pdMS_TO_TICKS(500));
                    esp_restart();
                }
            } else {
                ESP_LOGW(TAG, "Usage: node <host[:port]>  (e.g. node 192.168.1.142 or node quartzchain.net)");
            }
        } else if (strcasecmp(line, "node") == 0) {
            ESP_LOGI(TAG, "Node endpoint: %s:%d", quartz_wifi_node_host(), quartz_wifi_node_port());
        } else if (strcasecmp(line, "puf") == 0) {
            /* v089.20: P1 parity with classic — serial PUF inspection + credential re-issue */
            ESP_LOGI(TAG, "PUF state: %d — fingerprint: %s",
                     (int)quartz_puf_get_state(), quartz_puf_get_fingerprint());
        } else if (strcasecmp(line, "puf reenroll") == 0) {
            ESP_LOGW(TAG, "PUF RE-ENROLL — re-issuing this chip's credential.");
            if (quartz_puf_force_reenroll() == 0) {
                ESP_LOGW(TAG, "Sketch erased — rebooting to enroll from this boot's SRAM pattern.");
                vTaskDelay(pdMS_TO_TICKS(500));
                esp_restart();
            } else {
                ESP_LOGE(TAG, "PUF re-enroll failed (NVS error).");
            }
        } else if (strncasecmp(line, "relay", 5) == 0) {
            /* v079/v089.12: pay-to-trigger relay — one parser, two
             * transports (serial here, BLE char 0A0D) */
            const char *rarg = line + 5;
            while (*rarg == ' ') rarg++;
            if (!quartz_pay_is_initialized())
                quartz_pay_init(quartz_wallet_get_address());   /* once: re-init disarms */
            char rreply[192];
            quartz_pay_relay_cmd(rarg, rreply, sizeof(rreply));
            ESP_LOGI(TAG, "%s", rreply);
        } else if (line[0] != '\0') {
            ESP_LOGW(TAG, "Unknown command: '%s' — type 'help'", line);
        }
console_next:
        ;
    }
}

/* === Mining Task === */
/* v088: bring WiFi up in the background once the seed is confirmed, or
 * after PROVISION_WIFI_FALLBACK_S if the user never confirms (portal
 * stays reachable for stranded setups). */
#define PROVISION_WIFI_FALLBACK_S 120
#define PROVISION_BLE_WINDOW_S    1200  /* v089.10: confirmed but no WiFi creds — BLE-first this long */
static void deferred_wifi_task(void *arg) {
    /* v089.10: setup = seed confirmed AND WiFi creds present. The portal
     * only fires when provisioning truly stalls — a live phone link resets
     * the idle timer, so BLE provisioning never gets the radio yanked. */
    int timeout_s = quartz_wallet_is_backup_confirmed() ? PROVISION_BLE_WINDOW_S
                                                        : PROVISION_WIFI_FALLBACK_S;
    /* v089.21: explicit 'wifi' wipe = user wants to re-provision NOW —
     * skip the BLE-first wait, portal immediately. */
    nvs_handle_t wh;
    if (nvs_open("qz_wifi", NVS_READWRITE, &wh) == ESP_OK) {
        int8_t wf = 0;
        nvs_get_i8(wh, "wipeflag", &wf);
        if (wf) nvs_erase_key(wh, "wipeflag");
        nvs_commit(wh);
        nvs_close(wh);
        if (wf) {
            ESP_LOGI(TAG, "WiFi was wiped by serial — portal starts NOW (no BLE-first wait)");
            timeout_s = 0;
        }
    }
    for (int i = 0; i < timeout_s; i++) {
        if (quartz_wallet_is_backup_confirmed() && quartz_wifi_has_creds()) break;
        if (quartz_ble_is_connected()) i = -1;   /* phone linked — keep waiting */
        if ((i % 60) == 59 && timeout_s > 0) {
            /* v089.21: make the BLE-first wait VISIBLE — hidden timers
             * look like a broken board (Dec 18 incident). */
            ESP_LOGW(TAG, "⏳ WiFi portal starts in ~%d min (BLE-first) — serial 'portal' jumps there now",
                     (timeout_s - i + 59) / 60);
        }
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
    quartz_wifi_init();
    /* v089.11: bring mesh up once WiFi exists — v085 rule stays: never
     * pre-confirmation (ESP-NOW coex starves BLE discovery). */
    if (quartz_wallet_is_backup_confirmed()) {
        quartz_mesh_init();
        quartz_mesh_update_caps(QZ_CAP_IS_MINING |
                                (quartz_wifi_is_connected() ? QZ_CAP_HAS_WIFI : 0));
    }
    vTaskDelete(NULL);
}

/* phase1-A: submit-result feedback on the display. A 403 allowlist refusal
 * is the "prints accepted, earns nothing" trap — show a persistent NOT
 * REGISTERED line on the mining screen; any landed share clears it.
 * No-op on headless targets. */
static void mining_submit_warn(int rc, const char *reason) {
#ifdef QUARTZ_HAS_DISPLAY
    if (rc == 0) {
        quartz_display_set_warning(NULL);
    } else if (rc == -3 && reason && strstr(reason, "not registered")) {
        quartz_display_set_warning("NOT REGISTERED");
    }
#else
    (void)rc; (void)reason;
#endif
}

/* phase1-B: anchor duties — relay cluster finds (mesh RX dedupes repeats),
 * serve WORK_REQ, report each relay's verdict to the finder via a directed
 * RESULT frame, keep HELLO alive. Runs ~1 Hz from the mining loop while
 * anchor mode is on. */
static void anchor_service(uint32_t now) {
    static uint32_t last_run = 0;
    if (now - last_run < 1) return;
    last_run = now;

    if (quartz_wifi_is_connected()) {
        uint8_t m_header[80];
        uint64_t m_nonce;
        uint8_t finder[6];
        if (quartz_mesh_get_found(m_header, &m_nonce, finder) == 0) {
            ESP_LOGI(TAG, "⚓ Relaying cluster find (nonce %llu) from %02x:%02x:%02x:%02x:%02x:%02x",
                     (unsigned long long)m_nonce,
                     finder[0], finder[1], finder[2], finder[3], finder[4], finder[5]);
            char reason[128];
            uint32_t landed_height = 0;
            int rc = quartz_mining_submit("mesh", m_nonce, m_header,
                                          reason, sizeof(reason), &landed_height);
            uint8_t outcome;
            if (rc == 0) {
                ESP_LOGI(TAG, "✅ Cluster find relayed — landed at height %u", landed_height);
                outcome = QZ_RESULT_LANDED;
                mining_submit_warn(rc, reason);
            } else if (rc == -3) {
                /* Node refused (allowlist/fork race/coordinator rule) —
                 * the finder learns via RESULT; relays are never stashed */
                ESP_LOGW(TAG, "Cluster find refused: %s", reason);
                outcome = QZ_RESULT_REFUSED;
                mining_submit_warn(rc, reason);
            } else {
                ESP_LOGW(TAG, "Cluster find relay failed (%d)", rc);
                outcome = QZ_RESULT_FAILED;
            }
            quartz_mesh_send_result(finder, m_header, m_nonce, outcome, landed_height);
        }

        /* v076: serve pending work request — fetch a template paying the
         * REQUESTER's address, send it directed (existing path) */
        char req_addr[40];
        uint8_t req_mac[6];
        if (quartz_mesh_get_work_req(req_addr, req_mac) == 0) {
            qz_block_template_t rt;
            if (quartz_mining_get_work_for(req_addr, &rt) == 0) {
                quartz_mesh_send_work_to(req_mac, &rt);
                ESP_LOGI(TAG, "📡 Served work req (block %d) → %s",
                         rt.height, req_addr);
            }
        }

        /* v079/v080: pay-to-trigger watch keeps running while anchored.
         * Poll only if already initialized — quartz_pay_init again would
         * disarm the watch ("once: re-init disarms"). */
        static uint32_t last_pay_poll = 0;
        if (now - last_pay_poll >= 5) {
            last_pay_poll = now;
 #ifndef QUARTZ_QEMU_BENCH
            if (quartz_pay_is_initialized()) quartz_pay_poll();
 #endif
        }
    }

    /* Mesh maintenance — HELLO keepalive (IS_ANCHOR caps) + peer prune */
    quartz_mesh_step(xTaskGetTickCount() / pdMS_TO_TICKS(1000));
}

/* phase1-C: the anchor's verdict on a find we broadcast (directed RESULT
 * frame) — serial detail on every target, mining-screen status line
 * (~60 s) where a display exists. */
static void mesh_result_report(uint8_t outcome, uint32_t height, uint64_t nonce) {
    switch (outcome) {
    case QZ_RESULT_LANDED:
        ESP_LOGI(TAG, "✅ Cluster find landed at height %u (nonce %llu)", height,
                 (unsigned long long)nonce);
#ifdef QUARTZ_HAS_DISPLAY
        {
            char rmsg[24];
            snprintf(rmsg, sizeof(rmsg), "LANDED #%u", height);
            quartz_display_set_result(rmsg, true);
        }
#endif
        break;
    case QZ_RESULT_REFUSED:
        ESP_LOGW(TAG, "❌ Cluster find refused by the node (nonce %llu)",
                 (unsigned long long)nonce);
#ifdef QUARTZ_HAS_DISPLAY
        quartz_display_set_result("FIND REFUSED", false);
#endif
        break;
    case QZ_RESULT_FAILED:
        ESP_LOGW(TAG, "⚠️ Anchor relay failed — find never reached the node (nonce %llu)",
                 (unsigned long long)nonce);
#ifdef QUARTZ_HAS_DISPLAY
        quartz_display_set_result("RELAY FAILED", false);
#endif
        break;
    default:
        ESP_LOGW(TAG, "Cluster RESULT outcome %u (nonce %llu, height %u)",
                 outcome, (unsigned long long)nonce, height);
        break;
    }
}

static void mining_task(void *pvParameters) {
    ESP_LOGI(TAG, "========================================");
    ESP_LOGI(TAG, "  Quartz (QZ) — ESP32 Cryptocurrency Miner");
    ESP_LOGI(TAG, "  Firmware: %s", FW_VERSION_STRING);
    ESP_LOGI(TAG, "  Protocol: %d", QUARTZ_VERSION);
    ESP_LOGI(TAG, "  Target: ESP32-C3 (generic)");
    ESP_LOGI(TAG, "  Node: %s:%d", quartz_wifi_node_host(), quartz_wifi_node_port());
    ESP_LOGI(TAG, "========================================");

    /* v089: unconfirmed boards run with WiFi deferred (v088) — bring BLE
     * up BEFORE the entropy gate so the RNG sees a live radio. Without
     * this, the gate failed at boot and this whole task (seed display,
     * BLE advertising, the 10s banner, serial/BOOT confirm) silently
     * self-deleted: the board looked booted but nothing ever advertised. */
    if (!quartz_wallet_is_backup_confirmed() && !quartz_ble_is_active()) {
        quartz_ble_init();
        ESP_LOGI(TAG, "BLE up early (provisioning) — radio active for RNG + pairing");
    }

    /* v089.13 (GH #2): on a flash-erased C3 the gate's verdict rests
     * entirely on BLE (WiFi is deferred while provisioning), and a lost
     * BLE bring-up race used to brick the board right here — mining_task
     * self-deleted before provisioning. Give the stack a bounded window
     * with real retries, then fall back to the WiFi portal: the same
     * order the working S3 v073 tree uses (portal before RNG). A radio
     * is now structurally guaranteed before the entropy gate runs. */
    if (!quartz_ble_is_active()) {
        int ble_wait_ms = 0;
        while (!quartz_ble_is_active() && ble_wait_ms < 12000) {
            quartz_ble_init();   /* idempotent — retries the whole stack */
            if (quartz_ble_is_active()) break;
            vTaskDelay(pdMS_TO_TICKS(2000));
            ble_wait_ms += 2000;
        }
    }
    if (!quartz_ble_is_active()) {
        ESP_LOGE(TAG, "BLE down after retries — bringing up WiFi portal instead (radio for RNG)");
        quartz_wifi_init();             /* portal AP: wifi_on=true for the entropy gate */
        quartz_wifi_set_coex_power();   /* v089.5: applies once WiFi is initialized */
    }

    /* Initialize entropy subsystem */
    ESP_LOGI(TAG, "Waiting for hardware RNG...");
    qz_err_t err = quartz_entropy_wait_for_ready();
    if (err != QZ_OK) {
        ESP_LOGE(TAG, "RNG not ready — cannot mine safely");
        vTaskDelete(NULL);
        return;
    }
    ESP_LOGI(TAG, "Hardware RNG ready (%.2f bits/byte entropy)",
             quartz_entropy_last_estimate());

    /* Initialize supply chain (birth certificate) */
    qz_birth_certificate_t cert;
    err = quartz_supply_chain_init(&cert);
    if (err != QZ_OK) {
        ESP_LOGE(TAG, "Supply chain init failed (code %d)", err);
        ESP_LOGE(TAG, "Device may be tampered — refusing to mine");
        vTaskDelete(NULL);
        return;
    }

    /* Show device identity */
    char short_hash[9];
    quartz_cert_short_hash(&cert, short_hash);
    ESP_LOGI(TAG, "Device: %02x:%02x:%02x:%02x:%02x:%02x  Key: %s",
             cert.chip_id[0], cert.chip_id[1], cert.chip_id[2],
             cert.chip_id[3], cert.chip_id[4], cert.chip_id[5],
             short_hash);

    /* Initialize wallet */
    quartz_wallet_err_t werr = quartz_wallet_load();
    bool seed_needs_display = false;

    if (werr == QZ_WALLET_ERR_NOT_FOUND) {
        ESP_LOGI(TAG, "========================================");
        ESP_LOGI(TAG, "  Creating new Quartz wallet...");
        ESP_LOGI(TAG, "========================================");

        werr = quartz_wallet_generate(false);  /* mainnet */
        if (werr != QZ_WALLET_OK) {
            ESP_LOGE(TAG, "Wallet generation failed (code %d)", werr);
            vTaskDelete(NULL);
            return;
        }
        seed_needs_display = true;
    } else if (werr == QZ_WALLET_OK) {
        /* Wallet exists — check if seed was ever confirmed */
        if (!quartz_wallet_is_backup_confirmed()) {
            ESP_LOGW(TAG, "⚠️ Wallet exists but seed phrase was NEVER confirmed!");
            ESP_LOGW(TAG, "⚠️ Re-displaying seed for backup...");
            seed_needs_display = true;
        } else {
            ESP_LOGI(TAG, "Wallet loaded: %s", quartz_wallet_get_address());
        }
    } else {
        ESP_LOGE(TAG, "Wallet load failed (code %d)", werr);
        quartz_display_error("Wallet load failed");
    }

    if (seed_needs_display) {
        /* Gate seed display behind PIN if set */
        if (quartz_wallet_has_pin() && !quartz_ble_is_unlocked()) {
            ESP_LOGI(TAG, "PIN set — seed locked. Enter via serial 'pin <digits>' or BLE app");
#ifdef QUARTZ_HAS_DISPLAY
            quartz_display_clear(QZ_COLOR_BLACK);
            quartz_display_draw_text(40, 100, "PIN Required", QZ_COLOR_YELLOW, QZ_COLOR_BLACK);
            quartz_display_draw_text(20, 130, "Enter via app or serial", QZ_COLOR_GRAY, QZ_COLOR_BLACK);
#endif
            while (!quartz_ble_is_unlocked()) {
                vTaskDelay(pdMS_TO_TICKS(200));
            }
        }

        char words[12][12];
        werr = quartz_wallet_get_seed_phrase_for_backup(words, 12);
        if (werr == QZ_WALLET_OK) {
            /* Build seed QR payload: compact BIP-39 format (space-separated words)
             * No JSON wrapper — keeps payload under 100 chars so it fits even
             * at QR_ECC_HIGH (v10 max=119). Address is derivable from seed. */
            char qr_payload[200];
            int qlen = snprintf(qr_payload, sizeof(qr_payload), "quartz-seed:");
            for (int i = 0; i < 12; i++) {
                qlen += snprintf(qr_payload + qlen, sizeof(qr_payload) - qlen,
                    "%s%s", words[i], (i < 11) ? " " : "");
            }

            /* === SECURE CHANNELS ONLY === */
            /* NO captive portal — seed never goes over WiFi */
            /* NO unbonded BLE — seed char only readable after pairing */

            /* === SEED BACKUP — Serial is the primary channel === */
            /* On first boot, seed words are shown on serial output until confirmed.
             * Display shows a simple prompt. QR/BLE remain available but secondary. */

            /* Channel 1: Serial output (PRIMARY) — plain text words */
            ESP_LOGI(TAG, "");
            ESP_LOGI(TAG, "╔════════════════════════════════════════════╗");
            ESP_LOGI(TAG, "║   🔮 QUARTZ WALLET — SEED PHRASE           ║");
            ESP_LOGI(TAG, "║   WRITE DOWN THESE 12 WORDS                ║");
            ESP_LOGI(TAG, "╚════════════════════════════════════════════╝");
            ESP_LOGI(TAG, "");
            ESP_LOGI(TAG, "Address: %s", quartz_wallet_get_address());
            ESP_LOGI(TAG, "");
            ESP_LOGI(TAG, "  ┌─────────┬─────────────┐");
            ESP_LOGI(TAG, "  │  Word   │   Value     │");
            ESP_LOGI(TAG, "  ├─────────┼─────────────┤");
            for (int i = 0; i < 12; i++) {
                ESP_LOGI(TAG, "  │  %2d     │  %-10s │", i + 1, words[i]);
            }
            ESP_LOGI(TAG, "  └─────────┴─────────────┘");
            ESP_LOGI(TAG, "");
            ESP_LOGI(TAG, "⚠️  Anyone with these words controls your wallet.");
            ESP_LOGI(TAG, "⚠️  Write them down on paper. Do not screenshot.");
            ESP_LOGI(TAG, "");
            ESP_LOGI(TAG, "Type 'confirm' + Enter after writing down your seed.");
            ESP_LOGI(TAG, "This message will repeat on every boot until confirmed.");
            ESP_LOGI(TAG, "");

            /* Also output as QR on serial for those who want it */
            ESP_LOGI(TAG, "── QR code (optional) ──");
            quartz_qr_serial(qr_payload, QR_ECC_HIGH);
            ESP_LOGI(TAG, "");

            /* Channel 2: Display — simple prompt, check serial for words (WIP: QR display) */
#ifdef QUARTZ_HAS_DISPLAY
            quartz_display_clear(QZ_COLOR_BLACK);
            quartz_display_draw_text(40, 60, "🔮 QUARTZ WALLET", QZ_COLOR_PURPLE, QZ_COLOR_BLACK);
            quartz_display_draw_text(20, 100, "Seed phrase on serial!", QZ_COLOR_YELLOW, QZ_COLOR_BLACK);
            quartz_display_draw_text(10, 130, "Open serial monitor", 0xAAAAAA, QZ_COLOR_BLACK);
            quartz_display_draw_text(20, 150, "to see your 12 words", 0xAAAAAA, QZ_COLOR_BLACK);
            quartz_display_draw_text(10, 190, "Type 'confirm' + Enter", 0x00FF00, QZ_COLOR_BLACK);
            quartz_display_draw_text(30, 210, "after writing down", 0x00FF00, QZ_COLOR_BLACK);
#endif

            /* Channel 3: BLE (bonded only — app must pair first) */
            /* Seed characteristic returns empty unless bonded */
            quartz_ble_set_seed_phrase((const char (*)[12])words);

            ESP_LOGI(TAG, "Waiting for confirmation...");
            ESP_LOGI(TAG, "  - HOLD BOOT BUTTON 3s (no PC needed)");
            ESP_LOGI(TAG, "  - Quartz app (BLE): pair device, then confirm in app");
            ESP_LOGI(TAG, "  - Serial: type 'confirm' + Enter");

            /* Serial confirmation input state */
            char serial_buf[32] = {0};
            int serial_pos = 0;
            bool serial_confirmed = false;

            /* BOOT button (GPIO9, active-low) — hold 3s to confirm.
             * For setups where the host serial tx path is unavailable. */
            gpio_config_t boot_btn = {
                .pin_bit_mask = 1ULL << 9,
                .mode = GPIO_MODE_INPUT,
                .pull_up_en = GPIO_PULLUP_ENABLE,
            };
            gpio_config(&boot_btn);
            int boot_hold_ms = 0;
            int confirm_wait_ms = 0;   /* v078: repeating banner timer */

            /* v084: BLE must advertise BEFORE the wait — fresh devices pair
             * via app during provisioning (same coex sequence as 'ble on').
             * Without this, the "pair via app" prompt below is a lie: the
             * app can never find a device that isn't advertising. */
            if (!quartz_ble_is_active()) {
                quartz_wifi_set_coex_power();
                quartz_ble_init();
            }
            /* v089: refresh address even when BLE came up at boot (early init) */
            quartz_ble_set_address(quartz_wallet_get_address());
            ESP_LOGI(TAG, "BLE ready (provisioning) — pair as \"Quartz-Miner\"");

            /* Wait for confirmation from ANY source — NO TIMEOUT */
            while (!quartz_ble_is_seed_confirmed() &&
                   !serial_confirmed) {
                /* Check serial input via non-blocking read */
                char ch;
                int n = read(STDIN_FILENO, &ch, 1);
                if (n == 1) {
                    if (ch == '\n' || ch == '\r') {
                        serial_buf[serial_pos] = '\0';
                        /* Serial commands */
                        if (strcasecmp(serial_buf, "confirm") == 0) {
                            serial_confirmed = true;
                            ESP_LOGI(TAG, "✅ Seed confirmed via serial input");
                        } else if (strncasecmp(serial_buf, "pin ", 4) == 0) {
                            /* Unlock with PIN */
                            const char *pin = serial_buf + 4;
                            if (quartz_wallet_check_pin(pin) == QZ_WALLET_OK) {
                                quartz_wallet_reset_pin_attempts();
                                ESP_LOGI(TAG, "✅ PIN correct — device unlocked");
                            } else {
                                ESP_LOGW(TAG, "❌ Wrong PIN (attempt %d/10)",
                                         quartz_wallet_pin_attempts() + 1);
                                quartz_wallet_record_failed_pin();
                            }
                        } else if (strncasecmp(serial_buf, "setpin ", 7) == 0) {
                            /* Set PIN */
                            const char *pin = serial_buf + 7;
                            quartz_wallet_set_pin(pin);
                        } else if (strcasecmp(serial_buf, "pinstatus") == 0) {
                            ESP_LOGI(TAG, "PIN: %s, attempts: %d/10, unlocked: %s",
                                     quartz_wallet_has_pin() ? "SET" : "NONE",
                                     quartz_wallet_pin_attempts(),
                                     quartz_ble_is_unlocked() ? "YES" : "NO");
                        } else if (strncasecmp(serial_buf, "recover ", 9) == 0) {
                            /* Recovery: 'recover word1 word2 ... word12' */
                            ESP_LOGI(TAG, "Recovery mode — parsing seed phrase...");
                            /* TODO: parse 12 words, derive address, query node */
                            ESP_LOGI(TAG, "Recovery not yet fully implemented — use app");
                        } else if (strcasecmp(serial_buf, "wifi") == 0) {
                            /* Wipe WiFi credentials and reboot into provisioning portal */
                            nvs_handle_t h;
                            if (nvs_open("qz_wifi", NVS_READWRITE, &h) == ESP_OK) {
                                nvs_erase_key(h, "ssid");
                                nvs_erase_key(h, "pass");
                                nvs_erase_key(h, "node");
                                nvs_set_i8(h, "wipeflag", 1);   /* v089.21: wipe = portal NOW, skip BLE-first wait */
                                nvs_commit(h);
                                nvs_close(h);
                            }
                            ESP_LOGI(TAG, "WiFi cleared — rebooting into portal (Quartz-XXXX AP)");
                            vTaskDelay(pdMS_TO_TICKS(500));
                            esp_restart();
                        } else if (strcasecmp(serial_buf, "help") == 0) {
                            ESP_LOGI(TAG, "Commands: confirm | pin <digits> | setpin <digits> | pinstatus | recover <12 words> | wifi | portal | wifi status | wifi <ssid> <pass> | help");
                        }
                        serial_pos = 0;
                        serial_buf[0] = '\0';
                    } else if (ch == 0x08 || ch == 0x7f) {
                        /* v089.14: echo + backspace — typing confirm blind
                         * made the serial path unusable for discovery */
                        if (serial_pos > 0) {
                            serial_pos--;
                            serial_buf[serial_pos] = '\0';
                            fputs("\b \b", stdout);
                            fflush(stdout);
                        }
                    } else if (serial_pos < (int)sizeof(serial_buf) - 1 &&
                               ch >= 0x20 && ch < 0x7f) {
                        serial_buf[serial_pos++] = ch;
                        putchar(ch);
                        fflush(stdout);
                    }
                }

                /* BOOT button hold-to-confirm */
                if (gpio_get_level(9) == 0) {
                    boot_hold_ms += 50;
                    if (boot_hold_ms == 1000) {
                        ESP_LOGI(TAG, "BOOT held 1s... keep holding to confirm (3s)");
                    }
                    if (boot_hold_ms >= 3000) {
                        serial_confirmed = true;
                        ESP_LOGI(TAG, "✅ Seed confirmed via BOOT button");
                    }
                } else {
                    boot_hold_ms = 0;
                }

                /* v078: unmissable repeating banner while unconfirmed.
                 * v089.5: honest BLE state — "NOT advertising" used to hide
                 * both a dead stack and an active phone link. */
                confirm_wait_ms += 50;
                if (confirm_wait_ms >= 10000) {
                    confirm_wait_ms = 0;
                    ESP_LOGW(TAG, "⏳ WALLET NOT CONFIRMED — MINING WILL NOT START [BLE: %s]",
                             quartz_ble_is_connected() ? "CONNECTED — finish backup in the app" :
                             quartz_ble_is_advertising() ? "advertising — pair in the app" :
                             quartz_ble_is_active() ? "up, not advertising (kicking)" :
                                                      "down — auto-retrying");
                    ESP_LOGW(TAG, "   → Quartz app: pair as \"Quartz-Miner\" and confirm on your phone");
                    ESP_LOGW(TAG, "   → serial fallback: 'confirm' + Enter (or hold BOOT/PRG 3s)");
                    quartz_ble_kick_adv();
                }

                vTaskDelay(pdMS_TO_TICKS(50));
            }

            /* Confirm in NVS so we never show seed again */
            quartz_wallet_confirm_backup();

            if (quartz_ble_is_seed_confirmed()) {
                ESP_LOGI(TAG, "✅ Seed confirmed via BLE app");
            } else if (serial_confirmed) {
                ESP_LOGI(TAG, "✅ Seed confirmed via serial");
            }

            /* Wipe seed phrase from RAM */
            quartz_wallet_wipe_seed_phrase(words);
#ifdef QUARTZ_HAS_DISPLAY
            quartz_display_clear(QZ_COLOR_BLACK);
#endif
        }
    }

    /* v085: seed confirmed — bring up the deferred ESP-NOW mesh */
    quartz_mesh_init();
    quartz_mesh_update_caps(QZ_CAP_IS_MINING |
                            (quartz_wifi_is_connected() ? QZ_CAP_HAS_WIFI : 0));

    /* Initialize PUF (hardware binding) — NO FALLBACK.
     * If PUF fails, device refuses to mine. Period. */
    int puf_rc = quartz_puf_init();
    if (puf_rc != 0) {
        ESP_LOGE(TAG, "PUF initialization FAILED — refusing to mine.");
        ESP_LOGE(TAG, "Device halting. Power-cycle to retry (unplug, wait 5s, replug).");
        /* Display error on screen if available */
        quartz_display_clear(0x0843);
        quartz_display_fill_rect(0, 0, 320, 22, 0xF800);  /* red header */
        quartz_display_draw_text(8, 3, "PUF FAILED - HALTED", 0xFFFF, 0xF800);
        quartz_display_draw_text(8, 40, "Hardware binding required.", 0xFFFF, 0x0843);
        quartz_display_draw_text(8, 60, "No fallback key.", 0xF800, 0x0843);
        quartz_display_draw_text(8, 90, "Power-cycle to retry:", 0x8888, 0x0843);
        quartz_display_draw_text(8, 110, "1. Unplug USB", 0xFFFF, 0x0843);
        quartz_display_draw_text(8, 130, "2. Wait 5 seconds", 0xFFFF, 0x0843);
        quartz_display_draw_text(8, 150, "3. Replug", 0xFFFF, 0x0843);
        /* Infinite loop — device is bricked until power-cycle */
        while (1) {
            vTaskDelay(pdMS_TO_TICKS(1000));
        }
    }
    ESP_LOGI(TAG, "PUF fingerprint: %s", quartz_puf_get_fingerprint());

    /* Initialize pool (solo mode by default) */
    quartz_pool_init();
    ESP_LOGI(TAG, "Mining mode: SOLO");

    /* Initialize autonomous agent */
    quartz_agent_init(quartz_wallet_get_address());
    ESP_LOGI(TAG, "Device agent ready — autonomous rules active");

    /* Allocate scratchpad — try PSRAM first, fall back to internal RAM */
    ESP_LOGI(TAG, "Allocating scratchpad...");
    uint8_t *scratchpad = heap_caps_malloc(QUARTZ_SCRATCHPAD_SIZE, MALLOC_CAP_SPIRAM);
    int scratchpad_size = QUARTZ_SCRATCHPAD_SIZE;
    if (!scratchpad) {
        ESP_LOGW(TAG, "No PSRAM — using 32KB internal RAM scratchpad");
        scratchpad = heap_caps_malloc(QUARTZ_SCRATCHPAD_SIZE_LITE, MALLOC_CAP_8BIT);
        scratchpad_size = QUARTZ_SCRATCHPAD_SIZE_LITE;
    }
    if (!scratchpad) {
        ESP_LOGE(TAG, "Failed to allocate scratchpad — out of memory");
        vTaskDelete(NULL);
        return;
    }
    g_scratchpad_size = scratchpad_size;
    ESP_LOGI(TAG, "Scratchpad allocated (%d KB)", scratchpad_size / 1024);

    /* BLE only while seed provisioning might still be needed.
     * Once backup is confirmed, keep the shared C3 radio 100% WiFi:
     * BLE+WiFi coex duty-cycling is what triggers router evictions
     * (reason 34) and the 201/202/205 reconnect churn. */
    /* v089.10: setup isn't done until the miner can reach the node — a
     * confirmed board with no WiFi creds keeps BLE available so the app
     * can finish provisioning any time, power-cycles included. */
    bool setup_done = quartz_wallet_is_backup_confirmed() && quartz_wifi_has_creds();
    bool ble_on = !setup_done;
    if (ble_on && quartz_ble_is_active()) {
        /* v084: BLE already running from the provisioning wait — keep it up */
        ESP_LOGI(TAG, "BLE ready (from provisioning wait) — pair as \"Quartz-Miner\"");
    } else if (ble_on) {
        quartz_ble_set_address(quartz_wallet_get_address());
        quartz_ble_init();
        if (quartz_wifi_has_creds()) {
            ESP_LOGI(TAG, "BLE ready — pair as \"Quartz-Miner\"");
        } else {
            /* v089.10: seed confirmed but unprovisioned — rolling pair
             * window (extends while the phone stays linked) so WiFi setup
             * can be finished any time; the portal takes over after it. */
            quartz_ble_pair_window_start(PROVISION_BLE_WINDOW_S);
            ESP_LOGI(TAG, "BLE ready (no WiFi creds) — %d s rolling pair window; finish WiFi setup from the app any time", PROVISION_BLE_WINDOW_S);
        }
    } else {
        /* Confirmed: give the radio back to WiFi full-power mining — but
         * v089.7: if the phone is still connected (just confirmed in-app),
         * keep BLE up as a 5-min pair window so live stats keep flowing;
         * tearing the stack down under a live link half-killed GATTS
         * (stale reads + BTC error spam). */
        if (quartz_ble_is_active() && quartz_ble_is_connected()) {
            quartz_ble_pair_window_start(300);
            ESP_LOGI(TAG, "Phone connected post-confirm — BLE serves stats 5 min, then radio goes to WiFi ('ble on' reopens)");
        } else {
            if (quartz_ble_is_active()) {
                quartz_ble_stop();
            }
            ESP_LOGI(TAG, "BLE off (seed confirmed) — radio dedicated to WiFi ('ble on' = 5-min pair window)");
            quartz_wifi_set_full_power();
        }
    }

    /* If PIN is set, show PIN entry screen before mining starts */
    if (quartz_wallet_has_pin()) {
        ESP_LOGI(TAG, "PIN set — device locked until PIN entered");
        ESP_LOGI(TAG, "Enter PIN via serial: 'pin <digits>' or BLE app");
#ifdef QUARTZ_HAS_DISPLAY
        quartz_display_set_screen(QZ_SCREEN_PIN_ENTRY);
        s_pin_len = 0;
        s_pin_digit = 0;
        s_pin_display[0] = '\0';
        quartz_display_pin_entry_m5stack(0, 0, 10);
#endif
        /* Mining starts, but seed/signing stay locked */
        /* User can enter PIN anytime via buttons, serial, or BLE */
    }

    /* Mining loop */
    s_mining = true;
    s_start_time = esp_timer_get_time() / 1000000;
    s_hash_count = 0;

    ESP_LOGI(TAG, "Mining started!");

    /* Draw initial mining screen immediately */
#ifdef QUARTZ_HAS_DISPLAY
    quartz_display_mining_stats(0, 0, 0, 0, quartz_wallet_get_address());
#endif

    uint8_t header[80] = {0};
    uint64_t nonce = 0;
    uint8_t hash[32];

    /* Try to fetch work from node */
    qz_block_template_t tmpl;
    bool have_work = false;
    uint32_t last_work_fetch = 0;

    /* v071: offline block stash — found block awaiting submission.
     * Kept in RAM, retried every 5s once online, dropped if the chain
     * advances past its height (orphaned). No more thrown-away blocks. */
    static struct {
        bool     valid;
        char     job_id[32];
        uint64_t nonce;
        uint8_t  header[80];
        uint32_t height;
        uint32_t last_try;
    } pend = {0};

    while (s_mining) {
        /* Fetch new work every 30 seconds or on first iteration */
        uint32_t now = esp_timer_get_time() / 1000000;
        /* phase1-B: anchor mode — the board stops mining itself and works
         * for the cluster instead: relay heard finds, serve WORK_REQ,
         * announce IS_ANCHOR. Serial console stays live ('anchor off'
         * resumes mining). */
        if (quartz_mesh_anchor_active()) {
            anchor_service(now);
#ifdef QUARTZ_HAS_DISPLAY
            poll_buttons();
            /* If on payment screen, keep the QR up (same as mining path) */
            if (quartz_display_get_screen() == QZ_SCREEN_PAYMENT) {
                vTaskDelay(pdMS_TO_TICKS(50));
                continue;
            }
#endif
            vTaskDelay(pdMS_TO_TICKS(100));
            continue;
        }
        if (quartz_wifi_is_connected() && (!have_work || (now - last_work_fetch) > 30)) {
            int rc = quartz_mining_get_work(&tmpl);
            if (rc == 0) {
                memcpy(header, tmpl.header, 80);
                nonce = 0;
                have_work = true;
                last_work_fetch = now;
                ESP_LOGI(TAG, "📡 Got work: block %d, target %d",
                         tmpl.height, tmpl.target_bits);
                quartz_mesh_update_height(tmpl.height);   /* v078 */
                /* v076: no verbatim sharing — peers request work paying
                 * their own address instead (per-board payouts) */
            } else {
                /* Fallback to local mining if node unreachable */
                if (!have_work) {
                    ESP_LOGW(TAG, "Node unreachable, mining locally");
                }
            }
        }

        /* v076: mesh work with per-board payouts. When idle (headless, or
         * node unreachable), broadcast a WORK_REQ carrying OUR wallet
         * address; a connected peer fetches a template paying US and sends
         * it directed. Drop + re-request stale work so finds aren't
         * orphaned on an old template. */
        if (quartz_mesh_is_active()) {
            if (have_work && (now - last_work_fetch) > 45) {
                have_work = false;  /* stale — ask for fresh */
            }
            if (!have_work) {
                static uint32_t last_req = 0;
                if ((uint32_t)(now - last_req) >= 10) {
                    last_req = now;
                    quartz_mesh_request_work(quartz_wallet_get_address());
                }
            }
            if (!have_work && quartz_mesh_get_work(&tmpl) == 0) {
                memcpy(header, tmpl.header, 80);
                nonce = 0;
                have_work = true;
                last_work_fetch = now;
                ESP_LOGI(TAG, "📡 Got work via mesh (pays us): block %d, target %d",
                         tmpl.height, tmpl.target_bits);
            }
        }

        /* v071: retry stashed block once the link is back */
        if (pend.valid) {
            if (have_work && tmpl.height > pend.height) {
                ESP_LOGW(TAG, "Stashed block #%u orphaned (chain at %u) - dropped",
                         pend.height, tmpl.height);
                pend.valid = false;
            } else if (quartz_wifi_is_connected() && (now - pend.last_try) >= 5) {
                pend.last_try = now;
                char reason[128];
                int rc = quartz_mining_submit(pend.job_id, pend.nonce, pend.header,
                                              reason, sizeof(reason), NULL);
                if (rc == 0) {
                    ESP_LOGI(TAG, "Stashed block #%u ACCEPTED after retry (+42 QZ)", pend.height);
                    pend.valid = false;
                    mining_submit_warn(rc, reason);
                } else if (rc == -3) {
                    /* Node refused the stashed share (allowlist/fork race/
                     * coordinator rule) — definitive: stop retrying (phase1-A) */
                    ESP_LOGW(TAG, "Stashed block #%u refused: %s — dropped", pend.height, reason);
                    pend.valid = false;
                } else {
                    ESP_LOGW(TAG, "Stash retry failed (%d), trying again in 5s", rc);
                }
            }
        }

        crystal_hash_v2(header, nonce, hash, scratchpad, true);

        s_hash_count++;

        /* Check difficulty target (simple: top N bits zero) */
        if (have_work) {
            /* Check if hash meets target */
            uint32_t target = tmpl.target_bits;
            if (target > 0 && target <= 32) {
                uint32_t *hash_words = (uint32_t *)hash;
                /* Check if top 'target' bits are zero */
                bool meets = true;
                int bits_checked = 0;
                for (int w = 0; w < 8 && bits_checked < (int)target; w++) {
                    uint32_t word = __builtin_bswap32(hash_words[w]);
                    int bits_in_word = target - bits_checked;
                    if (bits_in_word > 32) bits_in_word = 32;
                    uint32_t mask = 0xFFFFFFFF << (32 - bits_in_word);
                    if (word & mask) { meets = false; break; }
                    bits_checked += bits_in_word;
                }
                if (meets) {
                    ESP_LOGI(TAG, "BLOCK FOUND! Nonce %llu", nonce);
                    s_blocks_found++;

                    /* Generate PUF attestation for this block — v089.15:
                     * only when a real PUF key exists (dev-mode warm boots
                     * have none; no fake fingerprints) */
                    if (quartz_puf_get_state() == QZ_PUF_ENROLLED) {
                        uint8_t puf_resp[32];
                        quartz_puf_mining_response(header, nonce, puf_resp);
                        ESP_LOGI(TAG, "PUF attestation: %02x%02x%02x%02x...",
                                 puf_resp[0], puf_resp[1], puf_resp[2], puf_resp[3]);
                    } else {
                        ESP_LOGI(TAG, "PUF attestation skipped (dev mode — no hardware key)");
                    }

                    /* Share block find with mesh peers */
                    quartz_mesh_share_found(header, nonce);

                    /* Submit to node (v071 + phase1-A: stash for retry on
                     * transport failure only — a node refusal is definitive,
                     * never stash it) */
                    if (quartz_wifi_is_connected()) {
                        char reason[128];
                        int rc = quartz_mining_submit(tmpl.job_id, nonce, header,
                                                      reason, sizeof(reason), NULL);
                        if (rc == 0) {
                            ESP_LOGI(TAG, "Block submitted and accepted!");
                            mining_submit_warn(rc, reason);
                        } else if (rc == -3) {
                            /* Node refused (allowlist, keyed gates, fork race,
                             * coordinator rule) — log the reason, no stash */
                            ESP_LOGW(TAG, "Node refused block #%u: %s", tmpl.height, reason);
                            mining_submit_warn(rc, reason);
                        } else {
                            ESP_LOGW(TAG, "Submit failed (%d) - stashing block #%u", rc, tmpl.height);
                            pend.valid = true;
                            strlcpy(pend.job_id, tmpl.job_id, sizeof(pend.job_id));
                            pend.nonce = nonce;
                            memcpy(pend.header, header, 80);
                            pend.height = tmpl.height;
                            pend.last_try = now;
                        }
                    } else {
                        ESP_LOGW(TAG, "OFFLINE - stashing block #%u (+42 QZ) until link returns",
                                 tmpl.height);
                        pend.valid = true;
                        strlcpy(pend.job_id, tmpl.job_id, sizeof(pend.job_id));
                        pend.nonce = nonce;
                        memcpy(pend.header, header, 80);
                        pend.height = tmpl.height;
                        pend.last_try = now;
                    }

                    /* Fetch new work immediately */
                    have_work = false;
                }
            }
        }

        /* Update display (only on mining screen) */
        if (s_hash_count % 56 == 0) {
            uint32_t uptime = (esp_timer_get_time() / 1000000) - s_start_time;
            uint32_t hps = (uptime > 0) ? (s_hash_count / uptime) : 0;
            g_last_hps = hps;
            {   /* v079: pay-to-trigger watch (idle unless a request is active) */
                static bool s_pay_inited = false;
                static uint32_t s_last_pay_poll_s = 0;
                if (!s_pay_inited) { quartz_pay_init(quartz_wallet_get_address()); s_pay_inited = true; }
                uint32_t pay_now_s = xTaskGetTickCount() / pdMS_TO_TICKS(1000);
                if (pay_now_s - s_last_pay_poll_s >= 5) {
                    s_last_pay_poll_s = pay_now_s;
                    quartz_pay_poll();
                }
            }
            ESP_LOGI(TAG, "Mining... %lu H/s, %lu total, nonce %llu [%s]",
                     hps, s_hash_count, nonce, FW_VERSION_STRING);

#ifdef QUARTZ_HAS_DISPLAY
            if (quartz_display_get_screen() == QZ_SCREEN_MINING) {
                quartz_display_mining_stats(
                    s_hash_count,
                    hps,
                    s_blocks_found,
                    uptime,
                    quartz_wallet_get_address()
                );
            }
#endif

            /* Update BLE stats for phone app */
            if (ble_on) {
                quartz_ble_update_stats(s_hash_count, hps, s_blocks_found, uptime);
            }

            /* phase1-C: consume the anchor's RESULT verdict on one of our
             * finds — runs regardless of WiFi state (a headless finder on
             * mesh work gets results too) */
            uint64_t r_nonce;
            uint8_t r_outcome;
            uint32_t r_height;
            if (quartz_mesh_get_result(NULL, &r_nonce, &r_outcome, &r_height) == 0) {
                mesh_result_report(r_outcome, r_height, r_nonce);
            }

            /* v076: mesh serving + maintenance run regardless of BLE —
             * relaying peer blocks and answering work requests must not
             * depend on the phone-app link.
             * phase1-C: while an anchor (HELLO with IS_ANCHOR) is in the
             * peer table it relays cluster finds itself (deduped, with
             * RESULT feedback) — a member relaying too is the
             * multi-submitter storm the node rejects (~7.5 submits per
             * find), so consume the frame and leave the submit to it. */
            if (quartz_wifi_is_connected()) {
                uint8_t m_header[80];
                uint64_t m_nonce;
                if (quartz_mesh_anchor_present()) {
                    if (quartz_mesh_get_found(m_header, &m_nonce, NULL) == 0) {
                        ESP_LOGI(TAG, "⚓ Anchor in cluster — leaving heard find (nonce %llu) to the anchor",
                                 (unsigned long long)m_nonce);
                    }
                } else if (quartz_mesh_get_found(m_header, &m_nonce, NULL) == 0) {
                    ESP_LOGI(TAG, "📡 Relaying mesh peer's block to node (nonce %llu)", m_nonce);
                    char reason[128];
                    int rc = quartz_mining_submit("mesh", m_nonce, m_header,
                                                  reason, sizeof(reason), NULL);
                    if (rc == 0) {
                        ESP_LOGI(TAG, "✅ Mesh block relayed successfully!");
                        mining_submit_warn(rc, reason);
                    } else if (rc == -3) {
                        /* Refused (allowlist/fork race/coordinator rule) —
                         * report the node's reason; relays are never stashed */
                        ESP_LOGW(TAG, "Mesh relay refused: %s", reason);
                        mining_submit_warn(rc, reason);
                    } else {
                        ESP_LOGW(TAG, "Mesh block relay failed (%d)", rc);
                    }
                }

                /* v076: serve pending work request — fetch a template
                 * paying the REQUESTER's address, send it directed */
                char req_addr[40];
                uint8_t req_mac[6];
                if (quartz_mesh_get_work_req(req_addr, req_mac) == 0) {
                    qz_block_template_t rt;
                    if (quartz_mining_get_work_for(req_addr, &rt) == 0) {
                        quartz_mesh_send_work_to(req_mac, &rt);
                        ESP_LOGI(TAG, "📡 Served work req (block %d) → %s",
                                 rt.height, req_addr);
                    }
                }
            }

            /* Mesh maintenance */
            quartz_mesh_step(uptime);

            /* Poll for messages every 10 seconds */
            static uint32_t last_msg_check = 0;
            if (quartz_wifi_is_connected() && (uptime - last_msg_check) > 10) {
                last_msg_check = uptime;
                qz_message_t msg;
                if (quartz_messages_get_latest(&msg) == 0) {
                    ESP_LOGI(TAG, "MAIL from %s: %s", msg.from, msg.text);
#ifdef QUARTZ_HAS_DISPLAY
                    if (quartz_display_get_screen() == QZ_SCREEN_MESSAGES) {
                        quartz_display_message(msg.from, msg.text, msg.block_height);
                    }
#endif
                }
            }

            /* Run autonomous agent rules */
            quartz_agent_step(1);
        }

        nonce++;

#ifdef QUARTZ_HAS_DISPLAY
        /* Poll buttons every iteration */
        poll_buttons();

        /* If on payment screen, don't redraw mining stats */
        if (quartz_display_get_screen() == QZ_SCREEN_PAYMENT) {
            /* QR stays on screen — just yield to other tasks */
            vTaskDelay(pdMS_TO_TICKS(50));
            continue;
        }
#endif

        /* Yield to other tasks (BLE, WiFi, LoRa) */
        if (s_hash_count % 100 == 0) {
            vTaskDelay(pdMS_TO_TICKS(10));
        }
    }

    free(scratchpad);
    vTaskDelete(NULL);
}
#endif /* ESP_PLATFORM */

/* === Main Entry Point === */
#ifdef ESP_PLATFORM
void app_main(void) {
    ESP_LOGI(TAG, "Quartz ESP32 Miner %s starting...", FW_VERSION_STRING);

    /* Initialize NVS */
    init_nvs();

    /* v090: OTA updater — background task; checks the signed manifest on
     * boot + every 20th work poll. Waits for WiFi itself, verifies the
     * Ed25519 signature + sha256 + NVS version floor, writes the
     * inactive slot, reboots. Self-confirms after 5 healthy work polls
     * (else bootloader rollback). */
    quartz_ota_start();

    /* Initialize display FIRST so we can show portal/splash */
    /* Initialize display (skip on headless boards like LilyGO T3) */
#ifdef QUARTZ_HAS_DISPLAY
    quartz_display_init();
    quartz_display_splash();
    init_buttons();
#else
    ESP_LOGI(TAG, "Headless mode — no display/buttons");
#endif

    /* Initialize WiFi (provisioning or connect) */
    /* v088: BLE gets the radio ALONE during seed provisioning — WiFi+BLE
     * coex starves advertising at the arbiter (controller reports success,
     * air stays silent; two independent scanners confirmed). Unconfirmed
     * boards defer WiFi to a background task: starts the moment the seed
     * is confirmed, or PROVISION_WIFI_FALLBACK_S as a portal fallback. */
    bool wifi_deferred = !(quartz_wallet_is_backup_confirmed() && quartz_wifi_has_creds());  /* v089.10 */
    if (wifi_deferred) {
        ESP_LOGI(TAG, "Setup incomplete (seed or WiFi) — WiFi deferred, radio dedicated to BLE");
        xTaskCreate(deferred_wifi_task, "qz_wifi_defer", 3072, NULL, 3, NULL);
    } else {
        quartz_wifi_init();
    }

    /* Wait for radio to warm up */
    if (!wifi_deferred) vTaskDelay(pdMS_TO_TICKS(2000));

    /* If in portal mode, show instructions on display */
    if (!wifi_deferred && g_wifi_state == QZ_WIFI_PORTAL_ACTIVE) {
        uint8_t mac[6];
        esp_wifi_get_mac(WIFI_IF_AP, mac);
        char ap_name[32];
        snprintf(ap_name, sizeof(ap_name), "Quartz-%02X%02X", mac[4], mac[5]);
#ifdef QUARTZ_HAS_DISPLAY
        quartz_display_portal(ap_name);
#else
        ESP_LOGI(TAG, "WiFi Portal: Connect to \"%s\", open 192.168.4.1", ap_name);
#endif
    }

    /* Wait for WiFi (or stay in portal mode forever) */
    if (!wifi_deferred && g_wifi_state != QZ_WIFI_PORTAL_ACTIVE) {
#ifdef QUARTZ_HAS_DISPLAY
        quartz_display_connecting();
#endif
        quartz_wifi_wait_connected(15000);
    }

    /* v085: defer ESP-NOW mesh until seed confirmed — mesh RX windows +
     * portal AP + BLE advertising share one radio; ESP-NOW coex starves BLE
     * discovery during provisioning. Mesh has no use pre-confirmation
     * (mining won't start) and quartz_mesh_init() is idempotent. */
    if (!quartz_wallet_is_backup_confirmed()) {
        ESP_LOGI(TAG, "Mesh deferred (seed unconfirmed) — radio reserved for BLE + portal");
    } else if (wifi_deferred) {
        /* v089.11: confirmed but no WiFi creds — WiFi driver not up yet
         * (v089.10 deferred it for BLE provisioning); the deferred task
         * brings mesh up after WiFi initializes. */
        ESP_LOGI(TAG, "Mesh deferred (WiFi unprovisioned) — radio reserved for BLE");
    } else if (quartz_wifi_is_connected()) {
        quartz_mesh_init();
        quartz_mesh_update_caps(QZ_CAP_HAS_WIFI | QZ_CAP_IS_MINING);
    } else {
        quartz_mesh_init();
        quartz_mesh_update_caps(QZ_CAP_IS_MINING);
    }

    /* Serial console — always available */
    xTaskCreatePinnedToCore(console_task, "quartz_console", 6144, NULL, 2, NULL,
#if CONFIG_FREERTOS_UNICORE
        tskNO_AFFINITY
#else
        0
#endif
    );

    /* Start mining task — Core 1 on dual-core ESP32 (Core 0 = WiFi/BLE/display),
     * no affinity on single-core chips like C3 */
    xTaskCreatePinnedToCore(
        mining_task,
        "quartz_miner",
        32768,       /* 32KB stack */
        NULL,
        5,           /* Priority */
        NULL,
#if CONFIG_FREERTOS_UNICORE
        tskNO_AFFINITY
#else
        1            /* Core 1 */
#endif
    );
}
#else
int main(void) {
    printf("This firmware must be built with ESP-IDF for ESP32-S3.\n");
    return 0;
}
#endif
