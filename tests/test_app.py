import math
import sys
import unittest
from pathlib import Path

# The server's Python files live in the PIserver sub-folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "PIserver"))

from app import (
    MOTION_FREQUENCY_DECIMALS,
    create_app,
    format_motion_frequency,
    motion_frequency_hz,
)
from pico import MAX_TIMER_PERIOD_US, MIN_TIMER_PERIOD_US
from hardware import INPUT_PINS, OUTPUT_PINS

PICO_PWM_FREQUENCY = 20_000


class FakeHardware:
    def __init__(self):
        self.outputs = {pin: False for pin in OUTPUT_PINS}
        self.inputs = {pin: False for pin in INPUT_PINS}
        self.frequency_hz = PICO_PWM_FREQUENCY
        self.direction = "increment"
        self.paused = False
        self.period_us = 1000

    def get_state(self):
        return {
            "outputs": self.outputs.copy(),
            "inputs": self.inputs.copy(),
            "pwm": {
                "frequency_hz": self.frequency_hz,
                "dead_time_ns": 1_000,
                "direction": self.direction,
                "paused": self.paused,
                "period_us": self.period_us,
                "pointers": [0, 341, 683, 256],
                "absolute_position": 32768,
            },
        }

    def set_output(self, pin, value):
        self.outputs[pin] = value

    def set_pwm_settings(self, direction, paused, period_us):
        self.direction = direction
        self.paused = paused
        self.period_us = period_us


class GpioPwmApiTests(unittest.TestCase):
    def setUp(self):
        self.hardware = FakeHardware()
        self.app = create_app(self.hardware)
        self.client = self.app.test_client()
        self.headers = {
            "X-CSRF-Token": self.app.config["CSRF_TOKEN"],
        }

    def test_reads_gpio_and_pwm_state(self):
        response = self.client.get("/api/state")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json["pwm"]["frequency_hz"],
            PICO_PWM_FREQUENCY,
        )
        self.assertEqual(response.json["pwm"]["absolute_position"], 32768)
        self.assertEqual(response.json["pwm"]["dead_time_ns"], 1_000)
        self.assertEqual(response.json["pwm"]["period_us"], 1000)
        self.assertIn("17", response.json["outputs"])

    def test_serves_dashboard(self):
        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn(b"GPIO and 4-channel PWM", response.data)
        self.assertIn(b"data-waveform=\"direction\"", response.data)
        self.assertIn(b"data-waveform=\"paused\"", response.data)
        self.assertIn(b"data-waveform=\"motion-frequency\"", response.data)
        self.assertIn(b"Stop motion", response.data)
        self.assertIn(b"Motion frequency (Hz)", response.data)
        self.assertIn(b"Absolute position", response.data)
        self.assertIn(b"data-absolute-position", response.data)
        self.assertIn(b'min="0.9765" max="97.6563"', response.data)
        self.assertIn(b'step="0.0001" value="0.9766"', response.data)
        # Four GPIO output switches and the "Stop motion" switch.
        self.assertEqual(
            response.data.count(b'type="checkbox" role="switch"'),
            len(OUTPUT_PINS) + 1,
        )
        # The PWM frequency is shown in the read-only section; it cannot be set.
        page = response.data.decode()
        read_only = page.split('<h2 id="read-only-heading">Read-only values</h2>')
        self.assertEqual(len(read_only), 2)
        read_only_section = read_only[1].split("</section>")[0]
        self.assertIn(
            '<output id="pwm-frequency" data-pwm-frequency>',
            read_only_section,
        )
        self.assertNotIn("<input", read_only_section)
        self.assertEqual(page.count("data-pwm-frequency"), 2)
        self.assertIn(
            '<output id="dead-time" data-dead-time>',
            read_only_section,
        )
        self.assertIn("DEAD_TIME_NS", read_only_section)
        self.assertNotIn(b"/api/pwm/frequency", response.data)
        self.assertNotIn(b"data-apply-pwm-frequency", response.data)
        # Duty cycles are not shown on the dashboard.
        self.assertNotIn(b"duty cycle", response.data)
        self.assertNotIn(b"pwm-value-", response.data)
        self.assertNotIn(b"duty_percent", response.data)

    def test_motion_frequency_round_trip_keeps_every_period(self):
        # The dashboard shows 1e6 / (1024 * period_us) with
        # MOTION_FREQUENCY_DECIMALS places and sends back
        # Math.round(1e6 / (1024 * shown)). JavaScript's toFixed rounds ties
        # up, Python's format rounds them to even: check both.
        scale = 10 ** MOTION_FREQUENCY_DECIMALS
        for period_us in range(MIN_TIMER_PERIOD_US, MAX_TIMER_PERIOD_US + 1):
            frequency = motion_frequency_hz(period_us)
            for shown in (
                float(format_motion_frequency(frequency)),
                math.floor(frequency * scale + 0.5) / scale,
            ):
                self.assertEqual(
                    round(1_000_000 / (1024 * shown)),
                    period_us,
                    (period_us, shown),
                )
                self.assertGreaterEqual(shown, 0.9765)
                self.assertLessEqual(shown, 97.6563)

    def test_sets_allowed_gpio_output(self):
        response = self.client.post(
            "/api/gpio/17",
            json={"value": True},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.hardware.outputs[17])

    def test_rejects_input_or_unknown_gpio_write(self):
        response = self.client.post(
            "/api/gpio/24",
            json={"value": True},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(any(self.hardware.outputs.values()))

    def test_requires_csrf_token_for_writes(self):
        response = self.client.post(
            "/api/gpio/17",
            json={"value": True},
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.hardware.outputs[17])

    def test_has_no_pwm_frequency_endpoint(self):
        response = self.client.post(
            "/api/pwm/frequency",
            json={"frequency_hz": 50_000},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.hardware.frequency_hz, PICO_PWM_FREQUENCY)

    def test_sets_and_validates_pwm_timer_settings(self):
        response = self.client.post(
            "/api/pwm/settings",
            json={
                "direction": "decrement",
                "paused": True,
                "period_us": 250,
            },
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.hardware.direction, "decrement")
        self.assertTrue(self.hardware.paused)
        self.assertEqual(self.hardware.period_us, 250)

        for settings in (
            {"direction": "sideways", "paused": False, "period_us": 250},
            {"direction": "increment", "paused": 0, "period_us": 250},
            {"direction": "increment", "paused": False, "period_us": 9},
            {"direction": "increment", "paused": False, "period_us": 1001},
        ):
            with self.subTest(settings=settings):
                invalid = self.client.post(
                    "/api/pwm/settings",
                    json=settings,
                    headers=self.headers,
                )
                self.assertEqual(invalid.status_code, 400)

    def test_accepts_requests_from_other_lan_hosts(self):
        page_response = self.client.get(
            "/",
            headers={"Host": "192.168.1.20:8000"},
        )
        state_response = self.client.get(
            "/api/state",
            headers={"Origin": "http://192.168.1.20:8000"},
        )
        write_response = self.client.post(
            "/api/gpio/17",
            json={"value": True},
            headers={
                **self.headers,
                "Host": "192.168.1.20:8000",
                "Origin": "http://192.168.1.20:8000",
            },
        )

        self.assertEqual(page_response.status_code, 200)
        self.assertEqual(state_response.status_code, 200)
        self.assertEqual(write_response.status_code, 200)
        self.assertTrue(self.hardware.outputs[17])


if __name__ == "__main__":
    unittest.main()
