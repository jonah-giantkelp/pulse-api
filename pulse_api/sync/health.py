"""Per-source health for a sync run.

Every source call in a run is recorded as success (with an event count) or
error. At the end of the run `summary_lines()` prints a table and
`unhealthy()` names sources that look dead, which triggers an admin email.

A source is flagged when it was attempted enough times to matter and either
  * most attempts errored, or
  * every attempt "succeeded" with zero events — across hundreds of artists
    that's not plausible for a working source (Bandsintown sat in this state
    for six months behind a Cloudflare block before anyone noticed).
"""

from dataclasses import dataclass, field

MIN_ATTEMPTS = 10
ERROR_RATE_THRESHOLD = 0.5


@dataclass
class SourceStats:
    attempts: int = 0
    errors: int = 0
    events: int = 0
    last_error: str | None = None
    error_messages: set[str] = field(default_factory=set)

    @property
    def error_rate(self) -> float:
        return self.errors / self.attempts if self.attempts else 0.0


@dataclass
class SourceHealth:
    sources: dict[str, SourceStats] = field(default_factory=dict)

    def record_success(self, source: str, events_found: int) -> None:
        s = self.sources.setdefault(source, SourceStats())
        s.attempts += 1
        s.events += events_found

    def record_error(self, source: str, error: str) -> None:
        s = self.sources.setdefault(source, SourceStats())
        s.attempts += 1
        s.errors += 1
        s.last_error = error.split("\n")[0][:160]
        if len(s.error_messages) < 50:
            s.error_messages.add(error.split("\n")[0][:300])

    def error_messages(self) -> dict[str, set[str]]:
        """Distinct raw error messages per source (capped), for explanation."""
        return {n: set(s.error_messages) for n, s in self.sources.items() if s.error_messages}

    def unhealthy(self) -> dict[str, str]:
        """Return {source: reason} for sources that look broken."""
        out: dict[str, str] = {}
        for name, s in self.sources.items():
            if s.attempts < MIN_ATTEMPTS:
                continue
            if s.error_rate >= ERROR_RATE_THRESHOLD:
                out[name] = (
                    f"{s.errors}/{s.attempts} calls errored"
                    + (f" — last: {s.last_error}" if s.last_error else "")
                )
            elif s.events == 0:
                out[name] = f"0 events across {s.attempts} artists"
        return out

    def summary_lines(self) -> list[str]:
        lines = ["📡 Source health:"]
        bad = self.unhealthy()
        for name in sorted(self.sources):
            s = self.sources[name]
            flag = "❌" if name in bad else "✅"
            lines.append(
                f"   {flag} {name:<17} attempts={s.attempts:<4} "
                f"errors={s.errors:<4} events={s.events}"
            )
            if name in bad:
                lines.append(f"      ↳ {bad[name]}")
        return lines

    def failing(self, threshold: float = 0.7) -> dict[str, "SourceStats"]:
        """Sources with ≥ MIN_ATTEMPTS attempts and an error rate at or above *threshold*."""
        return {n: s for n, s in self.sources.items()
                if s.attempts >= MIN_ATTEMPTS and s.error_rate >= threshold}

    def alert_text(self) -> str:
        bad = self.unhealthy()
        parts = ["The nightly Pulse sync finished but these sources look broken:", ""]
        for name, reason in bad.items():
            parts.append(f"  • {name}: {reason}")
        parts += ["", "Full table:", *[ln.replace("   ", "  ", 1) for ln in self.summary_lines()[1:]]]
        parts += ["", "Check sync_log in Supabase for per-artist detail."]
        return "\n".join(parts)
