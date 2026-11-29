import json
import time
from threading import RLock

from hardware_errors import HardwareError


PWM_CHANNELS = (0, 1, 2)
PWM_FREQUENCY_MIN = 20_000
# 125 MHz / 1024: the highest RP2040 PWM frequency with 10-bit resolution.
PWM_FREQUENCY_MAX = 122_070
DEFAULT_PWM_FREQUENCY = 40_000
DEFAULT_PWM_SERIAL_PORT = "/dev/ttyACM0"
DEFAULT_TIMER_PERIOD_US = 1000
MIN_TIMER_PERIOD_US = 10
MAX_TIMER_PERIOD_US = 1000


class PicoPwmController:
    def __init__(self, port):
        from serial import Serial

        self._lock = RLock()
        try:
            self._serial = Serial(
                port,
                baudrate=115200,
                timeout=1,
                write_timeout=1,
            )
        except OSError as exc:
            raise HardwareError(
                f"Could not open RP2040 serial port {port}"
            ) from exc

        last_error = None
        for attempt in range(5):
            try:
                self.get_state()
                break
            except HardwareError as exc:
                last_error = exc
                if attempt < 4:
                    time.sleep(0.2)
        else:
            self._serial.close()
            raise HardwareError(
                f"RP2040 did not complete startup communication: {last_error}"
            ) from last_error

    def _exchange(self, command):
        payload = f"{command}\n".encode("ascii")
        try:
            with self._lock:
                self._serial.reset_input_buffer()
                written = self._serial.write(payload)
                if written != len(payload):
                    raise HardwareError("Incomplete write to RP2040")
                self._serial.flush()
                response = self._serial.readline().decode("ascii").strip()
        except (OSError, UnicodeError) as exc:
            raise HardwareError("RP2040 serial communication failed") from exc

        if not response:
            raise HardwareError("RP2040 did not respond")
        if response.startswith("ERR "):
            raise HardwareError(f"RP2040 rejected command: {response[4:]}")
        return response

    def get_state(self):
        response = self._exchange("GET")
        try:
            state = json.loads(response)
        except json.JSONDecodeError as exc:
            raise HardwareError("RP2040 returned invalid state data") from exc

        channels = state.get("channels") if isinstance(state, dict) else None
        if not isinstance(channels, list) or len(channels) != len(PWM_CHANNELS):
            raise HardwareError("RP2040 returned an unexpected channel count")

        result = {}
        frequencies = set()
        for channel, values in zip(PWM_CHANNELS, channels):
            if not isinstance(values, dict):
                raise HardwareError("RP2040 returned invalid channel data")
            frequency = values.get("frequency_hz")
            duty = values.get("duty_u16")
            if (
                isinstance(frequency, bool)
                or not isinstance(frequency, int)
                or not PWM_FREQUENCY_MIN <= frequency <= PWM_FREQUENCY_MAX
                or isinstance(duty, bool)
                or not isinstance(duty, int)
                or not 0 <= duty <= 0xFFFF
            ):
                raise HardwareError("RP2040 returned invalid PWM values")
            frequencies.add(frequency)
            result[channel] = {
                "frequency_hz": frequency,
                "duty_percent": round(duty * 100 / 0xFFFF, 2),
            }
        if len(frequencies) != 1:
            raise HardwareError("RP2040 returned mismatched PWM frequencies")
        direction = state.get("direction")
        paused = state.get("paused")
        period_us = state.get("period_us")
        pointers = state.get("pointers")
        absolute_position = state.get("absolute_position")
        if direction not in ("increment", "decrement"):
            raise HardwareError("RP2040 returned an invalid direction")
        if type(paused) is not bool:
            raise HardwareError("RP2040 returned an invalid timer state")
        if (
            isinstance(period_us, bool)
            or not isinstance(period_us, int)
            or not MIN_TIMER_PERIOD_US <= period_us <= MAX_TIMER_PERIOD_US
        ):
            raise HardwareError("RP2040 returned an invalid timer period")
        if (
            not isinstance(pointers, list)
            or len(pointers) != len(PWM_CHANNELS)
            or any(
                isinstance(pointer, bool)
                or not isinstance(pointer, int)
                or not 0 <= pointer < 1024
                for pointer in pointers
            )
        ):
            raise HardwareError("RP2040 returned invalid waveform pointers")
        if (
            isinstance(absolute_position, bool)
            or not isinstance(absolute_position, int)
            or not 0 <= absolute_position <= 0xFFFF
        ):
            raise HardwareError("RP2040 returned an invalid absolute position")
        return {
            "channels": result,
            "frequency_hz": frequencies.pop(),
            "direction": direction,
            "paused": paused,
            "period_us": period_us,
            "pointers": pointers,
            "absolute_position": absolute_position,
        }

    def set_frequency(self, frequency_hz):
        if (
            isinstance(frequency_hz, bool)
            or not isinstance(frequency_hz, int)
            or not PWM_FREQUENCY_MIN <= frequency_hz <= PWM_FREQUENCY_MAX
        ):
            raise ValueError("PWM frequency is outside the supported range")
        response = self._exchange(f"FREQ {frequency_hz}")
        if response != "OK":
            raise HardwareError("RP2040 returned an unexpected frequency response")

    def set_settings(self, direction, paused, period_us):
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

        short_direction = "INC" if direction == "increment" else "DEC"
        response = self._exchange(
            f"CONFIG {short_direction} {int(paused)} {period_us}"
        )
        if response != "OK":
            raise HardwareError("RP2040 returned an unexpected config response")

    def close(self):
        failure = None
        try:
            response = self._exchange("STOP")
            if response != "OK":
                raise HardwareError("Unexpected response while stopping Pico PWM")
        except HardwareError as exc:
            failure = exc
        try:
            self._serial.close()
        except OSError as exc:
            if failure is None:
                failure = HardwareError(
                    f"Could not close RP2040 serial port: {exc}"
                )
        if failure is not None:
            raise failure