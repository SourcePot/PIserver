import json
import math
import sys

from machine import PWM, Pin, Timer


PWM_PINS = (0, 2, 4)
# The PWM counter runs from the system clock with divider 1. MicroPython sets
# the counter wrap value TOP = round(SYSTEM_CLOCK_HZ / frequency) - 1, so the
# duty-cycle resolution is TOP + 1 steps.
SYSTEM_CLOCK_HZ = 125_000_000
PWM_RESOLUTION_BITS = 10
PWM_LEVELS = 1 << PWM_RESOLUTION_BITS
DEFAULT_PWM_FREQUENCY = 40_000
PWM_FREQUENCY_MIN = 20_000
# Highest frequency that still gives 10-bit resolution (TOP = 1023):
# 125 MHz / 1024 = 122070 Hz.
PWM_FREQUENCY_MAX = SYSTEM_CLOCK_HZ // PWM_LEVELS
TABLE_SIZE = 1024
TABLE_MASK = TABLE_SIZE - 1
INITIAL_POINTERS = (0, 341, 683)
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
PWM_DUTY_MAX = 0xFFFF


def level_to_duty_u16(level):
    # MicroPython sets the counter compare value to
    # round(duty_u16 * (TOP + 1) / 65535). This duty_u16 value gives exactly
    # `level` at TOP = 1023 and the nearest step at lower frequencies.
    return (level * PWM_DUTY_MAX + PWM_LEVELS // 2) // PWM_LEVELS


# Converted once at startup so the timer callback only does a table lookup.
DUTY_U16_TABLE = tuple(level_to_duty_u16(level) for level in SINE_TABLE)


def create_outputs():
    outputs = []
    for gpio in PWM_PINS:
        output = PWM(Pin(gpio))
        output.freq(DEFAULT_PWM_FREQUENCY)
        output.duty_u16(0)
        outputs.append(output)
    return outputs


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
        for channel, pointer in enumerate(self.pointers):
            self.outputs[channel].duty_u16(DUTY_U16_TABLE[pointer])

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
        # which stay within the 2%...98% duty range.
        if not self.paused:
            self.timer.deinit()
        self.paused = True


def get_state(outputs, waveform):
    return {
        "channels": [
            {
                "frequency_hz": output.freq(),
                "duty_u16": output.duty_u16(),
            }
            for output in outputs
        ],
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
    if len(parts) == 2 and parts[0] == "FREQ":
        frequency_hz = int(parts[1])
        if not PWM_FREQUENCY_MIN <= frequency_hz <= PWM_FREQUENCY_MAX:
            raise ValueError("frequency out of range")
        for output in outputs:
            output.freq(frequency_hz)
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


def main():
    import machine

    # The PWM frequency limits and 10-bit resolution assume this clock.
    machine.freq(SYSTEM_CLOCK_HZ)
    outputs = create_outputs()
    waveform = WaveformController(outputs)
    while True:
        line = sys.stdin.readline()
        if not line:
            continue
        try:
            response = handle_command(line, outputs, waveform)
        except (ValueError, TypeError) as exc:
            response = "ERR " + str(exc).replace("\n", " ")
        sys.stdout.write(response + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
