from __future__ import annotations

from collections.abc import Sequence

import pytest

from xdist.remote import Producer
from xdist.workermanage import WorkerController

from .loadscope import LoadScopeScheduling


class LoadGroupScheduling(LoadScopeScheduling):
    """Implement load scheduling across nodes, but grouping test by xdist_group mark.

    This class behaves very much like LoadScopeScheduling, but it groups tests by xdist_group mark
    instead of the module or class to which they belong to.
    """

    def __init__(self, config: pytest.Config, log: Producer | None = None) -> None:
        super().__init__(config, log)
        if log is None:
            self.log = Producer("loadgroupsched")
        else:
            self.log = log.loadgroupsched
        self._group_names: dict[str, str] = {}

    def add_node_collection(
        self,
        node: WorkerController,
        collection: Sequence[str],
        group_names: Sequence[str | None] | None = None,
    ) -> None:
        if group_names is not None:
            assert len(collection) == len(group_names)
            tagged_collection = []
            for nodeid, group_name in zip(collection, group_names, strict=False):
                if group_name is None:
                    tagged_collection.append(nodeid)
                else:
                    # Keep the group in the ID so workers that disagree on it
                    # still show a collection difference, and remember the group
                    # so it never has to be parsed back out of the ID.
                    tagged_nodeid = f"{nodeid}@{group_name}"
                    self._group_names[tagged_nodeid] = group_name
                    tagged_collection.append(tagged_nodeid)
            collection = tagged_collection
        super().add_node_collection(node, collection)

    def _split_scope(self, nodeid: str) -> str:
        """Determine the scope (grouping) of a nodeid.

        There are usually 3 cases for a nodeid::

            example/loadsuite/test/test_beta.py::test_beta0
            example/loadsuite/test/test_delta.py::Delta1::test_delta0
            example/loadsuite/epsilon/__init__.py::epsilon.epsilon

        #. Function in a test module.
        #. Method of a class in a test module.
        #. Doctest in a function in a package.

        With loadgroup, two cases are added::

            example/loadsuite/test/test_beta.py::test_beta0
            example/loadsuite/test/test_delta.py::Delta1::test_delta0
            example/loadsuite/epsilon/__init__.py::epsilon.epsilon
            example/loadsuite/test/test_gamma.py::test_beta0@gname
            example/loadsuite/test/test_delta.py::Gamma1::test_gamma0@gname

        The scope of a test in a group is its group name, as sent by the worker along
        with the collection, so tests with the same group name are grouped in a single
        work unit. Every other test is its own scope. In the above example, scopes
        will be::

            example/loadsuite/test/test_beta.py::test_beta0
            example/loadsuite/test/test_delta.py::Delta1::test_delta0
            example/loadsuite/epsilon/__init__.py::epsilon.epsilon
            gname
            gname
        """
        return self._group_names.get(nodeid, nodeid)
