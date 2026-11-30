class HardwareError(RuntimeError):
    pass


class PicoCommandRejected(HardwareError):
    """The RP2040 answered with ERR: the connection itself is working."""

    def __init__(self, detail):
        super().__init__(f"RP2040 rejected command: {detail}")
        self.detail = detail
