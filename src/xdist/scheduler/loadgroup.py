from __future__ import annotations

from collections.abc import Sequence

import pytest

from xdist.remote import Producer
from xdist.report import report_collection_diff
from xdist.workermanage import WorkerController

from .loadscope import LoadScopeScheduling


class LoadGroupScheduling(LoadScopeScheduling):
    """Implement load scheduling across nodes, but grouping test by xdist_group mark.

    This class behaves very much like LoadScopeScheduling, but it groups tests by xdist_group mark
    instead of the module or class to which they belong to.
    """

    def __init__(self, config: pytest.Config, log: Producer | None = None) -> None:
        super().__init__(config, log)
        self._group_names: dict[WorkerController, tuple[str | None, ...]] = {}
        self._groups: dict[str, str] = {}
        if log is None:
            self.log = Producer("loadgroupsched")
        else:
            self.log = log.loadgroupsched

    def add_node_collection(
        self,
        node: WorkerController,
        collection: Sequence[str],
        group_names: Sequence[str | None] | None = None,
    ) -> None:
        groups = (
            tuple(group_names) if group_names is not None else (None,) * len(collection)
        )
        assert len(collection) == len(groups)
        self._group_names[node] = groups
        if not self.registered_collections:
            self._groups = {
                nodeid: group
                for nodeid, group in zip(collection, groups, strict=True)
                if group is not None
            }
        super().add_node_collection(node, collection)
        if node not in self.registered_collections:
            # A replacement worker with a different collection was rejected.
            del self._group_names[node]

    def _collection_diff(
        self, node: WorkerController, collection: Sequence[str]
    ) -> str | None:
        first = next(iter(self.registered_collections))
        ids = self.registered_collections[first]
        groups = self._group_names[first]
        other_groups = self._group_names[node]
        # Compare the two columns of the ordered (node ID, group) pairs.
        # Only materialize pairs for a mismatch report.
        if ids == collection and groups == other_groups:
            return None
        return report_collection_diff(
            [repr(pair) for pair in zip(ids, groups, strict=True)],
            [repr(pair) for pair in zip(collection, other_groups, strict=True)],
            first.gateway.id,
            node.gateway.id,
        )

    def _split_scope(self, nodeid: str) -> str:
        """Keep group names distinct from the node IDs of unmarked tests."""
        group = self._groups.get(nodeid)
        return f"group:{group}" if group is not None else f"node:{nodeid}"
