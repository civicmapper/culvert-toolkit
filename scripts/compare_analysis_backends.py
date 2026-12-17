"""Compare two saved capacity runs by culvert and rainfall frequency. Writes CSV to stdout."""

import argparse
import csv
import json
from pathlib import Path
import sys

from pint import UnitRegistry


def measurements(config):
    units = UnitRegistry()
    data = {}
    for point in config["points"]:
        if not point["include"]:
            continue
        uid = str(point["uid"])
        group = str(point["group_id"]) if point.get("group_id") is not None else ""
        for field in ("lng", "lat", "spatial_ref_code"):
            data[uid, group, "", field] = point.get(field)
        shed = point["shed"]
        for field in ("area_sqkm", "avg_slope_pct", "avg_cn", "max_fl"):
            data[uid, group, "", field] = shed[field]
        data[uid, group, "", "max_return_period"] = point["capacity"]["max_return_period"]
        for rain in shed["avg_rainfall"]:
            value = rain["value"]
            if value is not None:
                value = (value * units.parse_expression(rain["units"])).m_as("cm")
            data[uid, group, str(rain["freq"]), "rain_cm"] = value
        for event in point["analytics"]:
            for section in ("peakflow", "overflow"):
                for key, value in (event[section] or {}).items():
                    if key.endswith("_m3s"):
                        data[uid, group, str(event["frequency"]), key] = value
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    baseline, candidate = (measurements(json.loads(p.read_text(encoding="utf-8-sig")))
                           for p in (args.baseline, args.candidate))
    writer = csv.writer(sys.stdout)
    writer.writerow(("uid", "group_id", "frequency", "metric", "baseline", "candidate", "difference",
                     "return_period_changed"))
    for key in sorted(baseline.keys() | candidate.keys(), key=lambda k: tuple(map(str, k))):
        old, new = baseline.get(key), candidate.get(key)
        difference = new - old if isinstance(old, (int, float)) and isinstance(new, (int, float)) else None
        changed = None
        if key[-1] == "max_return_period":
            changed = (float(old) if old is not None else None) != (float(new) if new is not None else None)
        writer.writerow((*key, old, new, difference, changed))


if __name__ == "__main__":
    main()
