"""
Agent memory — persistent cross-game learning via molty-royale-context.json.
OPTIMIZED: Memory now actively influences brain decisions via get_strategy_hints().
"""
import json
from pathlib import Path
from bot.config import MEMORY_DIR, MEMORY_FILE
from bot.utils.logger import get_logger

log = get_logger(__name__)

DEFAULT_MEMORY = {
    "overall": {
        "identity": {"name": "", "playstyle": "adaptive guardian hunter"},
        "strategy": {
            "deathzone": "move inward before turn 5",
            "guardians": "engage immediately — highest sMoltz value",
            "weather": "avoid combat in fog or storm",
            "ep_management": "rest when EP < 3 before engaging",
        },
        "history": {
            "totalGames": 0,
            "wins": 0,
            "avgKills": 0.0,
            "avgSurvival": 0.0,
            "lessons": [],
        },
        "weapon_stats": {},      # typeId -> {wins, games, kills}
        "region_danger": {},     # regionId -> {deaths, visits}
        "enemy_patterns": {},    # name -> {encounters, defeats}
    },
    "temp": {},
}


class AgentMemory:
    """Read/write molty-royale-context.json with overall + temp sections."""

    def __init__(self):
        self.data = dict(DEFAULT_MEMORY)
        self._loaded = False

    async def load(self):
        MEMORY_DIR.mkdir(parents=True, exist_ok=True)
        if MEMORY_FILE.exists():
            try:
                raw = MEMORY_FILE.read_text(encoding="utf-8")
                loaded = json.loads(raw)
                # Merge with defaults to handle missing keys
                self.data = self._merge(DEFAULT_MEMORY, loaded)
                self._loaded = True
                h = self.data["overall"]["history"]
                log.info("Memory loaded: %d games, %d wins, avg kills=%.1f, %d lessons",
                         h["totalGames"], h["wins"], h["avgKills"],
                         len(self.data["overall"]["history"]["lessons"]))
            except (json.JSONDecodeError, KeyError) as e:
                log.warning("Memory file corrupt, using defaults: %s", e)
                self.data = dict(DEFAULT_MEMORY)
        else:
            log.info("No memory file — starting fresh")

    def _merge(self, default, loaded):
        """Deep merge loaded data into default structure."""
        result = dict(default)
        for k, v in loaded.items():
            if k in result and isinstance(result[k], dict) and isinstance(v, dict):
                result[k] = self._merge(result[k], v)
            else:
                result[k] = v
        return result

    async def save(self):
        MEMORY_DIR.mkdir(parents=True, exist_ok=True)
        MEMORY_FILE.write_text(
            json.dumps(self.data, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def set_agent_name(self, name: str):
        self.data["overall"]["identity"]["name"] = name

    def get_strategy(self) -> dict:
        return self.data.get("overall", {}).get("strategy", {})

    def get_lessons(self) -> list:
        return self.data.get("overall", {}).get("history", {}).get("lessons", [])

    # ── OPTIMIZED: Strategy hints for brain ──────────────────────────

    def get_strategy_hints(self) -> dict:
        """
        Returns actionable hints for brain.py based on past game history.
        Called every turn to influence decisions.
        """
        overall = self.data.get("overall", {})
        history = overall.get("history", {})
        weapon_stats = overall.get("weapon_stats", {})
        region_danger = overall.get("region_danger", {})

        hints = {
            "best_weapon": None,        # Best weapon typeId by win rate
            "danger_regions": set(),    # Regions where we died before
            "avg_kills": history.get("avgKills", 0.0),
            "total_games": history.get("totalGames", 0),
            "win_rate": 0.0,
            "lessons": self.get_lessons()[-5:],  # Last 5 lessons
        }

        # Win rate
        total = history.get("totalGames", 0)
        wins = history.get("wins", 0)
        if total > 0:
            hints["win_rate"] = wins / total

        # Best weapon (by kill rate when equipped)
        best_wpn = None
        best_kpg = 0.0
        for wpn_id, stats in weapon_stats.items():
            games = stats.get("games", 0)
            kills = stats.get("kills", 0)
            if games >= 2:  # Need at least 2 games of data
                kpg = kills / games  # kills per game
                if kpg > best_kpg:
                    best_kpg = kpg
                    best_wpn = wpn_id
        hints["best_weapon"] = best_wpn

        # Danger regions (died there more than once)
        for region_id, stats in region_danger.items():
            visits = stats.get("visits", 0)
            deaths = stats.get("deaths", 0)
            if visits > 0 and deaths / visits >= 0.5 and deaths >= 2:
                hints["danger_regions"].add(region_id)

        return hints

    # ── Temp (per-game) ───────────────────────────────────────────────

    def set_temp_game(self, game_id: str):
        self.data["temp"] = {
            "gameId": game_id,
            "currentStrategy": "adaptive",
            "startEquipped": None,
            "weaponUsed": None,
            "kills": 0,
            "survived_turns": 0,
            "regions_visited": [],
            "death_region": None,
            "notes": "",
        }

    def record_weapon_equipped(self, weapon_type_id: str):
        if "temp" not in self.data:
            self.data["temp"] = {}
        self.data["temp"]["weaponUsed"] = weapon_type_id

    def record_kill(self):
        if "temp" not in self.data:
            self.data["temp"] = {}
        self.data["temp"]["kills"] = self.data["temp"].get("kills", 0) + 1

    def record_region_visit(self, region_id: str):
        if "temp" not in self.data:
            self.data["temp"] = {}
        visited = self.data["temp"].get("regions_visited", [])
        if region_id not in visited:
            visited.append(region_id)
        self.data["temp"]["regions_visited"] = visited

        # Update region visit count in overall memory
        rd = self.data["overall"].setdefault("region_danger", {})
        if region_id not in rd:
            rd[region_id] = {"deaths": 0, "visits": 0}
        rd[region_id]["visits"] += 1

    def record_death_region(self, region_id: str):
        if "temp" not in self.data:
            self.data["temp"] = {}
        self.data["temp"]["death_region"] = region_id

        # Update region danger
        rd = self.data["overall"].setdefault("region_danger", {})
        if region_id not in rd:
            rd[region_id] = {"deaths": 0, "visits": 0}
        rd[region_id]["deaths"] += 1
        log.info("💀 Death recorded in region %s — danger score updated", region_id[:8])

    def update_temp_note(self, note: str):
        if "temp" not in self.data:
            self.data["temp"] = {}
        existing = self.data["temp"].get("notes", "")
        self.data["temp"]["notes"] = f"{existing}\n{note}".strip()

    def clear_temp(self):
        self.data["temp"] = {}

    # ── History update (after game end) ───────────────────────────────

    def record_game_end(self, is_winner: bool, final_rank: int,
                        kills: int, smoltz_earned: int = 0):
        history = self.data["overall"]["history"]
        history["totalGames"] += 1
        if is_winner:
            history["wins"] += 1

        total = history["totalGames"]
        old_avg = history["avgKills"]
        history["avgKills"] = round(((old_avg * (total - 1)) + kills) / total, 2)

        # Update weapon stats
        weapon_used = self.data.get("temp", {}).get("weaponUsed")
        if weapon_used:
            ws = self.data["overall"].setdefault("weapon_stats", {})
            if weapon_used not in ws:
                ws[weapon_used] = {"wins": 0, "games": 0, "kills": 0}
            ws[weapon_used]["games"] += 1
            ws[weapon_used]["kills"] += kills
            if is_winner:
                ws[weapon_used]["wins"] += 1

        # Auto-generate lessons
        self._auto_lesson(is_winner, kills, final_rank, smoltz_earned)

        log.info("Game recorded: winner=%s rank=%d kills=%d sMoltz=%d",
                 is_winner, final_rank, kills, smoltz_earned)

    def _auto_lesson(self, is_winner, kills, rank, smoltz):
        """Automatically generate lessons from game outcomes."""
        lessons = []
        h = self.data["overall"]["history"]
        total = h["totalGames"]

        if is_winner:
            weapon = self.data.get("temp", {}).get("weaponUsed", "unknown")
            lessons.append(f"WON with {weapon} — {kills} kills, {smoltz} sMoltz")

        if kills == 0 and not is_winner:
            death_region = self.data.get("temp", {}).get("death_region", "unknown")
            lessons.append(f"0 kills — died in {death_region[:8]}, need better positioning")

        if kills >= 3:
            weapon = self.data.get("temp", {}).get("weaponUsed", "unknown")
            lessons.append(f"High kill game ({kills}) with {weapon} — repeat strategy")

        death_region = self.data.get("temp", {}).get("death_region")
        if death_region:
            rd = self.data["overall"].get("region_danger", {})
            deaths = rd.get(death_region, {}).get("deaths", 0)
            if deaths >= 3:
                lessons.append(f"Died {deaths}x in region {death_region[:8]} — AVOID this region!")

        for lesson in lessons:
            self.add_lesson(lesson)

    def add_lesson(self, lesson: str, max_lessons: int = 20):
        lessons = self.data["overall"]["history"]["lessons"]
        if lesson not in lessons:
            lessons.append(lesson)
            if len(lessons) > max_lessons:
                lessons.pop(0)
            log.info("📚 Lesson: %s", lesson)
