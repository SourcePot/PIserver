import logging
import os
from contextlib import ExitStack
from threading import Event, RLock, Thread

from hardware_errors import HardwareError, PicoCommandRejected
from pico import (
    DEFAULT_PWM_SERIAL_PORT,
    DEFAULT_TIMER_PERIOD_US,
    PicoPwmController,
)


OUTPUT_PINS = (17, 18, 22, 23)
INPUT_PINS = (24, 27)

# Seconds between attempts to reconnect to the RP2040 while it is unavailable.
PWM_RECONNECT_INTERVAL_S = 2.0
# Longest time close() waits for a reconnect attempt that is in progress.
PWM_RECONNECT_JOIN_TIMEOUT_S = 8.0

logger = logging.getLogger(__name__)


class GpioPwmController:
    def __init__(
        self,
        pwm_serial_port=None,
        pwm_reconnect_interval=PWM_RECONNECT_INTERVAL_S,
    ):
        self._lock = RLock()
        # Guards self._pwm and every exchange with the RP2040.
        self._pwm_lock = RLock()
        self._outputs = {}
        self._inputs = {}
        self._gpio_error = None
        self._pwm_error = None
        self._pwm = None
        self._closed = False
        self._cleanup = ExitStack()
        self._pwm_port = (
            pwm_serial_port
            or os.environ.get("PWM_SERIAL_PORT")
            or DEFAULT_PWM_SERIAL_PORT
        )

        self.reconnect_pwm()

        try:
            from gpiozero import DigitalInputDevice, DigitalOutputDevice
            from gpiozero.pins.lgpio import LGPIOFactory

            with ExitStack() as cleanup:
                gpio_factory = LGPIOFactory(chip=0)
                cleanup.callback(gpio_factory.close)

                for pin in OUTPUT_PINS:
                    device = DigitalOutputDevice(
                        pin,
                        initial_value=False,
                        pin_factory=gpio_factory,
                    )
                    self._outputs[pin] = device
                    cleanup.callback(device.close)

                for pin in INPUT_PINS:
                    device = DigitalInputDevice(
                        pin,
                        pull_up=False,
                        pin_factory=gpio_factory,
                    )
                    self._inputs[pin] = device
                    cleanup.callback(device.close)

                gpio_cleanup = cleanup.pop_all()
            self._cleanup.callback(gpio_cleanup.close)
        except Exception as exc:
            self._outputs.clear()
            self._inputs.clear()
            self._gpio_error = str(exc)
            logger.warning("GPIO unavailable: %s", exc)

        # Reconnect to the RP2040 in the background whenever it is
        # unavailable, so requests never wait for a connection attempt.
        self._stop_reconnecting = Event()
        self._reconnector = None
        if pwm_reconnect_interval is not None:
            self._reconnector = Thread(
                target=self._reconnect_loop,
                args=(pwm_reconnect_interval,),
                name="rp2040-reconnect",
                daemon=True,
            )
            self._reconnector.start()

    def _reconnect_loop(self, interval):
        while not self._stop_reconnecting.wait(interval):
            if self._pwm is None:
                self.reconnect_pwm()

    def reconnect_pwm(self):
        """Try once to connect to the RP2040 if it is not connected.

        Returns True when the RP2040 is connected afterwards.
        """
        with self._pwm_lock:
            if self._closed:
                return False
            if self._pwm is not None:
                return True
        # Opening the port and the startup handshake can take several
        # seconds, so do it without holding the lock.
        try:
            pwm = PicoPwmController(self._pwm_port)
        except Exception as exc:
            message = str(exc)
            with self._pwm_lock:
                if message != self._pwm_error:
                    logger.warning("RP2040 PWM unavailable: %s", message)
                self._pwm_error = message
            return False
        with self._pwm_lock:
            if self._closed or self._pwm is not None:
                pwm.disconnect()
                return self._pwm is not None
            was_unavailable = self._pwm_error is not None
            self._pwm = pwm
            self._pwm_error = None
        if was_unavailable:
            logger.warning("RP2040 PWM connected on %s", self._pwm_port)
        return True

    def _drop_pwm(self, exc):
        # Caller holds self._pwm_lock.
        pwm, self._pwm = self._pwm, None
        self._pwm_error = f"connection lost: {exc}"
        logger.warning("RP2040 PWM connection lost: %s", exc)
        if pwm is not None:
            pwm.disconnect()

    def _read_pwm_state(self):
        with self._pwm_lock:
            if self._pwm is not None:
                try:
                    return self._pwm.get_state(), None
                except Exception as exc:
                    self._drop_pwm(exc)
            return {
                "frequency_hz": None,
                "dead_time_ns": None,
                "direction": "increment",
                "paused": True,
                "period_us": DEFAULT_TIMER_PERIOD_US,
                "pointers": [],
                "absolute_position": 32768,
            }, self._pwm_error or "not connected"

    def get_state(self):
        try:
            with self._lock:
                outputs = {
                    pin: bool(device.value)
                    for pin, device in self._outputs.items()
                }
                inputs = {
                    pin: bool(device.value)
                    for pin, device in self._inputs.items()
                }
            pwm_state, pwm_error = self._read_pwm_state()
            return {
                "outputs": outputs,
                "inputs": inputs,
                "pwm": pwm_state,
                "gpio_available": self._gpio_error is None,
                "pwm_available": pwm_error is None,
                "warnings": [
                    message
                    for message in (
                        f"GPIO unavailable: {self._gpio_error}"
                        if self._gpio_error
                        else None,
                        f"RP2040 PWM unavailable ({pwm_error}); "
                        "reconnecting automatically."
                        if pwm_error
                        else None,
                    )
                    if message is not None
                ],
            }
        except HardwareError:
            raise
        except Exception as exc:
            raise HardwareError("Could not read GPIO/PWM state") from exc

    def set_output(self, pin, value):
        if pin not in OUTPUT_PINS:
            raise ValueError("GPIO pin is not a writable output")
        if self._gpio_error is not None or pin not in self._outputs:
            raise HardwareError(
                f"GPIO is unavailable: {self._gpio_error or 'not initialized'}"
            )
        try:
            with self._lock:
                self._outputs[pin].value = value
        except Exception as exc:
            raise HardwareError(f"Could not set GPIO {pin}") from exc

    def set_pwm_settings(self, direction, paused, period_us):
        with self._pwm_lock:
            if self._pwm is None:
                raise HardwareError(
                    "RP2040 PWM is unavailable: "
                    f"{self._pwm_error or 'not connected'}"
                )
            try:
                self._pwm.set_settings(direction, paused, period_us)
            except (ValueError, PicoCommandRejected):
                raise
            except HardwareError as exc:
                self._drop_pwm(exc)
                raise
            except Exception as exc:
                self._drop_pwm(exc)
                raise HardwareError(
                    "Could not set RP2040 timer settings"
                ) from exc

    def close(self):
        self._stop_reconnecting.set()
        if self._reconnector is not None:
            self._reconnector.join(timeout=PWM_RECONNECT_JOIN_TIMEOUT_S)
        with self._lock:
            for device in self._outputs.values():
                try:
                    device.off()
                except Exception as exc:
                    logger.warning("Could not turn off GPIO output: %s", exc)
            try:
                self._cleanup.close()
            except Exception as exc:
                logger.warning("Hardware cleanup failed: %s", exc)
        with self._pwm_lock:
            self._closed = True
            pwm, self._pwm = self._pwm, None
        if pwm is not None:
            try:
                pwm.close()
            except Exception as exc:
                logger.warning("RP2040 PWM shutdown failed: %s", exc)
