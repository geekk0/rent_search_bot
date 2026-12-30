def is_timeout_error(exc: Exception) -> bool:
    """Best-effort classification across httpx/curl_cffi/Telethon exception types,
    which don't share a common base class - a name/message substring check is more
    robust than importing and catching each library's specific exception type.

    Checked live 2026-09-23 against real failures from all three sources this
    app talks to: curl_cffi.requests.exceptions.Timeout and curl_cffi.curl.
    CurlError (code 28) from ss.ge/Cian, and Telethon's own ConnectionError
    (raised only after it exhausts its own internal retries) from the
    Telegram-based scrapers.
    """
    name = type(exc).__name__.lower()
    message = str(exc).lower()
    return "timeout" in name or "timed out" in message or "connection" in name
