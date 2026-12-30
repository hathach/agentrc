"""Stop signals held while a child is started."""
import contextlib
import signal
import threading

STOPS = tuple(getattr(signal, n) for n in ('SIGINT', 'SIGTERM', 'SIGHUP') if hasattr(signal, n))


@contextlib.contextmanager
def held_stops():
    """Stop signals, Ctrl-C included, held while a child is started or a cleanup runs and delivered once that is done:
    one raised inside Popen would lose the child it had just forked, one raised inside a cleanup would leave what it
    had not stopped yet running. A block that fails keeps its own error. Off the main thread no handler runs, so there
    is nothing to hold; a handler Python did not install stays."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    held = []
    previous = {sig: old for sig in STOPS if (old := signal.getsignal(sig)) is not None}
    try:
        for sig in previous:
            signal.signal(sig, lambda signum, _frame: held.append(signum))
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if held:
        signal.raise_signal(held[0])
