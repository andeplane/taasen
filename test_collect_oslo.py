"""Tests for collect_oslo.py. Nothing here touches the network: a small stand-in answers in the
shapes API_SCHEMA.md describes, with invented values. Run: python3 -m unittest test_collect_oslo"""

import contextlib
import io
import json
import re
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import datetime
from pathlib import Path
from unittest import mock

import collect_oslo as c
import fetch_house

NAME = "Kari Oppdiktet"


def address(street, nr, post, gnr, bnr, fnr=0, units=("H0101",), lon=10.75, lat=59.95):
    return {"adressetekst": f"{street} {nr}", "adressenavn": street, "nummer": nr, "bokstav": "",
            "gardsnummer": gnr, "bruksnummer": bnr, "festenummer": fnr, "undernummer": None,
            "postnummer": post, "poststed": "OSLO", "kommunenummer": "0301",
            "bruksenhetsnummer": list(units),
            "representasjonspunkt": {"epsg": "EPSG:4258", "lat": lat, "lon": lon}}


def sale(gnr, bnr, day, snr=0, fnr=0):
    return {"Gnr": gnr, "Bnr": bnr, "Fnr": fnr, "Snr": snr, "To": NAME, "From": NAME,
            "SoldDate": f"{day[8:]}.{day[5:7]}.{day[:4]}", "SortableDate": f"{day}T00:00:00"}


class Web:
    """Answers as the three services are described to, and keeps a log of the requests."""

    def __init__(self, addresses=(), sales=None, cap=None, date_format="%d.%m.%Y"):
        self.addresses, self.sales, self.cap, self.date_format = list(addresses), sales or {}, cap, date_format
        self.extra = {}  # more top-level fields in 1881's answer
        self.log, self.script, self.slept, self.now = [], [], [], 0.0
        self.obey_dates = True
        self.buildings = {}

    def client(self):
        return c.Client(self.open, self.sleep, lambda: self.now, say=lambda _: None)

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def open(self, request, timeout):
        url = urllib.parse.urlsplit(request.full_url)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query, keep_blank_values=True).items()}
        self.log.append((self.now, url.netloc, url.path, query))
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, Exception):
                raise step
            if step is not None:
                return contextlib.closing(io.BytesIO(step))
        if url.netloc == "ws.geonorge.no":
            answer = self.geonorge(query)
        elif url.netloc == "www.eiendomspriser.no":
            answer = self.search(query)
        else:
            answer = self.register(url.path, request.full_url)
        return contextlib.closing(io.BytesIO(json.dumps(answer).encode()))

    def geonorge(self, query):
        hits = [a for a in self.addresses if a["postnummer"] == query["postnummer"]]
        size, page = int(query["treffPerSide"]), int(query["side"])
        return {"metadata": {"totaltAntallTreff": len(hits)}, "adresser": hits[page * size:(page + 1) * size]}

    def search(self, query):
        rows = self.sales.get(query["query"].removesuffix(", Oslo"), [])
        if self.obey_dates:
            for name, keep in (("fromDate", lambda d, limit: d >= limit), ("toDate", lambda d, limit: d <= limit)):
                if query[name]:
                    try:
                        limit = datetime.strptime(query[name], self.date_format).date().isoformat()
                    except ValueError:
                        continue
                    rows = [r for r in rows if r["SortableDate"] and keep(r["SortableDate"][:10], limit)]
        rows = sorted(rows, key=lambda r: r["SortableDate"] or "", reverse=True)
        extra = {k: v(rows) if callable(v) else v for k, v in self.extra.items()}
        return {"Properties": rows[:self.cap], **extra}

    def register(self, path, url):
        match = re.search(r"/matrikkelenhet/0301/(\d+)/(\d+)$", path)
        if match:
            key = int(match[1]), int(match[2])
            if key not in self.buildings:
                raise http_error(404)
            return {"matrikkelenhetId": key[0] * 1000 + key[1], "isSeksjonert": False}
        number = int(path.rsplit("/", 1)[1])
        return [{"type": kind} for kind in self.buildings[number // 1000, number % 1000]]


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
        return Web([address("Agata", 1, "0880", 1, 1), address("Agata", 3, "0880", 1, 2, units=["H0101"] * 9),
                    address("Bgata", 2, "0881", 2, 1), address("Cgata", 5, "0881", 3, 1)],
                   {"Agata": [sale(1, 1, "2010-05-01"), sale(1, 1, "1999-01-01"), sale(1, 2, "2020-01-02", snr=1),
                              sale(1, 2, "2021-01-02", snr=2), sale(77, 7, "2022-02-02")],
                    "Bgata": [sale(2, 1, "2015-06-07"), {**sale(0, 0, "2015-01-01"), "Gnr": None}],
                    "Cgata": [{**sale(3, 1, "2001-01-01"), "SortableDate": None}]})


class WholeRun(Case):
    def test_result(self):
        status, text = self.run_it(self.town(), "--postcodes", "0880-0881")
        self.assertEqual(status, 0, text)
        data = self.result()
        self.assertEqual(data["streets"], ["Agata", "Bgata", "Cgata"])
        self.assertEqual(data["searched"], [0, 1, 2])
        self.assertEqual(data["addresses"][1], [0, "3", "0880", 1, 2, 0, 10.75, 59.95, 9])
        self.assertEqual(data["transfers"], [[1, 1, 0, 0, "2010-05-01", [0]], [1, 2, 0, 1, "2020-01-02", [0]],
                                             [1, 2, 0, 2, "2021-01-02", [0]], [2, 1, 0, 0, "2015-06-07", [1]]])
        counts = data["meta"]["counts"]
        self.assertEqual((counts["records_outside_the_street"], counts["records_without_property_number"],
                          counts["records_without_date"]), (1, 1, 1))
        self.assertEqual(data["meta"]["scope"], "3 streets")  # not all postcodes

    def test_no_name_is_stored_or_printed(self):
        _, text = self.run_it(self.town(), "--postcodes", "0880-0881")
        files = [path for path in self.folder.rglob("*") if path.is_file()]
        self.assertEqual(len(files), 6)
        for content in [text, *(path.read_text(encoding="utf-8") for path in files)]:
            self.assertNotIn("Oppdiktet", content)
            self.assertNotIn('"To"', content)

    def test_all_postcodes_make_it_all_oslo(self):
        web = self.town()
        status, _ = self.run_it(web)
        self.assertEqual((status, self.result()["meta"]["scope"]), (0, "all Oslo"))
        self.assertEqual(len(web.log), 1299 + 3)

    def test_nothing_is_fetched_twice(self):
        self.run_it(self.town(), "--postcodes", "0880-0881", "--limit", "1")
        first = self.result()
        self.assertEqual((first["searched"], first["meta"]["scope"]), ([0], "1 streets"))
        web = self.town()
        self.run_it(web, "--postcodes", "0880-0881")
        self.assertEqual([entry[3]["query"] for entry in web.log], ["Bgata, Oslo", "Cgata, Oslo"])
        web, before = self.town(), (self.folder / "oslo_transfers.json").read_bytes()
        self.run_it(web, "--postcodes", "0880-0881")
        self.assertEqual(web.log, [])
        self.assertEqual((self.folder / "oslo_transfers.json").read_bytes(), before)

    def test_dry_run_asks_nothing_and_writes_nothing(self):
        web = self.town()
        status, text = self.run_it(web, "--dry-run")
        self.assertEqual((status, web.log, self.folder.exists()), (0, [], False))
        self.assertIn("1299 of 1299", text)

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
        self.run_it(web, "--postcodes", "0880-0881")
        times = [entry[0] for entry in web.log]
        self.assertEqual(times, [0, 0.5, 1.5, 2.5, 3.5])

    def test_types(self):
        web = Web([address("Agata", n, "0880", 1, n) for n in range(1, 6)] + [address("Agata", 9, "0880", 1, 9, units=["H"] * 3)],
                  {"Agata": [sale(1, n, "2010-05-01") for n in (1, 2, 3, 4, 9)] + [sale(1, 4, "2011-01-01", snr=1)]})
        web.buildings = {(1, 1): ["111 - Enebolig", "181 - Garasje"], (1, 2): ["124 - Våningshus, tomannsb."]}
        status, text = self.run_it(web, "--postcodes", "0880", "--types")
        self.assertEqual(status, 0, text)
        # 4 is divided, 5 has no transfer, 9 has three dwellings; 3 is unknown to the register.
        self.assertEqual(self.result()["types"], {"1/1/0": {"type": "Enebolig", "sectioned": False},
                                                  "1/2/0": {"type": "Tomannsbolig", "sectioned": False}})
        with (self.folder / "cache" / "types.jsonl").open("a", encoding="utf-8") as out:
            out.write('{"key": [1,')  # as when the machine went down
        web.log.clear()
        self.run_it(web, "--postcodes", "0880", "--types")
        self.assertEqual(web.log, [])


class Addresses(Case):
    def test_paging(self):
        web = Web([address("Agata", n, "0880", 1, n) for n in range(1, 2501)])
        rows = c.fetch_postcode(web.client(), "0880", 0)["rows"]
        self.assertEqual((len(rows), [entry[3]["side"] for entry in web.log]), (2500, ["0", "1", "2"]))
        self.assertEqual([row[1] for row in rows[:3]], ["1", "2", "3"])

    def fails(self, web, words):
        with self.assertRaisesRegex(c.Stopped, words):
            c.fetch_postcode(web.client(), "0880", 0)

    def test_truncation_stops_the_run(self):
        many = {"metadata": {"totaltAntallTreff": 10000}, "adresser": []}
        short = {"metadata": {"totaltAntallTreff": 3}, "adresser": [address("Agata", 1, "0880", 1, 1)]}
        none = {"metadata": {"totaltAntallTreff": 3}, "adresser": []}
        for script, words in (([many], "limit of 10000"), ([short, none], "announced 3 addresses but sent 1"),
                              ([{"adresser": []}], "no total")):
            web = Web()
            web.script = [json.dumps(step).encode() for step in script]
            self.fails(web, words)

    def test_an_ignored_filter_stops_the_run(self):
        web = Web()
        web.script = [json.dumps({"metadata": {"totaltAntallTreff": 1},
                                  "adresser": [address("Agata", 1, "0999", 1, 1)]}).encode()]
        self.fails(web, "filter was ignored")

    def test_addresses_without_a_street_are_skipped(self):
        web = Web([address("Agata", 1, "0880", 1, 1), address("", None, "0880", 1, 2)])
        result = c.fetch_postcode(web.client(), "0880", 0)
        self.assertEqual((len(result["rows"]), result["skipped"]), (1, 1))


class Caps(Case):
    def street(self, web, caps=(), **options):
        return c.fetch_street(web.client(), "Agata", 0, caps, today="2026-12-01", **options)

    def sales(self, count):
        return {"Agata": [sale(1, n + 1, day) for n, day in enumerate(days(count))]}

    def test_a_round_cap_is_found_and_filled(self):
        for form in c.DATE_FORMATS:
            result = self.street(Web(sales=self.sales(330), cap=100, date_format=form))
            self.assertEqual((result["status"], result["count"], len(result["rows"])), ("split", 100, 330))

    def test_a_round_number_by_chance(self):
        web = Web(sales=self.sales(100))
        result = self.street(web)
        self.assertEqual((result["status"], len(result["rows"]), len(web.log)), ("whole", 100, 3))

    def test_a_total_larger_than_the_rows(self):
        web = Web(sales=self.sales(60), cap=17)
        web.extra = {"TotalCount": len}
        result = self.street(web)
        self.assertEqual((result["status"], len(result["rows"]), result["odd_total"]), ("split", 60, False))

    def test_a_number_that_is_no_total(self):
        web = Web(sales=self.sales(13))
        web.extra = {"MaxHits": 5000}
        result = self.street(web)
        self.assertEqual((result["status"], len(result["rows"]), result["odd_total"]), ("whole", 13, True))
        web.log.clear()
        self.assertEqual(self.street(web, trust_total=False)["status"], "whole")
        self.assertEqual(len(web.log), 1)

    def test_a_cap_that_cannot_be_split_is_reported_and_left_out(self):
        web = Web([address("Agata", n, "0880", 1, n) for n in range(1, 331)]
                  + [address("Bgata", 1, "0880", 2, 1)], {**self.sales(330), "Bgata": [sale(2, 1, "2001-01-01")]}, cap=100)
        web.obey_dates = False
        status, text = self.run_it(web, "--postcodes", "0880")
        self.assertEqual(status, 0)
        self.assertRegex(text, "WARNING: 1 streets left out.*Agata")
        data = self.result()
        self.assertEqual((data["searched"], data["meta"]["capped_streets"]), ([1], ["Agata"]))
        self.assertEqual(data["meta"]["scope"], "1 streets")

    def test_many_records_on_one_day_do_not_loop(self):
        web = Web(sales={"Agata": [sale(1, n, "2020-01-01") for n in range(1, 140)]}, cap=100)
        self.assertEqual(self.street(web)["status"], "capped")
        self.assertLess(len(web.log), 20)

    def test_an_odd_cap_shows_as_a_shared_maximum(self):
        streets = ["Agata", "Bgata", "Cgata", "Dgata"]
        sizes = dict(zip(streets, (90, 80, 70, 12)))
        web = Web([address(s, n + 1, "0880", g, n + 1) for g, s in enumerate(streets) for n in range(sizes[s])],
                  {s: [sale(g, n + 1, day) for n, day in enumerate(days(sizes[s]))] for g, s in enumerate(streets)},
                  cap=37)
        status, text = self.run_it(web, "--postcodes", "0880")
        self.assertEqual(status, 0, text)
        self.assertIn("3 streets have the same number of records", text)
        self.assertEqual(len(self.result()["transfers"]), 90 + 80 + 70 + 12)
        web.log.clear()
        self.run_it(web, "--postcodes", "0880")
        self.assertEqual(web.log, [])


class Refusals(Case):
    def test_retry_after_is_obeyed(self):
        web = self.town()
        web.script = [None, None, http_error(429, "77"), None]
        status, _ = self.run_it(web, "--postcodes", "0880-0881")
        self.assertEqual(status, 0)
        self.assertIn(77, web.slept)

    def test_repeated_refusals_stop_the_run_and_the_next_goes_on(self):
        web = self.town()
        web.script = [None, None, None] + [http_error(403)] * 9
        status, text = self.run_it(web, "--postcodes", "0880-0881")
        self.assertEqual(status, 2)
        self.assertRegex(text, "eiendomspriser.no refused 3 times in a row .last: HTTP 403")
        self.assertEqual(len(web.log), 6)  # three answers, three refusals, no more
        self.assertEqual(self.result()["searched"], [0])
        web = self.town()
        status, _ = self.run_it(web, "--postcodes", "0880-0881")
        self.assertEqual((status, len(web.log)), (0, 2))

    def test_a_long_wait_ends_the_run(self):
        web = self.town()
        web.script = [None, None, http_error(429, "7200")]
        status, text = self.run_it(web, "--postcodes", "0880-0881")
        self.assertEqual(status, 2)
        self.assertIn("wait 120 minutes", text)
        self.assertNotIn(7200, web.slept)

    def test_a_page_instead_of_data_is_a_refusal(self):
        web = self.town()
        web.script = [None, None] + [b"<html>Are you a robot?</html>"] * 9
        status, text = self.run_it(web, "--postcodes", "0880-0881")
        self.assertEqual((status, len(web.log)), (2, 5))
        self.assertIn("a page instead of data", text)

    def test_a_passing_error_is_retried(self):
        web = self.town()
        web.script = [None, None, http_error(500), urllib.error.URLError("reset"), TimeoutError()]
        status, _ = self.run_it(web, "--postcodes", "0880-0881")
        self.assertEqual((status, len(self.result()["searched"])), (0, 3))

    def test_a_street_that_fails_is_named_and_retried_next_time(self):
        web = self.town()
        web.script = [None, None] + [http_error(500)] * c.MAX_ATTEMPTS
        status, text = self.run_it(web, "--postcodes", "0880-0881")
        self.assertEqual((status, self.result()["searched"]), (1, [1, 2]))
        self.assertIn("run again to retry: Agata", text)
        self.assertEqual(self.run_it(self.town(), "--postcodes", "0880-0881")[0], 0)

    def test_a_changed_format_is_not_taken_for_no_transfers(self):
        web = self.town()
        web.script = [None, None, b'{"properties": []}']
        status, text = self.run_it(web, "--postcodes", "0880-0881")
        self.assertEqual(status, 2)
        self.assertIn("no Properties list", text)

    def test_only_empty_answers_stop_the_run(self):
        web = Web([address(f"Gate {n:03d}", 1, "0880", n + 1, 1) for n in range(60)])
        status, text = self.run_it(web, "--postcodes", "0880")
        self.assertEqual((status, len(web.log)), (2, 1 + c.EMPTY_STREETS_ALARM))
        self.assertEqual(list((self.folder / "cache" / "streets").iterdir()), [])

    def test_retry_after_forms(self):
        self.assertEqual(c.retry_after({"Retry-After": "12"}), 12)
        self.assertEqual(c.retry_after({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}), 0)
        self.assertIsNone(c.retry_after({"Retry-After": "soon"}))
        self.assertIsNone(c.retry_after({}))


if __name__ == "__main__":
    unittest.main()
