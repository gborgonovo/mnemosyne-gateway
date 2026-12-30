"""Recall: what is worth remembering right now, in the middle of a conversation.

The message is compared with single memories (a decision, a promise, a conclusion), not
with the notes they belong to: naming a project is not a reason to hear all about it.
Heat makes it easier for a memory to come back: the bar is lower for notes named in the
message, for those linked to them, and for the ones that are warm already.

Finding is not judging. Measured on real conversations, no threshold tells useful from
merely related: the assistant that receives the lines decides whether to mention them.
Here the job is to be few, close, and never insistent.

The text of the message is not kept. Vectors and memories stay in the memory of the
process, refreshed in the background, so a message never waits for the hub.
"""
import hashlib
import logging
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as Late
from datetime import date
from typing import Callable, Dict, List, Optional

import numpy as np

logger = logging.getLogger(__name__)

DAY = 86400
DEFAULTS = {
    "max_items": 2,
    "min_words": 5,             # fewer than these, a message has a name or nothing
    "bar": 0.55,                # similarity a memory needs on its own
    "kind_bar": {"fatto": 0.04},
    "named_bonus": 0.04,
    "near_bonus": 0.05,         # for a note one strong link away; less when farther
    "warm_bonus": 0.03,
    "promise_floor": 0.35,      # with its person named, a promise needs little else
    "promise_days": 45,
    "event_days": 7,
    "rest_days": 21,            # a memory already given rests, whatever the conversation
    "refused_days": 60,
    "embed_seconds": 0.9,
    "refresh_seconds": 60,
    "history_days": 90,
    "instruction": "Instruct: Given a message from a conversation, retrieve past decisions, promises and "
                   "conclusions about the same specific matter\nQuery: ",
}
STANDS = ("fermo", "chiuso")     # a stand worth repeating: it says what not to start again
SETTLED = ("entrata", "confermata")
_NOISE = [re.compile(r"<pasted_content\b.*?</pasted_content>", re.S), re.compile(r"```.*?```", re.S),
          re.compile(r"https?://\S+|\S+@\S+|(?:~|\.{1,2})?/[\w.\-/%]+")]
_SCHEMA = """
CREATE TABLE IF NOT EXISTS richiami(id INTEGER PRIMARY KEY AUTOINCREMENT, quando REAL, conversazione TEXT,
    chiave TEXT, nota TEXT, motivo TEXT, via TEXT, punti REAL, esito TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS richiami_chiave ON richiami(chiave, quando);
CREATE TABLE IF NOT EXISTS chiamate(quando REAL, millisecondi INT, tornate INT);
CREATE TABLE IF NOT EXISTS vettori(testo TEXT PRIMARY KEY, vettore BLOB);
"""


def own_words(text: str) -> str:
    """The message without what was pasted, addresses and paths: a name inside a link
    is not a subject."""
    for pattern in _NOISE:
        text = pattern.sub(" ", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def _unit(vectors) -> np.ndarray:
    a = np.asarray(vectors, dtype=np.float32)
    return a / np.maximum(np.linalg.norm(a, axis=-1, keepdims=True), 1e-9)


class Recall:
    def __init__(self, db_path: str, config: dict, heat, notebook, recognizer, embed: Callable,
                 hub_memory: Callable, clock=time.time):
        self.cfg = {**DEFAULTS, **(config or {})}
        self.heat, self.notebook, self.recognizer = heat, notebook, recognizer
        self.embed, self.hub_memory, self.clock = embed, hub_memory, clock
        self._lock = threading.RLock()
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="recall")
        self._names = (0.0, None)
        self._memory = ([], np.zeros((0, 1), dtype=np.float32), [])      # memories, vectors, events
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self.db = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(_SCHEMA)

    def close(self) -> None:
        self._pool.shutdown(wait=False)
        with self._lock:
            self.db.close()

    # ─── What there is to remember ────────────────────────────────────────────

    def refresh(self) -> int:
        """Take the memories from the hub; only new texts are turned into vectors."""
        data = self.hub_memory()
        items = data["pezzi"]
        keys = [hashlib.sha256(p["testo"].encode()).hexdigest() for p in items]
        with self._lock:
            known = {r["testo"]: r["vettore"] for r in self.db.execute("SELECT * FROM vettori")}
        missing = [i for i, k in enumerate(keys) if k not in known]
        for start in range(0, len(missing), 16):
            batch = missing[start:start + 16]
            for i, v in zip(batch, _unit(self.embed([items[i]["testo"] for i in batch]))):
                known[keys[i]] = v.tobytes()
                with self._lock:
                    self.db.execute("INSERT OR REPLACE INTO vettori VALUES(?,?)", (keys[i], known[keys[i]]))
        gone = set(known) - set(keys)
        with self._lock:
            self.db.executemany("DELETE FROM vettori WHERE testo=?", [(k,) for k in gone])
        vectors = np.stack([np.frombuffer(known[k], dtype=np.float32) for k in keys]) if keys \
            else np.zeros((0, 1), dtype=np.float32)
        self._memory = (items, vectors, data["eventi"])
        return len(missing)

    def start(self) -> None:
        def loop():
            silent = False
            while True:
                try:
                    self.refresh()
                    self.forget_old()
                    silent = False
                except Exception as e:      # the hub may be away: what is known stays
                    if not silent:
                        logger.warning(f"Recall: memories not refreshed, retrying: {e}")
                    silent = True
                time.sleep(self.cfg["refresh_seconds"])
        threading.Thread(target=loop, daemon=True, name="recall-refresh").start()

    def wake(self) -> None:
        """Have the model loaded by the time the first message comes."""
        def touch():
            try:
                self.embed(["."])
            except Exception as e:
                logger.info(f"Recall: the embedding model did not wake up: {e}")
        self._pool.submit(touch)

    def about(self, note: str) -> tuple:
        items, _, events = self._memory
        return [p for p in items if p["nota"] == note], [e for e in events if e["nota"] == note]

    def known(self):
        """The names of the notes, read again every minute."""
        if self._names[1] is None or self.clock() - self._names[0] > 60:
            self._names = (self.clock(), self.recognizer.names())
        return self._names[1]

    # ─── Asking ───────────────────────────────────────────────────────────────

    def recall(self, text: str, conversation: str, may_read: Callable[[str], bool], agent: str = "",
               warm: bool = True) -> List[dict]:
        start = time.monotonic()
        text = own_words(text)
        named = [n for n in self.recognizer.recognise([], text, self.known()) if may_read(n)]
        close = self._close(text)
        items = self._choose(self._candidates(named, close, conversation, may_read), conversation)
        if warm:
            for n in named:
                self.heat.warm(n, "uso", agent, conversation, "nominata in una conversazione")
        with self._lock:
            self.db.execute("INSERT INTO chiamate VALUES(?,?,?)",
                            (self.clock(), int((time.monotonic() - start) * 1000), len(items)))
        return items

    def _close(self, text: str) -> Optional[np.ndarray]:
        """How close each memory is to the message. The model may be cold: past the limit,
        go on by name only."""
        vectors = self._memory[1]
        if not len(vectors) or len(re.findall(r"\w{3,}", text)) < self.cfg["min_words"]:
            return None
        try:
            v = self._pool.submit(self.embed, [self.cfg["instruction"] + text[:1500]]).result(self.cfg["embed_seconds"])
            return vectors @ _unit(v)[0]
        except Late:
            logger.info("Recall: the embedding model is slow, by name only.")
        except Exception as e:
            logger.warning(f"Recall: no embedding, by name only: {e}")
        return None

    def _near(self, named: List[str]) -> Dict[str, tuple]:
        """{note: (0 to 1, path)}: what warms together with the notes named."""
        near, base = {}, self.heat.cfg["push"]["uso"]
        for source in named:
            for other, (push, path) in self.heat.spread(source, base).items():
                share = min(1.0, 2 * push / base)
                if other not in named and share > near.get(other, (0,))[0]:
                    near[other] = (share, path)
        return near

    def _candidates(self, named, close, conversation, may_read) -> List[dict]:
        items, _, events = self._memory
        near, today, found = self._near(named), date.fromtimestamp(self.clock()), []
        entries = {e["id"]: e for e in self.notebook.index()} if named else {}

        def add(kind, key, line, when, source, note, score, state="", via="significato", path=()):
            found.append({"motivo": kind, "chiave": key, "riga": line, "data": when, "fonte": source, "nota": note,
                          "punti": round(float(score), 3), "stato": state, "via": via, "percorso": list(path)})

        for i, p in enumerate(items):
            note, likeness = p["nota"], float(close[i]) if close is not None else 0.0
            path = near[note][1] if note in near else ()
            promise = p["tipo"] == "promessa" and note in named and self._open(p, today)
            if likeness < self.cfg["bar"] - 0.15 and not promise:
                continue
            if (conversation and p["cosa"].endswith(f":{conversation}")) or not all(may_read(n) for n in (path or [note]) if n):
                continue
            bonus, via = 0.0, "significato"
            if note in named:
                bonus, via = self.cfg["named_bonus"], "nome"
            elif note in near:
                bonus, via = self.cfg["near_bonus"] * near[note][0], "legame"
            if note:
                bonus += self.cfg["warm_bonus"] * ((self.heat.kuzu.get_node(note) or {}).get("activation_level") or 0.0)
            score = likeness + bonus - self.cfg["kind_bar"].get(p["tipo"], 0.0)
            if promise and (close is None or likeness >= self.cfg["promise_floor"]):
                score = max(score, 0.9)
            if score >= self.cfg["bar"]:
                add(p["tipo"], f"pezzo:{p['id']}", p["testo"], p["data"], p["titolo"], note, score,
                    "" if p["stato"] in SETTLED else "da confermare", via, path if via == "legame" else ())
        for e in events:
            days = (date.fromisoformat(e["giorno"]) - today).days
            if e["nota"] in named and 0 <= days <= self.cfg["event_days"]:
                add("evento", f"evento:{e['id']}", e["titolo"], e["giorno"], "calendario", e["nota"], 0.85 - days / 100, via="nome")
        for note in named:
            position = (entries.get(note) or {}).get("posizione")
            if position and position["testo"].lower().startswith(STANDS):
                add("posizione", f"posizione:{note}:{position['data']}", position["testo"], position["data"],
                    entries[note]["nome"], note, 0.8, via="nome")
        return found

    def _open(self, p: dict, today: date) -> bool:
        """A promise with a date matters around it; without one, for some weeks."""
        if p["entro"]:
            return -7 <= (date.fromisoformat(p["entro"]) - today).days <= 30
        return (today - date.fromisoformat(p["data"])).days <= self.cfg["promise_days"]

    def _choose(self, items: List[dict], conversation: str) -> List[dict]:
        now, chosen = self.clock(), []
        with self._lock:
            resting = {r["chiave"] for r in self.db.execute(
                "SELECT chiave FROM richiami WHERE quando>? OR (esito='non_serve' AND quando>?) OR (conversazione=? AND ?<>'')",
                (now - self.cfg["rest_days"] * DAY, now - self.cfg["refused_days"] * DAY, conversation, conversation))}
            for i in sorted(items, key=lambda i: (-i["punti"], i["chiave"])):
                if len(chosen) >= self.cfg["max_items"]:
                    break
                if i["chiave"] in resting or any(c["riga"] == i["riga"] for c in chosen):
                    continue
                i["id"] = self.db.execute(
                    "INSERT INTO richiami(quando,conversazione,chiave,nota,motivo,via,punti) VALUES(?,?,?,?,?,?,?)",
                    (now, conversation, i["chiave"], i["nota"], i["motivo"], i["via"], i["punti"])).lastrowid
                chosen.append(i)
        return chosen

    # ─── How it goes ──────────────────────────────────────────────────────────

    def outcome(self, number: int, result: str) -> bool:
        with self._lock:
            return self.db.execute("UPDATE richiami SET esito=? WHERE id=?", (result, number)).rowcount > 0

    def measures(self, days: int = 7) -> dict:
        since = self.clock() - days * DAY
        with self._lock:
            calls = [dict(r) for r in self.db.execute("SELECT * FROM chiamate WHERE quando>?", (since,))]
            outcomes = {r["esito"] or "senza_risposta": r["n"] for r in self.db.execute(
                "SELECT esito, count(*) n FROM richiami WHERE quando>? GROUP BY esito", (since,))}
        times = sorted(c["millisecondi"] for c in calls)
        return {"giorni": days, "messaggi": len(calls), "con_richiami": sum(1 for c in calls if c["tornate"]),
                "richiami": outcomes, "ricordi": len(self._memory[0]),
                "millisecondi_mediana": times[len(times) // 2] if times else None,
                "millisecondi_95": times[int(len(times) * .95)] if times else None}

    def forget_old(self) -> None:
        limit = self.clock() - self.cfg["history_days"] * DAY
        with self._lock:
            self.db.execute("DELETE FROM richiami WHERE quando<?", (limit,))
            self.db.execute("DELETE FROM chiamate WHERE quando<?", (limit,))
