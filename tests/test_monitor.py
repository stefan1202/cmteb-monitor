import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor as m

HEAD = "<table><tr><td>Sector</td><td>Zone afectate</td><td>Agentul termic afectat</td><td>Cauza</td><td>Data/ora</td></tr>"
OURS = ("Punct termic: <strong>3 Mărăşeşti</strong> -- 10 blocuri/imobile<br>• Str Ştefan Octavian Iosif - bl. M51, M54<br>"
        "• Str Panait Cerna - bl. M53, M52<br>• Str Nerva Traian - bl. M37, M36<br>")
NEIGHBOUR = "Punct termic: <strong>4 Mărăşeşti </strong> -- 11 blocuri/imobile<br>• Str Panait Cerna - bl. M43, M57, M56, M58, M28<br>"

def row(zone, agent, eta="Nedefinit", sector="3"):
    return f"<tr><td>{sector}</td><td>{zone}</td><td>{agent}</td><td>Lipsa parametri</td><td>{eta}</td></tr>"

def page(*rows):
    return HEAD + "".join(rows) + "</table>"

class T(unittest.TestCase):
    def test_heating_reduced(self):
        r = m.parse(page(row(NEIGHBOUR + OURS, "Deficienta INC")))
        self.assertEqual((r["heating"], r["hot_water"], r["blocks_listed"]), ("low", "ok", "M53 M54"))
    def test_both_stopped(self):
        r = m.parse(page(row(OURS, "Oprire ACC/INC", "21.12.2026 23:30")))
        self.assertEqual((r["heating"], r["hot_water"], r["restart_estimate"]), ("off", "off", "21.12.2026 23:30"))
    def test_two_notices_keep_the_worst(self):
        r = m.parse(page(row(OURS, "Deficienta ACC/INC"), row(OURS, "Oprire ACC")))
        self.assertEqual((r["heating"], r["hot_water"]), ("low", "off"))
    def test_neighbour_only_is_ok(self):
        self.assertEqual(m.parse(page(row(NEIGHBOUR, "Oprire ACC/INC")))["status"], "ok")
    def test_other_diacritics(self):
        self.assertEqual(m.parse(page(row(OURS.replace("ş", "ș"), "Oprire INC")))["heating"], "off")
    def test_block_on_another_street_is_ignored(self):
        z = "Punct termic: <strong>X</strong> -- 2 blocuri<br>• Str Panait Cerna - bl. M54<br>• Str Alta - bl. M53<br>"
        self.assertEqual(m.parse(page(row(z, "Oprire INC")))["status"], "ok")
    def test_only_one_block_listed(self):
        z = "Punct termic: <strong>3 Mărăşeşti</strong> -- 1 blocuri<br>• Str Ştefan Octavian Iosif - bl. M51, M54<br>"
        self.assertEqual(m.parse(page(row(z, "Oprire INC")))["blocks_listed"], "M54")
    def test_empty_table_is_ok(self):
        self.assertEqual(m.parse(page())["status"], "ok")
    def test_broken_page_is_an_error(self):
        with self.assertRaises(ValueError):
            m.parse("<html>Service unavailable</html>")
    def test_failed_check_does_not_split_event(self):
        base = dict.fromkeys(m.FIELDS, "")
        c = [dict(base, status=s, heating=h, hot_water="ok", checked_at_local=t)
             for s, h, t in (("low", "low", "1"), ("error", "", "2"), ("low", "low", "3"), ("ok", "ok", "4"))]
        e = m.build_events(c)
        self.assertEqual([(x["from"], x["until"]) for x in e], [("1", "4"), ("4", None)])

if __name__ == "__main__":
    unittest.main()
