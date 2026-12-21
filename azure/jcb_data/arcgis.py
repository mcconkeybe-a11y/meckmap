"""Polite client for Mecklenburg County's public ArcGIS REST services.

One request at a time, at least SPACING seconds apart, paged in object-id order so a pass can stop
and resume at any page. Identifies itself; retries a failed request a few times with backoff.
"""
import gzip
import json
import struct
import time
import urllib.parse
import urllib.request

BASE = "https://meckgis.mecklenburgcountync.gov/server/rest/services"
SPACING = 0.5
USER_AGENT = "jcb-data/1.0 (public GIS reader)"


def fix_number(v):
    """The county's GeoJSON output sometimes writes a whole number as the raw bits of an integer
    read as a float (653800 arrives as 3.23e-318). Turn those back into the integer."""
    if isinstance(v, float) and 0 < abs(v) < 1e-300:
        return int.from_bytes(struct.pack("<d", v), "little", signed=True)
    return v


class County:
    def __init__(self, base=BASE, spacing=SPACING, opener=None, sleep=time.sleep, clock=time.monotonic):
        self.base = base.rstrip("/")
        self.spacing = spacing
        self._open = opener or (lambda req: urllib.request.urlopen(req, timeout=180))
        self._sleep, self._clock = sleep, clock
        self._last = None
        self.requests = 0

    def get(self, path, params):
        url = "%s/%s?%s" % (self.base, path.lstrip("/"), urllib.parse.urlencode(params))
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"})
        for attempt in range(4):
            if self._last is not None:
                wait = self.spacing - (self._clock() - self._last)
                if wait > 0:
                    self._sleep(wait)
            self._last = self._clock()
            self.requests += 1
            try:
                with self._open(req) as r:
                    raw = r.read()
                    if (r.headers.get("Content-Encoding") or "") == "gzip":
                        raw = gzip.decompress(raw)
                data = json.loads(raw)
                if isinstance(data, dict) and "error" in data:
                    raise RuntimeError("county server: %s" % data["error"])
                return data
            except Exception:
                if attempt == 3:
                    raise
                self._sleep(5 * 2 ** attempt)

    def layer_info(self, service, layer=0):
        return self.get("%s/FeatureServer/%d" % (service, layer), {"f": "json"})

    def count(self, service, where="1=1", layer=0):
        return self.get("%s/FeatureServer/%d/query" % (service, layer),
                        {"where": where, "returnCountOnly": "true", "f": "json"}).get("count")

    def page(self, service, oid_field, after, size, geometry=False, layer=0, fields="*"):
        """One page of features with object id > after, in object-id order.
        Attribute-only layers use esri JSON; layers with geometry use GeoJSON in WGS84."""
        params = {"where": "%s > %d" % (oid_field, after), "orderByFields": oid_field,
                  "outFields": fields, "resultRecordCount": size}
        if geometry:
            params.update({"returnGeometry": "true", "outSR": 4326, "geometryPrecision": 6, "f": "geojson"})
            data = self.get("%s/FeatureServer/%d/query" % (service, layer), params)
            out = []
            for f in data.get("features", []):
                props = {k: fix_number(v) for k, v in (f.get("properties") or {}).items()}
                out.append((props, f.get("geometry")))
            return out
        params.update({"returnGeometry": "false", "f": "json"})
        data = self.get("%s/FeatureServer/%d/query" % (service, layer), params)
        return [(f.get("attributes") or {}, None) for f in data.get("features", [])]
