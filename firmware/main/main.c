/*
 * ESP-Hosted coprocessor updater (runs on the ESP32-P4 host).
 *
 * Reads a coprocessor firmware image that updater.py wrote into the "cp_fw"
 * partition, verifies it, and streams it to the coprocessor over the
 * ESP-Hosted OTA RPCs. Progress and the final result are printed on the
 * console as "EHUPD:" lines, which updater.py parses.
 *
 * Written against the esp_hosted_* API, which ESP-Hosted 2.x provides natively
 * and 3.x through its compat layer, so the same source builds with either host
 * generation. The host generation must match what the coprocessor currently
 * runs (a 2.x coprocessor may not answer a 3.x host), so updater.py picks it.
 *
 * Flow:
 *   boot #1: verify image -> connect -> (skip if already at target version)
 *            -> OTA begin/write/end -> activate -> restart host
 *   boot #2: connect -> read coprocessor version -> report result
 * The phase is carried across the restart in RTC no-init memory.
 *
 * Result lines ("EHUPD: RESULT <status> <message>"):
 *   OK          coprocessor runs the target version
 *   WARN        update sent, version could not be read back
 *   NOCONN      no answer from the coprocessor before the OTA (wrong host
 *               generation, wiring or coprocessor not running ESP-Hosted)
 *   UNVERIFIED  update sent, but the coprocessor no longer answers this host
 *               generation (expected after crossing 2.x <-> 3.x)
 *   FAIL        anything else
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include <stdio.h>
#include <stdarg.h>
#include <string.h>
#include <inttypes.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "esp_log.h"
#include "esp_err.h"
#include "esp_system.h"
#include "esp_attr.h"
#include "esp_event.h"
#include "esp_partition.h"
#include "psa/crypto.h"

#include "esp_hosted.h"
#include "esp_hosted_ota.h"
#include "esp_hosted_api_types.h"

static const char *TAG = "cp_updater";

/* ---- Header written by updater.py at offset 0 of the cp_fw partition ---- */
#define UPD_HDR_MAGIC        "EHUPDv1"
#define UPD_IMAGE_OFFSET     0x1000
#define UPD_FLAG_FORCE       (1u << 0)

typedef struct __attribute__((packed)) {
	char     magic[8];        /* "EHUPDv1\0"                         */
	uint32_t image_size;      /* bytes of coprocessor image           */
	uint32_t flags;           /* UPD_FLAG_*                           */
	uint8_t  sha256[32];      /* SHA-256 of the image                 */
	char     version[32];     /* target version, e.g. "3.1.0"         */
	char     chip[16];        /* "esp32c5" / "esp32c6"                */
} upd_header_t;

/* ---- State kept across the host restart that follows activation ---- */
#define RTC_STATE_MAGIC      0x45485550u  /* "EHUP" */
#define MAX_OTA_ATTEMPTS     2

typedef struct {
	uint32_t magic;
	uint32_t attempts;
	uint32_t ota_done;
} upd_rtc_state_t;

static RTC_NOINIT_ATTR upd_rtc_state_t s_state;

#define OTA_CHUNK_SIZE       1400
#define CONNECT_TIMEOUT_MS   15000

/* ------------------------------------------------------------------------ */

static void report_forever(const char *status, const char *fmt, ...)
	__attribute__((noreturn, format(printf, 2, 3)));

static void report_forever(const char *status, const char *fmt, ...)
{
	char msg[160];
	va_list ap;
	va_start(ap, fmt);
	vsnprintf(msg, sizeof(msg), fmt, ap);
	va_end(ap);

	s_state.magic = 0; /* next power cycle starts fresh */

	/* Repeat the result so a late-attaching monitor still catches it. */
	for (;;) {
		printf("\nEHUPD: RESULT %s %s\n", status, msg);
		fflush(stdout);
		vTaskDelay(pdMS_TO_TICKS(3000));
	}
}

/* esp_hosted_connect_to_slave() blocks forever on 2.x if the coprocessor
 * never sends its INIT event, so run it in a task and wait with a timeout. */
static SemaphoreHandle_t s_connected;

static void connect_task(void *arg)
{
	if (esp_hosted_connect_to_slave() == ESP_OK) {
		xSemaphoreGive(s_connected);
	}
	vTaskDelete(NULL);
}

static bool connect_with_timeout(uint32_t timeout_ms)
{
	s_connected = xSemaphoreCreateBinary();
	xTaskCreate(connect_task, "eh_connect", 6144, NULL, 5, NULL);
	return xSemaphoreTake(s_connected, pdMS_TO_TICKS(timeout_ms)) == pdTRUE;
}

static bool get_cp_version(esp_hosted_coprocessor_fwver_t *v, char *out, size_t len)
{
	memset(v, 0, sizeof(*v));
	if (esp_hosted_get_coprocessor_fwversion(v) != ESP_OK) {
		snprintf(out, len, "unknown");
		return false;
	}
	snprintf(out, len, "%" PRIu32 ".%" PRIu32 ".%" PRIu32, v->major1, v->minor1, v->patch1);
	return true;
}

static esp_err_t verify_image(const esp_partition_t *part, const upd_header_t *hdr)
{
	uint8_t buf[1024];
	uint8_t digest[32];
	size_t digest_len = 0;
	psa_hash_operation_t op = PSA_HASH_OPERATION_INIT;

	if (psa_crypto_init() != PSA_SUCCESS ||
	    psa_hash_setup(&op, PSA_ALG_SHA_256) != PSA_SUCCESS) {
		return ESP_FAIL;
	}
	for (size_t off = 0; off < hdr->image_size; off += sizeof(buf)) {
		size_t n = hdr->image_size - off;
		if (n > sizeof(buf)) {
			n = sizeof(buf);
		}
		if (esp_partition_read(part, UPD_IMAGE_OFFSET + off, buf, n) != ESP_OK ||
		    psa_hash_update(&op, buf, n) != PSA_SUCCESS) {
			psa_hash_abort(&op);
			return ESP_FAIL;
		}
	}
	if (psa_hash_finish(&op, digest, sizeof(digest), &digest_len) != PSA_SUCCESS) {
		return ESP_FAIL;
	}
	if (memcmp(digest, hdr->sha256, sizeof(digest)) != 0) {
		return ESP_ERR_INVALID_CRC;
	}

	/* Sanity check: ESP application image magic byte. */
	if (esp_partition_read(part, UPD_IMAGE_OFFSET, buf, 1) != ESP_OK || buf[0] != 0xE9) {
		return ESP_ERR_INVALID_ARG;
	}
	return ESP_OK;
}

static esp_err_t stream_image(const esp_partition_t *part, const upd_header_t *hdr)
{
	static uint8_t chunk[OTA_CHUNK_SIZE];
	size_t chunk_size = OTA_CHUNK_SIZE;
#ifdef EH_HOST_CP_OTA_CHUNK_MAX
	if (chunk_size > EH_HOST_CP_OTA_CHUNK_MAX) {
		chunk_size = EH_HOST_CP_OTA_CHUNK_MAX;
	}
#endif

	esp_err_t ret = esp_hosted_slave_ota_begin();
	if (ret != ESP_OK) {
		ESP_LOGE(TAG, "OTA begin failed: %s", esp_err_to_name(ret));
		return ret;
	}

	int last_pct = -1;
	for (size_t off = 0; off < hdr->image_size; off += chunk_size) {
		size_t n = hdr->image_size - off;
		if (n > chunk_size) {
			n = chunk_size;
		}
		ret = esp_partition_read(part, UPD_IMAGE_OFFSET + off, chunk, n);
		if (ret == ESP_OK) {
			ret = esp_hosted_slave_ota_write(chunk, n);
		}
		if (ret != ESP_OK) {
			ESP_LOGE(TAG, "OTA write failed at offset %u: %s", (unsigned)off, esp_err_to_name(ret));
			esp_hosted_slave_ota_end();
			return ret;
		}
		int pct = (int)(((uint64_t)(off + n) * 100) / hdr->image_size);
		if (pct != last_pct && (pct % 5 == 0)) {
			printf("EHUPD: PROGRESS %d\n", pct);
			last_pct = pct;
		}
	}

	ret = esp_hosted_slave_ota_end();
	if (ret != ESP_OK) {
		ESP_LOGE(TAG, "OTA end failed: %s", esp_err_to_name(ret));
	}
	return ret;
}

static void restart_host(void)
{
	int rc = esp_hosted_deinit();
	if (rc != ESP_OK) {
		ESP_LOGW(TAG, "esp_hosted_deinit: %d", rc);
	}
	/* Outlast the coprocessor's activate-restart timeout plus its boot,
	 * otherwise rollback on the coprocessor may revert the update. */
	vTaskDelay(pdMS_TO_TICKS(2500));
	esp_restart();
}

void app_main(void)
{
	char cur_ver[32];
	esp_hosted_coprocessor_fwver_t ver;

	if (esp_reset_reason() != ESP_RST_SW || s_state.magic != RTC_STATE_MAGIC) {
		memset(&s_state, 0, sizeof(s_state));
		s_state.magic = RTC_STATE_MAGIC;
	}

#if CONFIG_UPDATER_DEBUG_LOGS
	esp_log_level_set("*", ESP_LOG_DEBUG);
	static const char *quiet[] = {"SD_HOST", "SD_TRANS", "sdmmc_io", "sdmmc_cmd", "sdmmc_sd",
	                              "sdmmc_init", "sdmmc_common", "sdmmc_req", "gpio", "intr_alloc",
	                              "cache", "esp_mm", "mmu", "event", "spi_flash", "memspi"};
	for (size_t i = 0; i < sizeof(quiet) / sizeof(quiet[0]); i++) {
		esp_log_level_set(quiet[i], ESP_LOG_INFO);
	}
#endif

	printf("\nEHUPD: START host=%s\n", CONFIG_UPDATER_HOST_GEN_NAME);

	/* ---- Locate and validate the staged image ---- */
	const esp_partition_t *part = esp_partition_find_first(
		ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_ANY, "cp_fw");
	if (!part) {
		report_forever("FAIL", "cp_fw partition not found");
	}

	upd_header_t hdr;
	if (esp_partition_read(part, 0, &hdr, sizeof(hdr)) != ESP_OK ||
	    memcmp(hdr.magic, UPD_HDR_MAGIC, sizeof(UPD_HDR_MAGIC)) != 0) {
		report_forever("FAIL", "no firmware staged in cp_fw partition");
	}
	hdr.version[sizeof(hdr.version) - 1] = '\0';
	hdr.chip[sizeof(hdr.chip) - 1] = '\0';
	if (hdr.image_size == 0 || hdr.image_size > part->size - UPD_IMAGE_OFFSET) {
		report_forever("FAIL", "invalid staged image size %" PRIu32, hdr.image_size);
	}
	printf("EHUPD: TARGET chip=%s version=%s size=%" PRIu32 "\n",
	       hdr.chip, hdr.version, hdr.image_size);

	if (!s_state.ota_done) {
		esp_err_t v = verify_image(part, &hdr);
		if (v != ESP_OK) {
			report_forever("FAIL", "staged image verification failed (%s)", esp_err_to_name(v));
		}
		printf("EHUPD: IMAGE_OK\n");
	}

	/* ---- Bring up ESP-Hosted ---- */
	esp_err_t ev = esp_event_loop_create_default();
	if (ev != ESP_OK && ev != ESP_ERR_INVALID_STATE) {
		report_forever("FAIL", "event loop init failed");
	}
	if (esp_hosted_init() != ESP_OK) {
		report_forever("FAIL", "ESP-Hosted init failed");
	}
	if (!connect_with_timeout(CONNECT_TIMEOUT_MS)) {
		if (s_state.ota_done) {
			report_forever("UNVERIFIED", "update sent; coprocessor does not answer a %s host anymore",
			               CONFIG_UPDATER_HOST_GEN_NAME);
		}
		report_forever("NOCONN", "no answer from the coprocessor with a %s host",
		               CONFIG_UPDATER_HOST_GEN_NAME);
	}

	bool have_ver = get_cp_version(&ver, cur_ver, sizeof(cur_ver));
	printf("EHUPD: CURRENT %s\n", cur_ver);

	/* ---- Second boot: report outcome ---- */
	if (s_state.ota_done) {
		if (!have_ver) {
			report_forever("WARN", "update sent, but coprocessor version could not be read back");
		}
		if (strcmp(cur_ver, hdr.version) == 0) {
			report_forever("OK", "coprocessor now runs %s", cur_ver);
		}
		if (s_state.attempts < MAX_OTA_ATTEMPTS) {
			ESP_LOGW(TAG, "Coprocessor reports %s, expected %s - retrying", cur_ver, hdr.version);
		} else {
			report_forever("FAIL", "coprocessor still reports %s after %" PRIu32 " attempts (expected %s)",
			               cur_ver, s_state.attempts, hdr.version);
		}
	} else if (have_ver && strcmp(cur_ver, hdr.version) == 0 && !(hdr.flags & UPD_FLAG_FORCE)) {
		report_forever("OK", "coprocessor already runs %s, nothing to do", cur_ver);
	}

	/* ---- Perform the OTA ---- */
	s_state.attempts++;
	s_state.ota_done = 0;
	printf("EHUPD: OTA_BEGIN %s -> %s (attempt %" PRIu32 ")\n", cur_ver, hdr.version, s_state.attempts);

	esp_err_t ret = stream_image(part, &hdr);
	if (ret != ESP_OK) {
		report_forever("FAIL", "OTA transfer failed (%s)", esp_err_to_name(ret));
	}
	printf("EHUPD: OTA_SENT\n");

	/* The activate RPC exists from coprocessor firmware 2.6.0 onwards; older
	 * firmware boots the new image after the reset that follows. */
	if (have_ver && (ver.major1 > 2 || (ver.major1 == 2 && ver.minor1 > 5))) {
		ret = esp_hosted_slave_ota_activate();
		if (ret != ESP_OK) {
			ESP_LOGW(TAG, "Activate failed: %s (coprocessor reset will boot the new image)",
			         esp_err_to_name(ret));
		}
	}

	s_state.ota_done = 1;
	printf("EHUPD: RESTARTING\n");
	fflush(stdout);
	restart_host();
}
