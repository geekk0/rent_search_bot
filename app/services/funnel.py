"""The one-line account of where a search's candidates went ("found 81, new 9; dropped: ...").

build_funnel() makes the data that is stored with the run; render_funnel() writes it in the language
of whoever reads it."""

from app.i18n import Message, render, t

# Order = how a listing travels through run_search (cheap filters first, commute last).
_ORDER = ("too_old", "year_lease", "long_term_lease", "already_known", "duplicate", "no_coordinates", "too_far")
_REASON_KEYS = {
    "too_old": "msg.funnel.reason.too_old",
    "year_lease": "msg.funnel.reason.year_lease",
    "long_term_lease": "msg.funnel.reason.long_term_lease",
    "already_known": "msg.funnel.reason.already_known",
    "duplicate": "msg.funnel.reason.duplicate",
    "no_coordinates": "msg.funnel.reason.no_coordinates",
    "too_far": "msg.funnel.reason.too_far",
}


def build_funnel(scraped: int, kept: int, dropped: dict[str, int], truncations=(), rounds: int = 1) -> dict:
    return {
        "scraped": scraped,
        "kept": kept,
        "dropped": {key: dropped[key] for key in _ORDER if dropped.get(key)},
        "cuts": [{"source": cut.source, "scan": cut.scan, "detail": cut.detail.to_dict()} for cut in truncations],
        "rounds": rounds,
    }


def _describe_cut(cut: dict, lang: str | None) -> str:
    scan = f" ({cut['scan']})" if cut["scan"] else ""
    return f"{cut['source']}{scan}: {render(Message.from_dict(cut['detail']), lang)}"


def render_funnel(funnel: dict, lang: str | None = None) -> str:
    """One human-readable line for the bot and the web UI - where the scraped candidates went, so
    "5 new listings" isn't a mystery when the sources actually returned 61 - plus what a limit cut
    short and how many rounds it took."""
    if not funnel["scraped"]:
        return t("msg.funnel.none", lang)
    line = t("msg.funnel.line", lang, scraped=funnel["scraped"], kept=funnel["kept"])
    if funnel["dropped"]:
        reasons = ", ".join(f"{t(_REASON_KEYS[key], lang)} — {count}" for key, count in funnel["dropped"].items())
        line += t("msg.funnel.dropped", lang, reasons=reasons)
    if funnel["cuts"]:
        cuts = "; ".join(_describe_cut(cut, lang) for cut in funnel["cuts"])
        line += t("msg.funnel.cut", lang, cuts=cuts)
    if funnel["rounds"] > 1:
        line += t("msg.funnel.rounds", lang, rounds=funnel["rounds"])
    return line
