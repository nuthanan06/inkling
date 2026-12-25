"""Configuration from the environment. Any problem stops the collector before it starts."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

_APP_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_EVENT_NAME = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+")


class ConfigError(Exception):
    """Every problem found, one per line, naming the variable."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Config:
    write_keys: Mapping[str, str]
    """Write key -> the app its events belong to."""
    allowed_origins: tuple[str, ...] = ("*",)
    known_events: frozenset[str] | None = None
    """The tracking plan's event names. None accepts every valid name."""
    host: str = "0.0.0.0"
    port: int = 8080
    shutdown_timeout: int = 25
    """Seconds to let in-flight requests finish after SIGTERM."""

    def __repr__(self) -> str:
        # Never show the keys, e.g. in a traceback or a log line.
        apps = sorted(set(self.write_keys.values()))
        return (
            f"Config(apps={apps}, allowed_origins={self.allowed_origins}, host={self.host!r}, "
            f"port={self.port}, known_events={'set' if self.known_events else None})"
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Config:
        """Read the variables in the README's configuration table, or raise ConfigError."""
        problems: list[str] = []
        write_keys = _write_keys(env.get("WRITE_KEYS", ""), problems)
        origins = _origins(env.get("ALLOWED_ORIGINS", "*"), problems)
        known = _known_events(env.get("KNOWN_EVENTS"), problems)
        port = _number(env, "PORT", "8080", int, problems, low=1, high=65535)
        timeout = _number(env, "SHUTDOWN_TIMEOUT", "25", int, problems, low=0, high=3600)
        if problems:
            raise ConfigError(problems)
        return cls(
            write_keys=write_keys,
            allowed_origins=origins,
            known_events=known,
            host=env.get("HOST", "0.0.0.0"),
            port=int(port),
            shutdown_timeout=int(timeout),
        )


def _split(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _write_keys(value: str, problems: list[str]) -> dict[str, str]:
    """WRITE_KEYS="wk_abc=ssicsim,wk_xyz=demo". Problems name the entry by position, not by
    its text, so a key never ends up in a log."""
    if not _split(value):  # unset, blank, or only commas: no key would ever be accepted
        problems.append('WRITE_KEYS: not set. Set it to key=app pairs, e.g. "wk_abc=ssicsim,wk_xyz=demo"')
        return {}
    keys: dict[str, str] = {}
    for position, entry in enumerate(_split(value), start=1):
        key, sep, app = (part.strip() for part in entry.partition("="))
        if not sep or not key or not app:
            problems.append(f"WRITE_KEYS: entry {position} isn't key=app")
        elif re.search(r"\s", key):
            problems.append(f"WRITE_KEYS: entry {position}'s key contains a space")
        elif not _APP_NAME.fullmatch(app):
            # No value in the message: a key and app swapped by mistake would print the key.
            problems.append(f"WRITE_KEYS: entry {position}'s app must be lowercase letters, digits, - or _")
        elif key in keys:
            problems.append(f"WRITE_KEYS: entry {position} repeats an earlier key")
        else:
            keys[key] = app
    return keys


def _origins(value: str, problems: list[str]) -> tuple[str, ...]:
    # Browsers send the Origin header in lowercase, so https://App.Example.com would never match.
    origins = [origin.lower() for origin in _split(value)]
    if origins == ["*"]:
        return ("*",)
    if not origins:
        problems.append('ALLOWED_ORIGINS: empty. Use "*" or origins like https://app.example.com')
    for origin in origins:
        if origin == "*":
            problems.append('ALLOWED_ORIGINS: "*" must be the only entry')
            continue
        try:
            parts = urlsplit(origin)
        except ValueError:  # e.g. http://[bad, an unclosed IPv6 bracket
            parts = urlsplit("")
        if (
            parts.scheme not in ("http", "https")
            or not parts.netloc
            or origin != f"{parts.scheme}://{parts.netloc}"
        ):
            problems.append(
                f"ALLOWED_ORIGINS: {origin!r} isn't an origin like https://app.example.com (no path or /)"
            )
    return tuple(origins)


def _known_events(value: str | None, problems: list[str]) -> frozenset[str] | None:
    if value is None:
        return None
    names = _split(value)
    if not names:
        problems.append("KNOWN_EVENTS: set but empty. Leave it unset to accept every event name")
    for name in names:
        if not _EVENT_NAME.fullmatch(name) or len(name) > 64:
            problems.append(f"KNOWN_EVENTS: {name!r} isn't an object_action event name")
    return frozenset(names)


def _number(
    env: Mapping[str, str],
    name: str,
    default: str,
    kind: type[int] | type[float],
    problems: list[str],
    *,
    low: float,
    high: float,
) -> float:
    text = env.get(name, default)
    try:
        number = kind(text)
    except ValueError:
        problems.append(f"{name}: {text!r} isn't a number")
        return 0
    if not low <= number <= high:
        problems.append(f"{name}: {text} must be from {low:g} to {high:g}")
    return number
