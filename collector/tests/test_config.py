from __future__ import annotations

import pytest

from collector import Config, ConfigError


def problems(**env: str) -> list[str]:
    with pytest.raises(ConfigError) as caught:
        Config.from_env({"WRITE_KEYS": "wk_abc=ssicsim", "STORE": "memory", **env})
    return caught.value.problems


DB = "postgresql://collector:s3cret_pw@db.internal:5432/inkling"


def test_a_full_configuration() -> None:
    config = Config.from_env(
        {
            "WRITE_KEYS": " wk_abc=ssicsim, wk_xyz = demo ,",
            "ALLOWED_ORIGINS": "https://app.example.com,http://localhost:3000",
            "KNOWN_EVENTS": "csv_exported,delegate_updated",
            "HOST": "127.0.0.1",
            "PORT": "9000",
            "SHUTDOWN_TIMEOUT": "3",
            "STORE": "memory",
        }
    )
    assert config.write_keys == {"wk_abc": "ssicsim", "wk_xyz": "demo"}
    assert config.allowed_origins == ("https://app.example.com", "http://localhost:3000")
    assert config.known_events == frozenset({"csv_exported", "delegate_updated"})
    assert (config.host, config.port, config.shutdown_timeout) == ("127.0.0.1", 9000, 3)
    assert (config.store, config.database_url) == ("memory", None)


def test_defaults() -> None:
    config = Config.from_env({"WRITE_KEYS": "wk_abc=ssicsim", "DATABASE_URL": DB})
    assert (config.store, config.database_url) == ("postgres", DB)
    assert config.allowed_origins == ("*",)
    assert config.known_events is None
    assert (config.host, config.port, config.shutdown_timeout) == ("0.0.0.0", 8080, 25)


@pytest.mark.parametrize("env", [{}, {"WRITE_KEYS": ""}, {"WRITE_KEYS": ","}, {"WRITE_KEYS": " , ,"}])
def test_write_keys_are_required(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError) as caught:
        Config.from_env({"STORE": "memory", **env})
    assert caught.value.problems == [
        'WRITE_KEYS: not set. Set it to key=app pairs, e.g. "wk_abc=ssicsim,wk_xyz=demo"'
    ]


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ("wk_secret_1", "WRITE_KEYS: entry 1 isn't key=app"),
        ("wk_a=ssicsim,=demo", "WRITE_KEYS: entry 2 isn't key=app"),
        ("wk_a=ssicsim,wk_secret_2=", "WRITE_KEYS: entry 2 isn't key=app"),
        ("wk a=ssicsim", "WRITE_KEYS: entry 1's key contains a space"),
        ("wk_a=b=c", "WRITE_KEYS: entry 1's app must be lowercase letters, digits, - or _"),
        # key and app swapped: the key is in the app's place, and must not be printed
        ("demo=wk_secret_LIVE_9f8a7", "WRITE_KEYS: entry 1's app must be lowercase letters, digits, - or _"),
        ("wk_a=SSICSIM", "WRITE_KEYS: entry 1's app must be lowercase letters, digits, - or _"),
        ("wk_a=ssicsim,wk_a=demo", "WRITE_KEYS: entry 2 repeats an earlier key"),
    ],
)
def test_bad_write_keys_are_named_by_position_never_by_key(value: str, problem: str) -> None:
    found = problems(WRITE_KEYS=value)
    assert found == [problem]
    assert "wk_secret" not in "".join(found)


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ("", 'ALLOWED_ORIGINS: empty. Use "*" or origins like https://app.example.com'),
        ("*,https://a.com", 'ALLOWED_ORIGINS: "*" must be the only entry'),
        ("https://a.com/", "ALLOWED_ORIGINS: 'https://a.com/' isn't an origin"),
        ("https://a.com/app", "ALLOWED_ORIGINS: 'https://a.com/app' isn't an origin"),
        ("a.com", "ALLOWED_ORIGINS: 'a.com' isn't an origin"),
        ("ftp://a.com", "ALLOWED_ORIGINS: 'ftp://a.com' isn't an origin"),
        ("http://[bad", "ALLOWED_ORIGINS: 'http://[bad' isn't an origin"),
    ],
)
def test_bad_origins(value: str, problem: str) -> None:
    [found] = problems(ALLOWED_ORIGINS=value)
    assert found.startswith(problem)


def test_origins_are_lowercased_as_browsers_send_them() -> None:
    config = Config.from_env(
        {"WRITE_KEYS": "wk_a=demo", "ALLOWED_ORIGINS": "https://App.Example.com", "STORE": "memory"}
    )
    assert config.allowed_origins == ("https://app.example.com",)


def test_bad_known_events_and_numbers() -> None:
    assert problems(KNOWN_EVENTS=" , ") == [
        "KNOWN_EVENTS: set but empty. Leave it unset to accept every event name"
    ]
    assert problems(KNOWN_EVENTS="signup") == ["KNOWN_EVENTS: 'signup' isn't an object_action event name"]
    assert problems(PORT="http") == ["PORT: 'http' isn't a number"]
    assert problems(PORT="70000") == ["PORT: 70000 must be from 1 to 65535"]
    assert problems(SHUTDOWN_TIMEOUT="1.5") == ["SHUTDOWN_TIMEOUT: '1.5' isn't a number"]
    assert problems(SHUTDOWN_TIMEOUT="-1") == ["SHUTDOWN_TIMEOUT: -1 must be from 0 to 3600"]


def test_every_problem_is_reported_at_once() -> None:
    with pytest.raises(ConfigError) as caught:
        Config.from_env({"ALLOWED_ORIGINS": "a.com", "PORT": "x"})
    assert [p.split(":")[0] for p in caught.value.problems] == [
        "WRITE_KEYS",
        "ALLOWED_ORIGINS",
        "PORT",
        "DATABASE_URL",
    ]


def test_repr_never_shows_keys_or_the_database_password() -> None:
    config = Config.from_env({"WRITE_KEYS": "wk_secret_1=ssicsim,wk_secret_2=demo", "DATABASE_URL": DB})
    assert "wk_secret" not in repr(config)
    assert "s3cret_pw" not in repr(config)
    assert "ssicsim" in repr(config)


@pytest.mark.parametrize(
    ("env", "problem"),
    [
        ({}, "DATABASE_URL: not set. Set it to postgresql://user:password@host/db, or STORE=memory"),
        ({"STORE": "postgres", "DATABASE_URL": "  "}, "DATABASE_URL: not set."),
        ({"DATABASE_URL": "mysql://u:s3cret_pw@h/db"}, "DATABASE_URL: isn't a postgresql://"),
        ({"DATABASE_URL": "postgresql://u:s3cret_pw@[bad"}, "DATABASE_URL: isn't a postgresql://"),
        ({"STORE": "sqlite"}, "STORE: 'sqlite' must be postgres or memory"),
    ],
)
def test_bad_storage_settings_never_show_the_url(env: dict[str, str], problem: str) -> None:
    with pytest.raises(ConfigError) as caught:
        Config.from_env({"WRITE_KEYS": "wk_abc=ssicsim", **env})
    [found] = caught.value.problems
    assert found.startswith(problem)
    assert "s3cret_pw" not in found


def test_store_memory_ignores_the_database_url() -> None:
    config = Config.from_env({"WRITE_KEYS": "wk_abc=ssicsim", "STORE": " Memory ", "DATABASE_URL": "junk"})
    assert (config.store, config.database_url) == ("memory", None)
