#!/usr/bin/env python3
"""Collect the latest registered transfer date of every home in Oslo.

  python3 collect_oslo.py                 # everything; stop and restart it as you like
  python3 collect_oslo.py --dry-run       # what is left to fetch and how long it takes
  python3 collect_oslo.py --postcodes 0880,0855 --limit 5     # a quick trial
  python3 collect_oslo.py --types         # also building types (many more requests)

The all-Oslo version of fetch_house.py and sync_dataset.py, with the same sources:
  1. Geonorge: every address in Oslo, postcode by postcode
  2. 1881 Eiendomspriser: the transfers of each street
  3. Eiendomsregisteret (--types): building type of undivided one-address properties

Buyers' names are dropped as each response is read. They are never stored or printed.
Everything fetched is kept in oslo/cache/ and never fetched twice; delete that folder to
start afresh. The result, oslo/oslo_transfers.json, has a date for each property. The
whole oslo/ folder is gitignored and is for private use.
"""

import argparse
import hashlib
import http.client
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from fetch_house import GEONORGE, KOMMUNE, REG, SALE_SEARCH, UA, _klasse
from sync_dataset import natural_key

FOLDER = Path(__file__).resolve().parent / "oslo"
POSTCODES = [f"{number:04d}" for number in range(1, 1300)]
PAGE_SIZE = 1000
GEONORGE_CAP = 10_000  # the search never returns more than this for one query

SALE_HEADERS = {**UA, "Referer": "https://www.eiendomspriser.no/", "X-Requested-With": "XMLHttpRequest"}
# How 1881 wants fromDate/toDate is not documented; each is tried until the answer obeys it.
DATE_FORMATS = ("%d.%m.%Y", "%Y-%m-%d")

MAX_REFUSALS = 3  # refusals in a row before giving up
MAX_WAIT = 900  # seconds; a longer Retry-After ends the run instead
MAX_ATTEMPTS = 4  # tries of a request that fails for another reason
MAX_FAILED_IN_A_ROW = 5
EMPTY_STREETS_ALARM = 25
ROUND = 50  # a response of 50, 100, 150 ... records is checked for a cap
MAX_UNITS_IN_ONE_HOME = 2  # as in the page's build_data.py


class Stopped(Exception):
    """The run cannot or should not go on. What is cached stays."""


class Failed(Exception):
    """One request failed for good."""


class Client:
    """One request at a time, at a steady pace, and polite when told to wait."""

    def __init__(self, opener=urllib.request.urlopen, sleep=time.sleep, clock=time.monotonic, say=print):
        self.opener, self.sleep, self.clock, self.say = opener, sleep, clock, say
        self.last = None
        self.requests = self.refusals = 0

    def get(self, url, pace, headers=UA):
        host = urllib.parse.urlsplit(url).netloc
        attempt = 0
        while True:
            if self.last is not None:
                self.sleep(max(0, self.last + pace - self.clock()))
            self.last = self.clock()
            self.requests += 1
            wait = None
            try:
                with self.opener(urllib.request.Request(url, headers=headers), timeout=30) as response:
                    body = response.read()
                try:
                    data = json.loads(body)
                except ValueError:
                    reason = "a page instead of data"  # as a block or a robot check would be
                else:
                    self.refusals = 0
                    return data
            except urllib.error.HTTPError as error:
                wait = retry_after(error.headers)
                if error.code in (403, 429) or (error.code == 503 and wait is not None):
                    reason = f"HTTP {error.code}"
                elif error.code < 500:
                    raise Failed(f"{host} answered HTTP {error.code}") from None
                else:
                    attempt = self.failed(attempt, f"{host} answered HTTP {error.code}")
                    continue
            except (OSError, http.client.HTTPException) as error:  # no connection, timeout, cut off
                attempt = self.failed(attempt, f"no answer from {host} ({error})")
                continue
            self.refuse(host, reason, wait)

    def failed(self, attempt, message):
        if attempt + 1 >= MAX_ATTEMPTS:
            raise Failed(message)
        self.sleep(2 ** (attempt + 1))
        return attempt + 1

    def refuse(self, host, reason, wait):
        self.refusals += 1
        if self.refusals >= MAX_REFUSALS:
            raise Stopped(f"{host} refused {self.refusals} times in a row (last: {reason}). Stopping, so as not "
                          "to press it. Wait some hours, then run again, perhaps with a larger --pace.")
        if wait is not None and wait > MAX_WAIT:
            raise Stopped(f"{host} asks us to wait {wait / 60:.0f} minutes ({reason}). Run again after that.")
        wait = 30 * 2 ** (self.refusals - 1) if wait is None else wait
        self.say(f"{host} refused ({reason}); waiting {wait:.0f} s")
        self.sleep(wait)


def retry_after(headers):
    """Seconds asked for by a Retry-After header (a number or a date), or None."""
    value = (headers.get("Retry-After") or "").strip() if headers else ""
    if value.isdigit():
        return int(value)
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0, (moment - datetime.now(timezone.utc)).total_seconds())


# ---------- cache ----------


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    temporary.replace(path)


def load(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def street_file(folder, street):
    plain = re.sub(r"[^a-z0-9]+", "-", street.casefold().translate(
        str.maketrans({"å": "aa", "ø": "oe", "æ": "ae"}))).strip("-")
    return folder / "cache" / "streets" / f"{plain}-{hashlib.sha1(street.encode()).hexdigest()[:8]}.json"


# ---------- 1. addresses ----------


def address_url(postcode, page):
    return GEONORGE + "?" + urllib.parse.urlencode({
        "postnummer": postcode, "kommunenummer": KOMMUNE, "treffPerSide": PAGE_SIZE, "side": page})


def fetch_postcode(client, postcode, pace):
    """All addresses of a postcode. Raises if the answer is cut short in any way."""
    rows, page, total = [], 0, None
    while total is None or len(rows) < total:
        data = client.get(address_url(postcode, page), pace)
        try:
            total, found = int(data["metadata"]["totaltAntallTreff"]), data["adresser"]
        except (KeyError, TypeError, ValueError):
            raise Stopped(f"Geonorge's answer for {postcode} has no total or no addresses; "
                          "its format may have changed.") from None
        if total >= GEONORGE_CAP:
            raise Stopped(f"Postcode {postcode} has {total} hits, at or over the search's limit of "
                          f"{GEONORGE_CAP}: the rest would be missing.")
        if not found and len(rows) < total:
            raise Stopped(f"Postcode {postcode}: Geonorge announced {total} addresses but sent {len(rows)}.")
        rows += found
        page += 1
    if len(rows) != total:
        raise Stopped(f"Postcode {postcode}: Geonorge announced {total} addresses but sent {len(rows)}.")
    out, skipped, seen = [], 0, set()
    for row in rows:
        if row.get("postnummer") != postcode or row.get("kommunenummer", KOMMUNE) != KOMMUNE:
            raise Stopped(f"Postcode {postcode}: Geonorge sent an address outside it; the filter was ignored.")
        point = row.get("representasjonspunkt") or {}
        if not row.get("adressenavn") or row.get("nummer") is None or point.get("lat") is None:
            skipped += 1  # an address without a street (matrikkeladresse) or a position
            continue
        units = row.get("bruksenhetsnummer")
        parsed = (row["adressenavn"], f"{row['nummer']}{row.get('bokstav') or ''}",
                  int(row["gardsnummer"]), int(row["bruksnummer"]), int(row.get("festenummer") or 0),
                  int(row.get("undernummer") or 0), point["lon"], point["lat"],
                  len([u for u in units if u]) if isinstance(units, list) else None)
        if parsed not in seen:
            seen.add(parsed)
            out.append(parsed)
    out.sort(key=lambda row: (row[0], natural_key(row[1]), row[2:6]))
    return {"rows": out, "skipped": skipped, "repeated": total - skipped - len(out)}


# ---------- 2. transfers ----------


def search_url(street, start="", end=""):
    """The request of sale_transfers_for_street() in fetch_house.py, with dates if given."""
    query = f"{street}, Oslo"
    return SALE_SEARCH + "?" + urllib.parse.urlencode({
        "query": query, "sort": 1, "fromDate": start, "toDate": end,
        "placeFilter": query, "municipalities": ""})


def parse_sales(data, today):
    """Keep only property number and date of each record. Names go no further than here."""
    if not isinstance(data, dict) or "Properties" not in data:
        raise Stopped("1881's answer has no Properties list; its format may have changed.")
    sales = data["Properties"] or []
    rows, unmapped, undated = set(), 0, 0
    for sale in sales:
        if sale.get("Gnr") in (None, "") or sale.get("Bnr") in (None, ""):
            unmapped += 1  # among others shares in housing co-operatives
            continue
        day = str(sale.get("SortableDate") or "")[:10]
        try:
            valid = "1800" < day <= today and date.fromisoformat(day).isoformat() == day
        except ValueError:
            valid = False
        if not valid:
            undated += 1
            continue
        rows.add((*(int(sale.get(name) or 0) for name in ("Gnr", "Bnr", "Fnr", "Snr")), day))
    totals = [value for name, value in data.items()
              if type(value) is int and re.search(r"total|count|hits|antall", name, re.IGNORECASE)]
    return {"rows": rows, "count": len(sales), "total": max(totals, default=None),
            "unmapped": unmapped, "undated": undated}


def looks_capped(page, caps, trust_total):
    return (trust_total and page["total"] is not None and page["total"] > page["count"]
            or page["count"] in caps
            or page["count"] >= ROUND and page["count"] % ROUND == 0)


class Ignored(Exception):
    """The date limits had no or the wrong effect."""


def fetch_street(client, street, pace, caps=(), trust_total=True, today=None):
    """All transfers 1881 lists for a street.

    If the answer looks cut off, the search is repeated for shorter periods and the parts are
    joined. status: "whole", "split" (it was cut off, and the parts filled it) or "capped"
    (it seems cut off and splitting did not help, so records may be missing).

    A number in the answer that is larger than its list of records may be the true total, or
    something else (a page size, say). It is something else if searching by period finds no
    more records; "odd_total" tells of that.
    """
    today = today or date.today().isoformat()

    def fetch(start=None, end=None, form=None):
        dates = [day.strftime(form) if day else "" for day in (start, end)]
        return parse_sales(client.get(search_url(street, *dates), pace, SALE_HEADERS), today)

    def split(page, start, end, form, trust):
        """All records of a period whose own answer looks cut off."""
        days = sorted(row[4] for row in page["rows"])
        if not days:
            raise Ignored
        middle = date.fromisoformat(days[len(days) // 2])
        if days[-1] == middle.isoformat():
            middle -= timedelta(days=1)
        if start and middle < start:
            raise Ignored  # a single day that is still cut off
        rows, count = set(), 0
        for first, last in ((start, middle), (middle + timedelta(days=1), end)):
            part = fetch(first, last, form)
            if any(first and row[4] < first.isoformat() or last and row[4] > last.isoformat()
                   for row in part["rows"]):
                raise Ignored
            if looks_capped(part, caps, trust):
                more, number = split(part, first, last, form, trust)
            else:
                more, number = part["rows"], part["count"]
            rows |= more
            count += number
        if not page["rows"] <= rows:
            raise Ignored
        return rows, count

    page = fetch()
    rows, status, odd_total = page["rows"], "whole", False
    suspect = looks_capped(page, caps, trust_total)
    if suspect:
        status = "capped"
        larger = trust_total and page["total"] is not None and page["total"] > page["count"]
        for trust, form in [(t, f) for t in ((True, False) if larger else (False,)) for f in DATE_FORMATS]:
            try:
                rows, count = split(page, None, None, form, trust)
            except Ignored:
                continue
            # Records without a date fall out of a search by date; they are no sign of a cap.
            count += page["undated"] + page["unmapped"]
            if len(rows) == len(page["rows"]):
                status, odd_total = "whole", larger
            elif not larger or count >= page["total"]:
                status = "split"
            break
        if status == "capped":
            rows = page["rows"]
    return {"street": street, "fetched": today, "count": page["count"], "status": status,
            "checked": suspect, "odd_total": odd_total, "unmapped": page["unmapped"],
            "undated": page["undated"], "rows": sorted(rows)}


def at_the_maximum(results, caps):
    """Streets with the largest answer of all, if several share it or it is a known cap.

    That is how a cap that is no round number shows. Streets already checked are left out.
    """
    largest = max((result["count"] for result in results), default=0)
    same = [r for r in results if r["count"] == largest and r["status"] == "whole"]
    if largest < 10 or len(same) < 3 and largest not in caps:
        return []
    return [r["street"] for r in same if not r["checked"]]


# ---------- 3. building types ----------


def property_type(client, gnr, bnr, pace):
    """Dwelling class and whether the property is divided, as property_facts() finds them.

    property_facts() turns a failed building request into "Ukjent/annet". Here a failure must
    stay a failure, so the two requests are made again with the polite client.
    """
    try:
        unit = client.get(f"{REG}/matrikkelenhet/{KOMMUNE}/{gnr}/{bnr}", pace)
        if "matrikkelenhetId" not in unit:
            raise Stopped("Eiendomsregisteret's answer has no matrikkelenhetId; its format may have changed.")
        buildings = client.get(f"{REG}/bygningerForMatrikkelenhet/{unit['matrikkelenhetId']}", pace)
    except Failed as error:
        if "HTTP 4" in str(error):  # the register does not know it
            return {"type": None, "sectioned": None}
        raise
    kinds = [building.get("type") for building in buildings if building.get("type")]
    kind = _klasse(kinds)
    if kind == "Annet bolig" and any(k.startswith("124") for k in kinds):
        kind = "Tomannsbolig"  # 124: a house for two households, which _klasse() passes over
    return {"type": kind, "sectioned": unit.get("isSeksjonert")}


def types_wanted(addresses, results):
    """Undivided properties with one address and a transfer: the only ones whose type decides."""
    here = Counter(address[3:6] for address in addresses)
    units = {address[3:6]: address[8] or 0 for address in addresses}
    dated, divided = set(), set()
    for result in results:
        for gnr, bnr, fnr, snr, _ in result["rows"]:
            (divided if snr else dated).add((gnr, bnr, fnr))
    # The register is asked by gnr/bnr, which for a leasehold plot is the landowner's property.
    return sorted(key for key in dated - divided
                  if here[key] == 1 and units[key] <= MAX_UNITS_IN_ONE_HOME and not key[2])


def read_types(path):
    types = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                types[tuple(row["key"])] = {"type": row["type"], "sectioned": row["sectioned"]}
            except ValueError:
                continue  # a line cut off when the run was stopped
    return types


# ---------- the run ----------


def duration(seconds):
    minutes = round(seconds / 60)
    return f"{minutes // 60} h {minutes % 60:02d} min" if minutes >= 60 else f"{minutes} min"


class Progress:
    def __init__(self, label, total, client):
        self.label, self.total, self.client = label, total, client
        self.done, self.start = 0, client.clock()
        self.live = sys.stdout.isatty()

    def step(self, detail):
        self.done += 1
        left = (self.client.clock() - self.start) / self.done * (self.total - self.done)
        line = f"{self.label} {self.done}/{self.total} · {detail} · {duration(left)} left"
        if self.live:
            print(f"\r\033[K{line}", end="\n" if self.done == self.total else "", flush=True)
        elif self.done % 50 == 0 or self.done == self.total:
            print(line, flush=True)


class Collection:
    def __init__(self, folder, client, args):
        self.folder, self.client, self.args = folder, client, args
        self.types_file = folder / "cache" / "types.jsonl"

    def address_file(self, postcode):
        return self.folder / "cache" / "addresses" / f"{postcode}.json"

    def addresses(self):
        """(street, number, postcode, gnr, bnr, fnr, lon, lat, units) of every cached address."""
        out = {}
        for path in sorted((self.folder / "cache" / "addresses").glob("*.json")):
            for street, nr, gnr, bnr, fnr, _, lon, lat, units in load(path)["rows"]:
                # Buildings that share an address on one property (undernummer) are one address.
                key = street, nr, path.stem, gnr, bnr, fnr
                if key in out:
                    lon, lat, before = out[key]
                    units = None if units is None and before is None else (units or 0) + (before or 0)
                out[key] = lon, lat, units
        return [(*key, *value) for key, value in sorted(
            out.items(), key=lambda item: (item[0][0], natural_key(item[0][1]), item[0][2:]))]

    def results(self):
        return [load(path) for path in sorted((self.folder / "cache" / "streets").glob("*.json"))]

    def collect_addresses(self):
        missing = [code for code in self.args.postcodes if not self.address_file(code).exists()]
        progress, found = Progress("postcodes", len(missing), self.client), 0
        for postcode in missing:
            try:
                result = fetch_postcode(self.client, postcode, self.args.kartverket_pace)
            except Failed as error:
                raise Stopped(f"Postcode {postcode}: {error}.") from None
            save(self.address_file(postcode), result)
            found += len(result["rows"])
            progress.step(f"{found} addresses")

    def streets(self):
        """The streets to search: those with an address in the chosen postcodes, up to --limit."""
        chosen = set(self.args.postcodes)
        names = sorted({address[0] for address in self.addresses() if address[2] in chosen})
        return names[:self.args.limit]

    def collect_streets(self, names):
        missing = [name for name in names if not street_file(self.folder, name).exists()]
        done = self.results()
        caps = {result["count"] for result in done if result["status"] != "whole"}
        progress = Progress("streets", len(missing), self.client)
        records = failed_in_a_row = 0
        failed = []
        empty = all(not result["count"] for result in done)
        for name in missing:
            try:
                odd = sum(earlier["odd_total"] for earlier in done)
                result = fetch_street(self.client, name, self.args.pace, caps, trust_total=odd < 3)
            except Failed as error:
                failed.append(name)
                failed_in_a_row += 1
                if failed_in_a_row >= MAX_FAILED_IN_A_ROW:
                    raise Stopped(f"{failed_in_a_row} streets in a row failed (last: {error}).") from None
                progress.step(f"{name} failed")
                continue
            failed_in_a_row = 0
            if result["status"] != "whole":
                caps.add(result["count"])
            save(street_file(self.folder, name), result)
            done.append(result)
            records += len(result["rows"])
            empty = empty and not result["count"]
            if empty and len(done) >= EMPTY_STREETS_ALARM:
                for earlier in done:  # do not remember these as streets without transfers
                    street_file(self.folder, earlier["street"]).unlink(missing_ok=True)
                raise Stopped(f"The first {len(done)} streets gave no transfers at all, so the search "
                              "probably no longer answers as it did.")
            progress.step(f"{records} transfers")
        again = at_the_maximum(done, caps)
        if again:
            print(f"{len(again)} streets have the same number of records, the most of any: "
                  "checking whether that is a limit")
        for name in again:
            size = max(result["count"] for result in done)
            try:
                result = fetch_street(self.client, name, self.args.pace, caps | {size})
            except Failed as error:
                raise Stopped(f"{name}: {error}.") from None
            save(street_file(self.folder, name), result)
        return failed

    def collect_types(self):
        known = read_types(self.types_file)
        missing = [key for key in types_wanted(self.addresses(), self.results()) if key not in known]
        progress, failed_in_a_row = Progress("building types", len(missing), self.client), 0
        self.types_file.parent.mkdir(parents=True, exist_ok=True)
        with self.types_file.open("a", encoding="utf-8") as out:
            if missing and out.tell():
                out.write("\n")  # in case the last line was cut off
            for key in missing:
                try:
                    kind = property_type(self.client, key[0], key[1], self.args.kartverket_pace)
                except Failed as error:
                    failed_in_a_row += 1
                    if failed_in_a_row >= MAX_FAILED_IN_A_ROW:
                        raise Stopped(f"{failed_in_a_row} properties in a row failed (last: {error}).") from None
                    continue
                failed_in_a_row = 0
                out.write(json.dumps({"key": key, **kind}, ensure_ascii=False) + "\n")
                out.flush()
                progress.step(f"{len(known) + progress.done} known")

    def plan(self):
        """What is left to fetch, without fetching it."""
        codes = [code for code in self.args.postcodes if not self.address_file(code).exists()]
        lines = [f"postcodes left: {len(codes)} of {len(self.args.postcodes)}"]
        seconds = len(codes) * self.args.kartverket_pace
        if codes:
            lines.append("streets left: not known until the addresses are in (Oslo has about 2,500)")
            seconds += min(2500, self.args.limit or 2500) * self.args.pace
        else:
            names = self.streets()
            left = [name for name in names if not street_file(self.folder, name).exists()]
            lines.append(f"streets left: {len(left)} of {len(names)}")
            seconds += len(left) * self.args.pace
        if self.args.types:
            wanted = types_wanted(self.addresses(), self.results())
            left = [key for key in wanted if key not in read_types(self.types_file)]
            lines.append(f"building types left: {len(left)} properties known so far, two requests each")
            seconds += 2 * len(left) * self.args.kartverket_pace
        lines.append(f"at least {duration(seconds)} at this pace")
        return "\n".join(lines)

    def write(self):
        """Join the cache into oslo_transfers.json. Returns the lines of a summary."""
        addresses, results = self.addresses(), self.results()
        names = sorted({address[0] for address in addresses})
        number = {name: index for index, name in enumerate(names)}
        on_street = {(address[0], address[3:6]) for address in addresses}
        usable = [r for r in results if r["status"] != "capped" and r["street"] in number]
        capped = sorted(r["street"] for r in results if r["status"] == "capped")
        newest, seen, dates, elsewhere = {}, defaultdict(set), defaultdict(set), 0
        for result in usable:
            for gnr, bnr, fnr, snr, day in result["rows"]:
                if (result["street"], (gnr, bnr, fnr)) not in on_street:
                    elsewhere += 1  # not at an address in the street that was searched
                    continue
                key = gnr, bnr, fnr, snr
                newest[key] = max(day, newest.get(key, ""))
                seen[key].add(number[result["street"]])
                dates[key].add(day)
        whole_city = (len(usable) == len(names)
                      and all(self.address_file(code).exists() for code in POSTCODES))
        days = sorted(r["fetched"] for r in usable)
        counted = Counter(min(key[3], 1) for key in newest)
        types = read_types(self.types_file)
        meta = {
            "format": "oslo-transfers-v1",
            "generated": days[-1] if days else None,
            "first_fetched": days[0] if days else None,
            "scope": "all Oslo" if whole_city else f"{len(usable)} streets",
            "sources": {"addresses": GEONORGE, "latest_transfer": SALE_SEARCH, "types": REG},
            "counts": {"addresses": len(addresses), "streets": len(names), "streets_searched": len(usable),
                       "whole_properties_dated": counted[0], "sections_dated": counted[1],
                       "records_outside_the_street": elsewhere,
                       "records_without_property_number": sum(r["unmapped"] for r in usable),
                       "records_without_date": sum(r["undated"] for r in usable),
                       "properties_with_type": len(types)},
            "capped_streets": capped,
            "privacy": "A transfer date for each property; for private/local use. Holds no names.",
        }
        save(self.folder / "oslo_transfers.json", {
            "meta": meta, "streets": names,
            "searched": sorted(number[r["street"]] for r in usable),
            "addresses": [[number[a[0]], *a[1:]] for a in addresses],
            "transfers": [[*key, newest[key], sorted(seen[key])] for key in sorted(newest)],
            "types": {"/".join(map(str, key)): value for key, value in sorted(types.items()) if value["type"]},
        })
        lines = [f"{meta['scope']}: {len(addresses)} addresses in {len(names)} streets, {len(usable)} searched",
                 f"latest transfer known for {counted[0]} whole properties and {counted[1]} sections"]
        split = [r for r in results if r["status"] == "split"]
        if split:
            lines.append(f"1881 cut off its answer for {len(split)} streets (at "
                         f"{', '.join(map(str, sorted({r['count'] for r in split})))} records); "
                         "they were fetched again in shorter periods")
        if capped:
            lines.append(f"WARNING: {len(capped)} streets left out: their answers seem cut off and shorter "
                         f"periods did not help, so old transfers may be missing: {', '.join(capped[:20])}")
        if elsewhere:
            lines.append(f"{elsewhere} records skipped: not at an address in the street searched")
        odd = sum(r["odd_total"] for r in results)
        if odd:
            lines.append(f"{odd} answers held a number larger than their records, but searching by period "
                         "found no more")
        several = sum(len(group) > 1 for group in dates.values())
        if several:
            lines.append(f"{several} homes had more than one transfer listed; the latest is used")
        if addresses and all(a[8] is None for a in addresses):
            lines.append("WARNING: Geonorge gave no dwelling numbers, so small co-op blocks with one address "
                         "cannot be left out without --types")
        if days and (date.fromisoformat(days[-1]) - date.fromisoformat(days[0])).days > 60:
            lines.append(f"WARNING: streets were fetched from {days[0]} to {days[-1]}; the oldest miss "
                         "newer transfers. Delete oslo/cache/streets to fetch them again")
        return lines

    def run(self):
        self.collect_addresses()
        failed = self.collect_streets(self.streets())
        if self.args.types:
            self.collect_types()
        return failed


def postcode_list(text):
    codes = []
    for part in text.split(","):
        first, _, last = part.strip().partition("-")
        codes += [f"{number:04d}" for number in range(int(first), int(last or first) + 1)]
    if not codes or not set(codes) <= set(POSTCODES):
        raise argparse.ArgumentTypeError("Oslo's postcodes are 0001 to 1299")
    return codes


def positive(text):
    value = float(text)
    if not value > 0:
        raise argparse.ArgumentTypeError("must be above 0")
    return value


def main(argv=None, client=None, folder=FOLDER):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--types", action="store_true", help="also fetch building types")
    parser.add_argument("--limit", type=int, metavar="N", help="search only the first N streets")
    parser.add_argument("--postcodes", type=postcode_list, default=POSTCODES, metavar="LIST",
                        help="only these, such as 0880,0850-0855")
    parser.add_argument("--dry-run", action="store_true", help="show what is left to fetch, and stop")
    parser.add_argument("--pace", type=positive, default=1.0, metavar="S",
                        help="seconds between requests to 1881 (default 1)")
    parser.add_argument("--kartverket-pace", type=positive, default=0.5, metavar="S",
                        help="seconds between requests to Kartverket (default 0.5)")
    args = parser.parse_args(argv)
    collection = Collection(folder, client or Client(), args)
    if args.dry_run:
        print(collection.plan())
        return 0
    status, failed = 0, []
    try:
        failed = collection.run()
    except Stopped as stop:
        print(f"\nStopped: {stop}\nWhat was fetched is kept; the same command goes on from here.", file=sys.stderr)
        status = 2
    except KeyboardInterrupt:
        print("\nStopped. The same command goes on from here.", file=sys.stderr)
        status = 130
    if collection.results():
        print("\n".join(collection.write()))
        print(f"wrote {folder / 'oslo_transfers.json'}")
    if failed:
        print(f"{len(failed)} streets failed; run again to retry: {', '.join(failed[:20])}", file=sys.stderr)
        status = status or 1
    return status


if __name__ == "__main__":
    sys.exit(main())
