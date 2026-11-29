# Raspberry Pi GPIO and RP2040 PWM web control

The Flask web server runs on a Raspberry Pi 4 Model B. A Raspberry Pi Pico or
other RP2040 board connected by USB generates three independent hardware-PWM
outputs and accepts commands from the server over USB serial.

## Hardware and channels

- RP2040 PWM channels use GPIO 0, GPIO 2, and GPIO 4 on the Pico.
- These pins use separate PWM slices, configured to the same frequency by one
  shared setting.
- All channels share a PWM frequency from 20 kHz to 122 kHz (default 40 kHz).
- The PWM counter runs from the 125 MHz RP2040 system clock, which the
  firmware sets at startup. Frequency × duty-cycle steps = 125 MHz, so the
  maximum of 122.07 kHz (125 MHz / 1024) gives exactly 10-bit resolution.
  Lower frequencies have more counter steps, but the waveform uses 10-bit
  levels at every frequency.
- The PWM pins output 3.3V logic only. Use appropriate external drivers for
  motors, relays, LED strips, or other loads; do not drive loads directly from
  the Pico pins.
- Raspberry Pi GPIO outputs: BCM 17, 18, 22, and 23.
- Raspberry Pi GPIO inputs: BCM 24 and 27, configured with `pull_up=False`.
  Connect only 3.3V-compatible signals.
- The web server explicitly uses the local Raspberry Pi 4 `gpiochip0` for
  these GPIOs. The connected Pi Zero does not provide these GPIO inputs or
  outputs to this server.

Connect the RP2040 to the Pi by USB. Connect the RP2040 ground to the ground
of any externally powered load/driver.

## Waveform

- The RP2040 holds a 1024-entry table containing exactly one sine cycle. Its
  values are 10-bit PWM levels (duty = level / 1024) from 21 to 1003, which is
  2.05–97.95% duty cycle, so the outputs never reach 0% or 100%. At startup the
  firmware converts each level to the `duty_u16` value that MicroPython turns
  into exactly that level at 10-bit resolution.
- Each channel reads the table through its own pointer. The pointers start at
  0, 341, and 683, so the three channels are 120° apart.
- A timer steps all pointers together, forward (increment) or backward
  (decrement), wrapping at the end of the table. The step period is 10 µs to
  1 ms (default 1 ms). The dashboard shows it as a motion frequency, one full
  sine cycle per 1024 steps: 0.98 Hz to 97.66 Hz.
- The steps come from a MicroPython software timer, so short step periods may
  not be reached exactly. Measure the output if the timing matters.
- A 16-bit absolute position starts at 32768 and advances or decrements with
  each table step, wrapping from 65535 to 0 or from 0 to 65535.
- When the RP2040 starts, the waveform runs forward at the default settings.
- Pausing motion from the dashboard, or stopping the web server (which sends
  `STOP`), freezes the waveform. Each output stays at its last value within
  2–98%.

## Flash the RP2040

1. Install MicroPython firmware for the RP2040 board.
2. Copy `rp2040/main.py` onto the board as its root-level `main.py` (for example
   with Thonny), then reboot it. Repeat this whenever `rp2040/main.py`
   changes; the board keeps running its old copy until then.
3. Connect the board to the Pi by USB. The server defaults to
   `/dev/ttyACM0`; set `PWM_SERIAL_PORT` if the device appears elsewhere.

## Install and run the web server

From this directory:

```sh
sudo apt install python3-lgpio
python3 -m venv --system-site-packages .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python run.py
```

GPIO Zero uses the system `lgpio` package to access the Pi 4's local
`gpiochip0`. The `--system-site-packages` option makes that OS-installed
package available inside the virtual environment. If `.venv` already exists,
recreate it with this option and reinstall the requirements before starting
the server.

Open <http://127.0.0.1:8000> on the Pi. To connect another computer directly
to the Pi with an Ethernet cable, you can use the Pi's mDNS hostname instead
of typing its IP address. On the Pi, run `hostname` to see its hostname, then
try `http://<hostname>.local:8000` in the other computer's browser (for
example, `http://raspberrypi.local:8000`). This uses mDNS name resolution and
does not require a separate DNS server. Raspberry Pi OS normally supports
mDNS; if needed, install its responder with `sudo apt install avahi-daemon`.

If the Pi and computer are connected directly with no router or DHCP server,
they still need IP addresses: mDNS provides a name for an address, but does
not assign one. If both wired adapters support automatic link-local IPv4
addressing, leave them set to automatic and use the `.local` URL above. If
that does not work, configure static addresses on both adapters; for example,
set the Pi to `192.168.50.1` and the computer to `192.168.50.2`, both with
subnet mask `255.255.255.0`. No gateway or DNS setting is needed for this
direct connection. Use this example subnet only if it does not conflict with
another network connected to either computer.

Start the server on the Pi with `python run.py` from this directory. It
listens on all IPv4 network interfaces, including Ethernet. If a firewall is
enabled on the Pi, allow incoming TCP connections on port `8000` from the
connected computer.

Authentication is not required, so anyone who can reach the server can view
its status and control its GPIO/PWM outputs. Keep it on a trusted LAN and do
not expose it to the internet.

This project and `PIclient/piclient/sentinel.py` use overlapping Raspberry Pi
GPIO pins. Do not run both programs at the same time.

## Start at boot with systemd

`piserver.service` runs the server as a systemd service. Before installing it,
edit `User=` to your login name on the Pi, and check that `WorkingDirectory=`
and `ExecStart=` point to this directory and its `.venv`. The user must be in
the `gpio` and `dialout` groups.

```sh
sudo cp piserver.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now piserver
journalctl -u piserver -f
```

The service stops the server with `SIGINT`, so the shutdown cleanup runs: the
GPIO outputs are switched off and the RP2040 waveform is frozen at its last
values.

If the RP2040 is not connected when the server starts, the server keeps
running without PWM and shows a warning on the dashboard. It does not
reconnect on its own: connect the board, then run
`sudo systemctl restart piserver`.

## Tests

The tests use fake GPIO and serial hardware and do not require a Raspberry Pi
or RP2040:

```sh
python -m unittest discover -s tests
```
