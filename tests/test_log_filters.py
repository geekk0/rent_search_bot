import logging

import httpx

from app.log_filters import SecretMaskingFilter, mask_secrets


def _render(*args, msg='HTTP Request: %s %s "%s %d %s"') -> str:
    record = logging.LogRecord("httpx", logging.INFO, __file__, 1, msg, args, None)
    SecretMaskingFilter().filter(record)
    return record.getMessage()


class TestMaskSecrets:
    def test_masks_apikey_in_url(self):
        url = "https://geocode-maps.yandex.ru/1.x/?apikey=abc123-secret&geocode=Tbilisi&format=json"
        assert mask_secrets(url) == "https://geocode-maps.yandex.ru/1.x/?apikey=***&geocode=Tbilisi&format=json"

    def test_masks_other_common_names_and_keeps_the_rest(self):
        assert mask_secrets("a=1&api_key=XYZ&token=T0K&x=2") == "a=1&api_key=***&token=***&x=2"

    def test_does_not_touch_words_that_merely_contain_key(self):
        assert mask_secrets("monkey=banana&hotkey=f5") == "monkey=banana&hotkey=f5"

    def test_plain_text_unchanged(self):
        assert mask_secrets("Scanned 1500 messages, found 21 matching listings") == (
            "Scanned 1500 messages, found 21 matching listings"
        )


class TestFilterOnLogRecords:
    def test_masks_httpx_url_object_argument(self):
        url = httpx.URL("https://geocode-maps.yandex.ru/1.x/?apikey=SUPERSECRET&geocode=x")
        rendered = _render("GET", url, "HTTP/1.1", 200, "OK")
        assert "SUPERSECRET" not in rendered
        assert "apikey=***" in rendered
        assert rendered.endswith('"HTTP/1.1 200 OK"')

    def test_masks_secret_inside_the_message_itself(self):
        assert "SUPERSECRET" not in _render(msg="GET https://x/?apikey=SUPERSECRET")

    def test_non_string_args_survive(self):
        assert _render("a", "b", "c", 404, "Not Found") == 'HTTP Request: a b "c 404 Not Found"'
