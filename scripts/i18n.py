"""Helpers for translators.

    uv run python -m scripts.i18n new pl "Polski"    # start a language: copies the English texts into pl.json
    uv run python -m scripts.i18n missing [pl]       # what is not translated yet (absent, or still the English text)

A new language is just a file in app/i18n/locales/ - see the README ("Adding a language"). Anything
missing falls back to English at runtime, and tests/test_i18n.py checks the file against English."""

import argparse
import json
import sys

from app import i18n

REFERENCE = "en"


def _messages(code: str) -> dict:
    return i18n.catalog(code)


def new_language(code: str, name: str) -> int:
    path = i18n.LOCALES_DIR / f"{code}.json"
    if path.exists():
        print(f"{path} already exists", file=sys.stderr)
        return 1
    categories = sorted(i18n.plural_categories(code))
    catalog: dict = {"_meta": {"name": name}}
    for key, entry in _messages(REFERENCE).items():
        if isinstance(entry, dict):
            # one form per plural category of the new language, to be rewritten by the translator
            catalog[key] = {category: entry.get("other", "") for category in categories}
        else:
            catalog[key] = entry
    path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Created {path} with {len(catalog) - 1} messages (English text) - translate the values, keep {{placeholders}} as they are.")
    print(f"Plural messages need exactly these forms for '{code}': {', '.join(categories)}")
    return 0


def missing(codes: list[str]) -> int:
    reference = _messages(REFERENCE)
    for code in codes:
        translated = _messages(code)
        absent = [key for key in reference if key not in translated]
        same = [key for key, entry in translated.items() if key in reference and entry == reference[key] and code != REFERENCE]
        print(f"{code}: {len(reference) - len(absent)}/{len(reference)} present, {len(same)} still identical to English")
        for key in absent:
            print(f"  missing  {key}")
        for key in same:
            print(f"  english? {key}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("new", help="start a new language from the English texts")
    create.add_argument("code")
    create.add_argument("name", help="the language's own name, e.g. Polski")
    check = commands.add_parser("missing", help="list what is not translated yet")
    check.add_argument("code", nargs="?")
    args = parser.parse_args(argv)
    if args.command == "new":
        return new_language(args.code, args.name)
    return missing([args.code] if args.code else [c for c in i18n.language_codes() if c != REFERENCE])


if __name__ == "__main__":
    sys.exit(main())
