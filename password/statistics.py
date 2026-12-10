"""Request-local accounting for supplied passwords and actual password trials."""

from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Iterable

from password.models import PasswordCandidate, PasswordSource


def unique_candidates(candidates: Iterable[PasswordCandidate]) -> list[PasswordCandidate]:
    """Keep the first nonempty entry for each exact password string."""
    by_password = {}
    for candidate in candidates:
        if candidate.password:
            by_password.setdefault(candidate.password, candidate)
    return list(by_password.values())


@dataclass
class PasswordStats:
    # Keep credential values private to this request. Only counts leave it.
    _sources: dict[str, str] = field(default_factory=dict, repr=False)
    _attempts: Counter[str] = field(default_factory=Counter)

    def add(self, candidates: Iterable[PasswordCandidate]) -> None:
        for candidate in candidates:
            if candidate.password:
                source = ("empty_folder" if candidate.source is PasswordSource.FOLDER_NAME
                          else candidate.source.value.lower())
                self._sources.setdefault(candidate.password, source)

    def attempt(self, candidate: PasswordCandidate) -> None:
        self.add((candidate,))
        self._attempts[self._sources[candidate.password]] += 1

    def known_passwords(self) -> set[str]:
        return set(self._sources)

    def counts(self) -> dict:
        candidates = Counter(self._sources.values())
        return {
            "candidate_count": len(self._sources),
            "attempted_count": sum(self._attempts.values()),
            "by_source": {
                source: {"candidate_count": count, "attempted_count": self._attempts[source]}
                for source, count in sorted(candidates.items())
            },
        }


active_password_stats: ContextVar[PasswordStats | None] = ContextVar("gam_password_stats", default=None)


def register_candidates(candidates: Iterable[PasswordCandidate]) -> None:
    stats = active_password_stats.get()
    if stats is not None:
        stats.add(candidates)


def record_attempt(candidate: PasswordCandidate) -> None:
    stats = active_password_stats.get()
    if stats is not None and candidate.password:
        stats.attempt(candidate)


def trial_passwords(candidates: Iterable[PasswordCandidate]):
    """Count only passwords consumed by the caller."""
    for candidate in candidates:
        record_attempt(candidate)
        yield candidate.password
