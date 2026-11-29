import json
import sys
import types
import unittest
from unittest.mock import patch

from hardware import (
    GpioPwmController,
    HardwareError,
    INPUT_PINS,
    OUTPUT_PINS,
)
from pico import DEFAULT_PWM_FREQUENCY, PWM_CHANNELS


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
            {"frequency_hz": DEFAULT_PWM_FREQUENCY, "duty_u16": 0}
            for _ in PWM_CHANNELS
        ]
        self.direction = "increment"
        self.paused = False
        self.period_us = 1000
        self.pointers = [0, 341, 683]
        self.absolute_position = 32768
        self.response = b""
        self.closed = False
        self.instances.append(self)

    def write(self, payload):
        parts = payload.decode("ascii").strip().split()
        if parts == ["GET"]:
            self.response = json.dumps(
                {
                    "channels": self.channels,
                    "direction": self.direction,
                    "paused": self.paused,
                    "period_us": self.period_us,
                    "pointers": self.pointers,
                    "absolute_position": self.absolute_position,
                }
            ).encode() + b"\n"
        elif len(parts) == 2 and parts[0] == "FREQ":
            frequency = int(parts[1])
            for channel in self.channels:
                channel["frequency_hz"] = frequency
            self.response = b"OK\n"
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

    def test_initializes_gpio_and_sets_one_shared_pwm_frequency(self):
        fake_serial = types.ModuleType("serial")
        fake_serial.Serial = FakePicoSerial

        modules = {**self.gpio_modules(), "serial": fake_serial}
        with patch.dict(sys.modules, modules):
            controller = GpioPwmController(pwm_serial_port="/dev/fake-pico")
            controller.set_output(17, True)
            controller.set_pwm_frequency(20_000)
            controller.set_pwm_settings("decrement", True, 250)

            state = controller.get_state()
            self.assertEqual(set(state["outputs"]), set(OUTPUT_PINS))
            self.assertEqual(set(state["inputs"]), set(INPUT_PINS))
            self.assertEqual(set(state["pwm"]["channels"]), set(PWM_CHANNELS))
            self.assertEqual(state["pwm"]["frequency_hz"], 20_000)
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
            self.assertEqual(
                {
                    values["frequency_hz"]
                    for values in state["pwm"]["channels"].values()
                },
                {20_000},
            )

            serial = FakePicoSerial.instances[0]
            for channel, duty in zip(serial.channels, (1311, 32768, 64224)):
                channel["duty_u16"] = duty
            controller.close()

        self.assertTrue(serial.closed)
        self.assertTrue(gpio_factory.closed)
        self.assertEqual(
            [c["duty_u16"] for c in serial.channels],
            [1311, 32768, 64224],
        )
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
        self.assertEqual(set(state["pwm"]["channels"]), set(PWM_CHANNELS))
        with self.assertRaises(HardwareError):
            controller.set_output(17, True)
        controller.set_pwm_frequency(20_000)
        controller.close()
        self.assertTrue(FakePicoSerial.instances[0].closed)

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
        self.assertEqual(state["pwm"]["channels"], {})
        with self.assertRaises(HardwareError):
            controller.set_pwm_frequency(1000)
        controller.close()


if __name__ == "__main__":
    unittest.main()
