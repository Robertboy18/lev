"""Single-controller in-flight validation of exact, closed work descriptions."""
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from threading import Event, Lock


@dataclass
class Entry:
    future: Future
    stop: Event
    subscribers: set[str]


class Demand:
    """A running function receives a cancellation Event. Results live for this batch only."""

    def __init__(self, lanes):
        self.pool = ThreadPoolExecutor(max_workers=lanes)
        self.lock = Lock()
        self.entries = {}
        self.candidates = {}
        self.executions = 0

    def request(self, candidate, key, work):
        with self.lock:
            if candidate in self.candidates:
                raise ValueError("duplicate candidate id")
            entry = self.entries.get(key)
            if entry is None:
                stop = Event()
                entry = Entry(self.pool.submit(work, stop), stop, set())
                self.entries[key] = entry
                self.executions += 1
            entry.subscribers.add(candidate)
            self.candidates[candidate] = (key, entry)
            return entry.future

    def cancel(self, candidate):
        with self.lock:
            key, entry = self.candidates.pop(candidate)
            entry.subscribers.remove(candidate)
            if not entry.subscribers:
                # A subsequent request gets a fresh epoch. Finishing an obsolete
                # future can only affect its own private workspace.
                del self.entries[key]
                entry.stop.set()
                entry.future.cancel()

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=False)
