"""A stop signal deletes a run's temporary files wherever in the program it arrives."""

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

# a child's output must be buffered, as it is when piped, for the blocked reader to be a real one
_BUFFERED = {**os.environ, "PYTHONUNBUFFERED": ""}

# The signal arrives in a finalizer, where an exception raised by a handler is printed and dropped
_STOPPED_IN_A_FINALIZER = """
import signal, sys
from pathlib import Path
from data_ingestor.utils.stop_signals import ending_on_stop_signals, removed_if_stopped

number = int(sys.argv[1])
signal.signal(number, signal.SIG_DFL)

class Stopping:
    def __del__(self):
        signal.raise_signal(number)

with ending_on_stop_signals(), removed_if_stopped(Path(sys.argv[2])), removed_if_stopped(Path(sys.argv[3])):
    print("working", flush=True)
    Stopping()
    print("went on")
"""


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP], ids=["sigterm", "sighup"])
def test_the_files_are_deleted_and_the_process_ends(number: signal.Signals, tmp_path: Path) -> None:
    directory = tmp_path / "chunk-scratch"
    directory.mkdir()
    (directory / "original.pdf").write_bytes(b"made-up")
    partial = tmp_path / "set.tmp"
    partial.write_bytes(b"made-up")

    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _STOPPED_IN_A_FINALIZER, str(int(number)), str(directory), str(partial)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env=_BUFFERED,
    )

    assert done.returncode == 128 + number, done.stderr
    assert done.stdout.split() == ["working"]  # it did not go on
    assert not directory.exists()
    assert not partial.exists()


# A library that forks workers and stops them sends them SIGTERM
_STOPPED_IN_A_FORKED_CHILD = """
import os, signal, sys
from pathlib import Path
from data_ingestor.utils.stop_signals import ending_on_stop_signals, removed_if_stopped

signal.signal(signal.SIGTERM, signal.SIG_DFL)
with ending_on_stop_signals(), removed_if_stopped(Path(sys.argv[1])):
    child = os.fork()
    if child == 0:
        signal.raise_signal(signal.SIGTERM)
        os._exit(0)
    _, status = os.waitpid(child, 0)
    print(os.waitstatus_to_exitcode(status), Path(sys.argv[1]).exists())
"""


def test_a_stopped_child_process_leaves_its_parents_files(tmp_path: Path) -> None:
    held = tmp_path / "original.pdf"
    held.write_bytes(b"made-up")

    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _STOPPED_IN_A_FORKED_CHILD, str(held)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env=_BUFFERED,
    )

    assert done.stdout.split() == [str(128 + signal.SIGTERM), "True"], done.stderr


# Output is waiting in the buffer and the pipe is full, because whatever reads it has stalled
_STOPPED_WITH_A_STALLED_READER = """
import os, signal, sys
from data_ingestor.utils.stop_signals import ending_on_stop_signals

signal.signal(signal.SIGTERM, signal.SIG_DFL)
with ending_on_stop_signals():
    os.set_blocking(1, False)
    while True:
        try:
            os.write(1, b"x" * 4096)
        except BlockingIOError:
            break
    os.set_blocking(1, True)
    sys.stdout.write("still in the buffer")
    signal.raise_signal(signal.SIGTERM)
"""


def test_a_stalled_reader_does_not_keep_a_stopped_process_alive() -> None:
    with subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", _STOPPED_WITH_A_STALLED_READER],
        stdout=subprocess.PIPE,
        env=_BUFFERED,
    ) as child:
        try:
            assert child.wait(timeout=60) == 128 + signal.SIGTERM  # nothing has read the pipe
        finally:
            child.kill()
