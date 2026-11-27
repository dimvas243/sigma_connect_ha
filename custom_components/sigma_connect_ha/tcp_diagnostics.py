"""Session-scoped native TCP diagnostics; no credentials or raw payloads."""
from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class TcpDiagnostics:
    partitions: tuple[int, ...] = ()
    fresh: set[int] = field(default_factory=set)
    failures: int = 0
    recoveries: int = 0
    samples: int = 0
    latency_ms: float | None = None
    last_success: datetime | None = None
    error: str | None = None
    retry_in: float | None = None
    _recovering: bool = False

    @property
    def connected(self):
        return bool(self.partitions) and set(self.partitions) <= self.fresh

    def success(self, partition, elapsed_ms):
        self.fresh.add(partition)
        self.samples += 1
        self.latency_ms = round(elapsed_ms, 1)
        self.last_success = datetime.now(timezone.utc)
        if self.connected:
            if self._recovering:
                self.recoveries += 1
            self._recovering = False
            self.error = None
            self.retry_in = None

    def failure(self, error, retry_in=None, *, count=True):
        self.fresh.clear()
        self.latency_ms = None
        if count:
            self.failures += 1
            self._recovering = True
        self.error = error
        self.retry_in = retry_in

    def snapshot(self):
        return {
            "connected": self.connected,
            "latency_ms": self.latency_ms,
            "last_success": self.last_success,
            "failures": self.failures,
            "recoveries": self.recoveries,
            "samples": self.samples,
            "error": self.error,
            "retry_in": self.retry_in,
        }
