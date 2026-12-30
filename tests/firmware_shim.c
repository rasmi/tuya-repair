/* Host shim: runs Tuya's unmodified device-side Bluetooth code (tuya/TuyaOpen-Core,
 * iot-core/ble) in-process, so the client can be tested against the real thing.
 * Only the operating system, radio and crypto-library layers are supplied here. */
#include <openssl/evp.h>
#include <openssl/rand.h>
#include <stdarg.h>
#include <stdio.h>
#include "core_api.h"
#include "ble_mgr.h"
#include "ble_netcfg.h"
#include "ble_channel.h"
#include "ble_dp.h"
#include "ble_trsmitr.h"
#include "core_bluetooth.h"
#include "tuya_iot.h"
#include "tuya_register_center.h"
#include "uni_random.h"

static tuya_iot_client_t g_client;
static CORE_BLE_EVT_FUNC_CB g_cb;
static uint8_t g_q[256][1100];
static int g_qlen[256], g_head, g_tail;
static uint8_t g_adv[31], g_rsp[31];
static int g_advlen, g_rsplen, g_disconnected, g_got;
static ble_netcfg_info_t g_info;
static char g_uuid[40], g_auth[40], g_pid[40];

static int aes(const EVP_CIPHER *c, int enc, const uint8_t *in, int n, const uint8_t *k, const uint8_t *iv, uint8_t *out)
{
    int a = 0, b = 0;
    EVP_CIPHER_CTX *x = EVP_CIPHER_CTX_new();
    EVP_CipherInit_ex(x, c, NULL, k, iv, enc);
    EVP_CIPHER_CTX_set_padding(x, 0);
    int ok = EVP_CipherUpdate(x, out, &a, in, n) && EVP_CipherFinal_ex(x, out + a, &b);
    EVP_CIPHER_CTX_free(x);
    return ok ? OPRT_OK : OPRT_COM_ERROR;
}
OPERATE_RET core_aes128_cbc_encode_raw(uint8_t *in, size_t n, uint8_t *k, uint8_t *iv, uint8_t *out)
{ return aes(EVP_aes_128_cbc(), 1, in, n, k, iv, out); }
OPERATE_RET core_aes128_cbc_decode_raw(uint8_t *in, size_t n, uint8_t *k, uint8_t *iv, uint8_t *out)
{ return aes(EVP_aes_128_cbc(), 0, in, n, k, iv, out); }
OPERATE_RET core_aes128_ecb_encode_raw(uint8_t *in, size_t n, uint8_t *out, uint8_t *k)
{ return aes(EVP_aes_128_ecb(), 1, in, n, k, NULL, out); }
OPERATE_RET core_md5_ret(const uint8_t *in, size_t n, uint8_t out[16])
{ unsigned l; EVP_Digest(in, n, out, &l, EVP_md5(), NULL); return OPRT_OK; }
int uni_random_bytes(unsigned char *o, size_t n) { RAND_bytes(o, n); return 0; }

void *core_malloc(size_t n) { return malloc(n); }
void core_free(void *p) { free(p); }
void core_system_sleep(uint32_t ms) { (void)ms; }
SYS_TIME_T core_system_get_millisecond(void) { return 0; }
OPERATE_RET core_mutex_create_init(MUTEX_HANDLE *h) { *h = (MUTEX_HANDLE)1; return OPRT_OK; }
OPERATE_RET core_mutex_lock(const MUTEX_HANDLE h) { return OPRT_OK; }
OPERATE_RET core_mutex_unlock(const MUTEX_HANDLE h) { return OPRT_OK; }
OPERATE_RET core_mutex_release(const MUTEX_HANDLE h) { return OPRT_OK; }
OPERATE_RET core_sw_timer_create(CORE_TIMER_CB cb, void *a, TIMER_ID *t) { *t = (TIMER_ID)1; return OPRT_OK; }
OPERATE_RET core_sw_timer_start(TIMER_ID t, TIME_MS ms, TIMER_TYPE ty) { return OPRT_OK; }
OPERATE_RET core_sw_timer_stop(TIMER_ID t) { return OPRT_OK; }
OPERATE_RET core_sw_timer_delete(TIMER_ID t) { return OPRT_OK; }
OPERATE_RET core_workq_schedule(WORKQ_SERVICE_E q, WORKQUEUE_CB cb, void *d) { cb(d); return OPRT_OK; }

OPERATE_RET core_ble_bt_init(CORE_BLE_ROLE_E r, const CORE_BLE_EVT_FUNC_CB cb) { g_cb = cb; return OPRT_OK; }
OPERATE_RET core_ble_bt_deinit(CORE_BLE_ROLE_E r) { return OPRT_OK; }
OPERATE_RET core_ble_advertising_start(CORE_BLE_ADV_PARAMS_T const *p) { return OPRT_OK; }
OPERATE_RET core_ble_advertising_stop(void) { return OPRT_OK; }
OPERATE_RET core_ble_advertising_data_set(CORE_BLE_DATA_T *a, CORE_BLE_DATA_T *r)
{ memcpy(g_adv, a->p_data, g_advlen = a->len); memcpy(g_rsp, r->p_data, g_rsplen = r->len); return OPRT_OK; }
OPERATE_RET core_ble_disconnect(const CORE_BLE_PEER_INFO_T p) { g_disconnected = 1; return OPRT_OK; }
OPERATE_RET core_ble_server_common_send(CORE_BLE_DATA_T *d)
{ memcpy(g_q[g_tail], d->p_data, d->len); g_qlen[g_tail] = d->len; g_tail = (g_tail + 1) % 256; return OPRT_OK; }

bool tuya_iot_is_connected(void) { return false; }
tuya_iot_client_t *tuya_iot_client_get(void) { return &g_client; }
int tuya_iot_reset(tuya_iot_client_t *c) { return OPRT_OK; }
void ble_session_dp_process(ble_packet_t *p, void *d) {}
/* logging, base64 and the register centre are not part of what is being tested */
OPERATE_RET core_log_print_secure(BOOL_T c, const CORE_LOG_LEVEL_E l, const char *f, const int n, const char *m, ...)
{
    if (getenv("FW_LOG")) { va_list a; va_start(a, m); vfprintf(stderr, m, a); fputc('\n', stderr); va_end(a); }
    return OPRT_OK;
}
void core_log_hex_dump(const CORE_LOG_LEVEL_E l, const char *f, const int n, const char *t, uint8_t w, uint8_t *b, uint16_t z) {}
int mbedtls_base64_decode() { return 0; }
int mbedtls_base64_encode() { return 0; }
static char g_reg[4096];
int tuya_register_center_save(RCS_E s, cJSON *j) { cJSON_PrintPreallocated(j, g_reg, sizeof g_reg, 0); return OPRT_OK; }

static int on_netcfg(ble_netcfg_info_t *i) { g_info = *i; g_got++; return OPRT_OK; }

int fw_start(const char *uuid, const char *auth, const char *pid, int bound, const char *lk, const char *sk)
{
    tuya_ble_deinit();
    ble_frame_packet_len_set(20);
    memset(&g_client, 0, sizeof g_client);
    strcpy(g_uuid, uuid); strcpy(g_auth, auth); strcpy(g_pid, pid);
    g_client.config.uuid = g_uuid; g_client.config.authkey = g_auth; g_client.config.productkey = g_pid;
    strcpy(g_client.activate.localkey, lk); strcpy(g_client.activate.seckey, sk);
    g_client.is_activated = bound;
    g_got = g_disconnected = g_head = g_tail = 0;
    g_reg[0] = 0;
    tuya_ble_cfg_t cfg = {.client = &g_client, .device_name = "TYBLE"};
    int rt = tuya_ble_init(&cfg);
    if (rt == OPRT_OK) rt = ble_netcfg_start(on_netcfg);
    return rt;
}
void fw_connect(void)
{
    CORE_BLE_EVT_PARAMS_T e; memset(&e, 0, sizeof e);
    e.type = CORE_BLE_EVT_PERIPHERAL_CONNECT; e.ble_event.connect.peer.char_handle[0] = 7;
    g_disconnected = 0; g_head = g_tail = 0; g_cb(&e);
}
void fw_drop(void) { CORE_BLE_EVT_PARAMS_T e; memset(&e, 0, sizeof e); e.type = CORE_BLE_EVT_DISCONNECT; g_cb(&e); }
void fw_write(const uint8_t *b, int n)
{
    CORE_BLE_EVT_PARAMS_T e; memset(&e, 0, sizeof e);
    e.type = CORE_BLE_EVT_WRITE_REQ; e.ble_event.write_report.peer.char_handle[0] = 7;
    e.ble_event.write_report.report.p_data = (uint8_t *)b; e.ble_event.write_report.report.len = n; g_cb(&e);
}
int fw_read(uint8_t *out) { if (g_head == g_tail) return 0; int n = g_qlen[g_head]; memcpy(out, g_q[g_head], n); g_head = (g_head + 1) % 256; return n; }
int fw_adv(uint8_t *a, uint8_t *r, int *rl) { memcpy(a, g_adv, g_advlen); memcpy(r, g_rsp, g_rsplen); *rl = g_rsplen; return g_advlen; }
int fw_disconnected(void) { return g_disconnected; }
int fw_netcfg(char *s, char *p, char *t) { strcpy(s, (char *)g_info.ssid); strcpy(p, (char *)g_info.passwd); strcpy(t, (char *)g_info.token); return g_got; }
void fw_reg(char *r) { strcpy(r, g_reg); }
