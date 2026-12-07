Known limitations
=================

pytest-xdist has some limitations that may be supported in pytest but can't be supported in pytest-xdist.

Order and amount of test must be consistent
-------------------------------------------

It is not possible to have tests that differ in order or their amount across workers.

This is especially true with ``pytest.mark.parametrize``, when values are produced with sets or other unordered iterables/generators.


Example:

.. code-block:: python

    import pytest


    @pytest.mark.parametrize("param", {"a", "b"})
    def test_pytest_parametrize_unordered(param):
        pass

In the example above, the fact that ``set`` are not necessarily ordered can cause different workers
to collect tests in different order, which will throw an error.

Workarounds
~~~~~~~~~~~

A solution to this is to guarantee that the parametrized values have the same order.

Some solutions:

* Convert your sequence to a ``list``.

  .. code-block:: python

    import pytest


    @pytest.mark.parametrize("param", ["a", "b"])
    def test_pytest_parametrize_unordered(param):
        pass

* Sort your sequence, guaranteeing order.

  .. code-block:: python

    import pytest


    @pytest.mark.parametrize("param", sorted({"a", "b"}))
    def test_pytest_parametrize_unordered(param):
        pass

Output (stdout and stderr) from workers
---------------------------------------

With default capture enabled, ``pytest-xdist`` still captures both ``stdout`` and ``stderr`` from workers and includes them in failure reports.

However, the ``-s``/``--capture=no`` option—which normally disables capture so ``stdout`` and ``stderr`` appear in the terminal in real time—does not work for worker ``stdout`` because `execnet <https://github.com/pytest-dev/execnet>`__, the underlying library used for communication between master and workers, uses ``stdin`` and ``stdout`` pipes for its protocol (and remote workers do not transfer uncaptured streams). On local workers (for example, ``-n auto``), ``sys.stderr`` is still printed in real time when ``-s``/``--capture=no`` is used.

Currently, there are no plans to support live ``stdout`` forwarding in ``pytest-xdist``.

Workarounds
~~~~~~~~~~~

If you need real-time output while debugging, run the tests without distribution (``pytest -s``), or write diagnostic output to ``sys.stderr`` (or a log file) when running local workers with ``-s``.

Debugging
~~~~~~~~~

This also means that debugging using PDB (or any other debugger that wants to use standard I/O) will not work. The ``--pdb`` option is disabled when distributing tests with ``pytest-xdist`` for this reason.

It is generally likely best to use ``pytest-xdist`` to find failing tests and then debug them without distribution; however, if you need to debug from within a worker process (for example, to address failures that only happen when running tests concurrently), remote debuggers (for example, `python-remote-pdb <https://github.com/ionelmc/python-remote-pdb>`__ or `python-web-pdb <https://github.com/romanvm/python-web-pdb>`__) have been reported to work for this purpose.

Terminal size
-------------

Because ``pytest-xdist`` replaces the workers' standard streams with I/O pipes for its protocol, code that queries the terminal size (for example, ``shutil.get_terminal_size()`` or argparse help formatting) sees the default size instead of the actual terminal width. This can cause output to be formatted differently when using ``-n`` than when running plain ``pytest``.

Workaround
~~~~~~~~~~

In tests that assert on such output, impose the expected width by monkeypatching ``shutil.get_terminal_size`` or by setting the ``COLUMNS`` environment variable for the subprocess that produces the output.
