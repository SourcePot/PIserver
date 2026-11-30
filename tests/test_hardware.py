import json
import sys
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

# The server's Python files live in the PIserver sub-folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "PIserver"))

from hardware import (
    GpioPwmController,
    HardwareError,
    INPUT_PINS,
    OUTPUT_PINS,
)
from hardware_errors import PicoCommandRejected
from pico import PWM_CHANNELS


PICO_PWM_FREQUENCY = 20_000


class FakeDevice:
    def __init__(self, pin, initial_value=False, pull_up=None, pin_factory=None):
        self.pin = pin
        self.value = initial_value
        self.pin_factory = pin_factory
        self.closed = False

    def off(self):
        self.value = False

    def close(self):
        self.closed = True


class FakeLGPIOFactory:
    instances = []

    def __init__(self, chip):
        self.chip = chip
        self.closed = False
        self.instances.append(self)

    def close(self):
        self.closed = True


class FakePicoSerial:
    instances = []

    def __init__(self, port, **kwargs):
        self.port = port
        self.channels = [
            {"frequency_hz": PICO_PWM_FREQUENCY}
            for _ in PWM_CHANNELS
        ]
        self.direction = "increment"
        self.paused = False
        self.period_us = 1000
        self.pointers = [0, 341, 683, 256]
        self.absolute_position = 32768
        self.response = b""
        self.closed = False
        self.dead_time_ns = 1_000
        self.unplugged = False
        self.reject_config = False
        self.firmware_error = None
        self.commands = []
        self.instances.append(self)

    def write(self, payload):
        if self.unplugged:
            raise OSError("device disconnected")
        parts = payload.decode("ascii").strip().split()
        self.commands.append(parts)
        if self.firmware_error is not None:
            self.response = f"ERR {self.firmware_error}\n".encode()
        elif parts == ["GET"]:
            self.response = json.dumps(
                {
                    "channels": self.channels,
                    "dead_time_ns": self.dead_time_ns,
                    "direction": self.direction,
                    "paused": self.paused,
                    "period_us": self.period_us,
                    "pointers": self.pointers,
                    "absolute_position": self.absolute_position,
                }
            ).encode() + b"\n"
        elif len(parts) == 4 and parts[0] == "CONFIG" and self.reject_config:
            self.response = b"ERR invalid waveform configuration\n"
        elif len(parts) == 4 and parts[0] == "CONFIG":
            self.direction = "increment" if parts[1] == "INC" else "decrement"
            self.paused = parts[2] == "1"
            self.period_us = int(parts[3])
            self.response = b"OK\n"
        elif parts == ["STOP"]:
            self.paused = True
            self.response = b"OK\n"
        return len(payload)

    def flush(self):
        pass

    def reset_input_buffer(self):
        self.response = b""

    def readline(self):
        response = self.response
        self.response = b""
        return response

    def close(self):
        self.closed = True


class HardwareAdapterTests(unittest.TestCase):
    def setUp(self):
        FakePicoSerial.instances.clear()
        FakeLGPIOFactory.instances.clear()

    def gpio_modules(self, input_device=FakeDevice, output_device=FakeDevice):
        fake_gpiozero = types.ModuleType("gpiozero")
        fake_gpiozero.__path__ = []
        fake_gpiozero.DigitalInputDevice = input_device
        fake_gpiozero.DigitalOutputDevice = output_device

        fake_pins = types.ModuleType("gpiozero.pins")
        fake_pins.__path__ = []
        fake_lgpio = types.ModuleType("gpiozero.pins.lgpio")
        fake_lgpio.LGPIOFactory = FakeLGPIOFactory

        return {
            "gpiozero": fake_gpiozero,
            "gpiozero.pins": fake_pins,
            "gpiozero.pins.lgpio": fake_lgpio,
        }

    def test_initializes_gpio_and_reads_shared_pwm_frequency(self):
        fake_serial = types.ModuleType("serial")
        fake_serial.Serial = FakePicoSerial

        modules = {**self.gpio_modules(), "serial": fake_serial}
        with patch.dict(sys.modules, modules):
            controller = GpioPwmController(pwm_serial_port="/dev/fake-pico")
            controller.set_output(17, True)
            controller.set_pwm_settings("decrement", True, 250)

            state = controller.get_state()
            self.assertEqual(set(state["outputs"]), set(OUTPUT_PINS))
            self.assertEqual(set(state["inputs"]), set(INPUT_PINS))
            self.assertEqual(state["pwm"]["frequency_hz"], PICO_PWM_FREQUENCY)
            self.assertNotIn("channels", state["pwm"])
            self.assertEqual(state["pwm"]["direction"], "decrement")
            self.assertTrue(state["pwm"]["paused"])
            self.assertEqual(state["pwm"]["period_us"], 250)
            self.assertEqual(state["pwm"]["absolute_position"], 32768)
            gpio_factory = FakeLGPIOFactory.instances[0]
            self.assertEqual(gpio_factory.chip, 0)
            self.assertTrue(
                all(
                    device.pin_factory is gpio_factory
                    for device in (
                        *controller._outputs.values(),
                        *controller._inputs.values(),
                    )
                )
            )
            self.assertTrue(state["outputs"][17])

            serial = FakePicoSerial.instances[0]
            controller.close()

        self.assertTrue(serial.closed)
        self.assertTrue(gpio_factory.closed)
        self.assertTrue(serial.paused)

    def test_keeps_pwm_available_when_gpio_initialization_fails(self):
        class UnavailableInputDevice:
            def __init__(self, pin, pull_up=None, pin_factory=None):
                raise OSError("GPIO chip is unavailable")

        fake_serial = types.ModuleType("serial")
        fake_serial.Serial = FakePicoSerial

        with self.assertLogs("hardware", level="WARNING") as captured:
            with patch.dict(
                sys.modules,
                {
                    **self.gpio_modules(
                        input_device=UnavailableInputDevice,
                    ),
                    "serial": fake_serial,
                },
            ):
                controller = GpioPwmController(
                    pwm_serial_port="/dev/fake-pico"
                )

        self.assertIn("GPIO unavailable", captured.output[0])
        state = controller.get_state()
        self.assertFalse(state["gpio_available"])
        self.assertTrue(state["pwm_available"])
        self.assertEqual(state["outputs"], {})
        self.assertEqual(state["pwm"]["frequency_hz"], PICO_PWM_FREQUENCY)
        with self.assertRaises(HardwareError):
            controller.set_output(17, True)
        controller.set_pwm_settings("increment", False, 500)
        controller.close()
        self.assertTrue(FakePicoSerial.instances[0].closed)

    def test_has_no_way_to_set_pwm_frequency(self):
        fake_serial = types.ModuleType("serial")
        fake_serial.Serial = FakePicoSerial

        with patch.dict(
            sys.modules,
            {**self.gpio_modules(), "serial": fake_serial},
        ):
            controller = GpioPwmController(pwm_serial_port="/dev/fake-pico")

        self.assertFalse(hasattr(controller, "set_pwm_frequency"))
        self.assertFalse(hasattr(controller._pwm, "set_frequency"))
        controller.close()

    def fake_serial_module(self, serial_class=FakePicoSerial):
        fake_serial = types.ModuleType("serial")
        fake_serial.Serial = serial_class
        return {**self.gpio_modules(), "serial": fake_serial}

    def test_reads_dead_time(self):
        with patch.dict(sys.modules, self.fake_serial_module()):
            controller = GpioPwmController(
                pwm_serial_port="/dev/fake-pico",
                pwm_reconnect_interval=None,
            )

        state = controller.get_state()
        self.assertEqual(state["pwm"]["dead_time_ns"], 1_000)
        controller.close()

    def test_treats_invalid_frequency_or_dead_time_data_as_unavailable(self):
        def missing_frequency(serial):
            del serial.channels[2]["frequency_hz"]

        def missing_dead_time(serial):
            serial.dead_time_ns = None

        for change, message in (
            (missing_frequency, "invalid PWM values"),
            (missing_dead_time, "invalid dead time"),
        ):
            with self.subTest(message=message):
                FakePicoSerial.instances.clear()
                with patch.dict(sys.modules, self.fake_serial_module()):
                    controller = GpioPwmController(
                        pwm_serial_port="/dev/fake-pico",
                        pwm_reconnect_interval=None,
                    )
                change(FakePicoSerial.instances[0])
                with self.assertLogs("hardware", level="WARNING"):
                    state = controller.get_state()
                self.assertFalse(state["pwm_available"])
                self.assertIsNone(state["pwm"]["dead_time_ns"])
                self.assertIn(message, state["warnings"][0])
                controller.close()

    def test_rejects_mismatched_pwm_frequencies_from_rp2040(self):
        with patch.dict(sys.modules, self.fake_serial_module()):
            controller = GpioPwmController(
                pwm_serial_port="/dev/fake-pico",
                pwm_reconnect_interval=None,
            )

        FakePicoSerial.instances[0].channels[1]["frequency_hz"] = 30_000
        with self.assertLogs("hardware", level="WARNING"):
            state = controller.get_state()
        self.assertFalse(state["pwm_available"])
        self.assertIn("mismatched PWM frequencies", state["warnings"][0])
        self.assertEqual(set(state["outputs"]), set(OUTPUT_PINS))
        controller.close()

    def test_reports_lost_rp2040_and_reconnects(self):
        with patch.dict(sys.modules, self.fake_serial_module()):
            controller = GpioPwmController(
                pwm_serial_port="/dev/fake-pico",
                pwm_reconnect_interval=None,
            )
            first = FakePicoSerial.instances[0]
            first.unplugged = True

            with self.assertLogs("hardware", level="WARNING") as captured:
                state = controller.get_state()
            self.assertIn("connection lost", captured.output[0])
            # GPIO keeps working while the RP2040 is gone.
            self.assertEqual(set(state["outputs"]), set(OUTPUT_PINS))
            self.assertFalse(state["pwm_available"])
            self.assertIsNone(state["pwm"]["frequency_hz"])
            self.assertIn("reconnecting automatically", state["warnings"][0])
            self.assertTrue(first.closed)
            with self.assertRaises(HardwareError):
                controller.set_pwm_settings("increment", False, 500)

            with self.assertLogs("hardware", level="WARNING") as captured:
                self.assertTrue(controller.reconnect_pwm())
            self.assertIn("connected on /dev/fake-pico", captured.output[0])

            state = controller.get_state()
            self.assertTrue(state["pwm_available"])
            self.assertEqual(state["warnings"], [])
            self.assertEqual(state["pwm"]["frequency_hz"], PICO_PWM_FREQUENCY)
            self.assertEqual(len(FakePicoSerial.instances), 2)
            controller.close()
        self.assertTrue(FakePicoSerial.instances[1].closed)

    def test_drops_connection_when_a_setting_cannot_be_sent(self):
        with patch.dict(sys.modules, self.fake_serial_module()):
            controller = GpioPwmController(
                pwm_serial_port="/dev/fake-pico",
                pwm_reconnect_interval=None,
            )
        FakePicoSerial.instances[0].unplugged = True

        with self.assertLogs("hardware", level="WARNING"):
            with self.assertRaises(HardwareError):
                controller.set_pwm_settings("increment", False, 500)
        self.assertFalse(controller.get_state()["pwm_available"])
        controller.close()

    def test_keeps_connection_when_rp2040_rejects_a_command(self):
        with patch.dict(sys.modules, self.fake_serial_module()):
            controller = GpioPwmController(
                pwm_serial_port="/dev/fake-pico",
                pwm_reconnect_interval=None,
            )
        serial = FakePicoSerial.instances[0]
        serial.reject_config = True

        with self.assertRaises(PicoCommandRejected):
            controller.set_pwm_settings("increment", False, 500)
        self.assertFalse(serial.closed)
        self.assertTrue(controller.get_state()["pwm_available"])
        controller.close()

    def test_shows_firmware_setting_error_without_retrying(self):
        error = (
            "invalid setting in RP2040/main.py: DEAD_TIME_NS is 50; it must "
            "be a whole number of at least 100 ns"
        )

        class MisconfiguredPico(FakePicoSerial):
            def __init__(self, port, **kwargs):
                super().__init__(port, **kwargs)
                self.firmware_error = error

        with patch.dict(sys.modules, self.fake_serial_module(MisconfiguredPico)):
            with self.assertLogs("hardware", level="WARNING") as captured:
                controller = GpioPwmController(
                    pwm_serial_port="/dev/fake-pico",
                    pwm_reconnect_interval=None,
                )

        serial = FakePicoSerial.instances[0]
        self.assertEqual(serial.commands, [["GET"]])
        self.assertTrue(serial.closed)
        self.assertIn(f"RP2040 error: {error}", captured.output[0])
        state = controller.get_state()
        self.assertFalse(state["pwm_available"])
        self.assertIn(f"RP2040 error: {error}", state["warnings"][0])
        self.assertEqual(set(state["outputs"]), set(OUTPUT_PINS))
        controller.close()

    def test_connects_when_rp2040_appears_after_startup(self):
        attempts = []

        def late_serial(port, **kwargs):
            attempts.append(port)
            if len(attempts) == 1:
                raise OSError("RP2040 serial device is missing")
            return FakePicoSerial(port, **kwargs)

        with patch.dict(sys.modules, self.fake_serial_module(late_serial)):
            with self.assertLogs("hardware", level="WARNING"):
                controller = GpioPwmController(
                    pwm_serial_port="/dev/fake-pico",
                    pwm_reconnect_interval=None,
                )
            self.assertFalse(controller.get_state()["pwm_available"])

            with self.assertLogs("hardware", level="WARNING"):
                self.assertTrue(controller.reconnect_pwm())
        self.assertTrue(controller.get_state()["pwm_available"])
        controller.close()

    def test_background_thread_reconnects_automatically(self):
        attempts = []

        def late_serial(port, **kwargs):
            attempts.append(port)
            if len(attempts) < 3:
                raise OSError("RP2040 serial device is missing")
            return FakePicoSerial(port, **kwargs)

        with patch.dict(sys.modules, self.fake_serial_module(late_serial)):
            with self.assertLogs("hardware", level="WARNING"):
                controller = GpioPwmController(
                    pwm_serial_port="/dev/fake-pico",
                    pwm_reconnect_interval=0.01,
                )
                deadline = time.monotonic() + 2
                while (
                    not controller.get_state()["pwm_available"]
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.01)

            self.assertTrue(controller.get_state()["pwm_available"])
            self.assertGreaterEqual(len(attempts), 3)
            controller.close()
        self.assertFalse(controller._reconnector.is_alive())

    def test_keeps_gpio_available_when_rp2040_is_missing(self):
        class MissingSerial:
            def __init__(self, port, **kwargs):
                raise OSError("RP2040 serial device is missing")

        fake_serial = types.ModuleType("serial")
        fake_serial.Serial = MissingSerial

        with self.assertLogs("hardware", level="WARNING") as captured:
            with patch.dict(
                sys.modules,
                {**self.gpio_modules(), "serial": fake_serial},
            ):
                controller = GpioPwmController(
                    pwm_serial_port="/dev/missing-pico"
                )

        self.assertIn("RP2040 PWM unavailable", captured.output[0])
        state = controller.get_state()
        self.assertTrue(state["gpio_available"])
        self.assertFalse(state["pwm_available"])
        self.assertEqual(set(state["outputs"]), set(OUTPUT_PINS))
        self.assertIsNone(state["pwm"]["frequency_hz"])
        with self.assertRaises(HardwareError):
            controller.set_pwm_settings("increment", False, 500)
        controller.close()


if __name__ == "__main__":
    unittest.main()
