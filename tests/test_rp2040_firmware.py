import json
import math
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


FIRMWARE_PATH = Path(__file__).parents[1] / "RP2040" / "main.py"


class FakePin:
    OUT = 1
    ALT = 3
    ALT_PWM = 4
    log = []

    def __init__(self, gpio, mode=None, value=None, alt=None):
        self.gpio = gpio
        self.log.append((gpio, mode, value, alt))


class FakeMem:
    """Stands in for machine.mem32: a 32-bit register map."""

    def __init__(self):
        self.registers = {}
        self.writes = []

    def __getitem__(self, address):
        return self.registers.get(address, 0)

    def __setitem__(self, address, value):
        assert 0 <= value <= 0xFFFFFFFF, value
        self.registers[address] = value
        self.writes.append((address, value))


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


def load_firmware(replacements=()):
    fake_machine = types.ModuleType("machine")
    fake_machine.Pin = FakePin
    fake_machine.Timer = FakeTimer
    fake_machine.mem32 = FakeMem()
    source = FIRMWARE_PATH.read_text()
    for old, new in replacements:
        assert old in source, old
        source = source.replace(old, new)
    module = types.ModuleType("rp2040_main")
    with patch.dict(sys.modules, {"machine": fake_machine}):
        exec(compile(source, str(FIRMWARE_PATH), "exec"), module.__dict__)
    return module


def simulate_period(word, counts):
    """Yield (high_on, low_on) for each clock cycle of one PWM period.

    Phase-correct mode: the counter runs 0...TOP and back down, 2 * counts
    cycles per period. Output A is high while counter < CC_A; output B is
    inverted, so it is high while counter >= CC_B.
    """
    high_cc = word & 0xFFFF
    low_cc = word >> 16
    for cycle in range(2 * counts):
        counter = cycle if cycle < counts else 2 * counts - 1 - cycle
        yield counter < high_cc, counter >= low_cc


def gaps_between_sides(word, counts):
    """Return the dead gaps (in cycles) between one side turning off and the
    other turning on, over one period."""
    states = list(simulate_period(word, counts))
    gaps = []
    for start in range(len(states)):
        previous = states[start - 1]
        current = states[start]
        turned_off = (previous[0] and not current[0]) or (
            previous[1] and not current[1]
        )
        if not turned_off:
            continue
        length = 0
        while not any(states[(start + length) % len(states)]):
            length += 1
        gaps.append(length)
    return gaps


class Rp2040FirmwareTests(unittest.TestCase):
    def setUp(self):
        FakePin.log.clear()
        self.firmware = load_firmware()
        self.mem = FakeMem()
        self.outputs = self.firmware.ComplementaryPwm(
            mem=self.mem,
            pin_class=FakePin,
        )
        self.waveform = self.firmware.WaveformController(
            self.outputs,
            timer_class=FakeTimer,
        )

    def register(self, slice_, offset):
        return self.mem[self.firmware.slice_register(slice_, offset)]

    # --- Constants -------------------------------------------------------

    def test_pwm_frequency_and_dead_time_constants(self):
        fw = self.firmware
        self.assertEqual(fw.PWM_FREQUENCY, 20_000)
        self.assertEqual(fw.DEAD_TIME_NS, 1_000)
        self.assertEqual(fw.PWM_COUNTS, 3125)
        self.assertEqual(fw.ACTUAL_PWM_FREQUENCY, 20_000)
        self.assertEqual(fw.DEAD_TIME_COUNTS, 125)
        self.assertEqual(fw.ACTUAL_DEAD_TIME_NS, 1_000)

    def test_max_pwm_frequency_keeps_10_bit_resolution(self):
        self.assertEqual(self.firmware.PWM_FREQUENCY_MAX, 61_035)
        fast = load_firmware([("PWM_FREQUENCY = 20_000", "PWM_FREQUENCY = 61_035")])
        self.assertEqual(fast.PWM_COUNTS, 1024)

    def test_valid_settings_have_no_configuration_error(self):
        self.assertIsNone(self.firmware.CONFIG_ERROR)
        for value in ("20_000", "61_035"):
            fw = load_firmware(
                [("PWM_FREQUENCY = 20_000", f"PWM_FREQUENCY = {value}")]
            )
            self.assertIsNone(fw.CONFIG_ERROR)
        fw = load_firmware([("DEAD_TIME_NS = 1_000", "DEAD_TIME_NS = 100")])
        self.assertIsNone(fw.CONFIG_ERROR)

    def test_reports_pwm_frequency_outside_range(self):
        for value in ("19_999", "61_036", "0", "20_000.5"):
            with self.subTest(value=value):
                fw = load_firmware(
                    [("PWM_FREQUENCY = 20_000", f"PWM_FREQUENCY = {value}")]
                )
                self.assertIn("PWM_FREQUENCY", fw.CONFIG_ERROR)

    def test_reports_invalid_dead_time(self):
        # Below the 100 ns minimum, or not less than half of the 50 us period
        # at 20 kHz.
        for value in ("-1", "0", "99", "25_000", "1000.0"):
            with self.subTest(value=value):
                fw = load_firmware(
                    [("DEAD_TIME_NS = 1_000", f"DEAD_TIME_NS = {value}")]
                )
                self.assertIn("DEAD_TIME_NS", fw.CONFIG_ERROR)

    def test_dead_time_is_rounded_up_to_whole_clock_cycles(self):
        for dead_time_ns, counts in (
            (100, 13),     # 12.5 cycles -> 13 (104 ns)
            (1_000, 125),  # exact
            (1_001, 126),  # 125.125 -> 126 (1008 ns)
            (1_003, 126),
            (1_250, 157),  # 156.25 -> 157 (1256 ns)
        ):
            with self.subTest(dead_time_ns=dead_time_ns):
                fw = load_firmware(
                    [("DEAD_TIME_NS = 1_000", f"DEAD_TIME_NS = {dead_time_ns}")]
                )
                self.assertEqual(fw.DEAD_TIME_COUNTS, counts)
                self.assertGreaterEqual(fw.ACTUAL_DEAD_TIME_NS, dead_time_ns)
                self.assertEqual(fw.ACTUAL_DEAD_TIME_NS, counts * 8)

    def test_dead_time_constant_changes_all_channels(self):
        fw = load_firmware([("DEAD_TIME_NS = 1_000", "DEAD_TIME_NS = 2_000")])
        self.assertEqual(fw.DEAD_TIME_COUNTS, 250)
        for word in fw.CC_TABLE:
            self.assertEqual((word >> 16) - (word & 0xFFFF), 250)

    # --- PWM slice configuration -----------------------------------------

    def test_configures_four_phase_correct_slices_with_inverted_low_side(self):
        fw = self.firmware
        for slice_ in fw.PWM_SLICES:
            with self.subTest(slice=slice_):
                self.assertEqual(
                    self.register(slice_, fw.PWM_CSR),
                    fw.CSR_PH_CORRECT | fw.CSR_B_INV,
                )
                self.assertEqual(self.register(slice_, fw.PWM_DIV), 1 << 4)
                self.assertEqual(
                    self.register(slice_, fw.PWM_TOP_REGISTER),
                    3124,
                )
                self.assertEqual(self.register(slice_, fw.PWM_CTR), 0)
        self.assertEqual(self.mem[fw.PWM_EN] & 0b111, 0b111)

    def test_enables_all_slices_together_after_configuration(self):
        fw = self.firmware
        enable_writes = [
            index
            for index, (address, _) in enumerate(self.mem.writes)
            if address == fw.PWM_EN
        ]
        self.assertEqual(len(enable_writes), 1)
        config_writes = [
            index
            for index, (address, _) in enumerate(self.mem.writes)
            if address != fw.PWM_EN
            and address not in self.outputs.cc_addresses
        ]
        self.assertLess(max(config_writes), enable_writes[0])

    def test_high_and_low_side_pins(self):
        self.assertEqual(
            self.firmware.PWM_CHANNEL_PINS,
            ((0, 1), (2, 3), (4, 5), (6, 7)),
        )
        all_pins = [0, 1, 2, 3, 4, 5, 6, 7]
        # First every pin is driven low as a plain output ...
        self.assertEqual(
            FakePin.log[:8],
            [(gpio, FakePin.OUT, 0, None) for gpio in all_pins],
        )
        # ... then handed to the PWM slices.
        self.assertEqual(
            FakePin.log[8:16],
            [(gpio, FakePin.ALT, None, FakePin.ALT_PWM) for gpio in all_pins],
        )

    def test_both_sides_are_off_until_the_waveform_starts(self):
        fw = self.firmware
        first_cc_writes = {}
        for address, value in self.mem.writes:
            if address in self.outputs.cc_addresses:
                first_cc_writes.setdefault(address, value)
        for value in first_cc_writes.values():
            self.assertEqual(value, fw.CC_ALL_OFF)
            self.assertFalse(
                any(
                    high or low
                    for high, low in simulate_period(value, fw.PWM_COUNTS)
                )
            )

    # --- Waveform table and dead time --------------------------------------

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

    def test_every_table_entry_keeps_the_dead_time(self):
        fw = self.firmware
        self.assertEqual(len(fw.CC_TABLE), 1024)
        for index, word in enumerate(fw.CC_TABLE):
            with self.subTest(index=index):
                high_cc = word & 0xFFFF
                low_cc = word >> 16
                self.assertEqual(low_cc - high_cc, fw.DEAD_TIME_COUNTS)
                states = list(simulate_period(word, fw.PWM_COUNTS))
                self.assertFalse(any(high and low for high, low in states))
                gaps = gaps_between_sides(word, fw.PWM_COUNTS)
                self.assertTrue(gaps)
                self.assertTrue(
                    all(gap >= fw.DEAD_TIME_COUNTS for gap in gaps),
                    gaps,
                )

    def test_dead_time_is_split_around_the_switching_point(self):
        fw = self.firmware
        level = 512  # 50 %
        high_cc, low_cc = fw.compare_values(level)
        ideal = 1563  # round(512 / 1024 * 3125) = round(1562.5)
        self.assertEqual(high_cc, ideal - 62)
        self.assertEqual(low_cc, ideal + 63)
        states = list(simulate_period(fw.compare_word(high_cc, low_cc), 3125))
        high_cycles = sum(high for high, _ in states)
        low_cycles = sum(low for _, low in states)
        dead_cycles = len(states) - high_cycles - low_cycles
        self.assertEqual(dead_cycles, 2 * fw.DEAD_TIME_COUNTS)
        # 50 % of 3125 steps is 1562.5, rounded up to 1563: the high side
        # gets one extra step (2 cycles) and the low side one step less.
        self.assertEqual(high_cycles - low_cycles, 4)

    def test_compare_values_never_overlap_at_extreme_levels(self):
        fw = self.firmware
        for level in (0, 1, 1023, 1024):
            high_cc, low_cc = fw.compare_values(level)
            self.assertGreaterEqual(high_cc, 0)
            self.assertLessEqual(high_cc, fw.PWM_COUNTS)
            self.assertEqual(low_cc - high_cc, fw.DEAD_TIME_COUNTS)
            self.assertLess(low_cc, 0x8000)

    def test_timer_writes_both_sides_in_one_register_write(self):
        self.mem.writes.clear()
        self.waveform.timer.fire()

        self.assertEqual(
            self.mem.writes,
            [
                (address, self.firmware.CC_TABLE[pointer])
                for address, pointer in zip(
                    self.outputs.cc_addresses,
                    self.waveform.pointers,
                )
            ],
        )

    # --- Reported state ----------------------------------------------------

    def test_reports_state(self):
        state = json.loads(
            self.firmware.handle_command("GET", self.outputs, self.waveform)
        )

        self.assertEqual(len(state["channels"]), 4)
        self.assertEqual(state["dead_time_ns"], 1_000)
        self.assertEqual(state["pointers"], [0, 341, 683, 256])
        self.assertEqual(state["absolute_position"], 32768)
        self.assertEqual(
            state["period_us"],
            self.firmware.DEFAULT_TIMER_PERIOD_US,
        )
        self.assertEqual(state["channels"], [{"frequency_hz": 20_000}] * 4)

    # --- Startup and error handling ----------------------------------------

    def test_start_runs_pwm_with_valid_settings(self):
        FakePin.log.clear()
        outputs, waveform, error = self.firmware.start(
            pin_class=FakePin,
            mem=FakeMem(),
            timer_class=FakeTimer,
        )
        self.assertIsNone(error)
        self.assertIsNotNone(outputs)
        self.assertTrue(waveform.timer.active)

    def test_invalid_setting_holds_outputs_low_and_reports_error(self):
        fw = load_firmware([("DEAD_TIME_NS = 1_000", "DEAD_TIME_NS = 50")])
        FakePin.log.clear()
        mem = FakeMem()
        outputs, waveform, error = fw.start(
            pin_class=FakePin,
            mem=mem,
            timer_class=FakeTimer,
        )

        self.assertIsNone(outputs)
        self.assertIsNone(waveform)
        self.assertEqual(mem.writes, [])
        self.assertEqual(
            FakePin.log,
            [(gpio, FakePin.OUT, 0, None) for gpio in range(8)],
        )
        self.assertIn("invalid setting in RP2040/main.py", error)
        self.assertIn("DEAD_TIME_NS is 50", error)
        for command in ("GET\n", "STOP\n", "CONFIG INC 0 500\n"):
            response = fw.respond(command, outputs, waveform, error)
            self.assertTrue(response.startswith("ERR invalid setting"), response)
            self.assertNotIn("\n", response)

    def test_startup_failure_holds_outputs_low_and_reports_error(self):
        class BrokenMem(FakeMem):
            def __setitem__(self, address, value):
                if address == self_firmware.PWM_EN:
                    raise OSError("register write failed")
                super().__setitem__(address, value)

        self_firmware = self.firmware
        FakePin.log.clear()
        outputs, waveform, error = self.firmware.start(
            pin_class=FakePin,
            mem=BrokenMem(),
            timer_class=FakeTimer,
        )

        self.assertIsNone(waveform)
        self.assertIn("RP2040 PWM startup failed: register write failed", error)
        # The last thing done is driving all eight pins low.
        self.assertEqual(
            FakePin.log[-8:],
            [(gpio, FakePin.OUT, 0, None) for gpio in range(8)],
        )

    def test_waveform_freezes_when_the_command_loop_ends(self):
        fake_machine = types.ModuleType("machine")
        fake_machine.freq = lambda hz: None

        def interrupted():
            raise KeyboardInterrupt

        fake_stdin = types.SimpleNamespace(readline=interrupted)
        with patch.dict(sys.modules, {"machine": fake_machine}), patch.object(
            self.firmware,
            "start",
            return_value=(self.outputs, self.waveform, None),
        ), patch.object(self.firmware.sys, "stdin", fake_stdin):
            with self.assertRaises(KeyboardInterrupt):
                self.firmware.main()

        self.assertTrue(self.waveform.paused)
        self.assertFalse(self.waveform.timer.active)

    def test_respond_turns_every_error_into_an_err_reply(self):
        class Broken:
            def stop(self):
                raise MemoryError()

        self.assertEqual(
            self.firmware.respond("STOP\n", self.outputs, Broken()),
            "ERR MemoryError",
        )
        self.assertEqual(
            self.firmware.respond("NONSENSE\n", self.outputs, self.waveform),
            "ERR unknown command",
        )
        self.assertEqual(
            self.firmware.respond("CONFIG INC 0 x\n", self.outputs, self.waveform)[:4],
            "ERR ",
        )
        self.assertEqual(
            self.firmware.respond("STOP\n", self.outputs, self.waveform),
            "OK",
        )

    def test_frequency_command_does_not_exist(self):
        with self.assertRaises(ValueError):
            self.firmware.handle_command(
                "FREQ 50000",
                self.outputs,
                self.waveform,
            )

    # --- Timer and settings ------------------------------------------------

    def test_fourth_pointer_is_90_degrees_after_the_first(self):
        fw = self.firmware
        pointers = fw.INITIAL_POINTERS
        self.assertEqual(len(pointers), 4)
        self.assertEqual((pointers[3] - pointers[0]) % fw.TABLE_SIZE, fw.TABLE_SIZE // 4)
        # The offset holds in both directions and across the table wrap.
        for direction in ("increment", "decrement"):
            self.waveform.configure(direction, False, 10)
            for _ in range(fw.TABLE_SIZE + 7):
                self.waveform.timer.fire()
                p = self.waveform.pointers
                self.assertEqual((p[3] - p[0]) % fw.TABLE_SIZE, 256)

    def test_timer_steps_all_pointers_and_wraps_in_both_directions(self):
        timer = self.waveform.timer

        timer.fire()
        self.assertEqual(self.waveform.pointers, [1, 342, 684, 257])
        self.assertEqual(self.waveform.absolute_position, 32769)

        self.waveform.pointers[:] = [1023, 0, 1, 255]
        self.waveform.absolute_position = 0xFFFF
        self.waveform.configure("increment", False, 10)
        timer.fire()
        self.assertEqual(self.waveform.pointers, [0, 1, 2, 256])
        self.assertEqual(self.waveform.absolute_position, 0)

        self.waveform.pointers[:] = [0, 1023, 1, 256]
        self.waveform.absolute_position = 0
        self.waveform.configure("decrement", False, 10)
        timer.fire()
        self.assertEqual(self.waveform.pointers, [1023, 1022, 0, 255])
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
        last_words = [self.mem[address] for address in self.outputs.cc_addresses]
        self.mem.writes.clear()

        response = self.firmware.handle_command(
            "STOP",
            self.outputs,
            self.waveform,
        )

        self.assertEqual(response, "OK")
        self.assertFalse(self.waveform.timer.active)
        self.assertTrue(self.waveform.paused)
        self.assertEqual(self.mem.writes, [])
        self.assertEqual(
            [self.mem[address] for address in self.outputs.cc_addresses],
            last_words,
        )
        self.assertTrue(
            all(word in self.firmware.CC_TABLE for word in last_words)
        )


if __name__ == "__main__":
    unittest.main()
