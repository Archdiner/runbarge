from __future__ import annotations

import hashlib
import os
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast

import requests

from ..errors import BoxError

CHUNK = 1_000_000
DOWNLOAD_STEP = 8 * CHUNK


class BoxClient:
    def __init__(self, url: str, token: str, timeout: float = 120.0):
        self.url = url.rstrip("/")
        self.headers = {"X-Box-Token": token}
        self.timeout = timeout

    def req(self, method: str, path: str, tries: int = 5, **kw: Any) -> requests.Response:
        timeout = kw.pop("timeout", self.timeout)
        last = None
        for attempt in range(tries):
            try:
                resp = requests.request(
                    method,
                    self.url + path,
                    headers=self.headers,
                    timeout=timeout,
                    **kw,
                )
            except requests.RequestException as exc:
                last = exc
                if attempt == tries - 1:
                    raise BoxError(0, str(exc)) from None
                time.sleep(2 * (attempt + 1))
                continue
            if resp.status_code in (502, 503, 504) and attempt < tries - 1:
                time.sleep(2 * (attempt + 1))
                continue
            if resp.status_code >= 400:
                raise BoxError(resp.status_code, resp.text[:300])
            return resp
        raise BoxError(0, str(last))

    @staticmethod
    def _dict(resp: requests.Response) -> dict[str, Any]:
        return cast(dict[str, Any], resp.json())

    def health(self) -> dict[str, Any]:
        return self._dict(self.req("GET", "/health"))

    def stat(self, remote: str) -> dict[str, Any]:
        return self._dict(self.req("GET", f"/stat/{quote(remote)}"))

    def sha(self, remote: str) -> str:
        return str(self._dict(self.req("GET", f"/sha/{quote(remote)}"))["sha256"])

    def files(self, path: str = "") -> list[Any]:
        return cast(list[Any], self.req("GET", f"/ls/{quote(path)}").json())

    def rm(self, remote: str) -> dict[str, Any]:
        return self._dict(self.req("POST", f"/rm/{quote(remote)}"))

    def put(self, local: str, remote: str, par: int = 8) -> int:
        size = os.path.getsize(local)
        offsets = list(range(0, size, CHUNK)) or [0]

        def one(offset: int) -> None:
            with open(local, "rb") as fh:
                fh.seek(offset)
                data = fh.read(CHUNK)
            resp = self.req(
                "PUT",
                f"/f/{quote(remote)}?offset={offset}&total={size}",
                data=data,
            )
            if resp.status_code != 200:
                raise BoxError(resp.status_code, f"put failed at {offset}")

        with ThreadPoolExecutor(par) as pool:
            list(pool.map(one, offsets))

        digest = _sha_file(local)
        self.req("POST", "/commit", json={"path": remote, "sha": digest})
        return size

    def get(self, remote: str, local: str, par: int = 8) -> int:
        info = self.stat(remote)
        if "size" not in info:
            raise BoxError(404, f"missing {remote}")
        size = int(info["size"])
        os.makedirs(os.path.dirname(os.path.abspath(local)), exist_ok=True)
        part = local + ".barge-part"
        with open(part, "wb") as fh:
            fh.truncate(size)

        def one(offset: int) -> None:
            resp = self.req(
                "GET",
                f"/f/{quote(remote)}?offset={offset}&len={DOWNLOAD_STEP}",
            )
            with open(part, "r+b") as fh:
                fh.seek(offset)
                fh.write(resp.content)

        try:
            with ThreadPoolExecutor(par) as pool:
                list(pool.map(one, range(0, size, DOWNLOAD_STEP) or [0]))
            if _sha_file(part) != self.sha(remote):
                raise BoxError(422, f"checksum mismatch for {local}")
            os.replace(part, local)
        except BaseException:
            if os.path.exists(part):
                os.remove(part)
            raise
        return size

    def run(self, name: str, cmd: str, resume: bool = False) -> dict[str, Any]:
        return self._dict(
            self.req("POST", "/run", json={"name": name, "cmd": cmd, "resume": resume})
        )

    def job(self, name: str, tail: int = 4000) -> dict[str, Any]:
        try:
            return self._dict(self.req("GET", f"/job/{quote(name)}?tail={int(tail)}", tries=2))
        except BoxError as exc:
            if exc.status == 404:
                return {"name": name, "running": False, "unknown": True}
            raise

    def jobs(self) -> dict[str, Any]:
        return self._dict(self.req("GET", "/jobs"))

    def kill(self, name: str) -> dict[str, Any]:
        return self._dict(self.req("POST", f"/kill/{quote(name)}"))

    def sh(self, cmd: str, timeout: float = 50.0) -> dict[str, Any]:
        return self._dict(
            self.req(
                "POST",
                "/sh",
                json={"cmd": cmd, "timeout": timeout},
                timeout=timeout + 20,
            )
        )


def quote(path: str) -> str:
    return urllib.parse.quote(path.lstrip("/"), safe="/")


def _sha_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()
