"""Build app/housr/data/nearby.json: airport, rail/metro stations and landmarks per property.

Source: OpenStreetMap via Overpass, measured from each listing's coordinates.
Distances are straight-line kilometres, not driving distance.
"""
import json, math, re, subprocess, sys, time
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "app/housr/data"
UA = "housr-nearby-builder/1.0"
MIRRORS = ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter",
           "https://overpass.private.coffee/api/interpreter"]
COMMERCIAL = {"DEL", "BLR", "HYD", "PNQ", "VTZ"}  # main passenger airports; Begumpet (BPM) is not one


def hav(a, b, c, d):
    p = math.pi / 180
    x = math.sin((c - a) * p / 2) ** 2 + math.cos(a * p) * math.cos(c * p) * math.sin((d - b) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(x))


def overpass(bbox, airports_only=False):
    s, w, n, e = bbox
    box = f"({s},{w},{n},{e})"
    if airports_only:
        q = '[out:json][timeout:30];nwr["aeroway"="aerodrome"]["iata"~"^(DEL|BLR|HYD|PNQ|VTZ)$"](12,72,30,84);out center tags;'
    else:
        q = f"""[out:json][timeout:60];(
      node["station"="subway"]{box}; node["railway"="station"]{box};
      node["station"="light_rail"]{box};
      nwr["shop"="mall"]["name"]{box}; nwr["amenity"="hospital"]["name"]["wikidata"]{box};
      nwr["tourism"~"attraction|theme_park|museum"]["name"]["wikidata"]{box};
      nwr["office"="coworking"]["name"]{box};
    );out center tags;"""
    for attempt in range(8):
        url = MIRRORS[attempt % len(MIRRORS)]
        out = subprocess.run(["curl", "-s", "-m", "90", "-A", UA, "-X", "POST", url,
                              "--data-urlencode", f"data={q}"], capture_output=True, text=True).stdout
        try:
            return json.loads(out)["elements"]
        except Exception:
            time.sleep(30)
    raise SystemExit("overpass failed")


def point(e):
    return (e.get("lat") or e["center"]["lat"], e.get("lon") or e["center"]["lon"])


props = json.loads((DATA / "properties.json").read_text())
cities = {}
for key, item in props.items():
    cities.setdefault(item["property"]["address"]["city"], []).append(key)

result = {}
AIRPORTS = overpass((0, 0, 0, 0), True)
for city, keys in cities.items():
    pts = [(props[k]["property"]["coordinates"]["latitude"], props[k]["property"]["coordinates"]["longitude"]) for k in keys]
    bbox = (min(p[0] for p in pts) - .12, min(p[1] for p in pts) - .12, max(p[0] for p in pts) + .12, max(p[1] for p in pts) + .12)
    # The airport can be far outside the property box (Bangalore, Pune, Vizag).
    wide = (min(p[0] for p in pts) - .6, min(p[1] for p in pts) - .6, max(p[0] for p in pts) + .6, max(p[1] for p in pts) + .6)
    airports = [e for e in AIRPORTS if e["tags"]["iata"] in COMMERCIAL]
    near = [e for e in overpass(bbox) if e["tags"].get("aeroway") != "aerodrome"]
    for k in keys:
        lat, lon = props[k]["property"]["coordinates"]["latitude"], props[k]["property"]["coordinates"]["longitude"]
        def ranked(items, limit, pred=lambda t: True, within=99):
            seen, out = set(), []
            for e in sorted(items, key=lambda e: hav(lat, lon, *point(e))):
                t = e["tags"]; name = re.sub(r"\s+", " ", t.get("name:en") or t["name"]).strip()
                d = hav(lat, lon, *point(e))
                if d > within or name.lower() in seen or not pred(t) or re.search(r"proposed|under construction|planned", name + t.get("construction", ""), re.I):
                    continue
                seen.add(name.lower()); out.append({"name": name, "km": round(d, 1)})
                if len(out) == limit: break
            return out
        air = ranked(airports, 1)
        for a in air:
            a["name"] = {"RGIA Phase II": "Rajiv Gandhi International Airport", "Alluri Sitarama Raju International Airport": "Visakhapatnam Airport"}.get(a["name"], a["name"])
        metro = ranked(near, 2, lambda t: t.get("station") in ("subway", "light_rail"), 12)
        rail = ranked(near, 1, lambda t: t.get("railway") == "station" and t.get("station") not in ("subway", "light_rail"), 25)
        spots = ranked(near, 5, lambda t: t.get("shop") == "mall" or t.get("amenity") == "hospital" or t.get("tourism") or t.get("office") == "coworking", 4)
        result[k] = {"airport": air[0] if air else None, "metro": metro, "railway": rail, "landmarks": spots}
        print(props[k]["property"]["name"], result[k]["airport"], metro[:1], rail[:1], len(spots), file=sys.stderr)

(DATA / "nearby.json").write_text(json.dumps({"basis": "OpenStreetMap, straight-line km from the listing coordinates", "items": result}, ensure_ascii=False, indent=1))
