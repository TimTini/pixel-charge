#include <Arduino.h>
#include <driver/gpio.h>
#include <hal/usb_serial_jtag_ll.h>
#include <string.h>

constexpr gpio_num_t RELAY_PIN = GPIO_NUM_4;
constexpr uint32_t LEASE_MS = 45000;
static uint32_t last_on_ms;
static bool relay_on;
static uint8_t line[18];
static size_t length;
static bool discard;

static void set_relay(bool on) {
  gpio_set_level(RELAY_PIN, on ? 0 : 1);
  relay_on = on;
  if (on) last_on_ms = millis();
}

static void handle_line() {
  if (discard || (length != 16 && length != 17) ||
      memcmp(line, "PXR1 ", 5) != 0 || line[13] != ' ') return;
  for (size_t i = 5; i < 13; ++i) {
    uint8_t c = line[i];
    if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) return;
  }

  bool on = length == 16 && memcmp(line + 14, "ON", 2) == 0;
  bool off = length == 17 && memcmp(line + 14, "OFF", 3) == 0;
  if (!on && !off) return;
  if (on && !usb_serial_jtag_ll_txfifo_writable()) return;
  set_relay(on);
  line[length] = '\n';
  if (usb_serial_jtag_ll_write_txfifo(line, length + 1)) {
    usb_serial_jtag_ll_txfifo_flush();
  }
}

void setup() {
  gpio_set_level(RELAY_PIN, 1);
  gpio_set_direction(RELAY_PIN, GPIO_MODE_OUTPUT);
  // Short ACK packets use the same nonblocking USB FIFO as the HUD firmware.
  usb_serial_jtag_ll_enable_bus_clock(true);
  USB_SERIAL_JTAG.conf0.phy_sel = 0;
  USB_SERIAL_JTAG.conf0.pad_pull_override = 0;
  USB_SERIAL_JTAG.conf0.dp_pullup = 1;
  usb_serial_jtag_ll_enable_pad(true);
  usb_serial_jtag_ll_disable_intr_mask(USB_SERIAL_JTAG_LL_INTR_MASK);
  usb_serial_jtag_ll_clr_intsts_mask(USB_SERIAL_JTAG_LL_INTR_MASK);
}

void loop() {
  if (relay_on && uint32_t(millis() - last_on_ms) >= LEASE_MS) set_relay(false);
  if (usb_serial_jtag_ll_rxfifo_data_available()) {
    uint8_t packet[64];
    usb_serial_jtag_ll_clr_intsts_mask(USB_SERIAL_JTAG_INTR_SERIAL_OUT_RECV_PKT);
    size_t count = usb_serial_jtag_ll_read_rxfifo(packet, sizeof packet);
    for (size_t i = 0; i < count; ++i) {
      if (packet[i] == '\n') {
        handle_line();
        length = 0;
        discard = false;
      } else if (!discard && length < sizeof line - 1) {
        line[length++] = packet[i];
      } else {
        discard = true;
      }
    }
  }
  delay(1);
}
