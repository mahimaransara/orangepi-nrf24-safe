#!/usr/bin/env python3
"""nrf24_safe.py - NRF24L01+PA+LNA on Orange Pi 4 Pro (SPI3) with a transmit safety guard.

Wiring (physical pins): MOSI 19, MISO 21, SCK 23, CSN 24 (/dev/spidev3.0), CE 22, GND 20,
VCC 3.3V (pin 17 shared with the OLED, or pin 2 via an AMS1117 adapter). IRQ not connected.

  sudo nrf24_safe.py check       wiring / SPI self-test (never transmits)
  sudo nrf24_safe.py scan        2.4 GHz spectrum scan (receive only - safe without antenna)
  sudo nrf24_safe.py status      radio + safety state
  sudo nrf24_safe.py arm         confirm the antenna is fitted -> transmitting allowed
  sudo nrf24_safe.py disarm      block all transmitting and power the radio down
  sudo nrf24_safe.py send TEXT   send one packet (only when armed)
  sudo nrf24_safe.py listen      receive packets (no ACK replies while disarmed)
  sudo nrf24_safe.py off         power the radio down ("off --boot" also disarms)

Safety layers
  1. Disarmed by default: nothing transmits until you run "arm" and type YES.
  2. Boot service runs "off --boot": radio powered down and disarmed after every reboot.
  3. Auto-disarm: FAIL_LIMIT sends in a row with no ACK -> disarm, power down, Telegram alert.
  4. Low power: PA level MIN, channel 110 (above Wi-Fi), radio powered down after every job.
Optional Telegram alert: /etc/nrf24.env (chmod 600) with TG_TOKEN=... and TG_CHAT=...
"""
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request

SPI_BUS, SPI_DEV, CE_PIN = 3, 0, 22
CHANNEL = 110            # 2510 MHz, above the Wi-Fi channels
PA_LEVEL = 0             # 0=MIN 1=LOW 2=HIGH 3=MAX
ADDRESS = b"OPI01"
FAIL_LIMIT = 3           # sends in a row without ACK before auto-disarm
STATE_DIR = "/var/lib/nrf24"
ARM_FILE = STATE_DIR + "/armed"
STATE_FILE = STATE_DIR + "/state.json"
ENV_FILE = "/etc/nrf24.env"

CONFIG, EN_AA, EN_RXADDR, SETUP_AW, SETUP_RETR, RF_CH, RF_SETUP, STATUS = range(8)
OBSERVE_TX, RPD, RX_ADDR_P0, TX_ADDR, RX_PW_P0 = 0x08, 0x09, 0x0A, 0x10, 0x11
FIFO_STATUS, DYNPD, FEATURE = 0x17, 0x1C, 0x1D
PA_NAMES = ["MIN", "LOW", "HIGH", "MAX"]


# ------------------------------------------------------------------ hardware
class CE:
    """CE pin by physical pin number: wiringpi module if present, else the gpio CLI."""

    def __init__(self, pin):
        self.pin = pin
        try:
            import wiringpi
            wiringpi.wiringPiSetupPhys()
            wiringpi.pinMode(pin, 1)
            self.wp = wiringpi
        except Exception:
            self.wp = None
            subprocess.run(["gpio", "-1", "mode", str(pin), "out"], check=True)
        self.set(0)

    def set(self, v):
        if self.wp:
            self.wp.digitalWrite(self.pin, v)
        else:
            subprocess.run(["gpio", "-1", "write", str(self.pin), str(v)], check=True)


class Radio:
    def __init__(self):
        import spidev
        self.spi = spidev.SpiDev()
        self.spi.open(SPI_BUS, SPI_DEV)
        self.spi.max_speed_hz = 1000000
        self.spi.mode = 0
        self.ce = CE(CE_PIN)

    def x(self, data):
        return self.spi.xfer2(list(data))

    def r(self, reg):
        return self.x([reg & 0x1F, 0xFF])[1]

    def w(self, reg, val):
        self.x([0x20 | reg, val & 0xFF])

    def wb(self, reg, data):
        self.x([0x20 | reg] + list(data))

    def rb(self, reg, n):
        return bytes(self.x([reg & 0x1F] + [0xFF] * n)[1:])

    def status(self):
        return self.x([0xFF])[0]

    def flush(self):
        self.x([0xE1])
        self.x([0xE2])

    def setup(self, auto_ack=True):
        self.ce.set(0)
        self.w(CONFIG, 0x0C)                      # CRC 16-bit, powered down
        self.w(EN_AA, 0x01 if auto_ack else 0x00)
        self.w(EN_RXADDR, 0x01)
        self.w(SETUP_AW, 0x03)                    # 5-byte address
        self.w(SETUP_RETR, 0x5F)                  # 1500 us, 15 retries
        self.w(RF_CH, CHANNEL)
        self.w(RF_SETUP, 0x20 | (PA_LEVEL << 1))  # 250 kbps + PA level
        self.wb(RX_ADDR_P0, ADDRESS)
        self.wb(TX_ADDR, ADDRESS)
        self.w(RX_PW_P0, 32)
        self.w(DYNPD, 0)
        self.w(FEATURE, 0)
        self.w(STATUS, 0x70)
        self.flush()
        if not (self.r(RF_CH) == CHANNEL and self.r(SETUP_RETR) == 0x5F
                and self.rb(TX_ADDR, 5) == ADDRESS):
            raise RuntimeError("radio not answering correctly - check wiring and power")

    def power_down(self):
        self.ce.set(0)
        self.w(CONFIG, self.r(CONFIG) & ~0x02)


# -------------------------------------------------------------------- safety
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"fails": 0}


def save_state(s):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(s, f)


def armed():
    return os.path.exists(ARM_FILE)


def alert(msg):
    env = {}
    try:
        with open(ENV_FILE) as f:
            for line in f:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    env[k] = v
    except FileNotFoundError:
        return
    if env.get("TG_TOKEN") and env.get("TG_CHAT"):
        data = urllib.parse.urlencode({"chat_id": env["TG_CHAT"], "text": msg}).encode()
        try:
            urllib.request.urlopen(
                f"https://api.telegram.org/bot{env['TG_TOKEN']}/sendMessage", data, timeout=10)
        except Exception as e:
            print("Telegram alert failed:", e)


def disarm(reason):
    if os.path.exists(ARM_FILE):
        os.remove(ARM_FILE)
    try:
        Radio().power_down()
    except Exception:
        pass
    print("DISARMED:", reason)


# ------------------------------------------------------------------ commands
def cmd_check():
    rad = Radio()
    rad.setup(auto_ack=False)
    print("CONFIG=%02X  RF_CH=%d  RF_SETUP=%02X  ADDR=%s" % (
        rad.r(CONFIG), rad.r(RF_CH), rad.r(RF_SETUP), rad.rb(TX_ADDR, 5)))
    rad.power_down()
    print("OK - module answers on SPI3, radio powered down. CE via",
          "wiringpi" if rad.ce.wp else "gpio CLI")


def cmd_scan():
    rad = Radio()
    rad.setup(auto_ack=False)
    rad.w(CONFIG, 0x0F)                           # power up, receive mode
    time.sleep(0.005)
    sweeps = 20 if rad.ce.wp else 4
    counts = [0] * 126
    print(f"Scanning 2400-2525 MHz, {sweeps} sweeps (receive only)...")
    for _ in range(sweeps):
        for ch in range(126):
            rad.w(RF_CH, ch)
            rad.ce.set(1)
            time.sleep(0.0003)
            rad.ce.set(0)
            if rad.r(RPD) & 1:
                counts[ch] += 1
    rad.w(RF_CH, CHANNEL)
    rad.power_down()
    for start in range(0, 126, 6):
        seg = counts[start:start + 6]
        bar = "#" * round(20 * max(seg) / sweeps)
        print(f"ch {start:3}-{min(start + 5, 125):3} ({2400 + start} MHz) |{bar}")
    quiet = [ch for ch in range(100, 126) if counts[ch] == 0]
    print("Busy channels:", sum(1 for c in counts if c), "of 126")
    print("Quiet channels >=100:", quiet[:10] if quiet else "none")


def cmd_status():
    s = load_state()
    print("Armed:", "YES" if armed() else "NO (transmit blocked)")
    print("Failed sends in a row:", s.get("fails", 0), "/", FAIL_LIMIT)
    rad = Radio()
    cfg, rfs = rad.r(CONFIG), rad.r(RF_SETUP)
    print("Radio power:", "UP" if cfg & 0x02 else "DOWN")
    print("Channel:", rad.r(RF_CH), " PA level:", PA_NAMES[(rfs >> 1) & 3],
          " STATUS=%02X" % rad.status())


def cmd_arm():
    ans = input("Is the NRF24 antenna screwed on firmly? Type YES: ")
    if ans.strip() != "YES":
        print("Not armed.")
        return
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(ARM_FILE, "w") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S\n"))
    s = load_state()
    s["fails"] = 0
    save_state(s)
    print(f"ARMED - transmitting allowed (PA {PA_NAMES[PA_LEVEL]}, channel {CHANNEL}).")


def cmd_send(text):
    if not armed():
        print("BLOCKED: not armed. Fit the antenna, then run: sudo nrf24_safe.py arm")
        sys.exit(2)
    rad = Radio()
    rad.setup(auto_ack=True)
    rad.w(CONFIG, 0x0E)                           # power up, transmit mode
    time.sleep(0.005)
    rad.x([0xA0] + list(text.encode()[:32].ljust(32, b"\0")))
    rad.ce.set(1)
    time.sleep(0.0002)
    rad.ce.set(0)
    result, t0 = None, time.time()
    while time.time() - t0 < 0.5:
        st = rad.status()
        if st & 0x20:
            result = True
            break
        if st & 0x10:
            result = False
            break
        time.sleep(0.001)
    retries = rad.r(OBSERVE_TX) & 0x0F
    rad.w(STATUS, 0x70)
    rad.flush()
    rad.power_down()
    s = load_state()
    if result:
        s["fails"] = 0
        print(f"SENT OK (retries {retries})")
    else:
        s["fails"] = s.get("fails", 0) + 1
        print(f"NO ACK ({s['fails']}/{FAIL_LIMIT})")
        if s["fails"] >= FAIL_LIMIT:
            msg = (f"NRF24 auto-disarmed: {FAIL_LIMIT} sends in a row got no reply. "
                   "Check the antenna and the other node, then re-arm.")
            disarm(msg)
            alert("Orange Pi: " + msg)
            s["fails"] = 0
    save_state(s)


def cmd_listen():
    a = armed()
    rad = Radio()
    rad.setup(auto_ack=a)
    print("Listening on channel", CHANNEL, "-",
          "ACK replies ON" if a else "receive-only, no ACK (not armed)", "- Ctrl+C to stop")
    rad.w(CONFIG, 0x0F)
    time.sleep(0.005)
    rad.ce.set(1)
    try:
        while True:
            if not rad.r(FIFO_STATUS) & 0x01:
                data = bytes(rad.x([0x61] + [0xFF] * 32)[1:])
                rad.w(STATUS, 0x40)
                print(time.strftime("%H:%M:%S"), data.rstrip(b"\0").decode(errors="replace"))
            else:
                time.sleep(0.01)
    except KeyboardInterrupt:
        pass
    finally:
        rad.power_down()
        print("\nRadio powered down.")


def cmd_off(boot):
    Radio().power_down()
    if boot and os.path.exists(ARM_FILE):
        os.remove(ARM_FILE)
    print("Radio powered down." + (" Disarmed (boot)." if boot else ""))


def main():
    if os.geteuid() != 0:
        sys.exit("Run with sudo.")
    args = sys.argv[1:]
    cmd = args[0] if args else ""
    if cmd == "check":
        cmd_check()
    elif cmd == "scan":
        cmd_scan()
    elif cmd == "status":
        cmd_status()
    elif cmd == "arm":
        cmd_arm()
    elif cmd == "disarm":
        disarm("manual")
    elif cmd == "send" and len(args) > 1:
        cmd_send(" ".join(args[1:]))
    elif cmd == "listen":
        cmd_listen()
    elif cmd == "off":
        cmd_off("--boot" in args)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
