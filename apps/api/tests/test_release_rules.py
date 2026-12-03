"""Rules confirmed before the beta release (docs/测试版发布前GM功能检查报告.md, section 4)."""
import copy
import json
import time
import unittest

import test_phase_two as base
from api.content_registry import STATE_RULES_POLICY_VERSION, ContentRegistry, state_rules_policy
from api.contract_registry import load_contract
from api.model_provider import ProviderError
from api.narrative_contract import (ContractError, RegionalQuestHold, _authorized_span,
                                    _evidence_authorizes_action,
                                    _validate_regional_transition, adjudicate, validate_gm_response)
from api.story_repository import (StoryRepository, canonical_location_map, initial_story_state,
                                  number_active_memories)

gm_response = base.gm_response


def story_state(rank=3, exp=0, race="human", age=24):
    registry = ContentRegistry(base.API_DIR)
    character = {"id": "character", "candidate_id": "candidate", "data": {
        "identity": {"talent": "", "race_id": race, "age": age}, "current_location_id": "grand_academy",
        "attributes": {key: {"value": 50, "reason": ""} for key in ("con", "int", "cha")},
        "resources": {key: {"current": 100, "max": 100, "reason": ""} for key in ("hp", "mp", "sp", "st")},
        "rank": rank, "exp": exp}}
    return initial_story_state(character, {"narration": {}}, registry.revision_id, registry.quests)


def decide(state, response, action=None):
    return adjudicate(state, validate_gm_response(response), canonical_location_map(), set(), {},
                      action or {"action": "继续前进"})


class StateRuleTest(unittest.TestCase):
    def test_age_follows_story_time_and_never_drops_below_one(self):
        state = story_state(age=24)
        response = gm_response("turn")
        response["narrative"]["body"] = "三年的学院生活转眼过去。"
        response["proposals"]["age"] = {"years_delta": 3, "reason": "学院三年", "evidence": "三年的学院生活转眼过去"}
        decided = decide(state, response)
        self.assertEqual(27, decided["state"]["character"]["age"])
        self.assertEqual(24, decided["state"]["character"]["identity"]["age"])  # creation record stays
        self.assertIn(("age", 24, 27), [(c["kind"], c["old"], c["new"]) for c in decided["changes"]])
        younger = copy.deepcopy(response)
        younger["narrative"]["body"] = "古老的泉水让旅人重回孩童模样。"
        younger["proposals"]["age"] = {"years_delta": -100, "reason": "返老还童", "evidence": "重回孩童模样"}
        self.assertEqual(1, decide(state, younger)["state"]["character"]["age"])
        zero = copy.deepcopy(response)
        zero["proposals"]["age"]["years_delta"] = 0
        with self.assertRaisesRegex(ContractError, "非零整数"):
            validate_gm_response(zero)

    def test_full_exp_at_rank_six_opens_a_breakthrough_quest_once(self):
        state = story_state(rank=6, exp=640)
        response = gm_response("turn")
        response["narrative"]["body"] = "一次艰难的护卫让旅人的力量趋于圆满。"
        response["proposals"]["experience"] = [{"amount": 20, "growth_type": "实战", "challenge": "high",
            "novelty": "new", "repetition": "none", "reason": "护卫", "evidence": "一次艰难的护卫"}]
        decided = decide(state, response)
        quests = [q for q in decided["state"]["quests"].values() if q["quest_kind"] == "breakthrough"]
        self.assertEqual(1, len(quests))
        self.assertEqual(("eligible", 7), (quests[0]["status"], quests[0]["target_rank"]))
        declined = copy.deepcopy(decided["state"])
        declined["quests"][quests[0]["id"]]["status"] = "declined"
        again = decide(declined, gm_response("turn"))
        self.assertEqual(1, len([q for q in again["state"]["quests"].values()
                                 if q["quest_kind"] == "breakthrough"]))

    def test_breakthrough_quests_are_the_gms_own_and_target_rank_is_only_theirs(self):
        def quest(**fields):
            return {"operation": "update", "quest_id": None, "name": None, "description": None,
                    "status": "eligible", "progress": None, "objectives": [], "quest_kind": "breakthrough",
                    "target_rank": 7, "action_evidence": "", "necessary_nodes": [], "terminal_cause": "none",
                    "reason": "剧情展开", "evidence": "", **fields}

        full_exp = story_state(rank=6, exp=640)
        response = gm_response("turn")
        response["narrative"]["body"] = "一次艰难的护卫让旅人的力量趋于圆满，她决定去风暴之眼完成御风试炼。"
        response["proposals"]["experience"] = [{"amount": 20, "growth_type": "实战", "challenge": "high",
            "novelty": "new", "repetition": "none", "reason": "护卫", "evidence": "一次艰难的护卫"}]
        # The GM may write the character's own trial on the turn EXP fills; then there is no placeholder.
        own = copy.deepcopy(response)
        own["proposals"]["quests"] = [quest(operation="create", name="风暴之眼的御风试炼",
                                            description="在风暴之眼中维持御风飞行一刻钟", status="offered",
                                            evidence="去风暴之眼完成御风试炼")]
        trials = [q for q in decide(full_exp, own)["state"]["quests"].values() if q["quest_kind"] == "breakthrough"]
        self.assertEqual(["风暴之眼的御风试炼"], [q["name"] for q in trials])
        # Otherwise the program's placeholder can be renamed and described later.
        placeholder_state = decide(full_exp, response)["state"]
        placeholder = next(q for q in placeholder_state["quests"].values() if q["quest_kind"] == "breakthrough")
        self.assertEqual("突破至7阶", placeholder["name"])
        renamed = gm_response("turn")
        renamed["narrative"]["body"] = "导师说，她需要独自穿越风暴之眼才能触到七阶的门槛。"
        renamed["proposals"]["quests"] = [quest(quest_id=placeholder["id"], name="穿越风暴之眼",
                                                description="独自穿越风暴之眼", status="offered",
                                                evidence="独自穿越风暴之眼")]
        decided = decide(placeholder_state, renamed)
        self.assertEqual(("穿越风暴之眼", "独自穿越风暴之眼", "offered"),
                         tuple(decided["state"]["quests"][placeholder["id"]][key]
                               for key in ("name", "description", "status")))
        self.assertTrue(any(c["kind"] == "quest" and c["key"] == placeholder["id"] for c in decided["changes"]))
        # An ordinary quest's target_rank (a difficulty, to the model) is dropped instead of failing the reply.
        rescue = gm_response("turn")
        rescue["narrative"]["body"] = "调度中心请她去救援被四阶雷隼围攻的空艇。"
        rescue["proposals"]["quests"] = [quest(operation="create", name="驰援空艇", description="击退雷隼",
                                               status="offered", quest_kind="regular", target_rank=4,
                                               evidence="去救援被四阶雷隼围攻的空艇")]
        created = next(q for q in decide(story_state(), rescue)["state"]["quests"].values() if q["name"] == "驰援空艇")
        self.assertIsNone(created["target_rank"])

    def test_world_flags_format_is_explained_and_type_errors_name_the_type(self):
        # Seen twice on test phones: the state's {flag: value} lookup copied into the proposals.
        response = gm_response("intervene")
        response["proposals"]["world_flags"] = {"vivian_reached_rank_2": True}
        with self.assertRaisesRegex(ContractError, r"\$\.proposals\.world_flags类型无效，应为数组"):
            validate_gm_response(response, "intervene")
        state = story_state()
        policy = json.loads(state_rules_policy(state, load_contract("gm_turn")).strip().split("\n")[1])
        rule = next(rule for rule in policy["rules"] if rule.startswith("世界标记"))
        self.assertIn("必须是数组", rule)
        self.assertIn("不要照抄它的对象格式", rule)

    def test_rank_up_raises_all_resource_maxima(self):
        state = story_state(rank=3, exp=200)
        state["character"]["breakthrough_eligible"] = True
        state["character"]["resources"]["hp"]["current"] = 80
        response = gm_response("turn")
        response["narrative"]["body"] = "旅人闭关冲击四阶，魔力顺利贯通。"
        response["proposals"]["breakthrough"] = {"attempted": True, "success": True,
            "action_evidence": "闭关冲击四阶", "method": "引导魔力", "preparation": "状态良好",
            "failure_reason": None, "improvement": None, "task_completed_id": None,
            "reason": "突破成功", "evidence": "魔力顺利贯通"}
        decided = decide(state, response, {"action": "我闭关冲击四阶"})
        resources = decided["state"]["character"]["resources"]
        self.assertEqual(4, decided["state"]["character"]["rank"])
        self.assertEqual({130}, {resources[key]["max"] for key in ("hp", "mp", "sp", "st")})
        self.assertEqual(110, resources["hp"]["current"])

    def test_ordinary_equipment_beyond_forty_percent_is_not_counted(self):
        state = story_state(rank=3)  # base power 320, cap 128
        response = gm_response("turn")
        response["narrative"]["body"] = "旅人买下一柄做工精良的长剑并立刻佩上。"
        response["proposals"]["items"] = [{"operation": "add", "item_id": None, "name": "精良长剑",
            "description": "", "quantity": 1, "power": 200, "power_class": "ordinary", "power_basis": "",
            "equipped": True, "source": "铁匠铺", "reason": "购买", "evidence": "买下一柄做工精良的长剑"}]
        decided = decide(state, response)
        character = decided["state"]["character"]
        self.assertEqual(320 + 128, character["effective_power"])
        self.assertTrue(any("不计入有效战力" in note for note in decided["notes"]))

    def test_power_modifier_caps_follow_severity_for_new_modifiers_only(self):
        state = story_state(rank=3)  # base power 320
        response = gm_response("turn")
        response["narrative"]["body"] = "旅人肩头中箭，动作明显迟缓。"
        response["proposals"]["power_modifiers"] = [{"operation": "add", "id": "wound", "value": -100,
            "temporary": True, "category": "status", "severity": "minor", "canonical_exception": None,
            "reason": "中箭", "evidence": "旅人肩头中箭"}]
        with self.assertRaisesRegex(ContractError, "最多32"):
            decide(state, response)
        response["proposals"]["power_modifiers"][0]["severity"] = "major"  # cap 160
        self.assertEqual(220, decide(state, response)["state"]["character"]["effective_power"])
        legacy = copy.deepcopy(state)
        legacy["character"]["power_modifiers"] = [{"id": "old", "value": -200, "reason": "旧伤", "temporary": True,
            "category": "status", "severity": "minor", "canonical_exception": None}]
        self.assertEqual(120, decide(legacy, gm_response("turn"))["state"]["character"]["effective_power"])

    def test_attribute_changes_are_capped_at_twenty(self):
        response = gm_response("turn")
        response["proposals"]["attributes"] = [{"key": "con", "delta": 21, "long_term_basis": "长期训练",
            "reason": "训练", "evidence": "晨光落在广场上"}]
        with self.assertRaisesRegex(ContractError, "attributes"):
            validate_gm_response(response)
        # Saves frozen on the older contract (schema allowed ±35) still get the ±20 cap.
        older = load_contract("gm_turn")
        older["schema"]["$defs"]["attribute"]["properties"]["delta"].update({"minimum": -35, "maximum": 35})
        with self.assertRaisesRegex(ContractError, "±20"):
            validate_gm_response(response, contract=older)

    def test_stackable_items_reuse_the_existing_entry(self):
        state = story_state()
        state["inventory"]["item.potion"] = {"id": "item.potion", "name": "治疗药水", "description": "",
            "quantity": 2, "power": 0, "power_class": "ordinary", "power_basis": "", "equipped": False,
            "source": "商店"}
        response = gm_response("turn")
        response["narrative"]["body"] = "旅人又买了三瓶治疗药水。"
        response["proposals"]["items"] = [{"operation": "add", "item_id": None, "name": "治疗药水",
            "description": "", "quantity": 3, "power": 0, "power_class": "ordinary", "power_basis": "",
            "equipped": False, "source": "商店", "reason": "购买", "evidence": "又买了三瓶治疗药水"}]
        inventory = decide(state, response)["state"]["inventory"]
        self.assertEqual(1, len(inventory))
        self.assertEqual(5, inventory["item.potion"]["quantity"])

    def test_an_equipped_item_can_be_taken_off_and_handed_over_in_one_turn(self):
        state = story_state()
        state["inventory"]["item.scythe"] = {"id": "item.scythe", "name": "长镰", "description": "",
            "quantity": 2, "power": 50, "power_class": "high_rank", "power_basis": "定制", "equipped": True,
            "source": "定制"}
        response = gm_response("turn")
        response["narrative"]["body"] = "她解下长镰，放在锻台上交给工匠。"
        def item(operation, quantity=1):
            return {"operation": operation, "item_id": "item.scythe", "name": "长镰", "description": "",
                    "quantity": quantity, "power": 50, "power_class": "high_rank", "power_basis": "定制",
                    "equipped": False, "source": "定制", "reason": "交给工匠", "evidence": "放在锻台上交给工匠"}
        # Listed remove first: the program still takes it off before handing it over.
        response["proposals"]["items"] = [item("remove"), item("unequip")]
        decided = decide(state, response)
        self.assertEqual((1, False), (decided["state"]["inventory"]["item.scythe"]["quantity"],
                                      decided["state"]["inventory"]["item.scythe"]["equipped"]))
        response["proposals"]["items"] = [item("unequip"), item("remove", 2)]
        self.assertNotIn("item.scythe", decide(state, response)["state"]["inventory"])
        for twice in ([item("remove"), item("remove")], [item("unequip"), item("equip")]):
            response["proposals"]["items"] = twice
            with self.assertRaisesRegex(ContractError, "不能对同一键或ID提交多个提案"):
                decide(state, response)

    def test_bond_name_and_identity_change_with_change_relation_type(self):
        state = story_state()
        state["npcs"]["npc.hooded"] = {"id": "npc.hooded", "name": "灰鸦", "description": "戴兜帽的女剑士",
                                       "source": "初遇"}
        state["bonds"]["npc.hooded"] = {"id": "bond.hooded", "npc_id": "npc.hooded", "npc_name": "灰鸦",
            "value": 30, "relation_type": "新结识的同伴", "listed": True, "level": "友善"}
        response = gm_response("turn")
        response["narrative"]["body"] = "篝火旁，她摘下兜帽：“我的真名是赛琳·霜歌。”从此她成了可以托付后背的伙伴。"
        response["proposals"]["bonds"] = [base.bond_proposal(
            operation="change_relation_type", npc_id="npc.hooded", npc_name="赛琳·霜歌",
            relation_type="熟悉的伙伴", delta=0, reason="坦白真名", evidence="我的真名是赛琳·霜歌")]
        decided = decide(state, response)
        bond = decided["state"]["bonds"]["npc.hooded"]
        self.assertEqual(("赛琳·霜歌", "熟悉的伙伴", ["灰鸦"], 30),
                         (bond["npc_name"], bond["relation_type"], bond["former_names"], bond["value"]))
        self.assertEqual(("赛琳·霜歌", ["灰鸦"]), (decided["state"]["npcs"]["npc.hooded"]["name"],
                                                decided["state"]["npcs"]["npc.hooded"]["former_names"]))
        changes = {(c["key"], c["old"], c["new"]) for c in decided["changes"] if c["kind"] == "bond"}
        self.assertEqual({("npc.hooded.npc_name", "灰鸦", "赛琳·霜歌"),
                          ("npc.hooded.relation_type", "新结识的同伴", "熟悉的伙伴")}, changes)
        # adjust changes only the value; a different name or identity there is ignored.
        response["proposals"]["bonds"][0].update(operation="adjust", delta=3)
        bond = decide(state, response)["state"]["bonds"]["npc.hooded"]
        self.assertEqual(("灰鸦", "新结识的同伴", 33), (bond["npc_name"], bond["relation_type"], bond["value"]))

    def test_canonical_people_can_go_by_an_alias_until_revealed(self):
        lilia = "canon.npc.lilia_noxveil"
        state = story_state()
        response = gm_response("turn")
        response["narrative"]["body"] = "少女把你拉进小巷，自称米娅。后来她摘下斗篷：“其实我是莉莉娅·诺克维尔。”"
        response["proposals"]["bonds"] = [base.bond_proposal(
            operation="create_or_join", npc_id=lilia, npc_name="米娅", relation_type="同游的少女",
            admission="important_character", delta=5, reason="同游", evidence="自称米娅")]
        state = decide(state, response)["state"]
        self.assertEqual("米娅", state["bonds"][lilia]["npc_name"])
        response["proposals"]["bonds"] = [base.bond_proposal(
            operation="change_relation_type", npc_id=lilia, npc_name="莉莉娅·诺克维尔", relation_type="朋友",
            delta=0, reason="身份揭晓", evidence="其实我是莉莉娅·诺克维尔")]
        bond = decide(state, response)["state"]["bonds"][lilia]
        self.assertEqual(("莉莉娅·诺克维尔", ["米娅"], "朋友"),
                         (bond["npc_name"], bond["former_names"], bond["relation_type"]))

    def test_a_dynamic_npc_revealed_as_a_canonical_person_moves_the_bond(self):
        lilia = "canon.npc.lilia_noxveil"
        state = story_state()
        state["npcs"]["npc.mia"] = {"id": "npc.mia", "name": "米娅", "description": "魔族少女", "source": "街头"}
        state["bonds"]["npc.mia"] = {"id": "bond.mia", "npc_id": "npc.mia", "npc_name": "米娅", "value": 40,
                                     "relation_type": "同游的少女", "listed": True, "level": "友善"}
        response = gm_response("turn")
        response["narrative"]["body"] = "她摘下斗篷：“其实我是莉莉娅·诺克维尔。”"
        response["proposals"]["bonds"] = [base.bond_proposal(
            operation="change_relation_type", npc_id="npc.mia", npc_name="莉莉娅·诺克维尔", relation_type="朋友",
            delta=2, reason="身份揭晓", evidence="其实我是莉莉娅·诺克维尔")]
        decided = decide(state, response)
        bonds = decided["state"]["bonds"]
        self.assertNotIn("npc.mia", bonds)
        self.assertEqual((lilia, "莉莉娅·诺克维尔", ["米娅"], 42, "朋友"),
                         (bonds[lilia]["npc_id"], bonds[lilia]["npc_name"], bonds[lilia]["former_names"],
                          bonds[lilia]["value"], bonds[lilia]["relation_type"]))
        self.assertEqual(lilia, decided["state"]["npcs"]["npc.mia"]["canonical_npc_id"])
        self.assertIn((lilia + ".npc_name", "米娅", "莉莉娅·诺克维尔"),
                      [(c["key"], c["old"], c["new"]) for c in decided["changes"]])
        # The canonical person already had a bond: the two merge and the higher value stays.
        state["bonds"][lilia] = {"id": "bond.lilia", "npc_id": lilia, "npc_name": "莉莉娅·诺克维尔",
                                 "value": 60, "relation_type": "朋友", "listed": True, "level": "亲近"}
        bonds = decide(state, response)["state"]["bonds"]
        self.assertEqual(([lilia], 60, ["米娅"]),
                         ([key for key in bonds], bonds[lilia]["value"], bonds[lilia]["former_names"]))

    def test_bond_delta_past_the_impact_limit_is_cut_to_the_limit(self):
        state = story_state()
        state["bonds"]["canon.npc.lilia_noxveil"] = {"id": "bond.test", "npc_id": "canon.npc.lilia_noxveil",
            "npc_name": "莉莉娅·诺克维尔", "value": 0, "relation_type": "friend", "listed": True,
            "level": "普通/陌生"}
        response = gm_response("turn")
        response["narrative"]["body"] = "一次普通交谈稍微改善了关系。"
        response["proposals"]["bonds"] = [base.bond_proposal(
            delta=10, impact="minor", reason="普通交谈", evidence="普通交谈")]
        self.assertEqual(5, decide(state, response)["state"]["bonds"]["canon.npc.lilia_noxveil"]["value"])
        response["proposals"]["bonds"][0]["delta"] = -30
        response["proposals"]["bonds"][0]["impact"] = "major"
        self.assertEqual(-25, decide(state, response)["state"]["bonds"]["canon.npc.lilia_noxveil"]["value"])

    def test_new_quests_need_a_name_and_learnables_need_an_id_to_change(self):
        response = gm_response("turn")
        response["narrative"]["body"] = "公会贴出一张委托。"
        response["proposals"]["quests"] = [{"operation": "create", "quest_id": None, "name": None,
            "description": None, "status": "offered", "progress": None, "objectives": [],
            "quest_kind": "regular", "target_rank": None, "action_evidence": "", "necessary_nodes": [],
            "terminal_cause": "none", "reason": "委托", "evidence": "公会贴出一张委托"}]
        with self.assertRaisesRegex(ContractError, "name和description"):
            decide(story_state(), response)
        talents = gm_response("turn")
        talents["proposals"]["talents"] = [{"operation": "update", "id": None, "name": "天赋", "description": "改",
            "source": "剧情", "reason": "改", "evidence": "晨光落在广场上"}]
        with self.assertRaisesRegex(ContractError, "已有的id"):
            validate_gm_response(talents)

    def test_zero_change_needs_no_evidence(self):
        response = gm_response("turn")
        response["proposals"]["resources"] = [{"key": "mp", "delta": 0, "reason": "无消耗", "evidence": "不在正文里"}]
        decide(story_state(), response)

    def test_evidence_quotes_tolerate_small_copy_slips(self):
        passage = ("莉娜两只小手捧着比自己脸蛋还大的糖酥，在姐姐的看护下咬开一角。"
                   "浓稠微烫的糖蜜带着类似野生坚果与浆果的天然清甜，在小姑娘嘴里缓缓融开。")
        body = "米娅拉着大家穿过人群。\n\n" + passage + "莉娜两只眼睛睁得圆溜溜的。\n\n远处传来钟声，旅人感到一阵疲惫。"

        def spend(evidence):
            response = gm_response("turn")
            response["narrative"]["body"] = body
            response["proposals"]["resources"] = [{"key": "st", "delta": -5, "reason": "逛街", "evidence": evidence}]
            validated = validate_gm_response(response)
            decided = adjudicate(story_state(), validated, canonical_location_map(), set(), {},
                                 {"action": "继续前进"})
            return decided, validated["proposals"]["resources"][0]["evidence"]

        # The slip seen on the test phone: 「两只小手」 copied as 「两只手」. The saved change quotes the story.
        decided, kept = spend(passage.replace("两只小手", "两只手"))
        change = next(c for c in decided["changes"] if c["kind"] == "resource")
        self.assertEqual(-5, change["new"] - change["old"])
        self.assertEqual(passage, kept)
        # Other quote marks, spacing and full-width punctuation do not matter either.
        spend("远处传来钟声, 旅人感到一阵疲惫")
        for wrong in ("旅人在雨夜里独自走向港口，心中满是不安与期待。",  # not in the story
                      "米娅拉着大家穿过人群，远处传来钟声",  # words from two separate passages
                      "远处传来铃声"):  # short quotes still need every letter
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ContractError, "正文中找不到这段引用"):
                spend(wrong)

    def test_player_input_quotes_tolerate_slips_but_keep_negation(self):
        accept = "好的，我愿意接下护送商队前往沙海的这份委托。"
        self.assertTrue(_evidence_authorizes_action("我愿意接下护送商队前往沙海的这份委托", accept))
        self.assertTrue(_evidence_authorizes_action("我愿意接下护送商队去往沙海的这份委托", accept))
        self.assertFalse(_evidence_authorizes_action(
            "我愿意接下护送商队前往沙海的这份委托", "我不愿意接下护送商队前往沙海的这份委托"))
        self.assertFalse(_evidence_authorizes_action("我愿意接下这份委托", "我想先去吃点东西"))

    def quest_update(self, state, quest_id, status, progress, action, action_evidence, regional=False):
        response = gm_response("turn")
        response["narrative"]["body"] = "旅人沿着码头一路打听，线索渐渐清晰。"
        response["proposals"]["quests"] = [{"operation": "update", "quest_id": quest_id, "name": None,
            "description": None, "status": status, "progress": progress, "objectives": [],
            "quest_kind": "regional" if regional else "regular", "target_rank": None,
            "action_evidence": action_evidence, "necessary_nodes": [], "terminal_cause": "none",
            "reason": "推进", "evidence": "线索渐渐清晰"}]
        context = {quest_id: {"context_eligibility": "persistent_active"}} if regional else {}
        registry = ContentRegistry(base.API_DIR)
        definitions = {quest["id"]: quest for quest in registry.quests} if regional else None
        return adjudicate(state, validate_gm_response(response), canonical_location_map(),
                          {quest_id} if regional else set(), context, {"action": action}, definitions)

    def test_a_player_who_keeps_advancing_an_offered_quest_has_taken_it(self):
        state = story_state()
        state["quests"]["quest.lost"] = {"id": "quest.lost", "name": "失物委托", "description": "找回失物",
            "status": "offered", "progress": "", "objectives": [], "regional": False,
            "quest_kind": "regular", "target_rank": None, "consumed": False, "necessary_nodes": []}
        first = self.quest_update(state, "quest.lost", "offered", "在码头打听到第一条线索",
                                  "去码头打听失物的下落", "去码头打听失物的下落")
        quest = first["state"]["quests"]["quest.lost"]
        self.assertEqual(("offered", 1), (quest["status"], quest["player_advances"]))
        second = self.quest_update(first["state"], "quest.lost", "offered", "找到了目击者",
                                   "找那个水手问清楚", "找那个水手问清楚")
        quest = second["state"]["quests"]["quest.lost"]
        self.assertEqual("active", quest["status"])
        self.assertNotIn("player_advances", quest)
        self.assertTrue(any("视为已接取" in note for note in second["notes"]))
        self.assertIn(("quest.lost", "offered", "active"),
                      [(c["key"], c["old"], c["new"]) for c in second["changes"] if c["kind"] == "quest"])
        # Progress the player did not drive (no quote from their action) breaks the run.
        other = self.quest_update(first["state"], "quest.lost", "offered", "委托人又加了赏金",
                                  "在旅店休息", "")
        self.assertEqual(("offered", 0), (other["state"]["quests"]["quest.lost"]["status"],
                                          other["state"]["quests"]["quest.lost"]["player_advances"]))
        # The GM may also accept it at once when the player is clearly working on it.
        direct = self.quest_update(state, "quest.lost", "active", "在码头打听到第一条线索",
                                   "去码头打听失物的下落", "去码头打听失物的下落")
        self.assertEqual("active", direct["state"]["quests"]["quest.lost"]["status"])

    def test_an_offered_regional_quest_starts_when_the_player_works_on_it(self):
        quest_id = "regional_main.mia_day_out"
        state = story_state()
        state["regional_quests"][quest_id]["status"] = "offered"
        # No trigger words, but the player is following 米娅's day out.
        decided = self.quest_update(state, quest_id, "active", "和米娅一起逛了地热集市",
                                    "跟着她去尝尝熔岩糖酥", "跟着她去尝尝熔岩糖酥", regional=True)
        self.assertEqual("active", decided["state"]["regional_quests"][quest_id]["status"])
        # Still never against the player's words.
        refused = self.quest_update(state, quest_id, "active", "米娅失望地离开",
                                    "我不帮米娅", "我不帮米娅", regional=True)
        self.assertEqual("offered", refused["state"]["regional_quests"][quest_id]["status"])

    def test_a_regional_quest_can_be_offered_in_the_scene_s_own_words(self):
        # A player's save: 米娅 ran past and 卫兵 (not the source's 士兵) asked where she went; the
        # reply offering the quest was rejected for having none of the trigger words.
        body = ("一道披着宽大黑色斗篷的纤细身影自低矮围墙上轻巧跃下。五六名卫兵快步拐入巷口，"
                "领头的卫队长询问：“刚才是否有一名可疑人员从这里逃窜？她往哪个方向去了？”")
        offer = {"status": "offered", "action_evidence": "", "terminal_cause": "none", "progress": "卫兵询问去向",
                 "evidence": "她往哪个方向去了？", "necessary_nodes": []}
        _validate_regional_transition("regional_main.mia_day_out", {"status": "untriggered"}, offer,
                                      "location_matched", "展开魔力感知，观察四周", "她往哪个方向去了？")
        _validate_regional_transition("regional_main.mia_day_out", {"status": "untriggered"}, offer,
                                      "location_matched", "展开魔力感知，观察四周", body)
        # Still only where the quest can start.
        with self.assertRaisesRegex(ContractError, "错误地点"):
            _validate_regional_transition("regional_main.mia_day_out", {"status": "untriggered"}, offer,
                                          "card_only", "展开魔力感知", body)
        # Ending it from scratch still needs words of its trigger; 卫兵 now counts as one.
        failed = {**offer, "status": "failed", "terminal_cause": "external_failure",
                  "evidence": "她往哪个方向去了"}
        with self.assertRaisesRegex(ContractError, "触发证据"):
            _validate_regional_transition("regional_main.mia_day_out", {"status": "untriggered"}, failed,
                                          "location_matched", "继续赶路", "她往哪个方向去了？")
        _validate_regional_transition("regional_main.mia_day_out", {"status": "untriggered"}, failed,
                                      "location_matched", "继续赶路", body)

    def test_a_yes_with_conditions_is_still_a_yes(self):
        cases = [
            # Two players' saves: both agreed to go with 米娅 and were told they had not.
            ("提出条件：可以同行，但不能惹出危及治安的麻烦", "可以同行，但不能惹出危及治安的麻烦", True),
            ("好吧，我陪你去吃烤饼，我知道这个城里最棒的一家。", "我陪你去吃烤饼", True),
            ("我陪你去，不过不许乱跑", "我陪你去，不过不许乱跑", True),
            ("我不太确定，但我接了", "我不太确定，但我接了", True),
            ("好的，但我不接", "好的，但我不接", False),
            ("我不接，你找别人吧", "我不接，你找别人吧", False),
            ("别跟着我", "别跟着我", False),
            ("我真的不能同行", "我真的不能同行", False),
        ]
        for action, quote, accepted in cases:
            with self.subTest(quote=quote):
                self.assertEqual(accepted, _authorized_span(quote, action) is not None)
        update = {"status": "active", "action_evidence": "可以同行，但不能惹出危及治安的麻烦", "evidence": "米娅笑了",
                  "terminal_cause": "none", "progress": "结伴同行", "necessary_nodes": []}
        for status in ("untriggered", "offered"):
            _validate_regional_transition("regional_main.mia_day_out", {"status": status}, update,
                                          "location_matched", "提出条件：可以同行，但不能惹出危及治安的麻烦",
                                          "自称“米娅”的少女笑了")

    def test_active_regional_quest_updates_need_no_new_trigger_quote(self):
        body = "米娅拉着菲亚挤到熔岩糖酥摊前，四人分着吃完了刚出炉的糖酥。"
        update = {"quest_id": "regional_main.mia_day_out", "status": "active", "action_evidence": "",
                  "evidence": "四人分着吃完了刚出炉的糖酥", "terminal_cause": "none",
                  "progress": "一起品尝了熔岩糖酥", "necessary_nodes": []}
        # The choice on the test phone: no trigger words, and the quest was already 进行中.
        snack = "先去尝尝刚出炉的熔岩糖酥"
        _validate_regional_transition("regional_main.mia_day_out", {"status": "active"}, update,
                                      "location_matched", snack, body)
        # Starting the quest still needs the player's own trigger words; without them it stays offered.
        with self.assertRaises(RegionalQuestHold) as held:
            _validate_regional_transition("regional_main.mia_day_out", {"status": "offered"}, update,
                                          "location_matched", snack, body)
        self.assertEqual("offered", held.exception.status)
        _validate_regional_transition(
            "regional_main.mia_day_out", {"status": "offered"},
            {**update, "action_evidence": "我愿意帮助米娅"}, "location_matched", "好，我愿意帮助米娅", body)

    def regional_turn(self, state, quest_id, status, body, action="继续"):
        registry = ContentRegistry(base.API_DIR)
        quest = next(item for item in registry.quests if item["id"] == quest_id)
        response = gm_response("turn")
        response["narrative"]["body"] = body
        response["proposals"]["quests"] = [{"operation": "transition", "quest_id": quest_id,
            "name": quest["name"], "description": quest["description"], "status": status,
            "progress": "继续推进", "objectives": [], "quest_kind": "regional", "target_rank": None,
            "action_evidence": "", "necessary_nodes": [], "terminal_cause": "none", "reason": "推进",
            "evidence": body[:6]}]
        return adjudicate(state, validate_gm_response(response), canonical_location_map(), {quest_id},
                          {quest_id: {"context_eligibility": "persistent_active"}}, {"action": action},
                          {quest_id: quest})

    def test_academy_day_completes_from_nodes_told_in_any_turn_and_words(self):
        # Seen in a player's save: the ending said 晨星别院 and 安顿 but never 宿舍 or 选择学院,
        # and the academy was chosen turns earlier, so every retry failed.
        quest_id = "regional_main.grand_academy_first_day"
        state = story_state()
        state["regional_quests"][quest_id]["status"] = "active"
        state = self.regional_turn(state, quest_id, "active", "测试结束后，她在名册上写下：法师学院。")["state"]
        self.assertEqual(["法师学院", "选择学院"], state["regional_quests"][quest_id]["necessary_nodes"])
        ending = "她用白玉符匙打开晨星别院三号的门，安顿下来，收好了刻着名字的学院学生卡。"
        decided = self.regional_turn(state, quest_id, "completed", ending)
        self.assertEqual("completed", decided["state"]["regional_quests"][quest_id]["status"])
        self.assertEqual("塞莉娅·维恩", decided["state"]["world_flags"]["grand_academy_guide"])
        self.assertEqual([], decided["notes"])

    def test_a_regional_ending_missing_nodes_keeps_the_turn_and_says_what_is_missing(self):
        quest_id = "regional_main.mia_day_out"
        state = story_state()
        state["regional_quests"][quest_id]["status"] = "active"
        decided = self.regional_turn(state, quest_id, "completed", "夜幕下，两人坐在屋顶上看着漫天繁星。")
        quest = decided["state"]["regional_quests"][quest_id]
        self.assertEqual(("active", ["一同看星空"]), (quest["status"], quest["necessary_nodes"]))
        self.assertEqual(1, len(decided["notes"]))
        self.assertIn("“维蕾莎出现”、“赠予护魂项链”", decided["notes"][0])

    def test_sacred_tree_needs_the_walk_or_the_talk_not_both(self):
        quest_id = "regional_main.sacred_tree_encounter"
        state = story_state()
        state["regional_quests"][quest_id]["status"] = "active"
        decided = self.regional_turn(state, quest_id, "completed",
                                     "交谈在黄昏时结束，莉瑟娅把一枚翠生护符放进旅人手心。")
        self.assertEqual("completed", decided["state"]["regional_quests"][quest_id]["status"])

    def test_the_gm_sees_each_regional_ending_and_what_is_already_shown(self):
        from api.content_registry import regional_completion_context
        quest_id = "regional_main.grand_academy_first_day"
        state = story_state()
        state["regional_quests"][quest_id]["necessary_nodes"] = ["选择学院"]
        context = regional_completion_context(quest_id, state)
        self.assertEqual([("选择学院", True), ("分配宿舍并安顿", False), ("学生卡", False)],
                         [(node["node"], node["shown"]) for node in context["completion_nodes"]])
        self.assertIn("宿舍", context["completion_nodes"][1]["accepted_words"])
        self.assertIn("法师学院—塞莉娅·维恩", context["completion_requirements"][0])

    def test_reply_type_comes_from_the_job_not_the_model(self):
        # Seen on the test phone: a 干涉命运 reply labelled "turn" failed although nothing else was wrong.
        labelled_turn = gm_response("turn")
        self.assertEqual("intervene", validate_gm_response(labelled_turn, "intervene")["response_type"])
        self.assertEqual("turn", labelled_turn["response_type"])  # the model's reply is not changed

    def test_memory_deletes_need_none_of_the_unused_fields(self):
        response = gm_response("turn")
        memory = {"operation": "resolve", "memory_id": "2", "kind": "", "summary": "", "importance": 50,
                  "people": [], "locations": [], "keywords": [], "facts": [], "unresolved": [],
                  "reason": "", "evidence": ""}
        response["memory_candidates"] = [memory, {**memory, "operation": "supersede", "memory_id": "3"}]
        validate_gm_response(response, "turn")
        # A new memory still needs its summary.
        response["memory_candidates"] = [{**memory, "operation": "create", "memory_id": None,
                                          "kind": "事件", "reason": "记下", "evidence": "晨光"}]
        with self.assertRaisesRegex(ContractError, "summary"):
            validate_gm_response(response, "turn")

    def test_intervene_evidence_may_quote_the_players_guidance(self):
        guidance = "几个月过去，薇薇安已经成长为了一名合格的店员，等阶也成长到了二阶"
        response = gm_response("intervene")
        response["narrative"]["body"] = "三月的晨风仍带寒意，菲亚推开店门，柜台后的少女抬头问好。"
        response["proposals"]["resources"] = [{"key": "st", "delta": -5, "reason": "数月操劳",
                                               "evidence": "薇薇安已经成长为了一名合格的店员"}]
        validated = validate_gm_response(response, "intervene")
        adjudicate(story_state(), validated, canonical_location_map(), set(), {},
                   {"action_type": "intervene", "guidance": guidance})
        self.assertEqual("薇薇安已经成长为了一名合格的店员", validated["proposals"]["resources"][0]["evidence"])
        # Only 干涉命运 states facts on purpose; an ordinary action is not a source of evidence.
        with self.assertRaisesRegex(ContractError, "正文中找不到这段引用"):
            adjudicate(story_state(), validate_gm_response(response, "turn"), canonical_location_map(),
                       set(), {}, {"action_type": "turn", "action": guidance})

    def test_stay_may_name_the_current_location_but_no_other(self):
        state = story_state()
        response = gm_response("turn")
        response["scene"]["location"]["location_id"] = state["location"]["id"]
        self.assertEqual(state["location"]["id"], decide(state, response)["state"]["location"]["id"])
        elsewhere = copy.deepcopy(response)
        elsewhere["scene"]["location"]["location_id"] = "noxvia.street"
        with self.assertRaisesRegex(ContractError, "请使用move"):
            decide(state, elsewhere)
        reference = copy.deepcopy(response)
        reference["scene"]["location"].update({"location_id": None, "location_ref": "location:new.1"})
        with self.assertRaisesRegex(ContractError, "location_ref"):
            validate_gm_response(reference)

    def test_state_rules_policy_reaches_every_gm_turn(self):
        registry = ContentRegistry(base.API_DIR)
        state = story_state(rank=5)
        messages, manifest = registry.build_messages(
            {**state, "regional_quests": {}}, {"action_type": "turn"}, [], [], [], [], {},
            registry.documents, "gm_turn", registry.manifest)
        system = messages[0]["content"]
        start = system.index("<RUNTIME_STATE_RULES_POLICY_JSON>") + len("<RUNTIME_STATE_RULES_POLICY_JSON>")
        policy = json.loads(system[start:system.index("</RUNTIME_STATE_RULES_POLICY_JSON>")])
        self.assertEqual(STATE_RULES_POLICY_VERSION, manifest["state_rules_policy_version"])
        self.assertEqual(400, policy["current_numbers"]["ordinary_equipment_power_cap"])
        text = " ".join(policy["rules"])
        for expected in ("life_defining为35", "world_shaping为50", "talent.legacy", "proposals.age", "不能复活"):
            self.assertIn(expected, text)
        old_contract = load_contract("gm_turn")
        del old_contract["schema"]["properties"]["proposals"]["properties"]["age"]
        older = json.loads(state_rules_policy(state, old_contract).strip().split("\n")[1])
        self.assertIn("不要提交年龄变化", " ".join(older["rules"]))


class MemoryRecallTest(unittest.TestCase):
    def test_player_input_keywords_count_and_open_threads_score_less(self):
        def memory(key, importance, **fields):
            return {"id": key, "status": "active", "importance": importance, "locations": [], "people": [],
                    "keywords": [], "unresolved": [], "updated_at": key, **fields}
        memories = number_active_memories([
            memory("a-typed", 45, keywords=["黑塔"]),
            memory("b-open", 60, unresolved=["约定未履行"]),
            memory("c-here", 30, locations=["grand_academy"], unresolved=["钥匙下落"]),
            memory("d-quiet", 50, keywords=["灯塔"]),
        ])
        recalled = StoryRepository._recall_memories(
            {"location": {"id": "grand_academy"}}, [{"title": "", "summary": "", "body": "风很大。"}],
            memories, "我想去黑塔看看")
        self.assertEqual(["c-here", "a-typed", "b-open"], [item["id"] for item in recalled])  # 90, 85, 80
        reasons = {item["id"]: item["recall_reason"] for item in recalled}
        self.assertEqual("本轮输入关键词相关：黑塔", reasons["a-typed"])
        self.assertEqual("当前位置相关；包含未解决事项", reasons["c-here"])
        self.assertEqual([], StoryRepository._recall_memories(
            {"location": {"id": "grand_academy"}}, [], [memory("e", 45, keywords=["黑塔"])], "随便走走"))


class ReleaseApiTest(unittest.TestCase):
    setUp = base.PhaseTwoApiTest.setUp
    tearDown = base.PhaseTwoApiTest.tearDown
    request = base.PhaseTwoApiTest.request
    _ready_save = base.PhaseTwoApiTest._ready_save
    wait_job = base.PhaseTwoApiTest.wait_job

    def seed_turns(self, count):
        db = self.server.app_context.database
        state = self.server.app_context.story.get_state(self.save_id)
        now = "2026-10-18T00:00:00+00:00"
        with db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for sequence in range(1, count + 1):
                turn_id, version_id = f"seed-turn-{sequence}", f"seed-version-{sequence}"
                connection.execute("INSERT INTO turns VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (turn_id, self.save_id, sequence, version_id, "turn", "{}", f"标题{sequence}",
                     f"正文{sequence}", f"摘要{sequence}", "[]", "[]", 0, 1, now, now))
                connection.execute("INSERT INTO turn_snapshots VALUES(?,?,?,?,?)",
                    (turn_id, self.save_id, "turn-snapshot/1", json.dumps({"state": state, "memories": []}), now))
                connection.execute("INSERT INTO turn_versions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (version_id, turn_id, self.save_id, 1, "{}", "{}", "[]",
                     self.server.app_context.content_registry.prompt_version,
                     state["content_revision_id"], "fake", now, "{}", "[]"))
            connection.execute("UPDATE story_states SET current_turn_id=?,state_version=1 WHERE save_id=?",
                               (f"seed-turn-{count}", self.save_id))
            connection.commit()

    def run_automatic_arc(self):
        story = self.server.app_context.story
        job, created = story.create_arc_job(self.save_id, {}, automatic=True)
        if created:
            self.server.app_context.schedule_narrative(self.save_id, job["id"])
            return self.wait_job(self.save_id, job["id"])
        return None

    def wait_for_arcs(self, current_count, expected=None):
        """Waits until the automatic arc chain settles. Between two jobs of the chain there is a moment
        with no active job, so a test that knows the end state passes `expected` to wait for it."""
        deadline = time.time() + 20
        while time.time() < deadline:
            memory = self.request("GET", f"/api/saves/{self.save_id}/memory")
            view = self.request("GET", f"/api/saves/{self.save_id}/story")
            current = [arc for arc in memory["story_arcs"] if arc["status"] == "current"]
            shape = [(arc["start_sequence"], arc["end_sequence"], arc["level"]) for arc in current]
            if (len(current) == current_count and not view["active_arc_job"] and
                    (expected is None or shape == expected)):
                return current
            time.sleep(.05)
        self.fail("story arcs did not settle")

    def test_dead_character_can_only_reshape(self):
        self.server.app_context.story.get_state(self.save_id)
        db = self.server.app_context.database
        with db.connect() as connection:
            row = connection.execute("SELECT state_json FROM story_states WHERE save_id=?", (self.save_id,)).fetchone()
            state = json.loads(row["state_json"])
            state["character"]["alive"] = False
            state["character"]["status"] = "dead"
            connection.execute("UPDATE story_states SET state_json=?,current_turn_id='dead-turn' WHERE save_id=?",
                               (json.dumps(state, ensure_ascii=False), self.save_id))
            connection.commit()
        error = self.request("POST", f"/api/saves/{self.save_id}/turns", {
            "request_id": "after-death", "expected_state_version": 0, "action": "站起来", "option_id": None}, 409)
        self.assertEqual("CHARACTER_DEAD", error["error"]["code"])

    def test_player_edits_to_additional_setting_reach_the_next_turn_and_survive_reshape(self):
        path = f"/api/saves/{self.save_id}/character-state/additional"
        edit = {"request_id": "notes-1", "expected_state_version": 0, "additional": "  左手有旧伤，惧怕深水。  "}
        result = self.request("PUT", path, edit)
        self.assertEqual((1, "左手有旧伤，惧怕深水。"), (result["state_version"], result["additional"]))
        self.assertEqual(result, self.request("PUT", path, edit))  # same request replays
        self.assertEqual("IDEMPOTENCY_CONFLICT", self.request("PUT", path, edit | {"additional": "别的"}, 409)["error"]["code"])
        self.assertEqual("STATE_VERSION_CONFLICT", self.request("PUT", path, edit | {"request_id": "notes-old"}, 409)["error"]["code"])
        self.assertEqual("INVALID_INPUT", self.request("PUT", path, {"request_id": "notes-long", "expected_state_version": 1,
                                                                     "additional": "长" * 8001}, 400)["error"]["code"])
        character = self.request("GET", f"/api/saves/{self.save_id}/character-state")
        self.assertEqual("左手有旧伤，惧怕深水。", character["identity"]["additional"])
        self.provider.responses.append(gm_response("opening"))
        job = self.request("POST", f"/api/saves/{self.save_id}/story/opening",
                           {"request_id": "notes-opening", "expected_state_version": 1, "guidance": ""}, 202)
        self.assertEqual("succeeded", self.wait_job(self.save_id, job["id"])["status"])
        context = json.loads(self.provider.messages[-1][1]["content"])
        self.assertEqual("左手有旧伤，惧怕深水。", context["authoritative_state"]["character"]["identity"]["additional"])
        self.assertIn("identity.additional", self.provider.messages[-1][0]["content"])
        self.request("PUT", path, {"request_id": "notes-2", "expected_state_version": 2, "additional": "已学会游泳。"})
        turn_id = self.request("GET", f"/api/saves/{self.save_id}/story")["latest_turn"]["id"]
        self.provider.responses.append(gm_response("reshape"))
        job = self.request("POST", f"/api/saves/{self.save_id}/turns/{turn_id}/reshape",
                           {"request_id": "notes-reshape", "expected_state_version": 3, "guidance": "换个开场"}, 202)
        self.assertEqual("succeeded", self.wait_job(self.save_id, job["id"])["status"])
        context = json.loads(self.provider.messages[-1][1]["content"])
        self.assertEqual("已学会游泳。", context["authoritative_state"]["character"]["identity"]["additional"])
        story = self.request("GET", f"/api/saves/{self.save_id}/story")
        self.assertEqual("已学会游泳。", story["state"]["character"]["identity"]["additional"])

    def test_turn_input_recalls_memory_by_keyword(self):
        opening = gm_response("opening")
        opening["narrative"]["body"] = "旅人听说城外有一座古塔。"
        opening["memory_candidates"] = [{"operation": "create", "memory_id": None, "kind": "clue",
            "summary": "城外古塔藏有旧王的遗物", "importance": 30, "people": [], "locations": [],
            "keywords": ["黑塔"], "facts": ["古塔里有遗物"], "unresolved": [], "reason": "线索",
            "evidence": "旅人听说城外有一座古塔"}]
        self.provider.responses.append(opening)
        job = self.request("POST", f"/api/saves/{self.save_id}/story/opening",
                           {"request_id": "recall-opening", "expected_state_version": 0, "guidance": ""}, 202)
        self.assertEqual("succeeded", self.wait_job(self.save_id, job["id"])["status"])
        self.provider.responses.append(gm_response("turn"))
        job = self.request("POST", f"/api/saves/{self.save_id}/turns", {"request_id": "recall-turn",
            "expected_state_version": 1, "action": "我去黑塔看看", "option_id": None}, 202)
        self.assertEqual("succeeded", self.wait_job(self.save_id, job["id"])["status"])
        context = json.loads(self.provider.messages[-1][1]["content"])
        # Recalled by the keyword in the player's input; the model sees only what it reads.
        self.assertEqual([{"memory_number": 1, "summary": "城外古塔藏有旧王的遗物", "facts": ["古塔里有遗物"],
                           "unresolved": []}], context["long_term_memories"])
        self.assertIn(json.dumps("检索词")[1:-1], self.provider.messages[-1][0]["content"])  # alias guidance

    def memory_candidate(self, summary, evidence, importance=60):
        return {"operation": "create", "memory_id": None, "kind": "clue", "summary": summary,
                "importance": importance, "people": [], "locations": [], "keywords": [], "facts": [summary],
                "unresolved": [], "reason": "线索", "evidence": evidence}

    def play(self, kind, request_id, version, memories=(), **fields):
        response = gm_response(kind)
        response["narrative"]["body"] = "旅人在学院里打听到三条消息。"
        response["memory_candidates"] = list(memories)
        self.provider.responses.append(response)
        path = {"opening": "story/opening", "turn": "turns"}[kind]
        body = {"request_id": request_id, "expected_state_version": version} | fields
        job = self.request("POST", f"/api/saves/{self.save_id}/{path}", body, 202)
        self.assertEqual("succeeded", self.wait_job(self.save_id, job["id"])["status"])

    def memories(self):
        return self.request("GET", f"/api/saves/{self.save_id}/memories")["items"]

    def assert_round_trip(self):
        exported = self.request("GET", f"/api/saves/{self.save_id}/export")
        self.assertTrue(self.request("POST", "/api/saves/import/validate", exported)["valid"])
        self.request("POST", "/api/saves/import", {"request_id": "round-trip-" + str(len(self.provider.messages)),
                                                   "payload": exported}, 201)

    def test_player_removed_memory_stays_removed_after_reshape_and_export(self):
        self.play("opening", "removal-opening", 0, [self.memory_candidate("钟楼下埋着钥匙", "打听到三条消息")],
                  guidance="")
        self.play("turn", "removal-turn", 1, action="继续打听", option_id=None)
        memory = self.memories()[0]
        path = f"/api/saves/{self.save_id}/memories/{memory['id']}"
        self.assertEqual({"save_id": self.save_id, "memory_id": memory["id"], "removed": True},
                         self.request("DELETE", path))
        self.assertTrue(self.request("DELETE", path)["removed"])  # repeating is harmless
        self.assertEqual("MEMORY_NOT_FOUND", self.request(
            "DELETE", f"/api/saves/{self.save_id}/memories/missing", None, 404)["error"]["code"])
        self.assertEqual([], self.memories())
        self.request("PUT", f"/api/saves/{self.save_id}/character-state/additional",
                     {"request_id": "removal-notes", "expected_state_version": 2, "additional": "怕黑。"})
        self.assert_round_trip()  # removals and the edited setting do not break replay
        turn_id = self.request("GET", f"/api/saves/{self.save_id}/story")["latest_turn"]["id"]
        self.provider.responses.append(gm_response("reshape"))
        job = self.request("POST", f"/api/saves/{self.save_id}/turns/{turn_id}/reshape",
                           {"request_id": "removal-reshape", "expected_state_version": 3, "guidance": "换个说法"}, 202)
        self.assertEqual("succeeded", self.wait_job(self.save_id, job["id"])["status"])
        self.assertEqual([], json.loads(self.provider.messages[-1][1]["content"])["long_term_memories"])
        self.assertEqual([], self.memories())
        self.assert_round_trip()

    def test_memory_curation_removes_what_the_model_names(self):
        self.play("opening", "curation-opening", 0, [
            self.memory_candidate("钟楼下埋着钥匙", "打听到三条消息"),
            self.memory_candidate("面包店周三打折", "打听到三条消息", 10),
            self.memory_candidate("导师在等回信", "打听到三条消息")], guidance="")
        before = self.memories()
        self.assertEqual(3, len(before))
        path = f"/api/saves/{self.save_id}/memory-curations"
        # Two invalid answers fail the job with the reason, like any other model job.
        bad = {"schema_version": "memory-curation/1",
               "remove": [{"memory_number": 9, "category": "expired", "reason": "不存在"}]}
        self.provider.responses.extend([bad, bad])
        job = self.request("POST", path, {"request_id": "curation-bad", "expected_state_version": 1}, 202)
        failed = self.wait_job(self.save_id, job["id"])
        self.assertEqual(("failed", "MODEL_OUTPUT_FORMAT"), (failed["status"], failed["error"]["code"]))
        self.assertEqual(3, len(self.memories()))
        bakery = next(item["memory_number"] for item in before if item["summary"] == "面包店周三打折")
        self.provider.responses.append({"schema_version": "memory-curation/1", "remove": [
            {"memory_number": bakery, "category": "unimportant", "reason": "琐碎"}]})
        job = self.request("POST", path, {"request_id": "curation-ok", "expected_state_version": 1}, 202)
        done = self.wait_job(self.save_id, job["id"])
        self.assertEqual("succeeded", done["status"])
        self.assertEqual([{"memory_number": bakery, "summary": "面包店周三打折", "category": "unimportant",
                           "reason": "琐碎"}], done["result"]["removed"])
        system, dynamic = self.provider.messages[-1][0]["content"], json.loads(self.provider.messages[-1][1]["content"])
        self.assertIn("RUNTIME_MEMORY_CURATION_POLICY_JSON", system)
        self.assertIn("memory-curation/1", system)
        self.assertEqual(3, len(dynamic["long_term_memories"]))  # every memory, not only recalled ones
        self.assertEqual({"memory_number", "summary", "facts", "unresolved", "importance"},
                         set(dynamic["long_term_memories"][0]))
        self.assertEqual({"钟楼下埋着钥匙", "导师在等回信"}, {item["summary"] for item in self.memories()})
        self.assert_round_trip()

    def test_memory_curation_and_story_turns_wait_for_each_other(self):
        self.play("opening", "wait-opening", 0, [self.memory_candidate("钟楼下埋着钥匙", "打听到三条消息")],
                  guidance="")
        story = self.server.app_context.story
        job, created = story.create_memory_curation_job(self.save_id, {"request_id": "wait-curation",
                                                                       "expected_state_version": 1})
        self.assertTrue(created)  # left queued: nothing schedules it
        view = self.request("GET", f"/api/saves/{self.save_id}/story")
        self.assertEqual((job["id"], False), (view["active_memory_job"]["id"], view["can_act"]))
        blocked = self.request("POST", f"/api/saves/{self.save_id}/turns", {"request_id": "wait-turn",
            "expected_state_version": 1, "action": "继续", "option_id": None}, 409)
        self.assertEqual("MEMORY_CURATION_ACTIVE", blocked["error"]["code"])
        memory_id = self.memories()[0]["id"]
        self.assertEqual("MEMORY_CURATION_ACTIVE", self.request(
            "DELETE", f"/api/saves/{self.save_id}/memories/{memory_id}", None, 409)["error"]["code"])
        self.assertEqual("MEMORY_CURATION_ACTIVE", self.request(
            "POST", f"/api/saves/{self.save_id}/memory-curations",
            {"request_id": "wait-second", "expected_state_version": 1}, 409)["error"]["code"])

    def seed_inventory(self):
        """Puts a known set of items in the save's current state."""
        def item(item_id, name, equipped=False, quantity=1):
            return {"id": item_id, "name": name, "description": "", "quantity": quantity, "power": 0,
                    "power_class": "ordinary", "power_basis": "", "equipped": equipped, "source": "测试"}
        items = [item("item.ticket", "过期的车票"), item("item.rag", "破布", quantity=3),
                 item("item.sword", "旅行短剑", equipped=True), item("item.potion", "治疗药水", quantity=2),
                 item("regional.reward.lilia_soul_necklace", "莉莉娅的护魂项链")]
        db = self.server.app_context.database
        with db.connect() as connection:
            row = connection.execute("SELECT state_json FROM story_states WHERE save_id=?", (self.save_id,)).fetchone()
            state = json.loads(row["state_json"])
            state["inventory"] = {entry["id"]: entry for entry in items}
            connection.execute("UPDATE story_states SET state_json=? WHERE save_id=?",
                               (json.dumps(state, ensure_ascii=False), self.save_id))
            connection.commit()

    def test_world_quest_rewards_from_older_saves_show_a_readable_source(self):
        # Older saves stored the quest id (regional_main.…) as the source of a world quest reward.
        self.play("opening", "source-opening", 0, guidance="")
        self.seed_inventory()
        db = self.server.app_context.database
        with db.connect() as connection:
            state = json.loads(connection.execute("SELECT state_json FROM story_states WHERE save_id=?",
                                                  (self.save_id,)).fetchone()["state_json"])
            state["inventory"]["regional.reward.lilia_soul_necklace"]["source"] = "regional_main.mia_day_out"
            connection.execute("UPDATE story_states SET state_json=? WHERE save_id=?",
                               (json.dumps(state, ensure_ascii=False), self.save_id))
            connection.commit()
        items = {item["id"]: item for item in self.request("GET", f"/api/saves/{self.save_id}/inventory")["items"]}
        self.assertEqual("世界任务““米娅”的一日出行”奖励", items["regional.reward.lilia_soul_necklace"]["source"])
        self.assertEqual("测试", items["item.ticket"]["source"])  # other sources are left as they are
        self.play("turn", "source-turn", 1, action="继续前进", option_id=None)
        sent = json.loads(self.provider.messages[-1][1]["content"])["authoritative_state"]["inventory"]
        self.assertEqual("世界任务““米娅”的一日出行”奖励", sent["regional.reward.lilia_soul_necklace"]["source"])

    def inventory_ids(self):
        return {item["id"] for item in self.request("GET", f"/api/saves/{self.save_id}/inventory")["items"]}

    def test_player_can_discard_an_item_and_it_stays_discarded(self):
        self.play("opening", "discard-opening", 0, guidance="")
        self.seed_inventory()
        self.play("turn", "discard-turn", 1, action="继续前进", option_id=None)
        path = lambda key: f"/api/saves/{self.save_id}/inventory/{key}/discard"
        body = {"request_id": "discard-rag", "expected_state_version": 2}
        result = self.request("POST", path("item.rag"), body)
        self.assertEqual((3, "破布", True), (result["state_version"], result["name"], result["removed"]))
        self.assertEqual(result, self.request("POST", path("item.rag"), body))  # the same request replays
        self.assertEqual("ITEM_NOT_FOUND", self.request("POST", path("item.rag"), {
            "request_id": "discard-again", "expected_state_version": 3}, 404)["error"]["code"])
        self.assertNotIn("item.rag", self.inventory_ids())
        # Reshaping the last turn rewinds to before it, but the item stays gone, for the GM too.
        turn_id = self.request("GET", f"/api/saves/{self.save_id}/story")["latest_turn"]["id"]
        self.provider.responses.append(gm_response("reshape"))
        job = self.request("POST", f"/api/saves/{self.save_id}/turns/{turn_id}/reshape",
                           {"request_id": "discard-reshape", "expected_state_version": 3, "guidance": "换个说法"}, 202)
        self.assertEqual("succeeded", self.wait_job(self.save_id, job["id"])["status"])
        sent_state = json.loads(self.provider.messages[-1][1]["content"])["authoritative_state"]
        self.assertNotIn("item.rag", sent_state["inventory"])
        self.assertIn("item.ticket", sent_state["inventory"])
        self.assertNotIn("discarded_items", sent_state)  # the discarded list never reaches the GM
        self.assertNotIn("item.rag", self.inventory_ids())
        discarded = self.request("GET", f"/api/saves/{self.save_id}/inventory")["discarded"]
        self.assertEqual([("item.rag", "破布", 3, "player")],
                         [(item["id"], item["name"], item["quantity"], item["discarded_by"]) for item in discarded])
        self.assert_round_trip()

        # A turn while it is discarded, then the player restores it: from then on the GM sees it again,
        # and reshaping that turn (a state from before the restore) keeps it back.
        version = self.request("GET", f"/api/saves/{self.save_id}/story")["state"]["state_version"]
        self.play("turn", "while-discarded", version, action="继续前进", option_id=None)
        restore = f"/api/saves/{self.save_id}/inventory/item.rag/restore"
        result = self.request("POST", restore, {"request_id": "restore-rag", "expected_state_version": version + 1})
        self.assertEqual((version + 2, "破布", True), (result["state_version"], result["name"], result["restored"]))
        self.assertEqual("DISCARDED_ITEM_NOT_FOUND", self.request("POST", restore, {
            "request_id": "restore-again", "expected_state_version": version + 2}, 404)["error"]["code"])
        inventory = self.request("GET", f"/api/saves/{self.save_id}/inventory")
        self.assertIn("item.rag", {item["id"] for item in inventory["items"]})
        self.assertEqual([], inventory["discarded"])
        turn_id = self.request("GET", f"/api/saves/{self.save_id}/story")["latest_turn"]["id"]
        self.provider.responses.append(gm_response("reshape"))
        job = self.request("POST", f"/api/saves/{self.save_id}/turns/{turn_id}/reshape",
                           {"request_id": "restore-reshape", "expected_state_version": version + 2,
                            "guidance": "换个说法"}, 202)
        self.assertEqual("succeeded", self.wait_job(self.save_id, job["id"])["status"])
        self.assertIn("item.rag", json.loads(self.provider.messages[-1][1]["content"])["authoritative_state"]["inventory"])
        self.assertIn("item.rag", self.inventory_ids())
        self.assert_round_trip()

    def test_inventory_cleanup_discards_what_the_model_names_but_keeps_gear_and_rewards(self):
        self.play("opening", "tidy-opening", 0, guidance="")
        self.seed_inventory()
        path = f"/api/saves/{self.save_id}/inventory-curations"
        # Two answers naming an item that is not there fail the job, like any other model job.
        bad = {"schema_version": "inventory-curation/1",
               "remove": [{"item_id": "item.ghost", "category": "useless", "reason": "不存在"}]}
        self.provider.responses.extend([bad, bad])
        job = self.request("POST", path, {"request_id": "tidy-bad", "expected_state_version": 1}, 202)
        failed = self.wait_job(self.save_id, job["id"])
        self.assertEqual(("failed", "MODEL_OUTPUT_FORMAT"), (failed["status"], failed["error"]["code"]))
        self.assertEqual(5, len(self.inventory_ids()))
        self.provider.responses.append({"schema_version": "inventory-curation/1", "remove": [
            {"item_id": "item.ticket", "category": "obsolete", "reason": "旅程已结束"},
            {"item_id": "item.sword", "category": "useless", "reason": "误判"},
            {"item_id": "regional.reward.lilia_soul_necklace", "category": "obsolete", "reason": "误判"}]})
        job = self.request("POST", path, {"request_id": "tidy-ok", "expected_state_version": 1}, 202)
        done = self.wait_job(self.save_id, job["id"])
        self.assertEqual("succeeded", done["status"])
        self.assertEqual([{"item_id": "item.ticket", "name": "过期的车票", "quantity": 1, "category": "obsolete",
                           "reason": "旅程已结束"}], done["result"]["removed"])
        self.assertEqual({"item.rag", "item.sword", "item.potion", "regional.reward.lilia_soul_necklace"},
                         self.inventory_ids())
        discarded = self.request("GET", f"/api/saves/{self.save_id}/inventory")["discarded"]
        self.assertEqual([("item.ticket", "cleanup", "旅程已结束")],
                         [(item["id"], item["discarded_by"], item["discard_reason"]) for item in discarded])
        view = self.request("GET", f"/api/saves/{self.save_id}/story")
        self.assertEqual(2, view["state"]["state_version"])
        system, dynamic = self.provider.messages[-1][0]["content"], json.loads(self.provider.messages[-1][1]["content"])
        self.assertIn("RUNTIME_INVENTORY_CURATION_POLICY_JSON", system)
        self.assertIn("inventory-curation-policy/1", system)
        self.assertIn("item.ticket", dynamic["authoritative_state"]["inventory"])
        self.assert_round_trip()

    def test_inventory_cleanup_and_story_turns_wait_for_each_other(self):
        self.play("opening", "tidy-wait-opening", 0, guidance="")
        self.seed_inventory()
        story = self.server.app_context.story
        job, created = story.create_inventory_curation_job(self.save_id, {"request_id": "tidy-wait",
                                                                          "expected_state_version": 1})
        self.assertTrue(created)  # left queued: nothing schedules it
        view = self.request("GET", f"/api/saves/{self.save_id}/story")
        self.assertEqual((job["id"], "inventory_curation", False),
                         (view["active_memory_job"]["id"], view["active_memory_job"]["type"], view["can_act"]))
        for method, path, body in (
                ("POST", "turns", {"request_id": "tidy-turn", "expected_state_version": 1, "action": "继续",
                                   "option_id": None}),
                ("POST", "inventory/item.rag/discard", {"request_id": "tidy-discard", "expected_state_version": 1}),
                ("POST", "memory-curations", {"request_id": "tidy-memory", "expected_state_version": 1}),
                ("POST", "inventory-curations", {"request_id": "tidy-second", "expected_state_version": 1})):
            with self.subTest(path=path):
                self.assertEqual("INVENTORY_CURATION_ACTIVE", self.request(
                    method, f"/api/saves/{self.save_id}/{path}", body, 409)["error"]["code"])

    def test_scene_image_can_draw_an_earlier_turn(self):
        self.play("opening", "image-opening", 0, guidance="")
        self.play("turn", "image-turn", 1, [self.memory_candidate("外海商船上藏着走私货", "打听到三条消息")],
                  action="登上商船", option_id=None)
        turns = self.request("GET", f"/api/saves/{self.save_id}/turns")["items"]
        first, latest = turns[0], turns[-1]
        settings = self.request("GET", "/api/settings")
        self.request("PUT", "/api/settings/image-model", {
            "request_id": "image-settings", "expected_revision": settings["revision"],
            "base_url": "https://api.openai.com/v1", "model": "gpt-image-2.5-sunburst",
            "timeout_seconds": 30, "api_key": "image-key"})
        self.provider.generate_image_prompt = lambda *args: "旅人站在学院门口"
        path = f"/api/saves/{self.save_id}/image-session"
        # The latest turn can still change, so a stale state version is refused for it.
        stale = self.request("POST", path, {"request_id": "image-stale", "source_turn_id": latest["id"],
                                            "expected_state_version": 0}, 409)
        self.assertEqual("STATE_VERSION_CONFLICT", stale["error"]["code"])
        # An earlier turn cannot change, so it is drawn whatever the current version is.
        session = self.request("POST", path, {"request_id": "image-earlier", "source_turn_id": first["id"],
                                              "expected_state_version": 0}, 202)
        self.assertEqual({"sequence": first["sequence"], "title": first["title"]}, session["source_turn"])
        with self.server.app_context.database.connect() as connection:
            frozen = json.loads(connection.execute(
                "SELECT frozen_context_json FROM image_sessions WHERE id=?", (session["id"],)).fetchone()[0])
        self.assertEqual(first["id"], frozen["turn"]["id"])
        self.assertEqual([first["id"]], [item["id"] for item in frozen["recent_full_turns"] + frozen["early_summaries"]])
        self.assertEqual(first["id"], frozen["state"]["current_turn_id"])  # the state right after that turn
        self.assertEqual([], frozen["memories"])  # the later turn's memory is not part of this scene

    def quest_proposal(self, operation, status, quest_id=None, name=None, action_evidence=""):
        return {"operation": operation, "quest_id": quest_id, "name": name,
                "description": f"{name}的说明" if name else None, "status": status, "progress": "等待答复",
                "objectives": [], "quest_kind": "regular", "target_rank": None,
                "action_evidence": action_evidence, "necessary_nodes": [], "terminal_cause": "none",
                "reason": "委托", "evidence": "打听到三条消息"}

    def test_player_can_dismiss_quests_and_finished_quests_leave_the_context(self):
        opening = gm_response("opening")
        opening["narrative"]["body"] = "旅人在学院里打听到三条消息。"
        opening["proposals"]["quests"] = [self.quest_proposal("create", "offered", name="护送商船"),
                                          self.quest_proposal("create", "offered", name="寻找失物")]
        self.provider.responses.append(opening)
        job = self.request("POST", f"/api/saves/{self.save_id}/story/opening",
                           {"request_id": "quest-opening", "expected_state_version": 0, "guidance": ""}, 202)
        self.assertEqual("succeeded", self.wait_job(self.save_id, job["id"])["status"])
        ids = {quest["name"]: quest["id"] for quest in self.request("GET", f"/api/saves/{self.save_id}/quests")["offered"]}
        convoy, lost = ids["护送商船"], ids["寻找失物"]
        turn = gm_response("turn")
        turn["narrative"]["body"] = "旅人在学院里打听到三条消息。"
        turn["proposals"]["quests"] = [self.quest_proposal("transition", "active", quest_id=lost,
                                                            action_evidence="这个委托我接了")]
        self.provider.responses.append(turn)
        job = self.request("POST", f"/api/saves/{self.save_id}/turns", {"request_id": "quest-turn",
            "expected_state_version": 1, "action": "这个委托我接了，马上出发", "option_id": None}, 202)
        self.assertEqual("succeeded", self.wait_job(self.save_id, job["id"])["status"])
        # The GM is told when an unanswered offer may be ended.
        system = self.provider.messages[-1][0]["content"]
        self.assertIn(json.dumps("拿不准时保留")[1:-1], system)
        self.assertIn("external_failure", system)

        path = lambda quest_id: f"/api/saves/{self.save_id}/quests/{quest_id}/dismiss"
        body = {"request_id": "dismiss-convoy", "expected_state_version": 2}
        result = self.request("POST", path(convoy), body)
        self.assertEqual(("declined", 3), (result["status"], result["state_version"]))  # unanswered offer
        self.assertEqual(result, self.request("POST", path(convoy), body))  # the same request replays
        self.assertEqual("QUEST_NOT_DISMISSABLE", self.request("POST", path(convoy), {
            "request_id": "dismiss-again", "expected_state_version": 3}, 409)["error"]["code"])
        self.assertEqual("QUEST_NOT_FOUND", self.request("POST", path("quest.missing"), {
            "request_id": "dismiss-missing", "expected_state_version": 3}, 404)["error"]["code"])
        self.assertEqual("QUEST_NOT_DISMISSABLE", self.request("POST", path(lost), {
            "request_id": "dismiss-lost", "expected_state_version": 3}, 409)["error"]["code"])  # a taken quest
        quests = self.request("GET", f"/api/saves/{self.save_id}/quests")
        self.assertEqual(([lost], []), ([item["id"] for item in quests["active"]], quests["offered"]))
        self.assertEqual({convoy: True}, {item["id"]: item["dismissed_by_player"] for item in quests["finished"]})

        # Reshaping the last turn rewinds to before it, but the dismissal stays; finished quests are
        # not sent to the GM.
        turn_id = self.request("GET", f"/api/saves/{self.save_id}/story")["latest_turn"]["id"]
        self.provider.responses.append(gm_response("reshape"))
        job = self.request("POST", f"/api/saves/{self.save_id}/turns/{turn_id}/reshape",
                           {"request_id": "quest-reshape", "expected_state_version": 3, "guidance": "换个说法"}, 202)
        self.assertEqual("succeeded", self.wait_job(self.save_id, job["id"])["status"])
        self.assertEqual([lost], list(json.loads(self.provider.messages[-1][1]["content"])["authoritative_state"]["quests"]))
        state = self.request("GET", f"/api/saves/{self.save_id}/story")["state"]
        self.assertEqual({convoy: ("declined", True), lost: ("offered", False)},
                         {key: (value["status"], value.get("dismissed_by_player", False)) for key, value in state["quests"].items()})

    def test_quest_panel_lists_offered_and_finished_quests(self):
        quests = self.request("GET", f"/api/saves/{self.save_id}/quests")
        self.assertEqual({"active", "offered", "finished", "world", "state_version"}, set(quests))

    def test_world_quests_show_trigger_context_and_ending(self):
        world = self.request("GET", f"/api/saves/{self.save_id}/quests")["world"]
        self.assertEqual(6, len(world))
        academy = next(item for item in world if item["id"] == "regional_main.grand_academy_first_day")
        self.assertEqual(("untriggered", False, None), (academy["status"], academy["in_context"], academy["ending"]))
        self.assertEqual("玩家明确以入学为目的前往学院。", academy["trigger"])
        self.assertEqual(["grand_academy.central_plaza"], [item["id"] for item in academy["trigger_locations"]])
        self.assertIn("中央广场", academy["trigger_locations"][0]["name"])
        # Standing at the trigger location puts the quest in the GM context; an ended quest shows the
        # summary of the turn that ended it.
        store = self.server.app_context.database
        with store.connect() as connection:
            state = json.loads(connection.execute("SELECT state_json FROM story_states WHERE save_id=?",
                                                  (self.save_id,)).fetchone()[0])
            state["location"]["id"] = "grand_academy.central_plaza"
            state["regional_quests"]["regional_main.lost_tidevoice"]["status"] = "completed"
            connection.execute("UPDATE story_states SET state_json=? WHERE save_id=?",
                               (json.dumps(state, ensure_ascii=False), self.save_id))
        self.seed_turns(1)
        with store.connect() as connection:
            connection.execute("INSERT INTO journals VALUES(?,?,?,?,?,?,?,?,?,?)", (
                "seed-turn-1", self.save_id, 1, "潮音", "露米娅在港口重新唱响潮音。", "selavia_port", "傍晚",
                json.dumps([{"kind": "quest", "key": "regional_main.lost_tidevoice", "old": "active",
                             "new": "completed", "reason": "完成"}]), 0, "2026-10-18T00:00:00+00:00"))
        world = {item["id"]: item for item in self.request("GET", f"/api/saves/{self.save_id}/quests")["world"]}
        academy = world["regional_main.grand_academy_first_day"]
        self.assertEqual((True, "location_matched"), (academy["in_context"], academy["context_reason"]))
        lost = world["regional_main.lost_tidevoice"]
        self.assertEqual((False, "露米娅在港口重新唱响潮音。"), (lost["in_context"], lost["ending"]["summary"]))

    def test_player_can_delete_a_bond_and_it_stays_deleted(self):
        opening = gm_response("opening")
        opening["narrative"]["body"] = "旅人初遇名为诺兰的旅者，诺兰决定同行。"
        opening["scene"]["new_npcs"] = [{"ref": "npc:new:1", "name": "诺兰", "description": "旅行者", "reason": "初次相遇"}]
        opening["proposals"]["bonds"] = [{"operation": "create_or_join", "npc_id": None, "npc_ref": "npc:new:1",
            "npc_name": "诺兰", "delta": 5, "relation_type": "companion", "impact": "minor",
            "admission": "likely_recurring", "reason": "同行", "evidence": "诺兰决定同行"}]
        self.provider.responses.append(opening)
        job = self.request("POST", f"/api/saves/{self.save_id}/story/opening",
                           {"request_id": "bond-opening", "expected_state_version": 0, "guidance": ""}, 202)
        self.assertEqual("succeeded", self.wait_job(self.save_id, job["id"])["status"])
        self.provider.responses.append(gm_response("turn"))
        job = self.request("POST", f"/api/saves/{self.save_id}/turns", {"request_id": "bond-turn",
            "expected_state_version": 1, "action": "继续前进", "option_id": None}, 202)
        self.assertEqual("succeeded", self.wait_job(self.save_id, job["id"])["status"])
        npc_id = next(iter(self.request("GET", f"/api/saves/{self.save_id}/bonds")["items"]))["npc_id"]

        path = lambda key: f"/api/saves/{self.save_id}/bonds/{key}/delete"
        body = {"request_id": "delete-bond", "expected_state_version": 2}
        result = self.request("POST", path(npc_id), body)
        self.assertEqual((3, True), (result["state_version"], result["removed"]))
        self.assertEqual(result, self.request("POST", path(npc_id), body))  # the same request replays
        self.assertEqual("BOND_NOT_FOUND", self.request("POST", path(npc_id), {
            "request_id": "delete-again", "expected_state_version": 3}, 404)["error"]["code"])
        self.assertEqual([], self.request("GET", f"/api/saves/{self.save_id}/bonds")["items"])
        state = self.request("GET", f"/api/saves/{self.save_id}/story")["state"]
        self.assertIn(npc_id, state["npcs"])  # the person stays in the world

        # Reshaping the last turn rewinds to before it, but the bond stays deleted and is not sent to the GM.
        turn_id = self.request("GET", f"/api/saves/{self.save_id}/story")["latest_turn"]["id"]
        self.provider.responses.append(gm_response("reshape"))
        job = self.request("POST", f"/api/saves/{self.save_id}/turns/{turn_id}/reshape",
                           {"request_id": "bond-reshape", "expected_state_version": 3, "guidance": "换个说法"}, 202)
        self.assertEqual("succeeded", self.wait_job(self.save_id, job["id"])["status"])
        self.assertEqual({}, json.loads(self.provider.messages[-1][1]["content"])["authoritative_state"]["bonds"])
        self.assertEqual({}, self.request("GET", f"/api/saves/{self.save_id}/story")["state"]["bonds"])

    def test_failed_automatic_arc_is_retried_and_reported_after_three_failures(self):
        self.seed_turns(35)
        for attempt in range(3):
            self.server.app_context.provider.responses.append(
                ProviderError("MODEL_SERVICE_ERROR", f"服务暂时不可用{attempt}"))
            self.assertEqual("failed", self.run_automatic_arc()["status"])
        failures = self.request("GET", f"/api/saves/{self.save_id}/memory")["arc_failures"]
        self.assertEqual((3, 1, 25), (failures["count"], failures["start_sequence"], failures["end_sequence"]))
        self.assertIn("服务暂时不可用2", failures["message"])
        self.assertEqual("succeeded", self.run_automatic_arc()["status"])
        self.assertIsNone(self.request("GET", f"/api/saves/{self.save_id}/memory")["arc_failures"])

    def test_four_current_arcs_merge_the_earliest_three(self):
        self.seed_turns(110)
        self.assertEqual("succeeded", self.run_automatic_arc()["status"])
        current = self.wait_for_arcs(2, [(1, 75, 2), (76, 100, 1)])
        self.assertEqual([(1, 75, 2), (76, 100, 1)],
                         [(arc["start_sequence"], arc["end_sequence"], arc["level"]) for arc in current])


if __name__ == "__main__":
    unittest.main()
