import logging
import os
from contextlib import ExitStack
from threading import RLock

from hardware_errors import HardwareError
from pico import (
    DEFAULT_PWM_FREQUENCY,
    DEFAULT_PWM_SERIAL_PORT,
    DEFAULT_TIMER_PERIOD_US,
    PicoPwmController,
)


OUTPUT_PINS = (17, 18, 22, 23)
INPUT_PINS = (24, 27)

logger = logging.getLogger(__name__)


class GpioPwmController:
    def __init__(self, pwm_serial_port=None):
        self._lock = RLock()
        self._outputs = {}
        self._inputs = {}
        self._gpio_error = None
        self._pwm_error = None
        self._pwm = None
        self._cleanup = ExitStack()
        port = (
            pwm_serial_port
            or os.environ.get("PWM_SERIAL_PORT")
            or DEFAULT_PWM_SERIAL_PORT
        )

        try:
            self._pwm = PicoPwmController(port)
        except Exception as exc:
            self._pwm_error = str(exc)
            logger.warning("RP2040 PWM unavailable: %s", exc)
        else:
            self._cleanup.callback(self._pwm.close)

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
                pwm_state = (
                    self._pwm.get_state()
                    if self._pwm is not None
                    else {
                        "channels": {},
                        "frequency_hz": DEFAULT_PWM_FREQUENCY,
                        "direction": "increment",
                        "paused": True,
                        "period_us": DEFAULT_TIMER_PERIOD_US,
                        "pointers": [],
                        "absolute_position": 32768,
                    }
                )
            return {
                "outputs": outputs,
                "inputs": inputs,
                "pwm": pwm_state,
                "gpio_available": self._gpio_error is None,
                "pwm_available": self._pwm_error is None,
                "warnings": [
                    message
                    for message in (
                        f"GPIO unavailable: {self._gpio_error}"
                        if self._gpio_error
                        else None,
                        f"RP2040 PWM unavailable: {self._pwm_error}"
                        if self._pwm_error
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

    def set_pwm_frequency(self, frequency_hz):
        if self._pwm is None:
            raise HardwareError(
                "RP2040 PWM is unavailable: "
                f"{self._pwm_error or 'not initialized'}"
            )
        try:
            self._pwm.set_frequency(frequency_hz)
        except ValueError:
            raise
        except HardwareError:
            raise
        except Exception as exc:
            raise HardwareError(
                "Could not set RP2040 PWM frequency"
            ) from exc

    def set_pwm_settings(self, direction, paused, period_us):
        if self._pwm is None:
            raise HardwareError(
                "RP2040 PWM is unavailable: "
                f"{self._pwm_error or 'not initialized'}"
            )
        try:
            self._pwm.set_settings(direction, paused, period_us)
        except ValueError:
            raise
        except HardwareError:
            raise
        except Exception as exc:
            raise HardwareError("Could not set RP2040 timer settings") from exc

    def close(self):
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
