"""Heat, at the ports: take a subject up again, and the owner's commands over it.

  riprendi   the owner is talking about these things: warm them, get what they bring along
  calore     keep alive, not now, change subject, unrelated, why

Also the first start: importing the vault that was there before the notebook.
"""
import json
import logging
import os
from typing import List, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from core import thermal_backup
from core.authz import filter_by_read, territory_allows
from core.activity import Recognizer
from core.gate import GateDenied
from core.heat import Heat, HeatError
from core.mcp_auth import current_grants
from core.notebook import NotebookError
from core.origins import Origins
from core.utils import atomic_write
from gateway.notebook_ports import NotebookPorts

logger = logging.getLogger(__name__)

COMMANDS = ("viva", "non_adesso", "normale", "cambia_argomento", "non_c_entrano", "perche")
NOT_FOUND = "Non trovo una nota per '{}'."


def build(config: dict, knowledge_dir: str, data_dir: str, am, notebook_ports) -> Optional["HeatPorts"]:
    """The heat, wired into the attention model and the notebook, or None when off."""
    cfg = config.get("heat") or {}
    if not cfg.get("enabled", False):
        return None
    if not notebook_ports:
        raise ValueError("heat.enabled needs notebook.enabled")
    notebook = notebook_ports.notebook
    origins = Origins(knowledge_dir, os.path.join(notebook.root, "Regole", "origini.yaml"),
                      notebook.owner, notebook.folder)
    notebook.origins = origins
    db_path = os.path.join(data_dir, "calore.db")
    is_new = not os.path.exists(db_path)
    am.heat = Heat(am.kuzu_mgr, db_path, cfg, am.decay_rates)
    return HeatPorts(am.heat, notebook, origins, is_new, Recognizer(notebook, cfg.get("activity") or {}))


class HeatPorts:
    def __init__(self, heat: Heat, notebook, origins: Origins, is_new: bool = False, recognizer=None):
        self.heat, self.notebook, self.origins, self.is_new = heat, notebook, origins, is_new
        self.recognizer = recognizer or Recognizer(notebook, {})

    def start(self, snapshot_path: str, graph_is_new: bool) -> None:
        """After the files are indexed: put back what the files cannot give, then import
        if it was never done. A snapshot that cannot be read stops the start, because the
        next backup would overwrite it with a cold memory."""
        if (graph_is_new or self.is_new) and os.path.exists(snapshot_path):
            if graph_is_new:
                thermal_backup.restore(self.heat.kuzu, snapshot_path, self.heat)
            else:
                with open(snapshot_path, encoding="utf-8") as f:
                    self.heat.restore(json.load(f).get("heat") or {})
        report = self.heat.import_vault()
        if report:
            report["da_guardare"] = self._oddities()
            path = os.path.join(os.path.dirname(snapshot_path), "importazione.json")
            atomic_write(path, json.dumps(report, ensure_ascii=False, indent=1))
            logger.info(f"Vault imported: {len(report['note'])} notes, report in {path}")

    def _oddities(self) -> dict:
        """What is worth a look. Nothing here is touched."""
        empty, conflicts = [], []
        for root, dirs, files in os.walk(self.notebook.knowledge_dir):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for f in files:
                path = os.path.join(root, f)
                rel = os.path.relpath(path, self.notebook.knowledge_dir)
                if ".sync-conflict-" in f:
                    conflicts.append(rel)
                elif f.endswith(".md"):
                    lines = [l for l in self.notebook.read(path).lines if l.strip() and not l.startswith("# ")]
                    if not lines:
                        empty.append(rel)
        return {"vuote": sorted(empty), "copie_da_conflitto": sorted(conflicts),
                "stesso_nome": self.notebook.overlaps()}

    # ─── Operations ───────────────────────────────────────────────────────────

    def _find(self, name: str, grants: dict) -> Optional[str]:
        """Note id for a name, only if this key may read it. Raises if ambiguous."""
        entry = self.notebook.find(name)
        node_id = entry["id"] if entry else None
        if node_id is None and "__" in name and self.heat.note(name):
            node_id = name          # a collaborator's note, by its full id
        node = self.heat.kuzu.get_node(node_id) if node_id else None
        if not node or not self._may_read(node, node_id, grants):
            return None
        return node_id

    @staticmethod
    def _may_read(node: dict, node_id: str, grants: dict) -> bool:
        scopes = grants.get("scopes", [])
        return ("*" in scopes or node["scope"] in scopes) and territory_allows(grants.get("read", []), node_id)

    def riprendi(self, grants: dict, note: List[str], parole: str, conversazione: str = "",
                 quante: int = 8) -> dict:
        if not parole.strip():
            raise HeatError("Servono le parole con cui l'argomento è stato ripreso.")
        found, missing = [], []
        for name in note:
            node_id = self._find(name, grants)
            if node_id:
                self.heat.warm(node_id, "uso", grants.get("agent", ""), conversazione, parole)
                found.append(node_id)
            else:
                missing.append(NOT_FOUND.format(name))
        nearby = {}
        for node_id in found:
            for other, (push, path) in self.heat.spread(node_id, self.heat.cfg["push"]["uso"]).items():
                if other not in found and push > nearby.get(other, (0,))[0]:
                    nearby[other] = (push, path)
        rows = []
        for other, (push, path) in nearby.items():
            node = self.heat.kuzu.get_node(other)
            # Every step must be readable, or the explanation would name a hidden note.
            if all(self._may_read(self.heat.kuzu.get_node(n), n, grants) for n in path):
                done = 0.5 if (self.heat.note(other) or {}).get("chiusa") else 1.0
                rows.append((push * (1 + node["activation_level"]) * done, other, node, path))
        rows.sort(key=lambda r: (-r[0], r[1]))
        return {
            "riprese": [self._card(n) for n in found],
            "si_scaldano": [{**self._card(other, node), "perche": self.heat.explain(path)}
                            for _, other, node, path in rows[:max(1, min(quante, 30))]],
            "non_trovate": missing,
        }

    def _card(self, node_id: str, node: dict = None) -> dict:
        node = node or self.heat.kuzu.get_node(node_id)
        entry = next((e for e in self.notebook.index() if e["id"] == node_id), None)
        return {"id": node_id, "nota": node["display_name"], "calore": round(node["activation_level"], 2),
                "posizione": entry["posizione"] if entry else None}

    def comando(self, grants: dict, azione: str, nota: str = "", altra: str = "", fino_a: str = "",
                conversazione: str = "", parole: str = "") -> dict:
        if azione not in COMMANDS:
            raise HeatError(f"Azione sconosciuta. Azioni: {', '.join(COMMANDS)}.")
        if azione == "cambia_argomento":
            self._must_speak(grants)
            return {"esito": "fatto", "raffreddate": self.heat.change_subject(conversazione)}
        node_id = self._find(nota, grants) if nota else None
        if not node_id:
            raise HeatError(NOT_FOUND.format(nota))
        if azione == "perche":
            return self._why(node_id, grants)
        self._must_speak(grants)
        if azione == "viva":
            self.heat.keep_alive(node_id, parole)
        elif azione == "non_adesso":
            self.heat.not_now(node_id, fino_a, parole)
        elif azione == "normale":
            self.heat.normal(node_id)
        else:
            other = self._find(altra, grants) if altra else None
            if not other or other == node_id:
                raise HeatError(NOT_FOUND.format(altra))
            self.heat.unrelated(node_id, other)
        return {"esito": "fatto", "nota": node_id}

    def attivita(self, grants: dict, fatte: List[dict]) -> dict:
        """What the owner did, as seen by the hub's sources: which notes it is about.
        Recent activity warms them; old activity is only recognised."""
        if "regola" not in (grants.get("tickets") or []):
            raise GateDenied("Questa chiave non può riportare attività.")
        known = self.recognizer.names()
        result = []
        for a in fatte:
            notes = self.recognizer.recognise(a.get("percorsi") or [], a.get("testo") or "", known)
            if a.get("scalda"):
                for n in notes:
                    self.heat.warm_once_a_day(n, a["fonte"], a["giorno"], f"attività del {a['giorno']}: {a['fonte']}")
            result.append(notes)
        return {"note": result}

    @staticmethod
    def _must_speak(grants: dict) -> None:
        if "voce" not in (grants.get("tickets") or []):
            raise GateDenied("Questa chiave non può riportare comandi.")

    def _why(self, node_id: str, grants: dict) -> dict:
        reason = self.heat.why(node_id)
        if not reason:
            return {"nota": node_id, "perche": "Non si è scaldata da quando il calore è acceso."}
        if not all(filter_by_read([{"n": n}], grants.get("read", []), "n") for n in reason["percorso"]):
            return {"nota": node_id, "perche": "Si è scaldata da una nota che questa chiave non può leggere."}
        return {"nota": node_id, "perche": self.heat.explain(reason["percorso"]),
                "quando": reason["quando"], "tipo": reason["tipo"], "parole": reason["parole"]}

    # ─── REST ─────────────────────────────────────────────────────────────────

    def install_rest(self, app, verify_api_key) -> None:
        r = APIRouter(prefix="/calore")

        class Ripresa(BaseModel):
            note: List[str]
            parole: str
            conversazione: str = ""
            quante: int = 8

        class Comando(BaseModel):
            azione: str
            nota: str = ""
            altra: str = ""
            fino_a: str = ""
            conversazione: str = ""
            parole: str = ""

        @r.post("/riprendi")
        def riprendi(s: Ripresa, auth: dict = Depends(verify_api_key)):
            return NotebookPorts.translate(self.riprendi, auth, s.note, s.parole, s.conversazione, s.quante)

        class Attivita(BaseModel):
            attivita: List[dict]

        @r.post("/attivita")
        def attivita(s: Attivita, auth: dict = Depends(verify_api_key)):
            return NotebookPorts.translate(self.attivita, auth, s.attivita)

        @r.post("/comando")
        def comando(s: Comando, auth: dict = Depends(verify_api_key)):
            return NotebookPorts.translate(self.comando, auth, s.azione, s.nota, s.altra, s.fino_a,
                                           s.conversazione, s.parole)

        app.include_router(r)

    # ─── MCP ──────────────────────────────────────────────────────────────────

    def install_mcp(self, mcp) -> None:
        def tool(fn):
            fn.__doc__ = fn.__doc__.replace("OWNER", self.notebook.owner or "chi possiede il quaderno")
            return mcp.tool()(fn)

        def answer(fn, *args) -> str:
            try:
                return json.dumps(fn(current_grants.get(), *args), ensure_ascii=False)
            except (GateDenied, HeatError, NotebookError) as e:
                return json.dumps({"status": "error", "message": str(e)}, ensure_ascii=False)

        @tool
        def riprendi(note: str, parole: str, conversazione: str = "") -> str:
            """Da usare quando OWNER riprende un argomento: scalda quelle note e restituisce
            ciò che si è scaldato con loro, che può servire anche se nessuno l'ha nominato.

            Solo per ciò di cui parla OWNER, non per le tue ricerche: per quelle c'è `query_knowledge`.
            Di ciò che torna, riporta soltanto quello che è utile adesso, dicendo il perché.

            note: nomi, alias o id delle note, separati da virgola
            parole: la frase di OWNER che le ha chiamate in causa, alla lettera
            conversazione: un identificativo tuo, sempre lo stesso in questa conversazione
            """
            return answer(self.riprendi, [n.strip() for n in note.split(",") if n.strip()], parole, conversazione)

        @tool
        def calore(azione: str, nota: str = "", altra: str = "", fino_a: str = "",
                   conversazione: str = "", parole: str = "") -> str:
            """I comandi di OWNER sul calore delle note. Solo quando lo chiede OWNER.

            azione: 'viva' (tienila viva), 'non_adesso' (via dai piedi, con `fino_a` AAAA-MM-GG
                    se c'è una data), 'normale' (annulla le due precedenti),
                    'cambia_argomento' (raffredda ciò che si è scaldato in `conversazione`),
                    'non_c_entrano' (`nota` e `altra` non hanno a che fare fra loro),
                    'perche' (perché questa nota è venuta su)
            parole: ciò che ha detto, alla lettera
            """
            return answer(self.comando, azione, nota, altra, fino_a, conversazione, parole)
