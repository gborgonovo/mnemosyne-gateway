"""The notebook and its gate: what gets in, with which ticket, and what stays out.

Run: python3 -m unittest tests/test_notebook.py
"""
import glob
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import yaml

from core import node_service
from core.gate import Gate, GateDenied, TicketRequired, fingerprint
from core.hub_client import HubClient, HubUnavailable
from core.notebook import Note, Notebook, NotebookError, fold

ALL = {"scopes": ["Private", "Internal", "Public"], "read": ["*"], "write": ["*"]}
CLAUDE = {**ALL, "agent": "claudecode", "tickets": ["voce"]}
HUB = {**ALL, "write": ["Quaderno"], "agent": "hub", "tickets": ["conferma", "regola"]}
OLD_KEY = {**ALL, "agent": "alfred"}
ANALYST = {**ALL, "write": [], "agent": "indagatore"}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.addCleanup(node_service.protect, None)
        self.nb = Notebook(self.dir)
        self.nb.ensure_layout()
        node_service.protect(self.nb)
        self.proposals = []
        self.gate = Gate(self.nb, lambda p: self.proposals.append(p) or {"proposta": len(self.proposals)})

    def say(self, azione, nota, testo="", parole="l'ho detto io", **kw):
        return self.gate.write({"azione": azione, "nota": nota, "testo": testo, **kw},
                               {"tipo": "voce", "parole": parole}, CLAUDE)

    def meteo(self, **kw):
        return self.say("crea", "Stazione meteo", "scelgo il sensore", tipo="Progetto", stato="attivo",
                        data="2026-09-20", alias=["centralina meteo"], **kw)

    def text(self, name="Stazione meteo"):
        with open(self.nb.find(name)["path"], encoding="utf-8") as f:
            return f.read()

    def confirm(self, op, proposta="1@2026-12-30", **ticket):
        return self.gate.write(op, {"tipo": "conferma", "proposta": proposta, "risposta": 1, "parole": "sì",
                                    "impronta": fingerprint(op), **ticket}, HUB)


class TestTickets(Base):
    def test_voice_enters_with_origin_and_date(self):
        self.meteo()
        self.say("storia", "Stazione meteo", "comprato il sensore", "ho comprato il sensore", data="2026-10-01")
        self.assertIn("- 2026-10-01: comprato il sensore ^s1", self.text())
        rec = self.nb.provenance(self.nb.find("Stazione meteo")["path"])[-1]
        self.assertEqual((rec["ancora"], rec["biglietto"], rec["da"], rec["parole"]),
                         ("s1", "voce", "claudecode", "ho comprato il sensore"))
        self.assertTrue(rec["entrata"])

    def test_assistant_initiative_stays_out(self):
        self.meteo()
        before = self.text()
        op = {"azione": "storia", "nota": "Stazione meteo", "testo": "conviene un sensore a batteria"}
        for ticket in (None, {"tipo": "voce", "parole": "  "}):
            self.assertEqual(self.gate.write(op, ticket, CLAUDE)["esito"], "in_attesa")
        self.assertEqual(self.text(), before)
        self.assertEqual(self.proposals[0]["da"], "claudecode")
        self.assertIn("data", self.proposals[0]["operazione"])

    def test_keys_without_the_ticket_are_refused(self):
        self.meteo()
        op = {"azione": "storia", "nota": "Stazione meteo", "testo": "x"}
        for grants, ticket in ((OLD_KEY, "voce"), (CLAUDE, "conferma"), (CLAUDE, "regola"), (HUB, "voce")):
            with self.assertRaises(GateDenied):
                self.gate.write(op, {"tipo": ticket, "parole": "sì"}, grants)

    def test_analyst_is_refused_by_the_core(self):
        self.meteo()
        for ticket in (None, {"tipo": "voce", "parole": "sì"}):
            with self.assertRaises(GateDenied):
                self.gate.write({"azione": "storia", "nota": "Stazione meteo", "testo": "x"}, ticket, ANALYST)
        self.assertEqual(self.proposals, [])

    def test_scope_is_respected(self):
        self.meteo()
        public_only = {**CLAUDE, "scopes": ["Public"]}
        with self.assertRaises(GateDenied):
            self.gate.write({"azione": "storia", "nota": "Stazione meteo", "testo": "x"},
                            {"tipo": "voce", "parole": "x"}, public_only)

    def test_confirmation_enters_once_and_only_as_confirmed(self):
        self.meteo()
        op = {"azione": "storia", "nota": "Stazione meteo", "testo": "scelto il sensore", "data": "2026-10-02"}
        self.assertEqual(self.confirm(op)["esito"], "scritta")
        self.assertEqual(self.confirm(op)["esito"], "gia_entrata")
        self.assertEqual(self.text().count("scelto il sensore"), 1)
        with self.assertRaises(GateDenied):
            self.confirm({**op, "testo": "altro"}, proposta="2@x", impronta=fingerprint(op))

    def test_confirmed_creation_can_be_repeated(self):
        op = {"azione": "crea", "nota": "Orto", "tipo": "Progetto", "data": "2026-10-02"}
        self.assertEqual(self.confirm(op)["esito"], "creata")
        self.assertEqual(self.confirm(op)["esito"], "gia_entrata")

    def test_rule_off_by_default_then_on(self):
        self.meteo()
        op = {"azione": "informazione", "nota": "Stazione meteo", "testo": "sta a nord", "fatto": "luogo"}
        ticket = {"tipo": "regola", "regola": "fatti_con_fonte", "fonte": "verbale:1", "citazione": "sta a nord"}
        with self.assertRaises(GateDenied):
            self.gate.write(op, ticket, HUB)
        with open(self.nb.rules_path, encoding="utf-8") as f:
            text = f.read()
        with open(self.nb.rules_path, "w", encoding="utf-8") as f:
            f.write(text.replace("attiva: false", "attiva: true"))
        self.gate.write(op, ticket, HUB)
        note = Note.parse(self.text())
        self.assertEqual(note.frontmatter["machine_body_hash"], note.body_hash())  # does not warm
        for bad_op, bad_ticket in ((op, {**ticket, "citazione": ""}), ({**op, "fatto": "opinione"}, ticket),
                                   ({**op, "nota": "Mai vista"}, ticket)):
            with self.assertRaises((GateDenied, NotebookError)):
                self.gate.write(bad_op, bad_ticket, HUB)
        self.say("storia", "Stazione meteo", "ci sono tornato")
        self.assertNotIn("machine_body_hash", self.text())  # the owner's voice does

    def test_credentials_are_refused(self):
        self.meteo()
        for secret in ("la password: hunter2abc", "usa sk-abcdefghij0123456789ABCD", "token=9f8e7d6c5b"):
            with self.assertRaises(NotebookError):
                self.say("storia", "Stazione meteo", secret)
        self.say("storia", "Stazione meteo", "cambiata la password del router")


class TestNote(Base):
    def test_position_moves_down_with_its_origin(self):
        self.meteo()
        self.say("posizione", "centralina meteo", "ferma. D'inverno non ci vado.", "fermiamola", data="2026-12-16")
        note = Note.parse(self.text())
        self.assertEqual(note.position()["stato"], "fermo")
        self.assertIn("- 2026-09-20: attivo. scelgo il sensore ^s1", note.body())
        moved = [r for r in self.nb.provenance(self.nb.find("Stazione meteo")["path"]) if r["ancora"] == "s1"][0]
        self.assertEqual((moved["era"], moved["parole"]), ("posizione", "l'ho detto io"))

    def test_late_confirmation_does_not_overwrite_a_newer_position(self):
        self.meteo()
        self.say("posizione", "Stazione meteo", "chiusa. Finita.", data="2026-12-20")
        self.confirm({"azione": "posizione", "nota": "Stazione meteo", "testo": "ferma. Aspetto.", "data": "2026-12-10"})
        self.assertEqual(Note.parse(self.text()).position()["stato"], "chiuso")
        self.assertIn("2026-12-10: ferma. Aspetto.", self.text())

    def test_project_needs_a_state_people_do_not(self):
        self.meteo()
        with self.assertRaises(NotebookError):
            self.say("posizione", "Stazione meteo", "boh")
        self.say("crea", "Anna Prova", "la sento ogni tanto", tipo="Persona")
        self.assertIsNone(self.nb.find("anna prova")["posizione"]["stato"])

    def test_history_is_ordered_by_date(self):
        self.meteo()
        for day in ("2026-11-01", "2026-10-01", "2026-12-01"):
            self.say("storia", "Stazione meteo", f"giorno {day}", data=day)
        days = [l[2:12] for l in self.text().split("\n") if l.startswith("- 2026")]
        self.assertEqual(days, sorted(days))

    def test_hand_edits_are_kept_and_recognised(self):
        self.meteo()
        path = self.nb.find("Stazione meteo")["path"]
        self.say("storia", "Stazione meteo", "comprato il sensore", data="2026-10-01")
        text = self.text().replace("comprato il sensore", "comprato il sensore nuovo") + "- 2026-10-05: montato il palo\n"
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        self.say("informazione", "Stazione meteo", "sta a nord")
        self.assertIn("montato il palo ^s2", self.text())
        self.assertLess(self.text().index("## Informazioni"), self.text().index("## Storia"))
        by_hand = [r for r in self.nb.provenance(path) if r["biglietto"] == "a_mano"]
        self.assertEqual([(r["ancora"], r.get("modificata", False)) for r in by_hand], [("s1", True), ("s2", False)])

    def test_anchors_are_never_reused(self):
        self.meteo()
        path = self.nb.find("Stazione meteo")["path"]
        self.say("storia", "Stazione meteo", "da togliere", data="2026-10-01")
        text = "\n".join(l for l in self.text().split("\n") if "da togliere" not in l)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        self.say("storia", "Stazione meteo", "nuova", data="2026-10-02")
        self.assertIn("nuova ^s2", self.text())

    def test_free_note_is_valid(self):
        path = os.path.join(self.nb.root, "Temi", "Libera.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write("Solo un pensiero.\n\nE un altro.")
        self.say("storia", "Libera", "ripresa", data="2026-10-02")
        self.assertIn("Solo un pensiero.\n\nE un altro.\n\n## Storia\n- 2026-10-02: ripresa ^s1", self.text("Libera"))

    def test_names_aliases_and_ambiguity(self):
        self.meteo()
        self.assertEqual(self.nb.find("CENTRALINA  meteo")["id"], "quaderno__progetti__stazione_meteo")
        self.assertEqual(fold("Città-Felicità"), "citta felicita")
        with self.assertRaises(NotebookError):
            self.meteo()
        self.say("crea", "Meteo", tipo="Tema", alias=["centralina meteo"])
        self.assertEqual(self.nb.overlaps()[0]["nome"], "centralina meteo")
        with self.assertRaises(NotebookError):
            self.say("storia", "centralina meteo", "quale?")

    def test_new_note_needs_to_be_asked_for(self):
        with self.assertRaises(NotebookError):
            self.say("storia", "Mai vista", "x")

    def test_failed_write_leaves_no_provenance(self):
        self.meteo()
        path = self.nb.find("Stazione meteo")["path"]
        before = self.nb.provenance(path)
        with mock.patch("core.notebook.atomic_write", side_effect=OSError("disco pieno")):
            with self.assertRaises(OSError):
                self.say("storia", "Stazione meteo", "x")
        self.assertEqual(self.nb.provenance(path), before)


class TestOlderTools(Base):
    def test_update_becomes_a_proposal(self):
        self.meteo()
        before = self.text()
        with self.assertRaises(TicketRequired) as cm:
            node_service.update_node(self.dir, "Stazione meteo", frontmatter_updates={"status": "done"})
        self.assertNotIn("corpo", cm.exception.operation)
        self.assertEqual(self.text(), before)

    def test_confirmed_rewrite_and_stale_rewrite(self):
        self.meteo()
        with self.assertRaises(TicketRequired) as cm:
            node_service.update_node(self.dir, "Stazione meteo",
                                     content="Posizione (2026-12-01): fermo. Basta.\n\nTesto nuovo.")
        op = self.gate._clean(cm.exception.operation)
        self.assertEqual(self.confirm(op)["esito"], "scritta")
        self.assertEqual(self.confirm(op)["esito"], "gia_entrata")
        self.assertIn("2026-09-20: attivo. scelgo il sensore", self.text())
        self.assertIn("Testo nuovo.", self.text())
        with self.assertRaises(NotebookError):  # written against a text that is gone
            self.confirm(op, proposta="9@x")

    def test_delete_and_folders_are_refused(self):
        self.meteo()
        with self.assertRaises(ValueError):
            node_service.delete_node_file(self.dir, "Stazione meteo")
        with self.assertRaises(ValueError):
            node_service.create_project(self.dir, "X", parent="Quaderno/Progetti")
        with self.assertRaises(ValueError):
            node_service.upsert(self.dir, "Nuova", "x", {}, folder="Quaderno/Progetti")

    def test_homonyms_do_not_disturb_the_older_tools(self):
        self.meteo()
        os.makedirs(os.path.join(self.dir, "Vecchie"))
        name, action = node_service.upsert(self.dir, "Stazione meteo", "nodo di prima", {}, folder="Vecchie")
        self.assertEqual((name, action), ("vecchie__stazione_meteo", "created"))
        self.assertEqual(node_service.upsert(self.dir, "Stazione meteo", "ancora", {})[1], "updated")
        self.assertIn("Vecchie", node_service.find_node_file(self.dir, "Stazione meteo"))

    def test_folder_defaults_keep_hand_notes_private(self):
        for path in glob.glob(os.path.join(self.nb.root, "*", "_defaults.yaml")):
            with open(path) as f:
                d = yaml.safe_load(f)
            self.assertEqual((d["scope"], d["enrichment"]), ("Private", "skip"))


class TestHubClient(unittest.TestCase):
    def test_proposal_survives_a_silent_hub(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        c = HubClient("http://127.0.0.1:1", "k", os.path.join(d, "spool.jsonl"), timeout=0.2)
        self.assertIsNone(c.propose({"operazione": {"nota": "a"}})["proposta"])
        self.assertIsNone(c.propose({"operazione": {"nota": "b"}})["proposta"])
        self.assertEqual(c.flush(), 0)
        sent = []

        def one_then_down(method, path, json=None, **kw):
            if sent:
                raise HubUnavailable()
            sent.append(json)
            return {"id": 1}
        with mock.patch.object(c, "call", one_then_down):
            self.assertEqual(c.flush(), 1)
        with open(c.spool_path) as f:
            self.assertEqual([json.loads(l)["operazione"]["nota"] for l in f], ["b"])


class TestMcpTools(unittest.TestCase):
    def test_waiting_for_the_hub_leaves_the_event_loop_free(self):
        """The hub calls the gateway back while answering: a blocked loop is a deadlock."""
        import asyncio
        import threading
        from mcp.server.fastmcp import FastMCP
        from gateway.notebook_ports import NotebookPorts

        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        called_back = threading.Event()
        hub = mock.Mock()
        hub.call.side_effect = lambda *a, **kw: {"proposte": called_back.wait(5)}
        mcp = FastMCP("t")
        NotebookPorts(Notebook(d), hub).install_mcp(mcp)

        async def scenario():
            tool = asyncio.create_task(mcp.call_tool("in_attesa", {}))
            await asyncio.sleep(0.1)
            called_back.set()
            return await tool
        self.assertIn("true", str(asyncio.run(scenario())))


if __name__ == "__main__":
    unittest.main()
