from __future__ import annotations

from collections.abc import Sequence
from io import StringIO
from types import SimpleNamespace
from typing import Any
from typing import cast
from typing import TYPE_CHECKING

from _pytest.terminal import TerminalReporter
import execnet
import pytest

from xdist.dsession import DSession
from xdist.dsession import get_default_max_worker_restart
from xdist.dsession import get_workers_status_line
from xdist.dsession import TerminalDistReporter
from xdist.dsession import WorkerStatus
from xdist.report import report_collection_diff
from xdist.scheduler import EachScheduling
from xdist.scheduler import LoadFileScheduling
from xdist.scheduler import LoadGroupScheduling
from xdist.scheduler import LoadScheduling
from xdist.scheduler import LoadScopeScheduling
from xdist.scheduler import WorkStealingScheduling
from xdist.workermanage import WorkerController


if TYPE_CHECKING:
    BaseOfMockGateway = execnet.Gateway
    BaseOfMockNode = WorkerController
else:
    BaseOfMockGateway = object
    BaseOfMockNode = object


class MockGateway(BaseOfMockGateway):
    def __init__(self) -> None:
        self._count = 0
        self.id = str(self._count)
        self._count += 1


class MockNode(BaseOfMockNode):
    def __init__(self) -> None:
        self.sent: list[int | str] = []
        self.stolen: list[int] = []
        self.gateway = MockGateway()
        self._shutdown = False

    def send_runtest_some(self, indices: Sequence[int]) -> None:
        self.sent.extend(indices)

    def send_runtest_all(self) -> None:
        self.sent.append("ALL")

    def send_steal(self, indices: Sequence[int]) -> None:
        self.stolen.extend(indices)

    def shutdown(self) -> None:
        self._shutdown = True

    @property
    def shutting_down(self) -> bool:
        return self._shutdown


def test_worker_usage_error_shuts_down_other_workers(
    pytester: pytest.Pytester,
) -> None:
    config = pytester.parseconfig("--tx=2*popen")
    session = DSession(config)
    scheduler = EachScheduling(config)
    session.sched = scheduler
    failed_worker, other_worker = MockNode(), MockNode()
    failed_worker.workeroutput = {
        "exitstatus": pytest.ExitCode.USAGE_ERROR,
        "usage_error": ["invalid worker option"],
    }
    session._active_nodes.update([failed_worker, other_worker])
    scheduler.add_node(other_worker)

    with pytest.raises(pytest.UsageError, match="invalid worker option"):
        session.worker_workerfinished(failed_worker)

    assert other_worker.shutting_down


@pytest.mark.parametrize(
    ("args", "shown", "truncated"),
    [
        pytest.param(["-q"], 0, False, id="quiet"),
        pytest.param([], 8, True, id="default"),
        pytest.param(["-v"], 8, True, id="verbose"),
        pytest.param(["-vv"], 18, False, id="very-verbose"),
        pytest.param(
            ["-q", "-o", "verbosity_test_cases=2"],
            18,
            False,
            id="test-cases-verbose",
            marks=pytest.mark.skipif(
                not hasattr(pytest.Config, "get_verbosity"), reason="requires pytest 8"
            ),
        ),
        pytest.param(
            ["-vv", "-o", "verbosity_test_cases=-1"],
            0,
            False,
            id="test-cases-quiet",
            marks=pytest.mark.skipif(
                not hasattr(pytest.Config, "get_verbosity"), reason="requires pytest 8"
            ),
        ),
    ],
)
def test_unrun_summary_verbosity(
    pytester: pytest.Pytester, args: list[str], shown: int, truncated: bool
) -> None:
    config = pytester.parseconfig(*args)
    session = DSession(config)
    session._summary_report = "worker restarting disabled"
    session._max_worker_restart_reached = True
    session._collected_ids = [f"test_example.py::test_{i:02d}" for i in range(20)]
    session._reported_ids = set(session._collected_ids[:2])
    output: list[str] = []
    separators: list[str] = []
    reporter = SimpleNamespace(
        write_line=output.append,
        write_sep=lambda separator, text: separators.append(text),
    )

    session.pytest_terminal_summary(reporter)

    summary = "18 tests were not run because no worker was left to run them"
    expected = [summary + (":" if shown else "")]
    expected.extend(f"  {nodeid}" for nodeid in session._collected_ids[2 : 2 + shown])
    if truncated:
        expected.append("  ... and 10 more, use '-vv' to show all")
    assert output == expected
    assert separators == ([] if "-q" in args else ["xdist: worker restarting disabled"])


@pytest.mark.parametrize("count", [8, 9])
def test_unrun_summary_truncation_boundary(
    pytester: pytest.Pytester, count: int
) -> None:
    session = DSession(pytester.parseconfig())
    session._collected_ids = [f"test_example.py::test_{i}" for i in range(count)]
    output: list[str] = []

    session._report_tests_not_run(SimpleNamespace(write_line=output.append))

    expected = [f"{count} tests were not run because no worker was left to run them:"]
    expected.extend(f"  test_example.py::test_{i}" for i in range(8))
    if count == 9:
        expected.append("  ... and 1 more, use '-vv' to show all")
    assert output == expected


class TestEachScheduling:
    def test_schedule_load_simple(self, pytester: pytest.Pytester) -> None:
        config = pytester.parseconfig("--tx=2*popen")
        sched = EachScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        collection = ["a.py::test_1"]
        assert not sched.collection_is_completed
        sched.add_node_collection(node1, collection)
        assert not sched.collection_is_completed
        sched.add_node_collection(node2, collection)
        assert bool(sched.collection_is_completed)
        assert sched.node2collection[node1] == collection
        assert sched.node2collection[node2] == collection
        sched.schedule()
        assert sched.tests_finished
        assert node1.sent == ["ALL"]
        assert node2.sent == ["ALL"]
        sched.mark_test_complete(node1, 0)
        assert sched.tests_finished
        sched.mark_test_complete(node2, 0)
        assert sched.tests_finished

    def test_schedule_remove_node(self, pytester: pytest.Pytester) -> None:
        config = pytester.parseconfig("--tx=popen")
        sched = EachScheduling(config)
        node1 = MockNode()
        sched.add_node(node1)
        collection = ["a.py::test_1"]
        assert not sched.collection_is_completed
        sched.add_node_collection(node1, collection)
        assert bool(sched.collection_is_completed)
        assert sched.node2collection[node1] == collection
        sched.schedule()
        assert sched.tests_finished
        crashitem = sched.remove_node(node1)
        assert crashitem
        assert sched.tests_finished
        assert not sched.nodes

    def test_replacement_has_no_work_after_last_test_crashes(
        self, pytester: pytest.Pytester
    ) -> None:
        config = pytester.parseconfig("--tx=2*popen")
        sched = EachScheduling(config)
        crashed, survivor, replacement = MockNode(), MockNode(), MockNode()
        collection = ["a.py::test_first", "a.py::test_last"]
        for node in (crashed, survivor):
            sched.add_node(node)
            sched.add_node_collection(node, collection)
        sched.schedule()
        sched.mark_test_complete(crashed, 0)
        assert sched.remove_node(crashed) == "a.py::test_last"
        assert not sched.tests_finished

        sched.add_node(replacement)
        sched.add_node_collection(replacement, collection)
        sched.schedule()

        assert replacement.sent == []
        assert replacement.shutting_down
        assert survivor.sent == ["ALL"]
        assert sched.remove_node(replacement) is None
        sched.mark_test_complete(survivor, 0)
        sched.mark_test_complete(survivor, 1)
        assert sched.tests_finished

    def test_replacement_can_be_replaced_again(self, pytester: pytest.Pytester) -> None:
        config = pytester.parseconfig("--tx=popen")
        sched = EachScheduling(config)
        initial, replacement, final = MockNode(), MockNode(), MockNode()
        collection = ["a.py::test_a", "a.py::test_b", "a.py::test_c", "a.py::test_d"]
        for node in (initial, replacement, final):
            node.gateway.spec = execnet.XSpec("popen")

        sched.add_node(initial)
        sched.add_node_collection(initial, collection)
        sched.schedule()
        assert sched.remove_node(initial) == collection[0]

        sched.add_node(replacement)
        sched.add_node_collection(replacement, collection)
        sched.schedule()
        assert replacement.sent == [1, 2, 3]
        sched.mark_test_complete(replacement, 1)
        assert sched.remove_node(replacement) == collection[2]

        sched.add_node(final)
        sched.add_node_collection(final, collection)
        sched.schedule()
        assert final.sent == [3]
        sched.mark_test_complete(final, 3)
        assert sched.tests_finished


class TestLoadScheduling:
    def test_schedule_load_simple(self, pytester: pytest.Pytester) -> None:
        config = pytester.parseconfig("--tx=2*popen")
        sched = LoadScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        collection = ["a.py::test_1", "a.py::test_2"]
        assert not sched.collection_is_completed
        sched.add_node_collection(node1, collection)
        assert not sched.collection_is_completed
        sched.add_node_collection(node2, collection)
        assert bool(sched.collection_is_completed)
        assert sched.node2collection[node1] == collection
        assert sched.node2collection[node2] == collection
        sched.schedule()
        assert not sched.pending
        assert sched.tests_finished
        assert len(node1.sent) == 1
        assert len(node2.sent) == 1
        assert node1.sent == [0]
        assert node2.sent == [1]
        sent10 = node1.sent[0]
        assert isinstance(sent10, int)
        sched.mark_test_complete(node1, sent10)
        assert sched.tests_finished

    def test_schedule_batch_size(self, pytester: pytest.Pytester) -> None:
        config = pytester.parseconfig("--tx=2*popen")
        sched = LoadScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        col = ["xyz"] * 6
        sched.add_node_collection(node1, col)
        sched.add_node_collection(node2, col)
        sched.schedule()
        # assert not sched.tests_finished
        sent1 = node1.sent
        sent2 = node2.sent
        assert sent1 == [0, 1]
        assert sent2 == [2, 3]
        assert sched.pending == [4, 5]
        assert sched.node2pending[node1] == sent1
        assert sched.node2pending[node2] == sent2
        assert len(sched.pending) == 2
        sched.mark_test_complete(node1, 0)
        assert node1.sent == [0, 1, 4]
        assert sched.pending == [5]
        assert node2.sent == [2, 3]
        sched.mark_test_complete(node1, 1)
        assert node1.sent == [0, 1, 4, 5]
        assert not sched.pending

    def test_schedule_maxchunk_none(self, pytester: pytest.Pytester) -> None:
        config = pytester.parseconfig("--tx=2*popen")
        sched = LoadScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        col = [f"test{i}" for i in range(16)]
        sched.add_node_collection(node1, col)
        sched.add_node_collection(node2, col)
        sched.schedule()
        assert node1.sent == [0, 1]
        assert node2.sent == [2, 3]
        assert sched.pending == list(range(4, 16))
        assert sched.node2pending[node1] == node1.sent
        assert sched.node2pending[node2] == node2.sent
        sched.mark_test_complete(node1, 0)
        assert node1.sent == [0, 1, 4, 5]
        assert sched.pending == list(range(6, 16))
        sched.mark_test_complete(node1, 1)
        assert node1.sent == [0, 1, 4, 5]
        assert sched.pending == list(range(6, 16))

        for i in range(7, 16):
            sched.mark_test_complete(node1, i - 3)
            assert node1.sent == [0, 1, *range(4, i)]
            assert node2.sent == [2, 3]
            assert sched.pending == list(range(i, 16))

    def test_schedule_maxchunk_1(self, pytester: pytest.Pytester) -> None:
        config = pytester.parseconfig("--tx=2*popen", "--maxschedchunk=1")
        sched = LoadScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        col = [f"test{i}" for i in range(16)]
        sched.add_node_collection(node1, col)
        sched.add_node_collection(node2, col)
        sched.schedule()
        assert node1.sent == [0, 1]
        assert node2.sent == [2, 3]
        assert sched.pending == list(range(4, 16))
        assert sched.node2pending[node1] == node1.sent
        assert sched.node2pending[node2] == node2.sent

        for complete_index, first_pending in enumerate(range(5, 16)):
            sent_index = node1.sent[complete_index]
            assert isinstance(sent_index, int)
            sched.mark_test_complete(node1, sent_index)
            assert node1.sent == [0, 1, *range(4, first_pending)]
            assert node2.sent == [2, 3]
            assert sched.pending == list(range(first_pending, 16))

    def test_schedule_fewer_tests_than_nodes(self, pytester: pytest.Pytester) -> None:
        config = pytester.parseconfig("--tx=3*popen")
        sched = LoadScheduling(config)
        node1, node2, node3 = MockNode(), MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        sched.add_node(node3)
        col = ["xyz"] * 2
        sched.add_node_collection(node1, col)
        sched.add_node_collection(node2, col)
        sched.add_node_collection(node3, col)
        assert sched.collection_is_completed
        sched.schedule()
        # assert not sched.tests_finished
        assert node1.sent == [0]
        assert node2.sent == [1]
        assert node3.sent == []
        assert not sched.pending

    def test_schedule_fewer_than_two_tests_per_node(
        self, pytester: pytest.Pytester
    ) -> None:
        config = pytester.parseconfig("--tx=3*popen")
        sched = LoadScheduling(config)
        node1, node2, node3 = MockNode(), MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        sched.add_node(node3)
        col = ["xyz"] * 5
        sched.add_node_collection(node1, col)
        sched.add_node_collection(node2, col)
        sched.add_node_collection(node3, col)
        assert sched.collection_is_completed
        sched.schedule()
        # assert not sched.tests_finished
        assert node1.sent == [0, 3]
        assert node2.sent == [1, 4]
        assert node3.sent == [2]
        assert not sched.pending

    def test_add_remove_node(self, pytester: pytest.Pytester) -> None:
        config = pytester.parseconfig("--tx=popen")
        sched = LoadScheduling(config)
        node = MockNode()
        sched.add_node(node)
        collection = ["test_file.py::test_func"]
        sched.add_node_collection(node, collection)
        assert sched.collection_is_completed
        sched.schedule()
        assert not sched.pending
        crashitem = sched.remove_node(node)
        assert crashitem == collection[0]

    def test_different_tests_collected(self, pytester: pytest.Pytester) -> None:
        """
        Test that LoadScheduling is reporting collection errors when
        different test ids are collected by workers.
        """

        class CollectHook:
            """Dummy hook that stores collection reports."""

            def __init__(self) -> None:
                self.reports: list[pytest.CollectReport] = []

            def pytest_collectreport(self, report: pytest.CollectReport) -> None:
                self.reports.append(report)

        collect_hook = CollectHook()
        config = pytester.parseconfig("--tx=2*popen")
        config.pluginmanager.register(collect_hook, "collect_hook")
        sched = LoadScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        sched.add_node_collection(node1, ["a.py::test_1"])
        sched.add_node_collection(node2, ["a.py::test_2"])
        sched.schedule()
        assert len(collect_hook.reports) == 1
        rep = collect_hook.reports[0]
        assert isinstance(rep.longrepr, str)
        assert "Different tests were collected between" in rep.longrepr

    def test_stealing_when_pending_empty(self, pytester: pytest.Pytester) -> None:
        config = pytester.parseconfig("--tx=2*popen")
        sched = LoadScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        col = [f"test_load.py::test_{i}" for i in range(32)]
        sched.add_node_collection(node1, col)
        sched.add_node_collection(node2, col)
        sched.schedule()
        # Initial chunk size is 32 // 2 // 4 = 4
        assert node1.sent == [0, 1, 2, 3]
        assert node2.sent == [4, 5, 6, 7]
        assert sched.pending == list(range(8, 32))

        # node1 finishes all tests while node2 is stuck on test 4
        idx = 0
        while idx < len(node1.sent):
            sent = node1.sent[idx]
            assert isinstance(sent, int)
            sched.mark_test_complete(node1, sent)
            idx += 1
            if not sched.pending and node2.stolen:
                break

        # node1 should have stolen [6, 7] from node2 instead of shutting down
        assert not node1.shutting_down
        assert node2.stolen == [6, 7]
        assert sched.steal_requested_from_node == node2
        assert not sched.tests_finished

        sched.remove_pending_tests_from_node(node2, [6, 7])
        assert sched.steal_requested_from_node is None
        assert 6 in node1.sent or 7 in node1.sent

        # Finish remaining tests on node1 and node2
        while idx < len(node1.sent):
            sent = node1.sent[idx]
            assert isinstance(sent, int)
            sched.mark_test_complete(node1, sent)
            idx += 1

        sched.mark_test_complete(node2, 4)
        sched.mark_test_complete(node2, 5)
        assert sched.tests_finished

    def test_stealing_empty_unscheduled_response(
        self, pytester: pytest.Pytester
    ) -> None:
        config = pytester.parseconfig("--tx=2*popen")
        sched = LoadScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        col = [f"test_load.py::test_{i}" for i in range(32)]
        sched.add_node_collection(node1, col)
        sched.add_node_collection(node2, col)
        sched.schedule()

        # Drain pending via node1 until steal is requested from node2
        idx = 0
        while idx < len(node1.sent) and not node2.stolen:
            sent = node1.sent[idx]
            assert isinstance(sent, int)
            sched.mark_test_complete(node1, sent)
            idx += 1

        assert node2.stolen == [6, 7]
        # Simulate node2 already running 4 and 5 before steal arrived
        sched.mark_test_complete(node2, 4)
        sched.mark_test_complete(node2, 5)
        sched.remove_pending_tests_from_node(node2, [])
        assert sched.steal_requested_from_node is None
        assert node1.shutting_down
        assert not bool(node2.shutting_down)
        sched.mark_test_complete(node2, 6)
        assert node2.shutting_down
        assert sched.tests_finished

    def test_remove_node_clears_steal_request(
        self, pytester: pytest.Pytester
    ) -> None:
        config = pytester.parseconfig("--tx=2*popen")
        sched = LoadScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        col = [f"test_load.py::test_{i}" for i in range(32)]
        sched.add_node_collection(node1, col)
        sched.add_node_collection(node2, col)
        sched.schedule()

        idx = 0
        while idx < len(node1.sent) and not node2.stolen:
            sent = node1.sent[idx]
            assert isinstance(sent, int)
            sched.mark_test_complete(node1, sent)
            idx += 1

        assert sched.steal_requested_from_node == node2
        crashitem = sched.remove_node(node2)
        assert crashitem == col[4]
        assert sched.steal_requested_from_node is None
        assert not node1.shutting_down
        assert len(node1.sent) > idx


class TestWorkStealingScheduling:
    def test_ideal_case(self, pytester: pytest.Pytester) -> None:
        config = pytester.parseconfig("--tx=2*popen")
        sched = WorkStealingScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        collection = [f"test_workstealing.py::test_{i}" for i in range(16)]
        assert not sched.collection_is_completed
        sched.add_node_collection(node1, collection)
        assert not sched.collection_is_completed
        sched.add_node_collection(node2, collection)
        assert bool(sched.collection_is_completed)
        assert sched.node2collection[node1] == collection
        assert sched.node2collection[node2] == collection
        sched.schedule()
        assert not sched.pending
        assert not sched.tests_finished
        assert node1.sent == list(range(8))
        assert node2.sent == list(range(8, 16))
        for i in range(8):
            sent1, sent2 = node1.sent[i], node2.sent[i]
            assert isinstance(sent1, int) and isinstance(sent2, int)
            sched.mark_test_complete(node1, sent1)
            sched.mark_test_complete(node2, sent2)
        assert bool(sched.tests_finished)
        assert node1.stolen == []
        assert node2.stolen == []

    def test_stealing(self, pytester: pytest.Pytester) -> None:
        config = pytester.parseconfig("--tx=2*popen")
        sched = WorkStealingScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        collection = [f"test_workstealing.py::test_{i}" for i in range(16)]
        sched.add_node_collection(node1, collection)
        sched.add_node_collection(node2, collection)
        assert sched.collection_is_completed
        sched.schedule()
        assert node1.sent == list(range(8))
        assert node2.sent == list(range(8, 16))
        for i in range(8):
            sent = node1.sent[i]
            assert isinstance(sent, int)
            sched.mark_test_complete(node1, sent)
        assert node2.stolen == list(range(12, 16))
        sched.remove_pending_tests_from_node(node2, node2.stolen)
        for i in range(4):
            sent = node2.sent[i]
            assert isinstance(sent, int)
            sched.mark_test_complete(node2, sent)
        assert node1.stolen == [14, 15]
        sched.remove_pending_tests_from_node(node1, node1.stolen)
        sched.mark_test_complete(node1, 12)
        sched.mark_test_complete(node2, 14)
        assert node2.stolen == list(range(12, 16))
        assert node1.stolen == [14, 15]
        assert sched.tests_finished

    def test_steal_on_add_node(self, pytester: pytest.Pytester) -> None:
        node = MockNode()
        config = pytester.parseconfig("--tx=popen")
        sched = WorkStealingScheduling(config)
        sched.add_node(node)
        collection = [f"test_workstealing.py::test_{i}" for i in range(5)]
        sched.add_node_collection(node, collection)
        assert sched.collection_is_completed
        sched.schedule()
        assert not sched.pending
        sched.mark_test_complete(node, 0)
        node2 = MockNode()
        sched.add_node(node2)
        sched.add_node_collection(node2, collection)
        assert sched.collection_is_completed
        sched.schedule()
        assert node.stolen == [3, 4]
        sched.remove_pending_tests_from_node(node, node.stolen)
        sched.mark_test_complete(node, 1)
        sched.mark_test_complete(node2, 3)
        assert sched.tests_finished
        assert node2.stolen == []

    def test_schedule_fewer_tests_than_nodes(self, pytester: pytest.Pytester) -> None:
        config = pytester.parseconfig("--tx=3*popen")
        sched = WorkStealingScheduling(config)
        node1, node2, node3 = MockNode(), MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        sched.add_node(node3)
        col = ["xyz"] * 2
        sched.add_node_collection(node1, col)
        sched.add_node_collection(node2, col)
        sched.add_node_collection(node3, col)
        sched.schedule()
        assert node1.sent == []
        assert node1.stolen == []
        assert node2.sent == [0]
        assert node2.stolen == []
        assert node3.sent == [1]
        assert node3.stolen == []
        assert not sched.pending
        assert sched.tests_finished

    def test_schedule_fewer_than_two_tests_per_node(
        self, pytester: pytest.Pytester
    ) -> None:
        config = pytester.parseconfig("--tx=3*popen")
        sched = WorkStealingScheduling(config)
        node1, node2, node3 = MockNode(), MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        sched.add_node(node3)
        col = ["xyz"] * 5
        sched.add_node_collection(node1, col)
        sched.add_node_collection(node2, col)
        sched.add_node_collection(node3, col)
        sched.schedule()
        assert node1.sent == [0]
        assert node2.sent == [1, 2]
        assert node3.sent == [3, 4]
        assert not sched.pending
        assert not sched.tests_finished
        sent10 = node1.sent[0]
        assert isinstance(sent10, int)
        sent20 = node2.sent[0]
        assert isinstance(sent20, int)
        sent30 = node3.sent[0]
        assert isinstance(sent30, int)
        sent31 = node3.sent[1]
        assert isinstance(sent31, int)
        sched.mark_test_complete(node1, sent10)
        sched.mark_test_complete(node2, sent20)
        sched.mark_test_complete(node3, sent30)
        sched.mark_test_complete(node3, sent31)
        assert bool(sched.tests_finished)
        assert node1.stolen == []
        assert node2.stolen == []
        assert node3.stolen == []

    def test_add_remove_node(self, pytester: pytest.Pytester) -> None:
        node = MockNode()
        config = pytester.parseconfig("--tx=popen")
        sched = WorkStealingScheduling(config)
        sched.add_node(node)
        collection = ["test_file.py::test_func"]
        sched.add_node_collection(node, collection)
        assert sched.collection_is_completed
        sched.schedule()
        assert not sched.pending
        crashitem = sched.remove_node(node)
        assert crashitem == collection[0]

    def test_different_tests_collected(self, pytester: pytest.Pytester) -> None:
        class CollectHook:
            def __init__(self) -> None:
                self.reports: list[pytest.CollectReport] = []

            def pytest_collectreport(self, report: pytest.CollectReport) -> None:
                self.reports.append(report)

        collect_hook = CollectHook()
        config = pytester.parseconfig("--tx=2*popen")
        config.pluginmanager.register(collect_hook, "collect_hook")
        sched = WorkStealingScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        sched.add_node_collection(node1, ["a.py::test_1"])
        sched.add_node_collection(node2, ["a.py::test_2"])
        sched.schedule()
        assert len(collect_hook.reports) == 1
        rep = collect_hook.reports[0]
        assert isinstance(rep.longrepr, str)
        assert "Different tests were collected between" in rep.longrepr

    def test_stealing_when_pending_empty(self, pytester: pytest.Pytester) -> None:
        config = pytester.parseconfig("--tx=2*popen")
        sched = LoadScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        col = [f"test_load.py::test_{i}" for i in range(32)]
        sched.add_node_collection(node1, col)
        sched.add_node_collection(node2, col)
        sched.schedule()
        # Initial chunk size is 32 // 2 // 4 = 4
        assert node1.sent == [0, 1, 2, 3]
        assert node2.sent == [4, 5, 6, 7]
        assert sched.pending == list(range(8, 32))

        # node1 finishes all tests while node2 is stuck on test 4
        idx = 0
        while idx < len(node1.sent):
            sent = node1.sent[idx]
            assert isinstance(sent, int)
            sched.mark_test_complete(node1, sent)
            idx += 1
            if not sched.pending and node2.stolen:
                break

        # node1 should have stolen [6, 7] from node2 instead of shutting down
        assert not node1.shutting_down
        assert node2.stolen == [6, 7]
        assert sched.steal_requested_from_node == node2
        assert not sched.tests_finished

        sched.remove_pending_tests_from_node(node2, [6, 7])
        assert sched.steal_requested_from_node is None
        assert 6 in node1.sent or 7 in node1.sent

        # Finish remaining tests on node1 and node2
        while idx < len(node1.sent):
            sent = node1.sent[idx]
            assert isinstance(sent, int)
            sched.mark_test_complete(node1, sent)
            idx += 1

        sched.mark_test_complete(node2, 4)
        sched.mark_test_complete(node2, 5)
        assert sched.tests_finished

    def test_stealing_empty_unscheduled_response(
        self, pytester: pytest.Pytester
    ) -> None:
        config = pytester.parseconfig("--tx=2*popen")
        sched = LoadScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        col = [f"test_load.py::test_{i}" for i in range(32)]
        sched.add_node_collection(node1, col)
        sched.add_node_collection(node2, col)
        sched.schedule()

        # Drain pending via node1 until steal is requested from node2
        idx = 0
        while idx < len(node1.sent) and not node2.stolen:
            sent = node1.sent[idx]
            assert isinstance(sent, int)
            sched.mark_test_complete(node1, sent)
            idx += 1

        assert node2.stolen == [6, 7]
        # Simulate node2 already running 4 and 5 before steal arrived
        sched.mark_test_complete(node2, 4)
        sched.mark_test_complete(node2, 5)
        sched.remove_pending_tests_from_node(node2, [])
        assert sched.steal_requested_from_node is None
        assert node1.shutting_down
        assert not bool(node2.shutting_down)
        sched.mark_test_complete(node2, 6)
        assert node2.shutting_down
        assert sched.tests_finished

    def test_remove_node_clears_steal_request(
        self, pytester: pytest.Pytester
    ) -> None:
        config = pytester.parseconfig("--tx=2*popen")
        sched = LoadScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        col = [f"test_load.py::test_{i}" for i in range(32)]
        sched.add_node_collection(node1, col)
        sched.add_node_collection(node2, col)
        sched.schedule()

        idx = 0
        while idx < len(node1.sent) and not node2.stolen:
            sent = node1.sent[idx]
            assert isinstance(sent, int)
            sched.mark_test_complete(node1, sent)
            idx += 1

        assert sched.steal_requested_from_node == node2
        crashitem = sched.remove_node(node2)
        assert crashitem == col[4]
        assert sched.steal_requested_from_node is None
        assert not node1.shutting_down
        assert len(node1.sent) > idx


SchedType = type[LoadScheduling | WorkStealingScheduling]


@pytest.mark.parametrize("scheduler", [LoadScheduling, WorkStealingScheduling])
class TestReplacementScheduling:
    def _setup(
        self, pytester: pytest.Pytester, scheduler: SchedType
    ) -> tuple[LoadScheduling | WorkStealingScheduling, MockNode, MockNode, list[str]]:
        sched = scheduler(pytester.parseconfig("--tx=2*popen"))
        node1, node2 = MockNode(), MockNode()
        collection = [f"a.py::test_{i}" for i in range(10)]
        for node in (node1, node2):
            sched.add_node(node)
            sched.add_node_collection(node, collection)
        sched.schedule()
        return sched, node1, node2, collection

    def test_replacement_not_scheduled_before_collection(
        self, pytester: pytest.Pytester, scheduler: SchedType
    ) -> None:
        sched, node1, node2, collection = self._setup(pytester, scheduler)
        sched.remove_node(node1)
        replacement = MockNode()
        sched.add_node(replacement)
        sched.schedule()
        assert not replacement.sent and not node2.stolen
        assert not replacement.shutting_down
        sched.add_node_collection(replacement, collection)
        sched.schedule()
        assert replacement.sent

    def test_replacement_collecting_during_initial_schedule(
        self, pytester: pytest.Pytester, scheduler: SchedType
    ) -> None:
        sched = scheduler(pytester.parseconfig("--tx=2*popen"))
        n1, n2, n3 = MockNode(), MockNode(), MockNode()
        col = [f"a.py::test_{i}" for i in range(10)]
        sched.add_node(n1)
        sched.add_node(n2)
        sched.add_node_collection(n1, col)
        sched.remove_node(n1)
        sched.add_node(n3)
        sched.add_node_collection(n2, col)
        sched.schedule()
        assert n2.sent and not n3.sent and not n2.stolen
        sched.add_node_collection(n3, col)
        sched.schedule()
        assert n3.sent or n2.stolen

    def test_replacement_with_different_collection_is_shut_down(
        self, pytester: pytest.Pytester, scheduler: SchedType
    ) -> None:
        reports: list[pytest.CollectReport] = []

        class CollectHook:
            def pytest_collectreport(self, report: pytest.CollectReport) -> None:
                reports.append(report)

        sched, node1, _node2, col = self._setup(pytester, scheduler)
        sched.config.pluginmanager.register(CollectHook(), "collect_hook")
        sched.remove_node(node1)
        rep = MockNode()
        sched.add_node(rep)
        sched.add_node_collection(rep, col[:1])
        sched.schedule()
        assert rep.shutting_down and not rep.sent and len(reports) == 1
        assert "Different tests were collected between" in str(reports[0].longrepr)


@pytest.mark.parametrize("dist", ["load", "worksteal"])
def test_replacement_with_shorter_collection_no_indexerror(
    pytester: pytest.Pytester, dist: str
) -> None:
    pytester.makeconftest(
        """
        from pathlib import Path
        def pytest_collection_modifyitems(config, items):
            if getattr(config, "workerinput", {}).get("workerid", "gw0") not in ("gw0", "gw1"):
                items[:] = items[:1]
        def pytest_xdist_node_collection_finished(node, ids):
            if node.gateway.id not in ("gw0", "gw1"):
                Path("replacement_done").write_text("1")
        """
    )
    pytester.makepyfile(
        """
        import os, time
        from pathlib import Path
        def _wait():
            done, end = Path("replacement_done"), time.monotonic() + 30
            while not done.exists() and time.monotonic() < end:
                time.sleep(0.02)
            assert done.exists(), "replacement worker did not finish collection"
        def test_0_crash():
            if not Path("crashed").exists():
                Path("crashed").write_text("1")
                os._exit(1)
        test_1 = test_2 = test_3 = test_4 = test_5 = _wait
        """
    )
    res = pytester.runpytest("-n2", f"--dist={dist}")
    assert "INTERNALERROR" not in (out := res.stdout.str()) and "IndexError" not in out
    res.stdout.fnmatch_lines(["*Different tests were collected between*"])


class TestLoadScopeScheduling:
    def test_replacement_nodes_collecting_one_at_a_time(
        self, pytester: pytest.Pytester
    ) -> None:
        config = pytester.parseconfig("--tx=2*popen")
        sched = LoadScopeScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        collection = [f"test_{i}.py::test" for i in range(10)]
        sched.add_node_collection(node1, collection)
        sched.add_node_collection(node2, collection)
        sched.schedule()
        # Both workers crash and are replaced.
        sched.remove_node(node1)
        sched.remove_node(node2)
        node3, node4 = MockNode(), MockNode()
        sched.add_node(node3)
        sched.add_node(node4)

        sched.add_node_collection(node3, collection)
        sched.schedule()
        assert node3.sent
        assert not node4.sent

        sched.add_node_collection(node4, collection)
        sched.schedule()
        assert node4.sent

    def test_replacement_collecting_during_initial_schedule(
        self, pytester: pytest.Pytester
    ) -> None:
        config = pytester.parseconfig("--tx=2*popen")
        sched = LoadScopeScheduling(config)
        node1, node2 = MockNode(), MockNode()
        sched.add_node(node1)
        sched.add_node(node2)
        collection = [f"test_{i}.py::test" for i in range(10)]
        # The first worker crashes after collecting, while the second is still collecting.
        sched.add_node_collection(node1, collection)
        sched.remove_node(node1)
        node3 = MockNode()
        sched.add_node(node3)

        sched.add_node_collection(node2, collection)
        sched.schedule()
        assert node2.sent
        assert not node3.sent

        sched.add_node_collection(node3, collection)
        sched.schedule()
        assert node3.sent

    def test_replacement_with_different_collection_is_shut_down(
        self, pytester: pytest.Pytester
    ) -> None:
        reports: list[pytest.CollectReport] = []

        class CollectHook:
            def pytest_collectreport(self, report: pytest.CollectReport) -> None:
                reports.append(report)

        config = pytester.parseconfig("--tx=popen")
        config.pluginmanager.register(CollectHook(), "collect_hook")
        sched = LoadScopeScheduling(config)
        node1 = MockNode()
        sched.add_node(node1)
        sched.add_node_collection(node1, ["a.py::test_1", "b.py::test_1"])
        sched.schedule()
        sched.remove_node(node1)
        node2 = MockNode()
        sched.add_node(node2)

        sched.add_node_collection(node2, ["a.py::test_1"])
        sched.schedule()
        assert node2.shutting_down
        assert not node2.sent
        assert len(reports) == 1
        assert isinstance(reports[0].longrepr, str)
        assert "Different tests were collected between" in reports[0].longrepr


class TestLoadGroupScheduling:
    def test_unmarked_nodeids_are_not_parsed(self, pytester: pytest.Pytester) -> None:
        sched = LoadGroupScheduling(pytester.parseconfig("--tx=2*popen"))
        first, second = MockNode(), MockNode()
        ids = ["a.py::test_one@db", "a.py::test_two@db"]
        sched.add_node(first)
        sched.add_node(second)
        sched.add_node_collection(first, ids)
        sched.add_node_collection(second, ids, [None, None])
        sched.schedule()
        assert first.sent == [0]
        assert second.sent == [1]

    @pytest.mark.parametrize("replacement", [False, True])
    @pytest.mark.parametrize(
        ("nodeid", "group"),
        [
            ("a.py::test@db", "other"),
            # Both pairs used to be encoded as "a.py::test@db@slow".
            ("a.py::test", "db@slow"),
        ],
    )
    def test_group_mismatch(
        self, pytester: pytest.Pytester, replacement: bool, nodeid: str, group: str
    ) -> None:
        reports: list[pytest.CollectReport] = []

        class CollectHook:
            def pytest_collectreport(self, report: pytest.CollectReport) -> None:
                reports.append(report)

        config = pytester.parseconfig("--tx=popen" if replacement else "--tx=2*popen")
        config.pluginmanager.register(CollectHook())
        sched = LoadGroupScheduling(config)
        first, second = MockNode(), MockNode()
        sched.add_node(first)
        sched.add_node_collection(first, ["a.py::test@db"], ["slow"])
        if replacement:
            sched.schedule()
            sched.remove_node(first)

        sched.add_node(second)
        sched.add_node_collection(second, [nodeid], [group])
        sched.schedule()

        assert not second.sent
        assert len(reports) == 1
        assert reports[0].failed
        assert isinstance(reports[0].longrepr, str)
        assert "-('a.py::test@db', 'slow')" in reports[0].longrepr
        assert f"+{(nodeid, group)!r}" in reports[0].longrepr
        if replacement:
            assert second.shutting_down
            assert second not in sched.registered_collections
        else:
            assert not first.sent

    def test_replacement_preserves_nodeids(self, pytester: pytest.Pytester) -> None:
        sched = LoadGroupScheduling(pytester.parseconfig("--tx=popen"))
        first, second = MockNode(), MockNode()
        ids = ["a.py::test_one", "a.py::test_two"]
        groups = ["db@slow", "db@slow"]
        sched.add_node(first)
        sched.add_node_collection(first, ids, groups)
        sched.schedule()
        assert first.sent == [0, 1]
        sched.mark_test_complete(first, 0)
        assert sched.remove_node(first) == ids[1]

        sched.add_node(second)
        sched.add_node_collection(second, ids, groups)
        sched.schedule()
        assert second.sent == [1]
        assert sched.has_pending
        sched.mark_test_complete(second, 1)
        assert not sched.has_pending


@pytest.mark.parametrize(
    "scheduler", [LoadScopeScheduling, LoadFileScheduling, LoadGroupScheduling]
)
class TestScopeSchedulingOccurrences:
    def test_duplicate_completion(
        self, pytester: pytest.Pytester, scheduler: type[LoadScopeScheduling]
    ) -> None:
        sched = scheduler(pytester.parseconfig("--tx=popen"))
        node = MockNode()
        sched.add_node(node)
        sched.add_node_collection(node, ["a.py::test_same"] * 2)

        sched.schedule()
        assert node.sent == [0, 1]
        sched.mark_test_complete(node, 0)
        assert bool(sched.has_pending)
        sched.mark_test_complete(node, 1)
        assert not sched.has_pending
        assert sched.tests_finished

    def test_duplicate_restart(
        self, pytester: pytest.Pytester, scheduler: type[LoadScopeScheduling]
    ) -> None:
        sched = scheduler(pytester.parseconfig("--tx=popen"))
        collection = ["a.py::test_same"] * 3
        node = MockNode()
        sched.add_node(node)
        sched.add_node_collection(node, collection)
        sched.schedule()
        assert node.sent == [0, 1, 2]
        sched.mark_test_complete(node, 0)

        assert sched.remove_node(node) == "a.py::test_same"
        replacement = MockNode()
        sched.add_node(replacement)
        sched.add_node_collection(replacement, collection)
        sched.schedule()
        assert replacement.sent == [1, 2]
        sched.mark_test_complete(replacement, 1)
        assert bool(sched.has_pending)
        sched.mark_test_complete(replacement, 2)
        assert not sched.has_pending
        assert sched.tests_finished


class TestDistReporter:
    @pytest.mark.parametrize("isatty", [False, True])
    @pytest.mark.parametrize("no_header", [False, True])
    def test_no_header(
        self,
        pytester: pytest.Pytester,
        monkeypatch: pytest.MonkeyPatch,
        isatty: bool,
        no_header: bool,
    ) -> None:
        args = ["-v"]
        if no_header:
            args.append("--no-header")
        config = pytester.parseconfig(*args)
        output = StringIO()
        terminal = TerminalReporter(config, file=output)
        monkeypatch.setattr(terminal, "isatty", isatty)
        config.pluginmanager.register(terminal, "terminalreporter")
        reporter = TerminalDistReporter(config)
        spec = execnet.XSpec("popen//id=gw0")
        gateway = cast(
            execnet.Gateway,
            SimpleNamespace(
                id="gw0",
                spec=spec,
                _rinfo=lambda: SimpleNamespace(
                    executable="/different/python",
                    version_info=(3, 13, 0),
                    platform="test",
                    cwd="/work",
                ),
            ),
        )
        node = cast(
            WorkerController,
            SimpleNamespace(
                gateway=gateway,
                workerinfo={
                    "id": "gw0",
                    "executable": "/different/python",
                    "version": "worker version",
                },
            ),
        )

        reporter.pytest_xdist_setupnodes([spec])
        reporter.pytest_xdist_newgateway(gateway)
        reporter.pytest_testnodeready(node)
        reporter.setstatus(spec, WorkerStatus.CollectionDone, tests_collected=1)
        reporter.ensure_show_status()
        header = output.getvalue()
        if no_header:
            assert header == ""
        else:
            assert "created: 1/1 worker" in header
            assert "[gw0] test Python 3.13.0 cwd: /work" in header
            assert "[gw0] Python worker version" in header
            assert "1 worker [1 item]" in header

        reporter.pytest_testnodedown(node, "worker failure")
        assert "[gw0] node down: worker failure" in output.getvalue()[len(header) :]

    @pytest.mark.xfail
    def test_rsync_printing(self, pytester: pytest.Pytester, linecomp: Any) -> None:
        config = pytester.parseconfig()
        from _pytest.terminal import TerminalReporter

        rep = TerminalReporter(config, file=linecomp.stringio)
        config.pluginmanager.register(rep, "terminalreporter")
        dsession = DSession(config)

        class gw1:
            id = "X1"
            spec = execnet.XSpec("popen")

        class gw2:
            id = "X2"
            spec = execnet.XSpec("popen")

        # class rinfo:
        #    version_info = (2, 5, 1, 'final', 0)
        #    executable = "hello"
        #    platform = "xyz"
        #    cwd = "qwe"

        # dsession.pytest_xdist_newgateway(gw1, rinfo)
        # linecomp.assert_contains_lines([
        #     "*X1*popen*xyz*2.5*"
        # ])
        dsession.pytest_xdist_rsyncstart(source="hello", gateways=[gw1, gw2])  # type: ignore[attr-defined]
        linecomp.assert_contains_lines(["[X1,X2] rsyncing: hello"])


def test_report_collection_diff_equal() -> None:
    """Test reporting of equal collections."""
    from_collection = to_collection = ["aaa", "bbb", "ccc"]
    assert report_collection_diff(from_collection, to_collection, "1", "2") is None


def test_default_max_worker_restart() -> None:
    class MockConfig:
        class option:
            maxworkerrestart: str | None = None
            numprocesses: int = 0

    config = cast(pytest.Config, MockConfig)

    assert get_default_max_worker_restart(config) is None

    config.option.numprocesses = 2
    assert get_default_max_worker_restart(config) == 8

    config.option.maxworkerrestart = "1"
    assert get_default_max_worker_restart(config) == 1

    config.option.maxworkerrestart = "0"
    assert get_default_max_worker_restart(config) == 0


def test_report_collection_diff_different() -> None:
    """Test reporting of different collections."""
    from_collection = ["aaa", "bbb", "ccc", "YYY"]
    to_collection = ["aZa", "bbb", "XXX", "ccc"]
    error_message = (
        "Different tests were collected between 1 and 2. The difference is:\n"
        "--- 1\n"
        "\n"
        "+++ 2\n"
        "\n"
        "@@ -1,4 +1,4 @@\n"
        "\n"
        "-aaa\n"
        "+aZa\n"
        " bbb\n"
        "+XXX\n"
        " ccc\n"
        "-YYY\n"
        "To see why this happens see 'Known limitations' in documentation "
        "for pytest-xdist"
    )

    msg = report_collection_diff(from_collection, to_collection, "1", "2")
    assert msg == error_message


@pytest.mark.xfail(reason="duplicate test ids not supported yet")
def test_pytest_issue419(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import pytest

        @pytest.mark.parametrize('birth_year', [1988, 1988, ])
        def test_2011_table(birth_year):
            pass
    """
    )
    reprec = pytester.inline_run("-n1")
    reprec.assertoutcome(passed=2)
    assert 0


Created = WorkerStatus.Created
Initialized = WorkerStatus.Initialized
ReadyForCollection = WorkerStatus.ReadyForCollection
CollectionDone = WorkerStatus.CollectionDone


@pytest.mark.parametrize(
    "status_and_items, expected",
    [
        (
            [],
            "",
        ),
        (
            [(Created, 0)],
            "created: 1/1 worker",
        ),
        (
            [(Created, 0), (Created, 0)],
            "created: 2/2 workers",
        ),
        (
            [(Initialized, 0), (Created, 0)],
            "initialized: 1/2 workers",
        ),
        (
            [(Initialized, 0), (Initialized, 0)],
            "initialized: 2/2 workers",
        ),
        (
            [(ReadyForCollection, 0), (Created, 0)],
            "ready: 1/2 workers",
        ),
        (
            [(ReadyForCollection, 0), (ReadyForCollection, 0)],
            "ready: 2/2 workers",
        ),
        (
            [(CollectionDone, 12), (Created, 0)],
            "collecting: 1/2 workers",
        ),
        (
            [(CollectionDone, 12), (CollectionDone, 12)],
            "2 workers [12 items]",
        ),
        (
            [(CollectionDone, 1), (CollectionDone, 1)],
            "2 workers [1 item]",
        ),
        (
            [(CollectionDone, 1)],
            "1 worker [1 item]",
        ),
        # Different number of tests collected will raise an error and should not happen in practice,
        # but we test for it anyway.
        (
            [(CollectionDone, 1), (CollectionDone, 12)],
            "2 workers [1 item]",
        ),
    ],
)
def test_get_workers_status_line(
    status_and_items: Sequence[tuple[WorkerStatus, int]], expected: str
) -> None:
    assert get_workers_status_line(status_and_items) == expected
