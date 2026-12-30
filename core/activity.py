"""Which notes something the owner did is about.

First the working folder of a note, declared in the note (`percorsi`) or in the rules
(Quaderno/Regole/riconoscimento.yaml), then an exact name or alias: in a path, a whole folder
or file name; in a text, whole words. A name shared by two notes recognises neither: a
doubt stays without a note.
"""
import logging
import os
import re
from typing import Dict, List, Tuple

import yaml

from core.notebook import fold

logger = logging.getLogger(__name__)
SHORTEST = 4        # shorter names are words before they are names


class Recognizer:
    def __init__(self, notebook, config: dict):
        self.notebook = notebook
        # Only notes in these folders are recognised by name; empty means all of them.
        self.folders = tuple(f.strip("/") + "/" for f in config.get("folders") or [])
        # Names that are also everyday words: in a text they count only with a capital letter.
        common = "|".join(re.escape(str(n).lower()) for n in config.get("common_names") or [])
        self.common = re.compile(rf"\b(?:{common})\b") if common else None
        self.ignored = {fold(n) for n in config.get("ignored_names") or []}

    def names(self) -> Tuple[List[tuple], Dict[str, str]]:
        """([(path prefix, note)], {name: note}), the longest prefixes first."""
        entries = self.notebook.index()
        rules = self._rules({e["id"] for e in entries})
        prefixes = [(self._clean(p), n) for n, r in rules.items() for p in r.get("percorsi") or []]
        by_name, doubtful = {}, set()

        def name(key, note):
            if len(key) >= SHORTEST and not key.isdigit() and key not in self.ignored \
                    and by_name.setdefault(key, note) != note:
                doubtful.add(key)

        for e in entries:
            prefixes += [(self._clean(p), e["id"]) for p in e.get("percorsi") or []]
            rel = os.path.relpath(e["path"], self.notebook.knowledge_dir).replace(os.sep, "/")
            folder, _, file = rel.rpartition("/")
            if self.folders and not rel.startswith(self.folders) \
                    and not ("./" in self.folders and not folder):
                continue
            if fold(os.path.splitext(file)[0]) == fold(folder.split("/")[-1]):
                continue        # the index of a folder: its name says where, not what
            for key in e["chiavi"]:
                name(key, e["id"])
        for key in doubtful:
            del by_name[key]
        # What the rules say wins over what the titles suggest.
        by_name.update({fold(n): note for note, r in rules.items() for n in r.get("nomi") or []})
        return sorted(prefixes, key=lambda p: -len(p[0])), by_name

    def _rules(self, ids: set) -> dict:
        path = os.path.join(self.notebook.root, "Regole", "riconoscimento.yaml")
        try:
            with open(path, encoding="utf-8") as f:
                rules = yaml.safe_load(f) or {}
            return {n: {k: [str(v) for v in r.get(k) or []] for k in ("percorsi", "nomi")}
                    for n, r in rules.items() if n in ids}
        except FileNotFoundError:
            return {}
        except (OSError, yaml.YAMLError, AttributeError, TypeError) as e:
            logger.error(f"{path} is unreadable, going on by name only: {e}")
            return {}

    @staticmethod
    def _clean(path: str) -> str:
        return os.path.normpath(path.strip()).rstrip("/")

    def recognise(self, paths: List[str], text: str, known=None) -> List[str]:
        prefixes, by_name = known or self.names()
        found = set()
        for raw in paths:
            path = self._clean(raw)
            declared = next((n for p, n in prefixes if path == p or path.startswith(p + "/")), None)
            if declared:
                found.add(declared)
                continue
            parts = [fold(s) for s in os.path.splitext(path)[0].split("/")]
            # The most specific folder wins: the project, not the area it sits in.
            found |= set([by_name[s] for s in reversed(parts) if s in by_name][:1])
        if text:
            if self.common:
                text = self.common.sub(" , ", text)
            longest = max((k.count(" ") + 1 for k in by_name), default=0)
            for phrase in re.split(r"[,;:!?()\[\]\n]|\.\s", text):
                found |= self._in_phrase(fold(phrase).split(), by_name, longest)
        return sorted(found)

    @staticmethod
    def _in_phrase(words: List[str], by_name: Dict[str, str], longest: int) -> set:
        found, i = set(), 0
        while i < len(words):
            for size in range(min(longest, len(words) - i), 0, -1):
                note = by_name.get(" ".join(words[i:i + size]))
                if note:
                    found.add(note)
                    i += size - 1
                    break
            i += 1
        return found
