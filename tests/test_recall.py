"""What comes back in the middle of a conversation, and what must not.

Run: python3 -m unittest tests/test_recall.py
"""
import os
import time
from unittest import mock

from core.gate import GateDenied
from core.recall import Recall
from gateway.recall_ports import RecallPorts
from tests.test_heat import CLAUDE, Base

FACT = {"id": 1, "tipo": "decisione", "testo": "Sensore economico per la centralina", "data": "2027-01-10", "entro": "",
        "nota": "", "cosa": "conversazioni:old", "titolo": "Vecchia", "dove": "x", "stato": "in_attesa"}


def embed(texts):
    """Words as axes: enough to say what resembles what."""
    axes = ["sensore", "centralina", "preventivo", "rata", "mutuo", "barca", "vela"]
    rows = [[t.lower().split("query: ")[-1].count(a) for a in axes] for t in texts]
    return [[*r, 0 if any(r) else 1] for r in rows]


class TestRecall(Base):
    def setUp(self):
        super().setUp()
        self.put("Progetti/Stazione meteo", "vedi [[Mutuo casa]]", type="Progetto", percorsi=["progetti/meteo"], origine="proprietario")
        self.put("Progetti/Barca", "Posizione (2026-11-01): fermo. Costa troppo.", type="Progetto")
        self.put("Persone/Bruno Neri", type="Persona")
        self.put("Mutuo casa")
        self.put("Segreta", scope="Internal")
        self.boot()
        self.nb.origins = self.ports.origins
        self.ids = {e["nome"]: e["id"] for e in self.nb.index()}
        self.facts, self.events, self.embed = [], [], mock.Mock(side_effect=embed)
        self.r = Recall(os.path.join(self.data, "richiami.db"), {"embed_seconds": 0.3}, self.heat, self.nb, self.ports.recognizer,
                        self.embed, lambda: {"pezzi": list(self.facts), "eventi": list(self.events)}, clock=lambda: self.now)
        self.addCleanup(self.r.close)
        self.nb_ports = mock.Mock(notebook=self.nb)
        self.p = RecallPorts(self.r, self.nb_ports, self.ports)

    def fact(self, note="", **kw):
        self.facts.append({**FACT, "id": len(self.facts) + 1, "nota": self.ids.get(note, ""), **kw})
        self.r.refresh()

    def event(self, note, day):
        self.events.append({"id": "calendario:1", "titolo": "Pranzo", "giorno": day, "nota": self.ids[note]})
        self.r.refresh()

    def ask(self, text, conv="c1", grants=CLAUDE):
        return [i["riga"] for i in self.p.richiama(grants, text, conv)["richiami"]]

    def test_a_name_alone_is_not_a_reason(self):
        self.fact("Stazione meteo")
        self.assertEqual(self.ask("ho sentito Bruno Neri che parlava della Stazione meteo ieri"), [])

    def test_the_same_matter_comes_back_even_without_a_note(self):
        self.fact()
        self.assertEqual(self.ask("quale sensore metto nella centralina nuova"), [FACT["testo"]])

    def test_names_inside_links_and_pasted_text_do_not_count(self):
        self.fact("Bruno Neri", tipo="promessa", testo="Mandare il preventivo")
        self.assertEqual(self.ask("guarda https://bruno-neri.it/x e /casa/Bruno Neri/a.md"), [])
        self.assertEqual(self.ask('<pasted_content id="1">Bruno Neri</pasted_content> che ne dici'), [])

    def test_a_promise_comes_back_at_the_twentieth_message_and_only_once(self):
        self.fact("Bruno Neri", tipo="promessa", testo="Mandare il preventivo")
        for _ in range(19):
            self.assertEqual(self.ask("andiamo avanti"), [])
        self.assertEqual(self.ask("domani vedo Bruno Neri"), ["Mandare il preventivo"])
        self.assertEqual(self.ask("domani vedo Bruno Neri"), [])

    def test_given_once_it_rests_everywhere(self):
        self.fact()
        q = "quale sensore metto nella centralina nuova"
        self.assertEqual([len(self.ask(q, c)) for c in ("c1", "c2")], [1, 0])
        self.now += 22 * 86400
        self.assertEqual([len(self.ask(q, c)) for c in ("c1", "c2")], [0, 1])

    def test_an_old_promise_is_left_alone(self):
        self.fact("Bruno Neri", tipo="promessa", testo="Mandare il preventivo", data="2026-10-01")
        self.fact("Bruno Neri", tipo="promessa", testo="Chiamare", data="2026-10-01", entro="2027-01-20")
        self.assertEqual(self.ask("vedo Bruno Neri"), ["Chiamare"])

    def test_what_was_said_in_this_conversation_does_not_come_back(self):
        self.fact(cosa="conversazioni:c1")
        self.assertEqual(self.ask("quale sensore metto nella centralina nuova"), [])

    def test_heat_lowers_the_bar_for_what_is_linked(self):
        self.fact("Mutuo casa", testo="La rata del mutuo sale")
        q = "{} si è rotta: vela, sensore, rata, centralina, mutuo"
        self.r.cfg["bar"] = 0.67
        self.assertEqual(self.ask(q.format("una cosa")), [])
        r = self.p.richiama(CLAUDE, q.format("la Stazione meteo"), "c1")["richiami"]
        self.assertEqual((r[0]["via"], r[0]["perche"]), ("legame", "Mutuo casa ← Stazione meteo"))

    def test_a_stopped_project_says_why_and_a_near_date(self):
        self.event("Bruno Neri", "2027-01-16")
        self.assertEqual(self.ask("riprendiamo Barca"), ["fermo. Costa troppo."])
        self.assertEqual(self.ask("scrivo a Bruno Neri"), ["Pranzo"])

    def test_never_more_than_two(self):
        for i in range(6):
            self.fact(testo=f"sensore della centralina {i}")
        self.assertEqual(len(self.ask("quale sensore metto nella centralina nuova")), 2)

    def test_only_what_the_key_may_read(self):
        self.fact("Segreta")
        self.assertEqual(self.ask("quale sensore metto nella centralina nuova", grants={**CLAUDE, "scopes": ["Private"]}), [])

    def test_a_slow_model_or_a_silent_hub_do_not_stop_it(self):
        self.fact("Bruno Neri", tipo="promessa", testo="Mandare il preventivo")
        self.r.hub_memory = mock.Mock(side_effect=OSError)
        with self.assertRaises(OSError):
            self.r.refresh()
        self.embed.side_effect = lambda t: time.sleep(1)
        start = time.monotonic()
        self.assertEqual(self.ask("oggi pomeriggio finalmente vedo Bruno Neri in ufficio"), ["Mandare il preventivo"])
        self.assertLess(time.monotonic() - start, 0.8)

    def test_only_new_texts_are_embedded_and_corrections_replace_the_old(self):
        self.fact()
        n = self.embed.call_count
        self.r.refresh()
        self.assertEqual(self.embed.call_count, n)
        self.facts[0]["testo"] = "corretto"
        self.r.refresh()
        self.assertEqual(self.r.db.execute("SELECT count(*) FROM vettori").fetchone()[0], 1)

    def test_naming_warms_and_the_text_is_not_kept(self):
        self.cold()
        self.ask("Bruno Neri ha una cosa riservatissima da dire")
        self.assertGreater(self.a(self.ids["Bruno Neri"]), 0.2)
        for db in (self.r.db, self.heat.db):
            self.assertNotIn("riservatissima", "\n".join(db.iterdump()))

    def test_the_start_of_a_conversation(self):
        self.fact("Stazione meteo")
        a = self.p.avvio(CLAUDE, "progetti/meteo/sotto")
        self.assertEqual((a["nota"], a["da_confermare"][0]["tipo"]), ("Stazione meteo", "decisione"))
        self.assertEqual(self.p.avvio(CLAUDE, "altrove"), {})
        self.r._pool.shutdown(wait=True)
        self.embed.assert_any_call(["."])

    def test_who_may_tell_how_it_went(self):
        self.fact()
        n = self.p.richiama(CLAUDE, "quale sensore metto nella centralina nuova", "c1")["richiami"][0]["id"]
        self.assertEqual(self.p.esito(CLAUDE, n, "non_serve"), {"esito": "fatto"})
        self.now += 40 * 86400
        self.assertEqual(self.ask("quale sensore metto nella centralina nuova", "c9"), [])
        with self.assertRaises(GateDenied):
            self.p.esito({**CLAUDE, "tickets": []}, n, "serve")
