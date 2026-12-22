"""Robot settings as HA entities (PHASE2 §A1 switches, §A2 selects and numbers, §A3 DND and off-peak; slice F1).

One provider, `Settings`, on the seam of provider.py. Every row is class H: undo = write the old value.

Slice W wiring (no constructor arguments):
    providers = [settings.Settings(), ...]

Rules this module keeps:
- Existence (PHASE2 §A): an entity exists only once the robot answered its property with a value; a 4.50 row only
  when its key is in the 4.50 list; a 4.22 bit only when 4.22 is an int. Only keys of the tables below are ever
  written to 4.50 (never the Fluctuation* test results, MopScalableVersion, DetergentNote or any other key).
- Every write is built from a table value or a validated int/"HH:MM"; an HA payload never reaches the robot as is.
- Read-modify-write rows (4.22 bits, 4.23 byte 1, 5.4 DND task, 3.3 off-peak, the multi-writes) read their
  properties fresh (one get_properties per user action) before building the value: the cache only catches up 2 s
  after a write, so two quick toggles would otherwise undo each other.
- A write while the entity is missing or unavailable sends nothing. A write the robot refuses shows as an unchanged
  state after the seam's re-read.
- DND uses the task form 5.4 (fw 4.3.9 live read): the switch and both times are task 0 of the list; the other tasks
  are written back unchanged. 5.1-5.3 are not exposed. The other periods go through the routes below.

Phase 3 (PLAN3 §1 "Settings fixes", slice C; reports settings.md, camera.md 4.22 rows, tasks.md DND):
- Coupled writes, as the vendor app sends them (one set unless noted; siid 4 before 28, as the app orders models):
  ai_obstacle_detection off while 4.22 value 8 or 28.18 is on clears values 2 and 8 and sets 28.18 = 0, 28.83 = 0;
  dynamic_obstacle_cleaning on sets 4.22 |= 2 when it was off; ai_pet_detection (the app's pet care) writes 4.22
  value 16, 4.50 PetPartClean and, on, 15.1 = 2 (15.1 last [inferred]); intelligent_stain_cleaning writes 28.83,
  then a second set of 4.22 value 8 to the same value, and needs 4.22 value 2; detergent_b/detergent_c (28.45/28.76)
  write the other one to 0 first, in its own set, only when it is non-zero (the live robot reported both 1: nothing
  is written on read); auto_empty_mode high_frequency writes 15.1 = 4 then 28.95 = 15 in its own set when the robot
  reports 28.95, else 15.1 = 5 (Tasshack keeps 5 only then [T dreame/device.py:814-819]); carpet_cleaning writes
  4.33 = 1 (when it is not 1, first [inferred]) with 4.36, and `ignore` writes 4.33 = 0, or 3 when 4.12 = 1
  [T dreame/device.py:6273-6315; Tasshack also writes 4.12 there, not done here]; voice_assistant_language options
  come from 7.15 (a comma list of codes; the current 7.10 stays an option) and 7.5 = 1 goes in the same set when the
  assistant is off.
- Retired suffixes (the E11 sweep clears them at the next start): switch `streaming_voice_prompt` (now the select
  `video_prompt_level`, 4.50 MonitorPromptLevel 0 weak, 1 strong, 2 quiet) and switch `obstacle_crossing` (now the
  select `obstacle_crossing_mode`, 28.38 0 hurdle, 1 synchronized dual-leg).
- Routes, peer class "ha":
  GET  /api/settings/dnd        5.4 read fresh: {"periods": [...], "max": 5}
  POST /api/settings/dnd        {"op": "add", "start", "end", "enabled"?} | {"op": "edit", "id", "start"?, "end"?,
                                "enabled"?} | {"op": "delete", "id"}. Add and edit write the WHOLE list: the app
                                writes one item and the robot merging by id is unproven; the whole list is right
                                either way. Delete is action 5/1 [{piid 4, value: id string}]; the first period (the
                                dnd switch) is not deleted here. At most 5 periods; new id = highest + 1.
  POST /api/settings/time_zone  {} : HA core's own time_zone (/api/config through the Supervisor) sent as
                                miIO.config_tz {"tz": name}; nothing from the caller reaches the robot (guard R20).

Not built here (see the slice report): `map_rotation`/`selected_map` (class R map edits, F5), the camera light
rows, `mop_washing_with_detergent`, the 4.22 string form, the 4.45 auto-mount side-write of remove_mop, `MeticulousTwist`
(sign-encoded level), `SuperWash` as a switch (washing_mode owns it), `auto_dust_collecting` (15.1 is the
auto_empty_mode select), `carpet_recognition` (quirky write), the A2 [absent] rows.
"""
import asyncio
import functools
import json
import os
import re

from . import entities as ent
from . import say
from .guard import IANA, TIME_ZONE
from .tables import ACTIONS, PROPERTIES, AIProperty

HHMM = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")  # [T dreame/device.py:4236]
AUTO, AI, GROUP = PROPERTIES["auto_switch_settings"], PROPERTIES["ai_obstacle_detection"], PROPERTIES["cleaning_mode"]
DND_TASK, OFF_PEAK = PROPERTIES["dnd_task"], PROPERTIES["off_peak_charging"]
WETNESS, WASH_LEVEL, SMART_WASH = PROPERTIES["wetness_level"], PROPERTIES["mop_wash_level"], PROPERTIES["smart_mop_washing"]
REFILL, DRYING, SILENT_DRYING = PROPERTIES["auto_water_refilling"], PROPERTIES["drying_time"], PROPERTIES["silent_drying"]
AUTO_EMPTY, AUTO_EMPTY_AREA = PROPERTIES["auto_dust_collecting"], PROPERTIES["auto_empty_area"]
DETERGENT_B, DETERGENT_C = PROPERTIES["detergent_b"], PROPERTIES["detergent_c"]
DETERGENT_LEVELS = {"off": 0, "standard": 1, "high": 2}
CARPET, CARPET_RECOGNITION, CARPET_BOOST = (PROPERTIES[k] for k in ("carpet_cleaning", "carpet_recognition",
                                                                     "carpet_boost"))
DYNAMIC, STAIN = PROPERTIES["dynamic_obstacle_cleaning"], PROPERTIES["intelligent_stain_cleaning"]
VOICE, LANGUAGE, LANGUAGE_LIST = (PROPERTIES[k] for k in ("voice_assistant", "voice_assistant_language",
                                                          "listen_language"))
OBSTACLE, FLUID, PET = (int(AIProperty[k]) for k in ("AI_OBSTACLE_DETECTION", "AI_FLUID_DETECTION",
                                                     "AI_PET_DETECTION"))
HIGH_FREQUENCY, HIGH_FREQUENCY_AREA = 4, 15  # settings.md AutoCollectDustSet: High writes 4, then 28.95 = 15
DND_DELETE = ACTIONS["delete_dnd_task"]  # 5/1 (tasks.md DNDTimeListPage)
DND_MAX, DND_KEY, DND_PERIOD = 5, ("settings", "5.4"), 2.0  # tasks.md; PLAN3 §2: 5.4 one per 2 s
TZ_KEY, TZ_PERIOD, TZ_TIMEOUT = ("settings", "time_zone"), 10.0, 15.0
DND_OPS = {"add": ({"op", "start", "end"}, {"enabled"}), "edit": ({"op", "id"}, {"start", "end", "enabled"}),
           "delete": ({"op", "id"}, set())}  # op -> (required keys, optional keys)
U32 = 0xFFFFFFFF
CONFIG = "config"

# §A1 plain switches: suffix = tables.PROPERTIES key, write 1/0 [T dreame/device.py:3000]. The [absent] rows exist
# only through the existence rule.
PLAIN_SWITCHES = {
    "resume_cleaning": "Resume Cleaning",  # on-value [unpinned]: Tasshack writes 2 under a capability (device.py:6268)
    "carpet_boost": "Carpet Boost", "obstacle_avoidance": "Obstacle Avoidance",
    "customized_cleaning": "Customized Cleaning", "intelligent_recognition": "Intelligent Recognition",
    "clean_carpets_first": "Clean Carpets First", "dynamic_obstacle_cleaning": "Dynamic Obstacle Cleaning",
    # obstacle_crossing retired (phase 3): 28.38 0 is a crossing mode, not off; see obstacle_crossing_mode
    "side_brush_carpet_rotate": "Side Brush Carpet Rotate",
    "hair_compression": "Hair Compression", "mopping_with_detergent": "Mopping With Detergent",
    "smart_mop_washing": "Smart Mop Washing", "silent_drying": "Silent Drying", "child_lock": "Child Lock",
    "ring_light_always_on": "Ring Light Always On", "lds_state": "LDS Raised",
    # multi_floor_map left out (audit 05/12): off makes a map delete wipe every map; not an MQTT switch
    "voice_assistant": "Voice Assistant", "dnd_disable_resume_cleaning": "DND Disable Resume Cleaning",
    "dnd_disable_auto_empty": "DND Disable Auto Empty", "dnd_reduce_volume": "DND Reduce Volume",
    "tight_mopping": "Tight Mopping", "water_electrolysis": "Water Electrolysis",
    "auto_water_refilling": "Auto Water Refilling", "auto_add_detergent": "Auto Add Detergent",
    "map_saving": "Map Saving", "auto_change_mop": "Auto Change Mop", "dust_bag_drying": "Dust Bag Drying",
    "lift_chassis_on_carpet": "Lift Chassis On Carpet", "close_roller_cover_on_carpet": "Close Roller Cover On Carpet",
    "active_suspension_crossing": "Active Suspension Crossing", "pressurized_cleaning": "Pressurized Cleaning",
    "detergent_a": "Tank A Detergent",  # 28.44 0 off, 1 standard (settings.md DetergentSet)
    "intelligent_stain_cleaning": "Intelligent Stain Cleaning",  # 28.83, coupled write below
}
# 4.34 is Tasshack's `self_clean` switch [T switch.py:122]; the suffix `self_clean` is the built-in button (ENTITIES
# §5.5) and a suffix is unique across the add-on, so this one is renamed [inferred].
RENAMED_SWITCHES = {"self_clean_enabled": ("Self-Clean", PROPERTIES["self_clean"])}

# §A1 4.50 keys: suffix -> (name, key, on, off) [T dreame/device.py:6112-6132; switch.py lines in PHASE2 §A1]
AUTO_SWITCHES = {
    "auto_drying": ("Auto Drying", "AutoDry", 1, 0),
    "fill_light": ("Fill Light", "FillinLight", 1, 0),
    "collision_avoidance": ("Collision Avoidance", "LessColl", 1, 0),
    "stain_avoidance": ("Stain Avoidance", "StainIdentify", 2, 1),  # [T switch.py:340, dreame/device.py:10279]
    "floor_direction_cleaning": ("Floor Direction Cleaning", "MaterialDirectionClean", 1, 0),
    "intensive_carpet_cleaning": ("Intensive Carpet Cleaning", "CarpetFineClean", 1, 0),
    "side_reach": ("Side Reach", "SbrushExtrSwitch", 1, 0),
    "mop_extend": ("Mop Extend", "MopExtrSwitch", 1, 0),
    "gap_cleaning_extension": ("Gap Cleaning Extension", "LacuneMopScalable", 1, 0),
    "mopping_under_furnitures": ("Mopping Under Furniture", "MopScalable2", 1, 0),
    "human_follow": ("Human Follow", "MonitorHumanFollow", 1, 0),
    "max_suction_power": ("Max Suction Power", "SuctionMax", 1, 0),
    "uv_sterilization": ("UV Sterilization", "UVLight", 1, 0),
    # streaming_voice_prompt retired (phase 3): MonitorPromptLevel has 3 levels, see video_prompt_level
    # PHASE2 §A1 [absent] keys, built through the existence rule
    "pet_focused_cleaning": ("Pet Focused Cleaning", "PetPartClean", 1, 0),
    "auto_charging": ("Auto Charging", "SmartCharge", 1, 0),
    "smart_drying": ("Smart Drying", "SmartDrying", 1, 0),
    "hot_washing": ("Hot Washing", "HotWash", 1, 0),
}

# §A1 4.22 bits [T dreame/device.py:6074-6092]
AI_BITS = {name: int(AIProperty[name.upper()]) for name in (
    "ai_furniture_detection", "ai_obstacle_detection", "ai_obstacle_picture", "ai_fluid_detection", "ai_pet_detection",
    "ai_obstacle_image_upload", "fuzzy_obstacle_detection", "pet_picture", "pet_focused_detection",
    "large_particles_boost")}
AI_NAMES = {"ai_furniture_detection": "AI Furniture Detection", "ai_obstacle_detection": "AI Obstacle Detection",
            "ai_obstacle_picture": "AI Obstacle Picture", "ai_fluid_detection": "AI Fluid Detection",
            "ai_pet_detection": "AI Pet Detection", "ai_obstacle_image_upload": "AI Obstacle Image Upload",
            "fuzzy_obstacle_detection": "Fuzzy Obstacle Detection", "pet_picture": "Pet Picture",
            "pet_focused_detection": "Pet Focused Detection", "large_particles_boost": "Large Particles Boost"}

# §A2 selects on one property: suffix -> (name, (siid, piid), {option: value})
PLAIN_SELECTS = {
    # 4 h: settings.md DryTimeSetPage (customDryTime "1,2,3,4") [T device.py:809-810 stops at 3]
    "drying_time": ("Drying Time", PROPERTIES["drying_time"], {"1h": 1, "2h": 2, "3h": 3, "4h": 4}),
    # `ignore` (4.33) is added by table() when the robot reports 4.33 [T dreame/device.py:6273-6315]
    "carpet_cleaning": ("Carpet Cleaning", PROPERTIES["carpet_cleaning"],
                        {"avoidance": 1, "adaptation": 2, "remove_mop": 3, "cross": 7}),
    "cleangenius_mode": ("CleanGenius Mode", PROPERTIES["cleangenius_mode"], {"vacuum_and_mop": 2, "mop_after_vacuum": 3}),
    "water_temperature": ("Water Temperature", PROPERTIES["water_temperature"],
                          {"normal": 0, "mild": 1, "warm": 2, "hot": 3}),
    "auto_lds_coverage": ("Auto LDS Coverage", PROPERTIES["auto_lds_coverage"], {"off": 0, "security": 1, "extreme": 2}),
    "low_lying_area_frequency": ("Low-Lying Area Frequency", PROPERTIES["low_lying_area_frequency"],
                                 {"weekly": 0, "daily": 1}),
    "battery_charge_level": ("Battery Charge Level", PROPERTIES["battery_charge_level"],
                             {"80%": 80, "90%": 90, "100%": 100}),  # [T select.py:410-416]
    # tables.AutoEmptyModeV2; high_frequency is 4 or 5 by table() [T dreame/device.py:814-819]
    "auto_empty_mode": ("Auto Empty Mode", AUTO_EMPTY, {"off": 0, "standard": 1, "intelligent": 2, "low_frequency": 3}),
    # options by table(): the robot's 7.15 list, else LANGUAGES
    "voice_assistant_language": ("Voice Assistant Language", LANGUAGE, {}),
    "obstacle_crossing_mode": ("Obstacle Crossing Mode", PROPERTIES["obstacle_crossing"],
                               {"hurdle": 0, "synchronized_dual_leg": 1}),  # settings.md MechanicFootSetPage
    "detergent_b": ("Tank B Detergent", DETERGENT_B, DETERGENT_LEVELS),  # settings.md DetergentSet
    "detergent_c": ("Fluid C Detergent", DETERGENT_C, DETERGENT_LEVELS),
}
LANGUAGES = {"default": "", "english": "EN", "german": "DE", "russian": "RU", "italian": "IT", "french": "FR",
             "korean": "KO", "chinese": "ZH"}  # [T device.py:4345-4358]
LANGUAGE_NAMES = {**{v: k for k, v in LANGUAGES.items()}, "HE": "hebrew"}
LANGUAGE_CODE = re.compile(r"[A-Z]{2,3}")  # [inferred] from the live 7.15 "EN,DE,..." form
AUTO_SELECTS = {"mop_extend_frequency": ("Mop Extend Frequency", "ExtrFreq", {"standard": 7, "intelligent": 1, "high": 2}),
                # camera.md VideoPromptSettingPage: 0 prompt on enter and exit, 1 every 15 s, 2 lights only
                "video_prompt_level": ("Video Prompt Level", "MonitorPromptLevel", {"weak": 0, "strong": 1, "quiet": 2}),
                # tables.MoppingType [T select.py:321-329]; not built when 4.50 also lists CleanRoute (exists)
                "mopping_type": ("Mopping Type", "CleanType", {"daily": 0, "accurate": 1, "deep": 2})}
# tables.SecondCleaning. Off reads back as 0 or as minus the last level (seen on r9445a: 2, then 0 written -> -2)
SECOND_CLEANING = {"off": 0, "deep_cleaning": 1, "all_modes": 2}
AUTO_SELECTS["auto_recleaning"] = ("Auto Recleaning", "SmartAutoMop", SECOND_CLEANING)
AUTO_SELECTS["auto_rewashing"] = ("Auto Rewashing", "SmartAutoWash", SECOND_CLEANING)
# Per-model option tables. Dreame L50 Pro Ultra: tables.AutoEmptyMode (2 = high) and no 1 h drying, as in the vendor app
MODEL_SELECTS = {"dreame.vacuum.r9445a": {
    "auto_empty_mode": {"off": 0, "standard": 1, "high_frequency": 2, "low_frequency": 3},
    "drying_time": {"2h": 2, "3h": 3, "4h": 4}}}
BACKWASH = "BackWashType"
FREQUENCY = {"by_area": 1, "by_time": 2, "by_room": 3, "intelligent": 4}  # tables.SelfCleanFrequency
SUPER_WASH = "SuperWash"
WASHING = {"light": 0, "standard": 1, "deep": 2, "ultra_washing": 3}  # tables.WashingMode

# §A2 numbers: suffix -> (name, min, max, step, unit)
NUMBERS = {
    "volume": ("Volume", 0, 100, 1, "%"),  # 7.1 [T number.py:59-67]
    "wetness_level": ("Wetness Level", 1, 32, 1, None),  # 28.1 [T dreame/device.py:4195-4225]
    "self_clean_area": ("Self-Clean Area", 10, 35, 1, "m²"),  # 4.23 byte 1 [T dreame/device.py:8072-8074]
    "self_clean_time": ("Self-Clean Time", 10, 50, 5, "min"),  # 4.23 byte 1 [T dreame/device.py:8075-8077]
    "auto_empty_area": ("Auto Empty Area", 5, 15, 1, "m²"),  # 28.95 [T number.py:184-195]
}
DEFAULT_TIME, DEFAULT_AREA = 25, 20  # [T dreame/device.py:8071-8074] initial previous/default values [inferred]

# §A3
TEXTS = {"dnd_start": "DND Start", "dnd_end": "DND End",
         "off_peak_charging_start": "Off-Peak Charging Start", "off_peak_charging_end": "Off-Peak Charging End"}
TASK_KEYS = ("id", "en", "st", "et", "wk", "ss")
NEW_TASK = {"id": 1, "en": False, "st": "22:00", "et": "08:00", "wk": 127, "ss": 0}  # [T dreame/device.py:4229-4248]
OFF_PEAK_KEYS = ("enable", "startTime", "endTime")
I32 = range(-2 ** 31, 2 ** 31)


def _dumps(obj):
    return json.dumps(obj, separators=(",", ":"))


def _hhmm(value):
    return isinstance(value, str) and HHMM.fullmatch(value) is not None


def _json(c, key, limit=4096):
    value = ent.raw(c, key)
    if not isinstance(value, str) or len(value) > limit:
        return None
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        return None


def dnd_tasks(c):
    """5.4 as a list of validated tasks (key order of TASK_KEYS), or None when absent or malformed."""
    items = _json(c, DND_TASK)
    if not isinstance(items, list) or len(items) > 32:
        return None
    out = []
    for t in items:
        if not (isinstance(t, dict) and set(t) == set(TASK_KEYS) and type(t["id"]) is int and t["id"] in I32
                and type(t["en"]) is bool and _hhmm(t["st"]) and _hhmm(t["et"]) and type(t["wk"]) is int
                and 0 <= t["wk"] <= 127 and type(t["ss"]) is int and t["ss"] in I32):
            return None
        out.append({k: t[k] for k in TASK_KEYS})
    return out


def off_peak(c):
    """3.3 as a validated dict, or None."""
    d = _json(c, OFF_PEAK)
    if not (isinstance(d, dict) and set(d) == set(OFF_PEAK_KEYS) and type(d["enable"]) is bool
            and _hhmm(d["startTime"]) and _hhmm(d["endTime"])):
        return None
    return {k: d[k] for k in OFF_PEAK_KEYS}


def group(c):
    """4.23 as an unsigned 32-bit int, or None."""
    value = ent.num(c, GROUP)
    return value if value is not None and 0 <= value <= U32 else None


def self_clean_value(c):
    g = group(c)
    return None if g is None else (g >> 8) & 0xFF


def self_clean_frequency(c):
    """BackWashType as an option key, as Tasshack reads it [T dreame/device.py:8749-8765]; None when unknown."""
    v, scv = ent.auto_switch(c, BACKWASH), self_clean_value(c)
    if v is None or scv is None:
        return None
    if not scv and v != FREQUENCY["intelligent"]:
        return "by_room"
    return {n: k for k, n in FREQUENCY.items()}.get(FREQUENCY["by_room"] if v < 1 else v)


def washing_options(c):
    ultra = ent.auto_switch(c, SUPER_WASH) is not None and ent.num(c, REFILL) == 1
    return [k for k in WASHING if k != "ultra_washing" or ultra]


def washing_mode(c):
    """[T dreame/device.py:8727-8738]."""
    if ent.auto_switch(c, SUPER_WASH) == 1 and ent.num(c, REFILL) == 1:
        return "ultra_washing"
    v = ent.num(c, WASH_LEVEL)
    if v is None:
        return None
    key = {n: k for k, n in WASHING.items()}.get(1 if v < 0 else v)
    return key if key in washing_options(c) else None


def languages(c):
    """{option: code}: the codes of the robot's 7.15 list ("EN,DE,..."), the current 7.10 kept so its state shows;
    LANGUAGES when 7.15 is absent or holds no usable code."""
    listed = ent.raw(c, LANGUAGE_LIST)
    codes = [x for x in listed.split(",") if LANGUAGE_CODE.fullmatch(x)] \
        if isinstance(listed, str) and len(listed) <= 256 else []
    if not codes:
        return dict(LANGUAGES)
    current = ent.raw(c, LANGUAGE)
    if isinstance(current, str) and (current == "" or LANGUAGE_CODE.fullmatch(current)):
        codes.append(current)
    return {LANGUAGE_NAMES.get(x, x.lower()): x for x in dict.fromkeys(codes)}


def table(c, suffix, model=""):
    """{option: value} of a PLAIN_SELECTS row on this robot (None = carpet ignore, which writes 4.33)."""
    options = PLAIN_SELECTS[suffix][2]
    if suffix in MODEL_SELECTS.get(model, ()):
        own = MODEL_SELECTS[model][suffix]
        if suffix == "drying_time" and ent.raw(c, DRYING) == 1:  # set before this table: listed until another is chosen
            return {"1h": 1, **own}
        return own
    if suffix == "voice_assistant_language":
        return languages(c)
    if suffix == "auto_empty_mode":
        return {**options, "high_frequency": HIGH_FREQUENCY if ent.raw(c, AUTO_EMPTY_AREA) is not None else 5}
    if suffix == "carpet_cleaning" and ent.raw(c, CARPET_RECOGNITION) is not None:
        return {**options, "ignore": None}
    return options


def _ai(c):
    v = ent.num(c, AI)
    return v if v is not None and 0 <= v <= U32 else None


def _set(pairs):
    return [{"siid": s, "piid": p, "value": v} for (s, p), v in pairs]


def _auto(key, value):
    return [{"siid": AUTO[0], "piid": AUTO[1], "value": _dumps({"k": key, "v": value})}]


def _byte1(c, n):
    return _set([(GROUP, (group(c) & ~0xFF00) | (n << 8))])


# ---- the entity table ---------------------------------------------------------------------------------------

def entities():
    """suffix -> component, in publish order."""
    out = {s: "switch" for s in (*PLAIN_SWITCHES, *RENAMED_SWITCHES, *AUTO_SWITCHES, *AI_BITS, "dnd", "off_peak_charging")}
    out.update({s: "select" for s in (*PLAIN_SELECTS, *AUTO_SELECTS, "self_clean_frequency", "washing_mode")})
    out.update({s: "number" for s in NUMBERS})
    out.update({s: "text" for s in TEXTS})
    return out


ENTITIES = entities()


def _prop(suffix):
    if suffix in PLAIN_SWITCHES:
        return PROPERTIES[suffix]
    if suffix in RENAMED_SWITCHES:
        return RENAMED_SWITCHES[suffix][1]
    if suffix in PLAIN_SELECTS:
        return PLAIN_SELECTS[suffix][1]
    return {"volume": PROPERTIES["volume"], "wetness_level": WETNESS, "washing_mode": WASH_LEVEL,
            "auto_empty_area": AUTO_EMPTY_AREA}.get(suffix)


def exists(c, suffix):
    """Existence rule (PHASE2 §A)."""
    if suffix == "mopping_type" and ent.auto_switch(c, ent.CLEAN_ROUTE) is not None:
        return False  # the route select covers it, as in the integration [T select.py:325-328]
    if suffix in AUTO_SWITCHES or suffix in AUTO_SELECTS:
        return ent.auto_switch(c, (AUTO_SWITCHES.get(suffix) or AUTO_SELECTS[suffix])[1]) is not None
    if suffix in AI_BITS:
        return ent.num(c, AI) is not None
    if suffix in ("dnd", "dnd_start", "dnd_end"):
        return ent.raw(c, DND_TASK) is not None
    if suffix in ("off_peak_charging", "off_peak_charging_start", "off_peak_charging_end"):
        return ent.raw(c, OFF_PEAK) is not None
    if suffix == "self_clean_area":
        return ent.raw(c, GROUP) is not None
    if suffix in ("self_clean_time", "self_clean_frequency"):
        return ent.raw(c, GROUP) is not None and ent.auto_switch(c, BACKWASH) is not None
    prop = _prop(suffix)
    return prop is not None and ent.raw(c, prop) is not None


def state(c, suffix, model=""):
    """(state str or None, raw value) of one entity. None means unknown, and the entity is then unavailable."""
    if suffix in PLAIN_SWITCHES or suffix in RENAMED_SWITCHES:
        v = ent.raw(c, _prop(suffix))
        if type(v) is bool:
            v = int(v)
        return (None if type(v) is not int else "ON" if v > 0 else "OFF"), v
    if suffix in AUTO_SWITCHES:
        _, key, on, _ = AUTO_SWITCHES[suffix]
        v = ent.auto_switch(c, key)
        return (None if v is None else "ON" if v == on else "OFF"), v
    if suffix in AI_BITS:
        v = ent.num(c, AI)
        return (None if v is None or not 0 <= v <= U32 else "ON" if v & AI_BITS[suffix] else "OFF"), v
    if suffix in ("dnd", "dnd_start", "dnd_end"):
        tasks = dnd_tasks(c)
        if tasks is None:
            return None, None
        t = tasks[0] if tasks else NEW_TASK
        return {"dnd": "ON" if t["en"] else "OFF", "dnd_start": t["st"], "dnd_end": t["et"]}[suffix], t
    if suffix in ("off_peak_charging", "off_peak_charging_start", "off_peak_charging_end"):
        d = off_peak(c)
        if d is None:
            return None, None
        return {"off_peak_charging": "ON" if d["enable"] else "OFF", "off_peak_charging_start": d["startTime"],
                "off_peak_charging_end": d["endTime"]}[suffix], d
    if suffix in PLAIN_SELECTS:
        v = ent.raw(c, PLAIN_SELECTS[suffix][1])
        if type(v) is not (str if suffix == "voice_assistant_language" else int):
            return None, None
        if suffix == "carpet_cleaning" and ent.num(c, CARPET_RECOGNITION) not in (None, 1):
            return "ignore", v  # recognition off (0, or 3 = off with boost kept) [T dreame/device.py:8367-8376]
        names = {n: k for k, n in table(c, suffix, model).items()}
        if suffix == "auto_empty_mode" and suffix in MODEL_SELECTS.get(model, ()):
            names.update({4: "high_frequency", 5: "high_frequency"})  # written by 0.3.20 and before
        return names.get(v), v
    if suffix in AUTO_SELECTS:
        _, key, options = AUTO_SELECTS[suffix]
        v = ent.auto_switch(c, key)
        if options is SECOND_CLEANING and v is not None and v < 0:
            return "off", v
        return {n: k for k, n in options.items()}.get(v), v
    if suffix == "self_clean_frequency":
        return self_clean_frequency(c), ent.auto_switch(c, BACKWASH)
    if suffix == "washing_mode":
        return washing_mode(c), ent.num(c, WASH_LEVEL)
    if suffix in ("self_clean_area", "self_clean_time"):
        v = self_clean_value(c)
        if v is None:
            return None, None
        _, lo, hi, _, _ = NUMBERS[suffix]
        shown = min(max(v, lo), hi) if v else (DEFAULT_TIME if suffix == "self_clean_time" else DEFAULT_AREA)
        return str(shown), v  # clamped as Tasshack shows it [T number.py:100-112]; `value` keeps the raw byte
    if suffix in ("volume", "wetness_level", "auto_empty_area"):
        v = ent.num(c, _prop(suffix))
        return (None if v is None else str(v)), v
    return None, None


def available(c, suffix, model=""):
    if state(c, suffix, model)[0] is None:
        return False
    if suffix == "intelligent_stain_cleaning":  # the app greys it out while obstacle detection (value 2) is off
        return _ai(c) is not None and bool(_ai(c) & OBSTACLE)
    if suffix == "auto_empty_area":  # live 06/12: the robot answers code 0 but keeps 28.95 unless 15.1 is 4
        return ent.raw(c, AUTO_EMPTY) == HIGH_FREQUENCY
    if suffix == "mopping_type":  # not while a task runs, as in the integration [T dreame/types.py:2157-2158]
        return not ent.task_open(c)
    if suffix == "wetness_level":  # the rules of the mop_pad_humidity select (ENTITIES §5.4), but also while a task runs
        return ent.select_available(c, "mop_temperature", humidity=True)
    if suffix in ("self_clean_area", "self_clean_time"):
        freq = self_clean_frequency(c)
        if suffix == "self_clean_area":  # [T dreame/device.py:4137-4142], by_room left out [inferred]
            return ent.auto_switch(c, BACKWASH) is None or freq == "by_area"
        return freq == "by_time"
    return True


def config(c, suffix, model=""):
    component = ENTITIES[suffix]
    if suffix in PLAIN_SWITCHES:
        name = PLAIN_SWITCHES[suffix]
    elif suffix in RENAMED_SWITCHES:
        name = RENAMED_SWITCHES[suffix][0]
    elif suffix in AUTO_SWITCHES:
        name = AUTO_SWITCHES[suffix][0]
    elif suffix in AI_BITS:
        name = AI_NAMES[suffix]
    else:
        name = {"dnd": "Do Not Disturb", "off_peak_charging": "Off-Peak Charging",
                "self_clean_frequency": "Self-Clean Frequency", "washing_mode": "Washing Mode", **TEXTS,
                **{k: v[0] for k, v in (*PLAIN_SELECTS.items(), *AUTO_SELECTS.items(), *NUMBERS.items())}}[suffix]
    cfg = {"name": name, "entity_category": CONFIG}
    if component == "select":
        cfg["options"] = options(c, suffix, model)
    elif component == "number":
        _, lo, hi, step, unit = NUMBERS[suffix]
        cfg.update({"min": lo, "max": hi, "step": step, "mode": "box" if suffix == "wetness_level" else "slider"})
        if unit:
            cfg["unit_of_measurement"] = unit
    elif component == "text":
        cfg.update({"pattern": HHMM.pattern, "min": 5, "max": 5})
    return cfg


def options(c, suffix, model=""):
    if suffix in PLAIN_SELECTS:
        return list(table(c, suffix, model))
    if suffix in AUTO_SELECTS:
        return list(AUTO_SELECTS[suffix][2])
    if suffix == "self_clean_frequency":
        return list(FREQUENCY)
    return washing_options(c)


# ---- writes -------------------------------------------------------------------------------------------------

# rows whose write depends on other properties: read them fresh first (one get_properties per user action)
FRESH = {
    **{s: (AI,) for s in AI_BITS},
    "dnd": (DND_TASK,), "dnd_start": (DND_TASK,), "dnd_end": (DND_TASK,),
    "off_peak_charging": (OFF_PEAK,), "off_peak_charging_start": (OFF_PEAK,), "off_peak_charging_end": (OFF_PEAK,),
    "self_clean_area": (GROUP, AUTO), "self_clean_time": (GROUP, AUTO), "self_clean_frequency": (GROUP, AUTO),
    "wetness_level": (WETNESS, GROUP, AUTO), "washing_mode": (WASH_LEVEL, SMART_WASH, REFILL, AUTO),
    "drying_time": (DRYING, SILENT_DRYING),
    "ai_obstacle_detection": (AI, DYNAMIC, STAIN), "ai_pet_detection": (AI, AUTO, AUTO_EMPTY),
    "dynamic_obstacle_cleaning": (AI, DYNAMIC), "intelligent_stain_cleaning": (AI, STAIN),
    "detergent_b": (DETERGENT_B, DETERGENT_C), "detergent_c": (DETERGENT_B, DETERGENT_C),
    "carpet_cleaning": (CARPET, CARPET_RECOGNITION, CARPET_BOOST),
    "voice_assistant_language": (LANGUAGE, VOICE, LANGUAGE_LIST),
}


def _number(payload):
    try:
        f = float(payload.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        return None
    return int(f) if f.is_integer() else None


def plan(c, suffix, payload, previous=None, model=""):
    """The writes for one HA command: a list of set_properties params, [] for nothing to change, or None when the
    command is refused (unknown payload, entity missing or unavailable, an input of the write unknown)."""
    component = ENTITIES.get(suffix)
    if component is None or not isinstance(payload, bytes) or not exists(c, suffix) \
            or not available(c, suffix, model):
        return None
    previous = previous or {}
    if component == "switch":
        on = {b"ON": True, b"OFF": False}.get(payload)
        if on is None:
            return None
        if suffix == "dynamic_obstacle_cleaning" and on and _ai(c) is not None and not _ai(c) & OBSTACLE:
            return [_set([(AI, _ai(c) | OBSTACLE), (DYNAMIC, 1)])]  # camera.md SmartMop: one set
        if suffix == "intelligent_stain_cleaning":  # two sets: 28.83, then 4.22 value 8 (settings.md SmartMop)
            return [_set([(STAIN, int(on))]), _set([(AI, (_ai(c) | FLUID) if on else (_ai(c) & ~FLUID))])]
        if suffix in PLAIN_SWITCHES or suffix in RENAMED_SWITCHES:
            return [_set([(_prop(suffix), int(on))])]
        if suffix in AUTO_SWITCHES:
            _, key, on_value, off_value = AUTO_SWITCHES[suffix]
            return [_auto(key, on_value if on else off_value)]
        if suffix in AI_BITS:
            v, bit = ent.num(c, AI), AI_BITS[suffix]
            props = [(AI, (v | bit) if on else (v & ~bit))]  # the other bits kept [T device.py:6091]
            if suffix == "ai_obstacle_detection" and not on and (v & FLUID or ent.num(c, DYNAMIC) == 1):
                # camera.md ObstacleSettingPage switchObstacle: one set
                props = [(AI, v & ~(OBSTACLE | FLUID))] + [(p, 0) for p in (DYNAMIC, STAIN) if ent.raw(c, p) is not None]
            if suffix == "ai_pet_detection":  # camera.md PetCareModePage togglePet: one set
                if ent.auto_switch(c, "PetPartClean") is not None:
                    props.append((AUTO, _dumps({"k": "PetPartClean", "v": int(on)})))
                if on and ent.raw(c, AUTO_EMPTY) is not None:
                    props.append((AUTO_EMPTY, 2))
            return [_set(props)]
        if suffix == "dnd":
            return _dnd(c, "en", on)
        return _off_peak(c, "enable", on)
    if component == "text":
        try:
            text = payload.decode("ascii")
        except UnicodeDecodeError:
            return None
        if not _hhmm(text):
            return None
        if suffix.startswith("dnd"):
            return _dnd(c, "st" if suffix == "dnd_start" else "et", text)
        return _off_peak(c, "startTime" if suffix.endswith("start") else "endTime", text)
    if component == "number":
        n = _number(payload)
        _, lo, hi, step, _ = NUMBERS[suffix]
        if n is None or not lo <= n <= hi or (n - lo) % step:
            return None
        if suffix == "volume":
            return [_set([(PROPERTIES["volume"], n)])]
        if suffix == "wetness_level":
            return _wetness(c, n)
        if suffix == "auto_empty_area":
            return [_set([(AUTO_EMPTY_AREA, n)])]
        return [_byte1(c, n)]
    try:
        option = payload.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if option not in options(c, suffix, model):
        return None
    if suffix in PLAIN_SELECTS:
        prop, value = PLAIN_SELECTS[suffix][1], table(c, suffix, model)[option]
        if suffix == "carpet_cleaning":
            return _carpet(c, value)
        if suffix == "auto_empty_mode" and value == HIGH_FREQUENCY:
            return [_set([(AUTO_EMPTY, value)]), _set([(AUTO_EMPTY_AREA, HIGH_FREQUENCY_AREA)])]
        if suffix in ("detergent_b", "detergent_c"):  # settings.md DetergentSet: the other one to 0 first
            other = DETERGENT_C if suffix == "detergent_b" else DETERGENT_B
            return ([_set([(other, 0)])] if value and ent.num(c, other) not in (None, 0) else []) + [_set([(prop, value)])]
        props = [(prop, value)]
        voice = ent.raw(c, VOICE)
        if suffix == "voice_assistant_language" and type(voice) in (int, bool) and not voice:
            props.insert(0, (VOICE, 1))  # settings.md VoiceListPage: enabling from the list is one set
        if suffix == "drying_time" and ent.num(c, SILENT_DRYING) == 1:  # [T dreame/device.py:4388-4392]
            props.append((SILENT_DRYING, 0))
        return [_set(props)]
    if suffix in AUTO_SELECTS:
        _, key, values = AUTO_SELECTS[suffix]
        return [_auto(key, values[option])]
    if suffix == "self_clean_frequency":
        return _frequency(c, option, previous)
    return _washing(c, option)


def _dnd(c, field, value):
    tasks = dnd_tasks(c)
    first = {**(tasks[0] if tasks else NEW_TASK), field: value}
    if first["st"] == first["et"]:  # [T dreame/device.py:4240]
        return None
    return [_set([(DND_TASK, _dumps([first, *tasks[1:]]))])]


def _carpet(c, value):
    """[T dreame/device.py:6273-6315]: ignore (None) writes 4.33 = 0, or 3 when 4.12 = 1; a mode writes 4.36, with
    4.33 = 1 first in the same set when recognition is off."""
    rec = ent.num(c, CARPET_RECOGNITION)
    if value is None:
        target = 3 if ent.num(c, CARPET_BOOST) == 1 else 0
        return [] if rec == target else [_set([(CARPET_RECOGNITION, target)])]
    return [_set(([(CARPET_RECOGNITION, 1)] if rec is not None and rec != 1 else []) + [(CARPET, value)])]


def dnd_request(tasks, body):
    """(method, params) for one POST /api/settings/dnd body over the validated 5.4 list, or (status, reason)."""
    op = body.get("op")
    if not isinstance(op, str) or op not in DND_OPS:
        return 400, "op must be add, edit or delete"
    need, may = DND_OPS[op]
    if not need <= set(body) <= need | may:
        return 400, f"{op} takes {sorted(need | may)}"
    if "id" in body and not (type(body["id"]) is int and body["id"] in I32):
        return 400, "id must be an int"
    if not all(_hhmm(body[k]) for k in ("start", "end") if k in body):
        return 400, "start and end are HH:MM"
    if "enabled" in body and type(body["enabled"]) is not bool:
        return 400, "enabled is true or false"
    ids = [t["id"] for t in tasks]
    if op == "add":
        if len(tasks) >= DND_MAX:
            return 409, f"at most {DND_MAX} periods"
        item = {"id": max(ids, default=0) + 1, "en": body.get("enabled", True), "st": body["start"],
                "et": body["end"], "wk": NEW_TASK["wk"], "ss": NEW_TASK["ss"]}  # the live key set (T0)
        new = [*tasks, item]
    else:
        if body["id"] not in ids:
            return 404, "no period with this id"
        i = ids.index(body["id"])
        if op == "delete":
            if i == 0:
                return 409, "the first period is the dnd switch; it is not deleted here"
            return "action", {"siid": DND_DELETE[0], "aiid": DND_DELETE[1], "in": [{"piid": 4, "value": str(body["id"])}]}
        if len(body) == 2:
            return 400, "nothing to change"
        item = {**tasks[i], **{f: body[k] for k, f in (("start", "st"), ("end", "et"), ("enabled", "en")) if k in body}}
        new = [*tasks[:i], item, *tasks[i + 1:]]
    if item["st"] == item["et"]:  # tasks.md AddDNDTimePageNew; [T dreame/device.py:4240]
        return 400, "start and end must differ"
    return "set_properties", _set([(DND_TASK, _dumps(new))])


def _ok(result):
    """No item of a set or action reply carries a non-zero code."""
    return all(isinstance(i, dict) and i.get("code", 0) == 0 for i in (result if isinstance(result, list) else [result]))


def _off_peak(c, field, value):
    d = {**off_peak(c), field: value}
    if d["startTime"] == d["endTime"]:  # [T dreame/device.py:4310]
        return None
    return [_set([(OFF_PEAK, _dumps(d))])]


def _wetness(c, n):
    """Above 26, the self-clean value drops to 20 first when it is above 20 [T dreame/device.py:4202-4214]."""
    steps, scv, freq = [], self_clean_value(c), self_clean_frequency(c)
    if n > 26 and scv is not None and scv > 20 and (
            ent.auto_switch(c, BACKWASH) is None or freq in ("by_time", "by_room")):
        steps.append(_byte1(c, 20))
    return steps + [_set([(WETNESS, n)])]


def _frequency(c, option, previous):
    """BackWashType, then the self-clean value of the new mode [T dreame/device.py:6213-6245]."""
    steps = [_auto(BACKWASH, FREQUENCY[option])]
    if option == "intelligent" or group(c) is None:
        return steps
    if option == "by_room":
        n = 0
    else:
        n = previous.get(option) or (DEFAULT_TIME if option == "by_time" else DEFAULT_AREA)
    return steps + [_byte1(c, n)]


def _washing(c, option):
    """[T dreame/device.py:4360-4378]: SuperWash off below ultra, 4.46 when it changes, 28.22 cleared when on."""
    steps, props, mode = [], [], WASHING[option]
    if mode < WASHING["ultra_washing"]:
        if ent.auto_switch(c, SUPER_WASH) == 1:
            steps.append(_auto(SUPER_WASH, 0))
        if mode != ent.num(c, WASH_LEVEL):
            props.append((WASH_LEVEL, mode))
    else:
        steps.append(_auto(SUPER_WASH, 1 if ent.num(c, REFILL) == 1 else 0))
    if ent.num(c, SMART_WASH) == 1:
        props.append((SMART_WASH, 0))
    return steps + ([_set(props)] if props else [])


def _key(suffix, params):
    """Rate-limit key: per entity, per 4.50 key (all 4.50 writes share one property), one for every 5.4 write."""
    item = params[0]
    if (item["siid"], item["piid"]) == DND_TASK:
        return DND_KEY
    if (item["siid"], item["piid"]) == AUTO:
        return ("settings", "4.50", json.loads(item["value"])["k"])
    return ("settings", suffix, tuple((i["siid"], i["piid"]) for i in params))


class Settings:
    """The F1 provider. See the module docstring."""
    name = "settings"
    send_commands = {}

    def __init__(self, model=""):
        self.model = model
        self.routes = {("GET", "/api/settings/dnd"): (self._dnd_get, "ha"),
                       ("POST", "/api/settings/dnd"): (self._dnd_post, "ha"),
                       ("POST", "/api/settings/time_zone"): (self._time_zone, "ha")}
        pairs = {AUTO, AI, GROUP, DND_TASK, OFF_PEAK, REFILL, SMART_WASH, CARPET_RECOGNITION, LANGUAGE_LIST}
        pairs.update(p for p in map(_prop, ENTITIES) if p is not None)
        self.poll = tuple(sorted(pairs))
        self.commands = {f"{component}/{suffix}": functools.partial(self._command, suffix)
                         for suffix, component in ENTITIES.items()}
        self.previous = {}  # last non-zero self-clean value per frequency, as Tasshack keeps it [T device.py:1055-1062]

    def configs(self, ctx):
        c = ctx.cache
        for suffix, component in ENTITIES.items():
            if exists(c, suffix):
                yield component, suffix, config(c, suffix, self.model)

    def states(self, ctx):
        c, out = ctx.cache, {}
        freq, scv = self_clean_frequency(c), self_clean_value(c)
        if freq in ("by_time", "by_area") and scv:
            self.previous[freq] = scv
        for suffix in ENTITIES:
            if exists(c, suffix):
                value, raw = state(c, suffix, self.model)
                out[suffix] = (value, {"value": raw}, available(c, suffix, self.model))
        return out

    async def _command(self, suffix, ctx, payload):
        if suffix in FRESH and exists(ctx.cache, suffix):
            await ctx.call("get_properties", [{"siid": s, "piid": p} for s, p in FRESH[suffix]])
        for params in plan(ctx.cache, suffix, payload, self.previous, self.model) or ():
            key = _key(suffix, params)
            await ctx.call("set_properties", params, key=key, period=DND_PERIOD if key == DND_KEY else 1.0)

    async def _read_dnd(self, ctx):
        await ctx.call("get_properties", [{"siid": DND_TASK[0], "piid": DND_TASK[1]}])
        return dnd_tasks(ctx.cache)

    async def _dnd_get(self, ctx, req, body):
        tasks = await self._read_dnd(ctx)
        if tasks is None:
            return 503, {"error": "5.4 is absent or malformed"}, {}
        return 200, {"periods": tasks, "max": DND_MAX}, {}

    async def _dnd_post(self, ctx, req, body):
        if not isinstance(body.get("op"), str) or body["op"] not in DND_OPS:  # refuse before any robot read
            return 400, {"error": "op must be add, edit or delete"}, {}
        tasks = await self._read_dnd(ctx)
        if tasks is None:
            return 503, {"error": "5.4 is absent or malformed"}, {}
        method, params = dnd_request(tasks, body)
        if type(method) is int:
            return method, {"error": params}, {}
        result = await ctx.call(method, params, key=DND_KEY, period=DND_PERIOD)
        after = await self._read_dnd(ctx)  # the seam re-reads nothing after an action, and 5.4 only 2 s later
        return (200 if _ok(result) else 502), {"result": result, "periods": after}, {}

    async def _time_zone(self, ctx, req, body):
        """HA core's own time_zone (GET /api/config through the Supervisor [inferred: the core REST config key]) as
        miIO.config_tz. The body must be {}: no zone from the caller ever reaches the robot."""
        if body:
            return 400, {"error": "send {}: the zone is Home Assistant's own"}, {}
        token = say.ha_token()
        if token is None:
            return 503, {"error": "no Home Assistant API token"}, {}
        try:
            status, data = await asyncio.wait_for(
                say.fetch("GET", say.HA + "/api/config", headers={"Authorization": f"Bearer {token}"}), TZ_TIMEOUT)
            config = json.loads(data) if status == 200 else None
        except (*say.ERRORS, asyncio.TimeoutError):
            config = None
        tz = config.get("time_zone") if isinstance(config, dict) else None
        if not (isinstance(tz, str) and IANA.fullmatch(tz)):
            return 502, {"error": "Home Assistant gave no usable time zone"}, {}
        result = await ctx.call(TIME_ZONE, {"tz": tz}, key=TZ_KEY, period=TZ_PERIOD)
        return 200, {"tz": tz, "result": result}, {}
