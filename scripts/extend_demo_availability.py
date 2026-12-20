"""Extend demo nightly inventory/rates without replacing any existing records.

PYTHONPATH=. .venv/bin/python scripts/extend_demo_availability.py --through 2027-02-28
Prices and stock follow each room's most common existing pattern per weekday.
This is synthetic demo inventory, not live hotel availability.
"""
from __future__ import annotations
import argparse
from collections import Counter
from datetime import date, timedelta
import json
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / 'app' / 'data' / 'availability.json'


def extend(data: dict, through: date) -> int:
    added = 0
    for room_id, days in data.items():
        if not days:
            raise ValueError(f'No seed pattern for {room_id}')
        patterns = {}
        for weekday in range(7):
            values = [(v['available'], v['rooms_left'], v['rate'])
                      for d, v in days.items() if date.fromisoformat(d).weekday() == weekday]
            if not values:
                raise ValueError(f'No weekday {weekday} seed for {room_id}')
            patterns[weekday] = Counter(values).most_common(1)[0][0]
        current = date.fromisoformat(max(days)) + timedelta(days=1)
        while current <= through:
            available, rooms_left, rate = patterns[current.weekday()]
            days[current.isoformat()] = {'available': available, 'rooms_left': rooms_left, 'rate': rate}
            added += 1
            current += timedelta(days=1)
    return added


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--through', type=date.fromisoformat, required=True)
    args = parser.parse_args()
    data = json.loads(DATA.read_text())
    added = extend(data, args.through)
    if added:
        DATA.write_text(json.dumps(data, indent=1) + '\n')
    print(f'Added {added} nightly records across {len(data)} rooms, through {args.through}')


if __name__ == '__main__':
    main()
