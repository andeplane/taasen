#!/usr/bin/env python3
"""Collect the latest registered transfer of every home in Oslo, and every dwelling there is.

DO NOT RUN WITHOUT AN AGREEMENT WITH 1881: their terms forbid systematic extraction. The data was
collected once, on 25 December 2026. Only --dry-run asks nobody anything.

  python3 collect_oslo.py                 # everything; stop and restart it as you like
  python3 collect_oslo.py --dry-run       # what is left to fetch and how long it takes
  python3 collect_oslo.py --postcodes 0880,0855 --limit 5     # a quick trial

  1. Kartverket's two open files for Oslo: every address with its dwellings and the property
     or section each belongs to, and every building with its type
  2. 1881 Eiendomspriser: every home listed in each street, with its latest transfer

Buyers' names are dropped as each response is read. They are never stored or printed.
Everything fetched is kept in oslo/cache/ and never fetched twice. The result, oslo/oslo_transfers.json, has a date for each home. The
whole oslo/ folder is gitignored and is for private use.
"""

import argparse
import csv
import hashlib
import http.client
import io
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from xml.etree import ElementTree

from fetch_house import SALE_SEARCH, UA

FOLDER = Path(__file__).resolve().parent / "oslo"
POSTCODES = [f"{number:04d}" for number in range(1, 1300)]

# Open data, CC BY 4.0, renewed daily. https://kartkatalog.geonorge.no describes both.
OPEN_DATA = "https://nedlasting.geonorge.no/geonorge/Basisdata"
DWELLINGS_FILE = (f"{OPEN_DATA}/MatrikkelenAdresseLeilighetsniva/CSV/"
                  "Basisdata_0301_Oslo_4258_MatrikkelenAdresseLeilighetsniva_CSV.zip")
BUILDINGS_FILE = f"{OPEN_DATA}/MatrikkelenBygning/GML/Basisdata_0301_Oslo_25832_MatrikkelenBygning_GML.zip"

SALE_HEADERS = {**UA, "Referer": "https://www.eiendomspriser.no/", "X-Requested-With": "XMLHttpRequest"}
FIRST_DAY = date(1800, 1, 1)
DATE_FORMAT = "%d.%m.%Y"

MAX_REFUSALS = 3  # refusals in a row before giving up
MAX_WAIT = 900  # seconds; a longer Retry-After ends the run instead
MAX_ATTEMPTS = 4  # tries of a request that fails for another reason
MAX_FAILED_IN_A_ROW = 5
EMPTY_STREETS_ALARM = 25
MAX_MISSING = 0.01  # part of a street's homes that 1881 may announce and not give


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

    def get(self, url, pace, headers=UA, read=json.loads):
        """The answer as read() makes of its bytes. A ValueError from it counts as a refusal."""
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
                    data = read(body)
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


# ---------- 1. addresses, dwellings and buildings ----------


def check_zip(body):
    if not zipfile.is_zipfile(io.BytesIO(body)):
        raise ValueError
    return body


def open_only_file(path):
    """The one file inside a zip, as a stream of bytes."""
    archive = zipfile.ZipFile(path)
    names = [name for name in archive.namelist() if not name.endswith("/")]
    if len(names) != 1:
        raise Stopped(f"{path.name} holds {len(names)} files, not one; its format may have changed.")
    return archive.open(names[0])


def read_buildings(path):
    """{id of a dwelling or other unit: type code of its building}"""
    types, units, kind = {}, [], ""
    for _, element in ElementTree.iterparse(open_only_file(path)):
        name = element.tag.rpartition("}")[2]
        if name == "bruksenhetId":
            units.append(element.text)
        elif name == "bygningstype":
            kind = element.text
        elif name == "Bygning":
            types.update(dict.fromkeys(units, int(kind or 0)))
            units, kind = [], ""
            element.clear()
    return types


def read_dwellings(path, types):
    """Every street address in Oslo, and the units there.

    addresses: [(street, number, postcode, lon, lat, basic statistical area)]
    units: Counter of (address index, gnr, bnr, fnr, snr, building type code). A unit is a
    dwelling, or a shop and the like: the type of its building tells, not its number.
    """
    addresses, units, seen = {}, Counter(), set()
    with open_only_file(path) as raw:
        reader = csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig"), delimiter=";")
        wanted = {"adressetype", "adressenavn", "nummer", "bokstav", "postnummer", "Nord", "Øst", "gardsnummer",
                  "bruksnummer", "festenummer", "seksjonsnummer", "bruksenhetId", "grunnkretsnavn"}
        if not wanted <= set(reader.fieldnames or ()):
            raise Stopped(f"{path.name} lacks {', '.join(sorted(wanted - set(reader.fieldnames or ())))}; "
                          "its format may have changed.")
        for row in reader:
            if row["adressetype"] != "vegadresse":
                continue  # a property without a street address
            place = row["adressenavn"], f"{row['nummer']}{row['bokstav']}", row["postnummer"]
            address = addresses.setdefault(
                place, (len(addresses), float(row["Øst"]), float(row["Nord"]), row["grunnkretsnavn"]))[0]
            unit = row["bruksenhetId"]
            if unit and unit not in seen:  # a unit with two addresses counts at the first
                seen.add(unit)
                numbers = (int(row[name] or 0) for name in
                           ("gardsnummer", "bruksnummer", "festenummer", "seksjonsnummer"))
                units[address, *numbers, types.get(unit, 0)] += 1
    return [(*place, *rest) for place, (_, *rest) in addresses.items()], units


def plain(address):
    """An address without spaces, dots and capitals: "7.Juni Plassen 1" is "7. juni-plassen 1"."""
    return re.sub(r"[^0-9a-zæøåéüöä]", "", address.casefold())


# ---------- 2. transfers ----------


def search_url(street, start="", end=""):
    """The request of sale_transfers_for_street() in fetch_house.py, with dates if given."""
    query = f"{street}, Oslo"
    return SALE_SEARCH + "?" + urllib.parse.urlencode({
        "query": query, "sort": 1, "fromDate": start, "toDate": end,
        "placeFilter": query, "municipalities": ""})


def parse_sales(data, today):
    """Keep what tells homes apart, their type, place and dates. Names go no further than here.

    A row is (gnr, bnr, fnr, snr, date, share number, 1881's id of the home, property type, use,
    kind of transfer, whether it was of a part, number of transfers, address, postcode, lat, lon).
    A flat in a housing co-operative has a share number, and sometimes no property number (0).
    """
    if not isinstance(data, dict) or "Properties" not in data:
        raise Stopped("1881's answer has no Properties list; its format may have changed.")
    if type(data.get("TotalCount")) is not int:
        raise Stopped("1881's answer has no TotalCount; its format may have changed.")
    sales = data["Properties"] or []
    rows, undated = set(), 0
    for sale in sales:
        day = str(sale.get("SortableDate") or "")[:10]
        try:
            valid = "1800" < day <= today and date.fromisoformat(day).isoformat() == day
        except ValueError:
            valid = False
        if not valid or not sale.get("BuildingId"):
            undated += 1
            continue
        point = sale.get("Coordinate") or {}
        share = str(sale.get("ShareNumber") or "")
        home = str(sale["BuildingId"])
        rows.add((*(int(sale.get(name) or 0) for name in ("Gnr", "Bnr", "Fnr", "Snr")), day, share, home,
                  *(str(sale.get(name) or "") for name in ("PropertyType", "Type", "SaleType")),
                  int(bool(sale.get("PartOf"))), int(sale.get("SalesCount") or 0),
                  str(sale.get("Address") or ""), str(sale.get("PostCode") or ""),
                  float(point.get("Lat") or 0), float(point.get("Lon") or 0)))
    return {"rows": rows, "count": len(sales), "total": data["TotalCount"], "undated": undated}


def fetch_street(client, street, pace, today=None):
    """Every home 1881 lists for a street, each with its latest transfer.

    An answer holds at most 500 homes, those with the newest transfers, and "TotalCount" says
    how many there are (seen 2026-12-25). For the rest the search is repeated for the time up to
    the oldest date so far, until as many homes are in as TotalCount announced. A search for a
    period gives each home's latest transfer and number of transfers WITHIN it, so what counts
    is a home's first appearance: nothing newer exists, and its number is of all transfers.
    status: "whole", or "capped" with the number of homes still "missing".
    """
    today = today or date.today().isoformat()
    homes, end, pages, total, undated = {}, None, 0, None, 0
    while True:
        # The last day of a period is left out by 1881, and a period with one end is ignored.
        dates = (FIRST_DAY.strftime(DATE_FORMAT), end.strftime(DATE_FORMAT)) if end else ("", "")
        page = parse_sales(client.get(search_url(street, *dates), pace, SALE_HEADERS), today)
        pages += 1
        if total is None:
            total, undated = page["total"], page["undated"]
        if end and any(row[4] >= end.isoformat() for row in page["rows"]):
            raise Stopped(f"{street}: 1881 ignored the period asked for; its search may have changed.")
        for row in sorted(page["rows"], key=lambda row: row[4], reverse=True):
            homes.setdefault(row[6], row)
        if len(homes) + undated >= total or page["count"] >= page["total"] or not page["rows"]:
            break
        oldest = date.fromisoformat(min(row[4] for row in page["rows"])) + timedelta(days=1)
        end = oldest if end is None or oldest < end else end - timedelta(days=1)
    missing = max(0, total - len(homes) - undated)
    return {"street": street, "fetched": today, "count": total, "pages": pages,
            "status": "capped" if missing else "whole", "missing": missing,
            "undated": undated, "rows": sorted(homes.values())}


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
        self.files = {folder / "cache" / "kartverket" / url.rpartition("/")[2]: url
                      for url in (DWELLINGS_FILE, BUILDINGS_FILE)}
        self._registers = None

    def collect_registers(self):
        for path, url in self.files.items():
            if not path.exists():
                print(f"fetching {path.name}", flush=True)
                try:
                    body = self.client.get(url, 1, read=check_zip)
                except Failed as error:
                    raise Stopped(f"{error}.") from None
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_suffix(".tmp")
                temporary.write_bytes(body)
                temporary.replace(path)

    def registers(self):
        """(addresses, units) as read_dwellings() returns them."""
        if self._registers is None:
            dwellings, buildings = self.files
            self._registers = read_dwellings(dwellings, read_buildings(buildings))
        return self._registers

    def results(self):
        return [load(path) for path in sorted((self.folder / "cache" / "streets").glob("*.json"))]

    def streets(self):
        """The streets to search: those with an address in the chosen postcodes, up to --limit."""
        chosen = set(self.args.postcodes)
        names = sorted({address[0] for address in self.registers()[0] if address[2] in chosen})
        return names[:self.args.limit]

    def collect_streets(self, names):
        missing = [name for name in names if not street_file(self.folder, name).exists()]
        done = self.results()
        progress = Progress("streets", len(missing), self.client)
        homes = failed_in_a_row = 0
        failed = []
        fresh = []
        for name in missing:
            try:
                result = fetch_street(self.client, name, self.args.pace)
            except Failed as error:
                failed.append(name)
                failed_in_a_row += 1
                if failed_in_a_row >= MAX_FAILED_IN_A_ROW:
                    raise Stopped(f"{failed_in_a_row} streets in a row failed (last: {error}).") from None
                progress.step(f"{name} failed")
                continue
            failed_in_a_row = 0
            save(street_file(self.folder, name), result)
            fresh.append(result)
            homes += len(result["rows"])
            if not homes and not done and len(fresh) >= EMPTY_STREETS_ALARM:
                for earlier in fresh:  # do not remember these as streets without transfers
                    street_file(self.folder, earlier["street"]).unlink(missing_ok=True)
                raise Stopped(f"The first {len(fresh)} streets gave no transfers at all, so the search "
                              "probably no longer answers as it did.")
            progress.step(f"{homes} homes")
        return failed

    def plan(self):
        """What is left to fetch, without fetching it."""
        if not all(path.exists() for path in self.files):
            streets = min(2534, self.args.limit or 2534)
            lines = ["Kartverket's files are not in yet, so the streets are not known (2,534 in December 2026)"]
        else:
            names = self.streets()
            streets = sum(not street_file(self.folder, name).exists() for name in names)
            lines = [f"streets left: {streets} of {len(names)}"]
        # All 2,534 streets took about 2,900 requests: 500 homes come in one.
        lines.append(f"at least {duration(streets * 1.15 * self.args.pace)} at this pace")
        return "\n".join(lines)

    def write(self):
        """Join the cache into oslo_transfers.json. Returns the lines of a summary."""
        addresses, units = self.registers()
        names = sorted({address[0] for address in addresses})
        number = {name: index for index, name in enumerate(names)}
        places = {plain(f"{address[0]} {address[1]}"): index for index, address in enumerate(addresses)}
        results = [r for r in self.results() if r["street"] in number]
        # A home or two short in a long street changes nothing; leaving the street out would.
        usable = [r for r in results if r["missing"] <= MAX_MISSING * r["count"]]
        short = {r["street"]: r["missing"] for r in usable if r["missing"]}
        capped = {r["street"]: r["missing"] for r in results if r not in usable}
        homes, unplaced, listed_before = [], 0, set()
        for result in usable:
            for gnr, bnr, fnr, snr, day, share, home, kind, use, sale, part, count, address, *_ in result["rows"]:
                if gnr:  # without a property number the id is unique only within its street
                    if home in listed_before:
                        continue
                    listed_before.add(home)
                place = places.get(plain(address))
                unplaced += place is None
                homes.append([number[result["street"]], place, gnr, bnr, fnr, snr, share, day,
                              kind, use, sale, part, count])
        days = sorted(r["fetched"] for r in usable)
        meta = {
            "format": "oslo-transfers-v3",
            "generated": days[-1] if days else None,
            "first_fetched": days[0] if days else None,
            "scope": "all Oslo" if len(usable) == len(names) else f"{len(usable)} streets",
            "sources": {"dwellings": DWELLINGS_FILE, "buildings": BUILDINGS_FILE, "transfers": SALE_SEARCH},
            "columns": {
                "addresses": ["street", "number", "postcode", "lon", "lat", "basic statistical area"],
                "units": ["address", "gnr", "bnr", "fnr", "snr", "building type", "count"],
                "homes": ["street", "address", "gnr", "bnr", "fnr", "snr", "share", "date", "property type",
                          "use", "kind of transfer", "of a part", "transfers"]},
            "homes_missing": short,
            "streets_left_out": capped,
            "privacy": "A transfer date for each home; for private/local use. Holds no names.",
        }
        save(self.folder / "oslo_transfers.json", {
            "meta": meta, "streets": names, "searched": sorted(number[r["street"]] for r in usable),
            "addresses": [[number[a[0]], *a[1:]] for a in addresses],
            "units": [[*key, count] for key, count in sorted(units.items())],
            "homes": sorted(homes, key=lambda row: [str(value) for value in row]),
        })
        lines = [f"{meta['scope']}: {len(addresses)} addresses in {len(names)} streets, {len(usable)} searched",
                 f"{sum(units.values())} dwellings and other units, {len(homes)} homes with a transfer, of which "
                 f"{sum(bool(home[5]) for home in homes)} sections and {sum(bool(home[6]) for home in homes)} "
                 "co-op shares"]
        if unplaced:
            lines.append(f"{unplaced} homes at an address Kartverket does not have")
        if short:
            lines.append(f"{sum(short.values())} homes announced by 1881 but not given, in {len(short)} streets")
        if capped:
            lines.append(f"WARNING: {len(capped)} streets left out, because 1881 announced more homes than it "
                         f"gave: {', '.join(f'{name} ({missing})' for name, missing in list(capped.items())[:20])}")
        if days and (date.fromisoformat(days[-1]) - date.fromisoformat(days[0])).days > 60:
            lines.append(f"WARNING: streets were fetched from {days[0]} to {days[-1]}; the oldest miss "
                         "newer transfers")
        return lines

    def run(self):
        self.collect_registers()
        return self.collect_streets(self.streets())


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
    parser.add_argument("--limit", type=int, metavar="N", help="search only the first N streets")
    parser.add_argument("--postcodes", type=postcode_list, default=POSTCODES, metavar="LIST",
                        help="only these, such as 0880,0850-0855")
    parser.add_argument("--dry-run", action="store_true", help="show what is left to fetch, and stop")
    parser.add_argument("--pace", type=positive, default=1.0, metavar="S",
                        help="seconds between requests to 1881 (default 1)")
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
