from app.services.map_html import build_map_html

_POINT = {"lat": 41.7, "lon": 44.8, "price": "500 USD", "address": '<img src=x onerror=alert(1)>', "url": "javascript:alert(1)"}


class TestBuildMapHtml:
    def test_popup_is_built_from_dom_nodes_not_html_strings(self):
        html_out = build_map_html("Tbilisi", [_POINT], "key")
        assert "setHTML(" not in html_out
        assert "setDOMContent(" in html_out
        assert "safeHttpUrl(" in html_out

    def test_script_breakout_in_listing_text_is_neutralised(self):
        point = {**_POINT, "address": "</script><script>alert(1)</script>"}
        out = build_map_html("Tbilisi", [point], "key")
        assert "</script><script>alert(1)" not in out

    def test_title_is_escaped(self):
        assert "<b>x</b>" not in build_map_html("<b>x</b>", [], "key")
