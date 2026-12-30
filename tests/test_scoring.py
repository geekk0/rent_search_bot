from app.services.scoring import score_listing

# Mirrors ScoreWeights' current defaults (price=0.3, commute=0.5, freshness=0.2,
# lowered price/raised commute 2026-09-21 - see scoring.py) - tests build their
# expected values from these constants instead of hardcoding weight literals
# so a future weight tweak only needs changing here, not every assertion.
_PRICE_W, _COMMUTE_W, _FRESH_W = 0.3, 0.5, 0.2


class TestPriceComponent:
    def test_at_market_median_is_full_marks(self):
        score = score_listing(price=10, price_market_median=10, commute_pairs=[], days_since_first_seen=0)
        # price component 1.0 + commute 0.5 (neutral, no commute set) + freshness 1.0
        assert round(score, 4) == round(_PRICE_W * 1.0 + _COMMUTE_W * 0.5 + _FRESH_W * 1.0, 4)

    def test_cheaper_than_median_is_clamped_to_full_marks(self):
        # Known, documented limitation (not fixed here, just characterized):
        # anything cheaper than the market median hits the same 1.0 ceiling
        # instead of continuing to reward being progressively cheaper.
        cheap = score_listing(10, 20, [], 0)
        cheaper = score_listing(10, 40, [], 0)
        assert cheap == cheaper

    def test_pricier_than_median_scores_lower(self):
        at_median = score_listing(10, 10, [], 0)
        pricier = score_listing(20, 10, [], 0)
        assert pricier < at_median


class TestCommuteComponent:
    def test_neutral_when_no_points_configured(self):
        score = score_listing(10, 10, commute_pairs=[], days_since_first_seen=0)
        assert round(score, 4) == round(_PRICE_W * 1.0 + _COMMUTE_W * 0.5 + _FRESH_W * 1.0, 4)

    def test_neutral_when_commute_unknown(self):
        with_commute = score_listing(10, 10, commute_pairs=[(None, 20)], days_since_first_seen=0)
        without_limit = score_listing(10, 10, commute_pairs=[(15, None)], days_since_first_seen=0)
        assert with_commute == without_limit  # both fall back to the 0.5 neutral component

    def test_at_the_limit_is_worst_case(self):
        score = score_listing(10, 10, commute_pairs=[(20, 20)], days_since_first_seen=0)
        assert round(score, 4) == round(_PRICE_W * 1.0 + _COMMUTE_W * 0.0 + _FRESH_W * 1.0, 4)

    def test_zero_commute_is_best_case(self):
        score = score_listing(10, 10, commute_pairs=[(0, 20)], days_since_first_seen=0)
        assert round(score, 4) == round(_PRICE_W * 1.0 + _COMMUTE_W * 1.0 + _FRESH_W * 1.0, 4)

    def test_closer_scores_higher_than_farther(self):
        closer = score_listing(10, 10, commute_pairs=[(5, 20)], days_since_first_seen=0)
        farther = score_listing(10, 10, commute_pairs=[(15, 20)], days_since_first_seen=0)
        assert closer > farther


class TestMultiPointCommute:
    def test_single_pair_matches_old_single_checkpoint_formula(self):
        single = score_listing(10, 10, commute_pairs=[(5, 20)], days_since_first_seen=0)
        assert round(single, 4) == round(_PRICE_W * 1.0 + _COMMUTE_W * _clamp(1 - 5 / 20) + _FRESH_W * 1.0, 4)

    def test_averages_across_points(self):
        # one point at the limit (component 0.0), one at zero (component 1.0) -> average 0.5,
        # same as the neutral/no-filter case, by construction of the averaging formula.
        score = score_listing(10, 10, commute_pairs=[(20, 20), (0, 20)], days_since_first_seen=0)
        assert round(score, 4) == round(_PRICE_W * 1.0 + _COMMUTE_W * 0.5 + _FRESH_W * 1.0, 4)

    def test_one_bad_point_drags_score_down_but_not_to_zero(self):
        both_good = score_listing(10, 10, commute_pairs=[(5, 20), (5, 20)], days_since_first_seen=0)
        one_bad = score_listing(10, 10, commute_pairs=[(5, 20), (20, 20)], days_since_first_seen=0)
        assert 0 < one_bad < both_good

    def test_unknown_point_among_known_ones_only_neutralizes_itself(self):
        score = score_listing(10, 10, commute_pairs=[(0, 20), (None, 20)], days_since_first_seen=0)
        # (1.0 + 0.5) / 2 = 0.75
        assert round(score, 4) == round(_PRICE_W * 1.0 + _COMMUTE_W * 0.75 + _FRESH_W * 1.0, 4)


class TestFreshnessComponent:
    def test_brand_new_is_full_marks(self):
        score = score_listing(10, 10, [], days_since_first_seen=0)
        assert round(score, 4) == round(_PRICE_W * 1.0 + _COMMUTE_W * 0.5 + _FRESH_W * 1.0, 4)

    def test_two_weeks_old_is_zero(self):
        score = score_listing(10, 10, [], days_since_first_seen=14)
        assert round(score, 4) == round(_PRICE_W * 1.0 + _COMMUTE_W * 0.5 + _FRESH_W * 0.0, 4)

    def test_older_than_two_weeks_does_not_go_negative(self):
        score = score_listing(10, 10, [], days_since_first_seen=30)
        assert score >= 0


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))
