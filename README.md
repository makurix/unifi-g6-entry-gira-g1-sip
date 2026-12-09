# UniFi G6 Entry → Gira G1 over SIP

When someone rings the **UniFi G6 Entry**, this bridge calls your **Gira G1** panels over SIP and shows the live door picture while the panel is still ringing. Whoever answers on the G1 talks to the visitor through the G6 Entry speaker (two-way audio).

It runs as a single Docker container on a Raspberry Pi and uses only the official **UniFi Protect Integration API** with a local API key — no cloud, no webhooks, no Home Assistant.

![Dashboard](docs/dashboard.png)

*Dashboard with example data.*

> Not affiliated with or endorsed by Gira or Ubiquiti. "Gira" and "UniFi" are trademarks of their respective owners.

## Why

The Gira G1 is a SIP client for door stations; the G6 Entry is a UniFi Protect doorbell. They do not talk to each other out of the box. This bridge sits in between:

| Function | How |
|---|---|
| Detect the ring | Protect API WebSocket `/v1/subscribe/events` → `ring` event of the doorbell |
| Door picture | Protect API `/v1/cameras/{id}/rtsps-stream` → RTSP stream, re-fetched automatically if the link changes |
| Call the panels | [Baresip](https://github.com/baresip/baresip) SIP calls with H.264 video and G.711 audio, video already during ringing (early media) |
| Talk to the door | Protect API `/v1/cameras/{id}/talkback-session` → Opus RTP to the doorbell speaker |

## Status

Developed and running on the following setup:

- Raspberry Pi 5, Raspberry Pi OS (Debian 13 "trixie", 64-bit), Docker Compose / Dockge
- UniFi G6 Entry, UniFi Protect on a UNVR
- Gira G1 (first generation, 6" display)

Verified on this hardware: ring events from Protect, live video on the panel while it rings, two-way audio with the doorbell, and the camera view / calling the door from the panel. A Raspberry Pi 4 should work but is untested.

## How it works

```
                 Raspberry Pi (host): v4l2loopback (/dev/video98, /dev/video99) + snd-aloop
┌──────────────────────────── container gira-bridge (network_mode: host) ───────────────────────────┐
│ supervisord                                                                                        │
│  ├─ ffmpeg_loopback   RTSP from Protect ──► crop/scale VGA/QVGA ──► /dev/video98 + 99 + ALSA      │
│  ├─ baresip_g1        SIP :5060, ctrl_tcp 127.0.0.1:4444 ──SIP + H.264/PCMU──► Gira G1 panel 1     │
│  ├─ baresip_g2        SIP :5062, ctrl_tcp 127.0.0.1:4445 ──SIP + H.264/PCMU──► Gira G1 panel 2     │
│  └─ bridge            FastAPI :5000 (dashboard)  ◄── ring events from the Protect API              │
└────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

- **FFmpeg decodes the camera stream permanently**, so a picture is available the moment someone rings. (The Protect stream only carries a full frame every few seconds; connecting on demand would delay the picture.)
- **Video for the G1** (first generation: 1 GHz single core): H.264 Baseline, VGA 640x480 or QVGA 320x240, 15 fps, one keyframe per second — the formats Gira and other SIP door station vendors specify.
- **Both panels ring at once.** When one answers, the other stops; rejecting ends the call immediately.
- **Ringing again:** if the visitor presses the button again while the panels still ring, they are called anew so the G1 plays its ringtone again (it plays it only once per call), at most 5 rings in a row. Presses during a conversation are ignored.
- **Sessions opened on a panel** are answered automatically: the camera button gets the live picture, and calling the door station from the panel additionally opens the door speaker. A camera view ends after 10 minutes at the latest, a call after the talk limit.
- A container cannot ship kernel modules, so `host-setup.sh` installs the two virtual cameras and the ALSA loopback sound card on the host once.

Two-way audio path:

```
door → panel:  G6 Entry mic → RTSP → FFmpeg → ALSA loopback → Baresip → PCMU → Gira G1
panel → door:  Gira G1 mic → PCMU → Baresip → ALSA loopback (one channel per panel)
               → FFmpeg → Opus/RTP → talkback session (Protect API) → G6 Entry speaker
```

## Requirements

- Raspberry Pi 4/5 (or another Debian-based arm64/amd64 host) with Docker and the Compose plugin
- UniFi Protect with the Integration API (console → **Integrations → Create New API Key**)
- A doorbell camera in Protect (developed for the portrait-format G6 Entry)
- Gira G1 set up as a SIP client that accepts direct SIP calls, e.g. `sip:g1@192.168.1.21`
- Network: the host must reach
  - the Protect console (HTTPS 443, RTSP 7447),
  - the address the talkback session returns — normally the doorbell camera itself (UDP 7004),
  - the panels (SIP 5060 and RTP).
- The panels must be allowed to **open new connections to the host** (UDP/TCP 5060 and 5062, UDP 10000–10199; panel 1 uses RTP ports 10000–10099, panel 2 10100–10199). If the panels sit in an isolated IoT network, add a firewall rule for this — otherwise the camera button on the panel only works for a minute or two after a ring (while the firewall still treats it as return traffic).

## Installation

**1. Get the code onto the host**

```bash
sudo mkdir -p /opt/stacks && cd /opt/stacks
sudo git clone https://github.com/makurix/unifi-g6-entry-gira-g1-sip.git gira-bridge
cd gira-bridge
```

**2. Prepare the host** (once)

```bash
sudo bash host-setup.sh
```

It must end with `OK /dev/video98`, `OK /dev/video99`, `OK ALSA Loopback card`. On Raspberry Pi OS the script also installs the kernel headers meta package, so the virtual cameras are rebuilt after kernel updates.

**3. Open the firewall** (only if `ufw` is active; adjust the subnet)

```bash
sudo ufw allow from 192.168.0.0/16 to any port 5000 proto tcp          # dashboard
sudo ufw allow from 192.168.0.0/16 to any port 5060,5062 proto udp     # SIP
sudo ufw allow from 192.168.0.0/16 to any port 5060,5062 proto tcp
sudo ufw allow from 192.168.0.0/16 to any port 10000:10199 proto udp   # RTP (audio/video)
```

**4. Start**

```bash
sudo docker compose up -d --build
```

The first build compiles Baresip from source (about 3 minutes on a Pi 5). With [Dockge](https://github.com/louislam/dockge): *Scan Stacks Folder* → stack `gira-bridge` → *Deploy*.

**5. Configure** at `http://<host-ip>:5000`

| Setting | What to enter |
|---|---|
| Console address / API key | Address of the console that runs Protect (e.g. your UNVR or Cloud Key) and the API key; click *Load* and pick the doorbell (🔊 = has a speaker) |
| Camera stream from Protect | *Medium* (720×960 on the G6 Entry) is the default: it is already larger than the picture sent to the panel (640×480 with VGA). *Low* (352×480) gets enlarged and looks soft; *High* adds load without a visible gain on the panel |
| Video layout | *face band* crops a band at face height (move it with *Face band position*); *whole picture* shows the full portrait picture with black bars |
| Video to the panel | VGA (recommended) or QVGA |
| Panel 1 / Panel 2 SIP | e.g. `sip:g1@192.168.1.21`; the second panel is optional |
| Two-way audio | Talk back to the door on/off and the speaker volume at the door |

*Test ring* calls the panels, *Hang up* aborts, *Test door speaker* plays a short tone on the doorbell.

Settings are stored in `data/config.env`. Change `TZ` in `compose.yaml` to your time zone.

## Dashboard

- **Door camera** — exactly the picture the panels receive. Only fetched while the dashboard is open, never during a call.
- **Call** — current state (ringing, in call, camera view or call from a panel, hanging up) and the result of the last ring.
- **System** — *Camera stream* shows the measured frame rate towards the panels; red means FFmpeg delivers too few frames. Panel 2 only counts towards the overall status when it is configured.
- **Raspberry Pi** — load of the whole host (CPU, busiest core, memory, temperature, storage, firmware throttling) and of the bridge's own processes. After each call it shows the peak during that call.
- **Logs** — live logs of all four processes. The page continues where it left off after a tab switch or a connection drop, and pauses while the tab is in the background.

## Self-healing

| Problem | Reaction |
|---|---|
| Camera stream stalls or drops | FFmpeg exits after 5 s without data and reconnects |
| Protect hands out a new stream link | detected (every 30 s while there is no picture), stored, FFmpeg restarted |
| No camera picture when someone rings | the panels ring anyway, as a call without video |
| Baresip stops responding | that instance is restarted |
| Baresip restarts during a session opened on a panel | the session and its talkback end at once |
| Protect is slow to open the talkback | hanging up does not wait for it |
| A call to a panel fails at once, before it rings | dialled once more |
| Settings saved during a call | the media processes restart after the call, not during it |
| Panel disappears during a call (no audio for 20 s) | Baresip hangs up |
| Connection to Protect drops | the event stream reconnects (2–30 s back-off) |
| Connection to a Baresip instance drops | reconnects (0.5–5 s back-off) |
| Web app is stopped during a call | it hangs up first – also with the live log page open |

## Security

- **The dashboard has no login.** Anyone who can reach port 5000 can change settings and ring your panels. Run it only in a trusted network and restrict the port with your firewall. Do not expose it to the internet.
- The Protect API key is stored in `data/config.env` (mode 600) and is never sent back to the browser. `data/` is excluded from Git.
- The bridge talks to the Protect console over HTTPS **without verifying the certificate**, because consoles use self-signed certificates.
- The services inside the container run as an unprivileged user with `no-new-privileges`.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Container does not start: `error gathering device information … /dev/video98` | virtual cameras are missing (e.g. after a kernel update) → `sudo bash host-setup.sh`, reboot if needed |
| Dashboard not reachable | firewall on the host → step 3 |
| Camera button / calling the door from the panel shows a black picture, or only works right after a ring | the firewall between the panel network and the host blocks new connections from the panels → allow panels → host on UDP/TCP 5060, 5062 and UDP 10000–10199 |
| *Load* reports "no JSON" / "not found" | the address is not the console that runs Protect (e.g. the gateway instead of the NVR) |
| *Protect ring events: Retrying* | check console address and API key (the tooltip shows the error) |
| *Camera stream: Too slow* | FFmpeg cannot keep up → check the *Raspberry Pi* card, choose a lower stream quality |
| Call shows "without video" | no camera picture at ring time → log `ffmpeg_loopback` |
| Baresip log: `/dev/video98 is no video capture device` | old v4l2loopback options → run `host-setup.sh` again (sets `exclusive_caps=0`) and reboot |
| Nothing audible at the door | *Test door speaker*; *Talk to door: Error* → tooltip / log `bridge` |
| Echo on the panel | comes from the doorbell microphone; lower *Door speaker volume* |
| Picture cropped wrongly | adjust *Video layout* / *Face band position* and check the preview |

Logs are also available with `docker compose logs` and in `data/logs/`.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/ruff check .
.venv/bin/pytest                                # unit tests (some need ffmpeg and bash)
.venv/bin/python tests/integration_baresip.py   # real Baresip calls: answer, timeout, reject,
                                                # call without camera picture, Protect ring →
                                                # call → talkback, ringing again, sessions
                                                # opened on a panel, hanging Baresip
```

GitHub Actions runs on every push:

- ruff (including security checks) and shellcheck, then the unit tests,
- the integration test with real Baresip calls (Baresip is built once and cached),
- a build of the container image on an arm64 runner (the architecture of the Raspberry Pi).

The integration test needs Baresip ≥ 4.13 with the modules `account menu avcodec ctrl_tcp g711 fakevideo aufile`. `tests/ci/build_baresip.sh` builds exactly that (the versions the container uses) into a folder of your choice; point the test to it with `BARESIP_BIN` and `BARESIP_MODULES`.

| File | Purpose |
|---|---|
| `compose.yaml`, `Dockerfile` | container: Baresip build + runtime image |
| `host-setup.sh` | kernel modules on the host |
| `app/bridge.py` | web app: ring events, dashboard, process control, self-healing |
| `app/call_manager.py` | ring logic (ring group, timeouts) |
| `app/baresip_ctrl.py` | Baresip `ctrl_tcp` client (commands + events, auto-reconnect) |
| `app/protect_api.py` | Protect Integration API: cameras, stream link, talkback session, ring events |
| `app/talkback.py` | talk back: ALSA loopback → FFmpeg → Opus/RTP to the doorbell |
| `app/sysstats.py` | host load from `/proc` and `/sys` |
| `app/settings.py` | defaults, video profiles |
| `scripts/ffmpeg_loopback.sh` | RTSP → virtual cameras + audio, measures the frame rate |
| `scripts/start_baresip.sh` | starts one Baresip instance |
| `docker/` | process supervisor config, ALSA config, entrypoint |
| `tests/` | unit tests; `integration_baresip.py` makes real SIP calls between two Baresip instances |

## Credits

Built on [Baresip](https://github.com/baresip/baresip) (BSD-3-Clause), [FFmpeg](https://ffmpeg.org/), [v4l2loopback](https://github.com/v4l2loopback/v4l2loopback) and [FastAPI](https://fastapi.tiangolo.com/). These are installed or built when the container image is created; this repository contains none of their code.

## License

[MIT](LICENSE)
