"""Delete a run's temporary files when the process is told to stop.

SIGTERM ends a process at once, without running ``finally`` blocks. Raising an exception from a signal handler is
not enough to run them: the signal can arrive inside a finalizer, a serializer or a library callback that swallows
or rewraps the exception, and the run then goes on. So the handler removes the files itself and ends the process.
SIGKILL and a power loss still leave them.

# #CRITICAL: Security: a run holds downloaded originals, tax returns among them, in the temp directory
# #VERIFY: tests/unit/test_stop_signals.py and
# tests/unit/test_chunk_from_llc_manager.py::test_a_stopped_run_leaves_no_downloaded_file
"""

import os
import shutil
import signal
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from types import FrameType

# Signals that end a process at once by default. Windows has no SIGHUP
_STOP_SIGNALS = tuple(number for name in ("SIGTERM", "SIGHUP") if (number := getattr(signal, name, None)) is not None)

_doomed: set[Path] = set()  # files and directories to delete if the process is stopped now
_leave = os._exit  # tests replace it, to see what has been deleted by the time the process would end


@contextmanager
def removed_if_stopped(path: Path) -> Iterator[None]:
    """Delete ``path``, a file or a directory, if a stop signal ends the process inside this block.

    Enter it before the block that fills ``path``, and leave it after the block that deletes it.
    """
    _doomed.add(path)
    try:
        yield
    finally:
        _doomed.discard(path)


@contextmanager
def ending_on_stop_signals() -> Iterator[None]:
    """While inside, answer a stop signal by deleting the registered files and ending the process."""
    replaced: list[int] = []
    owner = os.getpid()

    def stop(signum: int, _frame: FrameType | None) -> None:
        for number in replaced:
            signal.signal(number, signal.SIG_IGN)  # a second one must not interrupt the deleting
        try:
            # a forked child inherits this handler, and the files are its parent's
            for path in list(_doomed) if os.getpid() == owner else []:
                _delete(path)
            for stream in (sys.stdout, sys.stderr):
                with suppress(Exception):  # the signal may have interrupted a write to it
                    stream.flush()
        finally:
            _leave(128 + signum)

    if threading.current_thread() is threading.main_thread():  # only it may set handlers
        for number in _STOP_SIGNALS:
            # nohup ignores SIGHUP, and a program that calls this may handle either one itself
            if signal.getsignal(number) == signal.SIG_DFL:
                signal.signal(number, stop)
                replaced.append(number)
    try:
        yield
    finally:
        for number in replaced:
            signal.signal(number, signal.SIG_DFL)


def _delete(path: Path) -> None:
    with suppress(Exception):  # one that cannot be deleted must not save the others
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
