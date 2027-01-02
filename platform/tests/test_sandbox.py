"""The sandbox, with real containers, and the fresh clone each run works in."""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path

import pytest

from evals.repo import DOCKERFILE, make_repo
from inkling.repo import AppRepo, RepoUnusable, Suite, fresh_clone, git, load_repo
from inkling.sandbox import LABEL, Sandbox, SandboxUnavailable
from tests.conftest import needs_docker
from tests.portal import copy_portal

pytestmark = pytest.mark.anyio


async def python(root: Path, code: str, *, seconds: int = 60) -> tuple[bool, str, str]:
    """Run some Python where the app's tests would run."""
    suite = Suite(dockerfile=DOCKERFILE, command=["python", "-c", code], seconds=seconds)
    ran = await (await Sandbox.build(suite, root)).run(root)
    return ran.passed, ran.output.strip(), ran.why


@needs_docker
async def test_the_apps_tests_run_on_the_files_given(tmp_path: Path) -> None:
    portal = copy_portal(tmp_path / "portal")
    suite = Suite(dockerfile=DOCKERFILE, command=["python", "-m", "pytest", "-q"])
    sandbox = await Sandbox.build(suite, portal)

    passed, failed = await asyncio.gather(
        sandbox.run(portal),
        sandbox.run(portal, add={"tests/test_new.py": b"def test_it():\n    assert 1 == 2\n"}),
    )

    assert passed.passed and "7 passed" in passed.output
    assert not failed.passed and "assert 1 == 2" in failed.output and "exit code 1" in str(failed)
    assert not (portal / "tests/test_new.py").exists()
    assert _containers() == []


@needs_docker
async def test_it_has_no_network_secrets_or_privileges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "a-secret")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/config").write_text("")

    passed, printed, _ = await python(
        tmp_path,
        "import os, socket\n"
        "print(os.getuid(), 'a-secret' in str(os.environ), os.path.exists('.git'))\n"
        "print(next(l.split()[1] for l in open('/proc/self/status') if l.startswith('CapEff')))\n"
        "open('written', 'w').write('the app folder can be written to')\n"
        "try: socket.create_connection(('1.1.1.1', 53), 3)\n"
        "except OSError as error: print('no network')",
    )

    assert passed
    assert printed.splitlines() == ["1000 False False", "0" * 16, "no network"]
    assert not (tmp_path / "written").exists()


@needs_docker
async def test_it_stops_at_the_time_limit(tmp_path: Path) -> None:
    started = time.monotonic()

    passed, printed, why = await python(
        tmp_path, "import time; print('started', flush=True); time.sleep(600)", seconds=8
    )

    assert (passed, printed) == (False, "started")
    assert why == "stopped after the limit of 8 seconds"
    assert time.monotonic() - started < 120
    assert _containers() == []


@needs_docker
async def test_a_long_output_keeps_its_end(tmp_path: Path) -> None:
    _, printed, _ = await python(tmp_path, "for i in range(200_000): print('line', i)")

    assert printed.startswith("… ") and "bytes before this left out" in printed
    assert printed.endswith("line 199999")
    assert len(printed) < 13_000


@needs_docker
async def test_a_command_or_image_that_cant_start_isnt_a_failed_test(tmp_path: Path) -> None:
    broken = tmp_path / "Dockerfile"
    broken.write_text("FROM python:3.13-slim\nRUN false\n")
    missing = Suite(dockerfile=DOCKERFILE, command=["no-such-command"])

    with pytest.raises(SandboxUnavailable, match="no-such-command"):
        await (await Sandbox.build(missing, tmp_path)).run(tmp_path)
    with pytest.raises(SandboxUnavailable, match="didn't build"):
        await Sandbox.build(Suite(dockerfile=broken, command=["true"]), tmp_path)


@needs_docker
async def test_containers_left_by_a_killed_run_are_cleared(tmp_path: Path) -> None:
    suite = Suite(dockerfile=DOCKERFILE, command=["true"])
    image = (await Sandbox.build(suite, tmp_path)).image
    for until in (int(time.time()) - 5, int(time.time()) + 600):
        subprocess.run(["docker", "create", "--label", f"{LABEL}={until}", image, "true"], check=True)

    await Sandbox.build(suite, tmp_path)

    [left] = _containers()
    subprocess.run(["docker", "rm", left], check=True)


def _containers() -> list[str]:
    command = ["docker", "ps", "-aq", "--filter", f"label={LABEL}"]
    return subprocess.run(command, capture_output=True, text=True, check=True).stdout.split()


async def test_without_docker_it_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    suite = Suite(dockerfile=DOCKERFILE, command=["true"])
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(SandboxUnavailable, match="Docker isn't installed"):
        await Sandbox.build(suite, tmp_path)


async def test_each_clone_is_new_and_knows_what_changed(tmp_path: Path) -> None:
    repo = await make_repo(tmp_path / "portal")

    async with fresh_clone(repo) as first:
        (first.root / "server/auth.py").write_text("print('é')\n")
        (first.root / "tests/test_new.py").write_text("")
        assert await first.changed() == ["server/auth.py", "tests/test_new.py"]
        diff = await first.diff()
        assert (first.original / "server/auth.py").read_text() != "print('é')\n"
    assert not first.root.exists()

    async with fresh_clone(repo, at=first.base) as second:
        assert await second.changed() == [] and await second.diff() == ""
        (tmp_path / "fix.diff").write_text(diff)
        await git("apply", str(tmp_path / "fix.diff"), cwd=second.root)
        assert await second.diff() == diff


async def test_a_clone_cant_make_git_run_a_program(tmp_path: Path) -> None:
    repo = await make_repo(tmp_path / "portal")

    async with fresh_clone(repo) as clone:
        hook = clone.root / ".git/hooks/post-index-change"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ntouch {tmp_path}/ran\n")
        hook.chmod(0o755)
        await git("config", "core.fsmonitor", f"touch {tmp_path}/ran", cwd=clone.root)
        (clone.root / "new").write_text("")
        await clone.changed()

    assert not (tmp_path / "ran").exists()


async def test_a_repo_that_isnt_there_says_so(tmp_path: Path) -> None:
    suite = Suite(dockerfile=DOCKERFILE, command=["true"])
    with pytest.raises(RepoUnusable, match="git clone failed"):
        async with fresh_clone(AppRepo(url=str(tmp_path / "nowhere"), tests=suite)):
            pass


def _toml(folder: Path, url: str, dockerfile: str = "app.Dockerfile") -> Path:
    (folder / "app.Dockerfile").write_text("FROM scratch\n")
    path = folder / "app.toml"
    path.write_text(f'url = "{url}"\n[tests]\ndockerfile = "{dockerfile}"\ncommand = ["pytest"]\n')
    return path


async def test_an_apps_file_is_read_with_its_folders_beside_it(tmp_path: Path) -> None:
    repo = load_repo(_toml(tmp_path, "../portal"))

    assert repo.url == str((tmp_path / "../portal").resolve()) and repo.github is None
    assert repo.tests.dockerfile == tmp_path / "app.Dockerfile"
    for url in ("https://github.com/o/a-b.c", "https://github.com/o/a-b.c.git", "git@github.com:o/a-b.c.git"):
        assert load_repo(_toml(tmp_path, url)).github == "o/a-b.c"
    assert load_repo(_toml(tmp_path, "https://github.com.evil.example/o/a")).github is None


@pytest.mark.parametrize(
    ("url", "dockerfile", "said"),
    [
        ("https://me:token@github.com/o/a", "app.Dockerfile", "leave the password or token out"),
        ("--upload-pack=touch", "app.Dockerfile", "isn't a URL or a folder"),
        ("../portal", "nowhere", "names a Dockerfile that isn't there"),
    ],
)
async def test_an_apps_file_thats_wrong_says_how(
    tmp_path: Path, url: str, dockerfile: str, said: str
) -> None:
    with pytest.raises(RepoUnusable, match=said):
        load_repo(_toml(tmp_path, url, dockerfile))
    assert os.path.exists(tmp_path / "app.toml")
