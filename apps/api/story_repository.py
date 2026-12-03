"""Phase-two narrative persistence and atomic turn commits."""

import copy
import hashlib
import json
import math
import struct

try:
    from .catalog import EXP_THRESHOLDS, NARRATION, POWER_BY_RANK
    from .content_registry import (TERMINAL_QUEST_STATES, load_revision_documents,
                                   load_revision_manifest)
    from .database import DomainError, dumps, loads, new_id, normalize_narration, utc_now
    from .location_graph import canonical_location_map
    from .narrative_contract import (REPUTATION_KEYS, ContractError, adjudicate, with_readable_item_sources,
                                     bond_level, receipt_hash, reputation_level)
except ImportError:
    from catalog import EXP_THRESHOLDS, NARRATION, POWER_BY_RANK
    from content_registry import (TERMINAL_QUEST_STATES, load_revision_documents,
                                  load_revision_manifest)
    from database import DomainError, dumps, loads, new_id, normalize_narration, utc_now
    from location_graph import canonical_location_map
    from narrative_contract import (REPUTATION_KEYS, ContractError, adjudicate, with_readable_item_sources,
                                     bond_level, receipt_hash, reputation_level)


SAFE_PUBLIC_STARTS = ("san_velia", "vargard", "grand_academy", "noxvia",
                      "thousand_furnace", "selavia_port", "sahravia")


def initial_story_state(character, save, content_revision, quest_specs):
    source = character["data"]
    identity = copy.deepcopy(source["identity"])
    talent = identity.get("talent", "")
    current_location_id = source["current_location_id"]
    locations = canonical_location_map()
    location = locations[current_location_id]
    reputations = {key: {"key": key, "value": 0, "level": "中立"}
                   for key in REPUTATION_KEYS}
    regional = {quest["id"]: {"id": quest["id"], "name": quest["name"],
                                        "description": quest["description"],
                                        "status": "untriggered", "progress": "",
                                        "objectives": [], "regional": True}
                for quest in quest_specs}
    prerequisite = start_prerequisite(identity, current_location_id)
    return {
        "schema_version": "story-state/1", "state_version": 0,
        "content_revision_id": content_revision, "current_turn_id": None,
        "narration": copy.deepcopy(normalize_narration(save["narration"])),
        "time": {"label": "上午", "elapsed_minutes": 0},
        "location": {"id": current_location_id, "name": location["name"],
                     "safeguards": location["safeguards"],
                     "legacy_start_protection": False,
                     "prerequisite": prerequisite},
        "character": {
            "id": character["id"], "candidate_id": character["candidate_id"], "identity": identity,
            "attributes": copy.deepcopy(source["attributes"]),
            "resources": copy.deepcopy(source["resources"]),
            "rank": source["rank"], "exp": source["exp"],
            "exp_to_next": EXP_THRESHOLDS[source["rank"]],
            "breakthrough_eligible": False,
            "base_power": POWER_BY_RANK[source["rank"]],
            "equipment_power": 0, "effective_power": POWER_BY_RANK[source["rank"]],
            "power_modifiers": [], "conditions": {}, "profession": None, "growth_path": None,
            "talents": ([{"id": "talent.legacy", "name": "初始天赋",
                           "description": talent, "source": "第一阶段正式角色"}] if talent else []),
            "skills": [], "alive": True, "status": "normal",
        },
        "inventory": {}, "currency_copper": source.get("initial_currency_copper", 0),
        "quests": {}, "npcs": {},
        "regional_quests": regional, "bonds": {}, "reputations": reputations,
        "locations": {}, "location_statuses": {}, "world_flags": {},
    }


def start_prerequisite(identity, location_id):
    race = identity.get("race_id")
    requirements = []
    if location_id == "abyssal_tides" and race != "sea_folk":
        requirements = ["underwater_breathing", "pressure_protection"]
    elif location_id == "dragonvale" and race not in {"dragonkin", "dwarf"}:
        requirements = ["heat_protection", "environment_protection"]
    elif location_id == "elf_forest" and race != "elf":
        requirements = ["elf_forest_entry_permission"]
    return {"status": "required" if requirements else "satisfied",
            "requirements": requirements, "resolution": None,
            "options": ([{"kind": "relocate", "location_ids": list(SAFE_PUBLIC_STARTS)},
                         {"kind": "accept_legacy_protection", "grants": requirements}]
                        if requirements else [])}


def number_active_memories(memories):
    """Assign contiguous display numbers without changing stable memory IDs."""
    active = [copy.deepcopy(memory) for memory in memories
              if memory.get("status") == "active"]
    active.sort(key=lambda memory: (memory.get("updated_at", ""), memory.get("id", "")))
    for number, memory in enumerate(active, 1):
        memory["memory_number"] = number
    return active


# Memory recall: score = importance + a bonus per matching reason; open threads count for less.
RECALL_REASON_BONUS = 40
RECALL_UNRESOLVED_BONUS = 20

# Vector recall (docs: 长期记忆向量召回方案). When the embedding service is ready, "semantic
# match" replaces the keyword rule: the 10 most similar memories that reach 80% of this turn's best
# similarity (and at least 0.2) gain 20 to 60 points, scaled by similarity within that range.
SEMANTIC_TOP_K = 10
SEMANTIC_RELATIVE_FLOOR = 0.8
SEMANTIC_ABSOLUTE_FLOOR = 0.2
SEMANTIC_MIN_BONUS = 20
SEMANTIC_MAX_BONUS = 60
EMBEDDING_TEXT_LIMIT = 2000
EMBEDDING_FAILURE_WARNING_COUNT = 3


def semantic_bonuses(similarities):
    """{memory_id: bonus} for the memories that count as a semantic match this turn."""
    if not similarities:
        return {}
    ranked = sorted(similarities.items(), key=lambda item: item[1], reverse=True)
    best = ranked[0][1]
    threshold = max(SEMANTIC_ABSOLUTE_FLOOR, SEMANTIC_RELATIVE_FLOOR * best)
    # A small tolerance, so a memory exactly at the threshold is not lost to float rounding.
    chosen = [(memory_id, value) for memory_id, value in ranked[:SEMANTIC_TOP_K] if value >= threshold - 1e-9]
    span = best - threshold
    spread = SEMANTIC_MAX_BONUS - SEMANTIC_MIN_BONUS
    return {memory_id: (SEMANTIC_MAX_BONUS if span <= 1e-9 else
                        max(SEMANTIC_MIN_BONUS, round(SEMANTIC_MIN_BONUS + spread * (value - threshold) / span)))
            for memory_id, value in chosen}


def memory_embedding_text(memory):
    """What a memory's vector stands for: its summary, facts and index words (aliases included)."""
    parts = [memory.get("summary", ""), "；".join(memory.get("facts", [])),
             "、".join(memory.get("keywords", []))]
    return "\n".join(part for part in parts if part)[:EMBEDDING_TEXT_LIMIT]


def embedding_model_key(config):
    """Vectors from different endpoints or models are never compared."""
    raw = f"{str(config.get('base_url') or '').strip()}|{str(config.get('model') or '').strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _unit(vector):
    norm = math.sqrt(sum(value * value for value in vector))
    return [value / norm for value in vector] if norm else list(vector)


# Automatic story arcs: merge the earliest three once four are current; warn after three failures.
# Same limit as the 其他补充 step in character creation.
CHARACTER_ADDITIONAL_LIMIT = 8000
AUTO_MERGE_THRESHOLD = 4
AUTO_MERGE_COUNT = 3
ARC_FAILURE_WARNING_COUNT = 3

# The player-started job that asks the model which long-term memories to remove. It changes the
# memories a story job reads, so the two never run at the same time.
MEMORY_CURATION_JOB = "memory_curation"
INVENTORY_CURATION_JOB = "inventory_curation"
# Player-started cleanups: one at a time, and story actions wait for them.
CURATION_JOBS = (MEMORY_CURATION_JOB, INVENTORY_CURATION_JOB)
# Items a cleanup never discards, whatever the model says: rewards from the regional quests.
PROTECTED_ITEM_PREFIX = "regional.reward."
# Bookkeeping for discarded items; never part of what the GM reads. discarded_item_ids is an
# earlier form (ids only) some test saves still carry.
DISCARD_STATE_KEYS = ("discarded_items", "restored_item_ids", "discarded_item_ids")
DISCARD_ENTRY_FIELDS = ("discarded_at", "discarded_by", "discard_reason")

# Ignoring a quest from the quest tab: only an unanswered offer can be ignored, and it counts as declined.
DISMISSED_STATUS = {"offered": "declined"}
STATE_JOB_TYPES = ("opening", "turn", "intervene", "reshape")


# Columns named so later additions (failure_details_json) default to NULL.
INSERT_NARRATIVE_JOB = (
    "INSERT INTO narrative_jobs(id,save_id,request_id,request_fingerprint,job_type,"
    "source_state_version,target_turn_id,status,input_json,context_manifest_json,result_json,"
    "error_code,error_message,retryable,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")


class StoryRepository:
    def __init__(self, database, content_registry):
        self.database = database
        self.content_registry = content_registry
        self.canonical_locations = canonical_location_map()

    def initialize(self, save_id, connection=None):
        own = connection is None
        connection = connection or self.database.connect()
        try:
            if own:
                connection.execute("BEGIN IMMEDIATE")
            save = self.database.get_save(save_id, connection)
            if save["phase"] != "ready":
                raise DomainError("SAVE_NOT_READY", "存档尚未完成角色确认", 409)
            row = connection.execute("SELECT * FROM story_states WHERE save_id=?", (save_id,)).fetchone()
            if not row:
                character_row = connection.execute("SELECT * FROM characters WHERE save_id=?", (save_id,)).fetchone()
                character = self.database._character_dict(character_row)
                state = initial_story_state(character, save, self.content_registry.revision_id,
                                            self.content_registry.quests)
                now = utc_now()
                connection.execute("INSERT INTO story_states VALUES(?,?,?,?,?,?,?)",
                                   (save_id, 0, None, self.content_registry.revision_id,
                                    dumps(state), now, now))
                for item in self.canonical_locations.values():
                    connection.execute(
                        "INSERT OR IGNORE INTO location_nodes VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (save_id, item["id"], item["name"], item["type"], item["scope"],
                         item["parent_id"], item["region_id"], item["jurisdiction_id"],
                         item["description"], 1, None))
                row = connection.execute("SELECT * FROM story_states WHERE save_id=?", (save_id,)).fetchone()
            if own:
                connection.commit()
            return self._state_row(row)
        except Exception:
            if own:
                connection.rollback()
            raise
        finally:
            if own:
                connection.close()

    @staticmethod
    def _state_row(row):
        state = loads(row["state_json"], {})
        state.setdefault("npcs", {})
        state.setdefault("location_statuses", {})
        state.get("character", {}).setdefault("conditions", {})
        state["narration"] = (normalize_narration(state.get("narration", {})) or
                              copy.deepcopy(NARRATION["defaults"]))
        state["state_version"] = row["state_version"]
        state["current_turn_id"] = row["current_turn_id"]
        state["content_revision_id"] = row["content_revision_id"]
        return state

    @staticmethod
    def _job_row(row):
        return {"id": row["id"], "save_id": row["save_id"], "request_id": row["request_id"],
                "type": row["job_type"], "source_state_version": row["source_state_version"],
                "target_turn_id": row["target_turn_id"], "status": row["status"],
                "error": ({"code": row["error_code"], "message": row["error_message"],
                           "retryable": bool(row["retryable"])} if row["error_code"] else None),
                "has_failure_details": bool(row["failure_details_json"]),
                "result": loads(row["result_json"]),
                "context_manifest": loads(row["context_manifest_json"]),
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def get_state(self, save_id):
        self.initialize(save_id)
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM story_states WHERE save_id=?", (save_id,)).fetchone()
        return self._state_row(row)

    def _revision_quests(self, documents, manifest):
        return self.content_registry.revision_quests(documents, manifest)

    def _validate_write(self, body, allowed):
        unknown = set(body) - set(allowed)
        if unknown:
            raise DomainError("INVALID_INPUT", "存在未知叙事请求字段", 400,
                              fields={key: "未知字段" for key in unknown})
        self.database._validate_request_id(body)
        if type(body.get("expected_state_version")) is not int or body["expected_state_version"] < 0:
            raise DomainError("INVALID_INPUT", "expected_state_version无效", 400,
                              fields={"expected_state_version": "必须是非负整数"})

    def create_job(self, save_id, job_type, body, target_turn_id=None):
        allowed = {"request_id", "expected_state_version"}
        if job_type == "opening":
            allowed.add("guidance")
        elif job_type == "turn":
            allowed.update({"action", "option_id"})
        elif job_type == "intervene":
            allowed.add("guidance")
        elif job_type == "reshape":
            allowed.add("guidance")
        self._validate_write(body, allowed)
        text_key = "action" if job_type == "turn" else "guidance"
        text = body.get(text_key, "")
        if not isinstance(text, str) or len(text) > 12000 or (job_type != "opening" and not text.strip()):
            raise DomainError("INVALID_INPUT", f"{text_key}格式无效", 400,
                              fields={text_key: "必须是长度合规的文本"})
        if job_type == "turn" and body.get("option_id") is not None and (
                not isinstance(body["option_id"], str) or len(body["option_id"]) > 300):
            raise DomainError("INVALID_INPUT", "option_id格式无效", 400)
        fingerprint = dumps({key: body.get(key) for key in sorted(allowed) if key != "request_id"})
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            state = self.initialize(save_id, connection)
            previous = connection.execute(
                "SELECT * FROM narrative_jobs WHERE save_id=? AND request_id=?",
                (save_id, body["request_id"])).fetchone()
            if previous:
                if previous["request_fingerprint"] != fingerprint:
                    raise DomainError("IDEMPOTENCY_CONFLICT", "request_id已用于不同叙事请求", 409)
                if previous["status"] == "interrupted":
                    connection.execute(
                        "UPDATE narrative_jobs SET status='queued',error_code=NULL,error_message=NULL,"
                        "retryable=0,updated_at=? WHERE id=?", (utc_now(), previous["id"]))
                    previous = connection.execute(
                        "SELECT * FROM narrative_jobs WHERE id=?", (previous["id"],)).fetchone()
                    connection.commit()
                    return self._job_row(previous), True
                connection.commit()
                return self._job_row(previous), False
            if state["state_version"] != body["expected_state_version"]:
                raise DomainError("STATE_VERSION_CONFLICT", "权威状态版本冲突", 409,
                                  fields={"state_version": state["state_version"]})
            if job_type == "opening" and state["current_turn_id"]:
                raise DomainError("OPENING_ALREADY_EXISTS", "开场已经生成", 409)
            if (job_type == "opening" and
                    state["location"].get("prerequisite", {}).get("status") == "required"):
                raise DomainError("START_LOCATION_PREREQUISITE_REQUIRED",
                                  "起始地点需要先处理生存防护或通行许可", 409,
                                  fields={"prerequisite": state["location"]["prerequisite"]})
            if job_type in {"turn", "intervene"} and not state["current_turn_id"]:
                raise DomainError("OPENING_REQUIRED", "必须先生成开场", 409)
            if job_type in {"turn", "intervene"} and state["character"].get("alive") is False:
                raise DomainError("CHARACTER_DEAD", "角色已死亡，只能重塑最近一段剧情", 409)
            if job_type == "reshape":
                if not state["current_turn_id"] or target_turn_id != state["current_turn_id"]:
                    raise DomainError("RESHAPE_LATEST_ONLY", "只能重塑最新剧情节点", 409)
            active = connection.execute(
                "SELECT id FROM narrative_jobs WHERE save_id=? AND status IN ('queued','running','cancel_requested') "
                "AND job_type IN ('opening','turn','intervene','reshape')",
                (save_id,)).fetchone()
            if active:
                raise DomainError("NARRATIVE_JOB_ACTIVE", "该存档已有活动叙事任务", 409,
                                  fields={"job_id": active["id"]}, retryable=True)
            curating = self._active_job(connection, save_id, CURATION_JOBS)
            if curating:
                raise self._curation_active(curating)
            now, job_id = utc_now(), new_id()
            request_input = dict(body)
            request_input["action_type"] = job_type
            connection.execute(
                INSERT_NARRATIVE_JOB,
                (job_id, save_id, body["request_id"], fingerprint, job_type,
                 state["state_version"], target_turn_id, "queued", dumps(request_input),
                 None, None, None, None, 0, now, now))
            row = connection.execute("SELECT * FROM narrative_jobs WHERE id=?", (job_id,)).fetchone()
            connection.commit()
        return self._job_row(row), True

    def resolve_start_prerequisite(self, save_id, body):
        self._validate_write(body, {"request_id", "expected_state_version", "resolution", "location_id"})
        resolution = body.get("resolution")
        if resolution not in {"relocate", "accept_legacy_protection"}:
            raise DomainError("INVALID_INPUT", "起点处理方式无效", 400)
        fingerprint = dumps({"resolution": resolution, "location_id": body.get("location_id"),
                             "expected_state_version": body["expected_state_version"]})
        scope = "start-prerequisite:" + save_id
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT response_json FROM mutation_requests WHERE scope=? AND request_id=?",
                (scope, body["request_id"])).fetchone()
            if previous:
                stored = loads(previous["response_json"])
                if stored["fingerprint"] != fingerprint:
                    raise DomainError("IDEMPOTENCY_CONFLICT", "request_id已用于不同起点处理", 409)
                connection.commit(); return stored["result"]
            state = self.initialize(save_id, connection)
            if state["state_version"] != body["expected_state_version"]:
                raise DomainError("STATE_VERSION_CONFLICT", "权威状态版本冲突", 409)
            prerequisite = state["location"].get("prerequisite", {})
            if prerequisite.get("status") != "required":
                raise DomainError("START_PREREQUISITE_ALREADY_RESOLVED", "起点前置条件已处理", 409)
            old_location = state["location"]["id"]
            if resolution == "relocate":
                location_id = body.get("location_id")
                if location_id not in SAFE_PUBLIC_STARTS:
                    raise DomainError("INVALID_INPUT", "必须选择合法公开起点", 400,
                                      fields={"location_id": "不在可选公开地点中"})
                location = self.canonical_locations[location_id]
                state["location"] = {"id": location_id, "name": location["name"],
                                     "safeguards": location["safeguards"],
                                     "legacy_start_protection": False,
                                     "prerequisite": {"status": "satisfied", "requirements": [],
                                                      "resolution": "relocate", "options": []}}
            else:
                grants = prerequisite["requirements"]
                state["world_flags"]["legacy_start_prerequisites"] = {
                    "location_id": old_location, "grants": grants,
                    "source": "explicit_pre_opening_resolution"}
                prerequisite.update({"status": "satisfied",
                                     "resolution": "accept_legacy_protection", "options": []})
                state["location"]["legacy_start_protection"] = True
            state["state_version"] += 1
            now = utc_now()
            connection.execute(
                "UPDATE story_states SET state_version=?,state_json=?,updated_at=? WHERE save_id=?",
                (state["state_version"], dumps(state), now, save_id))
            result = {"save_id": save_id, "state_version": state["state_version"],
                      "location": state["location"], "resolved": True}
            connection.execute("INSERT INTO mutation_requests VALUES(?,?,?,?)",
                               (scope, body["request_id"], dumps({"fingerprint": fingerprint,
                                                                  "result": result}), now))
            connection.commit()
        return result

    def update_character_additional(self, save_id, body):
        """Player edit of the 其他补充 character setting; the next model call reads it from state."""
        self._validate_write(body, {"request_id", "expected_state_version", "additional"})
        additional = body.get("additional")
        if not isinstance(additional, str) or len(additional) > CHARACTER_ADDITIONAL_LIMIT:
            raise DomainError("INVALID_INPUT", "其他补充格式无效", 400,
                              fields={"additional": f"必须是长度不超过{CHARACTER_ADDITIONAL_LIMIT}的文本"})
        additional = additional.strip()
        fingerprint = dumps({"additional": additional,
                             "expected_state_version": body["expected_state_version"]})
        scope = "character-additional:" + save_id
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT response_json FROM mutation_requests WHERE scope=? AND request_id=?",
                (scope, body["request_id"])).fetchone()
            if previous:
                stored = loads(previous["response_json"])
                if stored["fingerprint"] != fingerprint:
                    raise DomainError("IDEMPOTENCY_CONFLICT", "request_id已用于不同角色设定修改", 409)
                connection.commit(); return stored["result"]
            state = self.initialize(save_id, connection)
            if state["state_version"] != body["expected_state_version"]:
                raise DomainError("STATE_VERSION_CONFLICT", "权威状态版本冲突", 409,
                                  fields={"state_version": state["state_version"]})
            # A running turn was built from the old state and would turn stale on completion.
            active = connection.execute(
                "SELECT id FROM narrative_jobs WHERE save_id=? AND status IN ('queued','running','cancel_requested') "
                "AND job_type IN ('opening','turn','intervene','reshape')", (save_id,)).fetchone()
            if active:
                raise DomainError("NARRATIVE_JOB_ACTIVE", "该存档已有活动叙事任务", 409,
                                  fields={"job_id": active["id"]}, retryable=True)
            state["character"]["identity"]["additional"] = additional
            state["state_version"] += 1
            now = utc_now()
            connection.execute(
                "UPDATE story_states SET state_version=?,state_json=?,updated_at=? WHERE save_id=?",
                (state["state_version"], dumps(state), now, save_id))
            result = {"save_id": save_id, "state_version": state["state_version"],
                      "additional": additional}
            connection.execute("INSERT INTO mutation_requests VALUES(?,?,?,?)",
                               (scope, body["request_id"], dumps({"fingerprint": fingerprint,
                                                                  "result": result}), now))
            connection.commit()
        return result

    def get_job(self, save_id, job_id):
        with self.database.connect() as connection:
            self.database.get_save(save_id, connection)
            row = connection.execute("SELECT * FROM narrative_jobs WHERE id=? AND save_id=?",
                                     (job_id, save_id)).fetchone()
        if not row:
            raise DomainError("NARRATIVE_JOB_NOT_FOUND", "叙事任务不存在", 404)
        return self._job_row(row)

    def list_queued(self):
        with self.database.connect() as connection:
            return [(row["save_id"], row["id"]) for row in connection.execute(
                "SELECT save_id,id FROM narrative_jobs WHERE status='queued' ORDER BY created_at").fetchall()]

    def claim(self, save_id, job_id):
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE narrative_jobs SET status='running',updated_at=? WHERE id=? AND save_id=? AND status='queued'",
                (utc_now(), job_id, save_id)).rowcount
            if not changed:
                connection.rollback(); return None
            job = connection.execute("SELECT * FROM narrative_jobs WHERE id=?", (job_id,)).fetchone()
            state_row = connection.execute("SELECT * FROM story_states WHERE save_id=?", (save_id,)).fetchone()
            state = self._state_row(state_row)
            if job["job_type"] == "reshape":
                turn = connection.execute("SELECT * FROM turns WHERE id=? AND save_id=?",
                                          (job["target_turn_id"], save_id)).fetchone()
                snapshot = connection.execute("SELECT state_json FROM turn_snapshots WHERE turn_id=?",
                                              (turn["id"],)).fetchone()
                frozen = loads(snapshot["state_json"], {})
                base_state = frozen["state"]
                base_state.setdefault("npcs", {})
                # Narration preferences are user settings, not rollbackable story effects.
                base_state["narration"] = copy.deepcopy(state["narration"])
                # So is the player's own 其他补充 character setting.
                base_state["character"]["identity"]["additional"] = (
                    state["character"]["identity"].get("additional", ""))
                # And quests the player dismissed from the quest tab stay dismissed.
                for collection in ("quests", "regional_quests"):
                    for quest_id, quest in state.get(collection, {}).items():
                        earlier = base_state.get(collection, {}).get(quest_id)
                        if quest.get("dismissed_by_player") and earlier and earlier.get("status") in DISMISSED_STATUS:
                            base_state[collection][quest_id] = {
                                **earlier, "status": DISMISSED_STATUS[earlier["status"]], "dismissed_by_player": True}
                # Bonds the player deleted stay deleted (the GM never removes a bond itself).
                for npc_id in set(base_state.get("bonds", {})) - set(state.get("bonds", {})):
                    del base_state["bonds"][npc_id]
                # So do items the player (or the inventory cleanup) threw away, and items the
                # player brought back from the discarded list stay back.
                for key in DISCARD_STATE_KEYS:
                    if key in state:
                        base_state[key] = copy.deepcopy(state[key])
                    else:
                        base_state.pop(key, None)
                inventory = base_state.setdefault("inventory", {})
                for item_id in set(state.get("discarded_items", {})) | set(state.get("discarded_item_ids", [])):
                    inventory.pop(item_id, None)
                for item_id in state.get("restored_item_ids", []):
                    if item_id in state.get("inventory", {}) and item_id not in inventory:
                        inventory[item_id] = copy.deepcopy(state["inventory"][item_id])
                removed = self._removed_memory_ids(connection, save_id)
                snapshot_memories = [item for item in frozen["memories"] if item.get("id") not in removed]
            else:
                turn = None; base_state = state; snapshot_memories = None
            history_rows = connection.execute(
                "SELECT id,sequence,title,body,summary,action_type,action_json FROM turns "
                "WHERE save_id=? AND (? IS NULL OR sequence < ?) ORDER BY sequence",
                (save_id, turn["sequence"] if turn else None,
                 turn["sequence"] if turn else None)).fetchall()
            memories = (number_active_memories(snapshot_memories or [])
                        if job["job_type"] == "reshape" else
                        number_active_memories([self._memory_row(row) for row in connection.execute(
                            "SELECT * FROM memories WHERE save_id=? AND status='active' "
                            "ORDER BY updated_at,id", (save_id,)).fetchall()]))
            arcs = [self._arc_row(row) for row in connection.execute(
                "SELECT * FROM story_arcs WHERE save_id=? AND status='current' ORDER BY start_sequence",
                (save_id,)).fetchall()]
            covered = {(item["start_sequence"], item["end_sequence"])
                       for item in arcs if item["status"] == "current"}
            uncompressed = [dict(row) for row in history_rows
                            if not any(start <= row["sequence"] <= end for start, end in covered)]
            recent_ids = {item["id"] for item in uncompressed[-10:]}
            history = []
            for item in uncompressed:
                item["action"] = loads(item.pop("action_json"), {})
                if item["id"] not in recent_ids:
                    item.pop("body", None)
                    item["projection"] = "summary"
                else:
                    item["projection"] = "full"
                history.append(item)
            context_state = copy.deepcopy(base_state)
            terminal_quests = {key for key, value in context_state.get("regional_quests", {}).items()
                               if value.get("status") in TERMINAL_QUEST_STATES}
            context_state["regional_quests"] = {
                key: value for key, value in context_state.get("regional_quests", {}).items()
                if key not in terminal_quests}
            # Finished regular quests stay in the player's quest tab but no longer reach the GM.
            context_state["quests"] = {
                key: value for key, value in context_state.get("quests", {}).items()
                if value.get("status") not in TERMINAL_QUEST_STATES}
            for item in history:
                action_value = item.get("action")
                if isinstance(action_value, dict):
                    for key in ("regional_quests", "quests"):
                        if isinstance(action_value.get(key), dict):
                            action_value[key] = {quest_id: quest for quest_id, quest in action_value[key].items()
                                                 if quest_id not in terminal_quests}
                for key in ("title", "summary", "body"):
                    text = item.get(key)
                    if isinstance(text, str):
                        for quest_id in terminal_quests:
                            text = text.replace(quest_id, "[terminal-regional-quest]")
                        item[key] = text
            # The player's words this turn; a reshape also counts the input of the turn it rewrites.
            player_inputs = [loads(job["input_json"], {})] + ([loads(turn["action_json"], {})] if turn else [])
            player_input = " ".join(str(item.get(key) or "") for item in player_inputs
                                    for key in ("action", "guidance"))
            memory_pool = memories  # every active memory, numbered; vector recall reranks it
            if job["job_type"] != MEMORY_CURATION_JOB:  # curation reviews every memory
                memories = self._recall_memories(context_state, history, memories, player_input)
            claimed_memory_numbers = {
                memory["memory_number"]: memory["id"] for memory in memories
            }
            nodes = {row["id"]: dict(row) for row in connection.execute(
                "SELECT * FROM location_nodes WHERE save_id=?", (save_id,)).fetchall()}
            if job["job_type"] == "reshape":
                allowed_dynamic = set(base_state.get("locations", {}))
                nodes = {key: value for key, value in nodes.items()
                         if value.get("canonical") or key in allowed_dynamic}
            documents = load_revision_documents(connection, state["content_revision_id"])
            revision_manifest = load_revision_manifest(connection, state["content_revision_id"])
            connection.commit()
        recent = [item for item in history if item["projection"] == "full"]
        early = [item for item in history if item["projection"] == "summary"]
        request_input = loads(job["input_json"], {})
        if job["job_type"] == "reshape" and turn:
            request_input = {"action_type": "reshape",
                             "original_action": loads(turn["action_json"], {}),
                             "old_result": {key: turn[key] for key in ("id", "sequence", "title", "body", "summary")},
                             "reshape_guidance": request_input.get("guidance", "")}
        return {"job": self._job_row(job), "input": request_input,
                "current_state": state, "base_state": base_state,
                "context_state": context_state,
                "early_summaries": early, "recent_full_turns": recent,
                "memories": memories, "arcs": arcs, "location_nodes": nodes,
                "documents": documents, "revision_manifest": revision_manifest,
                "snapshot_memories": snapshot_memories,
                "claimed_memory_numbers": claimed_memory_numbers,
                "memory_pool": memory_pool, "recall_history": history, "player_input": player_input,
                "old_turn": dict(turn) if turn else None}

    @staticmethod
    def _recall_memories(state, history, memories, player_input="", limit=20, semantic=None):
        """Memories worth showing the GM this turn. Each matching reason adds RECALL_REASON_BONUS
        (an open thread only RECALL_UNRESOLVED_BONUS); with no reason, only importance >= 70 qualifies.
        With semantic ({memory_id: bonus}, from vector recall) a semantic match replaces the keyword rule."""
        try:
            from .canonical_npcs import CANONICAL_NPCS
        except ImportError:
            from canonical_npcs import CANONICAL_NPCS
        location_id = state.get("location", {}).get("id", "")
        recent_text = " ".join(
            str(value) for item in history[-10:] for value in
            (item.get("title", ""), item.get("summary", ""), item.get("body", "")))
        recalled = []
        for memory in memories:
            reasons = []
            score = memory.get("importance", 0)
            if location_id and (location_id in memory.get("locations", []) or
                                any(location_id.startswith(value + ".") for value in memory.get("locations", []))):
                reasons.append("当前位置相关")
                score += RECALL_REASON_BONUS
            people = []
            for person in memory.get("people", []):
                dynamic = state.get("npcs", {}).get(person, {})
                bond = state.get("bonds", {}).get(person, {})
                name = dynamic.get("name") or bond.get("npc_name") or CANONICAL_NPCS.get(person)
                if person and (person in recent_text or (name and name in recent_text)):
                    people.append(name or person)
            if people:
                reasons.append("近期人物相关：" + "、".join(people[:3]))
                score += RECALL_REASON_BONUS
            if semantic is None:
                words = [word for word in memory.get("keywords", []) if word]
                typed = [word for word in words if word in player_input]
                keywords = typed or [word for word in words if word in recent_text]
                if keywords:
                    reasons.append(("本轮输入关键词相关：" if typed else "近期关键词相关：") + "、".join(keywords[:3]))
                    score += RECALL_REASON_BONUS
            elif memory.get("id") in semantic:
                reasons.append(f"语义相关（+{semantic[memory['id']]}）")
                score += semantic[memory["id"]]
            if memory.get("unresolved"):
                reasons.append("包含未解决事项")
                score += RECALL_UNRESOLVED_BONUS
            if reasons or memory.get("importance", 0) >= 70:
                recalled.append((score, memory.get("updated_at", ""), {
                    **copy.deepcopy(memory),
                    "recall_reason": "；".join(reasons) if reasons else "高重要度长期记忆"}))
        recalled.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in recalled[:limit]]

    def cancel(self, save_id, job_id, body):
        self.database._validate_request_id(body)
        if set(body) != {"request_id", "expected_state_version"}:
            raise DomainError("INVALID_INPUT", "取消请求字段无效", 400)
        if type(body["expected_state_version"]) is not int:
            raise DomainError("INVALID_INPUT", "expected_state_version无效", 400)
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            state = self.initialize(save_id, connection)
            if state["state_version"] != body["expected_state_version"]:
                raise DomainError("STATE_VERSION_CONFLICT", "权威状态版本冲突", 409)
            row = connection.execute("SELECT * FROM narrative_jobs WHERE id=? AND save_id=?",
                                     (job_id, save_id)).fetchone()
            if not row:
                raise DomainError("NARRATIVE_JOB_NOT_FOUND", "叙事任务不存在", 404)
            status = "cancelled" if row["status"] == "queued" else (
                "cancel_requested" if row["status"] == "running" else row["status"])
            connection.execute("UPDATE narrative_jobs SET status=?,updated_at=? WHERE id=?",
                               (status, utc_now(), job_id))
            row = connection.execute("SELECT * FROM narrative_jobs WHERE id=?", (job_id,)).fetchone()
            connection.commit()
        return self._job_row(row)

    def set_context_manifest(self, job_id, manifest):
        with self.database.connect() as connection:
            connection.execute("UPDATE narrative_jobs SET context_manifest_json=?,updated_at=? WHERE id=?",
                               (dumps(manifest), utc_now(), job_id))

    def fail(self, save_id, job_id, code, message, retryable=False, attempts=None):
        """attempts: what each model attempt returned and why it was rejected, kept for 查看详情."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT status FROM narrative_jobs WHERE id=? AND save_id=?",
                                     (job_id, save_id)).fetchone()
            if not row or row["status"] not in {"running", "cancel_requested"}:
                connection.rollback(); return
            status = "cancelled" if row["status"] == "cancel_requested" else "failed"
            connection.execute(
                "UPDATE narrative_jobs SET status=?,error_code=?,error_message=?,retryable=?,"
                "failure_details_json=?,updated_at=? WHERE id=?",
                (status, code, message[:2000], int(retryable),
                 dumps({"message": message, "attempts": attempts}) if attempts else None,
                 utc_now(), job_id))
            connection.commit()

    def get_job_failure_details(self, save_id, job_id):
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT id,job_type,status,error_code,failure_details_json,updated_at FROM narrative_jobs "
                "WHERE id=? AND save_id=?", (job_id, save_id)).fetchone()
        if not row:
            raise DomainError("NARRATIVE_JOB_NOT_FOUND", "叙事任务不存在", 404)
        if not row["failure_details_json"]:
            raise DomainError("FAILURE_DETAILS_NOT_FOUND", "这次生成没有留下失败详情", 404)
        details = loads(row["failure_details_json"])
        return {"job_id": row["id"], "type": row["job_type"], "status": row["status"],
                "code": row["error_code"], "message": details["message"],
                "attempts": details["attempts"], "failed_at": row["updated_at"]}

    def complete_turn(self, claimed, response):
        save_id = claimed["job"]["save_id"]
        job_id = claimed["job"]["id"]
        job_type = claimed["job"]["type"]
        action = claimed["input"]
        base_state = claimed["base_state"]
        revision_quests = self._revision_quests(claimed["documents"], claimed["revision_manifest"])
        regional_ids = {item["id"] for item in revision_quests}
        try:
            selected = self.content_registry.select_quests(
                base_state, claimed["location_nodes"],
                revision_quests)
            quest_context = {item["id"]: item for item in selected}
            frozen_locations = {
                item["id"]: {**item, "safeguards": []}
                for item in claimed["revision_manifest"].get("location_graph", [])
            } or self.canonical_locations
            frozen_canonical_npcs = {
                item["id"]: item["name"]
                for item in claimed["revision_manifest"].get("canonical_npcs", [])
            }
            decision = adjudicate(base_state, response, frozen_locations, regional_ids,
                                  quest_context, claimed["input"],
                                  {item["id"]: item for item in revision_quests},
                                  canonical_npcs=frozen_canonical_npcs)
        except ContractError:
            raise
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute("SELECT * FROM narrative_jobs WHERE id=? AND save_id=?",
                                     (job_id, save_id)).fetchone()
            state_row = connection.execute("SELECT * FROM story_states WHERE save_id=?", (save_id,)).fetchone()
            current = self._state_row(state_row)
            if not job or job["status"] == "cancel_requested":
                if job:
                    connection.execute("UPDATE narrative_jobs SET status='cancelled',updated_at=? WHERE id=?",
                                       (utc_now(), job_id)); connection.commit()
                else: connection.rollback()
                return "cancelled"
            if job["status"] != "running":
                connection.rollback(); return job["status"]
            if current["state_version"] != job["source_state_version"]:
                connection.execute(
                    "UPDATE narrative_jobs SET status='stale',error_code='NARRATIVE_STALE',"
                    "error_message='权威状态已变化',updated_at=? WHERE id=?", (utc_now(), job_id))
                connection.commit(); return "stale"
            if job_type == "reshape" and current["current_turn_id"] != job["target_turn_id"]:
                connection.execute(
                    "UPDATE narrative_jobs SET status='stale',error_code='NARRATIVE_STALE',"
                    "error_message='最新节点已变化',updated_at=? WHERE id=?", (utc_now(), job_id))
                connection.commit(); return "stale"
            now = utc_now()
            new_state = decision["state"]
            new_state["state_version"] = current["state_version"] + 1
            if job_type == "reshape":
                turn = connection.execute("SELECT * FROM turns WHERE id=?", (job["target_turn_id"],)).fetchone()
                turn_id = turn["id"]
                version_number = connection.execute(
                    "SELECT COALESCE(MAX(version_number),0)+1 FROM turn_versions WHERE turn_id=?",
                    (turn_id,)).fetchone()[0]
                connection.execute(
                    "UPDATE effect_receipts SET status='revoked' WHERE turn_id=? AND status='active'", (turn_id,))
                connection.execute(
                    "DELETE FROM reputation_change_history WHERE turn_version_id IN "
                    "(SELECT id FROM turn_versions WHERE turn_id=?)", (turn_id,))
                connection.execute(
                    "DELETE FROM location_nodes WHERE save_id=? AND canonical=0 AND created_turn_version_id IN "
                    "(SELECT id FROM turn_versions WHERE turn_id=?)", (save_id, turn_id))
                self._restore_memories(connection, save_id, claimed["snapshot_memories"] or [])
                # Keep the turn's snapshot in step, so an export replays the numbering the model saw.
                snapshot_row = connection.execute("SELECT state_json FROM turn_snapshots WHERE turn_id=?",
                                                  (turn_id,)).fetchone()
                frozen = loads(snapshot_row["state_json"], {})
                kept = {item["id"] for item in claimed["snapshot_memories"] or []}
                if any(item.get("id") not in kept for item in frozen.get("memories", [])):
                    frozen["memories"] = [item for item in frozen["memories"] if item.get("id") in kept]
                    connection.execute("UPDATE turn_snapshots SET state_json=? WHERE turn_id=?",
                                       (dumps(frozen), turn_id))
                snapshot_locations = base_state.get("locations", {})
                current_dynamic = connection.execute(
                    "SELECT id FROM location_nodes WHERE save_id=? AND canonical=0", (save_id,)).fetchall()
                for row in current_dynamic:
                    if row["id"] not in snapshot_locations:
                        connection.execute("DELETE FROM location_nodes WHERE save_id=? AND id=?",
                                           (save_id, row["id"]))
                for location in snapshot_locations.values():
                    connection.execute(
                        "INSERT OR REPLACE INTO location_nodes VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (save_id, location["id"], location["name"], location["type"],
                         location["scope"], location["parent_id"], location["region_id"],
                         location.get("jurisdiction_id"), location["description"], 0,
                         location.get("created_turn_version_id")))
                sequence = turn["sequence"]
            else:
                turn_id, version_number = new_id(), 1
                sequence = connection.execute(
                    "SELECT COALESCE(MAX(sequence),0)+1 FROM turns WHERE save_id=?", (save_id,)).fetchone()[0]
                snapshot = {"state": base_state, "memories": [self._memory_row(row) for row in connection.execute(
                    "SELECT * FROM memories WHERE save_id=?", (save_id,)).fetchall()]}
            version_id = new_id()
            changes = decision["changes"]
            for warning in response["warnings"]:
                changes.append({"kind": "warning", "key": "gm_warning", "old": None,
                                "new": warning, "reason": "模型识别的规则警告"})
            for note in decision.get("notes", []):
                changes.append({"kind": "warning", "key": "program_note", "old": None,
                                "new": note, "reason": "程序说明"})
            changes_json = dumps(changes)
            proposals = response["proposals"]
            narrative = response["narrative"]
            fallback_used = 0
            if not narrative["chronicle_summary"].strip():
                first_paragraph = next((part.strip() for part in narrative["body"].split("\n")
                                        if part.strip()), "本节点已提交。")
                narrative["chronicle_summary"] = f"{narrative['title']}：{first_paragraph[:500]}"
                fallback_used = 1
            if job_type != "reshape":
                connection.execute(
                    "INSERT INTO turns VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (turn_id, save_id, sequence, None, job_type, dumps(action), "",
                     "", "", "[]", "[]", current["state_version"],
                     new_state["state_version"], now, now))
            connection.execute(
                "INSERT INTO turn_versions(id,turn_id,save_id,version_number,raw_response_json,"
                "proposals_json,authoritative_changes_json,prompt_version,content_revision_id,model,"
                "created_at,action_json,generated_ids_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (version_id, turn_id, save_id, version_number, dumps(response), dumps(proposals),
                 changes_json, claimed["revision_manifest"]["prompt_version"],
                 current["content_revision_id"], claimed.get("provider_model", ""), now,
                 dumps(action), dumps(decision["generated_ids"])))
            if job_type == "reshape":
                connection.execute(
                    "UPDATE turns SET current_version_id=?,title=?,body=?,summary=?,options_json=?,"
                    "changes_json=?,state_version_after=?,updated_at=? WHERE id=?",
                    (version_id, narrative["title"], narrative["body"], narrative["chronicle_summary"],
                     dumps(narrative["suggested_options"]), changes_json, new_state["state_version"],
                     now, turn_id))
            else:
                connection.execute(
                    "UPDATE turns SET current_version_id=?,title=?,body=?,summary=?,options_json=?,"
                    "changes_json=?,updated_at=? WHERE id=?",
                    (version_id, narrative["title"], narrative["body"], narrative["chronicle_summary"],
                     dumps(narrative["suggested_options"]), changes_json, now, turn_id))
                connection.execute("INSERT INTO turn_snapshots VALUES(?,?,?,?,?)",
                                   (turn_id, save_id, "turn-snapshot/1", dumps(snapshot), now))
            new_state["current_turn_id"] = turn_id
            for item in decision["new_locations"]:
                item["created_turn_version_id"] = version_id
                connection.execute("INSERT INTO location_nodes VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                   (save_id, item["id"], item["name"], item["type"], item["scope"],
                                    item["parent_id"], item["region_id"], item.get("jurisdiction_id"),
                                    item["description"], 0, version_id))
            for item in decision["new_npcs"]:
                item["created_turn_version_id"] = version_id
                new_state["npcs"][item["id"]] = item
            for effect_key, kind, payload in decision["receipts"]:
                connection.execute("INSERT INTO effect_receipts VALUES(?,?,?,?,?,?,?,?,?)",
                                   (new_id(), save_id, turn_id, version_id, effect_key, kind,
                                    receipt_hash(payload), "active", now))
            connection.execute(
                "INSERT INTO journals VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(turn_id) DO UPDATE SET "
                "title=excluded.title,summary=excluded.summary,location_id=excluded.location_id,"
                "time_label=excluded.time_label,changes_json=excluded.changes_json,updated_at=excluded.updated_at",
                (turn_id, save_id, sequence, narrative["title"], narrative["chronicle_summary"],
                 new_state["location"]["id"], new_state["time"]["label"], changes_json,
                 fallback_used, now))
            for audit in decision["reputation_audit"]:
                connection.execute("INSERT INTO reputation_change_history VALUES(?,?,?,?,?,?,?,?,?)",
                                   (new_id(), save_id, version_id, audit["key"], audit["old"], audit["new"],
                                    audit["public_reason"], 1, now))
            self._apply_memories(connection, save_id, turn_id, version_id,
                                 decision["memory_operations"], now,
                                 claimed.get("claimed_memory_numbers", {}))
            connection.execute(
                "UPDATE story_states SET state_version=?,current_turn_id=?,state_json=?,updated_at=? WHERE save_id=?",
                (new_state["state_version"], turn_id, dumps(new_state), now, save_id))
            result = {"turn_id": turn_id, "sequence": sequence,
                      "state_version": new_state["state_version"]}
            connection.execute(
                "UPDATE narrative_jobs SET status='succeeded',result_json=?,updated_at=? WHERE id=?",
                (dumps(result), now, job_id))
            connection.commit()
        return "succeeded"

    @staticmethod
    def _memory_row(row):
        if isinstance(row, dict) and "people" in row:
            return copy.deepcopy(row)
        return {"id": row["id"], "save_id": row["save_id"], "status": row["status"],
                "kind": row["kind"], "summary": row["summary"], "importance": row["importance"],
                "people": loads(row["people_json"], []), "locations": loads(row["locations_json"], []),
                "keywords": loads(row["keywords_json"], []), "facts": loads(row["facts_json"], []),
                "unresolved": loads(row["unresolved_json"], []), "superseded_by": row["superseded_by"],
                "source_turn_id": row["source_turn_id"],
                "source_turn_version_id": row["source_turn_version_id"], "updated_at": row["updated_at"]}

    @staticmethod
    def _insert_memory(connection, memory):
        connection.execute("INSERT INTO memories VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (memory["id"], memory["save_id"], memory["status"], memory["kind"],
                            memory["summary"], memory["importance"], dumps(memory["people"]),
                            dumps(memory["locations"]), dumps(memory["keywords"]), dumps(memory["facts"]),
                            dumps(memory["unresolved"]), memory.get("superseded_by"),
                            memory["source_turn_id"], memory["source_turn_version_id"], memory["updated_at"]))
        connection.execute("INSERT INTO memory_sources VALUES(?,?)",
                           (memory["id"], memory["source_turn_version_id"]))

    def _restore_memories(self, connection, save_id, memories):
        connection.execute("DELETE FROM memories WHERE save_id=?", (save_id,))
        for memory in memories:
            restored = copy.deepcopy(memory)
            restored.pop("memory_number", None)
            restored["save_id"] = save_id
            self._insert_memory(connection, restored)

    def _apply_memories(self, connection, save_id, turn_id, version_id, operations, now,
                        claimed_memory_numbers=None):
        if claimed_memory_numbers is None:
            numbered = number_active_memories([
                self._memory_row(row) for row in connection.execute(
                    "SELECT * FROM memories WHERE save_id=? AND status='active' ORDER BY updated_at,id",
                    (save_id,)).fetchall()
            ])
            number_to_id = {memory["memory_number"]: memory["id"] for memory in numbered}
        else:
            number_to_id = dict(claimed_memory_numbers)
        delete_numbers = [int(item["memory_id"]) for item in operations
                          if item["operation"] != "create"]
        if len(delete_numbers) != len(set(delete_numbers)):
            raise ContractError("同一长期记忆编号每轮只能删除一次")
        if any(number not in number_to_id for number in delete_numbers):
            raise ContractError("删除编号不是本回合可见的活动长期记忆")
        created = 0
        for item in operations:
            if item["operation"] == "create":
                created += 1
                if created > 10:
                    raise ContractError("单回合长期记忆过多")
                duplicate = connection.execute(
                    "SELECT id FROM memories WHERE save_id=? AND status='active' AND summary=?",
                    (save_id, item["summary"])).fetchone()
                if duplicate:
                    continue
                memory = {"id": new_id(), "save_id": save_id, "status": "active",
                          "kind": item["kind"], "summary": item["summary"],
                          "importance": item["importance"], "people": item["people"],
                          "locations": item["locations"], "keywords": item["keywords"],
                          "facts": item["facts"], "unresolved": item["unresolved"],
                          "superseded_by": None, "source_turn_id": turn_id,
                          "source_turn_version_id": version_id, "updated_at": now}
                self._insert_memory(connection, memory)
            else:
                memory_id = number_to_id[int(item["memory_id"])]
                connection.execute("DELETE FROM memories WHERE id=? AND save_id=?",
                                   (memory_id, save_id))

    def list_turns(self, save_id, cursor=0, limit=50, enabled=False):
        self.initialize(save_id)
        with self.database.connect() as connection:
            if enabled:
                rows = connection.execute(
                    "SELECT * FROM turns WHERE save_id=? AND sequence>? ORDER BY sequence LIMIT ?",
                    (save_id, cursor, limit + 1)).fetchall()
            else:
                rows = connection.execute("SELECT * FROM turns WHERE save_id=? ORDER BY sequence", (save_id,)).fetchall()
        has_more = enabled and len(rows) > limit
        rows = rows[:limit] if enabled else rows
        return {"items": [self._turn_row(row) for row in rows],
                **({"next_cursor": rows[-1]["sequence"] if has_more and rows else None}
                   if enabled else {})}

    @staticmethod
    def _turn_row(row):
        return {"id": row["id"], "save_id": row["save_id"], "sequence": row["sequence"],
                "current_version_id": row["current_version_id"], "action_type": row["action_type"],
                "action": loads(row["action_json"], {}), "title": row["title"], "body": row["body"],
                "summary": row["summary"], "suggested_options": loads(row["options_json"], []),
                "authoritative_changes": loads(row["changes_json"], []),
                "state_version_before": row["state_version_before"],
                "state_version_after": row["state_version_after"],
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def get_turn(self, save_id, turn_id):
        with self.database.connect() as connection:
            self.database.get_save(save_id, connection)
            row = connection.execute("SELECT * FROM turns WHERE id=? AND save_id=?", (turn_id, save_id)).fetchone()
            if not row:
                raise DomainError("TURN_NOT_FOUND", "剧情节点不存在", 404)
            versions = connection.execute(
                "SELECT id,version_number,prompt_version,content_revision_id,model,created_at FROM turn_versions "
                "WHERE turn_id=? ORDER BY version_number", (turn_id,)).fetchall()
        result = self._turn_row(row); result["versions"] = [dict(item) for item in versions]
        return result

    @staticmethod
    def _arc_row(row):
        return {"id": row["id"], "level": row["level"], "start_sequence": row["start_sequence"],
                "end_sequence": row["end_sequence"], "title": row["title"], "summary": row["summary"],
                "key_events": loads(row["key_events_json"], []),
                "unresolved": loads(row["unresolved_json"], []), "status": row["status"],
                "job_id": row["job_id"], "created_at": row["created_at"]}

    def _world_quests(self, save_id, state):
        """The regional main quests in canon order, with where they start and whether the GM sees them now."""
        with self.database.connect() as connection:
            documents = load_revision_documents(connection, state["content_revision_id"])
            manifest = load_revision_manifest(connection, state["content_revision_id"])
            nodes = {row["id"]: dict(row) for row in connection.execute(
                "SELECT * FROM location_nodes WHERE save_id=?", (save_id,)).fetchall()}
            journals = connection.execute(
                "SELECT sequence,title,summary,changes_json FROM journals WHERE save_id=? ORDER BY sequence",
                (save_id,)).fetchall()
        definitions = self._revision_quests(documents, manifest) if manifest else self.content_registry.quests
        # Same selection the GM context uses: quests at the current location, plus offered or taken ones.
        in_context = {item["id"]: item["context_eligibility"]
                      for item in self.content_registry.select_quests(state, nodes, definitions)}
        endings = {}
        for row in journals:
            for change in loads(row["changes_json"], []):
                if change.get("kind") == "quest" and change.get("new") in TERMINAL_QUEST_STATES:
                    endings[change.get("key")] = {"sequence": row["sequence"], "title": row["title"],
                                                  "summary": row["summary"]}

        def place(location_id):
            node = nodes.get(location_id) or {}
            region = nodes.get(node.get("region_id")) or {}
            names = [region.get("name"), node.get("name") or location_id]
            return {"id": location_id, "name": " · ".join(name for name in names if name)}

        result = []
        for definition in definitions:
            quest = state.get("regional_quests", {}).get(definition["id"], {})
            card = definition["normal_context_card"]
            status = quest.get("status", "untriggered")
            result.append({
                "id": definition["id"], "name": definition["name"], "description": card["简介"],
                "status": status, "progress": quest.get("progress", ""),
                "objectives": quest.get("objectives", []), "regional": True,
                "dismissed_by_player": quest.get("dismissed_by_player", False),
                "trigger": card["触发条件"], "trigger_locations": [place(root) for root in definition["roots"]],
                "in_context": definition["id"] in in_context,
                "context_reason": in_context.get(definition["id"]),
                "ending": endings.get(definition["id"]) if status in TERMINAL_QUEST_STATES else None,
            })
        return result

    def projections(self, save_id, kind, cursor=0, limit=50, enabled=False):
        state = self.get_state(save_id)
        if kind == "character-state": return state["character"] | {"state_version": state["state_version"]}
        if kind == "inventory":
            copper = state["currency_copper"]
            discarded = sorted(state.get("discarded_items", {}).values(),
                               key=lambda item: item.get("discarded_at", ""), reverse=True)
            return {"items": with_readable_item_sources(state["inventory"].values(), state),
                    "discarded": with_readable_item_sources(discarded, state),
                    "currency_copper": copper,
                    "currency": {"gold": copper // 10000, "silver": (copper % 10000) // 100,
                                 "copper": copper % 100}, "state_version": state["state_version"]}
        if kind == "quests":
            # Regional quests are listed on their own, as world quests.
            regular = list(state["quests"].values())
            return {"active": [item for item in regular if item["status"] == "active"],
                    "offered": [item for item in regular if item["status"] == "offered"],
                    "finished": [item for item in regular if item["status"] in TERMINAL_QUEST_STATES],
                    "world": self._world_quests(save_id, state),
                    "state_version": state["state_version"]}
        if kind == "bonds":
            return {"items": list(state["bonds"].values()), "state_version": state["state_version"]}
        if kind == "reputations":
            local = self.local_reputation(save_id, state)
            return {"items": [state["reputations"][key] for key in REPUTATION_KEYS],
                    "primary_key": "continental_overall", "local_modifier_key": local,
                    "state_version": state["state_version"]}
        with self.database.connect() as connection:
            if kind == "journals":
                rows = (connection.execute(
                    "SELECT * FROM journals WHERE save_id=? AND sequence>? ORDER BY sequence LIMIT ?",
                    (save_id, cursor, limit + 1)).fetchall() if enabled else
                    connection.execute("SELECT * FROM journals WHERE save_id=? ORDER BY sequence", (save_id,)).fetchall())
                has_more = enabled and len(rows) > limit
                rows = rows[:limit] if enabled else rows
                return {"items": [{"turn_id": r["turn_id"], "sequence": r["sequence"], "title": r["title"],
                                   "summary": r["summary"], "location_id": r["location_id"],
                                   "time_label": r["time_label"], "changes": loads(r["changes_json"], [])}
                                  for r in rows],
                        **({"next_cursor": rows[-1]["sequence"] if has_more and rows else None}
                           if enabled else {})}
            if kind == "memories":
                rows = [self._memory_row(r) for r in connection.execute(
                    "SELECT * FROM memories WHERE save_id=? ORDER BY updated_at,id",
                    (save_id,)).fetchall()]
                return {"items": number_active_memories(rows)}
            if kind == "memory":
                turns = [self._turn_row(r) for r in connection.execute(
                    "SELECT * FROM turns WHERE save_id=? ORDER BY sequence", (save_id,)).fetchall()]
                arcs = [self._arc_row(r) for r in connection.execute(
                    "SELECT * FROM story_arcs WHERE save_id=? ORDER BY start_sequence,level", (save_id,)).fetchall()]
                recent = turns[-10:]
                covered = {(a["start_sequence"], a["end_sequence"]) for a in arcs if a["status"] == "current"}
                summaries = [t for t in turns[:-10] if not any(start <= t["sequence"] <= end
                                                               for start, end in covered)]
                return {"recent_full_turns": recent, "summary_buffer": summaries,
                        "story_arcs": arcs, "policy": {"recent_full_count": 10,
                                                       "arc_turn_count": 25,
                                                       "original_history_preserved": True},
                        "arc_failures": self._arc_failures(connection, save_id),
                        "embedding_failures": self._embedding_failures(connection, save_id)}
        raise DomainError("NOT_FOUND", "投影不存在", 404)

    @staticmethod
    def _local_reputation(location_id):
        if location_id in REPUTATION_KEYS:
            return location_id if location_id != "continental_overall" else None
        mapping = {"noxvia": "court_of_veiled_night", "velansia": "skycrown_conclave",
                   "san_velia": "holy_see_sacred_radiance", "elf_forest": "court_of_sacred_tree",
                   "vargard": "valkeren_empire", "selavia_port": "southern_maritime_federation",
                   "abyssal_tides": "southern_maritime_federation"}
        root = location_id.split(".")[0]
        return mapping.get(root)

    def local_reputation(self, save_id, state):
        location_id = state["location"]["id"]
        direct = self._local_reputation(location_id)
        if direct:
            return direct
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT id,parent_id,region_id,jurisdiction_id FROM location_nodes WHERE save_id=?",
                                      (save_id,)).fetchall()
        nodes = {row["id"]: dict(row) for row in rows}
        current, seen = location_id, set()
        while current and current not in seen:
            seen.add(current)
            node = nodes.get(current, {})
            for candidate in (node.get("jurisdiction_id"), node.get("region_id"),
                              node.get("parent_id")):
                key = self._local_reputation(candidate or "")
                if key:
                    return key
            current = node.get("parent_id")
        return None

    def recall_query_text(self, claimed):
        """This turn's player input, the last two story summaries and the current place."""
        summaries = [item.get("summary") or "" for item in claimed["recall_history"][-2:]]
        location = claimed["context_state"].get("location", {}).get("name") or ""
        parts = [claimed.get("player_input") or "", *summaries, location]
        return "\n".join(part for part in parts if part.strip())[:EMBEDDING_TEXT_LIMIT * 2] or location

    def memory_similarities(self, save_id, memories, query_text, model_key, embed):
        """Cosine similarity of the query to each memory. Vectors missing or made from older text
        are embedded in the same call as the query and stored; no database transaction is held
        while the embedding service is called."""
        texts = {memory["id"]: memory_embedding_text(memory) for memory in memories}
        hashes = {key: hashlib.sha256(value.encode("utf-8")).hexdigest() for key, value in texts.items()}
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT memory_id,dimensions,text_sha256,vector FROM memory_embeddings "
                "WHERE save_id=? AND model_key=?", (save_id, model_key)).fetchall()
        stored = {row["memory_id"]: list(struct.unpack(f"<{row['dimensions']}f", row["vector"]))
                  for row in rows if hashes.get(row["memory_id"]) == row["text_sha256"]}
        missing = [memory_id for memory_id in texts if memory_id not in stored]
        vectors = embed([query_text] + [texts[memory_id] for memory_id in missing])
        query = _unit(vectors[0])
        fresh = {memory_id: _unit(vector) for memory_id, vector in zip(missing, vectors[1:])}
        stale = [memory_id for memory_id, vector in stored.items() if len(vector) != len(query)]
        if stale:
            fresh.update({memory_id: _unit(vector) for memory_id, vector in
                          zip(stale, embed([texts[memory_id] for memory_id in stale]))})
        if fresh:
            now = utc_now()
            with self.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                # Vectors of memories the player or a cleanup removed are no longer needed.
                connection.execute(
                    "DELETE FROM memory_embeddings WHERE save_id=? AND memory_id IN "
                    "(SELECT memory_id FROM memory_removals WHERE save_id=?)", (save_id, save_id))
                for memory_id, vector in fresh.items():
                    connection.execute(
                        "INSERT OR REPLACE INTO memory_embeddings VALUES(?,?,?,?,?,?,?)",
                        (save_id, memory_id, model_key, len(vector), hashes[memory_id],
                         struct.pack(f"<{len(vector)}f", *vector), now))
                connection.commit()
        vectors = {**stored, **fresh}
        return {memory_id: sum(a * b for a, b in zip(query, vectors[memory_id])) for memory_id in texts}

    @staticmethod
    def _embedding_failures(connection, save_id):
        """Story turns in a row whose vector recall fell back because the embedding service failed.
        Turns without memories do not count either way; any other outcome ends the streak."""
        rows = connection.execute(
            "SELECT context_manifest_json FROM narrative_jobs WHERE save_id=? AND status='succeeded' "
            "AND job_type IN ('opening','turn','intervene','reshape') ORDER BY updated_at DESC LIMIT 100",
            (save_id,)).fetchall()
        count, message = 0, None
        for row in rows:
            recall = loads(row["context_manifest_json"], {}).get("memory_recall") or {}
            if recall.get("reason") == "no_memories":
                continue
            if recall.get("reason") != "failed":
                break
            count += 1
            message = message or recall.get("message")
        if count < EMBEDDING_FAILURE_WARNING_COUNT:
            return None
        return {"count": count, "message": message}

    def _arc_failures(self, connection, save_id):
        """Latest automatic arc batch that failed repeatedly, with its most recent error."""
        rows = connection.execute(
            "SELECT request_fingerprint,status,error_message,updated_at FROM narrative_jobs "
            "WHERE save_id=? AND job_type IN ('turns_to_arc','arcs_to_arc') AND request_id LIKE 'auto-arc:%' "
            "ORDER BY updated_at", (save_id,)).fetchall()
        batches = {}
        for row in rows:
            batch = batches.setdefault(row["request_fingerprint"], {"count": 0, "message": None, "done": False})
            if row["status"] == "succeeded":
                batch["done"] = True
            elif row["status"] in {"failed", "stale", "interrupted"}:
                batch["count"] += 1
                batch["message"] = row["error_message"]
        failing = [(fingerprint, batch) for fingerprint, batch in batches.items()
                   if not batch["done"] and batch["count"] >= ARC_FAILURE_WARNING_COUNT]
        if not failing:
            return None
        fingerprint, batch = failing[-1]
        source = loads(fingerprint, {})
        return {"count": batch["count"], "message": batch["message"],
                "start_sequence": source.get("start"), "end_sequence": source.get("end")}

    def story_view(self, save_id):
        state = self.get_state(save_id)
        latest = self.get_turn(save_id, state["current_turn_id"]) if state["current_turn_id"] else None
        with self.database.connect() as connection:
            active = connection.execute(
                "SELECT * FROM narrative_jobs WHERE save_id=? AND status IN ('queued','running','cancel_requested') "
                "AND job_type IN ('opening','turn','intervene','reshape') "
                "ORDER BY created_at LIMIT 1", (save_id,)).fetchone()
            active_arc = connection.execute(
                "SELECT * FROM narrative_jobs WHERE save_id=? AND status IN ('queued','running','cancel_requested') "
                "AND job_type IN ('turns_to_arc','arcs_to_arc') ORDER BY created_at LIMIT 1",
                (save_id,)).fetchone()
            # Either cleanup (memories or inventory); its type tells which.
            active_memory = self._active_job(connection, save_id, CURATION_JOBS)
        idle = active is None and active_memory is None
        return {"state": state, "latest_turn": latest, "active_job": self._job_row(active) if active else None,
                "active_arc_job": self._job_row(active_arc) if active_arc else None,
                "active_memory_job": self._job_row(active_memory) if active_memory else None,
                "start_prerequisite": state["location"].get("prerequisite"),
                "can_open": latest is None and active_memory is None, "can_act": latest is not None and idle,
                "can_reshape": latest is not None and idle}

    @staticmethod
    def _active_job(connection, save_id, job_types):
        placeholders = ",".join("?" for _ in job_types)
        return connection.execute(
            "SELECT * FROM narrative_jobs WHERE save_id=? AND status IN ('queued','running','cancel_requested') "
            f"AND job_type IN ({placeholders}) ORDER BY created_at LIMIT 1", (save_id, *job_types)).fetchone()

    @staticmethod
    def _removed_memory_ids(connection, save_id):
        return {row["memory_id"] for row in connection.execute(
            "SELECT memory_id FROM memory_removals WHERE save_id=?", (save_id,)).fetchall()}

    @staticmethod
    def _curation_active(job):
        if job["job_type"] == INVENTORY_CURATION_JOB:
            return DomainError("INVENTORY_CURATION_ACTIVE", "背包正在整理", 409,
                               fields={"job_id": job["id"]}, retryable=True)
        return DomainError("MEMORY_CURATION_ACTIVE", "长期记忆正在整理", 409,
                           fields={"job_id": job["id"]}, retryable=True)

    def _ensure_memories_idle(self, connection, save_id):
        """Story jobs and curation read numbered memories; nothing may remove one under them."""
        story_job = self._active_job(connection, save_id, STATE_JOB_TYPES)
        if story_job:
            raise DomainError("NARRATIVE_JOB_ACTIVE", "该存档已有活动叙事任务", 409,
                              fields={"job_id": story_job["id"]}, retryable=True)
        curating = self._active_job(connection, save_id, CURATION_JOBS)
        if curating:
            raise self._curation_active(curating)

    def delete_memory(self, save_id, memory_id):
        """The player removes one long-term memory; a later reshape does not bring it back."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.initialize(save_id, connection)
            if memory_id in self._removed_memory_ids(connection, save_id):
                connection.commit()
                return {"save_id": save_id, "memory_id": memory_id, "removed": True}
            self._ensure_memories_idle(connection, save_id)
            if not connection.execute("SELECT id FROM memories WHERE id=? AND save_id=? AND status='active'",
                                      (memory_id, save_id)).fetchone():
                raise DomainError("MEMORY_NOT_FOUND", "长期记忆不存在", 404)
            connection.execute("DELETE FROM memories WHERE id=? AND save_id=?", (memory_id, save_id))
            connection.execute("INSERT INTO memory_removals VALUES(?,?,?,?)",
                               (save_id, memory_id, "player", utc_now()))
            connection.commit()
        return {"save_id": save_id, "memory_id": memory_id, "removed": True}

    def dismiss_quest(self, save_id, quest_id, body):
        """The player ignores an offered quest from the quest tab."""
        self._validate_write(body, {"request_id", "expected_state_version"})
        fingerprint = dumps({"quest_id": quest_id, "expected_state_version": body["expected_state_version"]})
        scope = "quest-dismiss:" + save_id
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT response_json FROM mutation_requests WHERE scope=? AND request_id=?",
                (scope, body["request_id"])).fetchone()
            if previous:
                stored = loads(previous["response_json"])
                if stored["fingerprint"] != fingerprint:
                    raise DomainError("IDEMPOTENCY_CONFLICT", "request_id已用于不同的任务操作", 409)
                connection.commit(); return stored["result"]
            state = self.initialize(save_id, connection)
            if state["state_version"] != body["expected_state_version"]:
                raise DomainError("STATE_VERSION_CONFLICT", "权威状态版本冲突", 409,
                                  fields={"state_version": state["state_version"]})
            # A story job in flight was built from the current state; it must not change under it.
            self._ensure_memories_idle(connection, save_id)
            collection = next((key for key in ("quests", "regional_quests")
                               if quest_id in state.get(key, {})), None)
            if collection is None:
                raise DomainError("QUEST_NOT_FOUND", "任务不存在", 404)
            quest = state[collection][quest_id]
            if quest["status"] not in DISMISSED_STATUS:
                raise DomainError("QUEST_NOT_DISMISSABLE", "只能忽略待接取的任务", 409)
            quest["status"] = DISMISSED_STATUS[quest["status"]]
            quest["dismissed_by_player"] = True
            state["state_version"] += 1
            now = utc_now()
            connection.execute(
                "UPDATE story_states SET state_version=?,state_json=?,updated_at=? WHERE save_id=?",
                (state["state_version"], dumps(state), now, save_id))
            result = {"save_id": save_id, "state_version": state["state_version"],
                      "quest_id": quest_id, "status": quest["status"]}
            connection.execute("INSERT INTO mutation_requests VALUES(?,?,?,?)",
                               (scope, body["request_id"], dumps({"fingerprint": fingerprint,
                                                                  "result": result}), now))
            connection.commit()
        return result

    def delete_bond(self, save_id, npc_id, body):
        """The player deletes a bond from the bond tab: it leaves the state, so the GM no longer sees it,
        and its affinity is gone (a bond formed again later starts from zero)."""
        self._validate_write(body, {"request_id", "expected_state_version"})
        fingerprint = dumps({"npc_id": npc_id, "expected_state_version": body["expected_state_version"]})
        scope = "bond-delete:" + save_id
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT response_json FROM mutation_requests WHERE scope=? AND request_id=?",
                (scope, body["request_id"])).fetchone()
            if previous:
                stored = loads(previous["response_json"])
                if stored["fingerprint"] != fingerprint:
                    raise DomainError("IDEMPOTENCY_CONFLICT", "request_id已用于不同的羁绊操作", 409)
                connection.commit(); return stored["result"]
            state = self.initialize(save_id, connection)
            if state["state_version"] != body["expected_state_version"]:
                raise DomainError("STATE_VERSION_CONFLICT", "权威状态版本冲突", 409,
                                  fields={"state_version": state["state_version"]})
            # A story job in flight was built from the current state; it must not change under it.
            self._ensure_memories_idle(connection, save_id)
            if npc_id not in state.get("bonds", {}):
                raise DomainError("BOND_NOT_FOUND", "羁绊不存在", 404)
            del state["bonds"][npc_id]
            state["state_version"] += 1
            now = utc_now()
            connection.execute(
                "UPDATE story_states SET state_version=?,state_json=?,updated_at=? WHERE save_id=?",
                (state["state_version"], dumps(state), now, save_id))
            result = {"save_id": save_id, "state_version": state["state_version"],
                      "npc_id": npc_id, "removed": True}
            connection.execute("INSERT INTO mutation_requests VALUES(?,?,?,?)",
                               (scope, body["request_id"], dumps({"fingerprint": fingerprint,
                                                                  "result": result}), now))
            connection.commit()
        return result

    @staticmethod
    def _discard_items(state, item_ids, by, reasons=None):
        """Moves items from the inventory to the discarded list (kept out of the GM context), from
        which the player can bring them back; a reshape does not bring them back by itself."""
        removed = []
        discarded = state.setdefault("discarded_items", {})
        now = utc_now()
        for item_id in item_ids:
            item = state.get("inventory", {}).pop(item_id, None)
            if item is None:
                continue
            removed.append(item)
            discarded[item_id] = {**item, "equipped": False, "discarded_at": now, "discarded_by": by,
                                  "discard_reason": (reasons or {}).get(item_id, "")}
            restored = state.get("restored_item_ids", [])
            if item_id in restored:
                restored.remove(item_id)
        return removed

    def restore_item(self, save_id, item_id, body):
        """The player brings a discarded item back into the inventory (unequipped)."""
        self._validate_write(body, {"request_id", "expected_state_version"})
        fingerprint = dumps({"item_id": item_id, "expected_state_version": body["expected_state_version"]})
        scope = "item-restore:" + save_id
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT response_json FROM mutation_requests WHERE scope=? AND request_id=?",
                (scope, body["request_id"])).fetchone()
            if previous:
                stored = loads(previous["response_json"])
                if stored["fingerprint"] != fingerprint:
                    raise DomainError("IDEMPOTENCY_CONFLICT", "request_id已用于不同的物品操作", 409)
                connection.commit(); return stored["result"]
            state = self.initialize(save_id, connection)
            if state["state_version"] != body["expected_state_version"]:
                raise DomainError("STATE_VERSION_CONFLICT", "权威状态版本冲突", 409,
                                  fields={"state_version": state["state_version"]})
            self._ensure_memories_idle(connection, save_id)
            entry = state.get("discarded_items", {}).pop(item_id, None)
            if entry is None:
                raise DomainError("DISCARDED_ITEM_NOT_FOUND", "已丢弃的物品不存在", 404)
            if item_id in state.get("inventory", {}):
                raise DomainError("ITEM_ALREADY_PRESENT", "背包里已有这件物品", 409)
            item = {key: value for key, value in entry.items() if key not in DISCARD_ENTRY_FIELDS}
            state.setdefault("inventory", {})[item_id] = item
            restored = state.setdefault("restored_item_ids", [])
            if item_id not in restored:
                restored.append(item_id)
            state["state_version"] += 1
            now = utc_now()
            connection.execute(
                "UPDATE story_states SET state_version=?,state_json=?,updated_at=? WHERE save_id=?",
                (state["state_version"], dumps(state), now, save_id))
            result = {"save_id": save_id, "state_version": state["state_version"],
                      "item_id": item_id, "name": item["name"], "restored": True}
            connection.execute("INSERT INTO mutation_requests VALUES(?,?,?,?)",
                               (scope, body["request_id"], dumps({"fingerprint": fingerprint,
                                                                  "result": result}), now))
            connection.commit()
        return result

    def discard_item(self, save_id, item_id, body):
        """The player throws an item (the whole stack) away from the inventory tab."""
        self._validate_write(body, {"request_id", "expected_state_version"})
        fingerprint = dumps({"item_id": item_id, "expected_state_version": body["expected_state_version"]})
        scope = "item-discard:" + save_id
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT response_json FROM mutation_requests WHERE scope=? AND request_id=?",
                (scope, body["request_id"])).fetchone()
            if previous:
                stored = loads(previous["response_json"])
                if stored["fingerprint"] != fingerprint:
                    raise DomainError("IDEMPOTENCY_CONFLICT", "request_id已用于不同的物品操作", 409)
                connection.commit(); return stored["result"]
            state = self.initialize(save_id, connection)
            if state["state_version"] != body["expected_state_version"]:
                raise DomainError("STATE_VERSION_CONFLICT", "权威状态版本冲突", 409,
                                  fields={"state_version": state["state_version"]})
            self._ensure_memories_idle(connection, save_id)
            if item_id not in state.get("inventory", {}):
                raise DomainError("ITEM_NOT_FOUND", "物品不存在", 404)
            item = self._discard_items(state, [item_id], "player")[0]
            state["state_version"] += 1
            now = utc_now()
            connection.execute(
                "UPDATE story_states SET state_version=?,state_json=?,updated_at=? WHERE save_id=?",
                (state["state_version"], dumps(state), now, save_id))
            result = {"save_id": save_id, "state_version": state["state_version"],
                      "item_id": item_id, "name": item["name"], "removed": True}
            connection.execute("INSERT INTO mutation_requests VALUES(?,?,?,?)",
                               (scope, body["request_id"], dumps({"fingerprint": fingerprint,
                                                                  "result": result}), now))
            connection.commit()
        return result

    def create_inventory_curation_job(self, save_id, body):
        self._validate_write(body, {"request_id", "expected_state_version"})
        fingerprint = dumps({"expected_state_version": body["expected_state_version"]})
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            state = self.initialize(save_id, connection)
            previous = connection.execute("SELECT * FROM narrative_jobs WHERE save_id=? AND request_id=?",
                                          (save_id, body["request_id"])).fetchone()
            if previous:
                if previous["request_fingerprint"] != fingerprint or previous["job_type"] != INVENTORY_CURATION_JOB:
                    raise DomainError("IDEMPOTENCY_CONFLICT", "request_id已用于不同请求", 409)
                connection.commit(); return self._job_row(previous), False
            if state["state_version"] != body["expected_state_version"]:
                raise DomainError("STATE_VERSION_CONFLICT", "权威状态版本冲突", 409,
                                  fields={"state_version": state["state_version"]})
            self._ensure_memories_idle(connection, save_id)
            if not state.get("inventory"):
                raise DomainError("NO_ITEMS_TO_CURATE", "背包里没有物品需要整理", 409)
            now, job_id = utc_now(), new_id()
            connection.execute(INSERT_NARRATIVE_JOB,
                               (job_id, save_id, body["request_id"], fingerprint, INVENTORY_CURATION_JOB,
                                state["state_version"], None, "queued",
                                dumps({"action_type": INVENTORY_CURATION_JOB}), None, None, None, None, 0, now, now))
            row = connection.execute("SELECT * FROM narrative_jobs WHERE id=?", (job_id,)).fetchone()
            connection.commit()
        return self._job_row(row), True

    def complete_inventory_curation(self, claimed, response):
        save_id, job_id = claimed["job"]["save_id"], claimed["job"]["id"]
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute("SELECT * FROM narrative_jobs WHERE id=? AND save_id=?",
                                     (job_id, save_id)).fetchone()
            if job and job["status"] == "cancel_requested":
                connection.execute("UPDATE narrative_jobs SET status='cancelled',updated_at=? WHERE id=?",
                                   (utc_now(), job_id)); connection.commit(); return "cancelled"
            if not job or job["status"] != "running":
                connection.rollback(); return job["status"] if job else "missing"
            state = self._state_row(connection.execute(
                "SELECT * FROM story_states WHERE save_id=?", (save_id,)).fetchone())
            inventory = state.get("inventory", {})
            unknown = [item["item_id"] for item in response["remove"] if item["item_id"] not in inventory]
            if unknown:
                connection.rollback()
                raise ContractError("丢弃的item_id不在当前背包中：" + "、".join(unknown))
            # Equipped gear and regional quest rewards stay, whatever the model said.
            chosen = [item for item in response["remove"]
                      if not inventory[item["item_id"]].get("equipped") and
                      not item["item_id"].startswith(PROTECTED_ITEM_PREFIX)]
            details = {item["item_id"]: item for item in chosen}
            removed = [{"item_id": item["id"], "name": item["name"], "quantity": item.get("quantity", 1),
                        "category": details[item["id"]]["category"], "reason": details[item["id"]]["reason"]}
                       for item in self._discard_items(
                           state, list(details), "cleanup",
                           {item_id: entry["reason"] for item_id, entry in details.items()})]
            now = utc_now()
            if removed:
                state["state_version"] += 1
                connection.execute(
                    "UPDATE story_states SET state_version=?,state_json=?,updated_at=? WHERE save_id=?",
                    (state["state_version"], dumps(state), now, save_id))
            result = {"removed_count": len(removed), "removed": removed,
                      "state_version": state["state_version"]}
            connection.execute("UPDATE narrative_jobs SET status='succeeded',result_json=?,updated_at=? WHERE id=?",
                               (dumps(result), now, job_id))
            connection.commit()
        return "succeeded"

    def create_memory_curation_job(self, save_id, body):
        self._validate_write(body, {"request_id", "expected_state_version"})
        fingerprint = dumps({"expected_state_version": body["expected_state_version"]})
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            state = self.initialize(save_id, connection)
            previous = connection.execute("SELECT * FROM narrative_jobs WHERE save_id=? AND request_id=?",
                                          (save_id, body["request_id"])).fetchone()
            if previous:
                if previous["request_fingerprint"] != fingerprint or previous["job_type"] != MEMORY_CURATION_JOB:
                    raise DomainError("IDEMPOTENCY_CONFLICT", "request_id已用于不同请求", 409)
                connection.commit(); return self._job_row(previous), False
            if state["state_version"] != body["expected_state_version"]:
                raise DomainError("STATE_VERSION_CONFLICT", "权威状态版本冲突", 409,
                                  fields={"state_version": state["state_version"]})
            self._ensure_memories_idle(connection, save_id)
            if not connection.execute("SELECT 1 FROM memories WHERE save_id=? AND status='active' LIMIT 1",
                                      (save_id,)).fetchone():
                raise DomainError("NO_MEMORIES_TO_CURATE", "当前没有长期记忆需要整理", 409)
            now, job_id = utc_now(), new_id()
            connection.execute(INSERT_NARRATIVE_JOB,
                               (job_id, save_id, body["request_id"], fingerprint, MEMORY_CURATION_JOB,
                                state["state_version"], None, "queued",
                                dumps({"action_type": MEMORY_CURATION_JOB}), None, None, None, None, 0, now, now))
            row = connection.execute("SELECT * FROM narrative_jobs WHERE id=?", (job_id,)).fetchone()
            connection.commit()
        return self._job_row(row), True

    def complete_memory_curation(self, claimed, response):
        save_id, job_id = claimed["job"]["save_id"], claimed["job"]["id"]
        number_to_id = claimed["claimed_memory_numbers"]
        unknown = [item["memory_number"] for item in response["remove"]
                   if item["memory_number"] not in number_to_id]
        if unknown:
            raise ContractError("剔除编号不在本次long_term_memories中：" + "、".join(map(str, unknown)))
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute("SELECT * FROM narrative_jobs WHERE id=? AND save_id=?",
                                     (job_id, save_id)).fetchone()
            if job and job["status"] == "cancel_requested":
                connection.execute("UPDATE narrative_jobs SET status='cancelled',updated_at=? WHERE id=?",
                                   (utc_now(), job_id)); connection.commit(); return "cancelled"
            if not job or job["status"] != "running":
                connection.rollback(); return job["status"] if job else "missing"
            now, removed = utc_now(), []
            for item in response["remove"]:
                memory_id = number_to_id[item["memory_number"]]
                row = connection.execute("SELECT summary FROM memories WHERE id=? AND save_id=?",
                                         (memory_id, save_id)).fetchone()
                if not row:
                    continue
                connection.execute("DELETE FROM memories WHERE id=? AND save_id=?", (memory_id, save_id))
                connection.execute("INSERT OR IGNORE INTO memory_removals VALUES(?,?,?,?)",
                                   (save_id, memory_id, "curation", now))
                removed.append({"memory_number": item["memory_number"], "summary": row["summary"],
                                "category": item["category"], "reason": item["reason"]})
            result = {"removed_count": len(removed), "removed": removed}
            connection.execute("UPDATE narrative_jobs SET status='succeeded',result_json=?,updated_at=? WHERE id=?",
                               (dumps(result), now, job_id))
            connection.commit()
        return "succeeded"

    def create_arc_job(self, save_id, body, parent_arc_ids=None, automatic=False):
        if automatic:
            body = {"request_id": "pending-auto-arc",
                    "expected_state_version": self.get_state(save_id)["state_version"]}
        self._validate_write(body, {"request_id", "expected_state_version", "arc_ids"})
        arc_ids = parent_arc_ids if parent_arc_ids is not None else body.get("arc_ids")
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            state = self.initialize(save_id, connection)
            if state["state_version"] != body["expected_state_version"]:
                raise DomainError("STATE_VERSION_CONFLICT", "权威状态版本冲突", 409)
            active = connection.execute(
                "SELECT id FROM narrative_jobs WHERE save_id=? AND status IN ('queued','running','cancel_requested') "
                "AND job_type IN ('turns_to_arc','arcs_to_arc')",
                (save_id,)).fetchone()
            if active:
                if automatic:
                    connection.rollback(); return None, False
                raise DomainError("NARRATIVE_JOB_ACTIVE", "该存档已有活动叙事任务", 409)
            if arc_ids:
                if not isinstance(arc_ids, list) or len(arc_ids) < 2 or any(not isinstance(x, str) for x in arc_ids):
                    raise DomainError("INVALID_INPUT", "arc_ids必须包含至少两个故事弧", 400)
                placeholders = ",".join("?" for _ in arc_ids)
                rows = connection.execute(
                    f"SELECT * FROM story_arcs WHERE save_id=? AND id IN ({placeholders}) AND status='current' "
                    "ORDER BY start_sequence", (save_id, *arc_ids)).fetchall()
                if len(rows) != len(arc_ids) or any(rows[i]["end_sequence"] + 1 != rows[i + 1]["start_sequence"]
                                                   for i in range(len(rows) - 1)):
                    raise DomainError("ARC_SOURCES_NOT_CONTIGUOUS", "故事弧来源必须连续且有效", 409)
                job_type = "arcs_to_arc"
                source = {"arc_ids": [r["id"] for r in rows], "start": rows[0]["start_sequence"],
                          "end": rows[-1]["end_sequence"]}
            else:
                current_ranges = [(r[0], r[1]) for r in connection.execute(
                    "SELECT start_sequence,end_sequence FROM story_arcs "
                    "WHERE save_id=? AND status='current'", (save_id,)).fetchall()]
                rows = connection.execute(
                    "SELECT * FROM turns WHERE save_id=? ORDER BY sequence", (save_id,)).fetchall()
                eligible = [r for r in rows[:-10] if not any(
                    start <= r["sequence"] <= end for start, end in current_ranges)]
                selected = None
                for index in range(max(0, len(eligible) - 24)):
                    batch = eligible[index:index + 25]
                    if len(batch) == 25 and all(batch[i]["sequence"] + 1 == batch[i + 1]["sequence"]
                                                for i in range(24)):
                        selected = batch; break
                current_arcs = connection.execute(
                    "SELECT * FROM story_arcs WHERE save_id=? AND status='current' ORDER BY start_sequence",
                    (save_id,)).fetchall()
                if not selected and automatic and len(current_arcs) >= AUTO_MERGE_THRESHOLD:
                    # Keep the context short: merge the earliest three arcs, leave the newest alone.
                    rows = current_arcs[:AUTO_MERGE_COUNT]
                    job_type = "arcs_to_arc"
                    source = {"arc_ids": [r["id"] for r in rows], "start": rows[0]["start_sequence"],
                              "end": rows[-1]["end_sequence"]}
                elif not selected:
                    if automatic:
                        connection.rollback(); return None, False
                    raise DomainError("ARC_SOURCE_NOT_READY", "没有连续25个未覆盖节点", 409)
                else:
                    job_type = "turns_to_arc"
                    source = {"turn_ids": [r["id"] for r in selected], "start": selected[0]["sequence"],
                              "end": selected[-1]["sequence"],
                              "version_ids": [r["current_version_id"] for r in selected]}
            fingerprint = dumps(source)
            if automatic:
                # A batch that already produced an arc is done; one that failed is tried again on
                # every later turn. Each attempt gets its own request id.
                source_digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:24]
                attempts = connection.execute(
                    "SELECT status FROM narrative_jobs WHERE save_id=? AND job_type=? AND request_fingerprint=?",
                    (save_id, job_type, fingerprint)).fetchall()
                if any(row["status"] in {"succeeded", "queued", "running", "cancel_requested"}
                       for row in attempts):
                    connection.rollback(); return None, False
                body["request_id"] = f"auto-arc:{source_digest}:{len(attempts) + 1}"
            previous = connection.execute(
                "SELECT * FROM narrative_jobs WHERE save_id=? AND request_id=?",
                (save_id, body["request_id"])).fetchone()
            if previous:
                if previous["request_fingerprint"] != fingerprint:
                    raise DomainError("IDEMPOTENCY_CONFLICT", "request_id已用于不同故事弧请求", 409)
                connection.commit(); return self._job_row(previous), False
            now, job_id = utc_now(), new_id()
            connection.execute(INSERT_NARRATIVE_JOB,
                               (job_id, save_id, body["request_id"], fingerprint, job_type,
                                state["state_version"], None, "queued", dumps(source), None, None,
                                None, None, 0, now, now))
            row = connection.execute("SELECT * FROM narrative_jobs WHERE id=?", (job_id,)).fetchone()
            connection.commit()
        return self._job_row(row), True

    def claim_arc(self, claimed):
        source = claimed["input"]
        save_id = claimed["job"]["save_id"]
        with self.database.connect() as connection:
            if claimed["job"]["type"] == "turns_to_arc":
                rows = [connection.execute("SELECT * FROM turns WHERE id=? AND save_id=?",
                                           (turn_id, save_id)).fetchone() for turn_id in source["turn_ids"]]
                frozen = [self._turn_row(row) for row in rows]
            else:
                rows = [connection.execute("SELECT * FROM story_arcs WHERE id=? AND save_id=?",
                                           (arc_id, save_id)).fetchone() for arc_id in source["arc_ids"]]
                frozen = [self._arc_row(row) for row in rows]
        return frozen

    def complete_arc(self, claimed, response):
        save_id, job_id = claimed["job"]["save_id"], claimed["job"]["id"]
        source = claimed["input"]
        frozen = self.claim_arc(claimed)
        source_hash = hashlib.sha256(dumps(frozen).encode("utf-8")).hexdigest()
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute("SELECT * FROM narrative_jobs WHERE id=? AND save_id=?", (job_id, save_id)).fetchone()
            if job and job["status"] == "cancel_requested":
                connection.execute("UPDATE narrative_jobs SET status='cancelled',updated_at=? WHERE id=?",
                                   (utc_now(), job_id)); connection.commit(); return "cancelled"
            if not job or job["status"] != "running":
                connection.rollback(); return job["status"] if job else "missing"
            now, arc_id = utc_now(), new_id()
            level = 1
            if job["job_type"] == "arcs_to_arc":
                level = max(item["level"] for item in frozen) + 1
            connection.execute("INSERT INTO story_arcs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (arc_id, save_id, level, source["start"], source["end"], response["title"],
                                response["summary"], dumps([]),  # key events live in the summary now
                                dumps(response["unresolved"]), source_hash, "current", job_id, now))
            if job["job_type"] == "turns_to_arc":
                for index, (turn_id, version_id) in enumerate(zip(source["turn_ids"], source["version_ids"]), 1):
                    connection.execute("INSERT INTO story_arc_sources VALUES(?,?,?,?)",
                                       (arc_id, turn_id, version_id, index))
            else:
                for index, parent in enumerate(source["arc_ids"], 1):
                    connection.execute("INSERT INTO story_arc_parent_sources VALUES(?,?,?)",
                                       (arc_id, parent, index))
                    connection.execute("UPDATE story_arcs SET status='superseded' WHERE id=?", (parent,))
            connection.execute("INSERT INTO context_policies VALUES(?,?,?,?,?,?)",
                               (new_id(), save_id, job["job_type"], dumps(source), arc_id, now))
            result = {"story_arc_id": arc_id, "start_sequence": source["start"],
                      "end_sequence": source["end"]}
            connection.execute("UPDATE narrative_jobs SET status='succeeded',result_json=?,updated_at=? WHERE id=?",
                               (dumps(result), now, job_id))
            connection.commit()
        return "succeeded"
