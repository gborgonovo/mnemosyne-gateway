"""Shared node persistence for both write surfaces (REST http_server, MCP mcp_app).

Single source of truth for locating, writing (upsert-with-merge), reading and
deleting knowledge markdown files, plus relation/scope parsing. Both surfaces are
thin adapters over these functions, so the two copies can no longer drift apart —
that drift between two hand-written copies is what produced the status-reset bug
(commit 88aba32).

Design:
- **Pure functions** taking `knowledge_dir` as the first argument, never captured.
  REST passes its module-global KNOWLEDGE_DIR (read fresh each call, so tests that
  mutate it keep working); MCP passes its closure knowledge_dir.
- **Framework-free**: invalid input raises ValueError; each surface translates it
  (REST → HTTP 400, MCP → JSON error). No FastAPI/HTTP concepts leak into core.
"""
import os
import re
import yaml
from datetime import date, datetime, timedelta
from typing import Optional

from core.utils import (
    node_id_from_path, normalize_node_name, _normalize_segment,
    resolve_safe_folder, strip_leading_frontmatter, atomic_write, render_markdown,
    ensure_title_heading,
)

# Syncthing conflict copies ("name.sync-conflict-...md") still end in .md but must
# never be resolved as a real node. Kept in sync with workers.file_watcher; inlined
# here to avoid a core→workers dependency.
_SYNC_CONFLICT_MARKER = ".sync-conflict-"


def _indexable(fname: str) -> bool:
    return fname.endswith(".md") and _SYNC_CONFLICT_MARKER not in fname


def _safe_filename(name: str) -> str:
    """Filename stem from a node name: keep word chars, spaces and hyphens."""
    return re.sub(r"[^\w\s-]", "", name).strip()


# ─── Notebook protection ────────────────────────────────────────────────────
# When the notebook is on, its notes change only through core.gate. The check sits
# here, under both surfaces, so an older write tool cannot walk around it.
_notebook = None


def protect(notebook) -> None:
    """Register the notebook to protect (core.notebook.Notebook), or None."""
    global _notebook
    _notebook = notebook


def in_notebook(path: Optional[str]) -> bool:
    return bool(_notebook and path and _notebook.contains(path))


def refuse_notebook(path: str) -> None:
    """For operations that never apply to the notebook from a port (delete, folders)."""
    if in_notebook(path):
        raise ValueError("Il quaderno non si modifica così: le note si tolgono solo a mano.")


def _aims_at_notebook(name: str, folder: str) -> bool:
    """Did the caller mean the notebook, or just use a name that also exists there?"""
    if not _notebook:
        return False
    root = _normalize_segment(_notebook.folder)
    first = re.split(r"__|/", (folder or name).strip().replace("\\", "/"))[0]
    return _normalize_segment(first) == root


def _find_for_upsert(knowledge_dir: str, name: str, folder: str) -> Optional[str]:
    path = find_node_file(knowledge_dir, name)
    if path and _notebook and _notebook.is_own(path) and not _aims_at_notebook(name, folder):
        return None  # a homonym: the older tools keep creating their own node
    return path


# ─── Lookup ─────────────────────────────────────────────────────────────────

def find_node_file(knowledge_dir: str, name: str) -> Optional[str]:
    """Locate a node's markdown file under knowledge_dir.

    Accepts a path-based node id ('a__b__c'), a relative subfolder path
    ('A/B/C'), or a bare basename. The '.md' extension is optional. The bare
    basename match is normalization-aware (case/space/hyphen/underscore), so a
    canonical id round-trips to the file that produced it.
    """
    if not name:
        return None
    cleaned = name.strip().replace("\\", "/")
    if cleaned.lower().endswith(".md"):
        cleaned = cleaned[:-3]
    base = os.path.abspath(knowledge_dir)

    # 1) Path-based id (contains __): match by computed node_id.
    if "__" in cleaned:
        target_id = normalize_node_name(cleaned)
        for root, dirs, files in os.walk(knowledge_dir):
            dirs[:] = [x for x in dirs if not x.startswith('.')]  # .stversions, .trash, .git: mai nodi
            for f in files:
                if not _indexable(f):
                    continue
                fp = os.path.join(root, f)
                nid, _ = node_id_from_path(fp, knowledge_dir)
                if nid == target_id:
                    return fp
        return None

    # 2) Relative subfolder path → resolve directly.
    if "/" in cleaned:
        candidate = os.path.abspath(os.path.join(base, cleaned + ".md"))
        if (candidate == base or candidate.startswith(base + os.sep)) and os.path.isfile(candidate):
            return candidate

    # 3) Bare basename: normalized comparison, consistent with node_id_from_path.
    target_norm = _normalize_segment(os.path.basename(cleaned))
    homonym = None  # a notebook note yields to an older node with the same name
    for root, dirs, files in os.walk(knowledge_dir):
        dirs[:] = [x for x in dirs if not x.startswith('.')]  # .stversions, .trash, .git: mai nodi
        for f in files:
            if not _indexable(f):
                continue
            if _normalize_segment(os.path.splitext(f)[0]) == target_norm:
                if _notebook and _notebook.is_own(root):
                    homonym = homonym or os.path.join(root, f)
                    continue
                return os.path.join(root, f)
    return homonym


def read_markdown(knowledge_dir: str, name: str) -> Optional[str]:
    """Raw file content for a node, or None if not found."""
    path = find_node_file(knowledge_dir, name)
    if path:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    return None


def resolve_write_path(knowledge_dir: str, name: str, folder: str = "") -> str:
    """Absolute path for a NEW node, optionally under an existing subfolder.

    Raises ValueError (via resolve_safe_folder) on traversal or a missing folder.
    """
    target_dir = resolve_safe_folder(knowledge_dir, folder)
    return os.path.join(target_dir, f"{_safe_filename(name)}.md")


def target_node_id(knowledge_dir: str, name: str, folder: str = "") -> str:
    """Path-based node_id a write to (name, folder) will land on: the existing
    file if one matches, else the resolved new path. Used for territory authz
    before anything is written. Raises ValueError on an invalid folder."""
    existing = _find_for_upsert(knowledge_dir, name, folder)
    path = existing or resolve_write_path(knowledge_dir, name, folder)
    nid, _ = node_id_from_path(path, knowledge_dir)
    return nid


def territory_id(knowledge_dir: str, abs_path: str) -> str:
    """Path-based id (node_id shape) for a file or folder, for authz.territory_allows."""
    rel = os.path.relpath(os.path.abspath(abs_path), os.path.abspath(knowledge_dir))
    return "__".join(_normalize_segment(p) for p in rel.replace("\\", "/").split("/")
                     if p and p != ".")


def node_scope(knowledge_dir: str, name: str) -> str:
    """Scope from an existing node's frontmatter. Falls back to 'Private' (most
    restrictive) when the file or scope can't be read, so an unknown-scope node is
    never writable by a low-privilege key."""
    path = find_node_file(knowledge_dir, name)
    if not path or not os.path.exists(path):
        return "Private"
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
        m = re.match(r"^---\n(.*?)\n---", raw, re.DOTALL)
        if m:
            fm = yaml.safe_load(m.group(1)) or {}
            return fm.get("scope", "Private")
    except Exception:
        pass
    return "Private"


# ─── Parsing ────────────────────────────────────────────────────────────────

def parse_relations(relations_str: str, source: Optional[str] = None) -> list:
    """Parse 'Target:TYPE,Other:PART_OF' into [{target, type[, source]}, ...].

    `source` (e.g. 'user') is tagged on each relation so the LLM enrichment worker
    treats them as authoritative and never overwrites them.
    """
    result = []
    for item in relations_str.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            target, rel_type = item.rsplit(":", 1)
            rel = {"target": target.strip(), "type": rel_type.strip().upper()}
        else:
            rel = {"target": item, "type": "RELATED_TO"}
        if source:
            rel["source"] = source
        result.append(rel)
    return result


def resolve_scope(scope: Optional[str], scopes: str) -> str:
    """Unify the scope vs scopes inconsistency: prefer the explicit singular
    `scope`; else the first of the legacy comma-separated `scopes`; else Private
    (never silently Public)."""
    if scope:
        return scope.strip()
    if scopes:
        first = [s.strip() for s in scopes.split(",") if s.strip()]
        if first:
            return first[0]
    return "Private"


# ─── Write / delete ───────────────────────────────────────────────────────────

def upsert(knowledge_dir: str, name: str, body: str, frontmatter_updates: dict,
           folder: str = "", defaults: Optional[dict] = None,
           existing_path: Optional[str] = None) -> tuple:
    """Find-or-create a node markdown file, merging frontmatter (upsert by name).

    On UPDATE: starts from the file's existing frontmatter and applies
    `frontmatter_updates` on top, so fields the caller didn't pass (relations
    from enrichment, a status set elsewhere, created_at/enriched_at) survive.
    On CREATE: applies `defaults` via setdefault first, then stamps `created_at`,
    then applies `frontmatter_updates` — an explicit value always wins, and a type
    default never resets an existing node's field on a later call.

    Returns (canonical_name, action) where action is 'created' or 'updated' and
    canonical_name is the path-based slug actually written (store & reuse it).
    Raises ValueError on an invalid folder for a new node.
    """
    body = strip_leading_frontmatter(body)
    existing_path = existing_path or _find_for_upsert(knowledge_dir, name, folder)
    target = existing_path or resolve_write_path(knowledge_dir, name, folder)
    if not existing_path and in_notebook(target) and not _notebook.is_own(target):
        # A new note in one of the owner's voice folders is allowed, and says who wrote it.
        defaults = {**(defaults or {}), "origine": "assistente"}
    elif in_notebook(target):
        from core.gate import TicketRequired
        if not existing_path:
            raise ValueError("Una nota nuova del quaderno nasce con 'ricorda' o 'proponi'.")
        operation = {"azione": "nota_intera", "nota": node_id_from_path(target, knowledge_dir)[0],
                     "frontmatter": dict(frontmatter_updates)}
        current = _notebook.read(target)
        if body.strip() != current.body().strip():
            # Remember which text it replaces: by the time it is confirmed the note
            # may have grown, and those lines must not disappear.
            operation.update(corpo=body, base=current.body_hash())
        raise TicketRequired(operation)
    action = "updated" if existing_path else "created"

    frontmatter: dict = {}
    if existing_path:
        with open(existing_path, "r", encoding="utf-8") as f:
            m = re.match(r"^---\n(.*?)\n---\n", f.read(), re.DOTALL)
        frontmatter = (yaml.safe_load(m.group(1)) if m else None) or {}
    else:
        for k, v in (defaults or {}).items():
            frontmatter.setdefault(k, v)
        frontmatter.setdefault("created_at", datetime.now().strftime("%Y-%m-%d"))

    frontmatter.update(frontmatter_updates)

    atomic_write(target, render_markdown(frontmatter, body))
    canonical, _ = node_id_from_path(target, knowledge_dir)
    return canonical, action


def _parse_date(value) -> Optional[date]:
    """A frontmatter date field as a `date`, or None if absent/unparseable.

    YAML's safe_load already coerces an unquoted 'YYYY-MM-DD' into a date/
    datetime object; a quoted value stays a str. Accept both.
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def get_upcoming_deadlines(knowledge_dir: str, lead_days_by_type: Optional[dict] = None,
                           default_lead_days: int = 7, today: Optional[date] = None) -> list:
    """Nodes whose `deadline` reminder window is open, or overdue.

    A node enters the window once today >= remind_from: the frontmatter's own
    `remind_from` if set, else `deadline` minus a per-type lead time
    (`lead_days_by_type[node_type]`, falling back to `default_lead_days`). Once
    in the window, a node stays visible past its own deadline (`days_remaining`
    goes negative) until `status` becomes done/archived — a reminder must not
    silently vanish just because the date passed unattended.

    Independent of the thermal/activation model by design: a deadline is
    urgency, not interest, so it must surface whether or not the node was
    touched. Scans markdown frontmatter directly (deadline/remind_from are not
    indexed in KuzuDB or ChromaDB); fine at this knowledge-base scale.

    Returns dicts sorted by deadline ascending (most overdue/soonest first):
    {name, display_name, type, status, scope, deadline, days_remaining, preview}.
    """
    today = today or datetime.now().date()
    lead_days_by_type = lead_days_by_type or {}
    results = []
    for root, dirs, files in os.walk(knowledge_dir):
        dirs[:] = [x for x in dirs if not x.startswith('.')]  # .stversions, .trash, .git: mai nodi
        for f in files:
            if not _indexable(f):
                continue
            path = os.path.join(root, f)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    raw = fh.read()
            except OSError:
                continue
            m = re.match(r"^---\n(.*?)\n---\n(.*)", raw, re.DOTALL)
            if not m:
                continue
            try:
                fm = yaml.safe_load(m.group(1)) or {}
            except yaml.YAMLError:
                continue
            deadline = _parse_date(fm.get("deadline"))
            if deadline is None or fm.get("status") in ("done", "archived"):
                continue
            remind_from = _parse_date(fm.get("remind_from"))
            if remind_from is None:
                node_type = fm.get("type", "Node")
                lead = lead_days_by_type.get(node_type, default_lead_days)
                remind_from = deadline - timedelta(days=lead)
            if today < remind_from:
                continue
            node_id, display_name = node_id_from_path(path, knowledge_dir)
            body = m.group(2).strip()
            preview = " ".join(body.split())[:220] if body else None
            results.append({
                "name": node_id,
                "display_name": display_name,
                "type": fm.get("type", "Node"),
                "status": fm.get("status"),
                "scope": fm.get("scope", "Private"),
                "deadline": deadline.isoformat(),
                "days_remaining": (deadline - today).days,
                "preview": preview,
            })
    results.sort(key=lambda r: r["deadline"])
    return results


def delete_node_file(knowledge_dir: str, name: str) -> bool:
    """Remove a node's markdown file. Returns True if a file was deleted."""
    path = find_node_file(knowledge_dir, name)
    if path and os.path.exists(path):
        refuse_notebook(path)
        os.remove(path)
        return True
    return False


def update_node(knowledge_dir: str, name: str, content: Optional[str] = None,
                frontmatter_updates: Optional[dict] = None, keep_title: bool = False) -> tuple:
    """Merge frontmatter (and optionally replace the body) of an EXISTING node.

    Reuses the existing body when `content` is None/empty; merges
    `frontmatter_updates` onto the current frontmatter (via upsert). Raises
    FileNotFoundError if the node doesn't exist. Returns (canonical, 'updated').

    With `keep_title`, a replaced body gets the node's '# title' heading back
    (existing H1, else frontmatter `title`); observations have no heading.
    """
    path = find_node_file(knowledge_dir, name)
    if not path or not os.path.exists(path):
        raise FileNotFoundError(name)
    with open(path, "r", encoding="utf-8") as f:
        raw = f.read()
    m = re.match(r"^---\n(.*?)\n---\n(.*)", raw, re.DOTALL)
    existing_body = m.group(2) if m else raw
    body = content if content else existing_body
    if content and keep_title:
        fm = (yaml.safe_load(m.group(1)) if m else None) or {}
        h1 = re.match(r"\s*# (.+)", existing_body)
        title = h1.group(1).strip() if h1 else fm.get("title")
        if title and fm.get("type") != "Observation":
            body = ensure_title_heading(content, title)
    return upsert(knowledge_dir, name, body, frontmatter_updates or {}, existing_path=path)


# ─── Project folders ──────────────────────────────────────────────────────────

def normalize_folder_name(name: str) -> str:
    return re.sub(r"[\s_\-]+", "", name).lower()


def folder_tree(knowledge_dir: str, base_dir: Optional[str] = None, prefix: str = "") -> str:
    """Indented tree of project folders under base_dir (default: knowledge root),
    annotating each with scope/description from its _defaults.yaml."""
    base_dir = base_dir or knowledge_dir
    try:
        entries = sorted(os.listdir(base_dir))
    except (PermissionError, FileNotFoundError):
        return ""
    dirs = [e for e in entries if os.path.isdir(os.path.join(base_dir, e))
            and not e.startswith("_") and not e.startswith(".")]
    lines = []
    for d in dirs:
        dir_path = os.path.join(base_dir, d)
        meta = ""
        defaults_path = os.path.join(dir_path, "_defaults.yaml")
        if os.path.exists(defaults_path):
            try:
                with open(defaults_path) as f:
                    defaults = yaml.safe_load(f) or {}
                parts = []
                if "scope" in defaults:
                    parts.append(f"scope={defaults['scope']}")
                if "description" in defaults:
                    parts.append(f"'{defaults['description']}'")
                if parts:
                    meta = f" [{', '.join(parts)}]"
            except Exception:
                pass
        lines.append(f"{prefix}{d}/{meta}")
        subtree = folder_tree(knowledge_dir, dir_path, prefix + "  ")
        if subtree:
            lines.append(subtree)
    return "\n".join(lines)


def project_folder_path(knowledge_dir: str, name: str, parent: str = "") -> str:
    """Absolute path a new project folder (name, under parent) would occupy.
    Raises ValueError on a bad/absent parent. Used for territory authz before
    creating anything."""
    base_path = resolve_safe_folder(knowledge_dir, parent)
    safe_name = re.sub(r"[^\w\s-]", "", name).strip().replace(" ", "_")
    return os.path.join(base_path, safe_name)


def project_defaults(knowledge_dir: str, folder: str) -> dict:
    """Current _defaults.yaml of an existing project folder (or {}). Raises
    ValueError on a bad/absent folder. Read before authz on update."""
    folder_path = resolve_safe_folder(knowledge_dir, folder)
    defaults_path = os.path.join(folder_path, "_defaults.yaml")
    if os.path.exists(defaults_path):
        with open(defaults_path) as f:
            return yaml.safe_load(f) or {}
    return {}


def create_project(knowledge_dir: str, name: str, description: str = "",
                   scope: str = "Private", parent: str = "") -> dict:
    """Create a project folder with _defaults.yaml (+ an index .md if description).

    Raises ValueError on a bad parent or if a folder with the same name already
    exists at that level. Returns {result_path, warnings} (warnings = similar
    folder names, for the caller to surface).
    """
    base_path = resolve_safe_folder(knowledge_dir, parent)
    safe_name = re.sub(r"[^\w\s-]", "", name).strip().replace(" ", "_")
    refuse_notebook(os.path.join(base_path, safe_name))

    existing_dirs = [d for d in os.listdir(base_path)
                     if os.path.isdir(os.path.join(base_path, d)) and not d.startswith("_")]
    for existing in existing_dirs:
        if existing.lower() == safe_name.lower():
            raise ValueError(f"Folder '{existing}' already exists at this level.")
    warnings = [e for e in existing_dirs
                if normalize_folder_name(e) == normalize_folder_name(safe_name)]

    folder_path = os.path.join(base_path, safe_name)
    os.makedirs(folder_path, exist_ok=True)

    defaults = {"project": name, "scope": scope}
    if description:
        defaults["description"] = description
    atomic_write(os.path.join(folder_path, "_defaults.yaml"),
                 yaml.dump(defaults, allow_unicode=True, default_flow_style=False))

    if description:
        index_fm = {"type": "Node", "scope": scope,
                    "created_at": datetime.now().strftime("%Y-%m-%d")}
        atomic_write(os.path.join(folder_path, f"{safe_name}.md"),
                     render_markdown(index_fm, f"# {name}\n\n{description}"))

    result_path = os.path.join(parent, safe_name) if parent else safe_name
    return {"result_path": result_path, "warnings": warnings}


def update_project(knowledge_dir: str, folder: str, description: str = "",
                   scope: str = "") -> dict:
    """Update a project folder's _defaults.yaml in place (description and/or scope).
    Raises ValueError on a bad/absent folder. Returns the updated defaults."""
    folder_path = resolve_safe_folder(knowledge_dir, folder)
    refuse_notebook(folder_path)
    defaults_path = os.path.join(folder_path, "_defaults.yaml")
    defaults = {}
    if os.path.exists(defaults_path):
        with open(defaults_path) as f:
            defaults = yaml.safe_load(f) or {}
    if description:
        defaults["description"] = description
    if scope:
        defaults["scope"] = scope
    atomic_write(defaults_path, yaml.dump(defaults, allow_unicode=True, default_flow_style=False))
    return defaults
