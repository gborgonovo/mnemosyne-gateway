"""Heat: what warms, how far it runs, what it learns, and what survives a rebuild.

Run: python3 -m unittest tests/test_heat.py
"""
import json
import os
from datetime import date
import shutil
import sys
import tempfile
import unittest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import yaml

from core import node_service, thermal_backup
from core.attention import AttentionModel
from core.gate import Gate, GateDenied, TicketRequired
from core.heat import DAY, HeatError
from core.kuzu_manager import KuzuManager
from core.notebook import Notebook, NotebookError
from gateway import heat_ports
from workers.file_watcher import WikiSyncHandler

ALL = {"scopes": ["Private", "Internal", "Public"], "read": ["*"], "write": ["*"]}
CLAUDE = {**ALL, "agent": "claudecode", "tickets": ["voce"]}
MORNING = {**ALL, "agent": "mattino"}
RULES = {"cartelle": [
    {"cartella": "Diario", "origine": "proprietario", "voce": True},
    {"cartella": "App", "origine": "proprietario", "app": "gestionale"},
    {"cartella": "Collaboratori/Aiutante", "origine": "assistente", "quaderno": "Aiutante"},
    {"cartella": "Registri", "origine": "programma"}], "code": ["scheda progetto"]}


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class FakeVectors:
    def __init__(self): self.meta = {}
    def get_node(self, n): return {"metadata": self.meta[n], "name": n} if n in self.meta else None
    def upsert_node(self, n, body, fm, display_name=None): self.meta[n] = dict(fm)
    def update_metadata(self, n, fm, display_name=None): self.meta[n] = dict(fm)
    def delete_node(self, n): self.meta.pop(n, None)
    def list_nodes(self): return [{"name": n, "metadata": m} for n, m in self.meta.items()]


class PortsStub:
    def __init__(self, nb): self.notebook = nb


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.addCleanup(node_service.protect, None)
        self.vault, self.data = os.path.join(self.dir, "vault"), os.path.join(self.dir, "data")
        self.now = 1_800_000_000.0
        self.rels = {}
        self.write_rules(RULES)

    def write_rules(self, rules):
        path = os.path.join(self.vault, "Quaderno", "Regole", "origini.yaml")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(rules, f, allow_unicode=True)

    def put(self, rel, body="testo", **fm):
        path = os.path.join(self.vault, rel + ".md")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        head = {"title": os.path.basename(rel), "type": "Reference", "scope": "Private",
                "created_at": "2026-01-01", **fm}
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"---\n{yaml.dump(head, allow_unicode=True)}---\n{body}\n")
        return path

    def boot(self):
        """What the gateway does at start, on the same folders."""
        self.kuzu_path = os.path.join(self.data, "kuzu_main")
        graph_is_new = not os.path.exists(self.kuzu_path)
        self.kuzu = KuzuManager(self.kuzu_path, buffer_pool_size=256 * 1024 * 1024)
        self.addCleanup(lambda k=self.kuzu: k.close())
        self.am = AttentionModel(self.kuzu, config={})
        self.nb = Notebook(self.vault, owner="Ada")
        self.nb.ensure_layout()
        node_service.protect(self.nb)
        self.ports = heat_ports.build({"heat": {"enabled": True, "machine_agents": ["mattino"]}},
                                      self.vault, self.data, self.am, PortsStub(self.nb))
        self.heat = self.am.heat
        self.heat.clock = lambda: self.now
        self.w = WikiSyncHandler(self.kuzu, FakeVectors(), self.vault, am=self.am)
        self.w.origins = self.ports.origins
        self.w._build_basename_index()
        for root, _, files in os.walk(self.vault):
            for f in files:
                if f.endswith(".md"):
                    self.w._sync_file(os.path.join(root, f), is_startup_sync=True)
        self.snap = os.path.join(self.vault, "_system", "thermal_state.json")
        os.makedirs(os.path.dirname(self.snap), exist_ok=True)
        self.ports.start(self.snap, graph_is_new)
        self.gate = Gate(self.nb, lambda p: {"proposta": 1})

    def a(self, node): return self.kuzu.get_node(node)["activation_level"]

    def cold(self):
        for n in self.kuzu.get_all_nodes():
            self.kuzu.update_activation(n["name"], 0.0)

    def house(self):
        """The case the project was born with: a broken pipe brings budget, opening and mortgage."""
        self.put("Casa/Tubo rotto", "vedi [[Budget arredo]]", origine="proprietario")
        self.put("Casa/Budget arredo", "vedi [[Apertura]] e [[Mutuo]]", origine="proprietario")
        self.put("Casa/Apertura", origine="proprietario")
        self.put("Casa/Mutuo", origine="proprietario")
        for i in range(60):
            self.put(f"Altro/Nota {i}", f"vedi [[Nota {i + 1}]]" if i < 59 else "fine")


class TestSpread(Base):
    def test_the_pipe_brings_the_mortgage_and_leaves_the_rest_alone(self):
        self.house(); self.boot(); self.cold()
        r = self.ports.riprendi(CLAUDE, ["tubo rotto"], "si è rotto un tubo", "c1")
        self.assertEqual({x["id"] for x in r["si_scaldano"]},
                         {"casa__budget_arredo", "casa__apertura", "casa__mutuo"})
        self.assertEqual(next(x["perche"] for x in r["si_scaldano"] if x["id"] == "casa__mutuo"),
                         "Mutuo ← Budget arredo ← Tubo rotto")
        self.assertGreater(self.a("casa__budget_arredo"), self.a("casa__mutuo"))
        self.assertEqual(sum(self.a(n["name"]) > 0 for n in self.kuzu.get_all_nodes()), 4)

    def test_a_project_warms_its_task_more_than_the_reverse(self):
        self.put("P"); self.put("T", relations=[{"target": "P", "type": "PART_OF", "source": "user"}])
        self.boot()
        down, up = self.heat.spread("p", 0.5)["t"][0], self.heat.spread("t", 0.5)["p"][0]
        self.assertAlmostEqual(down, 2 * up)

    def test_strongest_path_not_the_sum(self):
        self.put("A", "[[B]] [[C]]"); self.put("B", "[[D]]"); self.put("C", "[[D]]"); self.put("D")
        self.boot()
        s = self.heat.cfg["strength"]["importata"] * 0.5
        self.assertAlmostEqual(self.heat.spread("a", 0.5)["d"][0], 0.5 * s * s)

    def test_three_steps_at_most_and_hubs_share(self):
        for i in range(6):
            self.put(f"N{i}", f"[[N{i + 1}]]" if i < 5 else "x", origine="proprietario")
        self.put("Hub", " ".join(f"[[F{i}]]" for i in range(80)), origine="proprietario")
        for i in range(80):
            self.put(f"F{i}")
        self.boot()
        self.heat.cfg["min_push"] = 0.0001
        self.assertEqual(set(self.heat.spread("n0", 1.0)), {"n1", "n2", "n3"})
        self.assertLess(self.heat.spread("hub", 1.0)["f1"][0], self.heat.spread("n0", 1.0)["n1"][0] / 3)

    def test_missing_targets_and_similarity_carry_nothing(self):
        self.put("A", "[[Mai scritta]]"); self.put("B"); self.boot()
        self.kuzu.add_edge("a", "b", "SEMANTICALLY_RELATED", 0.9)
        self.assertEqual(self.heat.spread("a", 1.0), {})


class TestWhatWarms(Base):
    def test_writing_warms_programs_and_collaborators_do_not(self):
        paths = {k: self.put(k) for k in ("Mia", "Registri/R", "Collaboratori/Aiutante/X")}
        self.boot(); self.cold()
        for k in paths:
            self.w._sync_file(self.put(k, "testo cambiato"))
        self.assertAlmostEqual(self.a("mia"), 0.5)
        self.assertEqual(self.a("registri__r"), 0)
        self.assertEqual(self.a("collaboratori__aiutante__x"), 0)

    def test_saving_twice_counts_once_and_a_bulk_change_stops_counting(self):
        self.put("Mia"); self.boot(); self.cold()
        self.w._sync_file(self.put("Mia", "uno")); self.w._sync_file(self.put("Mia", "due"))
        self.assertAlmostEqual(self.a("mia"), 0.5)
        for i in range(30):
            self.w._sync_file(self.put(f"N{i}", "x"))
        self.assertEqual(sum(self.a(f"n{i}") > 0 for i in range(30)), 14)

    def test_searches_do_not_warm_unless_the_note_is_named(self):
        self.put("Stazione meteo"); self.boot(); self.cold()
        before = self.kuzu.get_node("stazione_meteo")["last_interaction"]
        self.am.record_search("stazione_meteo", "sensori per il tempo", "claudecode")
        self.am.record_search("stazione_meteo", "stazione meteo", "mattino")
        self.assertEqual(self.a("stazione_meteo"), 0)
        self.assertEqual(self.kuzu.get_node("stazione_meteo")["last_interaction"], before)
        self.am.record_search("stazione_meteo", "Stazione Meteo", "claudecode")
        self.assertAlmostEqual(self.a("stazione_meteo"), 0.2)

    def test_a_machine_key_cannot_warm(self):
        self.put("A"); self.boot(); self.cold()
        self.ports.riprendi(MORNING, ["A"], "x")
        self.assertEqual(self.a("a"), 0)


class TestLearning(Base):
    def strength(self, a, b):
        r = self.heat.db.execute("SELECT * FROM legami WHERE da=? AND a=?", (a, b)).fetchone()
        return self.heat._strength(r, self.now)

    def test_links_start_from_who_made_them(self):
        self.put("A", "[[B]]", origine="proprietario", relations=[
            {"target": "C", "type": "RELATED_TO", "source": "llm"}, {"target": "B", "type": "ABOUT", "source": "llm"}])
        self.put("B"); self.put("C"); self.boot()
        self.assertAlmostEqual(self.strength("a", "b"), 0.8)
        self.assertAlmostEqual(self.strength("a", "c"), 0.2)

    def test_together_strengthens_once_a_day_and_survives_a_sync(self):
        p = self.put("A", "[[B]]"); self.put("B"); self.boot()
        for _ in range(3):
            self.ports.riprendi(CLAUDE, ["A", "B"], "x", "c1"); self.now += 3600
        self.assertAlmostEqual(self.strength("a", "b"), 0.62, places=3)
        self.w._sync_file(p)
        self.assertAlmostEqual(self.strength("a", "b"), 0.62, places=3)

    def test_unused_links_fade_but_the_owners_keep_a_floor(self):
        self.put("A", "[[B]]", origine="proprietario"); self.put("B", "[[C]]"); self.put("C"); self.boot()
        self.now += 180 * DAY
        self.assertAlmostEqual(self.strength("a", "b"), 0.65, places=2)
        self.assertAlmostEqual(self.strength("b", "c"), 0.30, places=2)
        self.now += 5000 * DAY
        self.assertAlmostEqual(self.strength("a", "b"), 0.5, places=2)


class TestCooling(Base):
    def test_each_at_its_own_pace(self):
        self.put("Normale"); self.put("Lenta", ritmo=400); self.put("Fatta", status="done")
        self.put("Imperativa", imperativo=True); self.put("Viva"); self.boot()
        for n in ("normale", "lenta", "fatta", "imperativa", "viva"):
            self.kuzu.seed_activation(n, 1.0, self.now)
        self.heat.keep_alive("viva")
        self.now += 40 * DAY
        self.heat.decay()
        self.assertAlmostEqual(self.a("normale"), 0.5, delta=0.02)
        self.assertGreater(self.a("lenta"), 0.9)
        self.assertLess(self.a("fatta"), 0.05)
        self.assertEqual((self.a("imperativa"), self.a("viva")), (1.0, 1.0))

    def test_not_now_loses_nothing_and_comes_back_on_its_date(self):
        self.put("A", "[[B]]"); self.put("B"); self.boot()
        self.kuzu.seed_activation("b", 0.7, self.now)
        day = self.heat._stamp(self.now + 60 * DAY)[:10]
        self.ports.comando(CLAUDE, "non_adesso", "B", fino_a=day, parole="non adesso")
        self.assertEqual(self.a("b"), 0)
        self.assertEqual(self.ports.riprendi(CLAUDE, ["A"], "x")["si_scaldano"], [])
        self.now += 30 * DAY; self.heat.decay(); self.assertEqual(self.a("b"), 0)
        self.now += 31 * DAY; self.heat.decay(); self.assertAlmostEqual(self.a("b"), 0.7)

    def test_naming_it_ends_the_pause(self):
        self.put("A"); self.boot(); self.kuzu.seed_activation("a", 0.4, self.now)
        self.heat.not_now("a")
        self.ports.riprendi(CLAUDE, ["A"], "torniamo su A")
        self.assertAlmostEqual(self.a("a"), 0.4 + 0.3 * 0.6)


class TestCommands(Base):
    def test_change_subject_takes_back_only_this_conversation(self):
        self.house(); self.boot(); self.cold()
        self.ports.riprendi(CLAUDE, ["Mutuo"], "x", "ieri"); kept = self.a("casa__mutuo")
        self.ports.riprendi(CLAUDE, ["Tubo rotto"], "x", "oggi")
        self.ports.comando(CLAUDE, "cambia_argomento", conversazione="oggi")
        self.assertAlmostEqual(self.a("casa__tubo_rotto"), 0)
        self.assertAlmostEqual(self.a("casa__mutuo"), kept)

    def test_unrelated_stays_unrelated_after_a_sync(self):
        p = self.put("A", "[[B]]"); self.put("B"); self.boot()
        self.ports.comando(CLAUDE, "non_c_entrano", "A", altra="B")
        self.w._sync_file(p)
        self.assertEqual(self.heat.spread("a", 1.0), {})

    def test_why_gives_the_path_and_the_words(self):
        self.house(); self.boot()
        self.ports.riprendi(CLAUDE, ["Tubo rotto"], "si è rotto un tubo", "c1")
        r = self.ports.comando(CLAUDE, "perche", "Mutuo")
        self.assertEqual((r["perche"], r["parole"]), ("Mutuo ← Budget arredo ← Tubo rotto", "si è rotto un tubo"))

    def test_who_may_command_and_what_a_key_may_see(self):
        self.house(); self.boot()
        for args in (("viva", "Mutuo"), ("non_adesso", "Mutuo"), ("cambia_argomento",)):
            with self.assertRaises(GateDenied):
                self.ports.comando(MORNING, *args)
        narrow = {**CLAUDE, "read": ["Altro"]}
        r = self.ports.riprendi(narrow, ["Tubo rotto", "Nota 5"], "x")
        self.assertEqual(len(r["non_trovate"]), 1)
        self.assertTrue(all(x["id"].startswith("altro__") for x in r["si_scaldano"]))
        with self.assertRaises(HeatError):
            self.ports.comando(CLAUDE, "non_adesso", "Mutuo", fino_a="domani")


class TestImport(Base):
    def test_every_note_with_its_origin_no_push_and_only_once(self):
        self.house(); self.put("Diario/Giorno"); self.put("Registri/R"); self.put("Vuota", "")
        self.put("Clienti/C", created_by="programmino")
        before = {}
        for root, _, files in os.walk(self.vault):
            for f in files:
                if f.endswith(".md"):
                    before[os.path.join(root, f)] = read(os.path.join(root, f))
        self.boot()
        report = json.loads(read(os.path.join(self.vault, "_system", "importazione.json")))
        origins = {n["nota"]: n["origine"] for n in report["note"]}
        self.assertEqual(len(origins), len(before))
        self.assertEqual([origins[k] for k in ("diario__giorno", "registri__r", "clienti__c", "altro__nota_1")],
                         ["proprietario", "programma", "programma", "importata"])
        self.assertIn("Vuota.md", report["da_guardare"]["vuote"])
        self.assertEqual(self.heat.db.execute("SELECT COUNT(*) FROM eventi").fetchone()[0], 0)
        self.assertEqual({p: read(p) for p in before}, before)
        links = self.heat.db.execute("SELECT COUNT(*) FROM legami").fetchone()[0]
        self.assertIsNone(self.heat.import_vault())
        self.heat.import_vault(force=True)
        self.assertEqual(self.heat.db.execute("SELECT COUNT(*) FROM legami").fetchone()[0], links)

    def test_heat_follows_the_last_touch(self):
        day = lambda ago: self.heat_day(ago)
        self.put("Vecchia", created_at=day(400)); self.put("Recente", created_at=day(3)); self.boot()
        self.assertLess(self.a("vecchia"), 0.01)
        self.assertGreater(self.a("recente"), 0.5)

    def heat_day(self, ago):
        return date.fromtimestamp(self.now - ago * DAY).isoformat()

    def test_other_names(self):
        self.put("Casa sul fiume", aliases=["CF", "la casa"]); self.put("Barca - scheda progetto")
        self.put("A", "[[CF]] e [[Barca]] e [[Doppia]]"); self.put("Doppia")
        self.put("Quaderno/Temi/Doppia"); self.boot()
        self.assertEqual(set(self.heat.spread("a", 1.0)),
                         {"casa_sul_fiume", "barca_scheda_progetto", "quaderno__temi__doppia"})

    def test_a_link_by_full_id_reaches_the_note(self):
        self.put("App/Area/orto-7"); self.put("App/compito-1", relations=[
            {"target": "app__area__orto_7", "type": "LOCATED_IN", "source": "user"},
            {"target": "app_area_orto_7", "type": "ABOUT", "source": "llm"}])
        self.boot()
        self.assertEqual(set(self.heat.spread("app__compito_1", 1.0)), {"app__area__orto_7"})

    def test_older_notes_take_the_owners_lines_and_are_then_protected(self):
        self.put("Persone/Bea", "# Bea\n\nIdraulica."); self.put("App/Compito"); self.put("Diario/Giorno"); self.boot()
        op = {"azione": "storia", "nota": "Bea", "testo": "le ho telefonato"}
        node_service.upsert(self.vault, "Bea", "# Bea\n\nIdraulica, di Lodi.", {})
        self.assertEqual(self.gate.write(op, {"tipo": "voce", "parole": "ho telefonato a Bea"}, CLAUDE)["esito"], "scritta")
        with self.assertRaises(TicketRequired):
            node_service.upsert(self.vault, "Bea", "riscrivo tutto", {})
        with self.assertRaises(TicketRequired):
            node_service.upsert(self.vault, "Giorno", "riscrivo tutto", {})
        with self.assertRaises(NotebookError):
            self.gate.write({**op, "nota": "Compito"}, {"tipo": "voce", "parole": "x"}, CLAUDE)
        node_service.upsert(self.vault, "Pensiero", "# Pensiero\n\nx", {}, folder="Diario")
        self.assertIn("origine: assistente", read(os.path.join(self.vault, "Diario", "Pensiero.md")))


class TestSurvival(Base):
    def test_state_comes_back_after_losing_every_index(self):
        self.house(); self.boot()
        self.ports.riprendi(CLAUDE, ["Tubo rotto", "Budget arredo"], "x", "c1")
        self.heat.not_now("casa__apertura"); self.heat.unrelated("altro__nota_1", "altro__nota_2")
        state, links = {n["name"]: n["activation_level"] for n in self.kuzu.get_all_nodes()}, self.heat.snapshot()
        thermal_backup.export(self.kuzu, self.snap, self.heat)
        self.kuzu.close(); self.heat.close(); shutil.rmtree(self.data)
        self.boot()
        self.assertEqual({n["name"]: n["activation_level"] for n in self.kuzu.get_all_nodes()}, state)
        self.assertEqual(self.heat.snapshot(), links)
        self.assertEqual(self.heat.spread("altro__nota_1", 1.0).get("altro__nota_2"), None)

    def test_moving_a_file_keeps_its_heat(self):
        p = self.put("A", "[[B]]"); self.put("B"); self.boot()
        self.ports.riprendi(CLAUDE, ["A", "B"], "x", "c1"); before = self.a("a")
        os.makedirs(os.path.join(self.vault, "Nuova")); dest = os.path.join(self.vault, "Nuova", "A.md")
        os.rename(p, dest)
        from types import SimpleNamespace
        self.w.on_moved(SimpleNamespace(is_directory=False, src_path=p, dest_path=dest))
        self.assertAlmostEqual(self.a("nuova__a"), before)
        self.assertIn("b", self.heat.spread("nuova__a", 1.0))


if __name__ == "__main__":
    unittest.main()
