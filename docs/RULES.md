# mova-local: hard rules, config options, entities (clean-room spec)

Conventions, evidence tags, and placeholders: see `PROTOCOL.md` §0.

## 1. Hard rules

Every rule must be enforced in code, not only in docs. The debug command endpoint (§4) included.

### R1. Never send `miIO.restore`
- The firmware registers this method [observed]. What it does on this robot was not tested. Treat it as a factory restore or unbind that would cost the local setup [inferred].
- Keep a method denylist containing it. Apply the denylist to every path that can reach the robot: the integration relay (sendCommand), the debug endpoint, internal calls. The same holds for R2, R3 and R4: one guard in front of the robot publish, not one per caller.

### R2. A robot file upload deletes the robot's copy: allowlist only
- Action siid 4 aiid 6 (`name`, `object`, `pwd: ""`) makes the robot upload a file. With an empty `pwd`, the firmware's upload hook deletes the original after HTTP 200 [unverified].
- Pulls of config files have deleted the robot's region and IoT-flag files once. That broke the Tencent SDK and needed a re-pair in the vendor app [unverified].
- Allowed `name` values, nothing else:
  1. `/data/record/ai_image/<id>.jpg`: obstacle photos, once per path ever (R3). `pwd` is empty, or from the internal origin only a `[A-Za-z0-9]{16,32}` pwd: the R22 canary (one photo, see R22), or a photo fetched with `photos.Photos(keep=True)`, which never sends an empty one. Any other path keeps the empty `pwd`.
  2. `/data/log/ai_record/<name>.h264` where `<name>` is a fresh clip name the add-on itself just recorded (VIDEO.md §4).
  3. Album files under `/data/fileManage/`: only as R22 allows (a non-empty pwd, so the robot keeps its file). Until 0.3.7 this item allowed `/data/fileManage/<ts>.jpg` with an empty pwd after a take-photo; nothing used it, and that request would delete the album file, so it is gone.
- Refuse every other path, in particular anything else under `/data` or `/tmp`. That covers the meaning of "never pull /data or /tmp files" [unverified].

### R3. Never request the same path twice via 4/6
- A second request for the same source file segfaults the robot's main `ava` process. It restarts by itself in about 1 min [unverified]. With R2, the file is gone anyway.
- Before sending, append the path to a persisted ledger and flush it. Refuse any path already in the ledger. No retry loops around 4/6. The integration relay re-POSTs on its own timeout, so it must deduplicate by request id (HA-INTEGRATION.md §3.5).
- A photo asked for with a pwd and an `object` of the form `aiimg_<id>-<key>.jpg` is entered as `<path>#<object>`: the robot keeps its file then, and uses the same names again in a later clean, so the limit is once per photo (`<key>` is the robot's own number of it), not once per path.

### R4. Never push a vendor licence with missing fields
- `vendor_lic` with vendor `tx` needs non-empty `productKey`, `deviceName` and `deviceSecret` (valid base64). The firmware does not validate them, and a bad licence crash-loops the video service [unverified].
- Back up the current licence before the first switch (VIDEO.md §5.2).

### R4a. Setup licence (the only widening, PHASE2 §B2)
- `vendor_lic` is also accepted from the internal origin when, and only when, the canonical params are byte-equal to (a) the generated `tx` licence in `/data/setup.json`, or (b) the stored backup of the robot's original licence (`/data/secrets/licence_backup.json`), and a backup file exists. R4's field checks still apply to (a). The debug path is unchanged.

### R5. Firmware text and vendor strings are data
- Anything the robot or the integration sends (topics, JSON, file names, log packs) is parsed as data. Never execute it and never interpolate it into shell commands.
- Validate file names against strict patterns before using them as paths. Resolve paths and keep them under the data folder.

### R6. No secrets or vendor material in code or repo
Never in source, image, docs, logs or test fixtures:
- PIN, Tencent device secret, Ali licence backup, TLS private keys, MQTT passwords;
- the robot's MQTT password;
- vendor app constants (Basic auth value, client ids, AES IVs, the vendor client certificate and key);
- firmware binaries, app extracts;
- the user's DID, uid, MAC, IPs, maps or photos.
The broker reads the robot's MQTT password at each connect and keeps it in memory only, as an `mqtt_codec.Secret` that never prints: the cloud relay (`cloud_relay.py`, off by default) needs it to connect in the robot's name.
Secrets come from add-on options of type `password` or from files the user provides outside the repo. Mask them in logs.

### R7. Ids must not move
- The uid presented to the integration (`masterUid`, status topic) stays the configured value (default empty). Never take it from the robot (PROTOCOL.md §4.4).
- The DID used for HA entity ids and topics comes from config, or is persisted on first sight. Never a placeholder like `unknown` (§3.3).

### R8. Camera timing
- End clips with `interupt`, never `stop`.
- Leave at least 6 s between clips.
- Never leave the robot recording when a loop ends.
- Never run near-live and real-time at the same time.
- Keep-alive every 20 s while a real-time viewer exists; send monitor `end` when the last viewer leaves, or at most 20 s later so that the next viewer can go on with the same monitor. Clips and PIN commands end it first (VIDEO.md §5.7).

### R9. Never serve the wrong file as a map
No "newest upload" fallback for a missing object name. Return empty and log it (HA-INTEGRATION.md §3.9).

### R10. DNS scope
Only rewrite the MOVA names listed in PROTOCOL.md §1 (and the Tencent names when real-time video is on). Other Dreame devices may still need the real `*.dreame.tech` [unverified].

### R11. Packaging lessons
- The robot dials port 19974. If the add-on maps a container port to host 19974, keep that mapping. A Supervisor network update replaces the whole port map, and losing 19974 takes the robot offline [unverified]. Simplest: listen on 19974 directly.
- Optional string options use schema `str?`. An empty value with schema `url?` stopped the add-on [unverified].

### R12. Never write to the factory service (siid 99)
- Writing 99.8 (`{"bittest":[N,0]}`) starts a factory test item, whatever the app or an integration labels it ("water check", "station self-check", "self repair") [observed fw 4.3.9: item 19 put the robot in factory mode, 2.1=109, looping a voice prompt for ~50 min; stop, charge, `bittest [0]` and lifting it off the dock did not exit; only a power-cycle did].
- The same service holds other test and factory switches (99.1, 99.9, 99.25, 99.35 test status, 99.11 debug, 99.28 pairing, 99.51, 99.90); what writing them does is unverified [inferred: same risk].
- The guard denies every `set_properties` item and every `action` on siid 99, from every origin, debug endpoint included. Reads stay allowed.

### R13. Map edits: closed key table (PHASE2 §B2)
- Action 6/2 carries exactly one `in` item, piid 4, a string holding a JSON object without duplicate keys. Every top-level key is in a closed table (`guard.FREE_KEYS`, `guard.TICKET_KEYS`); any other key is denied. The guard publishes its own canonical re-serialisation, never the caller's string.
- Phase 3: `asa` and `hide_sneak` (low-lying areas) are free keys. `carpetmaterial` and `carpettassel` are denied: the app never sends them. `cm` passes only as an empty object with a plain integer `mapid` from 0 to 2^31 - 1, ticket or not: `mapid` -1 deletes the open temporary map.
- Phase 3 slice F: `mapfurniture_v2` (the full furniture list of a saved map that carries `funiture_info`) and `obstacleconfirm` (pet furniture confirmed from an obstacle photo) are free keys. The v1 `mapfurniture`/`mfet` form is denied: mova-local does not build it.
- A 6/2 reply counts as done only when no `out` item has piid 6 above 0 (the app's own check). Above 0 the edit is refused: the route answers 502 and the journal line is voided. No piid 6 item: accepted and logged "map edit reply unconfirmed" until live test T0 shows the shape [unverified].

### R14. Tickets for irreversible calls
- The ticket keys of a 6/2 edit (`msr`, `dsrid`, `cw`, `cm`), a write of 6.10 and a mapping start (4/1 with piid 1 = 21, or piid 1 = 2 and piid 10 = `"3"`) need a one-use ticket: `guard.issue_edit(kind, digest)`, sha256 of the canonical params, valid 120 s. Honoured from the internal origin only; from the relay and the debug endpoint these calls are denied. Tickets are issued only by ingress routes after a typed confirmation (PHASE2 §B4).
- Phase 3 adds three ticket kinds: `pin` (PIN change, R17), `shortcut` (shortcut delete, R17) and `multi_floor` (6.7 write, R18).

### R15. Map restore only from our own vault
- 6.10 passes only as the single item of its call, with exactly `map_id` (int) and `map_url`, and `map_url` equal to `http://<advertise_host>:<upload_http_port>/mapvault/<name>` for a name the vault issued under the same ticket. 6.16 (restore from data) is denied from every origin.

### R16. Engineering switches
- `set_properties` on siid 28 piids 23, 26, 31, 33, 34, 41, 79, 85, 93, 94, 103, 108 (health-check and alarm blocking, sensor shielding, test, demo, store and memory-reset switches) is denied from every origin [inferred from their names; on fw 4.3.9 the first six exist, the others answer code -1].
- Phase 3: 28.13 (obstacle video overlay) and 28.35 are debug-page writes in the app; they are denied too. Reads stay allowed.

### R17. Secrets and lock-outs stay internal
- Action 10001/5 (licence read: its reply holds the device secret), action 10001/4 (camera PIN: only the internal PIN verify is sent; setting a PIN can lock the camera) and action 4/8 (shortcuts) pass from the internal origin only, never from the relay or the debug endpoint. A debug `vendor_lic` push also needs the stored licence backup.
- On siid 10001 only actions 1 to 5 are sent (video, audio, fill light, PIN, licence read). Action 10001/7 is the vendor override on the app's debug page and is denied, and no 10001 property is ever written.
- 10001/4 is one item. Piid 1102 is the PIN verify (keys among `oldcode`, `lazymode`, `session`). Piid 1101 (PIN change) needs a ticket of kind `pin` and exactly `oldcode`, `newcode`, `session`. Since 0.3.2 four more forms pass, internal origin only, each with exact keys: 1100 `{session}` (PIN state read), 1103 `{session}` with a ticket of kind `pin_remove` (removes the PIN; the robot deletes its pictures), 1101 `{newcode, session}` with a ticket `pin_set` (first PIN), 1104 `{value 0|1, session}` with a ticket `pin_arm` (button reset). Every other piid or form is denied from every origin.
- 4/8 is one piid 10 item holding `{"cmd", "params"}`. `cmd` is one of `EDIT_COMMAND`, `GET_COMMANDS`, `GET_COMMAND_BY_ID`, `GET_COMMAND_AREA_IDS`; `params` is an object. `EDIT_COMMAND` needs `type` as an integer 1 to 4, and type 4 (delete a shortcut, class X) needs a ticket of kind `shortcut`.
- A wrong PIN answer (1102 reply `{"code": 1}`) or a locked camera (`{"code": 3}`) stops every further verify: the add-on keeps a latch in `pin_latch.json` until the PIN changes or the latch is cleared. Five wrong verifies lock the camera. An unknown reply shape is logged and video goes on as before [unverified until T0].

### R18. Multi-floor switch
- A write of 6.7 (multi-floor maps) goes alone in its call, value 0 or 1, with a ticket of kind `multi_floor`, so from the internal origin only. With it off, deleting one map deletes all of them.

### R19. No automation
- Action 4/1 with piid 1 = 28 (automation: the app reaches it only from its debug page and its AI chat) is denied from every origin. Piid 1 of 4/1 must be a plain integer from 0 to 65535: a string, a float or a larger number is denied, because the firmware may read `"0x1c"` or a 32-bit wrap as 28 or 21.

### R20. Camera fill light, tease sounds, time zone
- Action 10001/3 is one piid 9 item whose value is `{"value": "40"}` to `{"value": "101"}` (a string; 101 = auto), with an optional `session`. Anything else is denied.
- Action 7/2 takes no input (test sound) or one piid 4 item with a sound 684 to 688 (meow, woof, footsteps, purring, tick-tock).
- `miIO.config_tz` is sent from the internal origin only, with exactly `{"tz": <IANA zone name>}`.

### R21. Album probe
- `get_file_memory` (no params) and `get_file_data` with exactly `{"type": "list"}` pass from the internal origin and the debug endpoint only. The robot reads `get_file_data`'s fields beside `method`. No file is ever requested that way, and `delete_file_data` is not on the method list (R1).

### R22. Album export: keep-original uploads only
- Firmware analysis (07/12, fw 4.3.9) [the original being kept: seen live with an obstacle photo on r9445a, fw 4.3.9_1911]: action 4/6 with a NON-EMPTY `pwd` makes the robot upload an encrypted copy from `/tmp` (AES-128-ECB, key MD5(pwd)) and delete only that copy; the original is kept (`fds_hook.sh` 265-279, 363, 405). With an EMPTY `pwd` it deletes the original. The robot pastes `pwd` into a shell line. It ignores a repeated `object` for 86000 s.
- A 4/6 whose `name` contains `fileManage` goes to this rule only, never to R2: internal origin only; `pwd` matches `[A-Za-z0-9]{16,32}` (never empty); `object` is `album_<32 hex>.<ext>` with the file's extension (`json` for the index), never used before; `name` is exactly `/data/fileManage/conf.json`, or `/data/fileManage/<name>` with `<name>` matching `[0-9A-Za-z_-]{1,64}\.(jpg|gif)` AND listed in the last conf.json the add-on read (`guard.issue_album`).
- Rate limits, from the persisted request log `album_requests.jsonl` (time, name, object; never the pwd), appended and fsynced before the publish, fail closed: conf.json at most once per 10 min, each file at most 3 requests per 24 h. A clock set back only makes the limit stricter. Only a torn LAST line of the log (a crash mid-append, never published) is tolerated, and cut off; any other malformed line denies every album request until the file is fixed or moved by hand. The R3 ledger does not apply (the file is not deleted). Everything else in R2 and R3 is unchanged; a non-empty `pwd` on any path other than an album file or an obstacle photo (R2 item 1) stays denied.
- Action 14/1 (album file key: the robot RSA-OAEP encrypts its key with the public key it is sent) passes from the internal origin only, as one piid 5 item whose value is the base64 (no armour) of a DER SEQUENCE, at most once per 24 h and 3 times in all: each one is logged in `album_key_requests.jsonl` (fsynced, before the publish, same strict reading); removing that file by hand allows more. This also denies 14/1 from the relay (the Tasshack integration's own exchange, with `integration_api` on) and the debug endpoint. The add-on stores the sealed reply (0600) before decrypting it (OAEP only, the key must be 16 printable characters) and retries a failed decrypt from that stored reply, never with a new 14/1.
- Album uploads and 14/1 are denied while `album_export` is off or `album_iv` is empty.
- The photo canary: before `/data/pwd_proven` holds, the one album upload allowed is the file a Take photo just made. `guard.issue_photo_canary` takes only a Take photo reply path, exactly `/data/image/upload/<17 digits>.jpg`, and records `/data/fileManage/<same>.jpg` with the firmware the robot reports and the time in `/data/photo_canary.json` (never from user input; a new take replaces it unless one was sent less than 24 h ago and has no result). That 4/6 passes from the internal origin only, with a `[A-Za-z0-9]{16,32}` pwd and a fresh `album_<32 hex>.jpg` object, while album export is on, not halted, `/data/pwd_canary_failed` does not exist, the record's firmware is the one reported now, no other canary (an obstacle photo or an earlier canary request, less than 24 h old) waits for its upload, and that name was never in `album_requests.jsonl` (once ever; logged there before the publish). conf.json, every other album name and 14/1 stay denied until the proof. The arrival proves the pwd branch when its ECB layer opens with MD5(pwd) and either gives a JPEG (not encrypted at rest yet) or strips exactly one full padding block from a whole number of blocks (the at-rest CBC file); then `pwd_proven` is written and the file is decrypted and saved like any album file (it counts as exported). A plain arrival, an ECB layer that does not open, or one that does not strip one full block writes `pwd_canary_failed` and halts. CBC failing after the proof keeps the proof; the arrival stays in quarantine with its pwd for one retry.
- The canary: album uploads (except the photo canary) and 14/1 are denied until `/data/pwd_proven` holds the firmware version the robot reports now. The add-on writes it the first time an obstacle photo fetched with a pwd arrives ECB-encrypted and decrypts to a JPEG. So the pwd branch is proven on a file the robot deletes anyway before any album file is asked for. The canary is one photo at a time and once per firmware: a pwd is sent on an obstacle photo only while album export is on with an `album_iv`, the robot has reported its firmware version, `pwd_proven` does not hold it, `/data/pwd_canary_failed` does not exist, the album is not halted, and no other canary request (less than 24 h old) waits for its upload. Every other photo request keeps the empty pwd. An arrival that is neither plain nor decryptable writes `/data/pwd_canary_failed` (removed by hand only) and halts the album. A photo already in the R3 ledger, or with a pwd request in flight, is never requested again; its pwd is recorded before the send, never replaced, and dropped only when the guard denied the request or the robot answered a non-zero code (never after a publish: offline once ledgered, a robot error or a timeout, since the upload can still come; offline before the guard, with nothing ledgered, drops it). A late album index is never reused.
- The halt: album uploads and 14/1 are denied while `/data/album_halted` exists, while `/data/album_export.json` exists but does not parse, or when writing the marker failed: then the reason goes into `album_export.json` under `"halted"` (removed by hand only); if that fails too, a flag in memory refuses until restart and an ERROR is logged. The marker is written (fsynced) before anything else when an upload comes back without the pwd layer: an obstacle photo fetched with a pwd that arrives as a plain JPEG (the photo is still saved), a conf.json arrival that parses as any JSON, a file arrival with JPEG/GIF magic, an album arrival that its pwd does not open (ECB, checked on its own, before and without the file key), or one that decrypts at rest without the ECB step. Only the owner clears it, by removing the file by hand.
- No upload is unlinked unless it was decrypted and saved. On any failure or unexpected content it is moved to `/data/album_quarantine/` (0700; the newest 50 files / 200 MB are kept). Leftover album uploads of earlier requests go there too; a plain one, or one its recorded pwd does not open, also halts. A file that failed for a reason that may pass (openssl did not run, no file key yet, a write error) keeps its pwd: the next pass decrypts that quarantined copy once before asking the robot again. openssl not running never counts as a missing pwd layer. A `.gif` that opens but fails the GIF block check (`bad_gif`) is not exported: the upload is kept for one retry as above, and its decrypted bytes go to the same folder (`bad_<name>`) for inspection. One that came back without the pwd layer halts first and is saved as it came, like any file in that case.
- The add-on itself never builds an album request without a pwd (`album.AlbumExport._fetch` refuses) and never calls `delete_file_data`.

## 2. Config options

Option names are proposals. Defaults are the values that work for this robot.

### Robot and integration identity
| Option | Type | Default | Purpose |
|---|---|---|---|
| `device_id` | str? | `""` (set it) | Robot DID. Used for topics, the device record, entity ids (R7). If empty, learn it from the first `device_<DID>` CONNECT and persist it to `/data`. |
| `device_uid` | str? | `""` | uid presented to the integration (`masterUid`, status topic). Keep empty. |
| `device_model` | str | `mova.vacuum.r2582a` | model in topics and the device record. Also picks per-model entities: on `mova.vacuum.r2582a` the Route select offers `intensive` and `deep` (#29), so set your robot's own model |
| `region` | str | `eu` | region in topics, login reply, API host name |
| `vendor` | list(mova\|dreame) | `mova` | cloud the robot was paired with (PROTOCOL.md §1): API domain, robot broker shard, discovery manufacturer. Dreame also needs `broker_port` 19973 |
| `device_name` | str | `MOVA V50 Ultra` | name in the device record and discovery |
| `mac` | str? | `""` | MAC in the device record (the integration can match on it) |
| `device_ip` | str? | `""` | only this IP may connect as `device_*` (PROTOCOL.md §4.1) |

### Network
| Option | Type | Default | Purpose |
|---|---|---|---|
| `advertise_host` | str? | `""` | `<HA_IP>`, reachable by the robot; used in `bindDomain`, upload URLs and the DNS answers. Empty = the primary address from the Supervisor's network info, else the default-route address (shown on the setup page) |
| `bind_host` | str? | `""` | bind address of the uploads, API and DNS listeners instead of `advertise_host`. Set it when the robot reaches this host through a port forward, so `advertise_host` is not an address of this host; two different addresses of this host fail the preflight check. With `hub`, set this host's own address, not `0.0.0.0`: STUN and the gateway bind it and our client uses it as its agent, while the robot is still told `advertise_host` (VIDEO §5.5). `0.0.0.0` opens the uploads and API ports, which have no authentication, on every interface |
| `integration_host` | str? | `""` | broker host in the integration's `bindDomain` instead of `advertise_host` (Tasshack v2.0.4+ only takes the port from it, HA-INTEGRATION.md §1). Set it when Home Assistant cannot reach `advertise_host`, e.g. a port forward only the robot's traffic passes through. Also the address the integration's API and MQTT names resolve to (built-in DNS, its pre-flight check and the setup page recipes) |
| `broker_port` | port | `19974` | robot MQTT (TLS); also the port in `bindDomain` |
| `api_port` | port | `13267` | integration HTTPS API |
| `upload_http_port` | port | `19980` | robot uploads, plain HTTP |
| `web_port` | port | `8099` | UI, camera streams, diagnostics. Binds 127.0.0.1 and the Supervisor network address only (PHASE2 §C3). The sidebar page uses a second port that the Supervisor picks (`ingress_port: 0`, #32), on the Supervisor network address only |
| `integration_api` | bool | `false` | the Tasshack integration's HTTPS API on `api_port` and its broker clients. Off: 13267 does not listen and the broker refuses every client id but the robot's |
| `dns` | list(off\|on) | `off` | built-in DNS on `advertise_host`:53/udp for the robot's cloud names (PHASE2 §D3). Not a house resolver |
| `dns_check_resolver` | str? | `""` | IPv4 address of the DNS server the pre-flight DNS checks ask, for example AdGuard Home or Pi-hole on another host than the router (#17). Loopback, broadcast, multicast and link-local addresses are refused: the robot cannot ask them. Empty = the default gateway |

### TLS
| Option | Type | Default | Purpose |
|---|---|---|---|
| `tls_cert_file` | str? | `""` | PEM chain for the broker, and for the API unless it has its own pair; user-supplied, outside the repo (PROTOCOL.md §3) |
| `tls_key_file` | str? | `""` | matching private key; user-supplied. Both empty (and none uploaded on the setup page) = setup mode: only the web port, the checks and the DNS run |
| `api_tls_cert_file` | str? | `""` | PEM chain for the API on `api_port` only, for example from the user's own CA (HA-INTEGRATION.md §9.1). Never shown to the robot. Read only with `integration_api` on |
| `api_tls_key_file` | str? | `""` | matching private key. Both empty = the API uses `tls_cert_file` and `tls_key_file`; only one set = configuration error |

### HA MQTT discovery (optional)
| Option | Type | Default | Purpose |
|---|---|---|---|
| `mqtt_host` | str? | `""` | HA's MQTT broker. Empty = the Supervisor's `mqtt` service (the Mosquitto add-on) with its port, user and password; a service name this container cannot resolve becomes 127.0.0.1. No service and no value = no discovery entities. |
| `mqtt_port` | port | `1883` | |
| `mqtt_username` | str? | `""` | |
| `mqtt_password` | password? | `""` | |
| `discovery_prefix` | str | `homeassistant` | |
| `ha_url` | str? | `""` | without the Supervisor only (DOCKER.md): Home Assistant's API, `http://127.0.0.1:<port>` or `http://[::1]:<port>` (literal: the image's musl may ask DNS for `localhost`), port 1-65535. Ignored when `SUPERVISOR_TOKEN` is set; refused (logged) when not loopback |
| `ha_token` | password? | `""` | a long-lived access token used with `ha_url`; never logged |
| `entity_id_check` | bool | `true` | ask Home Assistant before publishing the entity ids (ENTITIES E13). `false` publishes them unchecked: for installs without the Supervisor (DOCKER.md), after the user checked `sensor.<P>_state` |
| `discovery_set` | list(extras\|all) | `all` | `all` = the full set in §3 (the default since 0.2.0, when the integration API went off by default). `extras` = only what the Tasshack integration lacks (antiscalant sensor + reset), for setups that still run it with `integration_api` on. |

### Behaviour switches
| Option | Type | Default | Purpose |
|---|---|---|---|
| `synthetic_iframe` | bool | `false` | serve a saved-map I-frame when the robot is docked (HA-INTEGRATION.md §5.2) |
| `select_saved_map_before_room_clean` | bool | `false` | PROTOCOL.md §9 |
| `map_layout` | str? | `""` | saved-map pixel layout `A`, `B` or `C` (ENTITIES.md §6.3); empty = picked from the map's tail |
| `obstacle_photos` | bool | `true` | answer `getDeiviceFile` via one 4/6 per photo (HA-INTEGRATION.md §7) |
| `photo_export` | bool | `false` | after each task (robot finished and on the dock for 60 s) and once after start, copy the live map's new obstacle and pet photos to `photo_export_dir` with a JSON sidecar; HA image "Last photo" and event "Photo" (ENTITIES §5.10). Photos come through the gallery's `photos.Photos` (R2, R3 unchanged); a ledgered path not on disk is skipped without a call; with `obstacle_photos` off only cached photos are exported. At most 30 fresh requests per pass, 1 s apart; a fresh request that brings no JPEG ends the pass and holds fresh requests for 6 h unless that photo arrives late |
| `photo_export_dir` | str | `/media/mova/photos` | `/media` or a folder under it (no `..`), for `photo_export`; the add-on maps `/media` read-write and never creates the first folder under `/media` (a share's mount point). A network share added in HA with usage "Media" appears under `/media/<share name>` |
| `album_export` | bool | `false` | needs `photo_export`. Every 15 min while the robot is finished on the dock: `get_file_memory`; when the figure changed (never when it is 0), conf.json and each file not exported yet through R22 uploads, one at a time, 1 s apart, 20 per pass, stopping at the first failure (a file failing 3 passes in a row waits until the figure changes; after failed checks it backs off up to 6 h); nothing before the R22 canary has passed; saved to `<photo_export_dir>/album/<YYYY-MM-DD>/<name>` with a `.json` sidecar, never overwritten. The album key comes once from 14/1. Needs `album_iv` and the `openssl` CLI (in the image). Tested on the robot on 08/12 (two photos) |
| `album_iv` | password? | `""` | for `album_export`: the album IV, a constant of the robot's firmware, as 32 hex characters (the hex of its 16 bytes). Not in this repository (R6): the user supplies it. Empty = the album export does nothing and asks the robot for nothing |
| `external_app` | bool | `false` | `vacuum_card.py`: over MQTT, the saved maps, the path under way, the settings and path of past cleans, the photos of the objects found (fetched with a pwd, R3), and map edits, schedules and mapping with an answer per request. For a dashboard card or an app outside Home Assistant. Leave its sensors out of the recorder: their attributes are large |
| `map_destructive` | bool | `false` | class X map edits (merge, split, delete, temporary map, restore, mapping) on the ingress page. Q1 passed live 06/12 (restore of a vault archive brought a renamed room back, map image byte-identical); merge and split passed live 06/12 (then a restore to the pre-test archive); delete, temporary map and mapping are not tested live. Per-room settings (cleanset) and the cleaning order were found cleared after the run that included them, and were written back by hand. Each one takes a vault backup first |

### Camera
| Option | Type | Default | Purpose |
|---|---|---|---|
| `camera_pin` | password? | `""` | PIN; needed by every camera path |
| `camera_pin_remove` | bool | `false` | PIN state read, PIN removal, button reset and first PIN set on the ingress page (EXTRAS §6.7). Run live once 06/12 |
| `camera_pin_change` | bool | `false` | the PIN change on the ingress page. The PIN must then live in `setup.json`, not in `camera_pin`. T5 passed live 06/12 (old to new and back, video after each) |
| `rt_url` | str? | `""` | hub FLV URL. Empty with `hub` on = the built-in hub, `http://127.0.0.1:18080/live.flv`; empty with `hub` off = real-time off. Use `str?`, not `url?` (R11). |
| `ledger_import_file` | str? | `""` | a list of robot paths already requested by an earlier setup (one `/data/...` path per line, e.g. under `/ssl/mova_local/`). Merged into the ledger at every start, before anything listens; a bad file stops the start (R3). |

### Built-in Tencent hub (optional)
| Option | Type | Default | Purpose |
|---|---|---|---|
| `tx_product_key` | str? | `""` | `<PK>` |
| `tx_device_name` | str? | `""` | `<DN>` |
| `tx_device_secret` | password? | `""` | `<SECRET>` (base64, 16 bytes or more; 12 or more with `hub_stock_licence`) |
| `hub` | bool | `false` | run the built-in hub in this add-on: TLS-PSK broker on 8883, STUN on 20002/udp, hub HTTP on 127.0.0.1:18080 (PHASE2 §C) |
| `hub_passthrough` | str? | `""` | `host:port` for 8883 peers that are not the robot (another add-on moved off 8883); empty = they are closed |
| `hub_gateway` | off \| on \| reset | `off` | answer the robot's Tencent gateway calls on port 80 of the hub (VIDEO §5.8); `reset` hands the robot back to the Tencent gateway |
| `hub_gateway_port` | port | `80` | where the gateway listens. The robot always calls port 80: change it only behind a port forward from 80 to this port |
| `hub_stock_licence` | bool | `false` | real-time video with the robot's own `tx` licence when its secret is 12 to 15 bytes (VIDEO §5.2). Only the hub takes the short secret; R4 is unchanged, and the setup page refuses generate, switch and rollback while it is on |

The `tx_*` triple, `advertise_host`, `device_ip`, `camera_pin`, `dns` and the TLS pair may instead come from `/data/setup.json` (the setup page); a non-empty option wins, group by group.

### Other
| Option | Type | Default | Purpose |
|---|---|---|---|
| `log_level` | list(debug\|info\|warning\|error) | `info` | |

### Persistent files under `/data`
| File | Content |
|---|---|
| `uploads/` | robot uploads, photo cache |
| `events.jsonl` | event store |
| `kv.json` | key-value store |
| `ai_image_requests.txt` | 4/6 ledger (R3) |
| `photo_export.json` | robot paths of the photos `photo_export` already copied (newest 5000), so none is exported twice |
| `album_export.json` | album file names `album_export` already copied (newest 5000), the storage figure of the last complete pass, and per-file failure counts (parking). One that exists but does not parse counts as halted |
| `album_requests.jsonl` | every album 4/6 request: time, robot path, object (R22 rate limits); never the pwd |
| `album_key_requests.jsonl` | every 14/1 sent: time (R22: once a day, 3 in all; remove by hand to allow more) |
| `album_halted` | exists = album export halted (R22); holds the reason. Remove it by hand, after checking the robot's album, to resume |
| `pwd_proven` | the R22 canary passed: an obstacle photo or the photo canary fetched with a pwd came back encrypted; holds the firmware version it passed on (another version: not proven) |
| `photo_canary.json` | the R22 photo canary: the album file of the last Take photo (name, firmware, time taken, time sent, result); written by `guard.issue_photo_canary` only |
| `pwd_canary_failed` | the R22 canary photo came back neither plain nor decryptable: no more pwds on photos, album halted. Remove by hand |
| `album_quarantine/` | uploads kept after a failure or unexpected content (0700, newest 50 files / 200 MB) |
| `secrets/upload_pwds.json` | the pwd, time and robot path of each 4/6 sent with one, until its upload is opened (0600, never logged) |
| `secrets/album_rsa.pem` | the add-on's RSA key for the 14/1 exchange (0600) |
| `secrets/album_key_reply` | the robot's sealed 14/1 reply, stored before it is decrypted (0600) |
| `secrets/album_file_key` | the robot's album file key, once obtained (0600, never logged) |
| `map_path.txt` | collected path of the current or last clean (ENTITIES §6.7) |
| `obstacles.json` | the live map's last obstacle list, for `sensor.<P>_obstacles` after a restart |
| `device_id` | if learned, not configured |
| `live/` | HLS segments, throwaway |
| `setup.json` | values the setup page manages (0600) |
| `pin_latch.json` | the last wrong or locked PIN answer (code, failed tries, a hash that tells a changed PIN apart; never the PIN). While it holds, no PIN verify is sent |
| `secrets/licence_backup.json` | the robot's original camera licence, read once (0600, never served again) |
| `tls/` | an uploaded certificate pair (0600) |
| `map_edits.jsonl` | class R map edits with their inverse (undo list) |
| `room_edits.jsonl` | per-room settings, order and floor edits with their inverse |
| `mapvault/` | copies of the robot's recovery uploads (PHASE2 §B3) |

## 3. HA MQTT discovery entities

Publish on HA's broker (not the robot broker). Base topic `<prefix>/<DEVICE_ID>`, for example `mova_local/<DID>`. Unique ids `mova_local_<DID>_<object>`. Retained discovery configs under `<discovery_prefix>/<component>/mova_local_<DID>_<object>/config`. All share one device block (identifiers, name, manufacturer, model, firmware version) and the availability topic [observed].

### 3.1 Lesson: ids must be fixed at start
- The reference built its base topic, client id and unique ids from a DID that was still the placeholder `unknown` until the robot connected. After setting a fixed DID, every entity was created again with a `_2` suffix. The stale `unknown` configs had to be cleared from the broker and the entities renamed back [unverified].
- So: build discovery only once the DID is known from config or from the persisted file. If the DID ever changes, publish empty retained payloads to the old config topics first.

### 3.2 Availability
`<base>/availability` = `online` / `offline`, retained. The MQTT will (last will) is `offline`. Republish it from the robot's connection state on every change [observed].

### 3.3 Entities (`all` set; `extras` = antiscalant sensor and reset button only)
Vacuum:
- `vacuum`: state schema, state topic `<base>/vacuum/state`, commands `start`, `stop`, `pause`, `return_to_base`, `locate`, attributes JSON (snapshot without the full property dump), battery from the battery sensor [observed].
- Command mapping:

| HA command | Action |
|---|---|
| start | 2/1 |
| stop | 4/2 |
| pause | 2/2 |
| return_to_base | 3/1 |
| locate | 7/1 |

  [observed]

Sensors: one entity each, value as text on `<base>/sensor/<obj>/state`, retained [observed]:
| Sensor | Source |
|---|---|
| battery % (device class battery) | 3.1 |
| status text (state enum name) | 2.1 |
| error (enum name, or "no error") | 2.2 |
| cleaned area m² | from the table |
| cleaning time min | from the table |
| suction, water, cleaning mode (enum names, lower case) | from the table |
| main brush %, side brush %, filter %, sensor % | consumables 9.2, 10.2, 11.1, 16.1 [measured fw 4.3.9: brushes keep % at piid 2 and hours at piid 1; filter and sensor are the other way round] |
| antiscalant % | 31.2 (Tasshack hides it; this is the reason for `extras`) [observed] |
| total area, total time, total count | 12.x |

Selects:
- suction, water, mode. Options = the lower-case enum names, minus `unknown`. A command sets the property to the enum value [observed].

Buttons, payload `press` on `<base>/button/<obj>/press` [observed]:
| Button | Action |
|---|---|
| locate | 7/1 |
| auto-empty | 15/1 |
| wash mop | 4/4, sometimes sent with empty `in`; the app sends piid 10 `"2,1"` for "go wash", so the empty form is unverified [unverified] |
| reset antiscalant | 31/1 |

Vacuum state from the robot state enum (2.1), by category [observed]:
| Robot states | HA state |
|---|---|
| any cleaning state (sweeping, mopping, sweep+mop, second / spot / extra / initial-deep cleaning, floor maintaining, sanitizing), and leaving dock | cleaning |
| idle, waiting for task, building map, upgrading, and any unknown value | idle |
| paused, washing paused, monitoring paused | paused |
| error | error |
| returning (any variant), entering dock | returning |
| charging, charging completed, smart charging | docked |

Take enum values from Tasshack `types.py`, English entity names only.

## 4. Diagnostics and debug endpoints (web port / ingress only)

These are optional and must never be reachable from outside the LAN:
- `GET /api/state`: snapshot. Online = a `device_*` session exists in the broker right now [observed].
- `GET /api/diagnostics`: broker clients and their subscriptions, a ring buffer of the last 300 events (connects, subscribes, commands, results, uploads, API calls), and the upload list [observed].
- `GET /api/file/<path>`: read-only download from `uploads/`, path contained [observed].
- `POST /api/command` (`action` / `method`+`params` / `set` / `get`): a debug relay to the robot. It must apply R1-R4 (denylist, 4/6 allowlist and ledger, licence validation). A non-zero robot `code` is reported as failure [observed].
- Ingress: strip the `/api/hassio_ingress/<token>` prefix before routing [observed].
- Not carried over: a room editor UI (`/rooms`, `/api/rooms`, `/api/map.png`). The integration covers rooms.

## 5. Publication checklist (product repo)
1. Run a secret scanner (for example gitleaks) on the repo: 0 findings.
2. grep for the DID, uid, MAC, LAN IPs, the Tencent product key and the old uid: 0 hits. Run one positive control first so the grep is proven able to match.
3. No vendor binaries, licences, certificate keys, app or firmware extracts.
4. Tasshack changes: publish as a patch file only (MIT; keep its notice).
5. Tencent xp2p library: a download instruction only.
