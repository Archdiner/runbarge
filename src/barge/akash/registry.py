from __future__ import annotations

import re
from typing import Any

from ..kernel.images import ACCEPT, ImageInfo, ImageRef, parse_ref
from .ops import DefinitiveError, TransientError
from .transport import Response, Transport

TIMEOUT_S = 20.0


def _get(transport: Transport, url: str, headers: dict[str, str]) -> Response:
    return transport.send("GET", url, timeout=TIMEOUT_S, headers=headers)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def inspect(transport: Transport, image: str) -> ImageInfo | None:
    ref = parse_ref(image)
    base = f"https://{ref.registry}/v2/{ref.repo}"
    headers = {"Accept": ACCEPT}
    try:
        resp = _get(transport, f"{base}/manifests/{ref.tag}", headers)
        if resp.status == 401:
            token = _token(transport, resp.headers.get("WWW-Authenticate", ""), ref)
            if not token:
                return None
            headers["Authorization"] = f"Bearer {token}"
            resp = _get(transport, f"{base}/manifests/{ref.tag}", headers)
        if resp.status != 200:
            return None
        manifest = _dict(resp.json())
        if "manifests" in manifest:
            amd64 = [
                _dict(m)
                for m in manifest["manifests"]
                if _dict(_dict(m).get("platform")).get("architecture") == "amd64"
            ]
            if not amd64:
                return None
            resp = _get(transport, f"{base}/manifests/{amd64[0].get('digest')}", headers)
            if resp.status != 200:
                return None
            manifest = _dict(resp.json())
        size = sum(int(_dict(layer).get("size") or 0) for layer in manifest.get("layers") or [])
        user = ""
        config = _dict(manifest.get("config")).get("digest")
        if config:
            resp = _get(transport, f"{base}/blobs/{config}", headers)
            if resp.status == 200:
                user = str(_dict(_dict(resp.json()).get("config")).get("User") or "")
        return ImageInfo(ref, size, user)
    except (TransientError, DefinitiveError, ValueError, KeyError):
        return None


def _token(transport: Transport, challenge: str, ref: ImageRef) -> str:
    fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    realm = fields.get("realm")
    if not realm:
        return ""
    scope = fields.get("scope") or f"repository:{ref.repo}:pull"
    query = f"scope={scope}"
    if fields.get("service"):
        query += f"&service={fields['service']}"
    resp = _get(transport, f"{realm}?{query}", {})
    if resp.status != 200:
        return ""
    data = _dict(resp.json())
    return str(data.get("token") or data.get("access_token") or "")
