"""Checks that every outside service a search depends on still answers the way the code expects.

    uv run python -m scripts.check_sources              # everything
    uv run python -m scripts.check_sources --only ss_ge,yandex

Makes a handful of real requests (about 2 to ss.ge, 1 to Cian, 2 to Yandex, 1 to OpenRouteService,
a few Telegram reads), so run it when something looks off or before a long search - not in a loop.
Exit code 1 if anything failed. See app/services/source_checks.py."""

import argparse
import asyncio
import logging
import sys

from app.services.source_checks import FAIL, OK, SERVICES, UNVERIFIED, run_checks

_ICON = {OK: "✅", FAIL: "❌", UNVERIFIED: "❔"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", help=f"comma-separated subset of: {', '.join(SERVICES)}")
    args = parser.parse_args(argv)
    only = set(args.only.split(",")) if args.only else None
    if only and not only <= set(SERVICES):
        parser.error(f"unknown service(s): {', '.join(sorted(only - set(SERVICES)))}")

    logging.basicConfig(level=logging.CRITICAL)  # the scrapers log tracebacks; the table says it better
    results = asyncio.run(run_checks(only))
    width = max(len(result.name) for result in results)
    for result in results:
        print(f"{_ICON.get(result.status, '⏭ ')} {result.name.ljust(width)}  {result.detail}")
    failed = sum(1 for result in results if result.status == FAIL)
    print(f"\n{failed} failed of {len(results)} checks (❔ - no verdict possible, ⏭ - skipped)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
