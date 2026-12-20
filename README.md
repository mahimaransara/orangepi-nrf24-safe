# NRF24L01+PA+LNA on Orange Pi 4 Pro, with a transmit safety guard

A single-file Python driver and CLI for an **NRF24L01+PA+LNA** 2.4 GHz module (SMA antenna) on the **Orange Pi 4 Pro** SPI3 bus, built around one rule: **the radio must never transmit without its antenna fitted.** A PA+LNA module transmitting into no antenna can damage its amplifier.

No RF library needed: registers are driven directly over `spidev`, CE through `wiringpi` or the `gpio` CLI.

## Wiring (physical header pins)

| NRF24 | Orange Pi 4 Pro |
|---|---|
| MOSI | 19 |
| MISO | 21 |
| SCK | 23 |
| CSN | 24 (`/dev/spidev3.0`) |
| CE | 22 |
| GND | 20 |
| VCC | 3.3 V (pin 17, shared with the OLED) **or** pin 2 (5 V) through an AMS1117 3.3 V adapter board |
| IRQ | not connected |

The module's antenna is mounted next to the board's own Wi-Fi antenna in the metal case. Channel 110 (2510 MHz) is used to stay above the Wi-Fi channels.

## Commands

```bash
sudo nrf24_safe.py check        # wiring / SPI self-test (never transmits)
sudo nrf24_safe.py scan         # 2.4 GHz spectrum scan (receive only, safe without antenna)
sudo nrf24_safe.py status       # radio + safety state
sudo nrf24_safe.py arm          # confirm the antenna is fitted (type YES) -> transmit allowed
sudo nrf24_safe.py disarm       # block all transmitting, power down
sudo nrf24_safe.py send TEXT    # one packet, only when armed
sudo nrf24_safe.py listen       # receive (no ACK replies while disarmed)
sudo nrf24_safe.py off [--boot] # power down (and disarm at boot)
```

## Safety layers

1. **Disarmed by default.** Nothing transmits until `arm` is run and `YES` is typed.
2. **Boot service** runs `off --boot`, so after every reboot the radio is powered down and disarmed.
3. **Auto-disarm:** 3 sends in a row without an ACK → disarm, power down and send a **Telegram alert** (optional `/etc/nrf24.env` with `TG_TOKEN` / `TG_CHAT`, `chmod 600`).
4. **Low power:** PA level MIN, radio powered down after every job.
5. Receive-only modes (`check`, `scan`, `listen` while disarmed) never key the transmitter, even for auto-ACK.

## Install

```bash
sudo apt install python3-spidev     # plus wiringpi (Orange Pi build) or the gpio CLI
# enable the SPI3 overlay in /boot/orangepiEnv.txt and reboot -> /dev/spidev3.0
sudo cp nrf24_safe.py /usr/local/bin/ && sudo chmod +x /usr/local/bin/nrf24_safe.py
sudo cp nrf24-boot-off.service /etc/systemd/system/ && sudo systemctl enable nrf24-boot-off
sudo nrf24_safe.py check
```

## Problems I hit and how they were fixed

| Problem | Fix |
|---|---|
| Risk of keying the PA with no antenna | Arm/disarm state file, boot-time disarm, auto-disarm on repeated missing ACKs |
| Auto-ACK makes a "receiver" transmit too | ACK replies disabled while disarmed |
| 3.3 V pin shared with the OLED, PA+LNA draws current spikes | Option to feed it from the 5 V pin through an AMS1117 adapter |
| OLED and RTC on I2C had to keep working | Verified both still fine after the SPI3 overlay was enabled |

Next step: links to two Arduino Nano boards with their own NRF24 modules.

Part of my [Orange Pi 4 Pro homelab](https://github.com/mahimaransara/orangepi-4-pro-homelab).
