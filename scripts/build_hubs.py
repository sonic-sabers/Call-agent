"""Seed straight-line distances from every Housr listing to each city's major hubs.

Hub coordinates are public landmark locations (approximate, ~100-300 m). Distances are
great-circle km from the listing coordinates in properties.json, so they are approximate;
road distance is usually 20-40% longer. Re-run after editing HUBS or properties.json:
    python scripts/build_hubs.py
"""
import json
import math
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "app" / "housr" / "data"

HUBS = {
    "Bangalore": [
        ("Kempegowda Airport", "airport", 13.1986, 77.7066),
        ("Majestic / Bengaluru City station", "station", 12.9780, 77.5724),
        ("Yeshwantpur station", "station", 13.0285, 77.5500),
        ("SMVT Baiyappanahalli station", "station", 13.0090, 77.6520),
        ("Bengaluru Cantonment station", "station", 12.9937, 77.5990),
        ("MG Road", "place", 12.9756, 77.6068),
        ("Manyata Tech Park", "place", 13.0450, 77.6200),
        ("Electronic City", "place", 12.8452, 77.6602),
        ("Whitefield ITPL", "place", 12.9870, 77.7360),
    ],
    "Gurugram": [
        ("Delhi Airport T3", "airport", 28.5562, 77.1000),
        ("Gurugram railway station", "station", 28.4650, 77.0290),
        ("New Delhi railway station", "station", 28.6428, 77.2197),
        ("Hazrat Nizamuddin station", "station", 28.5880, 77.2540),
        ("Connaught Place", "place", 28.6328, 77.2197),
        ("Huda City Centre metro", "place", 28.4592, 77.0724),
        ("Cyber Hub", "place", 28.4950, 77.0890),
        ("Aerocity", "place", 28.5495, 77.1210),
    ],
    "Hyderabad": [
        ("Rajiv Gandhi Airport", "airport", 17.2403, 78.4294),
        ("Secunderabad station", "station", 17.4344, 78.5013),
        ("Hyderabad Deccan (Nampally) station", "station", 17.3918, 78.4688),
        ("Kacheguda station", "station", 17.3855, 78.4980),
        ("Lingampalli station", "station", 17.4930, 78.3180),
        ("HITEC City", "place", 17.4435, 78.3772),
        ("Financial District", "place", 17.4172, 78.3430),
        ("Charminar", "place", 17.3616, 78.4747),
        ("Hussain Sagar", "place", 17.4239, 78.4738),
    ],
    "Pune": [
        ("Pune Airport", "airport", 18.5821, 73.9197),
        ("Pune Junction station", "station", 18.5286, 73.8744),
        ("Shivajinagar station", "station", 18.5320, 73.8486),
        ("Hinjewadi IT Park", "place", 18.5912, 73.7389),
        ("Koregaon Park", "place", 18.5362, 73.8940),
        ("Shaniwar Wada", "place", 18.5195, 73.8553),
    ],
    "Vizag": [
        ("Visakhapatnam Airport", "airport", 17.7212, 83.2245),
        ("Visakhapatnam Junction station", "station", 17.7231, 83.2899),
        ("RK Beach", "place", 17.7142, 83.3237),
        ("Rushikonda Beach", "place", 17.7821, 83.3850),
        ("Kailasagiri", "place", 17.7490, 83.3423),
    ],
}


def km(a_lat, a_lon, b_lat, b_lon):
    p = math.pi / 180
    h = (math.sin((b_lat - a_lat) * p / 2) ** 2
         + math.cos(a_lat * p) * math.cos(b_lat * p) * math.sin((b_lon - a_lon) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(h))


def main():
    props = json.loads((DATA / "properties.json").read_text())
    items = {}
    for key, item in props.items():
        prop = item["property"]
        city = prop["address"]["city"]
        coords = prop.get("coordinates") or {}
        if city not in HUBS or "latitude" not in coords:
            continue
        rows = [{"name": name, "type": kind,
                 "km": round(km(coords["latitude"], coords["longitude"], lat, lon), 1)}
                for name, kind, lat, lon in HUBS[city]]
        items[key] = {"city": city, "hubs": rows}
    out = {"basis": "Great-circle (straight-line) km from listing coordinates to public hub landmarks; "
                    "road distance is typically 20-40% longer.", "items": items}
    (DATA / "hubs.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(f"{len(items)} of {len(props)} listings seeded")


if __name__ == "__main__":
    main()
