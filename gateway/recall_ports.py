"""The recall, at the ports.

  richiama      zero to two things that matter now, at every message of the owner
  avvio         where the project of this folder stands, when a conversation starts
  note          which notes a text is about (for the hub)
  esito         useful, or not
"""
import json
import logging
import os
from typing import List, Optional

import anyio
from fastapi import APIRouter, Depends
from pydantic import BaseModel

from core.authz import territory_allows
from core.gate import GateDenied
from core.hub_client import HubUnavailable
from core.mcp_auth import current_grants
from core.recall import Recall
from gateway.notebook_ports import NotebookPorts

logger = logging.getLogger(__name__)

RESULTS = ("serve", "non_serve")
HISTORY_LINES = 5


def build(config: dict, data_dir: str, vector_store, notebook_ports, heat_ports) -> Optional["RecallPorts"]:
    cfg = config.get("recall") or {}
    if not cfg.get("enabled", False):
        return None
    if not heat_ports:
        raise ValueError("recall.enabled needs heat.enabled")
    hub = notebook_ports.hub
    recall = Recall(os.path.join(data_dir, "richiami.db"), cfg, heat_ports.heat, notebook_ports.notebook,
                    heat_ports.recognizer, vector_store.embedding_function,
                    lambda: hub.call("GET", "/memoria", timeout=30))
    recall.start()
    return RecallPorts(recall, notebook_ports, heat_ports)


class RecallPorts:
    def __init__(self, recall: Recall, notebook_ports: NotebookPorts, heat_ports):
        self.recall, self.nb, self.heat = recall, notebook_ports, heat_ports

    def _reader(self, grants: dict):
        self.nb._require_reader(grants)

        def may_read(node_id: str) -> bool:
            node = self.heat.heat.kuzu.get_node(node_id)
            return bool(node) and self.heat._may_read(node, node_id, grants)
        return may_read

    def richiama(self, grants: dict, testo: str, conversazione: str = "") -> dict:
        items = self.recall.recall(testo, conversazione, self._reader(grants), grants.get("agent", ""))
        return {"richiami": [{**{k: i[k] for k in ("id", "motivo", "riga", "data", "fonte", "stato", "via")},
                              "nota": self._title(i["nota"]) if i["nota"] else "",
                              "perche": self.heat.heat.explain(i["percorso"]) if len(i["percorso"]) > 1 else ""}
                             for i in items]}

    def _title(self, node_id: str) -> str:
        return (self.heat.heat.kuzu.get_node(node_id) or {}).get("display_name") or node_id

    def avvio(self, grants: dict, percorso: str) -> dict:
        """Nothing when the folder belongs to no note: silence is better than guessing."""
        may_read = self._reader(grants)
        self.recall.wake()
        notes = [n for n in self.recall.recognizer.recognise([percorso], "", self.recall.known()) if may_read(n)]
        if not notes:
            return {}
        entry = next((e for e in self.nb.notebook.index() if e["id"] == notes[0]), None)
        if not entry:
            return {}
        note = self.nb.notebook.read(entry["path"])
        history = [note.lines[i] for i in note.items("Storia")]
        items, events = self.recall.about(entry["id"])
        waiting = [p for p in items if p["stato"] == "in_attesa"]
        return {"nota": entry["nome"], "posizione": entry["posizione"], "storia": history[-HISTORY_LINES:],
                "da_confermare": [{k: p[k] for k in ("tipo", "testo", "data")} for p in waiting[:5]],
                "in_calendario": [{"titolo": e["titolo"], "giorno": e["giorno"]} for e in events[:3]]}

    def note(self, grants: dict, testo: str, percorsi: List[str]) -> dict:
        may_read = self._reader(grants)
        entries = {e["id"]: e for e in self.nb.notebook.index()}
        found = [n for n in self.recall.recognizer.recognise(percorsi, testo, self.recall.known()) if may_read(n)]
        return {"note": [{"id": n, "nome": entries[n]["nome"], "tipo": entries[n]["tipo"]}
                         for n in found if n in entries]}

    def esito(self, grants: dict, richiamo: int, esito: str) -> dict:
        self._reader(grants)
        if "voce" not in (grants.get("tickets") or []):
            raise GateDenied("Questa chiave non può riportare risposte.")
        if esito not in RESULTS or not self.recall.outcome(int(richiamo), esito):
            raise ValueError("Serve il numero di un richiamo e un esito: serve, non_serve.")
        return {"esito": "fatto"}

    def esamina(self, grants: dict, id_: str) -> dict:
        self._reader(grants)
        if "voce" not in (grants.get("tickets") or []):
            raise GateDenied("Questa chiave non può chiederlo.")
        return self.nb.hub.call("POST", "/lavori", json={"cosa": id_})

    # ─── REST ─────────────────────────────────────────────────────────────────

    def install_rest(self, app, verify_api_key) -> None:
        r = APIRouter(prefix="/richiamo")

        class Messaggio(BaseModel):
            testo: str
            conversazione: str = ""

        class Avvio(BaseModel):
            percorso: str

        class Testo(BaseModel):
            testo: str = ""
            percorsi: List[str] = []

        class Esito(BaseModel):
            richiamo: int
            esito: str

        @r.post("")
        def richiama(m: Messaggio, auth: dict = Depends(verify_api_key)):
            return NotebookPorts.translate(self.richiama, auth, m.testo, m.conversazione)

        @r.post("/avvio")
        def avvio(a: Avvio, auth: dict = Depends(verify_api_key)):
            return NotebookPorts.translate(self.avvio, auth, a.percorso)

        @r.post("/note")
        def note(t: Testo, auth: dict = Depends(verify_api_key)):
            return NotebookPorts.translate(self.note, auth, t.testo, t.percorsi)

        @r.post("/esito")
        def esito(e: Esito, auth: dict = Depends(verify_api_key)):
            return NotebookPorts.translate(self.esito, auth, e.richiamo, e.esito)

        @r.get("/misure")
        def misure(giorni: int = 7, auth: dict = Depends(verify_api_key)):
            return NotebookPorts.translate(lambda g: (self._reader(g), self.recall.measures(giorni))[1], auth)

        app.include_router(r)

    # ─── MCP ──────────────────────────────────────────────────────────────────

    def install_mcp(self, mcp) -> None:
        def tool(fn):
            fn.__doc__ = fn.__doc__.replace("OWNER", self.nb.notebook.owner or "chi possiede il quaderno")
            return mcp.tool()(fn)

        async def answer(fn, *args) -> str:
            grants = current_grants.get()
            try:
                return json.dumps(await anyio.to_thread.run_sync(fn, grants, *args), ensure_ascii=False)
            except (GateDenied, HubUnavailable, ValueError) as e:
                return json.dumps({"status": "error", "message": str(e)}, ensure_ascii=False)

        @tool
        async def richiama(testo: str, conversazione: str = "") -> str:
            """Da zero a due cose che c'entrano con ciò che OWNER ha appena detto: promesse, decisioni,
            date vicine. Se l'applicazione non lo fa già da sola, chiamalo quando OWNER cambia argomento
            o nomina una persona, un'azienda, un progetto. Riporta solo ciò che è utile adesso.

            testo: il messaggio di OWNER, alla lettera
            conversazione: un identificativo tuo, sempre lo stesso in questa conversazione
            """
            return await answer(self.richiama, testo, conversazione)

        @tool
        async def esito_richiamo(richiamo: int, esito: str) -> str:
            """Segna se un richiamo è servito. Solo quando OWNER lo fa capire.

            esito: 'serve', oppure 'non_serve' se dice che non c'entra (non torna per due mesi)
            """
            return await answer(self.esito, richiamo, esito)

        @tool
        async def esamina(id: str) -> str:
            """Mette in fila una conversazione o un documento del passato, perché l'Indagatore ne ricavi
            decisioni e promesse da confermare. Solo quando lo chiede OWNER, una cosa per volta.

            id: come restituito da `cerca_fonti`
            """
            return await answer(self.esamina, id)
