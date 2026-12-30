import logging

logger = logging.getLogger(__name__)


def thermal_rerank(candidates: list, kuzu_mgr, alpha: float = 0.0) -> list:
    """Re-rank semantic search candidates using the thermal activation model.

    score = (1 - cosine_distance) * (1 + alpha * activation_level)

    With alpha=0 the ranking is identical to raw Chroma order (kill-switch).
    Each returned dict gets a 'score' key added.
    """
    if not candidates:
        return []
    scored = []
    for r in candidates:
        semantic_sim = max(0.0, 1.0 - r["distance"])
        if alpha > 0:
            # Use path-based node_id for KuzuDB lookup (falls back to display name)
            lookup_key = r.get("node_id", r["name"])
            node = kuzu_mgr.get_node(lookup_key)
            activation = node.get("activation_level", 0.0) if node else 0.0
        else:
            activation = 0.0
        score = semantic_sim * (1.0 + alpha * activation)
        scored.append({**r, "score": round(score, 4)})
    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored

class AttentionModel:
    """
    Activation physics for Mnemosyne.
    Handles usage-based decay (per type, retroactive), interaction boosts
    (file edit > MCP query > proximity), and dormant node resurfacing.
    """

    # core.heat.Heat when the new heat is on: it then decides what warms and what cools.
    heat = None

    def __init__(self, kuzu_manager, config: dict, event_bus=None):
        self.kuzu_mgr = kuzu_manager
        self.eb = event_bus

        # settings.yaml extends these defaults instead of replacing them: a type missing
        # from the config (Reference was, in production) keeps its designed rate instead
        # of silently falling back to the Node default.
        self.decay_rates = {
            "Node":        0.0025,
            "Goal":        0.00026,
            "Task":        0.00045,
            "Observation": 0.004,
            "Journal":     0.0007,
            # Reference nodes are long-lived but NOT immortal: a slow decay
            # (~41-day half-life) lets evergreen knowledge cool down if unused
            # instead of permanently saturating the "hot" set and the briefing.
            # Citing/searching a Reference reheats it; a forgotten one drifts into
            # the dormant pool and can be resurfaced as a "forgotten hub".
            "Reference":   0.0007,
            # Episodio (Clio): long-term memory of facts. Must stay findable without
            # competing with current work for the briefing.
            "Episodio":    0.0007,
            **(config.get("decay_rates") or {}),
        }
        self.boost_weights = config.get("boost_weights", {
            "mcp_query": 0.2,
            "proximity": 0.05,
        })
        self.dampening = config.get("propagation_dampening", {"forward": 1.0, "backward": 0.5})
        self.peak_threshold = config.get("peak_threshold", 0.7)
        # Recency floor applied on file create/edit (see settings.yaml).
        self.recency_activation = config.get("recency_activation", 0.75)

        dormant_cfg = config.get("dormant", {})
        self.dormant_resurface_boost = dormant_cfg.get("resurface_boost", 0.05)
        self.dormant_ceiling = dormant_cfg.get("ceiling", 0.25)
        self.dormant_days_node = dormant_cfg.get("days_node", 27)
        self.dormant_days_goal_task = dormant_cfg.get("days_goal_task", 30)
        self.dormant_days_journal = dormant_cfg.get("days_journal", 45)
        self.dormant_min_interactions = dormant_cfg.get("min_interactions", 5)

    # ─── Decay ────────────────────────────────────────────────────────────────

    def apply_decay(self):
        """
        Apply type-specific decay proportional to real elapsed time.
        Retroactively correct for any downtime using last_decay_applied timestamp.
        """
        if self.heat:
            return self.heat.decay()
        logger.info("Applying per-node temporal decay...")
        self.kuzu_mgr.apply_decay_per_node(self.decay_rates)

    # ─── Interaction recording ─────────────────────────────────────────────────

    def record_interaction(self, node_name: str, interaction_type: str = "mcp_query", agent: str = ""):
        """
        Record a direct interaction with a node and propagate proximity boost to neighbors.
        interaction_type: 'file_edit' | 'mcp_query' | 'proximity'
        agent: calling client's label, telemetry only (see KuzuManager.usage_stats).
        """
        if self.heat:
            if interaction_type == "file_edit" and self.heat.warms(node_name):
                self.heat.warm(node_name, "scrittura", agent=agent)
            return
        update_ts = interaction_type != "proximity"

        if interaction_type == "file_edit":
            # Recency: a freshly created/edited file becomes warm (floor), but is
            # never lowered if already hotter and never inflated to 1.0. The boost
            # itself is 0 — the recency floor does the lifting.
            boost = 0.0
            self.kuzu_mgr.update_interaction(node_name, 0.0, update_timestamp=update_ts,
                                             floor=self.recency_activation, agent=agent)
        else:
            boost = self.boost_weights.get(interaction_type, self.boost_weights["mcp_query"])
            self.kuzu_mgr.update_interaction(node_name, boost, update_timestamp=update_ts,
                                             agent=agent, is_query=(interaction_type == "mcp_query"))
        logger.debug(f"Interaction '{interaction_type}' on '{node_name}' (boost={boost:.2f})")

        node = self.kuzu_mgr.get_node(node_name)
        if node and node.get("activation_level", 0) >= self.peak_threshold and self.eb:
            self.eb.publish("NODE_ENERGIZED", {"name": node_name, "level": node["activation_level"]})

        if interaction_type != "proximity":
            self._propagate_proximity(node_name)

    def record_search(self, node_name: str, query: str, agent: str = ""):
        """A note returned by a search. With the new heat this is only counted, unless the
        query is the note's own name: then someone asked for that note."""
        if not self.heat:
            return self.record_interaction(node_name, interaction_type="mcp_query", agent=agent)
        self.kuzu_mgr.count_query(node_name, agent)
        if self.heat.is_named(node_name, query):
            self.heat.warm(node_name, "apertura", agent=agent, words=query)

    def _propagate_proximity(self, source_node_name: str):
        """Apply a small proximity boost to direct neighbors of an interacted node."""
        neighbors = self.kuzu_mgr.get_neighbors(source_node_name)
        base_boost = self.boost_weights.get("proximity", 0.05)
        for neighbor in neighbors:
            n_name = neighbor["node_name"]
            weight = neighbor["weight"] if neighbor["weight"] else 0.5
            adjusted = base_boost * weight
            if adjusted > 0.005:
                self.kuzu_mgr.update_interaction(n_name, adjusted, update_timestamp=False)
                logger.debug(f"Proximity boost {adjusted:.3f} → '{n_name}'")

    def stimulate(self, node_names: list, boost_amount: float = None,
                  interaction_type: str = "mcp_query"):
        """
        Convenience wrapper to record interactions on a list of nodes.
        boost_amount is ignored — weights come from config.
        """
        for name in node_names:
            self.record_interaction(name, interaction_type=interaction_type)

    # ─── Dormant resurfacing ───────────────────────────────────────────────────

    def resurface_dormant(self, scopes: list = None):
        """
        Apply a small boost to dormant nodes so they surface in the briefing.
        Capped at dormant_ceiling to avoid competing with genuinely active nodes.
        """
        if self.heat:
            return  # nothing warms at random: a thread that cools is a signal, not a push
        dormant_nodes = self.kuzu_mgr.get_dormant_nodes(
            scopes=scopes,
            min_interactions=self.dormant_min_interactions,
            days_node=self.dormant_days_node,
            days_goal_task=self.dormant_days_goal_task,
            days_journal=self.dormant_days_journal,
        )
        resurfaced = []
        for node in dormant_nodes:
            current = node["activation"]
            if current < self.dormant_ceiling:
                boost = min(self.dormant_resurface_boost, self.dormant_ceiling - current)
                self.kuzu_mgr.update_interaction(node["name"], boost, update_timestamp=False)
                resurfaced.append(node["name"])
                logger.debug(f"Resurfaced dormant node '{node['name']}' (+{boost:.3f})")

        # Stamp what was actually pushed back up, so its efficacy is measurable
        # later. Only the nodes that got a boost: the ones already at the ceiling
        # were not resurfaced this round and would inflate the denominator.
        self.kuzu_mgr.mark_resurfaced(resurfaced)

        if dormant_nodes:
            logger.info(f"Resurfaced {len(resurfaced)} dormant nodes.")
