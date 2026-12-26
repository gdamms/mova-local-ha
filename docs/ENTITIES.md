# mova-local: own Home Assistant entities (spec, replaces the Tasshack integration)

Goal: the add-on publishes, over MQTT discovery, the entities a user actually uses, with the entity ids the Tasshack `dreame_vacuum` integration gives them today. The integration and its local `private_ca` patch (HA-INTEGRATION §9, lost on every integration update) can then be removed, and dashboards and automations keep working.

Status: design only. Nothing in this file is built yet.

## 0. How to read this spec

Conventions and placeholders: `PROTOCOL.md` §0 and `EXTRAS.md` (`<DID>`, `<P>` = entity id prefix, the slug of `device_name`, EXTRAS §4.1). `<base>` = `mova_local/<DID>` (RULES §3).

Evidence tags in this file:
- `[observed]`: seen in the state dump of a running setup (all entities of one robot, fw 4.3.9, taken while docked), in its dashboard page and HA packages, or in this repo's code.
- `[Tasshack]`: read from the source of Tasshack dreame-vacuum v2.0.3 (MIT). File names are given, line numbers are not.
- `[inferred]`: a decision or reasoning of this spec. Everything about Home Assistant's own MQTT platforms is `[inferred]` unless tagged `[HA: <file>]`: no HA source was available when this spec was first written (§12 Q1).
- `[HA: <file>]`: read from Home Assistant core 2026.12.2, `homeassistant/components/<file>`.

"The page" is the user's custom dashboard page. "The packages" are the user's HA packages (notifications, extras, say, assistant). Neither is in this repo.

This file supersedes RULES §3.3 for the `all` discovery set. Where they differ (state mapping, sensor list), this file wins. RULES §3.1 and §3.2 stay as they are.

Reuse, do not rebuild: `robot.call` and `robot.get_properties` (guard, cache), `discovery.py` (HA MQTT client, availability, DID rules, `default_entity_id` pinning), `frames.py`, `forward.saved_map()`, `store.py`, the event store (`events.jsonl`), `extras.py` (6/1 I-frame request), `tables.py`.

## 1. Facts this spec relies on

| Fact | Id or value | Evidence |
|---|---|---|
| Start, pause, dock, stop, locate | actions 2/1, 2/2, 3/1, 4/2, 7/1, `in: []` | PROTOCOL §8 |
| Room clean | action 4/1, piid 1 = `18`, piid 10 = `{"selects":[[room,repeats,suction,water,1],...]}` (compact JSON string) | [Tasshack: device.py `clean_segment`, `start_custom`] |
| Station wash and dry | action 4/4, piid 10 = `"2,1"` go wash, `"1,0"` pause wash, `"1,1"` resume wash, `"3,1"` start drying, `"3,0"` stop drying | [Tasshack: device.py `start_self_wash_base`, `start_washing`, `pause_washing`, `start_drying`, `stop_drying`]; wash pause and resume and drying start and stop are live-tested through the relay (README) |
| Auto-empty | action 15/1, `in: []` | [Tasshack]; README |
| Remote control step | `set_properties` 4.15 = `{"spdv":<velocity>,"spdw":<rotation>,"audio":"true"|"false","random":<0..65534>}` (string) | [Tasshack: device.py `remote_control_move_step`] |
| Map request | action 6/1, piid 2 = `{"req_type":1,"frame_type":"I","force_type":1}` | HA-INTEGRATION §5.1; already sent by `extras.py` |
| Auto-switch settings | property 4.50: a JSON string holding a list of `{"k": <key>, "v": <int>}`; one setting is written as `set_properties` 4.50 = `{"k":"<key>","v":<int>}` | [Tasshack: device.py `set_auto_switch_property`] |
| CleanGenius, route keys | `SmartHost`, `CleanRoute` (`tables.AutoSwitchProperty`) | [Tasshack] |
| Cleaning mode group value | property 4.23, one integer: bits 0-1 mode, byte 1 self-clean value, byte 2 water level. Mode bits: 0 = sweeping and mopping, 1 = mopping, 2 = sweeping, 3 = mopping after sweeping (0 and 2 are swapped against `tables.CleaningMode` on robots with mop pad lifting) | [Tasshack: device.py `split_group_value`, `_update_cleaning_mode`] |
| Mop pad humidity | property 28.1 (wetness level): 5 = slightly dry, 16 = moist, 27 = wet; a robot without 28.1: byte 2 of 4.23, 1 = slightly dry, 2 = moist, 3 = wet | [Tasshack: `_update_water_level`, `_cleaning_mode_changed`]; 16 with "Moist" [observed]; no 28.1 and 4.23 = 0x030000 while the integration showed "Wet" [observed on `dreame.vacuum.r2257o`] |
| Cleaning record | event 4.1; arguments by piid: 1 status, 2 time (min), 3 area (m²), 8 start time (epoch s), 13 completed, 10 a JSON string with `cmc`, `area_clean_detail`, `multime`, `pet` | [Tasshack: types.py `CleaningHistory`]; HA-INTEGRATION §6 |
| Consumables | % and hours: 9.2/9.1 main brush, 10.2/10.1 side brush, 11.1/11.2 filter, 16.1/16.2 sensors, 30.2/30.1 wheel | RULES §3.3 (measured) for the first four; wheel from `tables.py`, [inferred] |

None of these is siid 99, action 4/6, `vendor_lic` or `miIO.restore`. The guard needs no change (§7).

## 2. Architecture

### 2.1 Decision
MQTT discovery from the add-on. No custom integration.

Why:
1. One codebase and one install. A custom integration is a second package in `custom_components`, with its own release and HA-version breakage. That is the maintenance problem this work removes.
2. The add-on already has every part: an HA MQTT client, discovery with pinned ids, the property cache, the guard in the command path.
3. Every platform the consumers need exists in MQTT discovery: `vacuum`, `sensor`, `binary_sensor`, `select`, `button`, `switch`, `camera` [inferred].
4. The only things MQTT discovery cannot give are integration-domain services (`dreame_vacuum.*`). The page calls three of them, and all three map onto `vacuum.send_command` (§2.3). That costs three edited lines in the page (§2.4).

Rejected: a thin custom integration that only registers the three `dreame_vacuum.*` services. It would keep the page unchanged, but it brings back a package to maintain for the sake of three lines.

### 2.2 Shape
- New module `entities.py` (pure): property cache + map model → `{suffix: (state, attributes, available)}`. No I/O, so every state rule is testable offline.
- `discovery.py` gains the `all` set: it publishes configs and states from `entities.py` and routes commands. `discovery_set: all` already exists as an option (RULES §2); it is built here.
- New module `mapimg.py` (pure): saved map frame → room grid, rooms, calibration, PNG bytes (§6).
- Command handlers live next to the existing button handlers and call `robot.call` only.

### 2.3 Services the page uses
The MQTT vacuum gets a `send_command_topic`. HA publishes there on `vacuum.send_command` [inferred]: the bare command string when `params` is absent, else one JSON object `{"command": "<name>", ...params}`. The add-on accepts both forms.

Fixed command table. Anything else is refused and logged by name. There is no pass-through of raw robot calls.

| `command` | `params` | Validation | Robot call |
|---|---|---|---|
| `clean_segment` | `segments`: int or list of ints; `repeats`: int, optional | 1 to 32 distinct room ids, each one a room of the current map (§6.5), else the whole command is refused; `repeats` 1..3, default 1; unknown keys refused; booleans are not ints | 4/1 as in §1, one item per room: `[id, repeats, suction, water, 1]`, `suction` = cached 4.4 (default 1), `water` = the mop pad humidity level 1..3 that the humidity select reads (§5.4: 28.1, else byte 2 of 4.23; default 2). On a robot with a self-wash base the integration sends that level here, not raw 4.5 [Tasshack: `clean_segment`, status `water_volume`; defaults inferred] |
| `remote_control_move_step` | `rotation`: int, `velocity`: int | both required; `rotation` −180..180, `velocity` −300..300 [inferred from the page's values 0, ±45, 180 and 0, 200]; unknown keys refused | `set_properties` 4.15 as in §1. `audio` is `"true"` on the first step after 30 s without one, else `"false"` [Tasshack sends `true` once per session; the 30 s is inferred]. `random` = a fresh random integer |
| `request_map` | none | | §6.4 map request |

- `clean_segment` honours the existing option `select_saved_map_before_room_clean` (PROTOCOL §9) [inferred].
- `vacuum.clean_area` (HA's areas, Home Assistant 2026.5 or later): the vacuum also gets `clean_segments_command_topic` = `<base>/vacuum/clean_segments`, and the state JSON carries `segments` = `{"<map id>_<room id>": <room name>}` for the rooms of the saved map (§6.5) [HA: mqtt/vacuum.py]. HA turns its clean-area feature on with the first state that has segments, keeps the area-to-segment mapping itself, and publishes the mapped ids as one JSON list of strings [HA: vacuum/services.py, mqtt/vacuum.py]. The ids of the current map become one `clean_segment` of those rooms in that order (same validation, defaults and limit). Ids of another saved map are left out, as the integration does [Tasshack: vacuum.py `async_clean_segments`]; so are ids of a room the map no longer has [inferred]. Nothing left, not a JSON list of strings, or no map yet: refused. The map id keeps a room mapped on one saved map from standing in for the same room id on another.
- Only the rooms of the current saved map are offered (the integration offers every saved map's rooms, grouped by map; HA's MQTT vacuum has no group). A renamed, new or removed room, or on a robot with several saved maps a switch to another map, replaces the list, and HA raises its "segments changed" repair until the area mapping is saved again [HA: mqtt/vacuum.py, vacuum/entity.py].
- Refused while the robot is offline. Refusals are logged with the reason and never raised; HA gets no error back over MQTT [inferred]. The page shows its toast on the service call's own result, as it does today.

### 2.4 Edits to the page (exact)
Entity ids stay. Three service calls and the demo hook change:

| Today | After |
|---|---|
| `svc("dreame_vacuum","vacuum_clean_segment",data,{entity_id:E.vac})` | `svc("vacuum","send_command",{entity_id:E.vac,command:"clean_segment",params:data})` (`data` is still `{segments:[...]}` plus `repeats` when above 1) |
| `svc("dreame_vacuum","vacuum_request_map",{},{entity_id:E.vac})` | `svc("vacuum","send_command",{entity_id:E.vac,command:"request_map"})` |
| `svc("dreame_vacuum","vacuum_remote_control_move_step",{rotation:w,velocity:v},{entity_id:E.vac})` | `svc("vacuum","send_command",{entity_id:E.vac,command:"remote_control_move_step",params:{rotation:w,velocity:v}})` |
| demo: `domain==="dreame_vacuum"&&service==="vacuum_clean_segment"` | `domain==="vacuum"&&service==="send_command"&&data.command==="clean_segment"` |

Nothing else in the page changes: it reads states as raw keys, the map through `camera.<P>_map` (`entity_picture`, `updated_at`), and the attributes of §5.1 and §6.5.

### 2.5 Edits to the packages
- `state_translated(<entity>)` returns the raw key once the integration's translations are gone [inferred]. Replace it with `states(<entity>) | replace('_', ' ')`, or with `state_attr('sensor.<P>_error', 'description')` for the error.
- Triggers compare raw keys (`no_error`, `cleaning`, `installed`, `no_warning`); these stay valid (§5).
- `trigger.to_state.attributes.friendly_name` stays the same text if the names of §5 are used.

### 2.6 What goes away with the integration
About 210 other entities (settings switches and numbers, do-not-disturb, per-room selects, saved-map cameras), all `dreame_vacuum.*` services (zones, map edit, room rename, restore map), history maps, the Wi-Fi map, obstacle photos. HA's own room cleaning by area is back as `vacuum.clean_area` (§2.3). The schedule, extra-zone and obstacle endpoints of EXTRAS stay. If one of these is missed later, it gets its own entity here; it is not a reason to keep the integration.

## 3. Rules for every entity

- **E1.** Set: `discovery_set: all` = everything `extras` publishes today (antiscalant, EXTRAS §4) plus the entities of §5. Switching between `extras` and `all` never removes an `extras` entity.
- **E2.** Ids: `default_entity_id` = `<component>.<P>_<suffix>` (vacuum: `vacuum.<P>`), unique id `mova_local_<DID>_<suffix>`, as EXTRAS §4.1.
- **E3.** Names: the entity `name` is today's `friendly_name` minus the device name, for example `Battery Level`, `Self-Wash Base Status` [observed]. The packages print it.
- **E4.** State strings: the lower-case keys the integration exposes today (§5.2). They come from the integration's name tables, which are not always the enum member name (`AUTO_CLEANING` → `cleaning`) [Tasshack: dreame/const.py]. Extract those tables into `tables.py` the same way as before and list the new source files in `THIRD_PARTY_NOTICES.md`.
- **E5.** Attribute `value`: enum sensors carry the raw robot integer as `value` [observed], published on a `json_attributes_topic`.
- **E5b.** Publish order (#12): in every round, attribute topics go out before state topics, so HA applies a new state with its new attributes [inferred from the report].
- **E6.** `unit_of_measurement`, `device_class` and `state_class` are exactly those of §5.2 [observed]. Long-term statistics follow the entity id, so a changed unit would break them [inferred].
- **E7.** Unknown: a value that is missing, not an int where an int is expected, or outside its table publishes no state (as `discovery.py` does today). A table miss on a known int publishes `unknown`. A state function never raises.
- **E8.** Availability: every entity uses `<base>/availability` (robot online). Entities with an extra condition also list `<base>/avail/<suffix>` with `availability_mode: all` [inferred]. HA then shows `unavailable`, which the page tests for.
- **E9.** Retained: configs, states, attributes, availability and the map image are retained. Commands are never retained, and a retained message on any command topic is ignored (§7).
- **E10.** Logs: never a robot payload value (EXTRAS §2.5). Room names and map tails count as payload.
- **E11.** Stale configs: the add-on keeps the list of config topics it has published under `/data`. At the start of each HA session, every stored topic that is not in the current set gets an empty retained payload first. This covers a smaller `discovery_set` (rollback), the end of shadow mode (E12) and a DID change (RULES §3.1, today's `_clear_old`).
- **E12.** Shadow mode: option `discovery_shadow` (bool, default false). When true, the entities of §5 are published as different entities, with the marker in the prefix: unique id `mova_local_<DID>_shadow_<suffix>`, entity id `<component>.<P>_shadow_<suffix>` (`sensor.<P>_shadow_state`, `camera.<P>_shadow_map`; the vacuum is `vacuum.<P>_shadow`). A copy of the page then needs two edits to run against them: its prefix constant and its vacuum id. The `extras` entities are not shadowed. They run beside the integration without touching its ids. This is how every slice is live-tested before cut-over, and it is the only place HA-side behaviour can be checked (§12 Q1).
- **E13.** Id interlock: before the first publish of the real (non-shadow) `all` set, look `sensor.<P>_state` up in HA's entity registry (WebSocket `config/entity_registry/get` at `ws://supervisor/core/websocket`, Supervisor token, EXTRAS §2.6). Not in the registry: free. Platform `mqtt` with this add-on's unique id: ours, published (also when the stored topic list was lost). Anything else holds the ids: publish nothing of `all` and log one error. Otherwise HA would create every entity with a `_2` suffix (RULES §3.1) [inferred]. The check fails closed: an HA error, a timeout or a missing token also publishes nothing of `all`. While blocked or after a failed check it is asked again every 300 s in the same session (safety audit of 9bffad6).
- **E14.** Not copied: icons that change with state, entity categories, translations.

## 4. Where values come from

### 4.1 Properties
Today the integration is the poller: it reads properties through the relay and its replies fill the cache. Without it the add-on must read what it shows.

- At connect and after `dev_start` (existing poll): `CORE`, `EXTRA`, plus a new block `ENTITY`: 4.1, 4.6, 4.17, 4.18, 4.26, 4.40, 4.41, 4.45, 4.50, 4.52, 4.53, 4.58, 4.63, 4.64, 9.1 to 16.2 not yet in `CORE`, 15.3, 15.5, 27.1 to 27.5, 27.15, 28.1, 28.46, 30.1, 30.2 [inferred list: every property §5 names].
- Pushes (`properties_changed`) update the cache as today.
- Safety poll: `CORE` + `ENTITY` every 60 s while a task is open or the robot is off the dock, every 300 s otherwise [inferred]. One poll in flight at a time; a failed poll is logged by type and not retried before the next tick.
- After each command the add-on sends: one read of 2.1, 3.2, 4.1, 4.7, 4.25 and the property written, 2 s later [inferred; Tasshack sets optimistic values instead, not ported].
- Which properties the robot pushes on its own is not known (§12 Q2). The poll intervals shrink or grow once it is.

### 4.2 Derived predicates
Simplified from the integration's status logic [Tasshack: device.py]; each is a pure function of the cache. Unknown inputs make the predicate false.

| Name | True when |
|---|---|
| `washing` | 4.25 is 1 or 5 |
| `washing_paused` | 4.25 is 4 |
| `drying` | 4.25 is 2 |
| `on_dock` | 3.2 is 1 or 3, or `washing`, `drying`, `washing_paused`; and 4.1 is not 3 (back home) |
| `task_open` | 4.7 is neither 0 nor 11, or 4.17 is truthy, or 4.1 is one of 2, 4, 18, 19, 20, 21, 22, 23, 25 |
| `error_code` | 2.2, replaced by 0 when it is not in `tables.ErrorCode`, is the unknown-error or unknown-warning code, is battery-low while 3.2 is 1, or is remove-mop |
| `warning` | `error_code` is in the integration's warning list [Tasshack: types.py `WARNING_ERROR_CODE`] |
| `has_error` | `error_code` ≠ 0 and not `warning` |
| `genius` | the `SmartHost` value in 4.50 is above 0. The integration also requires the mop pads to be on the robot; with the pads left in the station its selects can be available while these are not. Known difference in the shadow comparison |
| `custom` | 4.26 is truthy and not `genius` |
| `mode` | bits 0-1 of 4.23 mapped as in §1 [Tasshack: device.py, the 4.23 change handler] |

`on_dock` is the integration's rule. EXTRAS §1.1 "docked" stays the gate for mop again and voice packs; the two are not merged.

## 5. Entities

Count: the consumers reference 51 distinct ids. 3 are not entities (§5.7), 4 are already published by this add-on, 1 is a camera that is neither the integration's nor this add-on's. That leaves 43 integration entities. The page needs 6 more that the id list missed (the map camera and five `*_time_left` sensors). This spec defines **49 entities**: 1 vacuum, 1 camera, 36 sensors, 1 binary sensor, 6 selects, 3 buttons, 1 switch.

### 5.1 `vacuum.<P>` (name: empty, so the entity carries the device name)
MQTT vacuum, state schema. `supported_features`: `start`, `pause`, `stop`, `return_home`, `locate`, `status`, `fan_speed`, `send_command` [inferred names]. No battery feature (the battery sensor has it). Clean area has no name in this list: HA adds the feature itself once a state carries `segments` (§2.3) [HA: mqtt/vacuum.py].

State JSON on `<base>/vacuum/state`: `{"state": <s>, "fan_speed": <f>}`, plus `segments` (§2.3) once a saved map with rooms is known.
- `<s>` from 2.1 by the integration's table [Tasshack: vacuum.py `STATE_CODE_TO_STATE`], extracted into `tables.py`. In short:

| HA state | Robot states (2.1 names) |
|---|---|
| `cleaning` | sweeping, mopping, sweeping_and_mopping, washing, clean_summon, clean_add_water, remote_control, second_cleaning, human_following, spot_cleaning, shortcut, station_cleaning, draining, auto_water_draining, monitoring, heading_to_extra_cleaning, extra_cleaning, finding_pet, initial_deep_cleaning |
| `docked` | charging, charging_completed, drying, building, water_check, auto_emptying, smart_charging, emptying, dust_bag_drying, sanitizing, sanitizing_with_dry; also waiting_for_task while `on_dock` |
| `returning` | returning, returning_to_wash, returning_install_mop, returning_remove_mop, returning_auto_empty, returning_to_drain |
| `paused` | paused, washing_paused, monitoring_paused, dust_bag_drying_paused, finding_pet_paused, initial_deep_cleaning_paused |
| `error` | error |
| `idle` | idle, unknown, upgrading, station_reset, waiting_for_task off the dock, and every value not in the table |

  The input is the derived state of `sensor.<P>_state` (§5.2), not raw 2.1, so an idle robot on the dock reads `docked` [Tasshack]. The page compares `cleaning`, `returning`, `paused`, `docked`, `idle`, `error` [observed].
- `<f>`: 4.4 as `silent`, `standard`, `strong`, `turbo` (the integration renames quiet to silent) [observed]. `fan_speed_list` is those four.

Commands on `<base>/vacuum/command` (payload = the HA command word [inferred]):

| HA command | Robot call | Evidence |
|---|---|---|
| `start` | `washing_paused` → 4/4 `"1,1"`; else 2/1 | [Tasshack: `start`], simplified |
| `pause` | `washing` → 4/4 `"1,0"`; else 2/2 | [Tasshack: `pause`] |
| `stop` | `drying` and not `task_open` → 4/4 `"3,0"`; else 4/2 | [Tasshack: `stop`]. The page calls `vacuum.stop` to end a wash after a finished task [observed] |
| `return_to_base` | 3/1 | [Tasshack] |
| `locate` | 7/1 | [Tasshack] |
| set fan speed | 4.4 = 0..3 | [Tasshack: `set_suction_level`] |
| send command | §2.3 | |
| clean area (`<base>/vacuum/clean_segments`) | §2.3 | [HA: mqtt/vacuum.py] |

Attributes (`<base>/vacuum/attributes`). Only what the consumers read [observed in the page]:

| Attribute | Value | Source |
|---|---|---|
| `cleangenius`, `cleaning_mode`, `suction_level`, `mop_pad_humidity`, `cleaning_route`, `mop_temperature` | the select's current key with `_` → space and a capital first letter, for example `Deep cleaning`, `Sweeping and mopping` [observed]. Published even when the select is unavailable: the page shows it read-only then | §5.4 |
| `completed_segments` | list of room ids, or null when no task is open | §6.5 |
| `current_segment` | room id under the robot, or null | §6.5 |
| `skip_area_available` | `task_open` and vacuum state is `cleaning` and not `washing` [Tasshack: `skip_area_available`, simplified] | |
| `vacuum_state` | the `sensor.<P>_state` key | [observed] |

Every other attribute of today's vacuum entity (about 190 keys) is dropped.

### 5.2 Sensors
State topic `<base>/sensor/<suffix>/state`. "enum" = E4 + E5.

| Suffix | Name | Source | State | Unit / device class / state class | Extra availability |
|---|---|---|---|---|---|
| `state` | State | 2.1, derived below | enum, `value` = raw 2.1 | | |
| `task_status` | Task Status | 4.7 | enum; `completed`, `cleaning` (1), `zone_cleaning`, `room_cleaning` (3), `spot_cleaning`, `fast_mapping`, `cleaning_paused`, `room_cleaning_paused`, `docking_paused`, … [Tasshack: `TASK_STATUS_CODE_TO_NAME`] | | |
| `battery_level` | Battery Level | 3.1 | int, `value` = same | % / battery / measurement | |
| `charging_status` | Charging Status | 3.2 | `charging` (1), `not_charging` (2), `charging_completed` (3), `return_to_charge` (5); 1 reads `charging_completed` when 3.1 ≥ 28.47 (default 100) [Tasshack; value 1 with state `charging_completed` observed] | | |
| `cleaning_progress` | Cleaning Progress | 4.63 | int | % | `task_open` |
| `cleaning_time` | Cleaning Time | 4.2 | int | min / duration | |
| `cleaned_area` | Cleaned Area | 4.3 | int | m² / area | |
| `current_room` | Current Room | §6.5 | room name; attributes `room_id`, `room_name`, `room_icon` | | a room is known |
| `error` | Error | `error_code` | error name [Tasshack: `ERROR_CODE_TO_ERROR_NAME`], `no_error` for 0; attributes `value`, `faults` (list, `[]` when none), `description` (the name with spaces, capital first letter; the integration's translated sentence is not ported) | | |
| `clean_water_tank_status` | Clean Water Tank Status | 27.1 | `installed` (0, 3), `not_installed` (1), `low_water` (2) | | |
| `dirty_water_tank_status` | Dirty Water Tank Status | 27.2 | `installed` (0), `not_installed_or_full` (1) | | |
| `dust_bag_status` | Dust Bag Status | 27.3 | `installed` (0), `not_installed` (1), `check` (2) | | |
| `detergent_status` | Detergent Status | 27.4 | `installed` (0), `disabled` (1), `low_detergent` (2) | | |
| `station_drainage_status` | Station Drainage Status | 27.5 | `idle` (0), `draining` (1) | | |
| `hot_water_status` | Hot Water Status | 27.15 | `disabled` (0), `enabled` (1) | | |
| `self_wash_base_status` | Self-Wash Base Status | 4.25 | `idle` (0), `washing` (1), `drying` (2), `returning` (3), `paused` (4), `clean_add_water` (5), `returning_to_drain` (6), `returning_for_dry_mop` (7) | | |
| `auto_empty_status` | Auto Empty Status | 15.5 | `idle` (0), `active` (1), `not_performed` (2), `returning` (3) | | |
| `low_water_warning` | Low Water Warning | 4.41 | `no_warning` (0, 1), `no_water_left` (2), `no_water_left_after_clean` (3), `no_water_for_clean` (4), `low_water` (5), `tank_not_installed` (6) | | |
| `drying_progress` | Drying Progress | 4.64 | int | % | `drying` |
| `drying_left` | Drying Left | 4.64, 4.40 | `int((1 − p/100) × hours × 60)`, the full time when p is 0 [Tasshack: `drying_left_time`] | min / duration | `drying` |
| `mop_pad` | Mop Pad | 4.6, 4.52 | `installed` (4.6 = 1 or 3), `mop_installed` (2 or 10), `in_station` (4.6 = 0 and 4.52 is 1 or 4), `not_installed` (0) [Tasshack: `water_tank`, `mop_in_station`, simplified]; no `value` attribute [observed] | | |
| `main_brush_left`, `side_brush_left`, `filter_left`, `sensor_dirty_left`, `wheel_dirty_left` | Main Brush, Side Brush, Filter, Sensor Cleaning, Wheel Cleaning | §1 | int | % | |
| `main_brush_time_left`, `side_brush_time_left`, `filter_time_left`, `sensor_dirty_time_left`, `wheel_dirty_time_left` | `<Part> Time Left` (`Sensor Dirty Time Left`, `Wheel Dirty Time Left`) | §1 | int | h / duration | |
| `cleaning_count` | Cleaning Count | 12.3 | int | x / – / total_increasing | |
| `total_cleaned_area` | Total Cleaned Area | 12.4 | int | m² / area / total_increasing | |
| `total_cleaning_time` | Total Cleaning Time | 12.2 | int | min / duration / total_increasing | |
| `first_cleaning_date` | First Cleaning Date | 12.1 | ISO 8601 UTC from the epoch value; `value` = the epoch | – / timestamp | |
| `cleaning_history` | Cleaning History | event store, 4.1 | start time of the newest record, ISO 8601 UTC; attributes below | – / timestamp | at least one record |

`state` derivation, first match wins [Tasshack: device.py `state`]:
1. `has_error` → `error`.
2. Raw 2.1 = 0 → `charging_completed`.
3. Raw 2.1 = idle: `task_open` → `paused`; else if `on_dock`: `washing` → `washing`, `washing_paused` → `washing_paused`, `drying` → `drying`, 3.2 = 1 below full → `charging`, charging completed → `charging_completed`.
4. Otherwise the lower-case name of the `tables.State` member (the 70 names equal the integration's keys [Tasshack: `STATE_CODE_TO_STATE`, checked]); not in the enum → `unknown`.

`cleaning_history` attributes: one key per record, newest 20 [inferred cap], key = start time as `MM-DD HH:MM` (with the year in front when it is not the current year), value = `{"timestamp": <epoch s, float>, "cleaning_time": "<n> min", "cleaned_area": "<n> m²", "status": "<text>", "completed": <bool>, "cleanup_method": "<text>", "blocked_rooms": {"<room id>": "<reason text>"}, "multiple_cleaning_time": <int>, "pet": <bool>}` [observed; built from the event arguments of §1, Tasshack: device.py `cleaning_history`]. Texts are enum names with spaces and a capital first letter. The page reads `timestamp`, `cleaning_time`, `cleaned_area`, `completed`, `cleanup_method`, `blocked_rooms`. Key times use the container's time zone [inferred; the page ignores the key].

### 5.3 `binary_sensor.<P>_problem` (name: Problem, device class `problem`)
`on` when, first match [Tasshack: device.py `problem_source`]: `error_code` ≠ 0 (type `error`, or `warning` when `warning`); 4.41 above 1 (type `low_water`); 27.1 is 1 or 2, 27.2 is 1, 27.4 is 2, 27.3 is 1 or 2 (type `dock`). Attributes `type` and `code` (the matching state key, with the integration's prefixes `clean_water_tank_`, `dirty_water_tank_`, `detergent_`, `dust_bag_` for dock problems), both null when off [observed].

### 5.4 Selects
State = the current key; `options` fixed; attribute `value` = the raw integer. Command topic `<base>/select/<suffix>/set`. A command whose option is not in `options`, or that arrives while the select is unavailable, is refused.

`mop_temperature` also needs a 28.46 value: a model that never sends it keeps the select unavailable (issue #3). With 4.26 (customized cleaning) on, `custom` hides the global selects on purpose: each room has its own settings (issue #10).

| Suffix | Name | Options | Read | Write | Extra availability (all must hold) |
|---|---|---|---|---|---|
| `cleangenius` | CleanGenius | `off`, `routine_cleaning`, `deep_cleaning` (0, 1, 2) [observed] | `SmartHost` in 4.50 | 4.50 `{"k":"SmartHost","v":n}` | not `task_open` |
| `cleaning_mode` | Cleaning Mode | `sweeping`, `mopping`, `sweeping_and_mopping`, `mopping_after_sweeping` | `mode` (§4.2) | 4.23 with bits 0-1 replaced, the other bytes kept. Refused when 4.23 is unknown | not `genius`, not `custom`, and not (`task_open` with mode `mopping_after_sweeping`) |
| `suction_level` | Suction Level | `quiet`, `standard`, `strong`, `turbo` (0..3) | 4.4 | 4.4 | not `genius`, not `custom`, mode ≠ `mopping` |
| `mop_pad_humidity` | Mop Pad Humidity | `slightly_dry`, `moist`, `wet` | 28.1: below 6 → slightly_dry, above 26 → wet, else moist [Tasshack: `_wetness_level_changed`]. A robot without 28.1 keeps the level in byte 2 of 4.23 (1..3) [Tasshack: `_cleaning_mode_changed`]. Byte 2 is used only once a read of 28.1 came back with an error code or without 28.1 in the answer: until then 28.1 may still come (it is read after the core poll, and the V50 has it). A cached 28.1 wins when both are there [inferred] | 28.1 = 5, 16 or 27; without 28.1, byte 2 of 4.23 = 1, 2 or 3 [Tasshack: `_update_water_level`] with the other bytes kept, from a read of 4.23 right before the write. Refused when that read fails or leaves no level in byte 2 | not `genius`, not `custom`, not `task_open`, mode ≠ `sweeping` |
| `cleaning_route` | Route | `quick`, `standard`, `intensive`, `deep` on the V50 Ultra (`mova.vacuum.r2582a`, the vendor app offers all four in every mode, #29) and on the Dreame L50 Pro Ultra (`dreame.vacuum.r9445a`: `intensive` and `deep` only in `mopping` and `mopping_after_sweeping`, a write in another mode is refused); `quick`, `standard` on other models; values 4, 1, 2, 3 (`tables.CleaningRoute`) | `CleanRoute` in 4.50; on other models 2 and 3 read `standard` when the mode vacuums [Tasshack] | 4.50 `{"k":"CleanRoute","v":n}` | not `genius`, not `custom`, not `task_open`, value above 0 |
| `mop_temperature` | Mop Temperature | `normal`, `warm` (0, 1) [Tasshack; the option list was empty in the dump] | 28.46 | 28.46 | not `genius`, not `custom`, mode ≠ `sweeping` |

- In the dump five of the six were `unavailable` because CleanGenius was on [observed]. The page relies on that: it then shows the vacuum attribute read-only with "managed by CleanGenius".
- These rules are a subset of the integration's [Tasshack: types.py `PROPERTY_AVAILABILITY`]. Scheduled, shortcut, cruising and fast-mapping conditions are not ported.
- After a write, re-read the property (§4.1). A robot code other than 0 is logged; the state shows what the robot reports.

### 5.5 Buttons (payload `press`, as EXTRAS §4.2)

| Suffix | Name | Robot call | Extra availability |
|---|---|---|---|
| `start_auto_empty` | Start Auto Empty | 15/1 | 15.3 is 1 and not `washing` [Tasshack: `dust_collection_available`, simplified] |
| `self_clean` | Self Clean | `washing` → 4/4 `"1,0"`; `washing_paused` → `"1,1"`; else `"2,1"` [Tasshack: `toggle_washing`] | not `has_error` |
| `manual_drying` | Manual Drying | `drying` → 4/4 `"3,0"`; else `"3,1"` [Tasshack: `toggle_drying`] | `drying`, or `on_dock` and not `task_open` and not `washing` and not `washing_paused` |

A press while unavailable is refused. EXTRAS §1.1 applies: a wash can run while a task is open, and resuming then continues the clean [observed].

### 5.6 `switch.<P>_auto_mount_mop` (name: Auto Mop Mounting)
State `on` when 4.45 is 1; attribute `value`. Command → `set_properties` 4.45 = 1 or 0. The page reads the state only.

### 5.7 Ids in the consumers that this spec does not create
- Already published by this add-on (EXTRAS §4): `sensor.<P>_antiscalant`, `sensor.<P>_second_clean_status`, `button.<P>_mop_again_dirty_areas`, `button.<P>_skip_current_area`. Unchanged.
- `camera.<P>_realtime`: a camera defined outside both the integration and this add-on (VIDEO.md). Unchanged.
- `select.<P>_off`, `select.<P>_pointerup`, `select.<P>_slightly_dry`: not entities. A text search of the page built them from an option key or an event name next to the prefix [observed: none exists in the dump].

### 5.8 Settings provider, phase 3 changes (`settings.py`, `station.py`; `all` set, entity category config)
Each row exists only once the robot answered its property (PHASE2 §A). Writes are the vendor app's (reports settings.md, camera.md, tasks.md of phase 3); one set unless noted.

| Suffix | Component | Property | Options / range | Write |
|---|---|---|---|---|
| `auto_empty_mode` | select (changed) | 15.1 | `off`, `standard`, `intelligent`, `low_frequency`, `high_frequency` | `high_frequency` = 15.1 = 4, then 28.95 = 15 as a separate set, when the robot reports 28.95; without 28.95 it stays 5 (Tasshack drops 5 when 28.95 exists, device.py:814-819; the app never sends 5). On the Dreame L50 Pro Ultra (`dreame.vacuum.r9445a`) `high_frequency` = 2 and there is no `intelligent`, as in its app; 4 and 5, written by 0.3.20 and before, read `high_frequency` |
| `auto_empty_area` | number (new) | 28.95 | 5..15 m² | 28.95; available only while `auto_empty_mode` is `high_frequency` (15.1 = 4): the robot answers code 0 to a write in another mode but keeps its value (live 06/12) |
| `detergent_a` | switch (new) | 28.44 | | 28.44 = 1/0 |
| `detergent_b`, `detergent_c` | select (new) | 28.45, 28.76 | `off`, `standard`, `high` (0..2) | Setting one non-zero first writes the other to 0 (own set) when it is non-zero. Nothing is written on read: the live robot reported both 1 at once (06/12), and both are shown as read |
| `drying_time` | select (changed) | 4.40 | adds `4h`; no `1h` on `dreame.vacuum.r9445a`, as in its app (listed only while the robot reads 1) | unchanged (28.27 = 0 with it while silent drying is on) |
| `intelligent_stain_cleaning` | switch (new) | 28.83 | | 28.83, then a second set of 4.22 value 8 to the same value. Unavailable while 4.22 value 2 is off |
| `obstacle_crossing_mode` | select (new) | 28.38 | `hurdle` (0), `synchronized_dual_leg` (1) | 28.38 |
| `carpet_cleaning` | select (changed) | 4.36, 4.33 | adds `ignore` when 4.33 is reported; reads `ignore` while 4.33 is not 1 | a mode: 4.33 = 1 (only when it is not 1) and 4.36 in one set; `ignore`: 4.33 = 0, or 3 when 4.12 = 1 |
| `ai_obstacle_detection` | switch (changed) | 4.22 value 2 | | off while value 8 or 28.18 is on: 4.22 without 2 and 8, 28.18 = 0, 28.83 = 0 |
| `dynamic_obstacle_cleaning` | switch (changed) | 28.18 | | on while 4.22 value 2 is off: 4.22 \| 2 and 28.18 = 1 |
| `ai_pet_detection` | switch (changed) | 4.22 value 16 | | the app's pet care: 4.22, 4.50 `PetPartClean` (when in the list) and, on, 15.1 = 2 |
| `video_prompt_level` | select (new) | 4.50 `MonitorPromptLevel` | `weak` (0), `strong` (1), `quiet` (2) | 4.50 |
| `mopping_type` | select (new) | 4.50 `CleanType` | `daily` (0), `accurate` (1), `deep` (2) | 4.50. Not built when 4.50 also lists `CleanRoute`: the route select covers it [Tasshack: select.py `MOPPING_TYPE`]. Tasshack also needs a self-wash base and no custom mopping route (a flag of its model table); neither is checked here. Unavailable while `task_open` [Tasshack: types.py `PROPERTY_AVAILABILITY`] |
| `auto_recleaning`, `auto_rewashing` | select (new) | 4.50 `SmartAutoMop`, `SmartAutoWash` | `off` (0), `deep_cleaning` (1), `all_modes` (2) (`tables.SecondCleaning`) | 4.50. Built when 4.50 lists the key. A negative value reads `off`: r9445a answers -2 after 2, then 0 |
| `voice_assistant_language` | select (changed) | 7.10, 7.15 | the codes of 7.15 (comma list) plus the current 7.10; today's fixed list without 7.15 | 7.10; with 7.5 = 1 first in the same set when the assistant is off |
| `acknowledge_self_clean_error` | button (new, `station.py`) | 28.32 | available while 28.32 ≠ 0 | 28.32 = 0 |

Retired (dropped from the table; the E11 sweep empties their retained configs at the next start, as `multi_floor_map` was): switch `streaming_voice_prompt` (became `video_prompt_level`) and switch `obstacle_crossing` (28.38 = 0 is the hurdle mode, not off; became `obstacle_crossing_mode`). A suffix cannot change component, so each successor has a new suffix.

Routes (peer class `ha`):
- `GET /api/settings/dnd`: 5.4 read fresh, `{"periods": [...], "max": 5}`.
- `POST /api/settings/dnd`: `{"op":"add","start","end","enabled"?}`, `{"op":"edit","id","start"?,"end"?,"enabled"?}` or `{"op":"delete","id"}`. Add and edit write the whole list (the app writes one item; that the robot merges by id is unproven, and the whole list is right either way). New items carry the live key set `id, en, st, et, wk 127, ss 0`, id = highest + 1, at most 5, start ≠ end. Delete is action 5/1 `[{piid 4, value: "<id>"}]`; the first period is the `dnd` switch and is not deleted here. 5.4 is read again after the call and returned.
- `POST /api/settings/time_zone` with `{}`: HA core's own `time_zone` (`/api/config` through the Supervisor) as `miIO.config_tz {"tz": name}`, validated by guard R20. No zone from the caller reaches the robot.

### 5.9 Camera and tease-pet providers, phase 3 (`camera.FillLight`, `teasepet.py`; `all` set)
Tease-pet sounds live-tested 06/12 (code 0 for all five, 4.22 unchanged). Fill light live-tested 06/12 (auto off = 40, level 60, auto on = 101). Calls and rules: EXTRAS §4.8 and §4.9.

| Suffix | Component | Property / call | Exists when | Available when |
|---|---|---|---|---|
| `video_fill_light` | number (40..100 %, config) | 10001.9; write 10001/3 piid 9 | 10001.9 has been read | a real-time viewer is open and the value is 40..100 |
| `video_fill_light_auto` | switch (config) | 10001.9 = `"101"`; off writes `"40"` | 10001.9 has been read | a real-time viewer is open |
| `tease_pet_meow`, `tease_pet_woof`, `tease_pet_footsteps`, `tease_pet_purring`, `tease_pet_tick_tock` | button | 7/2 piid 4 = 684..688 (4.22 bit 16 set first when off) | 4.22 reads as an int | 4.22 reads as an int; one sound per 5 s |
| `take_photo` (`takephoto.py`; also `vacuum.send_command` `take_photo`, no params) | button | camera viewer opened (PIN verify, monitor start), then 10001/1 piid 5 `{"operType":"takephoto","operation":"start","session"}` (vendor app main_models_Monitor.js:165-170), viewer closed; reply logged (live 08/12: code 0, `/data/image/upload/20261208071009207.jpg`); on code 0 with such a path, before the pwd proof, its album file becomes the photo canary (asked for 15 s later, RULES R22), else an album check in 60 s | `camera_pin` is set | `camera_pin` is set. Refused (log + `take_photo.error` in `/api/state`, nothing sent) unless finished on the dock and not in remote control, no enabled DND period (5.4) covers the add-on's local time, and the camera has a PIN (no "no PIN" marker, no PIN latch) |

### 5.10 Photo export (`photo_export.py`; `all` set, only with the option `photo_export` on)
Built in (discovery.py), not through the provider seam: the seam has no `image` or `event` component, and an event must not be retained. Not tested against a real Home Assistant yet.

| Suffix | Component | Topic | Payload |
|---|---|---|---|
| `last_photo` | image (name: Last photo, `content_type: image/jpeg`) | `image_topic` `<base>/image/last_photo/image`, attributes `<base>/image/last_photo/attributes` | the newest exported JPEG, retained (so HA shows it after a restart), sent when it changes; at most 1 MB (`IMAGE_MAX`). Attributes: the sidecar |
| `photo` | event (name: Photo, `event_types` `pet`, `obstacle`, `album`) | `state_topic` `<base>/event/photo/event` | one non-retained JSON per exported photo: `event_type` plus the sidecar fields (`type`, `type_name`, `room_id`, `room_name`, `x`, `y`, `possibility`, `object_id`, `robot_path`, `exported_at`, `time_source`, `file`). Queued (30 at most) while HA's broker is away |

Album export (`album.py`, option `album_export`, RULES R22): the same two entities. Each album file fires `event_type` `album` with `module`, `size`, `robot_timestamp`, `robot_path`, `exported_at`, `file`; a `.jpg` also becomes the "Last photo" image (a `.gif` does not: the image entity is `image/jpeg`).

Trigger (`photo_export.finished_on_dock`): `state` (§5.2) is `charging`, `charging_completed`, `drying`, `dust_bag_drying` or `waiting_for_task` (docked, waiting for a task or the next charging slot), `on_dock`, no `task_open`, not `washing` or `washing_paused`, and the robot online, held for 60 s. 2.1, 3.2 and 4.7 must be cached, and they and 2.2, 4.1, 4.17, 4.25 (when cached) updated after the last robot connect (`robot.connected_at`): a cache from before a reconnect never counts; a pass runs once after start and again after any other state was seen.

## 6. The map

### 6.1 What the robot sends
- Frames: URL-safe base64 → zlib → 27-byte header, `width × height` pixel bytes, JSON tail (PROTOCOL §7). `frames.decode` already returns all three, with robot and charger pose, grid size, width, height, left and top.
- Saved map: upload `/9`, `mapstr[].map` is one frame. `forward.saved_map()` returns the first decodable entry; the entities use the entry of the current map (`curr_id`, PROTOCOL §7) and fall back to the first [inferred: how `curr_id` names an entry is checked in slice 6]. Live frames: property 6.1 pushes while the robot moves, type `I` (full) or `P` (difference to the previous frame); a 6/1 request returns one or names an upload (6.3) (HA-INTEGRATION §5.1).
- Docked, the robot answers a 6/1 request with nothing (HA-INTEGRATION §5.2).

### 6.2 Approach: rooms from the saved map, pose from live headers
The page draws the robot, the charger and the room pins itself, as SVG over the image [observed]. From the image it needs only the room shapes. So:

- The image is rendered from the **saved map** alone. It changes when upload `/9` changes, which is rare.
- Robot pose, progress and current room come from the **header and tail of each live frame**. No live pixel is decoded, so `P`-frame merging, the hardest part of the integration's map code, is not needed.

What the integration's `map.py` does, and what is taken:

| Integration feature [Tasshack: dreame/map.py] | Here |
|---|---|
| Frame decode, header fields, `origin` in the tail overriding left and top | used (`frames.py`; `origin` added) |
| Saved-map pixel → room id, wall | used, §6.3 |
| Room list: bounding box, label point, name from `seg_inf`, colour index | used, §6.5 |
| Calibration points | used, own geometry, §6.6 |
| `combinecleanedarea`, `combinenotcleanedarea` → completed and pending rooms | used, §6.5 |
| `P`-frame pixel merge, live/saved map combination (`rism`), cleaned-area tint | skipped |
| Path (`tr`), robot and charger icons, obstacles, furniture, carpets, no-go zones, virtual walls, thresholds, curtains, router | skipped: not in the image, not in the attributes |
| Map rotation (`mra`), colour schemes, crop and padding, text and icon rendering | skipped: the image is unrotated; calibration stays consistent |
| Saved-map list, recovery maps, history maps, Wi-Fi map, map editing | skipped |
| AES-encrypted frames (`,<key>` suffix) | refused as today (`frames.decode` raises); the map then stays on its last image |

### 6.3 Pixels
The integration has five pixel layouts and picks one from the frame type, the tail and a map version [Tasshack: `decode_map_data_from_partial`]. Which one this robot's saved map uses is not known (§12 Q3, slice 6). The three that can apply to a saved map:

| Layout | Applies when [Tasshack] | Room id | Wall | Other |
|---|---|---|---|---|
| A, saved | default for an `I` frame | `p & 0x3F`, 1..63 | bit 7 set (with room id 0: plain wall; with a room id: that room's border) | bit 6 = carpet |
| B, frame map | tail `fsm` = 1 | `p >> 2`, 1..60 | `p >> 2` = 63 | 62 floor, 61 unknown, `p & 3` = 3 carpet (HA-INTEGRATION §5.2) |
| C, version 3 | tail has `saveMapId`, `cover`, `diff` or `curtain` | `p & 0x1F`, 1..30 | bits 5-6 = 1 or 2 (3 = hidden) | bit 7 = carpet; id 31 = floor without a room |

Output of the decoder for any layout: a grid `room[x][y]` with 0 outside, 1..63 room, 254 floor without a room, 255 wall. A room border pixel counts as its room for the bounding box and as wall for the image.

Pixel index: `pixels[width × y + x]`, with `y` growing with the robot's y axis [Tasshack]. The image is flipped vertically (§6.6).

### 6.4 Refresh
- Image: re-render when the saved map's file changes (the existing stat key of `forward.saved_map()`), and once at start.
- Live frames: every decodable 6.1 push updates pose, completed and pending rooms. Attributes are republished at most once per discovery tick (2 s).
- Map request (6/1, §1): once when the vacuum state becomes `cleaning`; again when a task is open and no frame arrived for 60 s [Tasshack: HA-INTEGRATION §5.1 step 5]; and on the `request_map` command. At most one request per 3 s; a request while one is waiting for its reply is dropped. A reply that names an upload instead of carrying a frame is read from the upload store when it lands (the mechanism of EXTRAS §4.3).
- No request while docked with no task: the robot does not answer, and the saved map is enough.

### 6.5 Rooms and room-based values
From the saved map frame:
- Room ids: every id with at least one pixel.
- Box, in mm [Tasshack: `get_segments`, `Segment.calculate_coords`]: `x0 = left + minx × grid`, `y0 = top + miny × grid`, `x1 = left + maxx × grid + grid`, `y1 = top + maxy × grid + grid`, with `minx..maxy` the pixel bounds of the room. Acceptance: equal to the `rooms[id].x0..y1` of the integration's **saved-map** camera (`camera.<P>_map_1`) for every room. The current-map camera (`camera.<P>_map`) shows boxes from the live map, which differ from the saved map by one grid cell on several rooms [observed]; the page will get the saved-map boxes, which only moves a tap-fallback box by one cell.
- Label point `x`, `y` (mm): the middle of the longest run of the room's pixels on the row through the middle of its box, at the centre of that pixel [inferred; the integration's search differs]. The page only uses it as a seed and fallback.
- From tail `seg_inf[<id>]` [Tasshack]: `type` (int), `index` (int), `name` (base64 of a UTF-8 custom name), `nei_id` (neighbour ids).
- `name`: the custom name; else the type's English name plus ` <index + 1>` when index is above 0; else `Room <id>` [Tasshack: `Segment.set_name`]. Type names from the integration's table, extracted (E4). The page translates these names itself.
- `color_index` 0..3: rooms in ascending id order, each takes the lowest index no already-coloured neighbour has; neighbours from `nei_id`, else from pixel adjacency [inferred; simpler than the integration's ordering]. It only has to agree with the image.

Current room: the room of the grid cell under the robot pose; if that cell is no room, the smallest room box that contains the pose; else none.

Attributes of `camera.<P>_map` (the page reads all of these) [observed keys]:

| Attribute | Value |
|---|---|
| `rooms` | object keyed by room id (string): `{"room_id": <int>, "name": <str>, "custom_name": <str, only when set>, "type": <int>, "index": <int>, "color_index": <int>, "x0", "y0", "x1", "y1", "x", "y"}` (mm, ints). Today's per-room settings keys (`cleaning_times`, `suction_level`, `floor_material`, …) are dropped |
| `calibration_points` | §6.6. Never null once an image exists (it was null in the dump, because the integration fills it on first render) |
| `vacuum_position` | `{"x": <mm>, "y": <mm>, "a": <degrees>}` from the newest live frame header; the charger position while `on_dock`; null when the header holds 32767 [Tasshack] |
| `charger_position` | same shape, from the saved map header; null when 32767 |
| `completed_segments`, `pending_segments` | lists of room ids: the one-element items of tail `combinecleanedarea` and `combinenotcleanedarea` of the newest live frame [Tasshack: `_split_combined_areas`]; null when no task is open |
| `updated_at` | ISO time of the last **image** change. The page reloads the image when this changes, so pose updates must not touch it |
| `map_id` | saved map id (header) |

`vacuum.<P>` gets `completed_segments` and `current_segment` from the same model. `sensor.<P>_current_room` state = the room `name`; `room_icon` is a fixed `mdi:home-outline` [inferred; nobody reads it].

### 6.6 Image
- Indexed PNG written with `zlib` and `struct` from the standard library: signature, `IHDR` (8-bit, colour type 3), `PLTE`, `tRNS`, one `IDAT` (filter 0 on every row), `IEND`, CRC from `zlib.crc32`. About 25 lines. No Pillow: an `apk add py3-pillow` would add a native dependency for something a palette image does not need [inferred].
- Palette: 0 outside, alpha 0; 1 wall, mid grey; 2 floor without a room, light grey; 3..6 the four room colours for `color_index` 0..3.
- Contract with the page's `roomShapes()` [observed]: outside has alpha below 200; each `color_index` is one flat colour; room colours have a channel spread (max − min) of at least 25 and differ from each other by more than 7 in RGB distance; wall and floor greys have a spread below 25. Choose the four fills with a spread of at least 60 and a pairwise distance of at least 40. The colours are this project's own.
- Scale `S` = 4 image pixels per grid cell, nearest neighbour; `S` drops to 2, then 1, while `width × height × S²` exceeds 4,000,000 [inferred]. No padding, no crop.
- Image pixel of cell (x, y): columns `x × S .. x × S + S − 1`, rows `(height − 1 − y) × S ..` (flipped, so the picture matches the app).
- Calibration: three entries, for the robot points (0, 0), (1000, 0), (0, 1000): `{"vacuum": {"x": vx, "y": vy}, "map": {"x": mx, "y": my}}` with `mx = int((vx − left) / grid × S)`, `my = int((top + height × grid − vy) / grid × S)` [format: Tasshack `_calculate_calibration_points` and the page's `affine()`; geometry: this spec].
- Published as an MQTT `camera` (not `image`: the page builds its URL from `camera.<P>_map`): `topic` = `<base>/camera/map/image`, raw PNG bytes, retained; `json_attributes_topic` = `<base>/camera/map/attributes`. Name `Current Map`. The entity state is `idle` instead of today's timestamp; the page falls back to `updated_at` [observed]. If HA shows a broken image with raw bytes, switch to `image_encoding: b64` (§12 Q1).
- Size: a flat palette image of a home is a few tens of kB; cap at 1 MB and log if exceeded (`mqtt_codec.MAX_PACKET` is 2 MiB).
- Until a saved map decodes: no image, no attributes, camera unavailable through `<base>/avail/map`.

## 7. Safety

1. Every robot command in this spec goes through `robot.call`, origin `INTERNAL`, like the existing discovery buttons. The guard is unchanged.
2. New robot calls, all checked against `guard.py` as it is (methods `action`, `set_properties`, `get_properties`; scalar values; no siid 99):

| Call | Value type |
|---|---|
| actions 2/1, 2/2, 3/1, 4/2, 7/1, 15/1 | `in: []` |
| action 4/1 | piid 1 int, piid 10 string |
| action 4/4 | piid 10 string |
| action 6/1 | piid 2 string (already used) |
| `set_properties` 4.4, 4.23, 4.45, 28.1, 28.46 | int |
| `set_properties` 4.15, 4.50 | string |
| `get_properties` of §4.1 | |

3. Nothing reads or writes siid 99, and nothing sends `miIO.restore`, `vendor_lic`, `wifi.info` or action 4/6. No entity, attribute or command exposes a factory, self-check or water-check function (R12), and no consumable reset is added.
4. Fixed payloads only: handlers build the robot params from validated ints and table keys. No HA string reaches the robot except through a table lookup. `send_command` is a closed table (§2.3).
5. Retained messages never trigger a command: every command topic is subscribed at QoS 0, a message with the retain flag is dropped, and nothing is replayed after a reconnect (as `discovery.py` does for presses today).
6. Rate limits, per command class, from the time the previous one was sent:

| Class | Rule |
|---|---|
| `stop`, `pause`, `return_to_base`, remote step 0/0 | never dropped, never delayed |
| remote step (non-zero) | at most one per 200 ms; a newer one replaces a waiting one |
| `clean_segment` | one per 5 s; excess refused |
| `request_map` | one per 3 s; excess dropped silently |
| each select, switch, button, `start`, `locate`, fan speed | one per second per topic; a newer value replaces a waiting one; presses in excess are dropped |
| all classes together | 20 robot commands per 10 s; excess refused and logged once per window, except the first row |

7. Remote-control watchdog: 2.5 s after the last non-zero step with no newer step, the add-on sends one 0/0 step itself [inferred: the page repeats every second while a button is held, so silence means the link or the page is gone].
8. Web port, peer allowlists, logs: unchanged. This spec adds no HTTP endpoint.
9. Public repo: fixtures are built by code. No captured frame, room name, id or coordinate from a real home goes into tests or docs (RULES §5).

## 8. Migration and rollback

The integration and the new entities cannot hold the same ids. A disabled config entry still keeps its entities in the registry, so disabling is not enough [inferred]: the ids are free only after the entry is deleted.

Before cut-over (no downtime): slices 1 to 7 run in shadow mode (E12) beside the integration, and their states are compared with the integration's.

Cut-over, robot docked and idle:
1. Take a full HA backup (it holds the entity registry and the integration's config entry).
2. Note the states of the entities of §5 for the check in step 8.
3. Delete the integration's config entry in HA (Settings → Devices & services). Leave its files in `custom_components`, patch included: that is the rollback path.
4. Check that `vacuum.<P>` and `sensor.<P>_state` no longer exist.
5. Add-on options: `device_name` as EXTRAS §4.1, `discovery_set: all`, `discovery_shadow: false`. Restart the add-on. It clears the shadow configs (E11), passes the interlock (E13) and publishes.
6. Check that no entity id ends in `_2` and that every id of §5 exists.
7. Apply the page edits (§2.4) and the package edits (§2.5). Exclude `camera.<P>_map` from HA's recorder: its attributes (the whole `rooms` object) change with every pose update, and the integration excluded them itself [Tasshack: recorder.py] [inferred for MQTT entities].
8. Compare with step 2. Then: locate, one room clean from the page, pause, dock.

Rollback:
1. `discovery_set: extras`, restart the add-on: E11 clears the `all` configs and HA removes those entities.
2. Add the integration again (same login to the local API as before; its files and patch were never touched).
3. Revert the page and package edits.
4. If ids come back with a suffix, restore the backup of step 1.

History: recorder history and long-term statistics follow the entity id, so they continue across the swap if E6 holds [inferred].

## 9. The stand-in cloud API after the integration is gone

| Part | After cut-over |
|---|---|
| Robot MQTT broker, robot queries, upload server, event store | stay: the robot needs them |
| Saved-map file `/9`, live 6.1 frames | stay: now read by `mapimg.py` |
| HTTPS API on 13267 (login, device, OTC, `sendCommand` relay, props, history, key-value store, download URL, `/files/`, device file) | kept unchanged for the rollback window. Then one new option `integration_api` (bool, default true) turns the listener off; set it to false once rollback is no longer wanted |
| `/status/` copy to the integration topic, map-id rewrite, synthetic I-frame, path collection (`forward.py`) | same switch; harmless with no subscriber |
| Obstacle photo flow (action 4/6 on `getDeiviceFile`) | never triggered without the integration, except by the gallery page and by `photo_export` (§5.10). The ledger and guard rules stay |
| Integration patches (HA-INTEGRATION §9) | no longer needed |

Nothing is deleted from the code in this work.

## 10. Config and packaging
- New options: `discovery_shadow` (bool, default false, E12); later `integration_api` (bool, default true, §9). `discovery_set: all` exists.
- `homeassistant_api: true` is already set; E13 uses it.
- `Dockerfile` unchanged: standard library only.
- `THIRD_PARTY_NOTICES.md`: add the integration files the new tables come from (`dreame/const.py`, `dreame/types.py`, `vacuum.py`).

## 11. Build order

Offline tests use the existing harness and fakes (`tests/conftest.py`, the fake robot of `test_robot.py`) and code-built fixtures: frames from `frames.encode`, a synthetic two-room map. Each test is written red first. Live tests are short, in shadow mode, with the robot docked unless noted, and stop on any state outside the expected set (EXTRAS §12).

| # | Slice | Offline acceptance tests | Live test |
|---|---|---|---|
| 1 | Name tables (E4), predicates (§4.2), `entities.py` for sensors and the binary sensor, `ENTITY` poll block and safety poll | Every value → key pair of §5.2 and §5.3 as a table test, the irregular ones included (`task_status` 1 → `cleaning`, 3 → `room_cleaning`; `low_water_warning` 1 → `no_warning`; `clean_water_tank_status` 3 → `installed`; `charging_status` 1 at full battery → `charging_completed`). The four `state` derivation rules. A non-int or missing value gives no state and never raises. `drying_left` at 0, 50 and 100 %. `cleaning_history` from three synthetic 4.1 events: keys, newest state, `blocked_rooms`. The poll reads `ENTITY` in blocks of 12; no second poll starts while one is in flight | With the integration still running: log (ids only) which properties arrive by push during one clean, to settle §12 Q2 |
| 2 | Discovery of slice 1 in shadow mode; E11 stale-config clearing; E13 interlock | Each config carries the name, unit, device class, state class and `default_entity_id` of §5. Shadow ids carry `_shadow` in the prefix (E12) and the `extras` entities keep their ids. Extra availability topics follow their predicate. A smaller set or shadow → off publishes an empty retained payload to exactly the dropped topics. Interlock: fake HA answers 200 → nothing of `all` is published and one error is logged; 404 → published | Shadow sensors next to the integration's: every state of §5.2 and §5.3 equal, while docked and during one clean. Turning shadow off removes the entities |
| 3 | Vacuum entity, its commands, buttons, switch, rate limits | State table of §5.1 for every `tables.State` member. Each HA command publishes the exact robot call, branches included (`start` while `washing_paused`, `stop` while drying). A retained command publishes nothing. Rate limits: 30 `locate` in one second → one robot call; `stop` during a flood still goes out. A press on an unavailable button publishes nothing | Shadow vacuum: locate; start, pause, dock; auto-empty; wash start and pause; drying start and stop; auto-mount switch off and on |
| 4 | Selects | Read and write for each row of §5.4. `cleaning_mode` keeps bytes 1 and 2 of 4.23 and swaps 0 and 2. `mop_pad_humidity` thresholds. Availability matrix (`genius`, `custom`, `task_open`, mode). A write while unavailable or with an unknown option publishes nothing | With CleanGenius off: change each select once and back; compare the robot's value with the integration's entity. With CleanGenius on: five are unavailable |
| 5 | `send_command` table | Bare string and JSON object forms. `clean_segment`: exact 4/1 payload for two rooms and `repeats` 2; an unknown room id, 33 rooms, `repeats` 0, a boolean id or an extra key → nothing published. Remote step: exact 4.15 string, `audio` true only on the first step, bounds refused, 0/0 never dropped, watchdog sends one 0/0 after 2.5 s. An unknown command name publishes nothing | From the HA developer tools on the shadow vacuum: one room clean, then dock; remote control forward and stop with the robot off the dock |
| 6 | Map probe (read-only tool, no entity) | For a code-built frame of each layout A, B, C the probe prints the header fields, the tail key names (never values), a pixel histogram and the room boxes each layout would give | Run it on the stored saved map. The layout whose boxes equal the `rooms` attribute of the integration's saved-map camera (§6.5) for every room is the one to build (§12 Q3). Also records whether `seg_inf` is in that tail (Q4) |
| 7 | `mapimg.py`, the camera, room attributes, `current_room`, segment attributes, map requests | Synthetic two-room map: boxes, names (custom, typed, fallback), colour indexes differ for neighbours. PNG: decodes with a test-only reader to the expected palette indexes, outside alpha 0, flipped rows, scale fallback. Calibration maps the three points to the expected pixels, and the page's affine applied to a room box lands on that room's colour. Pose from a live header; 32767 → null; completed and pending from a tail. `updated_at` unchanged by a pose-only update. Map request: once on `cleaning`, again after 60 s of silence, never twice within 3 s | Shadow camera: the image shows every room; room boxes equal the integration's saved-map camera; open a copy of the page pointed at the shadow ids and check pins, taps and the robot marker during one room clean |
| 8 | Cut-over (§8) | none | §8 steps 1 to 8 |
| 9 | `integration_api` switch (§9), after the rollback window | Off: port 13267 is not opened, the robot side still passes its tests | One day of normal use |

Rough effort, in agent hours: slice 1 three, 2 three, 3 three, 4 three, 5 three, 6 two, 7 seven, 8 one plus the user's time, 9 one.

## 12. Open questions

| # | Question | How to settle |
|---|---|---|
| 1 | HA's MQTT platforms: the exact `send_command` payload, the vacuum feature names and command words, raw bytes on an MQTT camera, attributes on a camera, `availability_mode`, removal and re-creation on an empty config | Slice 2 and 3 in shadow mode; read the HA MQTT docs for the installed version first. Until then every such statement here is [inferred] |
| 2 | Which properties the robot pushes without being asked, and how soon | Slice 1 live test (push log during one clean). Then fix the poll intervals of §4.1 |
| 3 | Pixel layout of the saved map (A, B or C) | Slice 6 probe against the room boxes of the integration's saved-map camera |
| 4 | Is `seg_inf` (types, names, neighbours) in the saved map's tail, or only in live frames? | Slice 6. If only live: cache it from the first live `I` frame under `/data` |
| 5 | Does the robot upload `/9` again by itself after a map edit or a new room split, with no integration asking? | After cut-over, rename a room in the vendor-free path (EXTRAS) or watch the file time across a few cleans. If not: request it with 6/1 after each finished task |
| 6 | Do live frames carry a usable pose in the header while only `P` frames arrive, and `combinecleanedarea` in every tail? | Slice 7 live test; if progress keys come only in `I` frames, request one every 60 s during a task |
| 7 | Remote control: does the robot need `audio: "true"` on the first step to enter remote mode? | Slice 5 live test, both ways |
| 8 | `wheel_dirty` piids: is 30.2 the percentage and 30.1 the hours? Both read alike in the dump | Compare with the integration's two wheel sensors after the next clean changes one of them |
| 9 | `mop_temperature` options on this model (the dump had none while unavailable) and whether 28.46 accepts a write | Slice 4 live test with CleanGenius off |
| 10 | Does a deleted and re-added integration entry get its old entity ids back (rollback step 2)? | Expected yes, since its ids derive from the device name; the backup of §8 step 1 covers a no |
| 11 | The 4/1 `suction` and `water` items: does this robot apply them to the room clean, or does it use its own settings (and ignore them under CleanGenius)? | Slice 5 live test with CleanGenius off: clean one room with humidity `wet`, then `slightly_dry`; 28.1 must be unchanged afterwards |
