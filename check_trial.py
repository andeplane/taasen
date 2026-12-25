#!/usr/bin/env python3
"""Compare a trial of collect_oslo.py with the sale dates already in houses.json.

  python3 check_trial.py oslo/oslo_transfers.json houses.json

Ends with 0 when the two agree, 1 when they do not. Prints counts only.
A later date than the known one is fine (sold since); an earlier or missing one is not.
"""

import json
import sys
from pathlib import Path

ENOUGH = 20   # homes in both
AGREE = 0.95  # share of them that must have the same or a later date
SAME = 0.80   # share that must have the very same date


def compare(result, houses):
    searched = {result["streets"][index] for index in result["searched"]}
    # A trial has the addresses of a few postcodes only; a long street goes on outside them.
    here = {tuple(address[3:5]) for address in result["addresses"]}
    dated = {tuple(row[:2]): row[4] for row in result["transfers"] if row[2] == row[3] == 0}
    street_of = {}
    for node in houses["nodes"]:
        if node["type"] == "Address":
            street_of[node["id"]] = node["street"]
    keys = {edge["to"] for edge in houses["edges"]
            if edge["rel"] == "LOCATED_ON" and street_of.get(edge["from"]) in searched}
    known = {(node["gnr"], node["bnr"]): node["tinglysingsdato"] for node in houses["nodes"]
             if node["type"] == "Property" and node["id"] in keys and node["tinglysingsdato"]
             and not node["seksjonert"] and node["antall_adresser"] == 1
             and (node["gnr"], node["bnr"]) in here}
    same = sum(dated.get(key) == day for key, day in known.items())
    later = sum(dated.get(key, "") > day for key, day in known.items())
    missing = sum(key not in dated for key in known)
    return {"homes": len(known), "same": same, "later": later, "missing": missing,
            "earlier": len(known) - same - later - missing}


def good(count):
    homes = count["homes"]
    return (homes >= ENOUGH and count["same"] + count["later"] >= AGREE * homes
            and count["same"] >= SAME * homes)


def main(argv):
    count = compare(*(json.loads(Path(name).read_text(encoding="utf-8")) for name in argv))
    print("Trial against the dates already known: " + ", ".join(f"{name} {n}" for name, n in count.items()))
    if good(count):
        print("They agree.")
        return 0
    print("They do not agree well enough to go on." if count["homes"] >= ENOUGH
          else "Too few known homes in the trial to tell.")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
