"""Progreso del bucle en la consola."""

import time


def fmt_eta(seconds: float) -> str:
    s = int(seconds)
    return "%dh%02dm" % (s // 3600, (s % 3600) // 60)


class Progress:
    """Progreso en vivo: línea \\r + checkpoint cada N métodos."""

    def __init__(self, total: int, labeled_total: int, checkpoint_every: int = 25,
                 quiet: bool = False):
        self.total = total
        self.labeled_total = labeled_total
        self.checkpoint_every = checkpoint_every
        self.quiet = quiet
        self.processed = 0
        self.labeled_done = 0
        self.resume_skipped = 0
        self.counts = {}
        self.t0 = time.time()
        self._last = 0.0

    def update(self, status: str, labeled: bool = False, resumed: bool = False):
        self.processed += 1
        if resumed:
            # los reanudados se cuentan una sola vez (via resume_skipped)
            self.resume_skipped += 1
        else:
            self.counts[status] = self.counts.get(status, 0) + 1
            if labeled:
                self.labeled_done += 1
        self._render_live()
        if self.processed % self.checkpoint_every == 0:
            self._render_checkpoint()

    def _counts_str(self) -> str:
        parts = ["%s=%d" % (k, v) for k, v in sorted(self.counts.items())]
        if self.resume_skipped:
            parts.append("reanudados=%d" % self.resume_skipped)
        return " ".join(parts)

    def _rate(self):
        elapsed = time.time() - self.t0
        return self.processed / elapsed if elapsed > 0 else 0.0, elapsed

    def _eta(self):
        """ETA por el ritmo de métodos etiquetados (los rápidos van a ~60/s)."""
        elapsed = time.time() - self.t0
        if self.labeled_done <= 0 or elapsed <= 0:
            return "?"
        labeled_rate = self.labeled_done / elapsed
        remaining_labeled = max(0, self.labeled_total - self.labeled_done)
        remaining_total = max(0, self.total - self.processed)
        remaining_fast = max(0, remaining_total - remaining_labeled)
        eta_labeled = remaining_labeled / labeled_rate if labeled_rate > 0 else 0.0
        eta_fast = remaining_fast / 60.0 if remaining_fast > 0 else 0.0
        return fmt_eta(eta_labeled + eta_fast)

    def _render_live(self):
        if self.quiet:
            return
        now = time.time()
        if now - self._last < 2:
            return
        self._last = now
        rate, elapsed = self._rate()
        print("\r[%s] %d/%d métodos (%d con técnica) | ETA %s | %s     " % (
            fmt_eta(elapsed), self.processed, self.total, self.labeled_done,
            self._eta(), self._counts_str()), end="", flush=True)

    def _render_checkpoint(self):
        _, elapsed = self._rate()
        print("\n[CHECKPOINT] %d/%d métodos (%d con técnica) | transcurrido %s | ETA %s | %s"
              % (self.processed, self.total, self.labeled_done, fmt_eta(elapsed),
                 self._eta(), self._counts_str()), flush=True)

    def finish(self):
        print("\n--- Fin del bucle ---")
        print(self._counts_str(), flush=True)
