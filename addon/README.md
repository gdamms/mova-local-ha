# MOVA Local (Home Assistant add-on)

MOVA Local stands in for the MOVA cloud on your own network. It runs the MQTT broker your robot connects to, the plain HTTP server that takes the robot's map and photo uploads, and (optional) the hub for real-time video. Home Assistant entities come over MQTT discovery. The HTTPS API for the Tasshack integration is off unless you turn `integration_api` on.

## Install

1. In Home Assistant, open Settings > Add-ons > Add-on store.
2. Open the menu (three dots), choose Repositories, and add `https://github.com/JustAnotherPU/mova-local-ha`.
3. Find MOVA Local in the store and install it. Home Assistant builds it on your machine, which takes a few minutes.

## What you must bring

A TLS certificate chain and private key that your robot accepts. The robot only trusts a chain that leads to the vendor's root, so a certificate authority of your own will not work. This project does not include a chain or a key and cannot supply one. Without one the add-on cannot work.

1. Put the PEM chain and the private key under `/ssl/mova_local/` (for example `/ssl/mova_local/chain.pem` and `/ssl/mova_local/key.pem`).
2. Set `tls_cert_file` and `tls_key_file` to those paths, or give the two files on the add-on's setup page.

The add-on mounts `/ssl` read-only. Without the two files it starts in setup mode: only its page, the checks and (if on) the built-in DNS run, and nothing the robot talks to listens.

## DNS

Point these names at your Home Assistant host's IP address (`<HA_IP>`) in your local DNS, exact names only:

- `<SHARD>.mt.<REGION>.iot.mova-tech.com` (robot MQTT, port 19974)
- `<REGION>.iot.mova-tech.com` (integration API, port 13267; only with `integration_api` on)
- `app.mt.<REGION>.iot.mova-tech.com` (integration MQTT, port 19974; only with `integration_api` on, needed by Tasshack v2.0.4 and later)
- for real-time video: the names in VIDEO.md §5.3 (the SDK's MQTT name holds your `tx_product_key` in lower case, three STUN names, one gateway name)

Then make the robot use that DNS server (a router or DHCP setting). With `dns: on` the add-on answers these names itself on `<HA_IP>` port 53 (UDP) and refuses every other name; send only the robot, or only these names, to it. It is not a resolver for the house.

Tasshack v2.0.5 and later look up `app.mt.<REGION>.iot.mova-tech.com` over Alibaba's HTTP DNS (`https://223.6.6.6/resolve`) before your DNS, and connect to the real broker when that lookup answers. Reject (not drop) TCP 443 from the Home Assistant host to `223.6.6.6` and `223.5.5.5` in your router: the lookup then fails at once and the integration uses your DNS. A drop works too, but adds a 3 s timeout to every connect. Without the rule the integration stays at "device unavailable" while its API calls still reach the add-on, and the add-on logs no CONNECT from it.

Do not rewrite `*.dreame.tech`. Other Dreame devices in the house may still need the real Dreame cloud. To go back to the vendor cloud (firmware update, re-pairing), turn the overrides off and power-cycle the robot.

## Block the robot's internet access

Block the robot from the internet in your router. Real-time video needs this: when DNS fails, the robot falls back to built-in addresses on the internet. The block also keeps the robot away from the vendor cloud.

Block the traffic, not DNS. The robot checks that it is online by looking up and contacting well-known sites (seen here: `www.wikipedia.org`, `www.bing.com`, `www.x.com`, `time.windows.com`; other robots are reported to use `facebook.com`). Some robots that fail these checks for long enough turn their Wi-Fi off and may forget their pairing. Keep the robot's DNS server answering every name normally, apart from the vendor names pointed at Home Assistant, and only block its connections to the internet. A V50 set up this way has stayed online for almost a week with the block on. If DNS stops answering, the firmware's DNS check also falls back to public resolvers (`8.8.8.8`, `223.5.5.5`).

A Dreame r9419h was also seen asking `114.114.114.114` directly when the router was slow to answer, and using `www.google.com` as its connectivity check; a resolver that refuses or NXDOMAINs `www.google.com` can look like "no internet" to the robot. Redirect (DNAT) the robot's UDP 53 traffic to your resolver rather than blocking it, so the robot still gets answers when it falls back; see `docs/CONNECTIVITY.md` for the hosts observed.

## Options

- `advertise_host`: the IP address of your Home Assistant host (`<HA_IP>`), as the robot sees it. Empty = the host's primary address, shown on the setup page.
- `bind_host`: leave empty on Home Assistant OS. Set `0.0.0.0` when the robot reaches Home Assistant through a port forward, so `advertise_host` is not an address of this host. With the built-in hub, set this host's own address instead of `0.0.0.0` (see `hub_gateway_port` for the gateway). `0.0.0.0` opens the uploads and API ports on every interface of the host, and neither asks for a password: set `device_ip` so uploads come only from the robot, and block those ports on networks the robot is not on.
- `integration_host`: leave empty unless Home Assistant cannot reach `advertise_host`, as with a port forward that only the robot passes through. It is the address the integration's API and MQTT names resolve to with the built-in DNS and in the setup check, and the broker host in the device record (Tasshack v2.0.4 and later only take the port from it); empty = `advertise_host`.
- `tls_cert_file`, `tls_key_file`: see above.
- `api_tls_cert_file`, `api_tls_key_file`: a second pair, only for the integration API on 13267. With one from your own certificate authority, Tasshack needs no `private_ca` patch; `docs/HA-INTEGRATION.md` §9.1 has the steps. Leave both empty to use the robot's pair there too.
- `device_id`: the robot's DID. If you leave it empty, the add-on learns it the first time the robot connects and keeps it.
- `vendor`: the cloud the robot was paired with, `mova` (default) or `dreame`. A Dreame robot also needs `broker_port` 19973 and its own `device_model` and `device_name`.
- `ha_url`, `ha_token`: leave empty in the add-on. They are for plain Docker without the Supervisor ([docs/DOCKER.md](../docs/DOCKER.md)).
- `entity_id_check`: on by default. Before it publishes entity ids, the add-on asks Home Assistant whether `sensor.<device name>_state` is free. Turn it off only without the Supervisor ([docs/DOCKER.md](../docs/DOCKER.md)), and only after you checked that id yourself.

- `device_name`: default `MOVA V50 Ultra`. Home Assistant builds the entity IDs from it when the entities are first published, so set it to your model before the first start.
- `mqtt_host`, `mqtt_port`, `mqtt_username`, `mqtt_password`: Home Assistant's MQTT broker, where the entities are published. Leave `mqtt_host` empty to use the Mosquitto broker add-on: the add-on asks the Supervisor for it at start. With no broker the add-on publishes no entities.
- `hub_gateway`: `on` makes the hub answer the robot's Tencent gateway calls (port 80), for robots that won't start video without them, such as the Dreame X50 Ultra EU. The robot saves this setting. Before you uninstall the add-on, change the hub's IP or take the robot back to the vendor cloud, set `reset` (or `off`) and let the robot connect once. `off` (the default) is all the MOVA V50 needs.
- `hub_gateway_port`: leave at 80, unless the robot reaches the hub through a port forward and port 80 is taken on this host: forward port 80 to this port. The add-on cannot check the forward, so it logs a reminder at every start.
- `hub_stock_licence`: off by default. For robots that already run a `tx` licence whose secret is shorter than 16 bytes, so the licence backup is refused (`R4: deviceSecret is not strict base64 of at least 16 bytes`). Turn it on, restart, press the licence backup button on the setup page and restart again: the hub then uses the robot's own licence. Nothing is sent to the robot and no backup is made. While it is on, generate, switch and rollback are refused.
- `dns_check_resolver`: leave empty if your router answers DNS. If AdGuard Home or Pi-hole on another host holds the rewrites for the robot, set its IPv4 address so the setup check asks it instead of the router.
- `hub`: run the real-time video hub inside the add-on (needs `tx_product_key`, `tx_device_name`, `tx_device_secret` and `camera_pin`). `rt_url` can then stay empty. The robot sends no real-time video while Do Not Disturb is on, and after a restart of this add-on video comes back in two to six minutes.
- `external_app`: off by default. Publishes over MQTT what a custom card or an app outside Home Assistant needs to draw the map itself: the saved maps, the path under way, past cleans and the photos of the objects found. It also takes map edits, schedules and mapping as commands, and answers each one. Leave its sensors (`maps`, `live_path`, `card_runs`, `card_reply`) out of Home Assistant's recorder: their attributes are large.
- `map_destructive`: off by default. It turns on map merge, split, delete, restore and remapping on the map page. Each one takes a backup of the map first. Restore, merge, split, remapping (with multi-floor on) and map delete were tested on a real robot. Write down the per-room settings and the cleaning order first: they were cleared once during these tests and had to be set again.
- `camera_pin_remove`: off by default. It adds PIN removal and setting a first PIN to the setup page. Run once on a real robot. Removing the PIN stops real-time video until a PIN is set again, and the robot deletes its pictures. To set a PIN again: read the PIN state, switch the button reset on, do the step the page names on the robot itself (on the test robot: tap its Dock button three times), set the PIN, switch the button reset off, then restart the add-on. If setting a PIN fails, the way back is the vendor app through the cloud.
- `camera_pin_change`: off by default. It turns on the camera PIN change on the setup page. Leave `camera_pin` empty and save the current PIN on the setup page first: the change is refused while `camera_pin` is set. Store the new PIN in your password manager before you change it. Tested on a real robot (a change and the change back), with real-time video working after each.
- `map_clean`: off by default. Adds a second map camera, "Current Map (cleaned)", without the floor the lidar saw in mirrors and through windows. Its attributes change every 2 seconds during a clean, like the first map camera's, so exclude it from Home Assistant's recorder.
- `photo_export`: off by default. Saves each new obstacle and pet photo to `photo_export_dir` with a `.json` beside it, after each task once the robot is back on the dock, and publishes the "Last photo" image and the "Photo" event (`pet` or `obstacle`). With `obstacle_photos` off it exports only photos the add-on already has. See the repository README.
- `photo_export_dir`: default `/media/mova/photos`. To use a NAS, add it in Home Assistant under Settings > System > Storage > Add network storage with usage "Media", then point this at `/media/<share name>/...`. The first folder under `/media` must already exist (a share's mount point is never created); with the default, create `/media/mova` once.
- `album_export`: off by default; needs `photo_export` and `album_iv`. Copies the robot's own album (cruise and "take photo" pictures, pet GIFs) to `photo_export_dir/album/<date>/` with a `.json` beside each file, and fires the "Photo" event with type `album`. Checks every 15 minutes while the robot is finished on the dock; asks the robot for nothing more while the album is empty or unchanged. Never deletes anything on the robot. Waits until one obstacle photo fetched with a password (once per firmware) has come back encrypted; stops for good (`/data/album_halted`, removed by hand) if an upload ever comes back without that encryption. Built from firmware reading only, not tested on the robot yet. See the repository README.
- `extra_robots`: empty by default. More robots on this one add-on, as a JSON list, for example `[{"device_name": "MOVA V50 Ultra up", "device_ip": "192.168.1.51"}]`. Each needs its own `device_name` and `device_ip`, and the first robot needs `device_ip` set too. See [docs/MULTI-ROBOT.md](../docs/MULTI-ROBOT.md).
- `album_iv`: empty by default. The album IV, a constant of the robot's firmware, as 32 hex characters. This repository does not include it and does not say how to get it. While it is empty, the album export does nothing.

Leave the port options at their defaults.

The switch `cloud_relay` (an entity, off by default) lets the vendor's app work beside Home Assistant. The robot stays connected to this add-on, and the add-on connects to the vendor's cloud in its name. While it is on, the robot's state, cleaning history and maps go to the vendor; photos, the PIN and keys do not. Only a closed list of orders is accepted back, and firmware updates are refused. This host must be able to reach the vendor's servers. Tested on one robot, a Dreame L50 Pro Ultra (EU).

## The add-on's pages

Open Web UI on the add-on shows the setup page. It checks the certificate, ports, DNS names, the MQTT broker, the robot and real-time video, and says what to fix. From there, the map page shows the live map and the saved maps, and handles room names, no-go zones, cleaning order, undo, map backups and (with `map_destructive` on) the edits that replace a map. With `camera_pin_change` on, the setup page also changes the camera PIN.

Version 0.3.0 added the other map edits (thresholds, curtains, low-lying areas, carpets, furniture, room type, floor material, the multi-floor setting), per-room settings, shortcuts, cruise schedules and extra Do Not Disturb periods; see `docs/EXTRAS.md` and `docs/PHASE2.md` §A. The map page also lists the robot's cleaning schedules, switches them on or off, deletes them, and makes and changes whole-house, room and shortcut schedules. Each change reads the robot's list first, keeps a copy in the add-on's data folder and checks afterwards that no other schedule was lost. What was tested on a real robot, and what was not, is listed in the repository README.

## Stopped by default

The add-on does not start on boot. Once it runs, the robot talks to it instead of the vendor cloud, so start it yourself when you are ready.

The add-on uses the host's network. These ports must be free on the host: 19974 and 19980 (TCP), 8099 (TCP, camera streams and local requests, loopback and the Supervisor network only), 13267 (TCP) with `integration_api` on, 8883 (TCP), 20002 (UDP) and 18080 (TCP, loopback) with `hub` on, 80 (TCP, or `hub_gateway_port`) with `hub_gateway` on or reset, and 53 (UDP) with `dns` on. If another add-on uses 8883, move its host port and set `hub_passthrough` to `host:port` so its clients still reach it. The page in Home Assistant uses a free port that the Supervisor picks; if 8099 is taken, change `web_port`.

## Voice packs (optional)

Put the pack files (`<ID>.pack`) and the vendor's sound-package list as `catalog.json` in `/share/mova-voices/`. The add-on mounts `/share` read-only. The "Voice pack" select appears when the catalogue lists at least one pack whose file is there, and installs only while the robot is docked. The robot downloads the pack from the upload port, so `device_ip` must be set.

For Dreame robots in the EU, the phone app gets that list from `https://awsde0.fds.api.xiaomi.com/dreame-product/<model>/voices/soundpackage.json`. Nobody has checked yet that the add-on can read it.

## Speaking through the robot (optional)

`POST /api/say` with `{"message": "..."}` (optional `engine`, a `tts.*` entity, default `tts.piper`, and `language`) has Home Assistant speak the text through the robot's speaker. The add-on gets the audio from Home Assistant through its API access. Playing it needs real-time video (`hub` on, or `rt_url` to an external hub that serves `POST /talk` next to `/live.flv`) and `camera_pin`. A say is refused while a live viewer or the near-live clips are running.

`POST /api/assistant` with `{"stt": "stt.x", "agent": "conversation.x", "tts": "tts.x"}` (optional `seconds`, `language` and `voice`) records a few seconds from the robot's microphone, sends them to the speech-to-text engine and the conversation agent, and speaks the reply the same way. It needs the same hub.

## For maintainers

Home Assistant builds the add-on from the `addon/` folder only, so `addon/mova_local/` is a committed copy of `mova_local/`. After changing the code, run `tools/release.sh` from the repository root and commit the copy with the change. `tests/test_addon_packaging.py` fails while the two differ.
