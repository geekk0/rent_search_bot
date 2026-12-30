import logging
import re

# Yandex Geocoder only accepts its key as a query parameter, and httpx logs every
# request URL at INFO - so the key used to end up in plain text in the console and
# in Logfire's cloud logs. Masking happens on the log handler (not one logger) so
# it covers whatever library ends up logging a URL.
_SECRET_QUERY_PARAM = re.compile(
    r"(?<![A-Za-z0-9_])((?:api[_-]?key|token|key|secret|password)=)[^&\s\"']+", re.IGNORECASE
)


def mask_secrets(text: str) -> str:
    return _SECRET_QUERY_PARAM.sub(r"\1***", text)


def _mask_arg(arg: object) -> object:
    # httpx passes a httpx.URL object (not a str) as a %s argument.
    if isinstance(arg, str) or type(arg).__name__ == "URL":
        masked = mask_secrets(str(arg))
        return masked if masked != str(arg) else arg
    return arg


class SecretMaskingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = mask_secrets(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_mask_arg(arg) for arg in record.args)
        return True
