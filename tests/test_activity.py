"""What the owner did, recognised and turned into heat; and the hub's sources at the ports.

Run: python3 -m unittest tests/test_activity.py
"""
import os
import unittest
from unittest import mock

import yaml

from core.activity import Recognizer
from core.gate import GateDenied
from gateway.notebook_ports import NotebookPorts
from tests.test_heat import CLAUDE, Base

HUB = {"scopes": ["Private"], "read": ["*"], "write": [], "agent": "hub", "tickets": ["conferma", "regola"]}


class TestRecognise(Base):
    def setUp(self):
        super().setUp()
        self.put("Progetti/Stazione meteo", type="Progetto", percorsi=["progetti/meteo"], alias=["Centralina"])
        self.put("Progetti/Progetti")
        self.put("Persone/Anna Rossi")
        self.put("Persone/Anna Rossi Bianchi")
        self.put("Aziende/Presenta")
        self.put("Luoghi/Centro")
        self.put("Persone/Centro")
        self.put("App/Lavori da fare")
        self.put("Barca")
        self.boot()
        self.r = Recognizer(self.nb, {"folders": [".", "Progetti", "Persone", "Aziende", "Luoghi"],
                                      "ignored_names": ["presenta"], "common_names": ["Barca"]})

    def ask(self, paths=(), text=""):
        return [n.split("__")[-1] for n in self.r.recognise(list(paths), text)]

    def test_the_declared_folder_comes_first(self):
        self.assertEqual(self.ask(["progetti/meteo/anna_rossi.md"]), ["stazione_meteo"])
        self.assertEqual(self.ask(["progetti/meteorologia/x.md"]), [])

    def test_the_rules_can_add_folders_and_names(self):
        path = os.path.join(self.vault, "Quaderno", "Regole", "riconoscimento.yaml")
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump({"barca": {"percorsi": ["~/mare"], "nomi": ["la Santa Lucia"]}, "sparita": {"nomi": ["Anna Rossi"]}}, f)
        self.assertEqual(self.ask(["~/mare/vele/x.txt"]), ["barca"])
        self.assertEqual(self.ask(text="domani si parla de LA Santa-Lucia"), ["barca"])
        self.assertEqual(self.ask(text="Anna Rossi"), ["anna_rossi"])
        with open(path, "w", encoding="utf-8") as f:
            f.write("barca: [")
        self.assertEqual(self.ask(text="la Barca"), ["barca"])

    def test_names_are_whole_and_the_longest_wins(self):
        self.assertEqual(self.ask(text="ho visto Anna Rossi Bianchi"), ["anna_rossi_bianchi"])
        self.assertEqual(self.ask(text="la centralina nuova"), ["stazione_meteo"])
        self.assertEqual(self.ask(text="le centraline, Anna, rossi"), [])

    def test_everyday_words_need_a_capital(self):
        self.assertEqual(self.ask(text="siamo tutti sulla stessa barca"), [])
        self.assertEqual(self.ask(text="lavoriamo su Barca, oggi"), ["barca"])
        self.assertEqual(self.ask(["lavori/barca/x.md"]), ["barca"])

    def test_doubtful_ignored_and_folder_names_say_nothing(self):
        self.assertEqual(self.ask(["progetti/altro/x.md"], "chi presenta in centro, i lavori da fare"), [])


class TestActivityWarms(Base):
    def setUp(self):
        super().setUp()
        self.put("Meteo", "vedi [[Antenna]]")
        self.put("Antenna")
        self.put("Quieta")
        self.boot()

    def did(self, day="2027-01-15", warm=True, source="cartella", grants=HUB):
        return self.ports.attivita(grants, [{"fonte": source, "giorno": day, "percorsi": [], "testo": "il meteo", "scalda": warm}])

    def test_once_a_day_per_source_and_neighbours_too(self):
        cold = self.a("meteo"), self.a("antenna"), self.a("quieta")
        self.assertEqual(self.did(), {"note": [["meteo"]]})
        once = self.a("meteo"), self.a("antenna")
        self.assertGreater(once[0], cold[0])
        self.assertGreater(once[1], cold[1])
        self.now += 7200
        self.did()
        self.assertEqual((self.a("meteo"), self.a("antenna")), once)
        self.did(source="calendario")
        self.assertGreater(self.a("meteo"), once[0])
        self.assertEqual(self.a("quieta"), cold[2])

    def test_old_activity_is_recognised_but_does_not_warm(self):
        before = self.a("meteo")
        self.assertEqual(self.did("2020-01-01", warm=False), {"note": [["meteo"]]})
        self.assertEqual(self.a("meteo"), before)

    def test_only_the_hub_may_say_it(self):
        with self.assertRaises(GateDenied):
            self.did(grants=CLAUDE)


class TestSources(unittest.TestCase):
    def setUp(self):
        self.hub = mock.Mock()
        nb = mock.Mock(folder="Quaderno")
        self.ports = NotebookPorts(nb, self.hub)

    def test_a_long_text_is_read_in_pages(self):
        self.hub.call.side_effect = lambda *a, **k: dict(id="c:1", titolo="t", data="d", dove="x", fonte="c", chi_parla="y",
                                          stato="presente", testo="a" * 12000 + "fine")
        first = self.ports.apri_fonte(CLAUDE, "c:1")
        self.assertEqual((len(first["testo"]), first["lunghezza"]), (12000, 12004))
        self.assertEqual(self.ports.apri_fonte(CLAUDE, "c:1", 12000)["testo"], "fine")

    def test_a_key_without_the_private_notebook_sees_nothing(self):
        for grants in ({"scopes": ["Public"], "read": ["*"]}, {"scopes": ["Private"], "read": ["Diario"]}):
            for ask in (lambda: self.ports.cerca_fonti(grants, "x"), lambda: self.ports.apri_fonte(grants, "c:1")):
                self.assertRaises(GateDenied, ask)
        self.hub.call.assert_not_called()

    def test_reminders_need_the_owner_s_voice(self):
        silent = {**CLAUDE, "tickets": []}
        for ask in (lambda: self.ports.promemoria_nuovo(silent, "bread", "domani", "ricordamelo"),
                    lambda: self.ports.promemoria_chiuso(silent, 1)):
            self.assertRaises(GateDenied, ask)
        self.assertRaises(ValueError, self.ports.promemoria_nuovo, CLAUDE, "bread", "domani", " ")
        self.hub.call.assert_not_called()
        self.ports.promemoria_nuovo(CLAUDE, "bread", "domani", "ricordamelo", [7])
        sent = self.hub.call.call_args.kwargs["json"]
        self.assertEqual((sent["quando"], sent["parole"], sent["anticipi"]), ("domani", "ricordamelo", [7]))


if __name__ == "__main__":
    unittest.main()
