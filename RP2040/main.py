import json
import math
import sys

from machine import Pin, Timer, mem32


# PWM frequency in Hz for all four channels. This constant is the only
# place the PWM frequency is set; nothing changes it at run time.
# Allowed range: PWM_FREQUENCY_MIN (20 kHz) to PWM_FREQUENCY_MAX (61.03 kHz).
PWM_FREQUENCY = 20_000

# Dead time in nanoseconds between the high side and the low side of each
# channel, at every switching edge. All four channels use this dead time.
# Resolution: one system clock cycle (8 ns at 125 MHz); values in between are
# rounded up, so the dead time is never shorter than this setting.
# Allowed range: DEAD_TIME_MIN_NS up to just under half the PWM period.
DEAD_TIME_NS = 1_000
# Smallest dead time the firmware accepts, as a guard against a typo turning
# the dead time off.
DEAD_TIME_MIN_NS = 100

# Each channel uses one RP2040 PWM slice: output A drives the high side and
# output B (inverted) drives the low side. Slice n has A on GPIO 2n and B on
# GPIO 2n + 1.
PWM_SLICES = (0, 1, 2, 3)
PWM_CHANNEL_PINS = tuple((2 * slice_, 2 * slice_ + 1) for slice_ in PWM_SLICES)

# The PWM counter runs from the system clock with divider 1 in phase-correct
# (centre-aligned) mode: it counts 0...TOP...0, so one PWM period is
# 2 * (TOP + 1) clock cycles and the duty-cycle resolution is TOP + 1 steps.
# Centre-aligned counting puts the dead time on both edges of each pulse.
SYSTEM_CLOCK_HZ = 125_000_000
PWM_RESOLUTION_BITS = 10
PWM_LEVELS = 1 << PWM_RESOLUTION_BITS
PWM_FREQUENCY_MIN = 20_000
# Highest frequency that still gives 10-bit resolution (TOP = 1023):
# 125 MHz / (2 * 1024) = 61035 Hz.
PWM_FREQUENCY_MAX = SYSTEM_CLOCK_HZ // (2 * PWM_LEVELS)


def pwm_counts(frequency):
    # Counter steps per half period (TOP + 1), rounded to the nearest step.
    return (SYSTEM_CLOCK_HZ + frequency) // (2 * frequency)


def dead_time_counts(dead_time_ns):
    # Dead time in counter steps (one step = one clock cycle with divider 1),
    # rounded up so it is never shorter than requested.
    return (dead_time_ns * SYSTEM_CLOCK_HZ + 999_999_999) // 1_000_000_000


def configuration_error():
    """Return a message if PWM_FREQUENCY or DEAD_TIME_NS is invalid."""
    if (
        not isinstance(PWM_FREQUENCY, int)
        or not PWM_FREQUENCY_MIN <= PWM_FREQUENCY <= PWM_FREQUENCY_MAX
    ):
        return (
            f"PWM_FREQUENCY is {PWM_FREQUENCY}; it must be a whole number "
            f"from {PWM_FREQUENCY_MIN} to {PWM_FREQUENCY_MAX} Hz"
        )
    if not isinstance(DEAD_TIME_NS, int) or DEAD_TIME_NS < DEAD_TIME_MIN_NS:
        return (
            f"DEAD_TIME_NS is {DEAD_TIME_NS}; it must be a whole number of "
            f"at least {DEAD_TIME_MIN_NS} ns"
        )
    if 2 * dead_time_counts(DEAD_TIME_NS) >= pwm_counts(PWM_FREQUENCY):
        return (
            f"DEAD_TIME_NS is {DEAD_TIME_NS}; it must be less than half "
            f"the PWM period ({500_000_000 // PWM_FREQUENCY} ns)"
        )
    return None


# With an invalid setting the firmware does not start the PWM: it holds all
# outputs low and answers every command with this error (see main()). The
# values below then fall back to safe defaults only so the module loads.
CONFIG_ERROR = configuration_error()
_frequency = PWM_FREQUENCY_MIN if CONFIG_ERROR else PWM_FREQUENCY
_dead_time_ns = DEAD_TIME_MIN_NS if CONFIG_ERROR else DEAD_TIME_NS

PWM_COUNTS = pwm_counts(_frequency)
PWM_TOP = PWM_COUNTS - 1
# Frequency the hardware actually produces with this TOP value.
ACTUAL_PWM_FREQUENCY = (SYSTEM_CLOCK_HZ + PWM_COUNTS) // (2 * PWM_COUNTS)
DEAD_TIME_COUNTS = dead_time_counts(_dead_time_ns)
ACTUAL_DEAD_TIME_NS = (
    DEAD_TIME_COUNTS * 1_000_000_000 + SYSTEM_CLOCK_HZ // 2
) // SYSTEM_CLOCK_HZ

TABLE_SIZE = 1024
TABLE_MASK = TABLE_SIZE - 1
# Channels 0-2 are 120 degrees apart (three-phase). Channel 3 is 90 degrees
# (a quarter of the table) after channel 0.
INITIAL_POINTERS = (0, 341, 683, 256)
INITIAL_ABSOLUTE_POSITION = 32768
POSITION_MASK = 0xFFFF
DEFAULT_TIMER_PERIOD_US = 1000
MIN_TIMER_PERIOD_US = 10
MAX_TIMER_PERIOD_US = 1000
# The waveform table holds 10-bit PWM levels (duty = level / 1024), limited
# to 2%...98% so the outputs never reach 0% or 100% duty: levels 21...1003.
MIN_DUTY_FRACTION = 0.02
MAX_DUTY_FRACTION = 0.98
MIN_LEVEL = math.ceil(MIN_DUTY_FRACTION * PWM_LEVELS)
MAX_LEVEL = math.floor(MAX_DUTY_FRACTION * PWM_LEVELS)
LEVEL_CENTER = (MIN_LEVEL + MAX_LEVEL) / 2
LEVEL_AMPLITUDE = (MAX_LEVEL - MIN_LEVEL) / 2
SINE_TABLE = tuple(
    round(
        LEVEL_CENTER
        + LEVEL_AMPLITUDE * math.sin(index * 2 * math.pi / TABLE_SIZE)
    )
    for index in range(TABLE_SIZE)
)

# RP2040 PWM registers (RP2040 datasheet, section 4.5.3).
PWM_BASE = 0x40050000
PWM_SLICE_STRIDE = 0x14
PWM_CSR = 0x00
PWM_DIV = 0x04
PWM_CTR = 0x08
PWM_CC = 0x0C
PWM_TOP_REGISTER = 0x10
PWM_EN = PWM_BASE + 0xA0
CSR_PH_CORRECT = 1 << 1
CSR_B_INV = 1 << 3
DIV_ONE = 1 << 4  # Divider 1.0 in 8.4 fixed point.


def slice_register(slice_, offset):
    return PWM_BASE + slice_ * PWM_SLICE_STRIDE + offset


def compare_values(level):
    """Return (high_cc, low_cc) for a 10-bit level.

    The high side (output A) is on while the counter is below high_cc. The
    low side (output B, inverted) is on while the counter is at or above
    low_cc. low_cc is always high_cc + DEAD_TIME_COUNTS, so both sides are
    never on together and every edge has the full dead time. The dead time
    is split evenly around the ideal switching point of the level.
    """
    ideal = (level * PWM_COUNTS + PWM_LEVELS // 2) // PWM_LEVELS
    high_cc = ideal - DEAD_TIME_COUNTS // 2
    high_cc = min(max(high_cc, 0), PWM_COUNTS)
    return high_cc, high_cc + DEAD_TIME_COUNTS


def compare_word(high_cc, low_cc):
    # One 32-bit CC register write updates both sides of a slice at the same
    # PWM cycle, so the dead time holds even while the duty cycle changes.
    return (low_cc << 16) | high_cc


# Converted once at startup so the timer callback only does a table lookup.
CC_TABLE = tuple(compare_word(*compare_values(level)) for level in SINE_TABLE)
# Both sides off: the high side needs counter < 0, the low side needs
# counter >= TOP + 1. Neither ever happens.
CC_ALL_OFF = compare_word(0, PWM_COUNTS)


class ComplementaryPwm:
    """Four PWM channels, each with a high side and a low side output."""

    def __init__(self, mem=None, pin_class=None):
        self.mem = mem32 if mem is None else mem
        pin_class = Pin if pin_class is None else pin_class
        self.cc_addresses = tuple(
            slice_register(slice_, PWM_CC) for slice_ in PWM_SLICES
        )

        # Hold every output low as a plain GPIO while the slices are being
        # configured, so no half-configured state reaches the drivers.
        for pins in PWM_CHANNEL_PINS:
            for gpio in pins:
                pin_class(gpio, pin_class.OUT, value=0)

        enable_mask = 0
        for slice_ in PWM_SLICES:
            self.mem[slice_register(slice_, PWM_CSR)] = 0
            self.mem[slice_register(slice_, PWM_DIV)] = DIV_ONE
            self.mem[slice_register(slice_, PWM_TOP_REGISTER)] = PWM_TOP
            self.mem[slice_register(slice_, PWM_CC)] = CC_ALL_OFF
            self.mem[slice_register(slice_, PWM_CTR)] = 0
            self.mem[slice_register(slice_, PWM_CSR)] = (
                CSR_PH_CORRECT | CSR_B_INV
            )
            enable_mask |= 1 << slice_

        alt_pwm = getattr(pin_class, "ALT_PWM", 4)
        for pins in PWM_CHANNEL_PINS:
            for gpio in pins:
                pin_class(gpio, pin_class.ALT, alt=alt_pwm)

        # Start all slices in the same clock cycle so the four channels'
        # PWM periods stay aligned.
        self.mem[PWM_EN] = self.mem[PWM_EN] | enable_mask

    def write(self, channel, word):
        self.mem[self.cc_addresses[channel]] = word

    def channel_state(self, channel):
        slice_ = PWM_SLICES[channel]
        csr = self.mem[slice_register(slice_, PWM_CSR)]
        counts = (self.mem[slice_register(slice_, PWM_TOP_REGISTER)] & 0xFFFF) + 1
        cycles = counts * (2 if csr & CSR_PH_CORRECT else 1)
        return {"frequency_hz": (SYSTEM_CLOCK_HZ + cycles // 2) // cycles}


class WaveformController:
    def __init__(self, outputs, timer_class=Timer):
        self.outputs = outputs
        self.pointers = list(INITIAL_POINTERS)
        self.absolute_position = INITIAL_ABSOLUTE_POSITION
        self.direction = "increment"
        self.paused = False
        self.period_us = DEFAULT_TIMER_PERIOD_US
        self.timer = timer_class(-1)
        self._write_outputs()
        self._start_timer()

    def _write_outputs(self):
        mem = self.outputs.mem
        addresses = self.outputs.cc_addresses
        for channel, pointer in enumerate(self.pointers):
            mem[addresses[channel]] = CC_TABLE[pointer]

    def _start_timer(self):
        self.timer.init(
            freq=(1_000_000 + self.period_us // 2) // self.period_us,
            mode=Timer.PERIODIC,
            callback=self._on_timer,
        )

    def _on_timer(self, timer):
        if self.paused:
            return
        step = 1 if self.direction == "increment" else -1
        for channel in range(len(self.pointers)):
            self.pointers[channel] = (
                self.pointers[channel] + step
            ) & TABLE_MASK
        self.absolute_position = (
            self.absolute_position + step
        ) & POSITION_MASK
        self._write_outputs()

    def configure(self, direction, paused, period_us):
        if direction not in ("increment", "decrement"):
            raise ValueError("direction must be increment or decrement")
        if type(paused) is not bool:
            raise ValueError("paused must be a boolean")
        if (
            isinstance(period_us, bool)
            or not isinstance(period_us, int)
            or not MIN_TIMER_PERIOD_US <= period_us <= MAX_TIMER_PERIOD_US
        ):
            raise ValueError(
                f"timer period must be from {MIN_TIMER_PERIOD_US} "
                f"to {MAX_TIMER_PERIOD_US} microseconds"
            )

        was_paused = self.paused
        period_changed = self.period_us != period_us
        self.direction = direction
        self.period_us = period_us
        self.paused = paused

        if paused:
            if not was_paused:
                self.timer.deinit()
        elif was_paused or period_changed:
            self._start_timer()

    def stop(self):
        # Freeze the waveform: the PWM outputs keep their last table values,
        # which stay within the 2%...98% duty range, with the dead time.
        if not self.paused:
            self.timer.deinit()
        self.paused = True


def get_state(outputs, waveform):
    return {
        "channels": [
            outputs.channel_state(channel)
            for channel in range(len(PWM_SLICES))
        ],
        "dead_time_ns": ACTUAL_DEAD_TIME_NS,
        "direction": waveform.direction,
        "paused": waveform.paused,
        "period_us": waveform.period_us,
        "pointers": waveform.pointers.copy(),
        "absolute_position": waveform.absolute_position,
    }


def handle_command(line, outputs, waveform):
    parts = line.strip().split()
    if parts == ["GET"]:
        return json.dumps(get_state(outputs, waveform))
    if parts == ["STOP"]:
        waveform.stop()
        return "OK"
    if len(parts) == 4 and parts[0] == "CONFIG":
        direction = {
            "INC": "increment",
            "DEC": "decrement",
        }.get(parts[1])
        if direction is None or parts[2] not in ("0", "1"):
            raise ValueError("invalid waveform configuration")
        waveform.configure(direction, parts[2] == "1", int(parts[3]))
        return "OK"
    raise ValueError("unknown command")


def error_response(message):
    return "ERR " + str(message).replace("\r", " ").replace("\n", " ")


def respond(line, outputs, waveform, startup_error=None):
    """Answer one command line. Never raises: every error becomes "ERR ..."."""
    if startup_error is not None:
        return error_response(startup_error)
    try:
        return handle_command(line, outputs, waveform)
    except Exception as exc:
        return error_response(str(exc) or type(exc).__name__)


def hold_outputs_low(pin_class=None):
    """Take all eight outputs away from the PWM and drive them low."""
    pin_class = Pin if pin_class is None else pin_class
    for pins in PWM_CHANNEL_PINS:
        for gpio in pins:
            pin_class(gpio, pin_class.OUT, value=0)


def start(pin_class=None, mem=None, timer_class=None):
    """Start the PWM and waveform.

    Returns (outputs, waveform, startup_error). With an invalid setting or a
    failure while starting, the outputs are held low, the PWM is not started
    and startup_error explains why.
    """
    if CONFIG_ERROR is not None:
        hold_outputs_low(pin_class)
        return None, None, "invalid setting in RP2040/main.py: " + CONFIG_ERROR
    try:
        outputs = ComplementaryPwm(mem=mem, pin_class=pin_class)
        waveform = WaveformController(
            outputs,
            timer_class=Timer if timer_class is None else timer_class,
        )
    except Exception as exc:
        hold_outputs_low(pin_class)
        return None, None, "RP2040 PWM startup failed: " + (
            str(exc) or type(exc).__name__
        )
    return outputs, waveform, None


def main():
    import machine

    # The PWM frequency, dead time and 10-bit resolution assume this clock.
    machine.freq(SYSTEM_CLOCK_HZ)
    outputs, waveform, startup_error = start()
    try:
        while True:
            line = sys.stdin.readline()
            if not line:
                continue
            sys.stdout.write(
                respond(line, outputs, waveform, startup_error) + "\n"
            )
            sys.stdout.flush()
    finally:
        # If the command loop ever ends (for example Ctrl+C in Thonny), freeze
        # the waveform like STOP does, so it does not run on uncontrolled.
        if waveform is not None:
            waveform.stop()


if __name__ == "__main__":
    main()
