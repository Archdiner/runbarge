from __future__ import annotations

import json
import signal
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import FrameType
from typing import Any, NoReturn

from ...kernel.outcome import InvalidInput, signal_exit

HANDLED_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


class Interrupted(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(f"signal {signum}")
        self.signum = signum

    @property
    def exit_code(self) -> int:
        return signal_exit(self.signum)


def out(text: str) -> None:
    sys.stdout.write(text if text.endswith("\n") or not text else text + "\n")
    sys.stdout.flush()


def write_raw(text: str) -> None:
    if text:
        sys.stdout.write(text)
        sys.stdout.flush()


def err(text: str) -> None:
    sys.stderr.write(text if text.endswith("\n") or not text else text + "\n")
    sys.stderr.flush()


def emit_json(document: Any) -> None:
    sys.stdout.write(json.dumps(document, indent=1, sort_keys=True, default=str) + "\n")
    sys.stdout.flush()


def read_message() -> tuple[Any, bool] | None:
    stream = sys.stdin.buffer
    line = stream.readline()
    while line in (b"\r\n", b"\n"):
        line = stream.readline()
    if not line:
        return None
    if line.lstrip().startswith(b"{"):
        return json.loads(line), False
    headers = {}
    while line not in (b"\r\n", b"\n", b""):
        key, _, value = line.decode("latin-1").partition(":")
        headers[key.strip().lower()] = value.strip()
        line = stream.readline()
    length = int(headers.get("content-length", "0"))
    if not length:
        return None
    return json.loads(stream.read(length)), True


def write_message(document: Any, framed: bool) -> None:
    raw = json.dumps(document, default=str).encode()
    if framed:
        sys.stdout.buffer.write(f"Content-Length: {len(raw)}\r\n\r\n".encode() + raw)
    else:
        sys.stdout.buffer.write(raw + b"\n")
    sys.stdout.buffer.flush()


def prompt_secret(label: str) -> str:
    msg = "no interactive terminal available for API key prompt; set AKASH_API_KEY or run in a TTY"
    if not sys.stdin.isatty():
        raise InvalidInput(msg)
    import getpass

    try:
        return getpass.getpass(label, stream=sys.stderr)
    except (EOFError, OSError):
        raise InvalidInput(msg) from None


def _raise(signum: int, frame: FrameType | None) -> NoReturn:
    raise Interrupted(signum)


@contextmanager
def signals() -> Iterator[None]:
    previous = {}
    for sig in HANDLED_SIGNALS:
        try:
            previous[sig] = signal.signal(sig, _raise)
        except ValueError:
            continue
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def run(main: Callable[[list[str]], int]) -> NoReturn:
    sys.exit(main(sys.argv[1:]))
