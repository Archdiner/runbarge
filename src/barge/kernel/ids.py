from __future__ import annotations

import re
from typing import NewType

from .outcome import InvalidInput

InstallId = NewType("InstallId", str)
RunToken = NewType("RunToken", str)
RunId = NewType("RunId", str)
BoxName = NewType("BoxName", str)
JobName = NewType("JobName", str)
Dseq = NewType("Dseq", str)
CommitSha = NewType("CommitSha", str)
UploadId = NewType("UploadId", str)
RelRemotePath = NewType("RelRemotePath", str)

_HEX16 = re.compile(r"[0-9a-f]{16}")
_SHA = re.compile(r"[0-9a-f]{64}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
_DSEQ = re.compile(r"[0-9]{1,20}")
_UPLOAD = re.compile(r"[0-9a-f]{16,32}")


def install_id(raw: str) -> InstallId:
    if not _HEX16.fullmatch(raw):
        raise InvalidInput(f"installation id must be 16 hex characters, got {raw!r}")
    return InstallId(raw)


def run_token(raw: str) -> RunToken:
    if not _HEX16.fullmatch(raw):
        raise InvalidInput(f"run token must be 16 hex characters, got {raw!r}")
    return RunToken(raw)


def run_id(installation: InstallId, token: RunToken) -> RunId:
    return RunId(f"{installation}:{token}")


def parse_run_id(raw: str) -> RunId:
    installation, sep, token = raw.partition(":")
    if not sep:
        raise InvalidInput(f"run id must be INSTALL:TOKEN, got {raw!r}")
    return run_id(install_id(installation), run_token(token))


def run_install(rid: RunId) -> InstallId:
    return InstallId(rid.partition(":")[0])


def box_name(raw: str) -> BoxName:
    if not _NAME.fullmatch(raw) or ".." in raw:
        raise InvalidInput(
            f"box name {raw!r} must be 1 to 63 letters, digits, '_', '.' or '-', "
            "starting with a letter or digit"
        )
    return BoxName(raw)


def job_name(raw: str) -> JobName:
    if not _NAME.fullmatch(raw) or ".." in raw:
        raise InvalidInput(
            f"job name {raw!r} must be 1 to 63 letters, digits, '_', '.' or '-', "
            "starting with a letter or digit"
        )
    return JobName(raw)


def dseq(raw: str | int) -> Dseq:
    text = str(raw)
    if not _DSEQ.fullmatch(text):
        raise InvalidInput(f"dseq must be digits, got {text!r}")
    return Dseq(text)


def commit_sha(raw: str) -> CommitSha:
    if not _SHA.fullmatch(raw):
        raise InvalidInput("sha256 must be 64 lowercase hex characters")
    return CommitSha(raw)


def upload_id(raw: str) -> UploadId:
    if not _UPLOAD.fullmatch(raw):
        raise InvalidInput("upload id must be 16 to 32 lowercase hex characters")
    return UploadId(raw)


def rel_remote_path(raw: str) -> RelRemotePath:
    text = raw.strip()
    if text.startswith("/w/"):
        text = text[3:]
    text = text.strip("/")
    if not text or text == ".":
        raise InvalidInput("a remote path must name a file or folder under /w, not /w itself")
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts) or "\x00" in text:
        raise InvalidInput(f"remote path {raw!r} may not contain '..', '.' or empty parts")
    return RelRemotePath(text)


def rel_remote_dir(raw: str) -> RelRemotePath:
    if raw.strip() in ("", ".", "/", "/w", "/w/"):
        return RelRemotePath("")
    return rel_remote_path(raw)
