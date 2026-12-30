"""Heat: what is taken up again warms what it is linked to.

Two quantities. Every note has an activation between 0 and 1 (kept in KuzuDB, where
the briefing and the search already read it); every link has a strength between 0 and
1, which grows when the two notes come back together and fades when they do not.

Strengths, commands and the record of what warmed what live here, in a database of
their own: the graph is rebuilt from the files at will, and learned strengths must
survive that. core.thermal_backup copies everything that matters into the vault.

Only the owner warms: what they say, write and use. Searches, imports, rules and
programs do not, or the notes the system mentions most would become the most
important ones just because it mentions them.
"""
import json
import logging
import math
import os
import sqlite3
import threading
import time
from datetime import date, datetime
from typing import Dict, List, Optional

from core.notebook import fold

logger = logging.getLogger(__name__)

DAY = 86400
DEFAULTS = {
    "push": {"scrittura": 0.5, "uso": 0.3, "apertura": 0.2, "attivita": 0.2},
    "step_factor": 0.5,         # what is left at each step
    "max_steps": 3,
    "min_push": 0.02,
    "backward": 0.5,            # against the direction of the link
    "hub_degree": 8,            # above this many links a note shares its heat out
    "learn_rate": 0.05,
    "link_half_life_days": 180,
    "strength": {"proprietario": 0.8, "importata": 0.6, "assistente": 0.4, "programma": 0.4,
                 "modello": 0.2},
    "owner_floor": 0.5,
    "closed_speedup": 5,
    "quiet_minutes": 30,        # the same note saved twice in a row counts once
    "bulk_limit": 15,           # more notes than this written in bulk_minutes: a program, not a person
    "bulk_minutes": 10,
    "import_level": 0.6,        # a note touched today, at import
}
# "task PART_OF project" points from the part to the whole, but heat runs the other
# way: a project warms its tasks more than a task warms the project.
INVERTED = {"PART_OF", "BELONGS_TO", "LOCATED_IN", "IS_A", "AT"}
COMPUTED = {"SEMANTICALLY_RELATED"}     # similarity is not a link anyone made
CLOSED = {"done", "archived", "chiuso", "chiusa", "completed", "cancelled"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS note(id TEXT PRIMARY KEY, titolo TEXT, tipo TEXT, origine TEXT, quaderno TEXT,
    chiusa INT DEFAULT 0, ritmo REAL, imperativa INT DEFAULT 0, creata TEXT);
CREATE TABLE IF NOT EXISTS legami(da TEXT, a TEXT, forza REAL, pavimento REAL, rinforzato REAL,
    bloccato INT DEFAULT 0, PRIMARY KEY(da, a));
CREATE TABLE IF NOT EXISTS eventi(n INTEGER PRIMARY KEY, quando REAL, giorno TEXT, conversazione TEXT,
    nota TEXT, tipo TEXT, agente TEXT, parole TEXT, annullato INT DEFAULT 0);
CREATE INDEX IF NOT EXISTS eventi_nota ON eventi(nota, quando);
CREATE INDEX IF NOT EXISTS eventi_giorno ON eventi(giorno);
CREATE TABLE IF NOT EXISTS calori(evento INT, nota TEXT, delta REAL, via TEXT);
CREATE INDEX IF NOT EXISTS calori_nota ON calori(nota, evento);
CREATE TABLE IF NOT EXISTS rinforzi(da TEXT, a TEXT, giorno TEXT, PRIMARY KEY(da, a, giorno));
CREATE TABLE IF NOT EXISTS comandi(nota TEXT, tipo TEXT, fino_a TEXT, attivazione REAL, parole TEXT,
    quando TEXT, PRIMARY KEY(nota, tipo));
CREATE TABLE IF NOT EXISTS meta(chiave TEXT PRIMARY KEY, valore TEXT);
"""


class HeatError(ValueError):
    """The request cannot be carried out; the message is meant for a person."""


def _synchronized(method):
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    wrapper.__name__, wrapper.__doc__ = method.__name__, method.__doc__
    return wrapper


class Heat:
    def __init__(self, kuzu_mgr, db_path: str, config: dict = None, decay_rates: dict = None,
                 clock=time.time):
        self.kuzu, self.clock = kuzu_mgr, clock
        cfg = config or {}
        self.cfg = {**DEFAULTS, **cfg, "push": {**DEFAULTS["push"], **(cfg.get("push") or {})},
                    "strength": {**DEFAULTS["strength"], **(cfg.get("strength") or {})}}
        self.machine_agents = set(cfg.get("machine_agents") or [])
        self.decay_rates = decay_rates or {"Node": 0.0025}
        self._lock = threading.RLock()
        self._graph = (None, {}, {})
        self._links_version = 0
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self.db = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(_SCHEMA)

    def close(self):
        with self._lock:
            self.db.close()

    def _today(self) -> str:
        return date.fromtimestamp(self.clock()).isoformat()

    def _meta(self, key: str, value: str = None) -> Optional[str]:
        if value is not None:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, value))
            return value
        row = self.db.execute("SELECT valore FROM meta WHERE chiave=?", (key,)).fetchone()
        return row[0] if row else None

    # ─── What the files say ───────────────────────────────────────────────────

    @_synchronized
    def note_synced(self, node_id: str, title: str, node_type: str, origin: dict, fm: dict,
                    links: Dict[str, str]) -> None:
        """Record a note and its links. `links` maps each target to who made the link:
        an origin, or 'modello'. A strength already learned is never overwritten."""
        rhythm = fm.get("ritmo")
        closed = str(fm.get("status") or fm.get("stato") or "").lower() in CLOSED
        self.db.execute(
            "INSERT INTO note VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET titolo=excluded.titolo,"
            " tipo=excluded.tipo, origine=excluded.origine, quaderno=excluded.quaderno, chiusa=excluded.chiusa,"
            " ritmo=excluded.ritmo, imperativa=excluded.imperativa, creata=excluded.creata",
            (node_id, title, node_type, origin["origine"], origin.get("quaderno", ""), int(closed),
             float(rhythm) if isinstance(rhythm, (int, float)) and rhythm > 0 else None,
             int(fm.get("imperativo") is True), str(fm.get("created_at") or "")[:10]))
        now = self.clock()
        for target, maker in links.items():
            floor = self.cfg["owner_floor"] if maker == "proprietario" else 0.0
            self.db.execute(
                "INSERT INTO legami VALUES(?,?,?,?,?,0) ON CONFLICT(da,a) DO UPDATE SET"
                " pavimento=excluded.pavimento, forza=MAX(forza, excluded.pavimento)",
                (node_id, target, self.cfg["strength"][maker], floor, now))
        self._links_version += 1

    @_synchronized
    def note_gone(self, node_id: str) -> None:
        self.db.execute("DELETE FROM note WHERE id=?", (node_id,))
        self._links_version += 1

    @_synchronized
    def note_moved(self, old: str, new: str) -> None:
        """Carry strengths and commands to the new id: moving a file is not forgetting it."""
        for table, col in (("legami", "da"), ("legami", "a"), ("comandi", "nota"),
                           ("eventi", "nota"), ("calori", "nota")):
            self.db.execute(f"UPDATE OR REPLACE {table} SET {col}=? WHERE {col}=?", (new, old))
        self.db.execute("DELETE FROM note WHERE id=?", (old,))
        self._links_version += 1

    @_synchronized
    def note(self, node_id: str) -> Optional[dict]:
        row = self.db.execute("SELECT * FROM note WHERE id=?", (node_id,)).fetchone()
        return dict(row) if row else None

    def warms(self, node_id: str) -> bool:
        """Does writing this note say something about the owner's interest?"""
        n = self.note(node_id)
        return bool(n) and n["origine"] != "programma" and not n["quaderno"]

    def is_named(self, node_id: str, text: str) -> bool:
        n = self.note(node_id)
        return bool(n) and fold(text) in {fold(n["titolo"]), fold(node_id.split("__")[-1])} - {""}

    # ─── The graph heat runs on ───────────────────────────────────────────────

    def _strength(self, row, now: float) -> float:
        """Strength today: what was learned fades towards the floor."""
        half = self.cfg["link_half_life_days"] * DAY
        faded = 0.5 ** (max(0.0, now - row["rinforzato"]) / half)
        return row["pavimento"] + max(0.0, row["forza"] - row["pavimento"]) * faded

    def _neighbours(self) -> tuple:
        """({note: {neighbour: (coefficient, type)}}, {note: title}). Cached for an hour,
        or until a link changes."""
        now = self.clock()
        key = (self.kuzu.edges_version, self._links_version, int(now // 3600))
        if self._graph[0] == key:
            return self._graph[1], self._graph[2]
        titles = {r["id"]: r["titolo"] for r in self.db.execute("SELECT id, titolo FROM note")}
        rows = {(r["da"], r["a"]): r for r in self.db.execute("SELECT * FROM legami")}
        graph: Dict[str, dict] = {}

        def join(a, b, coefficient, kind):
            old = graph.setdefault(a, {}).get(b)
            if old is None or coefficient > old[0]:
                graph[a][b] = (coefficient, kind)

        for source, target, kind in self.kuzu.get_all_edges():
            row, back = rows.get((source, target)), rows.get((target, source))
            if kind in COMPUTED or source == target or source not in titles or target not in titles \
                    or row is None or row["bloccato"] or (back is not None and back["bloccato"]):
                continue
            strength, weak = self._strength(row, now), self.cfg["backward"]
            forward, backward = (weak, 1.0) if kind in INVERTED else (1.0, weak)
            join(source, target, strength * forward, kind)
            join(target, source, strength * backward, kind)
        self._graph = (key, graph, titles)
        return graph, titles

    def spread(self, source: str, push: float) -> Dict[str, tuple]:
        """{note: (push received, path)} around `source`. A note reached by several paths
        takes the strongest, not the sum. Changes nothing."""
        graph, _ = self._neighbours()
        skip = self._paused()
        best: Dict[str, tuple] = {}
        frontier = {source: (push, [source])}
        for _ in range(self.cfg["max_steps"]):
            reached: Dict[str, tuple] = {}
            for node, (level, path) in frontier.items():
                links = graph.get(node, {})
                share = min(1.0, math.sqrt(self.cfg["hub_degree"] / len(links))) if links else 1.0
                for other, (coefficient, _) in links.items():
                    received = level * coefficient * self.cfg["step_factor"] * share
                    if received < self.cfg["min_push"] or other == source or other in skip \
                            or received <= best.get(other, (0,))[0]:
                        continue
                    best[other] = reached[other] = (received, path + [other])
            frontier = reached
        return best

    # ─── Warming ──────────────────────────────────────────────────────────────

    @_synchronized
    def warm(self, node_id: str, kind: str, agent: str = "", conversation: str = "", words: str = "") -> int:
        """The owner took this note up again. Returns how many notes got warmer (0: did not count)."""
        now, today = self.clock(), self._today()
        node = self.kuzu.get_node(node_id)
        if node is None or self.note(node_id) is None or agent in self.machine_agents:
            return 0
        conversation = conversation or f"{agent or 'file'}:{today}"
        if self.db.execute("SELECT 1 FROM eventi WHERE nota=? AND tipo=? AND quando>? AND annullato=0 LIMIT 1",
                           (node_id, kind, now - self.cfg["quiet_minutes"] * 60)).fetchone():
            return 0
        if kind == "scrittura" and self._is_bulk(now):
            logger.warning(f"Heat: '{node_id}' written amid a bulk change, not counted.")
            return 0
        if node_id in self._paused():
            self._resume(node_id)       # they brought it up themselves: it is no longer "not now"
            node = self.kuzu.get_node(node_id)

        push = self.cfg["push"][kind]
        level = node["activation_level"] or 0.0
        received = self.spread(node_id, push)
        self.db.execute("BEGIN")
        try:
            event = self.db.execute(
                "INSERT INTO eventi(quando,giorno,conversazione,nota,tipo,agente,parole) VALUES(?,?,?,?,?,?,?)",
                (now, today, conversation, node_id, kind, agent, words)).lastrowid
            self.kuzu.update_interaction(node_id, push * (1 - level), agent=agent, now=now)
            self._log(event, node_id, push * (1 - level), [node_id])
            for other, (amount, path) in received.items():
                current = self.kuzu.get_node(other)["activation_level"] or 0.0
                delta = amount * (1 - current)
                self.kuzu.update_activation(other, current + delta)
                self._log(event, other, delta, path)
            self._learn(node_id, conversation, today, now)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        return 1 + len(received)

    @_synchronized
    def warm_once_a_day(self, node_id: str, source: str, day: str, words: str = "") -> int:
        """Something the owner did, seen through a source: it counts once per day, note and source."""
        conversation = f"{source}:{day}"
        if self.db.execute("SELECT 1 FROM eventi WHERE nota=? AND tipo='attivita' AND conversazione=? LIMIT 1",
                           (node_id, conversation)).fetchone():
            return 0
        return self.warm(node_id, "attivita", source, conversation, words)

    def _log(self, event: int, node_id: str, delta: float, path: List[str]) -> None:
        self.db.execute("INSERT INTO calori VALUES(?,?,?,?)", (event, node_id, delta, json.dumps(path)))

    def _is_bulk(self, now: float) -> bool:
        n = self.db.execute("SELECT COUNT(DISTINCT nota) FROM eventi WHERE tipo='scrittura' AND quando>?",
                            (now - self.cfg["bulk_minutes"] * 60,)).fetchone()[0]
        return n >= self.cfg["bulk_limit"]

    def _learn(self, node_id: str, conversation: str, today: str, now: float) -> None:
        """Strengthen the links to whatever else came up in this conversation or today."""
        together = {r[0] for r in self.db.execute(
            "SELECT DISTINCT nota FROM eventi WHERE annullato=0 AND nota<>? AND (conversazione=? OR giorno=?)",
            (node_id, conversation, today))}
        if not together:
            return
        rows = self.db.execute("SELECT * FROM legami WHERE bloccato=0 AND (da=? OR a=?)", (node_id, node_id)).fetchall()
        for row in rows:
            if (row["a"] if row["da"] == node_id else row["da"]) not in together:
                continue
            if self.db.execute("INSERT OR IGNORE INTO rinforzi VALUES(?,?,?)",
                               (row["da"], row["a"], today)).rowcount:
                strength = self._strength(row, now)
                self.db.execute("UPDATE legami SET forza=?, rinforzato=? WHERE da=? AND a=?",
                                (strength + self.cfg["learn_rate"] * (1 - strength), now, row["da"], row["a"]))
                self._links_version += 1

    # ─── Cooling ──────────────────────────────────────────────────────────────

    @_synchronized
    def decay(self) -> None:
        """Each note cools at its own pace; paused, imperative and pinned ones do not."""
        back = self._expired()
        for node_id in back:
            self._resume(node_id)
        # A note coming back today owes nothing for the time it was away.
        still = self._paused() | set(back) | {r[0] for r in self.db.execute("SELECT nota FROM comandi WHERE tipo='viva'")}
        rates = {}
        for r in self.db.execute("SELECT * FROM note WHERE chiusa=1 OR imperativa=1 OR ritmo IS NOT NULL"):
            rate = self.decay_rates.get(r["tipo"] or "Node", self.decay_rates.get("Node", 0.0025))
            if r["ritmo"]:
                rate = min(rate, 1 - 0.5 ** (1 / (r["ritmo"] * 24)))
            if r["chiusa"]:
                rate = 1 - (1 - rate) ** self.cfg["closed_speedup"]
            elif r["imperativa"]:
                rate = 0.0
            rates[r["id"]] = rate
        rates.update({n: 0.0 for n in still})
        self.kuzu.apply_decay_per_node(self.decay_rates, overrides=rates, now=self.clock())

    # ─── The owner's commands ─────────────────────────────────────────────────

    def _paused(self) -> set:
        return {r[0] for r in self.db.execute("SELECT nota FROM comandi WHERE tipo='pausa'")}

    def _expired(self) -> List[str]:
        return [r[0] for r in self.db.execute(
            "SELECT nota FROM comandi WHERE tipo='pausa' AND fino_a<>'' AND fino_a<=?", (self._today(),))]

    def _resume(self, node_id: str) -> None:
        row = self.db.execute("SELECT attivazione FROM comandi WHERE nota=? AND tipo='pausa'", (node_id,)).fetchone()
        if row:
            self.kuzu.update_activation(node_id, row[0] or 0.0)
            self.db.execute("DELETE FROM comandi WHERE nota=? AND tipo='pausa'", (node_id,))

    def _must_exist(self, node_id: str) -> dict:
        node = self.kuzu.get_node(node_id)
        if node is None or self.note(node_id) is None:
            raise HeatError(f"Non trovo la nota '{node_id}'.")
        return node

    def _command(self, node_id: str, kind: str, words: str, until: str = "", level: float = None) -> None:
        self.db.execute("INSERT OR REPLACE INTO comandi VALUES(?,?,?,?,?,?)",
                        (node_id, kind, until, level, words, self._today()))

    @_synchronized
    def keep_alive(self, node_id: str, words: str = "") -> None:
        self._must_exist(node_id)
        self._resume(node_id)
        self._command(node_id, "viva", words)

    @_synchronized
    def not_now(self, node_id: str, until: str = "", words: str = "") -> None:
        """Out of the way without losing anything: its heat is set aside and comes back as it was."""
        node = self._must_exist(node_id)
        if until:
            try:
                until = date.fromisoformat(until).isoformat()
            except ValueError:
                raise HeatError("La data va scritta come AAAA-MM-GG.")
            if until <= self._today():
                raise HeatError("La data deve essere futura.")
        self.db.execute("DELETE FROM comandi WHERE nota=? AND tipo='viva'", (node_id,))
        old = self.db.execute("SELECT attivazione FROM comandi WHERE nota=? AND tipo='pausa'", (node_id,)).fetchone()
        self._command(node_id, "pausa", words, until, old[0] if old else node["activation_level"])
        self.kuzu.update_activation(node_id, 0.0)

    @_synchronized
    def normal(self, node_id: str) -> None:
        """Undo keep_alive and not_now."""
        self._must_exist(node_id)
        self._resume(node_id)
        self.db.execute("DELETE FROM comandi WHERE nota=?", (node_id,))

    @_synchronized
    def change_subject(self, conversation: str) -> int:
        """Take back the heat this conversation gave. Returns how many notes cooled."""
        if not conversation:
            raise HeatError("Serve l'identificativo della conversazione.")
        rows = self.db.execute(
            "SELECT c.nota, SUM(c.delta) FROM calori c JOIN eventi e ON e.n=c.evento"
            " WHERE e.conversazione=? AND e.annullato=0 GROUP BY c.nota", (conversation,)).fetchall()
        for node_id, delta in rows:
            node = self.kuzu.get_node(node_id)
            if node:
                self.kuzu.update_activation(node_id, max(0.0, (node["activation_level"] or 0.0) - delta))
        self.db.execute("UPDATE eventi SET annullato=1 WHERE conversazione=?", (conversation,))
        return len(rows)

    @_synchronized
    def unrelated(self, a: str, b: str) -> None:
        """These two have nothing to do with each other: no heat between them, for good."""
        self._must_exist(a), self._must_exist(b)
        for x, y in ((a, b), (b, a)):
            self.db.execute("INSERT INTO legami VALUES(?,?,0,0,?,1) ON CONFLICT(da,a) DO UPDATE SET bloccato=1",
                            (x, y, self.clock()))
        self._links_version += 1

    @_synchronized
    def why(self, node_id: str) -> Optional[dict]:
        """The last thing that warmed this note, and the path it took."""
        row = self.db.execute(
            "SELECT c.via, e.quando, e.tipo, e.parole FROM calori c JOIN eventi e ON e.n=c.evento"
            " WHERE c.nota=? AND e.annullato=0 ORDER BY e.n DESC LIMIT 1", (node_id,)).fetchone()
        if not row:
            return None
        return {"percorso": json.loads(row["via"]), "quando": self._stamp(row["quando"]),
                "tipo": row["tipo"], "parole": row["parole"]}

    @staticmethod
    def _stamp(ts: float) -> str:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")

    @_synchronized
    def explain(self, path: List[str]) -> str:
        """A path in words: 'Mutuo ← Arredo ← Tubo'."""
        _, titles = self._neighbours()
        return " ← ".join(titles.get(n, n) for n in reversed(path))

    # ─── Import ───────────────────────────────────────────────────────────────

    @_synchronized
    def import_vault(self, force: bool = False) -> Optional[dict]:
        """First start on an existing vault: heat from the last real touch, no push and no
        spreading. Returns the report, or None if already done."""
        if self._meta("importazione") and not force:
            return None
        now, report = self.clock(), []
        for n in self.db.execute("SELECT * FROM note ORDER BY id").fetchall():
            node = self.kuzu.get_node(n["id"])
            touched, source = self._last_touch(n, node)
            rate = self.decay_rates.get(n["tipo"] or "Node", self.decay_rates.get("Node", 0.0025))
            level = self.cfg["import_level"] * (1 - rate) ** (max(0.0, now - touched) / 3600)
            report.append({"nota": n["id"], "origine": n["origine"], "quaderno": n["quaderno"],
                           "ultimo_tocco": self._stamp(touched)[:10], "da": source,
                           "prima": round(node["activation_level"] or 0.0, 4), "calore": round(level, 4)})
            self.kuzu.seed_activation(n["id"], level, touched, now)
        done = self._meta("importazione", datetime.fromtimestamp(now).isoformat(timespec="seconds"))
        return {"quando": done, "note": report}

    def _last_touch(self, n, node: dict) -> tuple:
        """The graph remembers real interactions; without any, its date is only the day the
        database was built, and the note's own date is more honest."""
        if (node["interaction_count"] or 0) > 0 and node["last_interaction"]:
            return node["last_interaction"], "interazione"
        try:
            return datetime.fromisoformat(n["creata"]).timestamp(), "creazione"
        except ValueError:
            return node["last_interaction"] or 0.0, "indice"

    # ─── Backup ───────────────────────────────────────────────────────────────

    @_synchronized
    def snapshot(self) -> dict:
        """Everything here that no file can give back."""
        return {
            "importazione": self._meta("importazione"),
            "legami": [[r["da"], r["a"], round(r["forza"], 5), r["pavimento"], round(r["rinforzato"]), r["bloccato"]]
                       for r in self.db.execute("SELECT * FROM legami ORDER BY da, a")],
            "comandi": [dict(r) for r in self.db.execute("SELECT * FROM comandi ORDER BY nota, tipo")],
        }

    @_synchronized
    def restore(self, data: dict) -> None:
        self.db.executemany("INSERT OR REPLACE INTO legami VALUES(?,?,?,?,?,?)", data.get("legami") or [])
        for c in data.get("comandi") or []:
            self.db.execute("INSERT OR REPLACE INTO comandi VALUES(:nota,:tipo,:fino_a,:attivazione,:parole,:quando)", c)
        if data.get("importazione"):
            self._meta("importazione", data["importazione"])
        self._links_version += 1
