from app.services.text_heuristics import mentions_new_renovation


class TestMentionsNewRenovation:
    def test_none_or_empty_is_false(self):
        assert mentions_new_renovation(None) is False
        assert mentions_new_renovation("") is False

    def test_original_narrow_phrasings_still_match(self):
        assert mentions_new_renovation("квартира с новым ремонтом") is True
        assert mentions_new_renovation("ремонт новый, никто не жил") is True
        assert mentions_new_renovation("выполнен дизайнерский ремонт") is True

    def test_broadened_vocabulary_from_real_cian_listings(self):
        # Real phrasings caught live 2026-09-18 (user: "странно, там ведь куча
        # вариантов") that the original narrow regex silently missed.
        assert mentions_new_renovation("выполнен качественный евроремонт: полы ламинат") is True
        assert mentions_new_renovation("свежий евроремонт! уютная гостиная") is True
        assert mentions_new_renovation("в квартире выполнен евроремонт, уложен ламинат") is True
        assert mentions_new_renovation("квартира после капитального ремонта, кроме санузла") is True
        assert mentions_new_renovation("в квартире сделан свежий ремонт, все сам") is True

    def test_cosmetic_renovation_deliberately_excluded(self):
        # "Косметический" is Cian's own name for the WEAK tier (see its
        # "Ремонт" filter: Без ремонта / Косметический / Евроремонт /
        # Дизайнерский) - not what this filter is meant to surface.
        assert mentions_new_renovation("сделан косметический ремонт, мебель не") is False

    def test_vague_praise_without_a_quality_word_is_not_enough(self):
        assert mentions_new_renovation("квартира с хорошим ремонтом, балконом") is False
        assert mentions_new_renovation("20 минут на метро, после ремонта") is False

    def test_unrelated_mentions_of_repair_do_not_misfire(self):
        assert mentions_new_renovation("помощь в организации мелкого ремонта") is False
        assert mentions_new_renovation("вариант сдачи под склад и ремонтникам") is False
