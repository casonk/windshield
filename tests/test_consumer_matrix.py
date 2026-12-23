"""Consumer suite matrix (fake runners; no pip, no browser)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from windshield import consumer_matrix as cm

VERSIONS = ["1.58.2", "1.60.0", "1.62.1", "1.64.1", "1.65.1"]


def done(cmd, code=0, out=""):
    return subprocess.CompletedProcess(cmd, code, out, "")


built_with: list[str] = []


OWN = f"{sys.version_info[0]}.{sys.version_info[1]}"


def fake_runner(py_minor: str = OWN):
    """Creates the client venv layout on `venv`, answers pip/python probes."""

    def runner(cmd, env, timeout):
        if "venv" in cmd:
            built_with.append(cmd[0])
            venv = Path(cmd[-1])
            (venv / "bin").mkdir(parents=True, exist_ok=True)
            (venv / "bin" / "python").write_text("")
            (venv / "lib" / f"python{py_minor}" / "site-packages").mkdir(
                parents=True, exist_ok=True
            )
            return done(cmd)
        if "importlib.metadata" in cmd[-1]:  # probe of a cached client venv
            return done(cmd, out=Path(cmd[0]).parent.parent.name + ".0")
        if "sys.version_info" in cmd[-1]:
            return done(cmd, out=py_minor)
        return done(cmd)

    return runner


def suite(**kw) -> cm.Suite:
    base = dict(
        name="pf",
        cwd="/repo",
        python="/repo/.venv/bin/python",
        command=("{python}", "-m", "pytest"),
    )
    return cm.Suite(**{**base, **kw})


class TestRunSuite:
    def test_runs_with_the_version_under_test_first_on_pythonpath(self, tmp_path: Path) -> None:
        seen = {}

        def suite_runner(cmd, env, cwd, timeout):
            seen.update(cmd=cmd, env=env, cwd=cwd, timeout=timeout)
            return done(cmd, out="12 passed")

        env = {"WINDSHIELD_STATE_DIR": str(tmp_path), "PYTHONPATH": "/existing"}
        out = cm.run_suite(
            suite(), "1.64.1", "ws://127.0.0.1:3000", env, fake_runner(), suite_runner
        )
        assert out.status == "passed" and out.detail == "12 passed"
        assert seen["cmd"] == ["/repo/.venv/bin/python", "-m", "pytest"]
        assert seen["cwd"] == "/repo"
        paths = seen["env"]["PYTHONPATH"].split(":")
        assert (
            paths[0].endswith(f"clients/1.64/lib/python{OWN}/site-packages")
            and paths[1] == "/existing"
        )
        assert seen["env"]["WINDSHIELD_PLAYWRIGHT_WS"] == "ws://127.0.0.1:3000/{version}"
        assert seen["env"]["WINDSHIELD_PLAYWRIGHT_STRICT"] == "1"

    def test_failure_and_timeout_are_failed_outcomes(self, tmp_path: Path) -> None:
        env = {"WINDSHIELD_STATE_DIR": str(tmp_path)}
        bad = cm.run_suite(
            suite(),
            "1.65.1",
            "ws://x:1",
            env,
            fake_runner(),
            lambda c, e, d, t: done(c, 1, "1 failed"),
        )
        assert bad.status == "failed" and bad.detail == "1 failed"

        def slow(cmd, e, d, t):
            raise subprocess.TimeoutExpired(cmd, t)

        late = cm.run_suite(suite(timeout=5), "1.65.1", "ws://x:1", env, fake_runner(), slow)
        assert late.status == "failed" and "timed out after 5s" in late.detail

    def test_other_python_minor_gets_its_own_client_built_with_that_python(
        self, tmp_path: Path
    ) -> None:
        built_with.clear()
        seen = {}

        def suite_runner(cmd, env, cwd, timeout):
            seen["path"] = env["PYTHONPATH"]
            return done(cmd, out="ok")

        out = cm.run_suite(
            suite(),
            "1.65.1",
            "ws://x:1",
            {"WINDSHIELD_STATE_DIR": str(tmp_path)},
            fake_runner("3.99"),
            suite_runner,
        )
        assert out.status == "passed"
        assert built_with == ["/repo/.venv/bin/python"]
        assert "clients/1.65-py3.99/lib/python3.99/site-packages" in seen["path"]


class TestMatrix:
    def test_every_suite_runs_on_each_selected_version(self, tmp_path: Path) -> None:
        calls: list[str] = []

        def suite_runner(cmd, env, cwd, timeout):
            calls.append(env["PYTHONPATH"].split("/clients/")[1].split("/")[0])
            return done(cmd, out="ok")

        outcomes = cm.run_matrix(
            [suite(name="a"), suite(name="b")],
            VERSIONS,
            "ws://x:1",
            size=3,
            env={"WINDSHIELD_STATE_DIR": str(tmp_path)},
            runner=fake_runner(),
            suite_runner=suite_runner,
        )
        assert calls == ["1.62", "1.64", "1.65"] * 2
        assert [o.suite for o in outcomes] == ["a"] * 3 + ["b"] * 3


class TestConfig:
    def test_loads_valid_suites_and_ignores_malformed_ones(self, tmp_path: Path) -> None:
        f = tmp_path / "s.json"
        f.write_text(
            json.dumps(
                [
                    {
                        "name": "a",
                        "cwd": "/r",
                        "python": "/p",
                        "command": ["{python}", "-V"],
                        "timeout": 9,
                        "env": {"X": "1"},
                    },
                    {"name": "broken"},
                ]
            )
        )
        suites = cm.load_suites({"WINDSHIELD_CONSUMER_TESTS_FILE": str(f)})
        assert (
            [s.name for s in suites] == ["a"]
            and suites[0].timeout == 9
            and suites[0].env == {"X": "1"}
        )

    def test_missing_or_corrupt_file_means_no_suites(self, tmp_path: Path) -> None:
        assert cm.load_suites({"WINDSHIELD_CONSUMER_TESTS_FILE": str(tmp_path / "no")}) == []
        bad = tmp_path / "bad.json"
        bad.write_text("{")
        assert cm.load_suites({"WINDSHIELD_CONSUMER_TESTS_FILE": str(bad)}) == []


class TestDefaultsAndErrors:
    def test_run_in_uses_the_given_directory(self, tmp_path: Path) -> None:
        out = cm._run_in(
            [sys.executable, "-c", "import os;print(os.getcwd())"], {}, str(tmp_path), 30
        )
        assert Path(out.stdout.strip()) == tmp_path.resolve()

    def test_malformed_suite_entries_are_skipped(self, tmp_path: Path) -> None:
        good = {"name": "a", "cwd": "/a", "python": "/p", "command": ["x"]}
        path = tmp_path / "suites.json"
        path.write_text(json.dumps([{"name": "no-cwd"}, "text", good]))
        suites = cm.load_suites({"WINDSHIELD_CONSUMER_TESTS_FILE": str(path)})
        assert [s.name for s in suites] == ["a"]

    def test_an_unstartable_interpreter_fails_the_suite(self, tmp_path: Path) -> None:
        def runner(cmd, env, timeout):
            raise OSError("missing")

        out = cm.run_suite(suite(), "1.65.1", "ws://x:1", {}, runner)
        assert out.status == "failed" and "cannot run" in out.detail

    def test_client_build_failure_fails_the_suite(self, tmp_path: Path) -> None:
        def runner(cmd, env, timeout):
            if "venv" in cmd:
                return done(cmd, 1, out="boom")
            return done(cmd, out=OWN)

        env = {"WINDSHIELD_STATE_DIR": str(tmp_path)}
        out = cm.run_suite(suite(), "1.65.1", "ws://x:1", env, runner)
        assert out.status == "failed" and "client unavailable" in out.detail

    def test_missing_site_packages_fails_the_suite(self, tmp_path: Path) -> None:
        def runner(cmd, env, timeout):
            return done(cmd, out=OWN)

        env = {"WINDSHIELD_STATE_DIR": str(tmp_path)}
        out = cm.run_suite(suite(), "1.65.1", "ws://x:1", env, runner)
        assert out.status == "failed" and "site-packages not found" in out.detail

    @pytest.mark.parametrize(
        ("error", "detail"),
        [
            (subprocess.TimeoutExpired("x", 5), "timed out after 5s"),
            (OSError("no such directory"), "no such directory"),
        ],
    )
    def test_suite_launch_errors_are_outcomes(self, tmp_path: Path, error, detail) -> None:
        def suite_runner(cmd, env, cwd, timeout):
            raise error

        env = {"WINDSHIELD_STATE_DIR": str(tmp_path)}
        out = cm.run_suite(suite(timeout=5), "1.65.1", "ws://x:1", env, fake_runner(), suite_runner)
        assert out.status == "failed" and out.detail == detail


class TestMain:
    def test_no_suites_exits_1(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(cm, "load_suites", lambda: [])
        assert cm.main([]) == 1
        assert "no suites configured" in capsys.readouterr().out

    @pytest.mark.parametrize(("status", "code"), [("passed", 0), ("failed", 1)])
    def test_runs_the_selected_suite(self, monkeypatch, capsys, status, code) -> None:
        seen: dict = {}

        def run_matrix(suites, versions, endpoint, *, size=None):
            seen.update(suites=[s.name for s in suites], versions=versions, size=size)
            return [cm.Outcome("pf", "1.65.1", status, "tail")]

        monkeypatch.setattr(cm, "load_suites", lambda: [suite(), suite(name="other")])
        monkeypatch.setattr(cm, "run_matrix", run_matrix)
        assert cm.main(["--suite", "pf", "--versions", "1.65.1", "--size", "1"]) == code
        assert seen == {"suites": ["pf"], "versions": ["1.65.1"], "size": 3}
        assert f"{status.upper()}" in capsys.readouterr().out

    def test_served_versions_are_the_default(self, monkeypatch) -> None:
        from windshield import container_rotation as rot

        seen: list = []
        monkeypatch.setattr(cm, "load_suites", lambda: [suite()])
        monkeypatch.setattr(rot, "load_state", lambda *a: rot.State(["1.64.1"], 24))
        monkeypatch.setattr(cm, "run_matrix", lambda s, v, e, size=None: seen.append(v) or [])
        assert cm.main([]) == 1  # no outcomes is not a pass
        assert seen == [["1.64.1"]]
