import html
import json

from app.i18n import t

# MapLibre GL + MapTiler's vector tiles (free key from cloud.maptiler.com),
# not Leaflet + plain OSM raster tiles - the raster tiles
# render place/street labels in the country's local language with no way to
# switch it (Georgian here), confirmed live there's no free no-key raster
# alternative either (Wikimedia's osm-intl explicitly forbids non-Wikimedia
# use; CARTO's anonymous tiles now require a key too). MapTiler's vector
# tiles carry per-locale name fields (OpenMapTiles schema) - confirmed live
# against the real style.json that `name:en` is already used for city/place
# labels, so `name:ru` exists the same way; localizeStyle() below rewrites
# every label layer's text-field to prefer it.
#
# Still self-contained (one HTML file, no backend/hosting needed to open it)
# and still only shows listings that already have lat/lon (Cian and
# @tbilisi_rent_ge as of 2026-09-18; ss.ge and the Batumi channels don't).
_TEMPLATE = """<!DOCTYPE html>
<html lang="__LANG__">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="stylesheet" href="https://unpkg.com/maplibre-gl@4/dist/maplibre-gl.css" />
<style>
  html, body, #map { height: 100%; margin: 0; }
  #notice { display: flex; align-items: center; justify-content: center; height: 100%; font-family: system-ui, sans-serif; color: #666; text-align: center; padding: 20px; box-sizing: border-box; }
</style>
</head>
<body>
<div id="map"></div>
<script src="https://unpkg.com/maplibre-gl@4/dist/maplibre-gl.js"></script>
<script>
  const points = __POINTS__;
  const MAPTILER_KEY = "__MAPTILER_KEY__";

  if (!MAPTILER_KEY) {
    document.getElementById("map").outerHTML = '<div id="notice"></div>';
    document.getElementById("notice").textContent = __NOTICE__;
  } else {
    // OpenMapTiles-schema layers carry multiple name:<lang> fields per
    // feature - this style's own layers already reference name:en (e.g.
    // "City labels" -> "{name:en}"), so name:ru exists the same way. Rewrite
    // every label layer to prefer it, falling back through name:en to the
    // bare (local-language) name so nothing goes unlabeled.
    function safeHttpUrl(value) {
      try {
        const url = new URL(value);
        return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
      } catch (e) {
        return null;
      }
    }

    function localizeStyle(style, lang) {
      const preferred = "name:" + lang;
      for (const layer of style.layers || []) {
        const layout = layer.layout;
        const textField = layout && layout["text-field"];
        if (!textField) continue;
        const involvesName = typeof textField === "string"
          ? textField.indexOf("{name") !== -1
          : JSON.stringify(textField).indexOf('"name') !== -1;
        if (!involvesName) continue;
        layout["text-field"] = ["coalesce", ["get", preferred], ["get", "name:en"], ["get", "name"]];
      }
      return style;
    }

    fetch("https://api.maptiler.com/maps/streets-v2/style.json?key=" + MAPTILER_KEY)
      .then(function (response) { return response.json(); })
      .then(function (style) {
        const map = new maplibregl.Map({
          container: "map",
          style: localizeStyle(style, "__LANG__"),
          center: [0, 0],
          zoom: 1,
        });
        map.addControl(new maplibregl.NavigationControl(), "top-left");

        const markers = points.map(function (p) {
          // Built from DOM nodes, never setHTML: address/url come from scraped
          // third-party text, and this iframe is a blob: URL that shares the
          // app's origin (and so its localStorage login token).
          const box = document.createElement("div");
          const price = document.createElement("b");
          price.textContent = p.price;
          box.appendChild(price);
          box.appendChild(document.createElement("br"));
          box.appendChild(document.createTextNode(p.address || ""));
          box.appendChild(document.createElement("br"));
          const href = safeHttpUrl(p.url);
          if (href) {
            const link = document.createElement("a");
            link.href = href;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            link.textContent = "Открыть объявление";
            box.appendChild(link);
          }
          const popup = new maplibregl.Popup({ offset: 25 }).setDOMContent(box);
          return new maplibregl.Marker().setLngLat([p.lon, p.lat]).setPopup(popup).addTo(map);
        });

        // Same iframe.srcdoc sizing race the old Leaflet version had to work
        // around (map container can still be mid-layout when this script
        // runs, embedded inside a page that's simultaneously updating other
        // DOM) - resize() + fitBounds on load, plus a belt-and-suspenders
        // repeat a tick later, covers both that case and the normal one
        // (opened as a real file, e.g. via the bot's /map command).
        function fitToMarkers() {
          map.resize();
          if (markers.length) {
            const bounds = new maplibregl.LngLatBounds();
            markers.forEach(function (m) { bounds.extend(m.getLngLat()); });
            map.fitBounds(bounds, { padding: 40, maxZoom: 15, duration: 0 });
          }
        }
        map.on("load", function () {
          fitToMarkers();
          setTimeout(fitToMarkers, 100);
        });
      });
  }
</script>
</body>
</html>
"""


def build_map_html(title: str, points: list[dict], maptiler_key: str = "", lang: str = "en") -> str:
    """The self-contained map page. `lang` picks the language of the place labels (MapTiler's
    name:<lang> fields, falling back to English and then the local name) and of the notice shown when
    there is no tile key."""
    # Guards against a listing's own text (address, etc.) containing a literal
    # "</script>" and breaking out of the script tag - real scraped ad text,
    # not something to trust blindly.
    points_json = json.dumps(points, ensure_ascii=False).replace("</", "<\\/")
    return (
        _TEMPLATE.replace("__TITLE__", html.escape(title))
        .replace("__POINTS__", points_json)
        .replace("__NOTICE__", json.dumps(t("msg.map.unavailable", lang)).replace("</", "<\\/"))
        .replace("__LANG__", html.escape(lang.split("-")[0].lower(), quote=True))
        .replace("__MAPTILER_KEY__", maptiler_key)
    )
