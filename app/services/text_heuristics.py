import re

# Shared by every source that has to guess renovation quality from free text
# instead of a clean structured field (ss.ge is the one exception - it has an
# actual `state` field, see ss_ge.py's RENOVATION_STATE_NEW).
#
# Deliberately broad: a live check across real Cian descriptions showed routine
# phrasings like "евроремонт", "качественный ремонт", "свежий ремонт", "капитальный
# ремонт" that a narrower pattern (just "новый ремонт" / "ремонт
# новый" / "дизайнерский ремонт") never caught, silently undercounting
# genuinely renovated listings on every source using it: telegram_channel.py,
# batumi_telegram.py, best_batumi_apts.py, and cian.py. Consolidated here so
# fixing it once fixes all of them, instead of 4 near-duplicate regexes
# quietly drifting apart.
#
# "косметический" (cosmetic-only touch-up) is deliberately NOT included -
# it's the standard term for the WEAK tier in Russian rental listings (see
# Cian's own "Ремонт" filter: Без ремонта / Косметический / Евроремонт /
# Дизайнерский), not what a "new renovation" filter is meant to surface.
RENOVATION_HINT_RE = re.compile(
    r"нов\w*\s+(?:\S+\s+)?ремонт"
    r"|ремонт\w*\s+нов"
    r"|дизайнерск\w*\s*ремонт"
    r"|евро\s*ремонт"
    r"|качественн\w*\s*(?:евро\s*)?ремонт"
    r"|свеж\w*\s*(?:евро\s*)?ремонт"
    r"|капитальн\w*\s*ремонт",
    re.IGNORECASE,
)


def mentions_new_renovation(text: str | None) -> bool:
    return bool(text and RENOVATION_HINT_RE.search(text))


# Cross-source heuristic: no source tags rental term as
# a clean, reliable field the way ss.ge tags renovation state - @tbilisi_rent_ge
# comes closest ("Срок аренды: 12 месяцев+"/"6 месяцев+"), @rentflat_batumi1
# only ever says it in free text ("сдаётся на 12 месяцев" / "сдаётся на год"),
# and ss.ge's own description occasionally mentions it too. Reads
# RawListing.full_text directly.
#
# Lives here, not in pipeline.py, so scrapers can ALSO apply it themselves
# while still scanning, not just pipeline.py after the fact. The bug this avoids: a scraper's own
# max_results cap counts candidates BEFORE this filter ran, so if the first
# max_results matches (price/rooms/amenities) all happened to be long-term-only
# (very common - most Cian listings are), the scraper stopped scanning before
# ever reaching a genuinely short-term one further down the results, and
# pipeline.py's post-filter had nothing left to keep. Caught live 2026-09-18:
# the one real non-long-term match for a real search sat at position 45 in the
# scan order, while max_results was 10 - pipeline.py's filter alone could
# never have found it. Scrapers that support exclude_year_lease should check
# this BEFORE counting a candidate toward max_results, not after.
#
# Two independent thresholds, not one widened check (a real post said "Срок
# аренды: 9 месяцев+", which a >=12 check lets through): "искл. аренду на год" (>=12 months,
# or "год"/"долгосрочн" wording) stays a separate, milder filter from "искл.
# длительную аренду" (>6 months) - someone fine with a 9-month lease but not
# a 12-month one needs the first without the second, so this is two toggles
# in the bot/frontend, not one filter with a moved goalpost.
_LEASE_WORD_RE = re.compile(r"на\s+год\b|долгосрочн", re.IGNORECASE)
_LEASE_MONTHS_RE = re.compile(r"(\d{1,2})\s*месяц", re.IGNORECASE)


def is_year_lease(full_text: str | None) -> bool:
    """True if the stated term is a full year or more (>=12 months, or "год"/"долгосрочн" wording)."""
    if not full_text:
        return False
    if _LEASE_WORD_RE.search(full_text):
        return True
    match = _LEASE_MONTHS_RE.search(full_text)
    return bool(match) and int(match.group(1)) >= 12


def is_long_term_lease(full_text: str | None) -> bool:
    """True if the stated term is 6 months or more (or "год"/"долгосрочн" wording) - a
    stricter cut than is_year_lease, for someone who wants genuinely short-term only.

    >=6, not >6: "Срок аренды: 6 месяцев+" is an
    open-ended minimum-6-months offer, not a fixed 6-month term, so it must count
    as long-term same as anything above it - a real live post with exactly that
    text slipped through the old strict ">6" check untouched.
    """
    if not full_text:
        return False
    if _LEASE_WORD_RE.search(full_text):
        return True
    match = _LEASE_MONTHS_RE.search(full_text)
    return bool(match) and int(match.group(1)) >= 6

