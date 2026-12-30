import time
from collections.abc import Callable, Mapping, Set
from contextvars import ContextVar
from dataclasses import dataclass, field

from app.i18n import Message

# Run-scoped state shared between the pipeline and the scrapers, without widening every
# scraper's signature: the runner/pipeline installs one ScanContext per search (see start()),
# and the module functions below are harmless no-ops everywhere else (tests, ad-hoc scripts).
#
# It carries four things:
#   - the progress reporter (what the search is doing right now)
#   - which listings are already stored, so scrapers can skip them cheaply
#   - which listings this run has already evaluated, so a later round does not redo them
#   - what cut a scan short (truncations), so the funnel can say "the limit stopped this"
#   - the search's time budget (deadline), so a scan stops between pages instead of running on


@dataclass(frozen=True)
class Truncation:
    source: str
    scan: str  # part of the source ("rooms=1", ...); "" for a source scanned as a whole
    detail: Message  # why it stopped, e.g. "collected 20 new (limit 20)" - rendered when shown
    deeper: bool  # True when another round could go further (the cut was the new-listings budget)


@dataclass
class ServiceProblem:
    """An outside service (geocoder, routing) that could not answer during this run - as opposed to
    answering "no result". `count` is how many lookups were affected, `reason` the first failure."""

    reason: str
    count: int = 0
    keys: set[str] = field(default_factory=set)  # what was already counted, for lookups repeated in one run


@dataclass(frozen=True)
class CommuteLimit:
    """A commute point as the pre-filter sees it: beyond `radius_km` in a straight line the
    point cannot be reached within the search's time limit, whatever the route."""

    address: str
    lat: float
    lon: float
    radius_km: float


@dataclass
class ScanContext:
    reporter: Callable[[Message], None] | None = None
    stored: Mapping[str, Set[str]] = field(default_factory=dict)
    seen: dict[str, set[str]] = field(default_factory=dict)
    truncations: list[Truncation] = field(default_factory=list)
    deadline: float | None = None  # time.monotonic() value after which scans must stop
    commute_limits: list[CommuteLimit] = field(default_factory=list)
    prefiltered: int = 0  # candidates a scraper dropped as out of commute range before their detail request
    geocodes: dict[str, dict | None] = field(default_factory=dict)  # per-run memo in front of the DB cache
    service_problems: dict[str, ServiceProblem] = field(default_factory=dict)  # "yandex" / "ors" -> what went wrong


_current: ContextVar[ScanContext | None] = ContextVar("scan_context", default=None)


def start(reporter: Callable[[Message], None] | None = None) -> ScanContext:
    context = ScanContext(reporter=reporter)
    _current.set(context)
    return context


def current() -> ScanContext | None:
    return _current.get()


def reset() -> None:
    _current.set(None)


def report(key: str, **params) -> None:
    """Say what the search is doing now: a message key from the catalogs (msg.stage.*) and its
    parameters. The reader's language is applied when somebody looks, not here."""
    context = _current.get()
    if context is not None and context.reporter is not None:
        context.reporter(Message(key, params))


def is_known(source: str, source_id: str) -> bool:
    """Already stored for this user/region from an earlier search: a scraper should skip the
    expensive part for it (ss.ge's detail-page request) and not count it toward max_results."""
    context = _current.get()
    return context is not None and source_id in context.stored.get(source, ())


def seen_ids(source: str) -> set[str]:
    """Listing ids this run has already evaluated for `source` (kept, rejected or known). The
    same set lives for the whole run, so a second round skips everything round one handled; with
    no context it is a throwaway set, which still de-duplicates within one scan."""
    context = _current.get()
    if context is None:
        return set()
    return context.seen.setdefault(source, set())


def deadline_passed() -> bool:
    context = _current.get()
    return context is not None and context.deadline is not None and time.monotonic() >= context.deadline


def seconds_left() -> float | None:
    context = _current.get()
    if context is None or context.deadline is None:
        return None
    return context.deadline - time.monotonic()


def note_service_problem(service: str, reason: str, count: int = 1, key: str | None = None) -> None:
    """Record that `service` could not be asked/answered for `count` lookups. A service failure
    degrades results silently (an unknown distance excludes nothing; an unknown address has no
    coordinates), so the pipeline turns these into a visible warning at the end of the run."""
    context = _current.get()
    if context is None:
        return
    problem = context.service_problems.setdefault(service, ServiceProblem(reason))
    if key is not None:
        # The same address is asked about by the pre-filter and again by the pipeline: count it once.
        if key in problem.keys:
            return
        problem.keys.add(key)
    problem.count += count


def note_truncation(source: str, scan: str, detail: Message, deeper: bool) -> None:
    context = _current.get()
    if context is not None:
        context.truncations.append(Truncation(source, scan, detail, deeper))


def note_message_scan(source: str, *, scanned: int, limit: int, reached_age_cutoff: bool, found: int, max_results: int) -> None:
    """Truncation notes for the Telegram-channel scrapers, which all scan newest-first until an
    age cutoff, a message-count limit or the results cap. None of these can be deepened by
    scanning again (the same newest messages would come back), hence deeper=False."""
    if found >= max_results:
        note_truncation(source, "", Message("msg.cut.messages_found", {"found": found, "limit": max_results}), deeper=False)
    elif scanned >= limit and not reached_age_cutoff:
        note_truncation(source, "", Message("msg.cut.messages_scanned", {"scanned": scanned}), deeper=False)
