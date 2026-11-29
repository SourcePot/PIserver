import hmac
import secrets

from flask import Flask, jsonify, render_template, request

from hardware import (
    INPUT_PINS,
    OUTPUT_PINS,
    HardwareError,
    GpioPwmController,
)
from pico import (
    DEFAULT_PWM_FREQUENCY,
    DEFAULT_TIMER_PERIOD_US,
    MAX_TIMER_PERIOD_US,
    MIN_TIMER_PERIOD_US,
    PWM_CHANNELS,
    PWM_FREQUENCY_MAX,
    PWM_FREQUENCY_MIN,
)


def create_app(hardware=None):
    app = Flask(__name__)
    app.config["CSRF_TOKEN"] = secrets.token_urlsafe(32)
    if hardware is None:
        hardware = GpioPwmController()
    app.config["HARDWARE"] = hardware

    @app.before_request
    def require_csrf_token():
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            token = request.headers.get("X-CSRF-Token", "")
            if not hmac.compare_digest(token, app.config["CSRF_TOKEN"]):
                return jsonify(error="Invalid CSRF token"), 403

    @app.get("/")
    def index():
        response = app.make_response(
            render_template(
                "index.html",
                csrf_token=app.config["CSRF_TOKEN"],
                output_pins=OUTPUT_PINS,
                input_pins=INPUT_PINS,
                pwm_channels=PWM_CHANNELS,
                default_frequency_khz=DEFAULT_PWM_FREQUENCY // 1000,
                min_frequency_khz=PWM_FREQUENCY_MIN // 1000,
                max_frequency_khz=PWM_FREQUENCY_MAX // 1000,
                default_motion_frequency=(
                    f"{1_000_000 / (1024 * DEFAULT_TIMER_PERIOD_US):.2f}"
                ),
                min_motion_frequency=(
                    f"{1_000_000 / (1024 * MAX_TIMER_PERIOD_US):.2f}"
                ),
                max_motion_frequency=(
                    f"{1_000_000 / (1024 * MIN_TIMER_PERIOD_US):.2f}"
                ),
            )
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/state")
    def state():
        try:
            return jsonify(app.config["HARDWARE"].get_state())
        except HardwareError as exc:
            app.logger.exception("GPIO/PWM state read failed")
            return jsonify(error=str(exc)), 503

    @app.post("/api/gpio/<int:pin>")
    def set_gpio(pin):
        if pin not in OUTPUT_PINS:
            return jsonify(error="GPIO pin is not a writable output"), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or type(body.get("value")) is not bool:
            return jsonify(error="Expected JSON boolean field 'value'"), 400
        try:
            app.config["HARDWARE"].set_output(pin, body["value"])
            return jsonify(pin=pin, value=body["value"])
        except HardwareError as exc:
            app.logger.exception("GPIO output update failed")
            return jsonify(error=str(exc)), 503

    @app.post("/api/pwm/frequency")
    def set_pwm_frequency():
        body = request.get_json(silent=True)
        frequency = body.get("frequency_hz") if isinstance(body, dict) else None
        if (
            isinstance(frequency, bool)
            or not isinstance(frequency, int)
            or not PWM_FREQUENCY_MIN <= frequency <= PWM_FREQUENCY_MAX
        ):
            return jsonify(
                error=(
                    f"frequency_hz must be an integer from "
                    f"{PWM_FREQUENCY_MIN} to {PWM_FREQUENCY_MAX}"
                )
            ), 400
        try:
            app.config["HARDWARE"].set_pwm_frequency(frequency)
            return jsonify(frequency_hz=frequency)
        except HardwareError as exc:
            app.logger.exception("PWM frequency update failed")
            return jsonify(error=str(exc)), 503

    @app.post("/api/pwm/settings")
    def set_pwm_settings():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error="Expected JSON waveform settings"), 400

        direction = body.get("direction")
        if direction not in ("increment", "decrement"):
            return jsonify(
                error="direction must be increment or decrement"
            ), 400
        paused = body.get("paused")
        if type(paused) is not bool:
            return jsonify(error="paused must be a boolean"), 400
        period_us = body.get("period_us")
        if (
            isinstance(period_us, bool)
            or not isinstance(period_us, int)
            or not MIN_TIMER_PERIOD_US <= period_us <= MAX_TIMER_PERIOD_US
        ):
            return jsonify(
                error=(
                    f"period_us must be an integer from "
                    f"{MIN_TIMER_PERIOD_US} to {MAX_TIMER_PERIOD_US}"
                )
            ), 400
        try:
            app.config["HARDWARE"].set_pwm_settings(
                direction,
                paused,
                period_us,
            )
            return jsonify(
                direction=direction,
                paused=paused,
                period_us=period_us,
            )
        except HardwareError as exc:
            app.logger.exception("PWM timer settings update failed")
            return jsonify(error=str(exc)), 503

    return app
