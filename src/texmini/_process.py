"""Process-tree termination and signal handling shared by native and container builds.

On POSIX, latexmk runs in its own session (``start_new_session``), so the whole
tree it spawns (pdflatex, biber, makeindex, ...) forms one process group that
texMini can stop as a unit. Without it, stopping only latexmk left pdflatex
running and holding latexmk's output pipe, which blocked texMini on Ctrl-C.

``termination_signals`` turns SIGTERM and SIGHUP into a ``Terminated``
exception in the main thread, so they take the same clean-up path as Ctrl-C
(``KeyboardInterrupt``): child processes are stopped and temporary
directories removed before texMini exits with 128 + the signal number.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
from typing import Iterator

GROUP_TERM_GRACE_SECONDS = 3.0
# Exit statuses for a termination by signal, following the shell convention.
EXIT_INTERRUPTED = 130  # SIGINT / Ctrl-C


class Terminated(BaseException):
    """texMini received SIGTERM or SIGHUP (POSIX). Exits with 128 + signum."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum

    @property
    def exit_code(self) -> int:
        return 128 + self.signum


def forwarded_signals() -> tuple[int, ...]:
    """The signals texMini handles as termination requests (none on Windows)."""
    if os.name != "posix":
        return ()
    return (signal.SIGTERM, signal.SIGHUP)


def group_popen_kwargs() -> dict[str, object]:
    """Popen options that make the child lead its own process group (POSIX only)."""
    return {"start_new_session": True} if os.name == "posix" else {}


def stop_process_tree(
    process, grace: float = GROUP_TERM_GRACE_SECONDS, *, group: bool = True
) -> None:
    """Stop ``process`` and, on POSIX with ``group``, everything in its process group.

    SIGTERM to the group, wait up to ``grace`` seconds for the leader, then
    SIGKILL the group (whatever is left of it) and reap the leader.
    """
    if os.name == "posix" and group:
        pgid = getattr(process, "pid", None)
        if isinstance(pgid, int) and pgid > 0:
            _killpg(pgid, signal.SIGTERM)
            try:
                process.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                pass
            _killpg(pgid, signal.SIGKILL)
            with contextlib.suppress(OSError):
                process.wait()
            return
    with contextlib.suppress(OSError):
        process.kill()
    with contextlib.suppress(OSError):
        process.wait()


def kill_process_tree(process, *, group: bool = True) -> None:
    """SIGKILL ``process`` (and its process group on POSIX) without waiting."""
    pgid = getattr(process, "pid", None)
    if os.name == "posix" and group and isinstance(pgid, int) and pgid > 0:
        _killpg(pgid, signal.SIGKILL)
        return
    with contextlib.suppress(OSError):
        process.kill()


def _killpg(pgid: int, signum: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signum)


def _raise_terminated(signum, _frame) -> None:
    raise Terminated(signum)


@contextlib.contextmanager
def deferred_signals(signums: tuple[int, ...] | None = None) -> Iterator[None]:
    """Hold back SIGINT, SIGTERM and SIGHUP while a child is started (POSIX, main thread).

    A signal that arrives between ``Popen`` forking the child and the caller's
    clean-up path being in place (``try``/``except``, a forwarding handler)
    would otherwise raise ``KeyboardInterrupt`` or ``Terminated`` there and
    orphan the child. Inside this block such signals are only recorded; on
    exit the previous handlers are restored and each recorded signal is
    raised again, so it takes effect exactly as before, just after the child
    is known. Blocking the signals with ``pthread_sigmask`` instead would be
    inherited by the child (the mask survives exec). Signals that are ignored
    (for example SIGINT in a shell background job) stay ignored.
    """
    if os.name != "posix" or threading.current_thread() is not threading.main_thread():
        yield
        return
    if signums is None:
        signums = (signal.SIGINT, *forwarded_signals())
    received: list[int] = []
    previous: dict[int, object] = {}

    def record(signum, _frame) -> None:
        received.append(signum)

    try:
        for signum in signums:
            current = signal.getsignal(signum)
            if current is None or current == signal.SIG_IGN:
                continue
            previous[signum] = current
            signal.signal(signum, record)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        for signum in dict.fromkeys(received):
            signal.raise_signal(signum)


@contextlib.contextmanager
def termination_signals() -> Iterator[None]:
    """Raise ``Terminated`` for SIGTERM/SIGHUP in the main thread; restore afterwards.

    A no-op off the main thread and on Windows (where Python cannot install
    these handlers and today's behaviour is kept).
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous: dict[int, object] = {}
    try:
        for signum in forwarded_signals():
            current = signal.getsignal(signum)
            if current == signal.SIG_IGN:
                # Respect an inherited "ignore" (for example nohup for SIGHUP).
                continue
            previous[signum] = current
            signal.signal(signum, _raise_terminated)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


__all__ = [
    "EXIT_INTERRUPTED",
    "GROUP_TERM_GRACE_SECONDS",
    "Terminated",
    "deferred_signals",
    "forwarded_signals",
    "group_popen_kwargs",
    "kill_process_tree",
    "stop_process_tree",
    "termination_signals",
]
