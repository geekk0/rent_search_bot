from dataclasses import dataclass


@dataclass
class ScoreWeights:
    # price_max is already a hard filter (SearchConfig.price_max), so among
    # listings that already cleared it, location matters more for ranking
    # than shaving further off the price.
    price: float = 0.3
    commute: float = 0.5
    freshness: float = 0.2


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def score_listing(
    price: float,
    price_market_median: float,
    commute_pairs: list[tuple[int | None, int | None]],
    days_since_first_seen: int,
    weights: ScoreWeights = ScoreWeights(),
) -> float:
    """Higher score = better match. Each component is normalized to 0..1 before weighting.

    price is the listing's total rent, not price per m2 - ranking by price-per-area only makes sense if area
    is something you actually care about trading off; ranking by the actual
    number you'll pay each month is the more universally-useful default, and
    matches what price_max already hard-filters on.

    commute_pairs is one (minutes, max_minutes) tuple per configured commute
    checkpoint - the hard filter in pipeline.py already enforces "must satisfy
    all" before a listing gets here, so this averages per-point quality rather
    than re-enforcing that same all-or-nothing constraint in the score. Empty
    list (no commute points configured) and a single-pair list both match the
    old single-checkpoint formula exactly.
    """
    price_component = _clamp(price_market_median / price) if price > 0 else 0.0

    if not commute_pairs:
        commute_component = 0.5
    else:
        pair_components = [
            0.5 if minutes is None or not max_minutes else _clamp(1 - minutes / max_minutes)
            for minutes, max_minutes in commute_pairs
        ]
        commute_component = sum(pair_components) / len(pair_components)

    freshness_component = _clamp(1 - days_since_first_seen / 14)

    return (
        weights.price * price_component
        + weights.commute * commute_component
        + weights.freshness * freshness_component
    )
