"""Where a note comes from, decided by its frontmatter and by rules kept in the vault.

Quaderno/Regole/origini.yaml maps folders to an origin; the most specific folder
wins. Nothing is written into the notes: the vault stays as it was, and changing a
rule reclassifies everything at the next start.

  proprietario   the owner's own words, typed by hand or through an application of theirs
  assistente     written by an AI assistant
  programma      written by a program on its own
  importata      from before the notebook, author unknown: kept, never taken for the owner's voice
"""
import os
from typing import Dict, List, Optional, Set

import yaml

from core.notebook import fold
from core.utils import _normalize_segment, atomic_write

KINDS = ("proprietario", "assistente", "programma", "importata")
DEFAULT_RULES = """\
# Da dove vengono le note, per cartella. Vale la cartella più precisa.
# origine: proprietario | assistente | programma | importata
# quaderno: di quale collaboratore è, se non è del proprietario
# voce: true se in quella cartella si scrive solo con il sì del proprietario
# app: chi gestisce quella cartella; il quaderno legge quelle note ma non ci scrive
cartelle: []
# Code del titolo che non fanno parte del nome ("Atlante - scheda progetto" è "Atlante").
code: []
"""


class Origins:
    def __init__(self, knowledge_dir: str, rules_path: str, owner: str = "", notebook_folder: str = "Quaderno"):
        self.notebook_prefix = _normalize_segment(notebook_folder) + "__"
        self.knowledge_dir, self.rules_path = os.path.abspath(knowledge_dir), rules_path
        self.owner = owner.lower()
        if not os.path.exists(rules_path):
            os.makedirs(os.path.dirname(rules_path), exist_ok=True)
            atomic_write(rules_path, DEFAULT_RULES)
        with open(rules_path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        rules = data.get("cartelle") or []
        self.tails = [fold(t) for t in data.get("code") or []]
        for r in rules:
            if r.get("origine") not in KINDS or not r.get("cartella"):
                raise ValueError(f"{rules_path}: regola non valida: {r}")
        self.rules: List[dict] = sorted(rules, key=lambda r: -len(r["cartella"]))

    def _rule(self, path: str) -> Dict:
        rel = os.path.relpath(os.path.abspath(path), self.knowledge_dir).replace(os.sep, "/")
        return next((r for r in self.rules
                     if rel == r["cartella"] or rel.startswith(r["cartella"].rstrip("/") + "/")), {})

    def of(self, path: str, frontmatter: Optional[dict] = None) -> Dict[str, str]:
        fm, rule = frontmatter or {}, self._rule(path)
        declared = str(fm.get("origine") or "").lower()
        if declared and declared in (self.owner, "proprietario"):
            kind = "proprietario"
        elif declared in KINDS:
            kind = declared
        elif fm.get("created_by"):
            kind = "programma"
        else:
            kind = rule.get("origine", "importata")
        return {"origine": kind, "quaderno": rule.get("quaderno", "")}

    def names(self, fm: dict, stem: str = "") -> Set[str]:
        """Every name of a note, as comparison keys."""
        alias = [a for k in ("alias", "aliases") for a in
                 ([fm[k]] if isinstance(fm.get(k), str) else fm.get(k) or [])]
        found = {fold(n) for n in [stem, fm.get("title") or "", *alias]}
        for name in list(found):
            found |= {name[:-len(t)].strip() for t in self.tails if name.endswith(" " + t)}
        return found - {""}

    def app(self, path: str) -> str:
        return self._rule(path).get("app", "")

    def is_voice(self, path: str) -> bool:
        return bool(self._rule(path).get("voce"))

    def is_collaborator(self, path: str) -> bool:
        return bool(self._rule(path).get("quaderno"))
