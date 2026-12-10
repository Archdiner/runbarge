from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..kernel.outcome import InvalidInput
from ..kernel.settings import Settings, parse_settings

CONFIG_PATH = Path.home() / ".config" / "barge" / "config.toml"
DEFAULT_STATE = Path.home() / ".local" / "share" / "barge"
SERVICE = "barge"
USER = "akash"


def config_path(env: Mapping[str, str] | None = None) -> Path:
    """Return the config file path, honoring an explicit BARGE_CONFIG override."""
    env = env if env is not None else os.environ
    raw = env.get("BARGE_CONFIG")
    return Path(raw).expanduser() if raw else CONFIG_PATH


def default_state_dir(env: Mapping[str, str] | None = None) -> Path:
    """Return the state directory without reading config.toml."""
    env = env if env is not None else os.environ
    raw = env.get("BARGE_STATE_DIR")
    return Path(raw).expanduser() if raw else DEFAULT_STATE


def load_settings(path: Path | None = None, env: Mapping[str, str] | None = None) -> Settings:
    env = env if env is not None else os.environ
    path = path or config_path(env)
    data: dict[str, Any] = {}
    if path.exists():
        try:
            with path.open("rb") as fh:
                data = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise InvalidInput(f"{path} is not valid TOML: {exc}") from None
        except OSError as exc:
            raise InvalidInput(f"cannot read config file {path}: {exc}") from None
    return parse_settings(data, env, DEFAULT_STATE)


def file_key(path: Path | None = None) -> str:
    path = path or CONFIG_PATH
    if not path.exists():
        return ""
    try:
        with path.open("rb") as fh:
            return str(tomllib.load(fh).get("api_key", ""))
    except (tomllib.TOMLDecodeError, OSError):
        return ""


def keyring_key() -> str:
    try:
        import keyring

        return keyring.get_password(SERVICE, USER) or ""
    except Exception:
        return ""


def store_keyring_key(key: str) -> None:
    try:
        import keyring

        keyring.set_password(SERVICE, USER, key)
    except Exception as exc:
        raise InvalidInput(
            f"no OS keychain is available ({type(exc).__name__}); "
            "set AKASH_API_KEY in your shell or add api_key to "
            "~/.config/barge/config.toml (chmod 600)"
        ) from None


def delete_keyring_key() -> bool:
    try:
        import keyring

        if keyring.get_password(SERVICE, USER):
            keyring.delete_password(SERVICE, USER)
            return True
    except Exception:
        return False
    return False


def api_key(env: Mapping[str, str] | None = None) -> tuple[str, str]:
    env = env if env is not None else os.environ
    if env.get("AKASH_API_KEY"):
        return env["AKASH_API_KEY"], "AKASH_API_KEY"
    found = keyring_key()
    if found:
        return found, "keyring"
    found = file_key(config_path(env))
    if found:
        return found, "config"
    return "", "missing"
