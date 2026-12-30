"""Translations.

Messages live in JSON files, one per language, in app/i18n/locales/<code>.json - adding a language
is adding a file (see README, "Adding a language"). A message is either a string with {placeholders}
or, when it depends on a number, an object keyed by the language's CLDR plural categories
(zero / one / two / few / many / other) that is selected by the `count` parameter:

    "results.count": {"one": "{count} listing", "other": "{count} listings"}

`t(key, lang, **params)` renders a message. A missing key or language falls back to the base language
("pt-BR" -> "pt"), then to the default language, and in the end shows the key itself - a gap in a
translation shows up as another language, never as an error.

Text that the backend produces for later display (progress stages, warnings, the funnel summary) is
stored as a `Message` (key + params) and rendered when somebody asks for it, in that person's language.
"""

import json
import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from babel import Locale, UnknownLocaleError

from app.config import settings

logger = logging.getLogger(__name__)

LOCALES_DIR = Path(__file__).parent / "locales"

# The language the current request / bot update is rendered in; set by the bot's middleware and the
# API's language dependency, so call sites write t("key") without passing it around.
current_language: ContextVar[str | None] = ContextVar("current_language", default=None)


@dataclass(frozen=True)
class Language:
    code: str
    name: str  # the language's own name ("Русский"), shown in the language picker


@lru_cache
def _load(code: str) -> dict:
    path = LOCALES_DIR / f"{code}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def catalog(code: str) -> dict:
    """The raw messages of one language (without the _meta block)."""
    return {key: value for key, value in _load(code).items() if key != "_meta"}


def reload() -> None:
    """Forget loaded catalogs (tests that write locale files)."""
    _load.cache_clear()
    available_languages.cache_clear()


@lru_cache
def available_languages() -> tuple[Language, ...]:
    languages = []
    for path in sorted(LOCALES_DIR.glob("*.json")):
        meta = _load(path.stem).get("_meta", {})
        languages.append(Language(code=path.stem, name=meta.get("name", path.stem)))
    return tuple(languages)


def language_codes() -> list[str]:
    return [language.code for language in available_languages()]


def default_language() -> str:
    return settings.default_language if settings.default_language in language_codes() else "en"


def pick_language(*preferences: str | None) -> str:
    """The first supported language among `preferences` (codes like "ru", "pt-BR", "en_US"); the
    default language when none is supported."""
    supported = set(language_codes())
    for preference in preferences:
        if not preference:
            continue
        code = preference.replace("_", "-")
        for candidate in (code, code.split("-")[0].lower()):
            if candidate in supported:
                return candidate
    return default_language()


def parse_accept_language(header: str | None) -> list[str]:
    """Language tags of an Accept-Language header, best first ("ru,en;q=0.8" -> ["ru", "en"])."""
    if not header:
        return []
    weighted = []
    for position, part in enumerate(header.split(",")):
        tag, _, quality = part.strip().partition(";q=")
        if not tag or tag == "*":
            continue
        try:
            weight = float(quality) if quality else 1.0
        except ValueError:
            weight = 0.0
        weighted.append((-weight, position, tag))
    return [tag for _, _, tag in sorted(weighted)]


def _chain(lang: str | None) -> list[str]:
    chain: list[str] = []
    for code in (lang, (lang or "").split("-")[0], default_language(), "en"):
        if code and code not in chain:
            chain.append(code)
    return chain


def plural_categories(code: str) -> set[str]:
    """The plural categories a language needs ("other" is always one of them)."""
    try:
        return set(Locale.parse(code.replace("-", "_")).plural_form.tags) | {"other"}
    except (UnknownLocaleError, ValueError):
        return {"other"}


def _plural_category(code: str, count: int | float) -> str:
    try:
        return Locale.parse(code.replace("-", "_")).plural_form(count)
    except (UnknownLocaleError, ValueError):
        return "other"


class _Params(dict):
    def __missing__(self, key: str) -> str:
        logger.warning("i18n: missing parameter %r", key)
        return "{" + key + "}"


def t(key: str, lang: str | None = None, **params) -> str:
    lang = lang or current_language.get()
    for code in _chain(lang):
        entry = _load(code).get(key)
        if entry is not None:
            break
    else:
        logger.warning("i18n: no translation for %r", key)
        return key
    if isinstance(entry, dict):
        if "count" not in params:
            logger.warning("i18n: %r is a plural message but got no count", key)
            return key
        entry = entry.get(_plural_category(code, params["count"])) or entry.get("other", key)
    return entry.format_map(_Params(params))


def _encode_param(value):
    if isinstance(value, Message):
        return {"$message": value.to_dict()}
    if isinstance(value, (list, tuple)):
        return [_encode_param(item) for item in value]
    return value


def _decode_param(value, lang):
    """A parameter ready to be put into text: nested messages are rendered in `lang`, lists of them
    are joined ("a; b")."""
    if isinstance(value, Message):
        return render(value, lang)
    if isinstance(value, dict) and set(value) == {"$message"}:
        return render(value["$message"], lang)
    if isinstance(value, list):
        return "; ".join(str(_decode_param(item, lang)) for item in value)
    return value


@dataclass(frozen=True)
class Message:
    """A translatable text that is stored or passed around before it is shown. Parameters may be
    other Messages (or lists of them), e.g. a warning that embeds the reason a source failed; they are
    rendered in the same language."""

    key: str
    params: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        """The JSON-friendly form that is stored in the database."""
        return {"key": self.key, "params": {name: _encode_param(value) for name, value in self.params.items()}}

    @staticmethod
    def from_dict(data: dict) -> "Message":
        return Message(data["key"], dict(data.get("params") or {}))


_ENCODED_PREFIX = "i18n:"


def encode(message: Message) -> str:
    """A Message as text, for columns that hold plain text (marked so render() can tell it apart from
    text that was stored before messages were structured)."""
    return _ENCODED_PREFIX + json.dumps(message.to_dict(), ensure_ascii=False)


def render(message: "Message | dict | str | None", lang: str | None = None) -> str | None:
    """A Message (or its dict / encoded form) in `lang`; a plain string - e.g. text stored before
    messages were structured - is returned as it is."""
    if message is None:
        return None
    if isinstance(message, str):
        if not message.startswith(_ENCODED_PREFIX):
            return message
        message = json.loads(message.removeprefix(_ENCODED_PREFIX))
    if isinstance(message, dict):
        message = Message.from_dict(message)
    return t(message.key, lang, **{name: _decode_param(value, lang) for name, value in message.params.items()})


def render_text(message: "Message | str", lang: str | None = None) -> str:
    """render() for a value that is known not to be None."""
    return render(message, lang) or ""


class LocalizedError(Exception):
    """An error whose explanation is shown to the user: `message` is a Message (rendered in the
    reader's language when it is displayed) or plain text. str(error) - what logs and tracebacks
    show - is the English rendering."""

    def __init__(self, message: "str | Message") -> None:
        self.message = message
        super().__init__(render(message, "en"))


def reason_of(error: Exception) -> "str | Message":
    """What to show as the reason an operation failed: the error's own Message if it has one."""
    return error.message if isinstance(error, LocalizedError) else str(error)
