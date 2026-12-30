from app.services.pipeline import _is_long_term_lease, _is_year_lease


class TestIsYearLease:
    """exclude_year_lease's check - >=12 months, or "год"/"долгосрочн" wording."""

    def test_none_or_empty_is_not_excluded(self):
        assert _is_year_lease(None) is False
        assert _is_year_lease("") is False

    def test_tbilisi_channel_structured_tag_12_months(self):
        assert _is_year_lease("🕐 Срок аренды: 12 месяцев+") is True

    def test_tbilisi_channel_structured_tag_6_months_is_flexible(self):
        assert _is_year_lease("🕐 Срок аренды: 6 месяцев+") is False

    def test_tbilisi_channel_structured_tag_9_months_is_not_a_full_year(self):
        # Real live post (2026-09-22): "🕐 Срок аренды: 9 месяцев+" - this is
        # exactly the case is_year_lease should still let through (9 < 12);
        # it's exclude_long_term_lease's job to catch it instead, see below -
        # the two are independent toggles now, not one widened threshold.
        assert _is_year_lease("🕐 Срок аренды: 9 месяцев+") is False

    def test_batumi_channel_free_text_12_months(self):
        assert _is_year_lease("Сдача на 12 месяцев") is True
        assert _is_year_lease("сдается на 12 месяцев , оплата первый и последний месяц") is True

    def test_batumi_channel_free_text_year_word(self):
        assert _is_year_lease("▫️ сдается на год") is True

    def test_ss_ge_long_term_wording_without_a_number(self):
        # Real listing caught live 2026-09-18 (Batumi, id 36757091): said only
        # "сдается в долгосрочную аренду", no "год" and no month count at all
        # - slipped through until this word was added.
        assert _is_year_lease("Квартира сдается в долгосрочную аренду. Новый ремонт.") is True
        assert _is_year_lease("Долгосрочная аренда, без комиссии") is True

    def test_does_not_misfire_on_unrelated_month_mentions(self):
        # "первый и последний месяц" (a deposit convention, not a lease term)
        # has no digit directly before "месяц" - must not trigger.
        assert _is_year_lease("Оплата первый и последний месяц") is False

    def test_short_term_deposit_mention_does_not_misfire(self):
        assert _is_year_lease("депозит 1 месяц") is False

    def test_plain_description_with_no_term_mentioned(self):
        assert _is_year_lease("Сдается уютная квартира с видом на море") is False


class TestIsLongTermLease:
    """exclude_long_term_lease's check - a stricter,
    independent >6 months threshold, not a replacement for is_year_lease."""

    def test_none_or_empty_is_not_excluded(self):
        assert _is_long_term_lease(None) is False
        assert _is_long_term_lease("") is False

    def test_6_months_plus_is_excluded(self):
        # "6 месяцев+" is an open-ended minimum,
        # not a fixed 6-month term, so it counts as long-term too.
        assert _is_long_term_lease("🕐 Срок аренды: 6 месяцев+") is True

    def test_9_months_is_excluded_unlike_is_year_lease(self):
        # The real live case that prompted this second filter.
        assert _is_long_term_lease("🕐 Срок аренды: 9 месяцев+") is True

    def test_12_months_is_excluded_same_as_is_year_lease(self):
        assert _is_long_term_lease("Сдача на 12 месяцев") is True

    def test_year_word_is_excluded_same_as_is_year_lease(self):
        assert _is_long_term_lease("▫️ сдается на год") is True

    def test_does_not_misfire_on_unrelated_month_mentions(self):
        assert _is_long_term_lease("Оплата первый и последний месяц") is False

    def test_short_term_deposit_mention_does_not_misfire(self):
        assert _is_long_term_lease("депозит 1 месяц") is False
