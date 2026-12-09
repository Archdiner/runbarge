from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import requests

from .ops import DefinitiveError, TransientError

USER_AGENT = "barge/0.2"


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)

    def json(self) -> Any:
        try:
            return json.loads(self.body or b"null")
        except ValueError:
            return None

    def text(self, limit: int = 300) -> str:
        return self.body[:limit].decode("utf-8", "replace")


class Transport(Protocol):
    def send(
        self,
        method: str,
        url: str,
        *,
        timeout: float,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
        data: bytes | None = None,
    ) -> Response: ...


class RequestsTransport:
    def __init__(self) -> None:
        self.session = requests.Session()

    def send(
        self,
        method: str,
        url: str,
        *,
        timeout: float,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
        data: bytes | None = None,
    ) -> Response:
        try:
            resp = self.session.request(
                method,
                url,
                headers={"User-Agent": USER_AGENT, **dict(headers or {})},
                json=json_body,
                data=data,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise TransientError(0, f"network: {type(exc).__name__}: {exc}") from None
        return Response(resp.status_code, resp.content, dict(resp.headers))


def raise_for_status(resp: Response, what: str) -> Response:
    if resp.status < 400:
        return resp
    raise classify(resp, what)


def classify(resp: Response, what: str) -> Exception:
    data = resp.json()
    code = str(data.get("code", "")) if isinstance(data, dict) else ""
    message = ""
    if isinstance(data, dict):
        message = str(data.get("message") or data.get("error") or "")
    message = message or resp.text()
    if resp.status == 429 or resp.status >= 500:
        return TransientError(resp.status, f"{what}: {message}")
    return DefinitiveError(resp.status, f"{what}: {message}", code)
