from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import requests

PULL_MB_S = 8.0
ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


@dataclass(frozen=True)
class ImageRef:
    registry: str
    repo: str
    tag: str


@dataclass(frozen=True)
class ImageInfo:
    ref: ImageRef
    size_bytes: int
    user: str


def parse_ref(image: str) -> ImageRef:
    name, _, digest = image.partition("@")
    first = name.split("/", 1)[0]
    if "/" in name and ("." in first or ":" in first or first == "localhost"):
        registry, path = name.split("/", 1)
    else:
        registry, path = "registry-1.docker.io", name
    tag = "latest"
    if ":" in path.rsplit("/", 1)[-1]:
        path, tag = path.rsplit(":", 1)
    if registry == "registry-1.docker.io" and "/" not in path:
        path = f"library/{path}"
    return ImageRef(registry, path, digest or tag)


def pull_estimate_s(size_bytes: int, mb_s: float = PULL_MB_S) -> float:
    return size_bytes / 1e6 / mb_s


def start_timeout_min(default_min: float, size_bytes: int) -> float:
    needed = math.ceil((pull_estimate_s(size_bytes) * 1.5 + 300) / 60)
    return max(float(default_min), float(needed))


def preflight_note(info: ImageInfo, max_usd_hr: float, timeout_min: float) -> str:
    est = pull_estimate_s(info.size_bytes)
    parts = [
        f"image is {_size(info.size_bytes)} compressed: expect about "
        f"{math.ceil(est / 60)} min to download, up to ${max_usd_hr * est / 3600:.2f} "
        f"before your code runs; start timeout {timeout_min:g} min"
    ]
    if info.user not in ("", "0", "root", "0:0", "root:root"):
        parts.append(
            f"the image runs as user {info.user}; if it cannot write /w, barge uses /tmp/w "
            "and --persist is not used"
        )
    return ". ".join(parts)


def _size(size_bytes: int) -> str:
    if size_bytes >= 1e9:
        return f"{size_bytes / 1e9:.1f} GB"
    return f"{max(1, round(size_bytes / 1e6))} MB"


Get = Callable[..., Any]


def inspect(image: str, get: Get = requests.get, timeout: float = 20.0) -> ImageInfo | None:
    ref = parse_ref(image)
    base = f"https://{ref.registry}/v2/{ref.repo}"
    headers = {"Accept": ACCEPT, "User-Agent": "barge"}
    try:
        resp = get(f"{base}/manifests/{ref.tag}", headers=headers, timeout=timeout)
        if resp.status_code == 401:
            token = _token(resp.headers.get("WWW-Authenticate", ""), ref, get, timeout)
            if not token:
                return None
            headers["Authorization"] = f"Bearer {token}"
            resp = get(f"{base}/manifests/{ref.tag}", headers=headers, timeout=timeout)
        if resp.status_code != 200:
            return None
        manifest = resp.json()
        if "manifests" in manifest:
            amd64 = [
                m
                for m in manifest["manifests"]
                if (m.get("platform") or {}).get("architecture") == "amd64"
            ]
            if not amd64:
                return None
            resp = get(f"{base}/manifests/{amd64[0]['digest']}", headers=headers, timeout=timeout)
            if resp.status_code != 200:
                return None
            manifest = resp.json()
        size = sum(int(layer.get("size") or 0) for layer in manifest.get("layers") or [])
        user = ""
        config = (manifest.get("config") or {}).get("digest")
        if config:
            resp = get(f"{base}/blobs/{config}", headers=headers, timeout=timeout)
            if resp.status_code == 200:
                user = str((resp.json().get("config") or {}).get("User") or "")
        return ImageInfo(ref, size, user)
    except (requests.RequestException, ValueError, KeyError):
        return None


def _token(challenge: str, ref: ImageRef, get: Get, timeout: float) -> str:
    fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    realm = fields.get("realm")
    if not realm:
        return ""
    params = {"scope": fields.get("scope") or f"repository:{ref.repo}:pull"}
    if fields.get("service"):
        params["service"] = fields["service"]
    resp = get(realm, params=params, timeout=timeout)
    if resp.status_code != 200:
        return ""
    data = resp.json()
    return str(data.get("token") or data.get("access_token") or "")
