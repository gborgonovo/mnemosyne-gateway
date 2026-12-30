import os
from types import SimpleNamespace
import sys
import time
import yaml
import re
import hashlib
import logging
import datetime
import queue
import threading
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from core.kuzu_manager import KuzuManager
from core.notebook import fold
from core.vector_store import VectorStore
from core.utils import normalize_node_name, node_id_from_path, _normalize_segment, strip_leading_frontmatter, atomic_write, render_markdown

logging.basicConfig(level=logging.INFO, format='%(asctime)s - FileWatcher - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# Edge types NOT derived from markdown files: computed by other workers (the
# Gardener's semantic similarity pass) and therefore exempt from the file-sync
# edge reconciliation, which would otherwise wipe them on every save.
EPHEMERAL_EDGE_TYPES = {"SEMANTICALLY_RELATED"}


def _hash_body(body: str) -> str:
    """Content hash of a node body. Drives re-embed/enrichment decisions instead
    of fragile mtime heuristics: the body is what changes by hand, the
    frontmatter is what the system rewrites, so hashing only the body lets a
    system-triggered frontmatter rewrite be recognised as a no-op."""
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()


# Syncthing conflict copies are named "name.sync-conflict-DATE-TIME-DEVICE.md":
# they still end in .md, so a bare endswith('.md') would index them as real
# nodes (the OOM incident: 250 conflict files doubled the graph). Exclude them.
SYNC_CONFLICT_MARKER = ".sync-conflict-"


def _is_indexable_md(path: str, knowledge_dir: str | None = None) -> bool:
    """True for real markdown files, excluding Syncthing conflict copies and anything
    under a hidden folder (.stversions, .trash, .git): archived copies there would be
    indexed as duplicate nodes, like the conflict copies of the OOM incident."""
    name = os.path.basename(path)
    if not name.endswith('.md') or SYNC_CONFLICT_MARKER in name or name.startswith('.'):
        return False
    if knowledge_dir:
        rel = os.path.relpath(path, knowledge_dir)
        if any(part.startswith('.') for part in rel.split(os.sep)[:-1]):
            return False
    return True


class WikiSyncHandler(FileSystemEventHandler):
    def __init__(self, kuzu_mgr: KuzuManager, vector_store: VectorStore,
                 knowledge_dir: str, am=None, llm=None):
        super().__init__()
        self.kuzu_mgr = kuzu_mgr
        self.vector_store = vector_store
        self.knowledge_dir = knowledge_dir
        self.am = am
        self.llm = llm
        self.heat = getattr(am, "heat", None)
        self.origins = None             # core.origins.Origins, when the vault has been imported
        self._names: dict = {}          # fold(title or alias) -> {node ids}, for links by another name
        self._enrich_queue = queue.Queue()
        # Maps normalized basename -> [path_based_node_id, ...].
        # Built during startup; maintained incrementally on create/delete/move.
        self._basename_index: dict = {}
        # Maps node_id -> {relative file paths that currently produce it}.
        # Path-based IDs already eliminate cross-folder basename collisions (two
        # files with the same name in different folders get different IDs), but
        # a same-folder normalization collision is still possible (e.g. 'x.md'
        # and 'X.md', or 'note-a.md' and 'note_a.md', normalize to the same ID).
        # Used to flag such collisions and to avoid wiping a node's graph/vector
        # data when one of its backing files is deleted while another survives.
        self._node_id_paths: dict = {}
        self.collisions: dict = {}
        # Result of the last ghost reconciliation (see reconcile_ghosts), for /status.
        self.last_reconcile: dict = {"removed": 0, "at": None, "skipped": False}
        if llm is not None:
            t = threading.Thread(target=self._run_enrichment_worker, daemon=True)
            t.start()

    def dispatch(self, event):
        """Guard the observer thread: a failure on one file must not tear down the
        whole watcher (which would silently stop indexing every later change)."""
        try:
            super().dispatch(event)
        except Exception as e:
            src = getattr(event, 'src_path', '?')
            logger.error(f"Watcher dispatch error for '{src}': {e}", exc_info=True)

    # ─── Watchdog event handlers ───────────────────────────────────────────────

    def on_modified(self, event):
        if not event.is_directory and _is_indexable_md(event.src_path, self.knowledge_dir):
            logger.info(f"File modified: {event.src_path}")
            self._sync_file(event.src_path, is_startup_sync=False)

    def on_created(self, event):
        if not event.is_directory and _is_indexable_md(event.src_path, self.knowledge_dir):
            logger.info(f"File created: {event.src_path}")
            node_id, display_name = node_id_from_path(event.src_path, self.knowledge_dir)
            basename_key = _normalize_segment(display_name)
            self._basename_index.setdefault(basename_key, [])
            if node_id not in self._basename_index[basename_key]:
                self._basename_index[basename_key].append(node_id)
            self._sync_file(event.src_path, is_startup_sync=False)

    def on_deleted(self, event):
        if not event.is_directory and _is_indexable_md(event.src_path, self.knowledge_dir):
            logger.info(f"File deleted: {event.src_path}")
            node_id, display_name = node_id_from_path(event.src_path, self.knowledge_dir)
            basename_key = _normalize_segment(display_name)
            ids = self._basename_index.get(basename_key, [])
            if node_id in ids:
                ids.remove(node_id)
                if not ids:
                    self._basename_index.pop(basename_key, None)
            rel_path = os.path.relpath(event.src_path, self.knowledge_dir)
            no_survivor = self._unregister_path(node_id, rel_path)
            if no_survivor:
                self.kuzu_mgr.delete_node(node_id)
                self.vector_store.delete_node(node_id)
                if self.heat:
                    self.heat.note_gone(node_id)
                logger.info(f"Node '{node_id}' removed from DBs.")
            else:
                survivors = sorted(self._node_id_paths.get(node_id, []))
                logger.warning(
                    f"Node '{node_id}' kept: still backed by {survivors} "
                    f"after deleting '{rel_path}'."
                )
                # Refresh the node's graph/vector data from a surviving file so
                # it doesn't keep reflecting the just-deleted file's content.
                survivor_path = os.path.join(self.knowledge_dir, survivors[0])
                if os.path.isfile(survivor_path):
                    self._sync_file(survivor_path, is_startup_sync=False)

    def on_moved(self, event):
        if event.is_directory:
            return
        if not _is_indexable_md(event.dest_path, self.knowledge_dir):
            # Moved out of the indexable space (e.g. Obsidian's .trash): it's a deletion.
            if _is_indexable_md(event.src_path, self.knowledge_dir):
                self.on_deleted(SimpleNamespace(is_directory=False, src_path=event.src_path))
            return
        logger.info(f"File moved: {event.src_path} -> {event.dest_path}")
        src_id, src_display = node_id_from_path(event.src_path, self.knowledge_dir)
        dst_id, dst_display = node_id_from_path(event.dest_path, self.knowledge_dir)
        src_rel_path = os.path.relpath(event.src_path, self.knowledge_dir)
        no_survivor = self._unregister_path(src_id, src_rel_path)
        moved = self.kuzu_mgr.get_node(src_id) if self.heat and src_id != dst_id and no_survivor else None
        if src_id != dst_id:
            # Remove old node from DB and index, unless another file still
            # backs the same (pre-move) node_id.
            if no_survivor:
                self.kuzu_mgr.delete_node(src_id)
                self.vector_store.delete_node(src_id)
            src_key = _normalize_segment(src_display)
            ids = self._basename_index.get(src_key, [])
            if src_id in ids:
                ids.remove(src_id)
                if not ids:
                    self._basename_index.pop(src_key, None)
            # Register new path in index
            dst_key = _normalize_segment(dst_display)
            self._basename_index.setdefault(dst_key, [])
            if dst_id not in self._basename_index[dst_key]:
                self._basename_index[dst_key].append(dst_id)
        if moved and self.heat.note(src_id):
            self.heat.note_moved(src_id, dst_id)
            self._sync_file(event.dest_path, is_startup_sync=True)
            self.kuzu_mgr.seed_activation(dst_id, moved["activation_level"] or 0.0,
                                          moved["last_interaction"] or 0.0, time.time())
            return
        self._sync_file(event.dest_path, is_startup_sync=False)

    # ─── Node-id collision tracking ────────────────────────────────────────────

    def _register_path(self, node_id: str, rel_path: str):
        """Record that rel_path currently produces node_id.

        Flags a collision when another file already claims the same node_id
        (e.g. 'x.md' and 'X.md', or 'note-a.md' and 'note_a.md', in the same
        folder: distinct files that normalize to the same path-based ID).
        """
        paths = self._node_id_paths.setdefault(node_id, set())
        paths.add(rel_path)
        if len(paths) > 1:
            self.collisions[node_id] = {"paths": sorted(paths)}
            logger.warning(f"Basename collision on node_id '{node_id}': {sorted(paths)}")
        else:
            self.collisions.pop(node_id, None)

    def _unregister_path(self, node_id: str, rel_path: str) -> bool:
        """Remove rel_path from node_id's backing-path set.

        Returns True if no path remains for node_id (caller should delete the
        node), False if another file still maps to it (caller should keep the
        node's graph/vector data intact).
        """
        paths = self._node_id_paths.get(node_id)
        if paths is not None:
            paths.discard(rel_path)
            if not paths:
                self._node_id_paths.pop(node_id, None)
        remaining = self._node_id_paths.get(node_id)
        if remaining:
            self.collisions[node_id] = {"paths": sorted(remaining)}
            return False
        self.collisions.pop(node_id, None)
        return True

    # ─── Ghost reconciliation ──────────────────────────────────────────────────

    def _on_disk_ids(self) -> set:
        """node_id of every indexable .md currently under knowledge_dir."""
        ids = set()
        for root, dirs, files in os.walk(self.knowledge_dir):
            dirs[:] = [x for x in dirs if not x.startswith('.')]  # .stversions, .trash, .git: mai nodi
            for f in files:
                if _is_indexable_md(f):
                    nid, _ = node_id_from_path(os.path.join(root, f), self.knowledge_dir)
                    ids.add(nid)
        return ids

    def reconcile_ghosts(self, max_fraction: float = 0.5) -> dict:
        """Remove ghost nodes: entries in KuzuDB/ChromaDB whose backing .md file no
        longer exists (deleted/moved while the gateway was down, or a missed inotify
        event). The filesystem is the source of truth.

        Preserves wikilink/relation STUBS that are still referenced by an existing
        file (they have no file of their own but a live node points to them; a sync
        would just recreate them). Never touches internal indexes because those are
        built from files only, so they contain no ghosts.

        Safety: does nothing if there are no files on disk at all (transient
        unreadable/empty knowledge dir), and skips with an error if the ghosts would
        exceed `max_fraction` of the DB (guards against a bug or fault wiping the
        graph). Returns a summary dict, also stored on self.last_reconcile.
        """
        now = datetime.datetime.now().isoformat(timespec="seconds")
        on_disk = self._on_disk_ids()
        if not on_disk:
            logger.warning("Ghost reconcile skipped: no .md files found on disk "
                           "(refusing to delete every node).")
            self.last_reconcile = {"removed": 0, "at": now, "skipped": True}
            return self.last_reconcile

        # Chroma ghosts: parent ids with no file (content ghosts — the search/briefing pain).
        chroma_parents = set()
        for entry in self.vector_store.list_nodes():
            meta = entry.get("metadata") or {}
            chroma_parents.add(meta.get("_parent_id", entry["name"]))
        chroma_ghosts = chroma_parents - on_disk

        # Live stub targets: referenced by an edge FROM an on-disk node → keep them.
        live_targets = set()
        for nid in on_disk:
            for edge in self.kuzu_mgr.get_outgoing_edges(nid):
                live_targets.add(edge["target"])

        kuzu_names = {n["name"] for n in self.kuzu_mgr.get_all_nodes()}
        kuzu_ghosts = kuzu_names - on_disk - live_targets

        ghosts = chroma_ghosts | kuzu_ghosts
        if not ghosts:
            self.last_reconcile = {"removed": 0, "at": now, "skipped": False}
            return self.last_reconcile

        total_db = len(kuzu_names | chroma_parents) or 1
        if len(ghosts) > max_fraction * total_db:
            logger.error(
                f"Ghost reconcile skipped: {len(ghosts)} ghosts exceed "
                f"{max_fraction:.0%} of {total_db} DB nodes. Refusing bulk deletion; "
                f"investigate before running manually."
            )
            self.last_reconcile = {"removed": 0, "at": now, "skipped": True}
            return self.last_reconcile

        for gid in sorted(ghosts):
            self.kuzu_mgr.delete_node(gid)
            self.vector_store.delete_node(gid)
            if self.heat:
                self.heat.note_gone(gid)
            logger.info(f"Ghost removed: '{gid}' (no file on disk).")

        logger.info(f"Ghost reconcile: removed {len(ghosts)} node(s) with no file.")
        self.last_reconcile = {"removed": len(ghosts), "at": now, "skipped": False}
        return self.last_reconcile

    # ─── Basename index ────────────────────────────────────────────────────────

    def _build_basename_index(self):
        """Scan knowledge_dir and populate _basename_index.

        Must be called before the cold boot sync pass so that wikilink
        resolution has complete visibility over all nodes. Maps each
        normalized basename to the list of path-based node IDs that share it.
        """
        self._basename_index = {}
        for root, dirs, files in os.walk(self.knowledge_dir):
            dirs[:] = [x for x in dirs if not x.startswith('.')]  # .stversions, .trash, .git: mai nodi
            for f in files:
                if not _is_indexable_md(f):
                    continue
                fp = os.path.join(root, f)
                node_id, display_name = node_id_from_path(fp, self.knowledge_dir)
                basename_key = _normalize_segment(display_name)
                self._basename_index.setdefault(basename_key, [])
                if node_id not in self._basename_index[basename_key]:
                    self._basename_index[basename_key].append(node_id)
                if self.origins:
                    fm, _, _, _ = self._parse_markdown(fp)
                    self._register_names(node_id, fm or {})
        logger.info(f"Basename index built: {len(self._basename_index)} unique basenames, "
                    f"{sum(len(v) for v in self._basename_index.values())} total entries.")

    def _register_names(self, node_id: str, fm: dict):
        for ids in self._names.values():
            ids.discard(node_id)
        # Its id is a name too: applications link by full id, and _normalize_segment
        # squeezes the "__", which used to send those links to an empty placeholder.
        for name in self.origins.names(fm) | {fold(node_id)}:
            self._names.setdefault(name, set()).add(node_id)

    def _resolve_wikilink(self, basename: str, source_filepath: str) -> list:
        """Resolve a wikilink target (display basename) to path-based node ID(s).

        Returns a list (usually length 1) of node IDs to create edges toward.

        Resolution rules:
        1. Single match in index: use it.
        2. Multiple matches: prefer the one sharing the same first path segment
           (project folder) as source_filepath.
        3. Still tied: return all candidates (create edges to all).
        4. No match at all: return [basename] as a stub ID so the edge is
           created with a placeholder; when the target file arrives, the watcher
           syncs it under the correct path-based ID.
        """
        norm_base = _normalize_segment(basename)
        candidates = list(self._basename_index.get(norm_base, []))

        if self.origins:
            if not candidates:
                candidates = sorted(self._names.get(fold(basename.split("#")[0]), ()))
            own = [c for c in candidates if c.startswith(self.origins.notebook_prefix)]
            if own:
                return own  # the notebook's note stands for its homonyms elsewhere

        if not candidates:
            return [norm_base]  # stub: will be filled when the file is created
        if len(candidates) == 1:
            return candidates

        # Prefer same top-level folder (project) as source
        src_rel = os.path.relpath(os.path.abspath(source_filepath),
                                  os.path.abspath(self.knowledge_dir))
        src_parts = src_rel.replace("\\", "/").split("/")
        src_project = _normalize_segment(src_parts[0]) if src_parts else ""

        preferred = [c for c in candidates if c.startswith(src_project + "__") or c == src_project]
        if len(preferred) == 1:
            return preferred

        logger.debug(f"Wikilink [[{basename}]] ambiguous: {candidates}. Creating edges to all.")
        return candidates

    # ─── Enrichment worker ─────────────────────────────────────────────────────

    def _run_enrichment_worker(self):
        """Background thread: calls LLM to extract relations and writes them to frontmatter."""
        while True:
            item = self._enrich_queue.get()
            if item is None:
                break
            filepath, node_id, display_name, body, context_nodes = item
            try:
                # Re-read current state: file may have been enriched already or deleted
                fm, body_now, _, _ = self._parse_markdown(filepath)
                if fm is None:
                    continue
                if fm.get('enriched_hash') == _hash_body(body_now) or fm.get('enrichment') == 'skip':
                    continue
                all_nodes = {n['name'] for n in self.kuzu_mgr.get_all_nodes()}
                all_nodes.update(context_nodes)
                _, relationships = self.llm.extract_entities(body_now, context_nodes=sorted(all_nodes), current_node=display_name)
                llm_relations = []
                for rel in relationships:
                    src = normalize_node_name(str(rel.get('source', '')))
                    tgt_raw = str(rel.get('target', ''))
                    tgt_norm = normalize_node_name(tgt_raw)
                    # Resolve tgt to path-based ID if possible
                    resolved = self._resolve_wikilink(tgt_norm, filepath)
                    tgt_id = resolved[0] if resolved else tgt_norm
                    if (src == node_id or src == _normalize_segment(display_name)) \
                            and tgt_id in all_nodes and tgt_id != node_id:
                        llm_relations.append({
                            'target': tgt_raw,
                            'type': str(rel.get('type', 'RELATED_TO')).upper(),
                            'source': 'llm',
                        })
                fm, body_now, _, _ = self._parse_markdown(filepath)
                if fm is None:
                    continue
                existing = fm.get('relations') or []
                user_relations = [r for r in existing if r.get('source') != 'llm']
                fm['relations'] = user_relations + llm_relations
                fm['enriched_at'] = datetime.datetime.now()
                fm['enriched_hash'] = _hash_body(body_now)
                self._write_frontmatter(filepath, fm, body_now)
                logger.info(f"Enrichment: '{node_id}' -> {len(llm_relations)} llm + {len(user_relations)} user relations")
            except Exception as e:
                logger.error(f"Enrichment error for '{node_id}': {e}")
            finally:
                self._enrich_queue.task_done()

    # ─── Markdown helpers ──────────────────────────────────────────────────────

    def _load_folder_defaults(self, filepath: str) -> dict:
        """Read _defaults.yaml from the file's parent folder, if present."""
        defaults_path = os.path.join(os.path.dirname(filepath), '_defaults.yaml')
        if os.path.exists(defaults_path):
            try:
                with open(defaults_path, 'r') as f:
                    return yaml.safe_load(f) or {}
            except Exception as e:
                logger.warning(f"Could not read {defaults_path}: {e}")
        return {}

    def _parse_markdown(self, filepath: str):
        """Extract frontmatter, body, and raw wikilink basenames. Returns has_frontmatter flag."""
        frontmatter, body, wikilinks = {}, "", []
        has_frontmatter = False
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                content = f.read()

            yaml_match = re.match(r'^---\n(.*?)\n---\n(.*)', content, re.DOTALL)
            if yaml_match:
                has_frontmatter = True
                try:
                    frontmatter = yaml.safe_load(yaml_match.group(1)) or {}
                except yaml.YAMLError as e:
                    logger.error(f"Invalid YAML in {filepath}: {e}")
                body = yaml_match.group(2).strip()
            else:
                body = content.strip()

            # Collect wikilink display basenames (not normalized yet; resolution
            # happens in _sync_file using _resolve_wikilink).
            for wl in re.findall(r'\[\[(.*?)\]\]', body):
                target = wl.split('|')[0].strip()
                if target:
                    wikilinks.append(target)

            return frontmatter, body, wikilinks, has_frontmatter
        except Exception as e:
            logger.error(f"Error parsing file {filepath}: {e}")
            return None, None, [], False

    def _write_frontmatter(self, filepath: str, frontmatter: dict, body: str):
        """Write frontmatter + body back to file (atomically)."""
        body = strip_leading_frontmatter(body)
        atomic_write(filepath, render_markdown(frontmatter, body))

    # ─── Core sync ────────────────────────────────────────────────────────────

    def _sync_file(self, filepath: str, is_startup_sync: bool = False):
        node_id, display_name = node_id_from_path(filepath, self.knowledge_dir)
        rel_path = os.path.relpath(filepath, self.knowledge_dir)
        self._register_path(node_id, rel_path)

        frontmatter, body, raw_wikilinks, has_frontmatter = self._parse_markdown(filepath)
        if frontmatter is None:
            return

        # Apply folder defaults then system defaults
        needs_rewrite = False
        folder_defaults = self._load_folder_defaults(filepath)
        for key, value in folder_defaults.items():
            if key not in frontmatter:
                frontmatter[key] = value
                needs_rewrite = True

        if 'title' not in frontmatter:
            frontmatter['title'] = display_name.replace('_', ' ')
            needs_rewrite = True
        if 'type' not in frontmatter:
            frontmatter['type'] = "Reference"
            needs_rewrite = True
        if 'scope' not in frontmatter:
            frontmatter['scope'] = "Public"
            needs_rewrite = True
        if 'created_at' not in frontmatter:
            mtime = os.path.getmtime(filepath)
            frontmatter['created_at'] = datetime.date.fromtimestamp(mtime).isoformat()
            needs_rewrite = True

        if not has_frontmatter or needs_rewrite:
            self._write_frontmatter(filepath, frontmatter, body)
            logger.info(f"Frontmatter written for '{node_id}'")

        node_type = frontmatter.get('type', 'Node')
        scope = frontmatter.get('scope', 'Public')
        if isinstance(scope, list):
            scope = scope[0]
        project = frontmatter.get('project', '')
        if isinstance(project, list):
            project = project[0] if project else ''
        project = str(project) if project else ''

        # ChromaDB sync (B3: re-embed only on body change)
        file_mtime = os.path.getmtime(filepath)
        body_hash = _hash_body(body)
        existing = self.vector_store.get_node(node_id)
        existing_meta = existing.get('metadata', {}) if existing else {}
        body_changed = existing_meta.get('_body_hash') != body_hash

        frontmatter['_body_hash'] = body_hash
        frontmatter['_mtime'] = file_mtime
        frontmatter['_source_path'] = rel_path
        if body_changed:
            self.vector_store.upsert_node(node_id, body, frontmatter, display_name=display_name)
        else:
            self.vector_store.update_metadata(node_id, frontmatter, display_name=display_name)
            logger.debug(f"Skipping re-embed for '{node_id}' (body unchanged)")

        # KuzuDB: ensure node exists with current metadata
        title = frontmatter.get('title', display_name.replace('_', ' ')).replace('_', ' ')
        # A machine write (e.g. Clio importing episodes) declares the hash of the body it
        # wrote. While the body still matches, the node is born cold and gets no recency
        # boost or proximity propagation: heat must measure Giorgio's interest, not what a
        # program touched. Once he edits the body, the hashes differ and heat works as usual.
        machine_write = frontmatter.get('machine_body_hash') == body_hash
        # With the new heat every note is born cold: the push below, or the import, warms it.
        born = 0.0 if machine_write or self.heat else 0.5
        self.kuzu_mgr.add_node(node_id, initial_activation=born, node_type=node_type,
                               scope=scope, display_name=title, project=project)
        self.kuzu_mgr.update_node_metadata(node_id, node_type=node_type, scope=scope, project=project)

        def _ensure_stub(target_id: str):
            if not self.kuzu_mgr.get_node(target_id):
                self.kuzu_mgr.add_node(target_id, node_type="Node", scope=scope, project=project,
                                       initial_activation=0.0 if self.heat else 0.5)

        # Resolve wikilinks and frontmatter relations to path-based IDs, then
        # build the desired set of outgoing edges.
        desired = {}  # (target_node_id, edge_type) -> weight
        makers = {}   # target_node_id -> who made the link, the most trusted if several
        origin = self.origins.of(filepath, frontmatter) if self.origins else None
        if origin:
            self._register_names(node_id, frontmatter)

        def _made_by(target_id: str, maker: str):
            rank = {"modello": 0, "programma": 1, "assistente": 2, "importata": 3, "proprietario": 4}
            if rank[maker] >= rank.get(makers.get(target_id), -1):
                makers[target_id] = maker

        for wl_display in raw_wikilinks:
            for tid in self._resolve_wikilink(wl_display, filepath):
                desired[(tid, "LINKED_TO")] = 0.8
                if origin:
                    _made_by(tid, origin["origine"])

        relations = frontmatter.get('relations', [])
        if isinstance(relations, list):
            for rel in relations:
                target = str(rel.get('target', '')).strip()
                rel_type = str(rel.get('type', 'RELATED_TO')).upper()
                if target:
                    for tid in self._resolve_wikilink(target, filepath):
                        desired[(tid, rel_type)] = 1.0
                        if origin:
                            _made_by(tid, "modello" if rel.get("source") == "llm" else origin["origine"])

        # Reconcile: remove stale file-derived edges; keep ephemeral ones.
        for edge in self.kuzu_mgr.get_outgoing_edges(node_id):
            etype = edge['type']
            if etype in EPHEMERAL_EDGE_TYPES:
                continue
            if (edge['target'], etype) not in desired:
                self.kuzu_mgr.delete_edge(node_id, edge['target'], etype)

        for (target_id, rel_type), weight in desired.items():
            _ensure_stub(target_id)
            self.kuzu_mgr.add_edge(node_id, target_id, rel_type, weight=weight)

        if self.heat and origin:
            self.heat.note_synced(node_id, title, node_type, origin, frontmatter, makers)

        # Activation boost for real body edits only (not cold boot, not system rewrites)
        if not is_startup_sync and body_changed and not machine_write:
            if self.am:
                self.am.record_interaction(node_id, "file_edit", agent="watcher")
            else:
                node_data = self.kuzu_mgr.get_node(node_id)
                current = (node_data.get('activation_level') or 0.0) if node_data else 0.0
                self.kuzu_mgr.update_activation(node_id, min(current + 0.6, 1.0))

        logger.info(f"Sync {'(startup) ' if is_startup_sync else ''}complete for '{node_id}'. "
                    f"Links: {len(raw_wikilinks)}, type={node_type}, scope={scope}")

        # Enqueue for LLM enrichment if body is new/changed
        if (not is_startup_sync
                and self.llm is not None
                and len(body) > 150
                and node_type not in ('Observation',)
                and frontmatter.get('enrichment') != 'skip'):
            if frontmatter.get('enriched_hash') != body_hash:
                self._enrich_queue.put((filepath, node_id, display_name,
                                        body, list({w for wl in raw_wikilinks
                                                     for w in self._resolve_wikilink(wl, filepath)})))


def start_watcher(knowledge_dir: str = "./knowledge", once: bool = False):
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    knowledge_path = os.path.join(base_dir, knowledge_dir.strip('./'))

    if not os.path.exists(knowledge_path):
        os.makedirs(knowledge_path, exist_ok=True)

    config_path = os.path.join(base_dir, "config", "settings.yaml")
    with open(config_path) as f:
        watcher_config = yaml.safe_load(f)
    embedding_config = watcher_config.get('llm', {}).get('embeddings')

    kuzu_mgr = KuzuManager(db_path=os.path.join(base_dir, "data", "kuzu_main"))
    vector_store = VectorStore(db_path=os.path.join(base_dir, "data", "chroma_db"), embedding_config=embedding_config)

    event_handler = WikiSyncHandler(kuzu_mgr, vector_store, knowledge_path)

    # Pass 1: build basename index so wikilink resolution is complete for all files
    logger.info(f"Building basename index for {knowledge_path}...")
    event_handler._build_basename_index()

    # Pass 2: cold boot sync
    logger.info(f"Cold boot sync in {knowledge_path}...")
    count = 0
    for root, dirs, files in os.walk(knowledge_path):
        dirs[:] = [x for x in dirs if not x.startswith('.')]  # .stversions, .trash, .git: mai nodi
        for filename in files:
            if _is_indexable_md(filename):
                event_handler._sync_file(os.path.join(root, filename), is_startup_sync=True)
                count += 1
    logger.info(f"Cold boot complete. Synced {count} files.")

    if once:
        kuzu_mgr.close()
        return

    observer = Observer()
    observer.schedule(event_handler, knowledge_path, recursive=True)
    observer.start()
    logger.info(f"File Watcher started on '{knowledge_path}'")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        observer.stop()
        kuzu_mgr.close()
    observer.join()


if __name__ == "__main__":
    run_once = "--once" in sys.argv
    start_watcher(once=run_once)
