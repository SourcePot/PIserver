import importlib.util
import json
import math
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


class FakePin:
    def __init__(self, gpio):
        self.gpio = gpio


class FakePwm:
    def __init__(self, pin):
        self.pin = pin
        self.frequency = 0
        self.duty = 0

    def freq(self, value=None):
        if value is not None:
            self.frequency = value
        return self.frequency

    def duty_u16(self, value=None):
        if value is not None:
            self.duty = value
        return self.duty


class FakeTimer:
    PERIODIC = 1

    def __init__(self, timer_id):
        self.timer_id = timer_id
        self.active = False
        self.callback = None
        self.period = None

    def init(self, *, freq, mode, callback):
        self.frequency = freq
        self.mode = mode
        self.callback = callback
        self.active = True

    def deinit(self):
        self.active = False

    def fire(self):
        if self.active:
            self.callback(self)


class Rp2040FirmwareTests(unittest.TestCase):
    def setUp(self):
        fake_machine = types.ModuleType("machine")
        fake_machine.Pin = FakePin
        fake_machine.PWM = FakePwm
        fake_machine.Timer = FakeTimer
        spec = importlib.util.spec_from_file_location(
            "rp2040_main",
            Path(__file__).parents[1] / "rp2040" / "main.py",
        )
        self.firmware = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"machine": fake_machine}):
            spec.loader.exec_module(self.firmware)
        self.outputs = self.firmware.create_outputs()
        self.waveform = self.firmware.WaveformController(
            self.outputs,
            timer_class=FakeTimer,
        )

    def test_sets_one_shared_frequency_for_all_pwm_channels(self):
        response = self.firmware.handle_command(
            "FREQ 20000",
            self.outputs,
            self.waveform,
        )

        self.assertEqual(response, "OK")
        self.assertEqual([output.pin.gpio for output in self.outputs], [0, 2, 4])
        self.assertEqual([output.freq() for output in self.outputs], [20_000] * 3)

    def test_reports_state_and_rejects_out_of_range_frequency(self):
        state = json.loads(
            self.firmware.handle_command("GET", self.outputs, self.waveform)
        )

        self.assertEqual(len(state["channels"]), 3)
        self.assertEqual(state["pointers"], [0, 341, 683])
        self.assertEqual(state["absolute_position"], 32768)
        self.assertEqual(
            state["period_us"],
            self.firmware.DEFAULT_TIMER_PERIOD_US,
        )
        self.assertEqual(
            [channel["frequency_hz"] for channel in state["channels"]],
            [self.firmware.DEFAULT_PWM_FREQUENCY] * 3,
        )
        with self.assertRaises(ValueError):
            self.firmware.handle_command(
                "FREQ 122071",
                self.outputs,
                self.waveform,
            )
        with self.assertRaises(ValueError):
            self.firmware.handle_command(
                "FREQ 19999",
                self.outputs,
                self.waveform,
            )

    def test_builds_1024_entry_single_cycle_sine_table(self):
        table = self.firmware.SINE_TABLE

        self.assertEqual(len(table), 1024)
        for index in (0, 1, 341, 683, 1023):
            expected = round(
                512 + 491 * math.sin(index * 2 * math.pi / 1024)
            )
            self.assertEqual(table[index], expected)

    def test_sine_table_uses_10_bit_levels_from_2_to_98_percent(self):
        table = self.firmware.SINE_TABLE

        self.assertEqual(table[768], 21)
        self.assertEqual(table[256], 1003)
        self.assertEqual(min(table), 21)
        self.assertEqual(max(table), 1003)
        self.assertGreaterEqual(min(table) / 1024, 0.02)
        self.assertLessEqual(max(table) / 1024, 0.98)

    def test_duty_values_hit_exact_levels_at_10_bit_resolution(self):
        top = 125_000_000 // self.firmware.PWM_FREQUENCY_MAX - 1
        self.assertEqual(top, 1023)

        for level, duty in zip(
            self.firmware.SINE_TABLE,
            self.firmware.DUTY_U16_TABLE,
        ):
            # MicroPython rp2: cc = round(duty_u16 * (top + 1) / 65535)
            cc = (duty * (top + 1) + 65535 // 2) // 65535
            self.assertEqual(cc, level)
        for level in range(1024):
            duty = self.firmware.level_to_duty_u16(level)
            self.assertEqual((duty * 1024 + 65535 // 2) // 65535, level)

    def test_timer_writes_table_duty_values(self):
        self.waveform.timer.fire()

        self.assertEqual(
            [output.duty_u16() for output in self.outputs],
            [self.firmware.DUTY_U16_TABLE[pointer]
             for pointer in self.waveform.pointers],
        )

    def test_max_pwm_frequency_is_122_khz(self):
        self.assertEqual(self.firmware.PWM_FREQUENCY_MAX, 122_070)
        self.assertEqual(
            self.firmware.handle_command(
                "FREQ 122070",
                self.outputs,
                self.waveform,
            ),
            "OK",
        )

    def test_timer_steps_all_pointers_and_wraps_in_both_directions(self):
        timer = self.waveform.timer

        timer.fire()
        self.assertEqual(self.waveform.pointers, [1, 342, 684])
        self.assertEqual(self.waveform.absolute_position, 32769)

        self.waveform.pointers[:] = [1023, 0, 1]
        self.waveform.absolute_position = 0xFFFF
        self.waveform.configure("increment", False, 10)
        timer.fire()
        self.assertEqual(self.waveform.pointers, [0, 1, 2])
        self.assertEqual(self.waveform.absolute_position, 0)

        self.waveform.pointers[:] = [0, 1023, 1]
        self.waveform.absolute_position = 0
        self.waveform.configure("decrement", False, 10)
        timer.fire()
        self.assertEqual(self.waveform.pointers, [1023, 1022, 0])
        self.assertEqual(self.waveform.absolute_position, 0xFFFF)

    def test_pause_and_period_configuration_control_timer(self):
        timer = self.waveform.timer

        response = self.firmware.handle_command(
            "CONFIG DEC 1 250",
            self.outputs,
            self.waveform,
        )
        self.assertEqual(response, "OK")
        self.assertFalse(timer.active)
        self.assertEqual(self.waveform.direction, "decrement")
        self.assertTrue(self.waveform.paused)
        self.assertEqual(self.waveform.period_us, 250)

        previous = self.waveform.pointers.copy()
        previous_position = self.waveform.absolute_position
        timer.fire()
        self.assertEqual(self.waveform.pointers, previous)
        self.assertEqual(self.waveform.absolute_position, previous_position)

        self.firmware.handle_command(
            "CONFIG DEC 0 250",
            self.outputs,
            self.waveform,
        )
        self.assertTrue(timer.active)
        self.assertEqual(timer.frequency, 4000)
        timer.fire()
        self.assertEqual(
            self.waveform.pointers,
            [(pointer - 1) & 1023 for pointer in previous],
        )
        self.assertEqual(self.waveform.absolute_position, previous_position - 1)

    def test_rejects_invalid_timer_configuration(self):
        for command in (
            "CONFIG SIDE 0 10",
            "CONFIG INC 2 10",
            "CONFIG INC 0 0",
            "CONFIG INC 0 9",
            "CONFIG INC 0 1001",
        ):
            with self.subTest(command=command):
                with self.assertRaises(ValueError):
                    self.firmware.handle_command(
                        command,
                        self.outputs,
                        self.waveform,
                    )

    def test_timer_period_endpoints_map_to_expected_frequencies(self):
        self.waveform.configure("increment", False, 10)
        self.assertEqual(self.waveform.timer.frequency, 100_000)

        self.waveform.configure("increment", False, 1000)
        self.assertEqual(self.waveform.timer.frequency, 1000)

    def test_stop_disables_timer_and_keeps_last_pwm_outputs(self):
        self.waveform.timer.fire()
        last_duties = [output.duty_u16() for output in self.outputs]

        response = self.firmware.handle_command(
            "STOP",
            self.outputs,
            self.waveform,
        )

        self.assertEqual(response, "OK")
        self.assertFalse(self.waveform.timer.active)
        self.assertTrue(self.waveform.paused)
        self.assertEqual(
            [output.duty_u16() for output in self.outputs],
            last_duties,
        )
        self.assertTrue(
            all(
                0.02 * 0xFFFF <= duty <= 0.98 * 0xFFFF
                for duty in last_duties
            )
        )


if __name__ == "__main__":
    unittest.main()
