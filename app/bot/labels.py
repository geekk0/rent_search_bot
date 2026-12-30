from app.i18n import t

# Display names of values the wizard and the history share. The translation keys are written out in
# full (not built from the value) so that tests can find every key the code uses.
_TRAVEL_MODE = {
    "foot-walking": "bot.travel_mode.foot_walking",
    "cycling-regular": "bot.travel_mode.cycling_regular",
    "driving-car": "bot.travel_mode.driving_car",
}
_TRAVEL_MODE_INLINE = {
    "foot-walking": "bot.travel_mode_inline.foot_walking",
    "cycling-regular": "bot.travel_mode_inline.cycling_regular",
    "driving-car": "bot.travel_mode_inline.driving_car",
}
_AMENITY = {
    "new_renovation": "bot.amenity.new_renovation",
    "internet": "bot.amenity.internet",
    "washing_machine": "bot.amenity.washing_machine",
    "tv": "bot.amenity.tv",
    "balcony": "bot.amenity.balcony",
    "central_heating": "bot.amenity.central_heating",
}
_AMENITY_INLINE = {
    "new_renovation": "bot.amenity_inline.new_renovation",
    "internet": "bot.amenity_inline.internet",
    "washing_machine": "bot.amenity_inline.washing_machine",
    "tv": "bot.amenity_inline.tv",
    "balcony": "bot.amenity_inline.balcony",
    "central_heating": "bot.amenity_inline.central_heating",
}

TRAVEL_MODES = tuple(_TRAVEL_MODE)
AMENITY_KEYS = tuple(_AMENITY)


def travel_mode_label(mode: str, *, inline: bool = False) -> str:
    """A travel mode's name ("Пешком" on a button, "пешком" inside a sentence); an unknown OpenRouteService
    profile is shown as it is rather than hidden."""
    key = (_TRAVEL_MODE_INLINE if inline else _TRAVEL_MODE).get(mode)
    return t(key) if key else mode


def amenity_label(key: str, *, inline: bool = False) -> str:
    return t((_AMENITY_INLINE if inline else _AMENITY)[key])
