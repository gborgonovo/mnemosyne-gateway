"""The gate: the one function every write to the notebook goes through.

Whoever proposes cannot let in. A write enters with a ticket:

  voce      the owner said it: an authorised application, with their words attached
  conferma  the owner approved a proposal: the hub only
  regola    a rule of the owner's allows it: the hub only

Without a ticket the write is not an error: it becomes a proposal, waiting in the
hub for an answer. What this cannot know: whether an application tells the truth
when it quotes them. That is why the words are kept, next to the line.
"""
import hashlib
import json
import logging
import re
from datetime import date
from typing import Callable, Optional

from core.authz import territory_allows
from core.notebook import ACTIONS, Notebook, NotebookError, Origin, one_line

logger = logging.getLogger(__name__)

TICKETS = ("voce", "conferma", "regola")
_FIELDS = {"azione", "nota", "tipo", "stato", "testo", "data", "scope", "alias",
           "frontmatter", "corpo", "base", "fatto"}
_CREDENTIALS = [re.compile(p) for p in (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"\b(?:sk|pk|rk|ghp|gho|ghs|glpat|xox[abp]|mnm_sk)[-_][A-Za-z0-9_-]{16,}",
    r"\bgithub_pat_[A-Za-z0-9_]{20,}", r"\bAKIA[0-9A-Z]{16}\b", r"\bAIza[A-Za-z0-9_-]{30,}",
    r"\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\.",
    r"(?i)\b(?:password|passwd|api[ _-]?key|token|secret)\s*[:=]\s*\S*\d\S*",
)]


class GateDenied(PermissionError):
    """The caller may not write here, ticket or not."""


class TicketRequired(Exception):
    """An older write tool aimed at the notebook: `operation` becomes a proposal."""

    def __init__(self, operation: dict):
        super().__init__("Le note del quaderno cambiano solo con un sì.")
        self.operation = operation


def fingerprint(operation: dict) -> str:
    """Hash of an operation. The hub computes it the same way on what was confirmed."""
    raw = json.dumps(operation, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def looks_like_credential(*texts) -> bool:
    return any(p.search(t) for t in texts if t for p in _CREDENTIALS)


class Gate:
    def __init__(self, notebook: Notebook, propose: Callable[[dict], dict]):
        self.notebook = notebook
        self.propose = propose

    def write(self, operation: dict, ticket: Optional[dict], grants: dict) -> dict:
        op = self._clean(operation)
        self._authorise(op, grants)
        if not ticket or not ticket.get("tipo"):
            return self.suggest(operation, grants)

        kind = ticket["tipo"]
        if kind not in TICKETS:
            raise NotebookError(f"Biglietto '{kind}' sconosciuto.")
        if kind not in (grants.get("tickets") or []):
            raise GateDenied(f"Questa chiave non può presentare un biglietto '{kind}'.")
        origin = Origin(kind, da=ticket.get("da") or grants.get("agent", ""),
                        parole=(ticket.get("parole") or "").strip(),
                        fonte=ticket.get("fonte") or "", citazione=ticket.get("citazione") or "")
        if looks_like_credential(origin.parole, origin.citazione):
            raise NotebookError("Nel testo c'è qualcosa che sembra una credenziale: non la scrivo.")

        if kind == "voce":
            if not origin.parole:
                return self.suggest(operation, grants)
        elif kind == "conferma":
            if not ticket.get("proposta") or not ticket.get("risposta"):
                raise NotebookError("Una conferma deve indicare la proposta e la risposta.")
            if ticket.get("impronta") != fingerprint(operation):
                raise GateDenied("Il testo non è quello confermato.")
            origin.proposta = str(ticket["proposta"])
        else:
            self._check_rule(op, ticket, origin)
        return self.notebook.apply(op, origin)

    def suggest(self, operation: dict, grants: dict, source: str = "") -> dict:
        """Park an operation in the hub. The date is fixed now: it says when the thing
        was said, not when it will be confirmed."""
        op = self._clean(operation)
        answer = self.propose({"operazione": op, "da": grants.get("agent", ""), "fonte": source})
        return {"esito": "in_attesa", "messaggio": "In attesa di conferma: non è ancora nel quaderno.",
                **answer}

    def _check_rule(self, op: dict, ticket: dict, origin: Origin) -> None:
        rule = self.notebook.rule(str(ticket.get("regola") or ""))
        if not rule:
            raise GateDenied("Nessuna regola attiva permette questa scrittura.")
        if op["azione"] not in (rule.get("azioni") or []) or op["azione"] in ("crea", "nota_intera"):
            raise GateDenied("La regola non copre questa operazione.")
        if op.get("fatto") not in (rule.get("fatti") or []):
            raise GateDenied("La regola non copre questo tipo di fatto.")
        if not origin.fonte or not origin.citazione:
            raise NotebookError("Un fatto che entra da solo deve avere fonte e citazione.")
        origin.regola = rule["id"]

    def _authorise(self, op: dict, grants: dict) -> None:
        entry = self.notebook.find(op["nota"])
        if entry:
            node_id, scopes = entry["id"], {entry["scope"]}
        else:
            node_id = f"{self.notebook.folder.lower()}__nuova"
            scopes = set()
        wanted = op.get("scope") or (op.get("frontmatter") or {}).get("scope")
        if wanted or not entry:
            scopes.add(wanted or "Private")
        if not territory_allows(grants.get("write", []), node_id):
            raise GateDenied("Questa chiave non può scrivere nel quaderno.")
        allowed = grants.get("scopes", [])
        if "*" not in allowed and not scopes <= set(allowed):
            raise GateDenied(f"Questa chiave non può scrivere note {', '.join(sorted(scopes))}.")

    @staticmethod
    def _clean(operation: dict) -> dict:
        op = {k: v for k, v in operation.items() if v not in (None, "", [], {})}
        unknown = set(op) - _FIELDS
        if unknown:
            raise NotebookError(f"Campi sconosciuti: {', '.join(sorted(unknown))}.")
        if op.get("azione") not in ACTIONS:
            raise NotebookError(f"Azione sconosciuta. Azioni: {', '.join(ACTIONS)}.")
        if not one_line(str(op.get("nota", ""))):
            raise NotebookError("Manca il nome della nota.")
        try:
            op["data"] = date.fromisoformat(str(op.get("data") or date.today())).isoformat()
        except ValueError:
            raise NotebookError("La data va scritta come AAAA-MM-GG.")
        if looks_like_credential(op.get("testo"), op.get("corpo"),
                                 json.dumps(op.get("frontmatter") or {}, default=str)):
            raise NotebookError("Nel testo c'è qualcosa che sembra una credenziale: non la scrivo.")
        return op
