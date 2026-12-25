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


def result(days, searched=(0,)):
    return {"streets": ["Testveien"], "searched": list(searched),
            "homes": [[0, n, 1, n, 0, 0, "", day, "", "", "", 0, 1] for n, day in enumerate(days, 1) if day]}


OLD = ["2001-02-03"] * 30


class Trial(unittest.TestCase):
    def test_same_and_later_dates_agree(self):
        count = compare(result(["2026-10-01"] * 2 + OLD[2:]), houses(OLD))
        self.assertEqual(count, {"homes": 30, "same": 28, "later": 2, "missing": 0, "earlier": 0})
        self.assertTrue(good(count))

    def test_missing_or_earlier_dates_do_not(self):
        self.assertFalse(good(compare(result([None] * 5 + OLD[5:]), houses(OLD))))
        self.assertFalse(good(compare(result(["1990-01-01"] * 5 + OLD[5:]), houses(OLD))))

    def test_a_co_op_share_is_not_the_property(self):
        shares = result(OLD)
        shares["homes"] = [[*home[:6], "7", *home[7:]] for home in shares["homes"]]
        self.assertEqual(compare(shares, houses(OLD))["missing"], 30)

    def test_streets_not_searched_do_not_count(self):
        count = compare(result(OLD, searched=()), houses(OLD))
        self.assertEqual(count["homes"], 0)
        self.assertFalse(good(count))


if __name__ == "__main__":
    unittest.main()
