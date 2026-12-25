import unittest

from check_trial import compare, good


def houses(days):
    nodes, edges = [], []
    for number, day in enumerate(days, 1):
        nodes += [{"id": f"a{number}", "type": "Address", "street": "Testveien"},
                  {"id": f"p{number}", "type": "Property", "gnr": 1, "bnr": number, "tinglysingsdato": day,
                   "seksjonert": False, "antall_adresser": 1}]
        edges.append({"from": f"a{number}", "to": f"p{number}", "rel": "LOCATED_ON"})
    return {"nodes": nodes, "edges": edges}


def result(days, searched=(0,), addresses=30):
    return {"streets": ["Testveien"], "searched": list(searched),
            "addresses": [[0, str(n), "0880", 1, n, 0, 10.7, 59.9, 1] for n in range(1, addresses + 1)],
            "transfers": [[1, n, 0, 0, day, [0]] for n, day in enumerate(days, 1) if day]}


OLD = ["2001-02-03"] * 30


class Trial(unittest.TestCase):
    def test_same_and_later_dates_agree(self):
        count = compare(result(["2026-10-01"] * 2 + OLD[2:]), houses(OLD))
        self.assertEqual(count, {"homes": 30, "same": 28, "later": 2, "missing": 0, "earlier": 0})
        self.assertTrue(good(count))

    def test_missing_or_earlier_dates_do_not(self):
        self.assertFalse(good(compare(result([None] * 5 + OLD[5:]), houses(OLD))))
        self.assertFalse(good(compare(result(["1990-01-01"] * 5 + OLD[5:]), houses(OLD))))

    def test_homes_outside_the_trial_postcodes_do_not_count(self):
        count = compare(result(OLD[:25], addresses=25), houses(OLD))
        self.assertEqual((count["homes"], count["missing"]), (25, 0))
        self.assertTrue(good(count))

    def test_streets_not_searched_do_not_count(self):
        count = compare(result(OLD, searched=()), houses(OLD))
        self.assertEqual(count["homes"], 0)
        self.assertFalse(good(count))


if __name__ == "__main__":
    unittest.main()
