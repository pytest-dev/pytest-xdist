"""
Implement -f aka looponfailing for pytest.

NOTE that we try to avoid loading and depending on application modules
within the controlling process (the one that starts repeatedly test
processes) otherwise changes to source code can crash
the controlling process which should best never happen.

pytest 10 provides ``--looponfail`` itself and ignores this plugin. It only stays for
older versions of pytest, and only gets bug fixes.

Once ``pytest>=10`` is required, remove:

* this module, ``xdist._path``, and the ``xdist.looponfail`` entry point
* the ``looponfailroots`` option and the deprecation warnings in ``xdist.plugin``
* ``looponfail`` from the option overrides in ``xdist.workermanage``
* ``testing/test_looponfail.py``, the ``visit_path`` tests in
  ``testing/test_workermanage.py`` and the ``--looponfail`` check in
  ``testing/test_plugin.py``
"""

from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
import sys
import time

from _pytest._io import TerminalWriter
import execnet
import pytest

from xdist._path import visit_path


@pytest.hookimpl
def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("xdist", "distributed and subprocess testing")
    group._addoption(
        "-f",
        "--looponfail",
        action="store_true",
        dest="looponfail",
        default=False,
        help="Run tests in subprocess: wait for files to be modified, then "
        "re-run failing test set until all pass.",
    )


@pytest.hookimpl
def pytest_cmdline_main(config: pytest.Config) -> int | None:
    if config.getoption("looponfail"):
        usepdb = config.getoption("usepdb", False)  # a core option
        if usepdb:
            raise pytest.UsageError("--pdb is incompatible with --looponfail.")
        looponfail_main(config)
        return 2  # looponfail only can get stop with ctrl-C anyway
    return None


def looponfail_main(config: pytest.Config) -> None:
    remotecontrol = RemoteControl(config)
    config_roots = config.getini("looponfailroots")
    if not config_roots:
        config_roots = [Path.cwd()]
    rootdirs = [Path(root) for root in config_roots]
    statrecorder = StatRecorder(rootdirs)
    try:
        while 1:
            remotecontrol.loop_once()
            if not remotecontrol.failures and remotecontrol.wasfailing:
                # the last failures passed, let's immediately rerun all
                continue
            repr_pytest_looponfailinfo(
                failreports=remotecontrol.failures, rootdirs=rootdirs
            )
            statrecorder.waitonchange(checkinterval=2.0)
    except KeyboardInterrupt:
        print()


class RemoteControl:
    gateway: execnet.Gateway

    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.failures: list[str] = []

    def trace(self, *args: object) -> None:
        if self.config.option.debug:
            msg = " ".join(str(x) for x in args)
            print("RemoteControl:", msg)

    def initgateway(self) -> execnet.Gateway:
        return execnet.makegateway("execmodel=main_thread_only//popen")

    def setup(self) -> None:
        if hasattr(self, "gateway"):
            raise ValueError("already have gateway %r" % self.gateway)
        from xdist.plugin import _sys_path
        from xdist.workermanage import invocation_args

        self.trace("setting up worker session")
        self.gateway = self.initgateway()
        self.channel = channel = self.gateway.remote_exec(
            init_worker_session,
            args=invocation_args(self.config),
            sys_path=_sys_path,
        )
        remote_outchannel: execnet.Channel = channel.receive()

        out = TerminalWriter()

        def write(s: str) -> None:
            out._file.write(s)
            out._file.flush()

        remote_outchannel.setcallback(write)

    def ensure_teardown(self) -> None:
        if hasattr(self, "channel"):
            if not self.channel.isclosed():
                self.trace("closing", self.channel)
                self.channel.close()
            del self.channel
        if hasattr(self, "gateway"):
            self.trace("exiting", self.gateway)
            self.gateway.exit()
            del self.gateway

    def runsession(self) -> tuple[list[str], list[str], bool]:
        try:
            self.trace("sending", self.failures)
            self.channel.send(self.failures)
            try:
                return self.channel.receive()  # type: ignore[no-any-return]
            except self.channel.RemoteError:
                e = sys.exc_info()[1]
                self.trace("ERROR", e)
                raise
        finally:
            self.ensure_teardown()

    def loop_once(self) -> None:
        self.setup()
        self.wasfailing = self.failures and len(self.failures)
        result = self.runsession()
        failures, _reports, collection_failed = result
        if collection_failed:
            pass  # "Collection failed, keeping previous failure set"
        else:
            uniq_failures = []
            for failure in failures:
                if failure not in uniq_failures:
                    uniq_failures.append(failure)
            self.failures = uniq_failures


def repr_pytest_looponfailinfo(
    failreports: Sequence[str], rootdirs: Sequence[Path]
) -> None:
    tr = TerminalWriter()
    if failreports:
        tr.sep("#", "LOOPONFAILING", bold=True)
        for report in failreports:
            if report:
                tr.line(report, red=True)
    tr.sep("#", "waiting for changes", bold=True)
    for rootdir in rootdirs:
        tr.line(f"### Watching:   {rootdir}", bold=True)


def init_worker_session(
    channel: "execnet.Channel",  # noqa: UP037
    args: list[str],
    sys_path: list[str],
) -> None:
    import sys

    outchannel = channel.gateway.newchannel()
    sys.stdout = sys.stderr = outchannel.makefile("w")
    channel.send(outchannel)
    sys.path[:] = sys_path

    # fullwidth, hasmarkup = channel.receive()
    # Replay the original invocation. xdist itself must not be imported before the
    # config exists, or pytest warns that it cannot rewrite its assertions.
    from _pytest.config import _prepareconfig

    config = _prepareconfig(args, None)
    from xdist.looponfail import WorkerFailSession

    WorkerFailSession(config, channel).main()


class WorkerFailSession:
    def __init__(self, config: pytest.Config, channel: execnet.Channel) -> None:
        self.config = config
        self.channel = channel
        self.recorded_failures: list[pytest.CollectReport | pytest.TestReport] = []
        self.collection_failed = False
        config.pluginmanager.register(self)
        config.option.looponfail = False
        config.option.usepdb = False

    def DEBUG(self, *args: object) -> None:
        if self.config.option.debug:
            print(" ".join(map(str, args)))

    @pytest.hookimpl
    def pytest_collection(self, session: pytest.Session) -> bool:
        self.session = session
        # Trails are nodeids, whose path part is relative to the rootdir, but
        # perform_collect() resolves relative arguments against the invocation
        # directory.  Anchor them at the rootdir so that a rerun selects the
        # same tests when pytest was invoked from a subdirectory (#730).
        self.trails = [self._anchor_at_rootdir(trail) for trail in self.current_command]
        hook = self.session.ihook
        try:
            items = session.perform_collect(self.trails or None)
        except pytest.UsageError:
            items = session.perform_collect(None)
        hook.pytest_collection_modifyitems(
            session=session, config=session.config, items=items
        )
        hook.pytest_collection_finish(session=session)
        return True

    def _anchor_at_rootdir(self, trail: str) -> str:
        """Return ``trail`` with its path part anchored absolutely at the rootdir.

        Nodeid path parts are relative to the rootdir, while
        ``Session.perform_collect()`` resolves relative paths against the
        invocation directory, which differs when pytest is invoked from a
        subdirectory of the project.
        """
        path, sep, rest = trail.partition("::")
        if not path or Path(path).is_absolute():
            return trail
        return str(self.config.rootpath / path) + sep + rest

    @pytest.hookimpl
    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.failed:
            self.recorded_failures.append(report)

    @pytest.hookimpl
    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self.recorded_failures.append(report)
            self.collection_failed = True

    def main(self) -> None:
        self.DEBUG("WORKER: received configuration, waiting for command trails")
        try:
            command = self.channel.receive()
        except KeyboardInterrupt:
            return  # in the worker we can't do much about this
        self.DEBUG("received", command)
        self.current_command = command
        self.config.hook.pytest_cmdline_main(config=self.config)
        trails, failreports = [], []
        for rep in self.recorded_failures:
            trails.append(rep.nodeid)
            loc = rep.longrepr
            loc = str(getattr(loc, "reprcrash", loc))
            failreports.append(loc)
        result = (trails, failreports, self.collection_failed)
        self.channel.send(result)


class StatRecorder:
    def __init__(self, rootdirlist: Sequence[Path]) -> None:
        self.rootdirlist = rootdirlist
        self.statcache: dict[Path, os.stat_result] = {}
        self.check()  # snapshot state

    def fil(self, p: Path) -> bool:
        return p.is_file() and not p.name.startswith(".") and p.suffix != ".pyc"

    def rec(self, p: Path) -> bool:
        return not p.name.startswith(".") and p.exists()

    def waitonchange(self, checkinterval: float = 1.0) -> None:
        while 1:
            changed = self.check()
            if changed:
                return
            time.sleep(checkinterval)

    def check(self, removepycfiles: bool = True) -> bool:
        changed = False
        newstat: dict[Path, os.stat_result] = {}
        for rootdir in self.rootdirlist:
            for path in visit_path(rootdir, filter=self.fil, recurse=self.rec):
                oldstat = self.statcache.pop(path, None)
                try:
                    curstat = path.stat()
                except OSError:
                    if oldstat:
                        changed = True
                else:
                    newstat[path] = curstat
                    if oldstat is not None:
                        if (
                            oldstat.st_mtime != curstat.st_mtime
                            or oldstat.st_size != curstat.st_size
                        ):
                            changed = True
                            print("# MODIFIED", path)
                            if removepycfiles and path.suffix == ".py":
                                pycfile = path.with_suffix(".pyc")
                                if pycfile.is_file():
                                    os.unlink(pycfile)

                    else:
                        changed = True
        if self.statcache:
            changed = True
        self.statcache = newstat
        return changed
