"""Runs an app's tests in Docker: code a model wrote, so it gets nothing it could harm or leak.

The container has no network, none of this computer's folders or environment variables, no privileges, and
limits on time, memory and processes. The app's files are copied in, and nothing is copied out but what
the tests print.
"""

from __future__ import annotations

import asyncio
import io
import tarfile
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from inkling.repo import Suite

LABEL = "inkling-tests-until"
"""On every container: when it should be gone, in Unix time."""
USER = 1000
BUILD_SECONDS = 1200
DOCKER_SECONDS = 120
OUTPUT = 12_000
"""Characters of output kept. The end matters most: that's where tests say what failed."""

_LIMITS = (
    *("--network", "none"),
    *("--cap-drop", "ALL"),
    *("--security-opt", "no-new-privileges"),
    *("--user", f"{USER}:{USER}"),
    *("--memory", "1g", "--memory-swap", "1g"),
    *("--cpus", "2"),
    *("--pids-limit", "256"),
    *("--log-driver", "none"),
    *("--env", "HOME=/tmp"),
    *("--workdir", "/app"),
)


class SandboxUnavailable(Exception):
    """Docker can't run the tests, which says nothing about the code."""


@dataclass(frozen=True)
class SuiteRun:
    passed: bool
    output: str
    seconds: float
    why: str
    """How it ended, such as `exit code 1`."""

    def __str__(self) -> str:
        said = "The tests passed" if self.passed else f"The tests failed ({self.why})"
        return f"{said} in {self.seconds:.1f} seconds.\n\n{self.output.strip() or '(no output)'}"


class Sandbox:
    """One app's test image, ready to run its tests on any version of its files."""

    def __init__(self, image: str, tests: Suite) -> None:
        self.image = image
        self.tests = tests

    @classmethod
    async def build(cls, tests: Suite, root: Path) -> Sandbox:
        """Build the image, with the app's files at `root` as context. Docker reuses what hasn't changed."""
        await _clear_old()
        name = f".inkling-{uuid.uuid4().hex[:8]}.Dockerfile"
        context = await asyncio.to_thread(_pack, root, {name: tests.dockerfile.read_bytes()})
        code, out, err = await _docker(
            "build", "--quiet", "--file", name, "-", given=context, seconds=BUILD_SECONDS
        )
        if code != 0:
            raise SandboxUnavailable(f"The image for the tests didn't build: {_last(err)}")
        return cls(out.strip(), tests)

    async def run(self, root: Path, *, add: Mapping[str, bytes] | None = None) -> SuiteRun:
        """Run the app's tests on a copy of the files at `root`, with the files in `add` over them."""
        name = f"inkling-tests-{uuid.uuid4().hex[:12]}"
        until = int(time.time()) + self.tests.seconds + DOCKER_SECONDS
        # Under app/, so that the folder itself is the user's too, and tests can write in it.
        files = await asyncio.to_thread(_pack, root, add or {}, "app/")
        try:
            await _must(
                "create",
                "--name",
                name,
                "--label",
                f"{LABEL}={until}",
                *_LIMITS,
                self.image,
                *self.tests.command,
            )
            await _must("cp", "-", f"{name}:/", given=files)
            return await self._start(name)
        finally:
            await asyncio.shield(_docker("rm", "--force", "--volumes", name))

    async def _start(self, name: str) -> SuiteRun:
        started = time.monotonic()
        process = await _spawn("start", "--attach", name, merge=True)
        kept = _Tail(OUTPUT)
        assert process.stdout is not None
        why = None
        try:
            async with asyncio.timeout(self.tests.seconds):
                while chunk := await process.stdout.read(65_536):
                    kept.add(chunk)
                await process.wait()
        except TimeoutError:
            why = f"stopped after the limit of {self.tests.seconds} seconds"
        finally:
            if process.returncode is None:
                process.kill()  # only the client; run() removes the container
                await process.wait()
        seconds = time.monotonic() - started
        if why is not None:
            return SuiteRun(False, kept.text(), seconds, why)
        state = await _must(
            "inspect", "--format", "{{.State.ExitCode}}|{{.State.OOMKilled}}|{{.State.Error}}", name
        )
        code, out_of_memory, error = state.strip().split("|", 2)
        if error:
            raise SandboxUnavailable(f"The tests didn't start: {error}")
        why = "out of memory: the limit is 1 GB" if out_of_memory == "true" else f"exit code {code}"
        return SuiteRun(code == "0", kept.text(), seconds, why)


class _Tail:
    """The end of a long output, without ever holding all of it."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.kept = b""
        self.dropped = 0

    def add(self, chunk: bytes) -> None:
        self.kept += chunk
        extra = len(self.kept) - self.size
        if extra > 0:
            self.kept = self.kept[extra:]
            self.dropped += extra

    def text(self) -> str:
        text = self.kept.decode(errors="replace").replace("\0", "")
        return f"… {self.dropped:,} bytes before this left out\n{text}" if self.dropped else text


def _pack(root: Path, add: Mapping[str, bytes], under: str = "") -> bytes:
    """The files at `root`, without git's, and `add` over them, as a tar that the container's user owns."""
    packed = io.BytesIO()

    def ours(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        if ".git" in Path(info.name).parts or info.name.removeprefix(under) in add:
            return None
        info.uid = info.gid = USER
        info.uname = info.gname = ""
        info.mtime = int(info.mtime)
        return info

    # Docker only knows the old format by its first bytes, and that has no fractions of a second.
    with tarfile.open(fileobj=packed, mode="w", format=tarfile.GNU_FORMAT) as tar:
        tar.add(root, arcname=under.rstrip("/") or ".", filter=ours)
        for name, content in add.items():
            info = tarfile.TarInfo(under + name)
            info.size, info.mode, info.mtime = len(content), 0o644, int(time.time())
            info.uid = info.gid = USER
            tar.addfile(info, io.BytesIO(content))
    return packed.getvalue()


async def _clear_old() -> None:
    """Remove containers whose time is up, left by a process that was killed."""
    listed = await _must(
        "ps", "--all", "--filter", f"label={LABEL}", "--format", f'{{{{.ID}}}} {{{{.Label "{LABEL}"}}}}'
    )
    old = [line.split()[0] for line in listed.splitlines() if int(line.split()[1]) < time.time()]
    if old:
        await _docker("rm", "--force", "--volumes", *old)


async def _must(*args: str, given: bytes | None = None) -> str:
    code, out, err = await _docker(*args, given=given)
    if code != 0:
        raise SandboxUnavailable(f"docker {args[0]} failed: {_last(err)}")
    return out


async def _docker(
    *args: str, given: bytes | None = None, seconds: float = DOCKER_SECONDS
) -> tuple[int, str, str]:
    process = await _spawn(*args, given=given is not None)
    try:
        async with asyncio.timeout(seconds):
            out, err = await process.communicate(given)
    except TimeoutError as error:
        raise SandboxUnavailable(f"docker {args[0]} took more than {seconds:g} seconds.") from error
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode is not None
    return process.returncode, out.decode(errors="replace"), err.decode(errors="replace")


async def _spawn(*args: str, given: bool = False, merge: bool = False) -> asyncio.subprocess.Process:
    try:
        return await asyncio.create_subprocess_exec(
            "docker",
            *args,
            stdin=asyncio.subprocess.PIPE if given else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT if merge else asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as error:
        raise SandboxUnavailable("Docker isn't installed, and the app's tests only run inside it.") from error


def _last(text: str) -> str:
    """The end of what docker said, which is where it says what went wrong."""
    if "Cannot connect to the Docker daemon" in text or "docker daemon is not running" in text:
        return "Docker isn't running. Start it and try again."
    return text.strip()[-1500:]
