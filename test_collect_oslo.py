"""Tests for collect_oslo.py. Nothing here touches the network: a small stand-in answers as the
live services did on 2026-12-25, with invented values. Run: python3 -m unittest test_collect_oslo"""

import contextlib
import io
import json
import tempfile
import unittest
import urllib.error
import urllib.parse
import zipfile
from datetime import datetime
from pathlib import Path
from unittest import mock

import collect_oslo as c
import fetch_house

NAME = "Kari Oppdiktet"
COLUMNS = ("kommunenummer;adressetype;adressenavn;nummer;bokstav;gardsnummer;bruksnummer;festenummer;"
           "seksjonsnummer;bruksenhetId;bruksenhetsnummerTekst;Nord;Øst;postnummer;grunnkretsnavn").split(";")


def unit(street, nr, post, gnr, bnr, snr="", number=None, letter="", kind="vegadresse"):
    """A line of Kartverket's address file. number is the id of the unit."""
    return dict(zip(COLUMNS, ("0301", kind, street, nr, letter, gnr, bnr, "", snr, number or "", "H0101",
                              59.95, 10.75, post, "Dalen rode 2")))


def zipped(name, text):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("folder/" + name, text)
    return out.getvalue()


def address_file(lines):
    rows = [COLUMNS] + [[line[column] for column in COLUMNS] for line in lines]
    return zipped("a.csv", "\ufeff" + "\r\n".join(";".join(map(str, row)) for row in rows))


def building_file(buildings):
    """buildings: [(type code, [unit ids])]"""
    space = 'xmlns:app="http://skjema.geonorge.no/x" xmlns:gml="http://www.opengis.net/gml/3.2"'
    members = "".join(
        "<gml:featureMember><app:Bygning>" + "".join(
            f"<app:bruksenhet><app:Bruksenhet><app:bruksenhetId>{number}</app:bruksenhetId></app:Bruksenhet>"
            "</app:bruksenhet>" for number in numbers)
        + f"<app:bygningstype>{code}</app:bygningstype></app:Bygning></gml:featureMember>"
        for code, numbers in buildings)
    return zipped("b.gml", f"<gml:FeatureCollection {space}>{members}</gml:FeatureCollection>")


def sale(address, gnr, bnr, day, snr=0, share="", kind="Blokkleilighet", post="0880"):
    """A record as 1881 sends it, names and all."""
    return {"BuildingId": f"0301{gnr:04d}{bnr:04d}0000{snr:04d}{int(share or 0):05d}", "Gnr": gnr, "Bnr": bnr,
            "Fnr": 0, "Snr": snr, "ShareNumber": share or None, "To": NAME, "From": NAME,
            "PropertyType": kind, "Type": "Bolig", "SaleType": "Fritt salg", "PartOf": False, "SalesCount": 2,
            "Address": address, "PostCode": post, "Coordinate": {"Lat": 59.95, "Lon": 10.75},
            "SoldDate": f"{day[8:]}.{day[5:7]}.{day[:4]}", "SortableDate": f"{day}T00:00:00"}


class Web:
    """Answers as the services do, and keeps a log of the requests."""

    def __init__(self, units=(), buildings=(), sales=None, cap=500):
        self.units, self.buildings, self.sales, self.cap = list(units), list(buildings), sales or {}, cap
        self.log, self.script, self.slept, self.now = [], [], [], 0.0

    def client(self):
        return c.Client(self.open, self.sleep, lambda: self.now, say=lambda _: None)

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def open(self, request, timeout):
        url = urllib.parse.urlsplit(request.full_url)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query, keep_blank_values=True).items()}
        self.log.append((self.now, url.netloc, url.path, query))
        step = self.script.pop(0) if self.script else None
        if isinstance(step, Exception):
            raise step
        if step is not None:
            body = step
        elif url.netloc == "nedlasting.geonorge.no":
            body = building_file(self.buildings) if "Bygning" in url.path else address_file(self.units)
        else:
            body = json.dumps(self.search(query)).encode()
        return contextlib.closing(io.BytesIO(body))

    def search(self, query):
        """The newest 500 of the homes; the last day of a period is left out."""
        rows = self.sales.get(query["query"].removesuffix(", Oslo"), [])
        if query["fromDate"] and query["toDate"]:
            first, last = (datetime.strptime(query[name], "%d.%m.%Y").date().isoformat()
                           for name in ("fromDate", "toDate"))
            rows = [r for r in rows if first <= r["SortableDate"][:10] < last]
        newest = {}
        for row in sorted(rows, key=lambda r: r["SortableDate"] or "", reverse=True):
            newest.setdefault(row["BuildingId"], row)
        return {"Properties": list(newest.values())[:self.cap], "TotalCount": len(newest)}


def http_error(code, retry_after=None):
    headers = {"Retry-After": retry_after} if retry_after else {}
    return urllib.error.HTTPError("https://example.test", code, "no", headers, None)


def days(count, year=2000):
    """Distinct dates, a few weeks apart."""
    return [f"{year + n // 24}-{n % 24 // 2 + 1:02d}-{1 + 14 * (n % 2):02d}" for n in range(count)]


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name) / "oslo"

    def run_it(self, web, *options):
        """Returns (exit status, everything printed)."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            status = c.main(list(options), web.client(), self.folder)
        return status, out.getvalue()

    def result(self):
        return json.loads((self.folder / "oslo_transfers.json").read_text(encoding="utf-8"))

    def town(self):
        return Web(
            [unit("Agata", 1, "0880", 1, 1, number=11), unit("Agata", 3, "0880", 1, 2, snr=1, number=12),
             unit("Agata", 3, "0880", 1, 2, snr=2, number=13), unit("Agata", 3, "0880", 1, 2, snr=2, number=13),
             unit("Bgata", 2, "0881", 2, 1, number=14, letter="B"), unit("Bgata", 2, "0881", 2, 1, number=15, letter="B"),
             unit("Cgata", 5, "0881", 3, 1), unit("", "", "0881", 9, 9, number=16, kind="matrikkeladresse")],
            [(111, [11]), (142, [12, 13]), (143, [14, 15, 16])],
            {"Agata": [sale("Agata 1", 1, 1, "2010-05-01", kind="Frittliggende bolig"), sale("Agata 1", 1, 1, "1999-01-01"),
                       sale("Agata 3", 1, 2, "2020-01-02", snr=1), sale("Agata 3", 1, 2, "2021-01-02", snr=2)],
             "Bgata": [sale("Bgata 2 B", 2, 1, "2015-06-07", share="17"), sale("Bgata 2 b", 0, 0, "2015-06-08", share="18")],
             "Cgata": [{**sale("Cgata 5", 3, 1, "2001-01-01"), "SortableDate": None}]})


class WholeRun(Case):
    def test_result(self):
        status, text = self.run_it(self.town())
        self.assertEqual(status, 0, text)
        data = self.result()
        self.assertEqual((data["streets"], data["searched"]), (["Agata", "Bgata", "Cgata"], [0, 1, 2]))
        self.assertEqual(data["addresses"], [
            [street, nr, post, 10.75, 59.95, "Dalen rode 2"] for street, nr, post in
            ((0, "1", "0880"), (0, "3", "0880"), (1, "2B", "0881"), (2, "5", "0881"))])
        self.assertEqual(data["units"], [[0, 1, 1, 0, 0, 111, 1], [1, 1, 2, 0, 1, 142, 1], [1, 1, 2, 0, 2, 142, 1],
                                         [2, 2, 1, 0, 0, 143, 2]])
        self.assertEqual(sorted(home[:8] for home in data["homes"]), [
            [0, 0, 1, 1, 0, 0, "", "2010-05-01"], [0, 1, 1, 2, 0, 1, "", "2020-01-02"],
            [0, 1, 1, 2, 0, 2, "", "2021-01-02"], [1, 2, 0, 0, 0, 0, "18", "2015-06-08"],
            [1, 2, 2, 1, 0, 0, "17", "2015-06-07"]])
        self.assertEqual(data["homes"][0][8:], ["Frittliggende bolig", "Bolig", "Fritt salg", 0, 2])
        self.assertEqual(data["meta"]["scope"], "all Oslo")

    def test_no_name_is_stored_or_printed(self):
        _, text = self.run_it(self.town())
        files = [path for path in self.folder.rglob("*.json")]
        self.assertEqual(len(files), 4)
        for content in [text, *(path.read_text(encoding="utf-8") for path in files)]:
            self.assertNotIn("Oppdiktet", content)
            self.assertNotIn('"To"', content)

    def test_nothing_is_fetched_twice(self):
        self.run_it(self.town(), "--limit", "1")
        first = self.result()
        self.assertEqual((first["searched"], first["meta"]["scope"]), ([0], "1 streets"))
        web = self.town()
        self.run_it(web)
        self.assertEqual([entry[3]["query"] for entry in web.log], ["Bgata, Oslo", "Cgata, Oslo"])
        web, before = self.town(), (self.folder / "oslo_transfers.json").read_bytes()
        self.run_it(web)
        self.assertEqual(web.log, [])
        self.assertEqual((self.folder / "oslo_transfers.json").read_bytes(), before)

    def test_a_trial_searches_the_streets_of_its_postcodes(self):
        self.run_it(self.town(), "--postcodes", "0881", "--limit", "1")
        self.assertEqual(self.result()["searched"], [1])

    def test_dry_run_asks_nothing_and_writes_nothing(self):
        web = self.town()
        status, text = self.run_it(web, "--dry-run")
        self.assertEqual((status, web.log, self.folder.exists()), (0, [], False))
        self.assertIn("not in yet", text)

    def test_the_request_is_the_one_fetch_house_makes(self):
        asked = []

        def catch(request, timeout):
            asked.append(request)
            return io.BytesIO(b'{"Properties": []}')

        with mock.patch("urllib.request.urlopen", catch):
            fetch_house.sale_transfers_for_street("Mårveien")
        self.assertEqual(asked[0].full_url, c.search_url("Mårveien"))
        self.assertEqual(dict(asked[0].header_items()),
                         {name.capitalize(): value for name, value in c.SALE_HEADERS.items()})

    def test_one_request_per_second(self):
        web = self.town()
        self.run_it(web)
        self.assertEqual([entry[0] for entry in web.log], [0, 1, 2, 3, 4])

    def test_a_home_listed_in_two_streets_counts_once(self):
        web = self.town()
        web.sales["Bgata"].append(web.sales["Agata"][0])
        self.run_it(web)
        self.assertEqual(len(self.result()["homes"]), 5)

    def test_a_file_in_another_shape_stops_the_run(self):
        web = self.town()
        web.script = [zipped("a.csv", "gate;nummer\r\nAgata;1")]
        with self.assertRaisesRegex(c.Stopped, "lacks"):
            c.read_dwellings(self.file(web.script[0]), {})

    def file(self, body):
        path = self.folder.parent / "x.zip"
        path.write_bytes(body)
        return path

    def test_addresses_are_matched_without_regard_to_spelling(self):
        self.assertEqual(c.plain("7.Juni Plassen 1 B"), c.plain("7. juni-plassen 1B"))
        self.assertNotEqual(c.plain("Åsveien 1"), c.plain("Asveien 1"))


class Paging(Case):
    def street(self, web):
        return c.fetch_street(web.client(), "Agata", 0, today="2026-12-01")

    def test_more_homes_than_one_answer_holds(self):
        web = Web(sales={"Agata": [sale("Agata 1", 1, n + 1, day) for n, day in enumerate(days(330))]}, cap=100)
        result = self.street(web)
        self.assertEqual((result["status"], result["count"], len(result["rows"]), result["pages"]), ("whole", 330, 330, 4))

    def test_the_latest_transfer_counts_not_the_latest_in_an_older_period(self):
        sales = [sale("Agata 1", 1, n + 1, day) for n, day in enumerate(days(30, 2010))]
        sales += [sale("Agata 1", 1, n + 1, day) for n, day in enumerate(days(30, 1990))]
        rows = self.street(Web(sales={"Agata": sales}, cap=10))["rows"]
        self.assertEqual((len(rows), min(row[4] for row in rows)), (30, "2010-01-01"))

    def test_too_many_on_one_day_are_reported_and_the_street_left_out(self):
        web = self.town()
        web.cap = 10
        web.sales["Agata"] = [sale("Agata 1", 1, n, "2020-01-01") for n in range(1, 16)]
        status, text = self.run_it(web)
        self.assertEqual(status, 0)
        self.assertRegex(text, r"WARNING: 1 streets left out.*Agata \(5\)")
        data = self.result()
        self.assertEqual((data["searched"], data["meta"]["scope"]), ([1, 2], "2 streets"))

    def test_an_ignored_period_stops_the_run(self):
        web = Web(sales={"Agata": [sale("Agata 1", 1, n + 1, day) for n, day in enumerate(days(30))]}, cap=10)
        answer = json.dumps(web.search({"query": "Agata, Oslo", "fromDate": "", "toDate": ""})).encode()
        web.script = [answer, answer]
        with self.assertRaisesRegex(c.Stopped, "ignored the period"):
            self.street(web)


class Refusals(Case):
    def test_retry_after_is_obeyed(self):
        web = self.town()
        web.script = [None, None, http_error(429, "77"), None]
        status, _ = self.run_it(web)
        self.assertEqual(status, 0)
        self.assertIn(77, web.slept)

    def test_repeated_refusals_stop_the_run_and_the_next_goes_on(self):
        web = self.town()
        web.script = [None, None, None] + [http_error(403)] * 9
        status, text = self.run_it(web)
        self.assertEqual(status, 2)
        self.assertRegex(text, "eiendomspriser.no refused 3 times in a row .last: HTTP 403")
        self.assertEqual(len(web.log), 6)  # three answers, three refusals, no more
        self.assertEqual(self.result()["searched"], [0])
        web = self.town()
        status, _ = self.run_it(web)
        self.assertEqual((status, len(web.log)), (0, 2))

    def test_a_long_wait_ends_the_run(self):
        web = self.town()
        web.script = [None, None, http_error(429, "7200")]
        status, text = self.run_it(web)
        self.assertEqual(status, 2)
        self.assertIn("wait 120 minutes", text)
        self.assertNotIn(7200, web.slept)

    def test_a_page_instead_of_data_is_a_refusal(self):
        web = self.town()
        web.script = [None, None] + [b"<html>Are you a robot?</html>"] * 9
        status, text = self.run_it(web)
        self.assertEqual((status, len(web.log)), (2, 5))
        self.assertIn("a page instead of data", text)

    def test_a_passing_error_is_retried(self):
        web = self.town()
        web.script = [None, None, http_error(500), urllib.error.URLError("reset"), TimeoutError()]
        status, _ = self.run_it(web)
        self.assertEqual((status, len(self.result()["searched"])), (0, 3))

    def test_a_street_that_fails_is_named_and_retried_next_time(self):
        web = self.town()
        web.script = [None, None] + [http_error(500)] * c.MAX_ATTEMPTS
        status, text = self.run_it(web)
        self.assertEqual((status, self.result()["searched"]), (1, [1, 2]))
        self.assertIn("run again to retry: Agata", text)
        self.assertEqual(self.run_it(self.town())[0], 0)

    def test_a_changed_format_is_not_taken_for_no_transfers(self):
        web = self.town()
        for answer, words in ((b'{"properties": []}', "no Properties list"), (b'{"Properties": []}', "no TotalCount")):
            web.script = [answer] if web.log else [None, None, answer]
            status, text = self.run_it(web)
            self.assertEqual(status, 2)
            self.assertIn(words, text)

    def test_only_empty_answers_stop_the_run(self):
        web = Web([unit(f"Gate {n:03d}", 1, "0880", n + 1, 1) for n in range(60)])
        status, text = self.run_it(web)
        self.assertEqual((status, len(web.log)), (2, 2 + c.EMPTY_STREETS_ALARM))
        self.assertEqual(list((self.folder / "cache" / "streets").iterdir()), [])

    def test_retry_after_forms(self):
        self.assertEqual(c.retry_after({"Retry-After": "12"}), 12)
        self.assertEqual(c.retry_after({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}), 0)
        self.assertIsNone(c.retry_after({"Retry-After": "soon"}))
        self.assertIsNone(c.retry_after({}))


if __name__ == "__main__":
    unittest.main()
