from app import create_app
from hardware import GpioPwmController


def main():
    hardware = GpioPwmController()
    app = create_app(hardware)
    try:
        app.run(host="0.0.0.0", port=8000, debug=False, threaded=True)
    finally:
        hardware.close()


if __name__ == "__main__":
    main()
