"""The notebook (Quaderno): the shape of a note, its history and its provenance.

A note opens with its position ("Posizione (date): state. why."), then holds two
lists: facts (## Informazioni) and history (## Storia). Every line carries an
Obsidian anchor (^i1, ^s2); where each line came from lives beside the note, in
Quaderno/_provenienza/<folder>/<note>.jsonl, append-only.

This module knows the format and nothing about who may write: that is core.gate,
the only caller of `apply`. Files are the truth; the name index is a cache.
"""
import hashlib
import json
import os
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Dict, List, Optional

import yaml

from core.utils import atomic_write, node_id_from_path, normalize_node_name, render_markdown

PROVENANCE_DIR = "_provenienza"
FOLDER_BY_TYPE = {
    "Progetto": "Progetti", "Idea": "Progetti", "Persona": "Persone", "Azienda": "Aziende",
    "Luogo": "Luoghi", "Tema": "Temi", "Evento": "Temi", "Domanda": "Domande",
    "Lettura": "Letture", "Regola": "Regole",
}
FOLDERS = {"Progetti": "Progetto", "Persone": "Persona", "Aziende": "Azienda", "Luoghi": "Luogo",
           "Temi": "Tema", "Domande": "Domanda", "Letture": "Lettura", "Regole": "Regola"}
STATELESS_TYPES = {"Persona", "Azienda", "Luogo", "Tema"}
FACTS, HISTORY = "Informazioni", "Storia"
SECTIONS = {FACTS: "i", HISTORY: "s"}
ACTIONS = ("crea", "posizione", "storia", "informazione", "nota_intera")

_POSITION = re.compile(r"^Posizione \((\d{4}-\d{2}-\d{2})\):\s*(.+?)\s*$")
_STATE = re.compile(r"^(idea|attiv[oaie]|in uso|ferm[oaie]|chius[oaie])\b[.,:;]?\s*", re.I)
_STATE_ROOT = {"idea": "idea", "atti": "attivo", "in u": "in uso", "ferm": "fermo", "chiu": "chiuso"}
_ANCHOR = re.compile(r"\s+\^([a-z]+\d+)\s*$")
_FRONTMATTER = re.compile(r"^---\n(.*?)\n---\n?(.*)", re.DOTALL)

DEFAULT_RULES = """\
# Che cosa può entrare nel quaderno senza chiedere ogni volta. Una regola vale solo se attiva.
regole:
  - id: fatti_con_fonte
    attiva: false
    descrizione: Un fatto con la citazione della fonte entra da solo, se la nota esiste già.
    azioni: [informazione]
    fatti: [ruolo, incontro, contatto, luogo, data]
"""


class NotebookError(ValueError):
    """The operation cannot be applied; the message is meant for a person."""


@dataclass
class Origin:
    """Who a line comes from: copied into the provenance log for each line written."""
    biglietto: str                       # voce | conferma | regola | a_mano
    da: str = ""                         # the application that wrote it
    parole: str = ""                     # the owner's own words
    fonte: str = ""
    citazione: str = ""
    proposta: str = ""
    regola: str = ""

    def record(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v}


@dataclass
class Note:
    frontmatter: dict
    lines: List[str] = field(default_factory=list)

    @property
    def type(self) -> str:
        return str(self.frontmatter.get("type", ""))

    @classmethod
    def parse(cls, text: str) -> "Note":
        m = _FRONTMATTER.match(text)
        fm = (yaml.safe_load(m.group(1)) if m else None) or {}
        body = m.group(2) if m else text
        return cls(fm, body.strip("\n").split("\n") if body.strip() else [])

    def render(self) -> str:
        return render_markdown(self.frontmatter, self.body())

    def body(self) -> str:
        return "\n".join(self.lines).strip("\n") + "\n"

    def body_hash(self) -> str:
        return hashlib.sha256(self.body().strip().encode("utf-8")).hexdigest()

    def position_index(self) -> Optional[int]:
        for i, line in enumerate(self.lines):
            if not line.strip() or line.startswith("# "):
                continue
            return i if _POSITION.match(line) else None
        return None

    def position(self) -> Optional[dict]:
        i = self.position_index()
        if i is None:
            return None
        day, text = _POSITION.match(self.lines[i]).groups()
        return {"data": day, "testo": text, "stato": state_of(self.type, text)}

    def set_position(self, day: str, text: str) -> None:
        line = f"Posizione ({day}): {text}"
        i = self.position_index()
        if i is not None:
            self.lines[i] = line
            return
        at = next((k + 1 for k, l in enumerate(self.lines) if l.startswith("# ")), 0)
        self.lines[at:at] = ([""] if at else []) + [line, ""]

    def section(self, title: str) -> Optional[range]:
        """Line range of a section's content, heading excluded."""
        start = next((i for i, l in enumerate(self.lines) if l.strip() == f"## {title}"), None)
        if start is None:
            return None
        end = next((i for i in range(start + 1, len(self.lines))
                    if re.match(r"#{1,2} ", self.lines[i])), len(self.lines))
        return range(start + 1, end)

    def items(self, title: str) -> List[int]:
        return [i for i in (self.section(title) or []) if self.lines[i].startswith("- ")]

    def add_item(self, title: str, text: str, anchor: str, day: Optional[str] = None) -> None:
        if self.section(title) is None:
            if title == FACTS and self.section(HISTORY) is not None:
                at = self.section(HISTORY).start - 1
                self.lines[at:at] = [f"## {title}", ""]
            else:
                while self.lines and not self.lines[-1].strip():
                    self.lines.pop()
                self.lines += ([""] if self.lines else []) + [f"## {title}", ""]
        rng, items = self.section(title), self.items(title)
        line = f"- {day}: {text} ^{anchor}" if day else f"- {text} ^{anchor}"
        at = rng.start
        for i in items:
            other = re.match(r"- (\d{4}-\d{2}-\d{2}):", self.lines[i])
            if day and other and other.group(1) > day:
                break
            at = i + 1
            # an item may have continuation lines under it: stay below them
            while at < rng.stop and self.lines[at].startswith((" ", "\t")):
                at += 1
        self.lines.insert(at, line)


def state_of(note_type: str, text: str) -> Optional[str]:
    if note_type in STATELESS_TYPES:
        return None
    m = _STATE.match(text)
    return _STATE_ROOT[m.group(1).lower()[:4]] if m else None


def one_line(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def line_hash(line: str) -> str:
    return hashlib.sha256(_ANCHOR.sub("", line).strip().encode("utf-8")).hexdigest()[:16]


def fold(name: str) -> str:
    """Comparison key for names: case, accents and punctuation do not matter."""
    plain = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode()
    return " ".join(re.findall(r"[a-z0-9]+", plain.lower()))


class Notebook:
    # core.origins.Origins once the vault is imported: the notebook then also knows the
    # notes that were there before it, where they are.
    origins = None

    def __init__(self, knowledge_dir: str, folder: str = "Quaderno", owner: str = ""):
        self.knowledge_dir = os.path.abspath(knowledge_dir)
        self.folder, self.owner = folder, owner
        self.root = os.path.join(self.knowledge_dir, folder)
        self._lock = threading.RLock()
        self._cache: Dict[str, tuple] = {}

    # ─── Places ───────────────────────────────────────────────────────────────

    def ensure_layout(self) -> None:
        """Create folders, their defaults and the rules file. Never overwrites."""
        for name, note_type in FOLDERS.items():
            path = os.path.join(self.root, name)
            os.makedirs(path, exist_ok=True)
            defaults = os.path.join(path, "_defaults.yaml")
            if not os.path.exists(defaults):
                # Without this, a note typed by hand would default to scope Public.
                atomic_write(defaults, yaml.dump(
                    {"type": note_type, "scope": "Private", "enrichment": "skip"}))
        os.makedirs(os.path.join(self.root, PROVENANCE_DIR), exist_ok=True)
        if not os.path.exists(self.rules_path):
            atomic_write(self.rules_path, DEFAULT_RULES)

    @property
    def rules_path(self) -> str:
        return os.path.join(self.root, "Regole", "ingresso.yaml")

    def rule(self, rule_id: str) -> Optional[dict]:
        try:
            with open(self.rules_path, encoding="utf-8") as f:
                rules = (yaml.safe_load(f) or {}).get("regole") or []
        except (OSError, yaml.YAMLError):
            return None  # unreadable rules allow nothing
        return next((r for r in rules if r.get("id") == rule_id and r.get("attiva") is True), None)

    def contains(self, path: str) -> bool:
        """Is this path under the gate? The notebook's folder, the owner's voice folders,
        and any older note that already holds a line of theirs."""
        path = os.path.abspath(path)
        if self.is_own(path):
            return True
        return bool(self.origins) and (self.origins.is_voice(path) or (
            path.endswith(".md") and os.path.exists(self.provenance_path(path))))

    def is_own(self, path: str) -> bool:
        path = os.path.abspath(path)
        return path == self.root or path.startswith(self.root + os.sep)

    def node_id(self, path: str) -> str:
        return node_id_from_path(path, self.knowledge_dir)[0]

    def provenance_path(self, path: str) -> str:
        if self.is_own(path):
            rel = os.path.splitext(os.path.relpath(path, self.root))[0]
        else:
            rel = os.path.join("_vault", os.path.splitext(os.path.relpath(path, self.knowledge_dir))[0])
        return os.path.join(self.root, PROVENANCE_DIR, rel + ".jsonl")

    # ─── Name index ───────────────────────────────────────────────────────────

    def index(self) -> List[dict]:
        """Every note with its names, type and position. Re-reads changed files only."""
        with self._lock:
            seen = {}
            for root, dirs, files in os.walk(self.knowledge_dir if self.origins else self.root):
                dirs[:] = [d for d in dirs if not d.startswith((".", "_"))]
                if self.origins and self.origins.is_collaborator(root):
                    continue
                for f in files:
                    if not f.endswith(".md") or ".sync-conflict-" in f:
                        continue
                    path = os.path.join(root, f)
                    try:
                        st = os.stat(path)
                        stamp = (st.st_mtime_ns, st.st_size)
                        cached = self._cache.get(path)
                        seen[path] = cached if cached and cached[0] == stamp else (stamp, self._entry(path))
                    except (OSError, yaml.YAMLError):
                        continue
            self._cache = seen
            return [e for _, e in seen.values()]

    def read(self, path: str) -> Note:
        with open(path, encoding="utf-8") as f:
            return Note.parse(f.read())

    def _entry(self, path: str) -> dict:
        note = self.read(path)
        stem = os.path.splitext(os.path.basename(path))[0]
        alias = note.frontmatter.get("alias") or []
        alias = [alias] if isinstance(alias, str) else list(alias)
        title = str(note.frontmatter.get("title") or stem.replace("_", " "))
        paths = note.frontmatter.get("percorsi") or []
        return {"percorsi": [paths] if isinstance(paths, str) else [str(p) for p in paths],
                "id": self.node_id(path), "path": path, "nome": title, "alias": alias,
                "chiavi": self.origins.names(note.frontmatter, stem) if self.origins
                else {fold(n) for n in [stem, title, *alias]} - {""},
                "tipo": note.type, "scope": note.frontmatter.get("scope", "Private"),
                "posizione": note.position()}

    def find(self, name: str) -> Optional[dict]:
        """The note called `name` (path id, name or alias). Raises if ambiguous."""
        entries = self.index()
        if "__" in name:
            wanted = normalize_node_name(name)
            return next((e for e in entries if e["id"] == wanted), None)
        found = [e for e in entries if fold(name) in e["chiavi"]]
        if len(found) > 1:
            raise NotebookError(f"'{name}' corrisponde a più note: "
                                + ", ".join(sorted(e["id"] for e in found)) + ". Indica quale.")
        return found[0] if found else None

    def overlaps(self) -> List[dict]:
        """Pairs of notes sharing a name or alias: 'are they the same thing?'"""
        by_key: Dict[str, list] = {}
        for e in self.index():
            for k in e["chiavi"]:
                by_key.setdefault(k, []).append(e["id"])
        return [{"nome": k, "note": sorted(v)} for k, v in sorted(by_key.items()) if len(v) > 1]

    # ─── Provenance ───────────────────────────────────────────────────────────

    def provenance(self, path: str) -> List[dict]:
        try:
            with open(self.provenance_path(path), encoding="utf-8") as f:
                return [json.loads(line) for line in f if line.strip()]
        except FileNotFoundError:
            return []

    # ─── Writing ──────────────────────────────────────────────────────────────

    def resolve_new_path(self, name: str, note_type: str) -> str:
        if note_type not in FOLDER_BY_TYPE:
            raise NotebookError(f"Tipo '{note_type}' sconosciuto. Tipi: {', '.join(FOLDER_BY_TYPE)}.")
        stem = re.sub(r"[^\w\s-]", "", name).strip()
        if not stem:
            raise NotebookError("Il nome della nota è vuoto.")
        return os.path.join(self.root, FOLDER_BY_TYPE[note_type], stem + ".md")

    def apply(self, op: dict, origin: Origin) -> dict:
        """Apply one operation. Called by the gate only, after the ticket is checked."""
        with self._lock:
            for _ in range(3):
                result = self._apply_once(op, origin)
                if result is not None:
                    return result
            raise NotebookError("La nota sta cambiando mentre provo a scriverla. Riprova fra poco.")

    def _apply_once(self, op: dict, origin: Origin) -> Optional[dict]:
        action, name = op["azione"], op["nota"]
        entry = self.find(name)
        path = entry["path"] if entry else None
        before, records = None, []

        if entry:
            with open(path, encoding="utf-8") as f:
                before = f.read()
            if self.origins and self.origins.app(path):
                raise NotebookError(f"'{name}' si modifica dalla sua applicazione ({self.origins.app(path)}).")
            note = Note.parse(before)
            records = self.provenance(path)
            if origin.proposta and self._already_in(note, records, origin.proposta):
                return {"nota": entry["id"], "esito": "gia_entrata", "ancore": []}
            if action == "crea":
                raise NotebookError(f"'{name}' esiste già: {entry['id']}.")
        elif action == "crea":
            path = self.resolve_new_path(name, op.get("tipo") or "")
            if os.path.exists(path):
                raise NotebookError(f"Esiste già un file per '{name}'.")
            note = Note({"title": name, "type": op["tipo"], "scope": op.get("scope") or "Private",
                         "alias": op.get("alias") or [], "origine": self.owner.lower() or "proprietario",
                         "enrichment": "skip", "created_at": date.today().isoformat()})
        else:
            raise NotebookError(f"Non trovo la nota '{name}'. Una nota nuova nasce solo se la chiedi.")

        if op.get("corpo") is not None and op.get("base") != note.body_hash():
            raise NotebookError("La nota è cambiata dopo questa proposta: va rifatta sul testo di oggi.")

        fresh: List[dict] = []
        by_hand = Origin("a_mano")
        self._reconcile(note, records, fresh, by_hand)

        if entry is None:
            fresh.append(self._record("nota", name, origin))
        text, day = one_line(op.get("testo", "")), op["data"]
        if action in ("crea", "posizione"):
            if text or op.get("stato"):
                self._set_position(note, records, fresh, origin, day, text, op.get("stato"))
        elif action == "storia":
            self._add(note, records, fresh, origin, HISTORY, text, day)
        elif action == "informazione":
            self._add(note, records, fresh, origin, FACTS, text)
        elif action == "nota_intera":
            self._replace(note, records, fresh, origin, op)
            fresh.append(self._record("nota", name, origin))

        # Heat follows the owner: a line let in by a rule must not warm the note.
        # The watcher skips the boost while this hash matches the body.
        if origin.biglietto == "regola":
            note.frontmatter["machine_body_hash"] = note.body_hash()
        else:
            note.frontmatter.pop("machine_body_hash", None)

        if before is not None:
            with open(path, encoding="utf-8") as f:
                if f.read() != before:
                    return None  # edited by hand meanwhile: start again from the new text
        self._commit(path, note, fresh)
        return {"nota": self.node_id(path), "esito": "scritta" if before is not None else "creata",
                "ancore": [r["ancora"] for r in fresh if r["biglietto"] == origin.biglietto]}

    def _commit(self, path: str, note: Note, fresh: List[dict]) -> None:
        """Provenance first, so a line can never sit in a note without its origin;
        undone if the note itself cannot be written."""
        prov = self.provenance_path(path)
        os.makedirs(os.path.dirname(prov), exist_ok=True)
        size = os.path.getsize(prov) if os.path.exists(prov) else 0
        with open(prov, "a", encoding="utf-8") as f:
            for r in fresh:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            atomic_write(path, note.render())
        except BaseException:
            with open(prov, "r+", encoding="utf-8") as f:
                f.truncate(size)
            raise

    @staticmethod
    def _already_in(note: Note, records: List[dict], proposal: str) -> bool:
        anchors = {r["ancora"] for r in records if r.get("proposta") == proposal}
        body = note.body()
        return any(a in ("posizione", "nota") or re.search(rf"\^{a}\b", body) for a in anchors)

    @staticmethod
    def _next_anchor(note: Note, records: List[dict], fresh: List[dict], prefix: str) -> str:
        used = re.findall(rf"\^{prefix}(\d+)\b", note.body())
        used += [r["ancora"][len(prefix):] for r in records + fresh
                 if re.fullmatch(rf"{prefix}\d+", r["ancora"])]
        return f"{prefix}{max(map(int, used), default=0) + 1}"

    @staticmethod
    def _record(anchor: str, line: str, origin: Origin, **extra) -> dict:
        return {"ancora": anchor, **origin.record(), **extra, "impronta": line_hash(line),
                "entrata": datetime.now().astimezone().isoformat(timespec="seconds")}

    def _add(self, note, records, fresh, origin, section, text, day=None):
        if not text:
            raise NotebookError("Il testo è vuoto.")
        anchor = self._next_anchor(note, records, fresh, SECTIONS[section])
        note.add_item(section, text, anchor, day)
        fresh.append(self._record(anchor, f"- {day}: {text}" if day else f"- {text}", origin))

    def _set_position(self, note, records, fresh, origin, day, text, state=None):
        if state and not state_of("", state):
            raise NotebookError(f"Stato '{state}' sconosciuto: idea, attivo, in uso, fermo, chiuso.")
        if state and not state_of("", text):
            text = f"{state}. {text}".strip().removesuffix(". ").strip()
        if note.type not in STATELESS_TYPES and note.type in ("Progetto", "Idea") \
                and not state_of(note.type, text):
            raise NotebookError("La posizione deve cominciare con uno stato: "
                                "idea, attivo, in uso, fermo o chiuso.")
        old = note.position()
        if old and old["data"] > day:
            # Confirmed late: what was said afterwards still stands.
            self._add(note, records, fresh, origin, HISTORY, text, day)
            return
        if old:
            self._retire(note, records, fresh, old)
        note.set_position(day, text)
        fresh.append(self._record("posizione", f"Posizione ({day}): {text}", origin))

    def _retire(self, note, records, fresh, old):
        """Move a superseded position into the history, keeping its own origin."""
        source = next((r for r in reversed(records + fresh) if r["ancora"] == "posizione"), None)
        anchor = self._next_anchor(note, records, fresh, "s")
        note.add_item(HISTORY, old["testo"], anchor, old["data"])
        fresh.append({**(source or self._record("posizione", "", Origin("a_mano"))),
                      "ancora": anchor, "era": "posizione",
                      "impronta": line_hash(f"- {old['data']}: {old['testo']}")})

    def _reconcile(self, note, records, fresh, origin):
        """Give an anchor and an origin to every line that lacks them."""
        last = {}
        for r in records + fresh:
            last[r["ancora"]] = r["impronta"]
        i = note.position_index()
        if i is not None and last.get("posizione") != line_hash(note.lines[i]):
            fresh.append(self._record("posizione", note.lines[i], origin))
        for title, prefix in SECTIONS.items():
            taken = set()
            for i in note.items(title):
                m = _ANCHOR.search(note.lines[i])
                anchor = m.group(1) if m else None
                if anchor is None or anchor in taken:  # a copied line carries a duplicate anchor
                    bare = _ANCHOR.sub("", note.lines[i]).rstrip()
                    anchor = self._next_anchor(note, records, fresh, prefix)
                    note.lines[i] = f"{bare} ^{anchor}"
                taken.add(anchor)
                if last.get(anchor) != line_hash(note.lines[i]):
                    extra = {"modificata": True} if anchor in last else {}
                    fresh.append(self._record(anchor, note.lines[i], origin, **extra))

    def _replace(self, note, records, fresh, origin, op):
        """Whole-note write from the older tools, once confirmed."""
        old = note.position()
        note.frontmatter.update(op.get("frontmatter") or {})
        if op.get("corpo") is not None:
            note.lines = op["corpo"].strip("\n").split("\n")
            new = note.position()
            if old and (new is None or new["testo"] != old["testo"]):
                self._retire(note, records, fresh, old)
        self._reconcile(note, records, fresh, origin)
