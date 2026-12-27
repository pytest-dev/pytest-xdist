from __future__ import annotations

import importlib.util
from pathlib import Path
import shutil
import sys
import textwrap
import unittest.mock

import pytest

from xdist.looponfail import RemoteControl
from xdist.looponfail import StatRecorder


CORE_HAS_LOOPONFAIL = importlib.util.find_spec("_pytest.looponfail") is not None
needs_xdist_looponfail = pytest.mark.skipif(
    CORE_HAS_LOOPONFAIL, reason="pytest provides --looponfail itself"
)


class TestDeprecation:
    @needs_xdist_looponfail
    def test_old_pytest(self, pytester: pytest.Pytester) -> None:
        pytester.makeini("[pytest]\nlooponfailroots = .")
        pytester.makepyfile("def test_a(): pass")
        result = pytester.runpytest()
        result.assert_outcomes(passed=1)
        result.stdout.fnmatch_lines(["*pytest 10 provides --looponfail itself*"])

    @pytest.mark.skipif(not CORE_HAS_LOOPONFAIL, reason="needs --looponfail in pytest")
    def test_new_pytest(self, pytester: pytest.Pytester) -> None:
        """Only the option without an effect causes a warning."""
        pytester.makepyfile("def test_a(): pass")
        result = pytester.runpytest("-n1")
        result.assert_outcomes(passed=1)
        result.stdout.no_fnmatch_line("*looponfail*")
        pytester.makeini("[pytest]\nlooponfailroots = .")
        result = pytester.runpytest()
        result.stdout.fnmatch_lines(["*looponfailroots config variable has no effect*"])


@needs_xdist_looponfail
class TestStatRecorder:
    def test_filechange(self, tmp_path: Path) -> None:
        tmp = tmp_path
        hello = tmp / "hello.py"
        hello.touch()
        sd = StatRecorder([tmp])
        changed = sd.check()
        assert not changed

        hello.write_text("world")
        changed = sd.check()
        assert changed

        hello.with_suffix(".pyc").write_text("hello")
        changed = sd.check()
        assert not changed

        p = tmp / "new.py"
        p.touch()
        changed = sd.check()
        assert changed

        p.unlink()
        changed = sd.check()
        assert changed

        tmp.joinpath("a", "b").mkdir(parents=True)
        tmp.joinpath("a", "b", "c.py").touch()
        changed = sd.check()
        assert changed

        tmp.joinpath("a", "c.txt").touch()
        changed = sd.check()
        assert changed
        changed = sd.check()
        assert not changed

        shutil.rmtree(str(tmp.joinpath("a")))
        changed = sd.check()
        assert changed

    def test_dirchange(self, tmp_path: Path) -> None:
        tmp = tmp_path
        tmp.joinpath("dir").mkdir()
        tmp.joinpath("dir", "hello.py").touch()
        sd = StatRecorder([tmp])
        assert not sd.fil(tmp / "dir")

    def test_filechange_deletion_race(self, tmp_path: Path) -> None:
        tmp = tmp_path
        sd = StatRecorder([tmp])
        changed = sd.check()
        assert not changed

        p = tmp.joinpath("new.py")
        p.touch()
        changed = sd.check()
        assert changed

        p.unlink()
        # make check()'s visit() call return our just removed
        # path as if we were in a race condition
        dirname = str(tmp)
        dirnames: list[str] = []
        filenames = [str(p)]
        with unittest.mock.patch(
            "os.walk", return_value=[(dirname, dirnames, filenames)], autospec=True
        ):
            changed = sd.check()
        assert changed

    def test_pycremoval(self, tmp_path: Path) -> None:
        tmp = tmp_path
        hello = tmp / "hello.py"
        hello.touch()
        sd = StatRecorder([tmp])
        changed = sd.check()
        assert not changed

        pycfile = hello.with_suffix(".pyc")
        pycfile.touch()
        hello.write_text("world")
        changed = sd.check()
        assert changed
        assert not pycfile.exists()

    def test_waitonchange(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tmp = tmp_path
        sd = StatRecorder([tmp])

        ret_values = [True, False]
        monkeypatch.setattr(StatRecorder, "check", lambda self: ret_values.pop())
        sd.waitonchange(checkinterval=0.2)
        assert not ret_values


@needs_xdist_looponfail
class TestRemoteControl:
    def test_nofailures(self, pytester: pytest.Pytester) -> None:
        item = pytester.getitem("def test_func(): pass\n")
        control = RemoteControl(item.config)
        control.setup()
        _topdir, failures = control.runsession()[:2]
        assert not failures

    def test_failures_somewhere(self, pytester: pytest.Pytester) -> None:
        item = pytester.getitem("def test_func():\n assert 0\n")
        control = RemoteControl(item.config)
        control.setup()
        failures = control.runsession()[0]
        assert failures
        control.setup()
        item.path.write_text("def test_func():\n assert 1\n")
        removepyc(item.path)
        _topdir, failures = control.runsession()[:2]
        assert not failures

    def test_failure_change(self, pytester: pytest.Pytester) -> None:
        modcol = pytester.getitem(
            textwrap.dedent(
                """
                def test_func():
                    assert 0
                """
            )
        )
        control = RemoteControl(modcol.config)
        control.loop_once()
        assert control.failures
        modcol_path = modcol.path

        modcol_path.write_text(
            textwrap.dedent(
                """
                def test_func():
                    assert 1
                def test_new():
                    assert 0
                """
            )
        )
        removepyc(modcol_path)
        control.loop_once()
        assert not control.failures
        control.loop_once()
        assert control.failures
        assert str(control.failures).find("test_new") != -1

    def test_failure_subdir_no_init(
        self, pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        modcol = pytester.getitem(
            textwrap.dedent(
                """
                def test_func():
                    assert 0
                """
            )
        )
        parent = modcol.path.parent.parent
        monkeypatch.chdir(parent)
        modcol.config.args = [
            str(Path(x).relative_to(parent)) for x in modcol.config.args
        ]
        control = RemoteControl(modcol.config)
        control.loop_once()
        assert control.failures
        control.loop_once()
        assert control.failures

    def test_subdir_invocation_reruns_only_failures(
        self, pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Invoked from a subdirectory, a rerun must select only the failures (#730).

        Trails are nodeids relative to the rootdir, but the rerun resolves
        them against the invocation directory; from below the rootdir they
        resolved to nothing, so the UsageError fallback reran everything.
        """
        pytester.path.joinpath("pytest.ini").write_text("[pytest]\n")
        sub = pytester.mkdir("sub")
        test_a = sub / "test_a.py"
        test_a.write_text("def test_fail():\n    assert 0\n")
        test_b = sub / "test_b.py"
        test_b.write_text("def test_pass():\n    assert 1\n")
        monkeypatch.chdir(sub)
        control = RemoteControl(pytester.parseconfigure())
        control.loop_once()
        assert control.failures == ["sub/test_a.py::test_fail"]

        # test_fail passes now, but test_new fails: a rerun of the previous
        # failures must not collect it.
        test_a.write_text("def test_fail():\n    assert 1\n")
        test_b.write_text(
            "def test_pass():\n    assert 1\ndef test_new():\n    assert 0\n"
        )
        removepyc(test_a)
        removepyc(test_b)
        control.loop_once()
        assert not control.failures

    def test_subdir_invocation_reruns_right_file(
        self, pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A trail must not resolve to a different file of the same shape (#730).

        The rootdir-relative nodeid ``sub/tests/test_run.py::test_x`` resolves
        against the invocation directory ``sub`` to ``sub/sub/tests/test_run.py``,
        which exists here and defines a test with the same name.
        """
        pytester.path.joinpath("pytest.ini").write_text("[pytest]\n")
        sub = pytester.mkdir("sub")
        tests = sub / "tests"
        tests.mkdir()
        (tests / "test_run.py").write_text("def test_x():\n    assert 0\n")
        wrong_tests = sub / "sub" / "tests"
        wrong_tests.mkdir(parents=True)
        (wrong_tests / "test_run.py").write_text("def test_x():\n    assert 0\n")
        monkeypatch.chdir(sub)
        control = RemoteControl(pytester.parseconfigure("tests/test_run.py::test_x"))
        control.loop_once()
        assert control.failures == ["sub/tests/test_run.py::test_x"]
        control.loop_once()
        assert control.failures == ["sub/tests/test_run.py::test_x"]

    def test_ignore_sys_path_hook_entry(
        self, pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Placeholders of editable installs are kept as they are."""
        monkeypatch.setattr(
            "xdist.plugin._sys_path", [*sys.path, "dummy.__path_hook__"]
        )

        item = pytester.getitem(
            textwrap.dedent(
                """
                def test_func():
                    import sys
                    assert "dummy.__path_hook__" in sys.path
                """
            )
        )
        control = RemoteControl(item.config)
        control.setup()
        _topdir, failures = control.runsession()[:2]
        assert not failures


@needs_xdist_looponfail
class TestLooponFailing:
    def test_looponfail_from_fail_to_ok(self, pytester: pytest.Pytester) -> None:
        modcol = pytester.getmodulecol(
            textwrap.dedent(
                """
                def test_one():
                    x = 0
                    assert x == 1
                def test_two():
                    assert 1
                """
            )
        )
        remotecontrol = RemoteControl(modcol.config)
        remotecontrol.loop_once()
        assert len(remotecontrol.failures) == 1

        modcol.path.write_text(
            textwrap.dedent(
                """
                def test_one():
                    assert 1
                def test_two():
                    assert 1
                """
            )
        )
        removepyc(modcol.path)
        remotecontrol.loop_once()
        assert not remotecontrol.failures

    def test_looponfail_from_one_to_two_tests(self, pytester: pytest.Pytester) -> None:
        modcol = pytester.getmodulecol(
            textwrap.dedent(
                """
                def test_one():
                    assert 0
                """
            )
        )
        remotecontrol = RemoteControl(modcol.config)
        remotecontrol.loop_once()
        assert len(remotecontrol.failures) == 1
        assert "test_one" in remotecontrol.failures[0]

        modcol.path.write_text(
            textwrap.dedent(
                """
                def test_one():
                    assert 1 # passes now
                def test_two():
                    assert 0 # new and fails
                """
            )
        )
        removepyc(modcol.path)
        remotecontrol.loop_once()
        assert len(remotecontrol.failures) == 0
        remotecontrol.loop_once()
        assert len(remotecontrol.failures) == 1
        assert "test_one" not in remotecontrol.failures[0]
        assert "test_two" in remotecontrol.failures[0]

    @pytest.mark.xfail(reason="broken by pytest 3.1+", strict=True)
    def test_looponfail_removed_test(self, pytester: pytest.Pytester) -> None:
        modcol = pytester.getmodulecol(
            textwrap.dedent(
                """
                def test_one():
                    assert 0
                def test_two():
                    assert 0
                """
            )
        )
        remotecontrol = RemoteControl(modcol.config)
        remotecontrol.loop_once()
        assert len(remotecontrol.failures) == 2

        modcol.path.write_text(
            textwrap.dedent(
                """
                def test_xxx(): # renamed test
                    assert 0
                def test_two():
                    assert 1 # pass now
                """
            )
        )
        removepyc(modcol.path)
        remotecontrol.loop_once()
        assert len(remotecontrol.failures) == 0

        remotecontrol.loop_once()
        assert len(remotecontrol.failures) == 1

    def test_looponfail_multiple_errors(
        self, pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        modcol = pytester.getmodulecol(
            textwrap.dedent(
                """
                def test_one():
                    assert 0
                """
            )
        )
        remotecontrol = RemoteControl(modcol.config)
        orig_runsession = remotecontrol.runsession

        def runsession_dups() -> tuple[list[str], list[str], bool]:
            # twisted.trial test cases may report multiple errors.
            failures, reports, collection_failed = orig_runsession()
            print(failures)
            return failures * 2, reports, collection_failed

        monkeypatch.setattr(remotecontrol, "runsession", runsession_dups)
        remotecontrol.loop_once()
        assert len(remotecontrol.failures) == 1


@needs_xdist_looponfail
class TestReplayInvocation:
    """The subprocess gets the config of the original invocation (pytest#1743)."""

    def test_early_plugin(self, pytester: pytest.Pytester) -> None:
        """A ``-p`` plugin takes part in argument parsing and conftest loading.

        It is only importable because ``python -m pytest`` adds the current
        directory to ``sys.path``, which the subprocess has to replay too (#335).
        """
        pytester.makepyfile(
            earlyplugin="""
                def pytest_addoption(parser):
                    parser.addoption("--early")

                def pytest_load_initial_conftests(early_config):
                    early_config.early_seen = early_config.known_args_namespace.early
            """,
            test_early="""
                def test_early(pytestconfig):
                    assert pytestconfig.early_seen == "x"
            """,
        )
        child = pytester.spawn(
            f"{sys.executable} -m pytest -f -p earlyplugin --early=x"
            " -W error::pytest.PytestAssertRewriteWarning test_early.py",
            expect_timeout=30.0,
        )
        child.expect("1 passed")
        child.expect("waiting for changes")
        child.kill(15)

    def test_options_reach_nested_workers(
        self, pytester: pytest.Pytester, capfd: pytest.CaptureFixture[str]
    ) -> None:
        """Options are not lost when combined with ``-n`` (#767)."""
        path = pytester.makepyfile("def test_fail(): assert 0")
        config = pytester.parseconfigure("-n1", "--tb=line", path)
        control = RemoteControl(config)
        control.loop_once()
        out = capfd.readouterr().out
        assert "1 failed" in out
        assert "def test_fail" not in out


@needs_xdist_looponfail
class TestFunctional:
    def test_fail_to_ok(self, pytester: pytest.Pytester) -> None:
        p = pytester.makepyfile(
            textwrap.dedent(
                """
                def test_one():
                    x = 0
                    assert x == 1
                """
            )
        )
        # p = pytester.mkdir("sub").join(p1.basename)
        # p1.move(p)
        child = pytester.spawn_pytest("-f %s --traceconfig" % p, expect_timeout=30.0)
        child.expect("def test_one")
        child.expect("x == 1")
        child.expect("1 failed")
        child.expect("### LOOPONFAILING ####")
        child.expect("waiting for changes")
        p.write_text(
            textwrap.dedent(
                """
                def test_one():
                    x = 1
                    assert x == 1
                """
            ),
        )
        child.expect(".*1 passed.*")
        child.kill(15)

    def test_xfail_passes(self, pytester: pytest.Pytester) -> None:
        p = pytester.makepyfile(
            textwrap.dedent(
                """
                import pytest
                @pytest.mark.xfail
                def test_one():
                    pass
                """
            )
        )
        child = pytester.spawn_pytest("-f %s" % p, expect_timeout=30.0)
        child.expect("1 xpass")
        # child.expect("### LOOPONFAILING ####")
        child.expect("waiting for changes")
        child.kill(15)


def removepyc(path: Path) -> None:
    # XXX damn those pyc files
    pyc = path.with_suffix(".pyc")
    if pyc.exists():
        pyc.unlink()
    c = path.parent / "__pycache__"
    if c.exists():
        shutil.rmtree(c)
