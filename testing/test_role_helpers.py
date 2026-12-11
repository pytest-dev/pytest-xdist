from typing import cast

import pytest

import xdist


@pytest.fixture
def config() -> pytest.Config:
    class Option:
        def __init__(self) -> None:
            self.dist = "load"

    class Config:
        def __init__(self) -> None:
            self.config = self
            self.workerinput = {"workerid": "gw5"}
            self.option = Option()

    return cast(pytest.Config, Config())


def test_is_xdist_worker_accepts_config(config: pytest.Config) -> None:
    assert xdist.is_xdist_worker(config)
    del config.workerinput  # type: ignore[attr-defined]
    assert not xdist.is_xdist_worker(config)


def test_is_xdist_controller_accepts_config(config: pytest.Config) -> None:
    assert not xdist.is_xdist_controller(config)

    del config.workerinput  # type: ignore[attr-defined]
    assert xdist.is_xdist_controller(config)

    config.option.dist = "no"
    assert not xdist.is_xdist_controller(config)


def test_is_xdist_controller_without_dist_option(config: pytest.Config) -> None:
    del config.workerinput  # type: ignore[attr-defined]
    del config.option.dist  # type: ignore[attr-defined]

    assert not xdist.is_xdist_controller(config)


def test_get_xdist_worker_id_accepts_config(config: pytest.Config) -> None:
    assert xdist.get_xdist_worker_id(config) == "gw5"
    del config.workerinput  # type: ignore[attr-defined]
    assert xdist.get_xdist_worker_id(config) == "master"


def test_role_helpers_accept_config_without_xdist(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(
        """
        from xdist import get_xdist_worker_id
        from xdist import is_xdist_controller
        from xdist import is_xdist_worker


        def pytest_configure(config):
            assert not is_xdist_worker(config)
            assert not is_xdist_controller(config)
            assert get_xdist_worker_id(config) == "master"
        """
    )
    pytester.makepyfile("def test_example(): pass")

    result = pytester.runpytest("-p", "no:xdist")

    assert result.ret == 0
