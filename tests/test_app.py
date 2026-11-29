import unittest

from app import create_app
from hardware import INPUT_PINS, OUTPUT_PINS
from pico import DEFAULT_PWM_FREQUENCY, PWM_CHANNELS


class FakeHardware:
    def __init__(self):
        self.outputs = {pin: False for pin in OUTPUT_PINS}
        self.inputs = {pin: False for pin in INPUT_PINS}
        self.channels = {
            channel: {
                "duty_percent": 0.0,
            }
            for channel in PWM_CHANNELS
        }
        self.frequency_hz = DEFAULT_PWM_FREQUENCY
        self.direction = "increment"
        self.paused = False
        self.period_us = 1000

    def get_state(self):
        return {
            "outputs": self.outputs.copy(),
            "inputs": self.inputs.copy(),
            "pwm": {
                "channels": {
                    channel: {
                        **values,
                        "frequency_hz": self.frequency_hz,
                    }
                    for channel, values in self.channels.items()
                },
                "frequency_hz": self.frequency_hz,
                "direction": self.direction,
                "paused": self.paused,
                "period_us": self.period_us,
                "pointers": [0, 341, 683],
                "absolute_position": 32768,
            },
        }

    def set_output(self, pin, value):
        self.outputs[pin] = value

    def set_pwm_frequency(self, frequency_hz):
        self.frequency_hz = frequency_hz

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
            response.json["pwm"]["channels"]["0"]["duty_percent"],
            0.0,
        )
        self.assertEqual(
            response.json["pwm"]["frequency_hz"],
            DEFAULT_PWM_FREQUENCY,
        )
        self.assertEqual(response.json["pwm"]["absolute_position"], 32768)
        self.assertEqual(response.json["pwm"]["period_us"], 1000)
        self.assertIn("17", response.json["outputs"])

    def test_serves_dashboard_with_all_pwm_channels(self):
        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn(b"GPIO and 3-channel PWM", response.data)
        self.assertIn(b"data-waveform=\"direction\"", response.data)
        self.assertIn(b"data-waveform=\"paused\"", response.data)
        self.assertIn(b"data-waveform=\"motion-frequency\"", response.data)
        self.assertIn(b"Stop motion", response.data)
        self.assertIn(b"Motion frequency (Hz)", response.data)
        self.assertIn(b"Absolute position", response.data)
        self.assertIn(b"data-absolute-position", response.data)
        self.assertIn(b'min="0.98" max="97.66"', response.data)
        self.assertIn(b'step="0.01" value="0.98"', response.data)
        self.assertEqual(response.data.count(b'role="switch"'), 2)
        self.assertIn(b"data-pwm-frequency", response.data)
        self.assertIn(b"PWM frequency (kHz)", response.data)
        self.assertIn(b'min="20" max="100" step="1"', response.data)
        self.assertIn(b'value="40" data-pwm-frequency', response.data)
        for channel in PWM_CHANNELS:
            self.assertIn(f'id="pwm-value-{channel}"'.encode(), response.data)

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
            "/api/pwm/frequency",
            json={"frequency_hz": 1000},
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.hardware.frequency_hz, DEFAULT_PWM_FREQUENCY)

    def test_sets_one_shared_frequency_for_all_pwm_channels(self):
        response = self.client.post(
            "/api/pwm/frequency",
            json={"frequency_hz": 20_000},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.hardware.frequency_hz, 20_000)
        self.assertTrue(
            all(
                channel["frequency_hz"] == 20_000
                for channel in self.hardware.get_state()["pwm"]["channels"].values()
            )
        )
        self.assertTrue(
            all(channel["duty_percent"] == 0.0 for channel in self.hardware.channels.values())
        )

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

    def test_accepts_frequency_limits(self):
        for frequency in (20_000, 100_000, 122_000, 122_070):
            with self.subTest(frequency=frequency):
                response = self.client.post(
                    "/api/pwm/frequency",
                    json={"frequency_hz": frequency},
                    headers=self.headers,
                )
                self.assertEqual(response.status_code, 200)

    def test_rejects_invalid_pwm_frequency(self):
        for payload in (
            {"frequency_hz": 122_071},
            {"frequency_hz": 19_999},
            {"frequency_hz": True},
        ):
            with self.subTest(payload=payload):
                response = self.client.post(
                    "/api/pwm/frequency",
                    json=payload,
                    headers=self.headers,
                )
                self.assertEqual(response.status_code, 400)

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
