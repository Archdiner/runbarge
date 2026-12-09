class BargeError(Exception):
    pass


class ConfigError(BargeError):
    pass


class BudgetError(BargeError):
    pass


class NoBid(BargeError):
    def __init__(self, message: str, next_steps: list[str] | None = None):
        super().__init__(message)
        self.next_steps = list(next_steps or [])


class Cancelled(BargeError):
    pass


class StartFailed(BargeError):
    pass


class BootFailed(StartFailed):
    pass


class SetupFailed(BargeError):
    pass


class CloseFailed(BargeError):
    pass


class Crash(BaseException):
    pass


class BoxError(BargeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"box HTTP {status}: {message}")
        self.status = status
        self.message = message


class AkashError(BargeError):
    def __init__(self, status: int, message: str, code: str = ""):
        super().__init__(f"akash HTTP {status} {code}: {message}")
        self.status = status
        self.message = message
        self.code = code


class JobLost(BargeError):
    exit_code = 3


class Unreachable(BargeError):
    exit_code = 4
