"""Exceptions, small enough to branch on without guessing."""


class SkyGPUError(Exception):
    """Base class."""


class ConfigError(SkyGPUError):
    pass


class BudgetError(SkyGPUError):
    pass


class NoBid(SkyGPUError):
    pass


class StartFailed(SkyGPUError):
    pass


class BoxError(SkyGPUError):
    def __init__(self, status: int, message: str):
        super().__init__(f"box HTTP {status}: {message}")
        self.status = status
        self.message = message


class AkashError(SkyGPUError):
    def __init__(self, status: int, message: str, code: str = ""):
        super().__init__(f"akash HTTP {status} {code}: {message}")
        self.status = status
        self.message = message
        self.code = code


class JobLost(SkyGPUError):
    """The job disappeared with a container restart and did not resume."""

    exit_code = 3


class Unreachable(SkyGPUError):
    """The box stopped answering for longer than the caller allowed."""

    exit_code = 4
