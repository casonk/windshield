"""Keep consumers' Python Playwright client on the newest version the container serves.

Consumers are registered, one interpreter path per line, in
``~/.config/windshield/consumers.txt`` (machine-specific, never tracked; ``#`` comments).
After a rotation promotes a newer version, :func:`bump_clients` installs it into each
interpreter that is behind, drives the container with it, makes sure the same interpreter
can also launch its own local browser (downloading the matching Chromium build when it is
missing), and puts the previous version back if either fails. An interpreter that is
already current gets the local check too, so a missing browser is repaired on the next
run instead of being found when a script needs it. A venv gets a plain install; a system
interpreter gets ``--user``.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from windshield.client_matrix import _SMOKE, DEFAULT_ENDPOINT, Runner, _run, minor_of

_VERSION_CODE = "import importlib.metadata as m;print(m.version('playwright'))"
_IN_VENV_CODE = "import sys;print(int(sys.prefix != sys.base_prefix))"
# Consumers launch browsers two ways: against the container, and locally with the build that
# matches their client. ``executable_path`` is the full (headed) Chromium; ``launch()`` runs
# the headless shell, so both downloads are covered.
_LOCAL_SMOKE = """
import os
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    assert os.path.exists(p.chromium.executable_path), "Chromium build is missing"
    b = p.chromium.launch()
    page = b.new_page()
    page.goto("data:text/html,<title>ok</title>")
    assert page.title() == "ok", "wrong title"
    b.close()
"""
_NO_LOCAL = "cannot launch a local browser"


@dataclass(frozen=True)
class Bump:
    interpreter: str
    before: str | None
    after: str | None
    status: str  # "current" | "repaired" | "bumped" | "restored" | "failed" | "skipped"
    detail: str = ""


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in minor_of(version).split("."))


def consumers_file(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    base = source.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(
        source.get("WINDSHIELD_CONSUMERS_FILE") or Path(base) / "windshield" / "consumers.txt"
    )


def read_consumers(env: Mapping[str, str] | None = None) -> list[str]:
    try:
        lines = consumers_file(env).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    found: list[str] = []
    for line in lines:
        text = line.split("#", 1)[0].strip()
        if text and text not in found:
            found.append(text)
    return found


def _installed(python: str, env: Mapping[str, str], runner: Runner) -> str | None:
    try:
        out = runner([python, "-c", _VERSION_CODE], env, 60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else None


def _install(python: str, spec: str, env: Mapping[str, str], runner: Runner) -> bool:
    venv = runner([python, "-c", _IN_VENV_CODE], env, 60).stdout.strip() == "1"
    cmd = [
        python,
        "-m",
        "pip",
        "install",
        "-q",
        *([] if venv else ["--user"]),
        f"playwright=={spec}",
    ]
    return runner(cmd, env, 600).returncode == 0


def _smoke(
    python: str, version: str, endpoint: str, env: Mapping[str, str], runner: Runner
) -> bool:
    minor = minor_of(version)
    try:
        return (
            runner([python, "-c", _SMOKE, f"{endpoint.rstrip('/')}/{minor}"], env, 120).returncode
            == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        return False


def _succeeds(cmd: Sequence[str], env: Mapping[str, str], runner: Runner, timeout: int) -> bool:
    try:
        return runner(cmd, env, timeout).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _local_browser(python: str, env: Mapping[str, str], runner: Runner) -> str:
    """ "ready", "installed" (downloaded now and working) or "broken"."""
    check = [python, "-c", _LOCAL_SMOKE]
    if _succeeds(check, env, runner, 120):
        return "ready"
    install = [python, "-m", "playwright", "install", "chromium"]
    if _succeeds(install, env, runner, 900) and _succeeds(check, env, runner, 120):
        return "installed"
    return "broken"


def _bump(
    python: str,
    before: str,
    target: str,
    endpoint: str,
    env: Mapping[str, str],
    runner: Runner,
) -> Bump:
    if not _install(python, f"{minor_of(target)}.*", env, runner):
        problem, status = "pip install failed", "failed"
    # The container check runs first: it is cheap, and downloading a browser for a client
    # that is about to be rolled back would drop the previous build.
    elif not _smoke(python, target, endpoint, env, runner):
        problem, status = f"{target} failed the smoke test", "restored"
    elif _local_browser(python, env, runner) == "broken":
        problem, status = f"{target} {_NO_LOCAL}", "restored"
    else:
        return Bump(python, before, target, "bumped")
    _install(python, before, env, runner)
    if _local_browser(python, env, runner) == "broken":
        problem, status = f"{problem}; {before} {_NO_LOCAL}", "failed"
    return Bump(python, before, before, status, problem)


def bump_clients(
    target: str,
    *,
    interpreters: Sequence[str] | None = None,
    endpoint: str = DEFAULT_ENDPOINT,
    env: Mapping[str, str] | None = None,
    runner: Runner = _run,
    log: Callable[[str], None] = print,
) -> list[Bump]:
    """Bring every registered interpreter up to ``target`` (never downgrades) and make sure
    each can launch a local browser."""
    source = dict(os.environ if env is None else env)
    results: list[Bump] = []
    for python in interpreters if interpreters is not None else read_consumers(source):
        before = _installed(python, source, runner)
        if before is None:
            results.append(Bump(python, None, None, "skipped", "playwright not installed"))
        elif _key(before) >= _key(target):
            state = _local_browser(python, source, runner)
            if state == "ready":
                results.append(Bump(python, before, before, "current"))
            elif state == "installed":
                detail = "downloaded the missing Chromium build"
                results.append(Bump(python, before, before, "repaired", detail))
            else:
                results.append(Bump(python, before, before, "failed", _NO_LOCAL))
        else:
            results.append(_bump(python, before, target, endpoint, source, runner))
        log(
            f"client {python}: {results[-1].status} {results[-1].before} -> {results[-1].after} {results[-1].detail}".rstrip()
        )
    return results
