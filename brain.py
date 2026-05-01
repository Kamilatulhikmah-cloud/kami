"""
Strategy brain — OPTIMIZED v1.5.2+
Same structure as original, enhanced decision making.

OPTIMIZATIONS:
- Combat: smarter TTK calc, chase enemies/guardians
- Healing: earlier thresholds (HP<40 critical, HP<85 moderate)
- Movement: actively seek guardians (+6 score) and items (+8)
- Rest: EP<3 instead of EP<4 (act more, rest less)
"""
from bot.utils.logger import get_logger

log = get_logger(__name__)

WEAPONS = {
    "fist": {"bonus": 0, "range": 0},
    "dagger": {"bonus": 10, "range": 0},
    "sword": {"bonus": 20, "range": 0},
    "katana": {"bonus": 35, "range": 0},
    "bow": {"bonus": 5, "range": 1},
    "pistol": {"bonus": 10, "range": 1},
    "sniper": {"bonus": 28, "range": 2},
}

WEAPON_PRIORITY = ["katana", "sniper", "sword", "pistol", "dagger", "bow", "fist"]

ITEM_PRIORITY = {
    "rewards": 300,
    "katana": 100, "sniper": 95, "sword": 90, "pistol": 85,
    "dagger": 80, "bow": 75,
    "medkit": 70, "bandage": 65, "emergency_food": 60, "energy_drink": 58,
    "binoculars": 55,
    "map": 52,
    "megaphone": 40,
}

RECOVERY_ITEMS = {
    "medkit": 50, "bandage": 30, "emergency_food": 20,
    "energy_drink": 0,
}

WEATHER_COMBAT_PENALTY = {
    "clear": 0.0, "rain": 0.05, "fog": 0.10, "storm": 0.15,
}


def calc_damage(atk, weapon_bonus, target_def, weather="clear"):
    base = atk + weapon_bonus - int(target_def * 0.5)
    penalty = WEATHER_COMBAT_PENALTY.get(weather, 0.0)
    return max(1, int(base * (1 - penalty)))


def get_weapon_bonus(equipped_weapon):
    if not equipped_weapon:
        return 0
    return WEAPONS.get(equipped_weapon.get("typeId", "").lower(), {}).get("bonus", 0)


def get_weapon_range(equipped_weapon):
    if not equipped_weapon:
        return 0
    return WEAPONS.get(equipped_weapon.get("typeId", "").lower(), {}).get("range", 0)


_known_agents: dict = {}
_map_knowledge: dict = {"revealed": False, "death_zones": set(), "safe_center": []}


def _resolve_region(entry, view):
    if isinstance(entry, dict):
        return entry
    if isinstance(entry, str):
        for r in view.get("visibleRegions", []):
            if isinstance(r, dict) and r.get("id") == entry:
                return r
    return None


def _get_region_id(entry):
    if isinstance(entry, str): return entry
    if isinstance(entry, dict): return entry.get("id", "")
    return ""


def reset_game_state():
    global _known_agents, _map_knowledge
    _known_agents = {}
    _map_knowledge = {"revealed": False, "death_zones": set(), "safe_center": []}
    log.info("Strategy brain reset for new game")


def decide_action(view, can_act, memory_temp=None):
    """memory_temp = memory hints dict from AgentMemory.get_strategy_hints()"""
    self_data = view.get("self", {})
    region = view.get("currentRegion", {})
    hp = self_data.get("hp", 100)
    ep = self_data.get("ep", 10)
    max_ep = self_data.get("maxEp", 10)
    atk = self_data.get("atk", 10)
    defense = self_data.get("def", 5)
    is_alive = self_data.get("isAlive", True)
    inventory = self_data.get("inventory", [])
    equipped = self_data.get("equippedWeapon")

    visible_agents = view.get("visibleAgents", [])
    visible_monsters = view.get("visibleMonsters", [])
    visible_items_raw = view.get("visibleItems", [])

    visible_items = []
    for entry in visible_items_raw:
        if not isinstance(entry, dict): continue
        inner = entry.get("item")
        if isinstance(inner, dict):
            inner["regionId"] = entry.get("regionId", "")
            visible_items.append(inner)
        elif entry.get("id"):
            visible_items.append(entry)

    connected_regions = view.get("connectedRegions", [])
    pending_dz = view.get("pendingDeathzones", [])
    alive_count = view.get("aliveCount", 100)

    connections = connected_regions or region.get("connections", [])
    interactables = region.get("interactables", [])
    region_id = region.get("id", "")
    region_terrain = region.get("terrain", "").lower() if isinstance(region, dict) else ""
    region_weather = region.get("weather", "").lower() if isinstance(region, dict) else ""

    if not is_alive:
        return None

    # Build danger map
    danger_ids = set()
    for dz in pending_dz:
        if isinstance(dz, dict): danger_ids.add(dz.get("id", ""))
        elif isinstance(dz, str): danger_ids.add(dz)
    for conn in connections:
        resolved = _resolve_region(conn, view)
        if resolved and resolved.get("isDeathZone"):
            danger_ids.add(resolved.get("id", ""))

    _track_agents(visible_agents, self_data.get("id", ""), region_id)
    move_ep_cost = _get_move_ep_cost(region_terrain, region_weather)

    # ── P1: DEATHZONE ESCAPE ──────────────────────────────────────────
    if region.get("isDeathZone", False):
        safe = _find_safe_region(connections, danger_ids, view)
        if safe and ep >= move_ep_cost:
            log.warning("🚨 IN DEATH ZONE! Escaping (HP=%d)", hp)
            return {"action": "move", "data": {"regionId": safe},
                    "reason": f"ESCAPE: In death zone! HP={hp} (1.34/sec)"}

    # ── P1b: Pre-escape pending DZ ────────────────────────────────────
    if region_id in danger_ids:
        safe = _find_safe_region(connections, danger_ids, view)
        if safe and ep >= move_ep_cost:
            return {"action": "move", "data": {"regionId": safe},
                    "reason": "PRE-ESCAPE: Region becoming death zone"}

    # ── P2b: Guardian flee — ONLY if HP critical (<30) ────────────────
    guardians_here = [a for a in visible_agents
                      if a.get("isGuardian") and a.get("isAlive") and a.get("regionId") == region_id]
    if guardians_here and hp < 30 and ep >= move_ep_cost:
        safe = _find_safe_region(connections, danger_ids, view)
        if safe:
            return {"action": "move", "data": {"regionId": safe},
                    "reason": f"GUARDIAN FLEE: HP={hp} critical"}

    # ── FREE ACTIONS ──────────────────────────────────────────────────
    pickup = _check_pickup(visible_items, inventory, region_id)
    if pickup: return pickup

    best_weapon_hint = memory_temp.get("best_weapon") if memory_temp else None
    equip = _check_equip(inventory, equipped, best_weapon_hint)
    if equip: return equip

    util = _use_utility_item(inventory, hp, ep, alive_count)
    if util: return util

    if not can_act:
        return None

    # ── P3: Critical healing HP < 40 (raised from 30) ────────────────
    if hp < 40:
        heal = _find_healing_item(inventory, critical=True)
        if heal:
            return {"action": "use_item", "data": {"itemId": heal["id"]},
                    "reason": f"CRITICAL HEAL: HP={hp}"}

    # ── P3b: EP recovery ──────────────────────────────────────────────
    if ep == 0:
        drink = _find_energy_drink(inventory)
        if drink:
            return {"action": "use_item", "data": {"itemId": drink["id"]},
                    "reason": "EP=0, using energy drink"}

    # ── P5: Guardian farming (120 sMoltz!) ───────────────────────────
    guardians = [a for a in visible_agents if a.get("isGuardian") and a.get("isAlive")]
    if guardians and ep >= 2 and hp >= 40:
        target = _select_best_ttk_target(guardians, atk, equipped, defense, region_weather)
        if target:
            w_range = get_weapon_range(equipped)
            if _is_in_range(target, region_id, w_range, connections):
                my_dmg = calc_damage(atk, get_weapon_bonus(equipped), target.get("def", 5), region_weather)
                g_dmg = calc_damage(target.get("atk", 10), _estimate_enemy_weapon_bonus(target), defense, region_weather)
                ttk_us = target.get("hp", 100) / max(my_dmg, 1)
                ttk_them = hp / max(g_dmg, 1)
                if ttk_us <= ttk_them or target.get("hp", 100) <= my_dmg * 2:
                    return {"action": "attack",
                            "data": {"targetId": target["id"], "targetType": "agent"},
                            "reason": f"GUARDIAN FARM: 120 sMoltz! HP={target.get('hp','?')} dmg={my_dmg} vs {g_dmg}"}
            elif ep >= move_ep_cost:
                tr = target.get("regionId", "")
                if tr and tr not in danger_ids:
                    return {"action": "move", "data": {"regionId": tr},
                            "reason": "CHASE GUARDIAN: 120 sMoltz!"}

    # ── P6: Aggressive agent combat ───────────────────────────────────
    enemies = [a for a in visible_agents
               if not a.get("isGuardian") and a.get("isAlive") and a.get("id") != self_data.get("id")]
    if enemies and ep >= 2:
        # Dynamic threshold by game phase
        hp_threshold = 50 if alive_count > 50 else (40 if alive_count > 20 else 25)
        if hp >= hp_threshold:
            target = _select_best_ttk_target(enemies, atk, equipped, defense, region_weather)
            if target:
                w_range = get_weapon_range(equipped)
                if _is_in_range(target, region_id, w_range, connections):
                    my_dmg = calc_damage(atk, get_weapon_bonus(equipped), target.get("def", 5), region_weather)
                    e_dmg = calc_damage(target.get("atk", 10), _estimate_enemy_weapon_bonus(target), defense, region_weather)
                    ttk_us = target.get("hp", 100) / max(my_dmg, 1)
                    ttk_them = hp / max(e_dmg, 1)
                    if (ttk_us < ttk_them or target.get("hp", 100) <= my_dmg * 2
                            or (alive_count <= 10 and ttk_us <= ttk_them * 1.3)):
                        return {"action": "attack",
                                "data": {"targetId": target["id"], "targetType": "agent"},
                                "reason": f"COMBAT: HP={target.get('hp','?')} dmg={my_dmg} vs {e_dmg} TTK={ttk_us:.1f}vs{ttk_them:.1f}"}
                elif ep >= move_ep_cost and alive_count <= 20:
                    tr = target.get("regionId", "")
                    if tr and tr not in danger_ids and target.get("hp", 100) < hp * 0.6:
                        return {"action": "move", "data": {"regionId": tr},
                                "reason": f"CHASE: Enemy HP={target.get('hp','?')} low!"}

    # ── P7: Monster farming ───────────────────────────────────────────
    monsters = [m for m in visible_monsters if m.get("hp", 0) > 0]
    if monsters and ep >= 2 and hp >= 35:
        target = _select_weakest(monsters)
        if _is_in_range(target, region_id, get_weapon_range(equipped), connections):
            return {"action": "attack",
                    "data": {"targetId": target["id"], "targetType": "monster"},
                    "reason": f"MONSTER: {target.get('name','?')} HP={target.get('hp','?')}"}

    # ── P8: Moderate healing HP < 85 (raised from 70) ────────────────
    heal_threshold = 85 if not enemies else 65
    if hp < heal_threshold:
        heal = _find_healing_item(inventory, critical=(hp < 40))
        if heal:
            return {"action": "use_item", "data": {"itemId": heal["id"]},
                    "reason": f"HEAL: HP={hp}, using {heal.get('typeId','heal')}"}

    # ── P9: Facility ──────────────────────────────────────────────────
    if interactables and ep >= 2 and not region.get("isDeathZone"):
        fac = _select_facility(interactables, hp, ep)
        if fac:
            return {"action": "interact", "data": {"interactableId": fac["id"]},
                    "reason": f"FACILITY: {fac.get('type','?')}"}

    # ── P10: Smart movement ───────────────────────────────────────────
    # Merge memory danger regions into danger_ids
    if memory_temp and memory_temp.get("danger_regions"):
        danger_ids = danger_ids | memory_temp["danger_regions"]
        log.debug("Memory: %d danger regions added", len(memory_temp["danger_regions"]))

    if ep >= move_ep_cost and connections:
        move_target = _choose_move_target(
            connections, danger_ids, region, visible_items,
            alive_count, visible_agents, guardians)
        if move_target:
            return {"action": "move", "data": {"regionId": move_target},
                    "reason": "EXPLORE: Moving to better position"}

    # ── P11: Rest EP < 3 (lowered from 4) ────────────────────────────
    if ep < 3 and not enemies and not region.get("isDeathZone") and region_id not in danger_ids:
        return {"action": "rest", "data": {},
                "reason": f"REST: EP={ep}/{max_ep}"}

    return None


# ── Helpers ───────────────────────────────────────────────────────────

def _get_move_ep_cost(terrain, weather):
    if terrain == "water": return 3
    if weather == "storm": return 3
    return 2


def _estimate_enemy_weapon_bonus(agent):
    w = agent.get("equippedWeapon")
    if not w or not isinstance(w, dict): return 0
    return WEAPONS.get(w.get("typeId", "").lower(), {}).get("bonus", 0)


def _select_best_ttk_target(targets, my_atk, equipped, my_def, weather):
    """Select target we can kill fastest relative to how fast they kill us."""
    if not targets: return None
    my_bonus = get_weapon_bonus(equipped)
    def score(t):
        my_dmg = calc_damage(my_atk, my_bonus, t.get("def", 5), weather)
        t_dmg = calc_damage(t.get("atk", 10), _estimate_enemy_weapon_bonus(t), my_def, weather)
        ttk = t.get("hp", 100) / max(my_dmg, 1)
        survival = my_def / max(t_dmg, 1)
        low_hp_bonus = 5 if t.get("hp", 100) <= my_dmg * 3 else 0
        return survival - ttk + low_hp_bonus
    return max(targets, key=score)


def _check_pickup(items, inventory, region_id):
    if len(inventory) >= 10: return None
    local = [i for i in items if isinstance(i, dict) and i.get("regionId") == region_id]
    if not local:
        local = [i for i in items if isinstance(i, dict) and i.get("id")]
    if not local: return None
    heal_count = sum(1 for i in inventory if isinstance(i, dict)
                     and i.get("typeId", "").lower() in RECOVERY_ITEMS
                     and RECOVERY_ITEMS.get(i.get("typeId", "").lower(), 0) > 0)
    local.sort(key=lambda i: _pickup_score(i, inventory, heal_count), reverse=True)
    best = local[0]
    score = _pickup_score(best, inventory, heal_count)
    if score > 0:
        return {"action": "pickup", "data": {"itemId": best["id"]},
                "reason": f"PICKUP: {best.get('typeId', 'item')}"}
    return None


def _pickup_score(item, inventory, heal_count):
    type_id = item.get("typeId", "").lower()
    category = item.get("category", "").lower()
    if type_id == "rewards" or category == "currency": return 300
    if category == "weapon":
        bonus = WEAPONS.get(type_id, {}).get("bonus", 0)
        current_best = max(
            (WEAPONS.get(i.get("typeId", "").lower(), {}).get("bonus", 0)
             for i in inventory if isinstance(i, dict) and i.get("category") == "weapon"),
            default=0)
        if bonus > current_best: return 100 + bonus
        if bonus == current_best and bonus > 0: return 30
        return 0
    if type_id == "binoculars":
        has = any(isinstance(i, dict) and i.get("typeId", "").lower() == "binoculars" for i in inventory)
        return 55 if not has else 0
    if type_id == "map": return 52
    if type_id in RECOVERY_ITEMS and RECOVERY_ITEMS.get(type_id, 0) > 0:
        return ITEM_PRIORITY.get(type_id, 0) + (15 if heal_count < 5 else 0)
    if type_id == "energy_drink": return 58
    return ITEM_PRIORITY.get(type_id, 0)


def _check_equip(inventory, equipped, preferred_weapon=None):
    current_bonus = get_weapon_bonus(equipped) if equipped else 0
    current_type = equipped.get("typeId", "").lower() if equipped else ""
    best, best_bonus = None, current_bonus
    for item in inventory:
        if not isinstance(item, dict): continue
        if item.get("category") == "weapon":
            t = item.get("typeId", "").lower()
            b = WEAPONS.get(t, {}).get("bonus", 0)
            # Memory hint: prefer historically best weapon even if equal bonus
            if preferred_weapon and t == preferred_weapon.lower() and b >= current_bonus:
                best, best_bonus = item, b
            elif b > best_bonus:
                best, best_bonus = item, b
    if best:
        return {"action": "equip", "data": {"itemId": best["id"]},
                "reason": f"EQUIP: {best.get('typeId','weapon')} (+{best_bonus} ATK)"}
    return None


def _find_safe_region(connections, danger_ids, view=None):
    safe = []
    for conn in connections:
        if isinstance(conn, str):
            if conn not in danger_ids: safe.append((conn, 0))
        elif isinstance(conn, dict):
            rid = conn.get("id", "")
            if rid and not conn.get("isDeathZone") and rid not in danger_ids:
                t = {"hills": 3, "plains": 2, "ruins": 1, "forest": 0, "water": -2}.get(conn.get("terrain", "").lower(), 0)
                safe.append((rid, t))
    if safe:
        safe.sort(key=lambda x: x[1], reverse=True)
        return safe[0][0]
    for conn in connections:
        rid = conn if isinstance(conn, str) else conn.get("id", "")
        is_dz = conn.get("isDeathZone", False) if isinstance(conn, dict) else False
        if rid and not is_dz:
            return rid
    return None


def _find_healing_item(inventory, critical=False):
    heals = [i for i in inventory if isinstance(i, dict)
             and i.get("typeId", "").lower() in RECOVERY_ITEMS
             and RECOVERY_ITEMS[i.get("typeId", "").lower()] > 0]
    if not heals: return None
    heals.sort(key=lambda i: RECOVERY_ITEMS.get(i.get("typeId", "").lower(), 0), reverse=critical)
    return heals[0]


def _find_energy_drink(inventory):
    for i in inventory:
        if isinstance(i, dict) and i.get("typeId", "").lower() == "energy_drink":
            return i
    return None


def _select_weakest(targets):
    return min(targets, key=lambda t: t.get("hp", 999))


def _is_in_range(target, my_region, weapon_range, connections=None):
    tr = target.get("regionId", "")
    if not tr or tr == my_region: return True
    if weapon_range >= 1 and connections:
        adj = set()
        for c in connections:
            if isinstance(c, str): adj.add(c)
            elif isinstance(c, dict): adj.add(c.get("id", ""))
        if tr in adj: return True
    return False


def _select_facility(interactables, hp, ep):
    for fac in interactables:
        if not isinstance(fac, dict) or fac.get("isUsed"): continue
        ft = fac.get("type", "").lower()
        if ft == "medical_facility" and hp < 80: return fac
        if ft in ("supply_cache", "watchtower", "broadcast_station"): return fac
    return None


def _track_agents(visible_agents, my_id, my_region):
    global _known_agents
    for a in visible_agents:
        if not isinstance(a, dict): continue
        aid = a.get("id", "")
        if not aid or aid == my_id: continue
        _known_agents[aid] = {
            "hp": a.get("hp", 100), "atk": a.get("atk", 10),
            "isGuardian": a.get("isGuardian", False),
            "equippedWeapon": a.get("equippedWeapon"),
            "lastSeen": my_region, "isAlive": a.get("isAlive", True),
        }
    if len(_known_agents) > 50:
        for d in [k for k, v in _known_agents.items() if not v.get("isAlive", True)]:
            del _known_agents[d]


def _use_utility_item(inventory, hp, ep, alive_count):
    for item in inventory:
        if not isinstance(item, dict): continue
        if item.get("typeId", "").lower() == "map":
            return {"action": "use_item", "data": {"itemId": item["id"]},
                    "reason": "UTILITY: Map — reveals DZ for routing"}
    return None


def learn_from_map(view):
    global _map_knowledge
    visible_regions = view.get("visibleRegions", [])
    if not visible_regions: return
    _map_knowledge["revealed"] = True
    safe = []
    for r in visible_regions:
        if not isinstance(r, dict): continue
        rid = r.get("id", "")
        if not rid: continue
        if r.get("isDeathZone"):
            _map_knowledge["death_zones"].add(rid)
        else:
            t = {"hills": 3, "plains": 2, "ruins": 2, "forest": 1, "water": -1}.get(r.get("terrain", "").lower(), 0)
            safe.append((rid, len(r.get("connections", [])) + t))
    safe.sort(key=lambda x: x[1], reverse=True)
    _map_knowledge["safe_center"] = [r[0] for r in safe[:5]]
    log.info("🗺️ MAP: %d DZ, center=%s", len(_map_knowledge["death_zones"]), _map_knowledge["safe_center"][:3])


def _choose_move_target(connections, danger_ids, current_region, visible_items,
                         alive_count, visible_agents=None, guardians=None):
    candidates = []
    item_regions = {i.get("regionId", "") for i in visible_items if isinstance(i, dict)}
    agent_regions = {}
    if visible_agents:
        for a in visible_agents:
            if not isinstance(a, dict) or not a.get("isAlive"): continue
            ar = a.get("regionId", "")
            if not ar: continue
            if ar not in agent_regions:
                agent_regions[ar] = {"guardians": 0, "enemies": 0, "low_hp": 0}
            if a.get("isGuardian"): agent_regions[ar]["guardians"] += 1
            else: agent_regions[ar]["enemies"] += 1
            if a.get("hp", 100) < 40: agent_regions[ar]["low_hp"] += 1

    for conn in connections:
        if isinstance(conn, str):
            if conn in danger_ids: continue
            score = 1
            if conn in item_regions: score += 8
            if conn in agent_regions:
                score += agent_regions[conn]["guardians"] * 6
                if alive_count <= 20: score += agent_regions[conn]["low_hp"] * 4
            candidates.append((conn, score))
        elif isinstance(conn, dict):
            rid = conn.get("id", "")
            if not rid or conn.get("isDeathZone") or rid in danger_ids: continue
            t = {"hills": 4, "plains": 2, "ruins": 2, "forest": 1, "water": -3}.get(conn.get("terrain", "").lower(), 0)
            score = t
            if rid in item_regions: score += 8
            if rid in agent_regions:
                score += agent_regions[rid]["guardians"] * 6
                if alive_count <= 20: score += agent_regions[rid]["low_hp"] * 4
            unused_facs = len([f for f in conn.get("interactables", []) if isinstance(f, dict) and not f.get("isUsed")])
            score += unused_facs * 3
            score += {"storm": -3, "fog": -1, "rain": 0, "clear": 1}.get(conn.get("weather", "").lower(), 0)
            if alive_count < 30: score += 3
            if _map_knowledge.get("revealed") and rid in _map_knowledge.get("safe_center", []): score += 5
            if rid in _map_knowledge.get("death_zones", set()): continue
            candidates.append((rid, score))

    if not candidates: return None
    candidates.sort(key=lambda x: x[1], reverse=True)
    return candidates[0][0]
