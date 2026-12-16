# Amber Site Sense — Track 02: Contextual Intelligence

> **What would Amber know if it could see the site the way the people on it do?**

Amber already knows every purchase order, delivery booking, schedule, and equipment register on a project—but it cannot see the job site. Meanwhile, crews on site can see what is in front of them, yet rarely have time to cross-check half a dozen systems before making a call.

**Amber Site Sense** joins what the site shows (phone cameras, site CCTV/webcams, and ESP32 shelf lights) with what project systems know, turning hundreds of daily memory-based checks into instant, source-backed answers and actions.

---

## How It Solves Track 02

| Track 02 Principle | How Amber Site Sense Implements It |
|---|---|
| **Is this the right thing, in the right place?** | Matches live nameplate photos, room ArUco markers, and carton QR codes against the OFCI register, PO lines, and floor/shelf assignments—stopping a chiller from being installed in the wrong plant room or a valve from resting on the wrong shelf. |
| **Where is it, and what is around it?** | Plots verified shelf positions and last-seen gate/hoist sightings on a unified **2D site map** and **3D BIM view**, with walking routes and one-tap **ESP32 shelf-light blinking**. |
| **What should happen next?** | Converts detections into immediate, role-routed actions: *Redirect driver*, *Hold receipt*, *Blink target shelf*, *Export evidence pack*, or *Notify supervisor* (with two-step confirmation for writes). |
| **Show where every answer came from** | Every response is a structured JSON envelope carrying `sources` (PO line, booking ID, OFCI row, drawing/map anchor, or camera frame + timestamp offset). An `ok` answer with no sources is rejected by schema. |
| **Flag rather than guess** | Unrecognized plates, unlabelled boxes, or mismatched serials return `unmatched` or `needs_human` and route to a supervisor. |
| **No tracking or recording of real people** | No person class exists in any detector. Only crops of plates, cartons, and labels are stored; roles and driver IDs are synthetic; unmatched plates are stored as 24-hour expiring HMAC hashes. |

---

## Quick Start

> **Requirements:** Python 3.11+ (tested on 3.11 & 3.12)

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\python scripts\setup.py
.\.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

| Surface | URL | Purpose |
|---|---|---|
| **Dashboard** | `http://localhost:8000/` | Live camera tiles (with stream switcher), Deliveries log, Gates, Alerts, Cartons, Equipment, 2D Map, 3D Site, Amber AI chat |
| **Supervisor App** | `http://localhost:8000/s` | Role-filtered alert inbox, floor feed, SSE push notifications, voice alerts |
| **Phone / Glasses** | `http://localhost:8000/m` | On-device QR decoding, receiving count/POV clip, damage reports, equipment verification |
| **MCP Endpoint** | `http://localhost:8000/mcp/` | Streamable HTTP MCP server (`python -m app.mcp_server` for stdio) |

### AI & MCP Compatibility (`.env`)

Amber is **MCP-compatible with Amber AI** and any standard MCP host, exposing **20 MCP tools** (22 total in-app) with `readOnlyHint` safety metadata and `AMBER_MCP_TOKEN` bearer authentication.

- **Zero-key local mode (default):** Runs deterministic offline rules and local RapidOCR with no external API key required.
- **Compatible LLM API key (optional):** Copy `.env.example` to `.env` and configure your compatible LLM provider API key and `AMBER_PROVIDER` to enable natural-language tool orchestration. Facts and sources always come strictly from tool envelopes—never from model guesses.
- **Persistence & Autoplay:** Set `AMBER_KEEP_DB=1` to keep the SQLite database across restarts, or `AMBER_AUTOPLAY=1` to start camera feeds on boot.
- **Phone HTTPS over Wi-Fi:** Run `.\.venv\Scripts\python scripts\make_cert.py` and start `uvicorn` with `--port 8443 --ssl-keyfile certs/key.pem --ssl-certfile certs/cert.pem`.

---

## Workflows

### 1. End-to-End Contextual Intelligence Pipeline

```mermaid
flowchart LR
    A["Site Cameras / Webcam / RTSP<br/>(Gate, Hoist, Aisle, Room, POV)"] --> B["CameraWorker<br/>(Live Vision)"]
    P["Phone / Glasses (/m)<br/>On-device QR + Nameplate + POV"] --> C["Rules & Confidence Engine<br/>(Vehicles, Cartons, Equipment)"]
    B --> C
    C --> D["SQLite (WAL) +<br/>Project Records (PO, Last Mile, OFCI)"]
    C --> E["Alerts & Escalation<br/>(Zone Routing + SSE Push)"]
    C --> F["Physical Shelf Lights<br/>(ESP32-C3 / Simulator)"]
    D --> G["22 Amber Tools<br/>(Amber AI Chat + MCP Server)"]
    E --> H["Dashboard (/) &<br/>Supervisor Inbox (/s)"]
```

### 2. Gate Arrival & Short-Delivery Prevention

```mermaid
flowchart TD
    V["Vehicle at Gate<br/>(ANPR Plate + Pass QR)"] --> M{"Match Against<br/>Scheduled Bookings"}
    M -->|"Confidence >= 0.90<br/>Correct Gate"| OK["Mark Arrived +<br/>Update Last Mile"]
    M -->|"Confidence >= 0.90<br/>Wrong Gate"| WG["Alert: Wrong Gate<br/>(Redirect Driver Action)"]
    M -->|"0.60 <= Confidence < 0.90"| HC["Alert: Needs Human Confirm<br/>(Auto-resolves on clean read)"]
    M -->|"Confidence < 0.60 / Unknown"| UN["Unmatched Vehicle<br/>(24h HMAC Hash Only)"]
    OK --> POV["Phone POV / Receiving Check (/m)<br/>Compare Counted Cartons vs. PO"]
    POV -->|"Missing Item"| SD["Flag Short Delivery +<br/>Export Evidence Pack (ZIP/PDF)"]
```

### 3. Hoist, Store Aisle & Put-Away Workflow

```mermaid
flowchart LR
    H["Hoist Landing L3"] -->|"Wrong Floor Inbound"| WF["Alert: Wrong Floor<br/>(Notify L3 & L2 Supervisors)"]
    H -->|"Correct Floor / Outbound"| OK1["Log Sighting"]
    A["Store Aisle Camera"] -->|"Carton on Wrong Shelf"| WS["Alert: Wrong Shelf +<br/>Blink Wrong & Target Lights"]
    WS -->|"Moved to Correct Shelf"| AR["Auto-Resolve Alert +<br/>Turn Off Lights"]
    A -->|"Unlabelled Box"| UO["Alert: Unidentified Object"]
```

### 4. Amber AI & Two-Step Safe Write Flow

```mermaid
sequenceDiagram
    participant U as Site Staff (/, /s, /m) or MCP Client
    participant C as Context Builder
    participant A as Amber AI (LLM / Offline Rules)
    participant T as 22 Grounded Tools
    U->>C: Question + role + active screen state
    C->>A: Context + recent conversation turns
    A->>T: Execute read / UI tools (confirm=false)
    T-->>A: Envelope (answer, confidence, sources, ui_action)
    alt Read or Navigation Action
        A-->>U: Source-backed answer + Clip / Map / 3D / Camera buttons
    else Write Action (damage, alert, notify, confirm vehicle)
        A-->>U: Preview card with Confirm / Cancel
        U->>T: Explicit POST /api/amber/confirm (confirm=true)
    end
```

---

## Core Capabilities

- **Live Cameras & Stream Switcher:** Every tile on `/` supports **▶ Play / replay**, **❚❚ Pause**, **⤢ Enlarge**, and an inline **stream selector dropdown** (`Webcam 0–2`, any clip in `videos/`, or a custom `rtsp://` / file path). Clicking any camera preview flies the 3D view to that camera's zone.
- **Plain-Language Deliveries Log:** Tracks every delivery and PO line in plain language (`Arrived`, `Missing`, `Wrong floor`, `Wrong shelf`, `Wrong gate`, `Not arrived`, `Stored`) with full journey timelines, event clip playback, and **Evidence Pack** ZIP/PDF exports.
- **2D Map & 3D Site View:** Unified 2D floor/yard map (`config/site_map.yaml`) and interactive Three.js 3D building (`app/services/bim.py`) sharing the same routing graph, showing sharp pins (shelf-verified) vs. shaded circles (gate/hoist sightings) and **Light up shelf** triggers.
- **22 Amber & MCP Tools (`app/amber/tools.py`):**
  - *Operations (12):* `expected_arrivals`, `vehicle_status`, `confirm_vehicle_match` *(write)*, `find_material`, `where_does_this_go`, `locate`, `delivery_status`, `report_damage` *(write)*, `verify_equipment`, `list_open_alerts`, `post_supervisor_alert` *(write)*, `evidence_pack`
  - *UI & Dispatch (6):* `open_camera`, `play_clip`, `camera_control`, `filter_view`, `show_on_map`, `notify_role` *(write)*
  - *Site Search (4):* `search_everything`, `site_summary`, `explain_alert`, `item_history`

---

## Demo Walkthrough

> **Note:** Every camera runs the real vision pipeline on its clip: QR codes, shelf and room markers and number plates are read from the picture, and confidence is worked out from how often and how clearly they were read. The footage is sample video; in `*_real.mp4` readable codes were added to the boxes and racks. The `.script.json` files are fixed replays used only by the tests and the Amber evaluation.

| Camera / Page | Trigger | What It Demonstrates |
|---|---|---|
| **L3 plant room** (`05_install_room.mp4`) | Press Play | `CH-2` chiller tag detected in `L3-PR-01` → *wrong room, stop install* (critical) |
| **Phone `/m` → Verify** | Upload `data/samples/nameplate_wrong.jpg` | Serial mismatch against OFCI register → *Hold receipt* |
| **Receiver POV** (`01_gate_pov.mp4`) | Press Play, let it finish | Reads 5 of 6 boxes and saves the count → *short delivery*, `DM0402` missing |
| **Phone `/m` → Receive** | Load `videos/01_gate_pov.mp4` | Counts 5 of 6 cartons → *short delivery*, `DM0402` missing + Evidence Pack ZIP |
| **Gate 1 North** (`04_gate_vehicles.mp4`) | Press Play | Misread plate → *needs confirm*; `KY01AB1234` + pass → *arrived* (auto-resolves); `KY02CD5678` → *wrong gate*; `KY99ZZ0000` → *unexpected vehicle* (hash only) |
| **Site entrance road** (`07_site_entrance.mp4`) | Press Play | Tracks plate `93H07560` and marks `DEL-2245` *arrived* |
| **Hoist landing L3** (`02_hoist_l3_real.mp4`) | Press Play | `BV2401` → *wrong floor* (red box); `CH0201` → *L3 ok* (green box) |
| **Floor 2 Store aisle** (`06_aisle_l2_rack_real.mp4`; `06_forklift_aisle_real.mp4` in the source list) | Press Play | Tracks `DM0401` to wrong shelf `L2-B3` (red, blinks shelf lights) |

---

## Confidence & Privacy Rules

- **Computed Confidence:**
  - *Plate only:* `ocr_mean × (1 − 0.25·distance) × min(1, frames/5) × margin_factor × size_factor`
  - *Gate pass QR:* `0.97` standalone, `1.0` when plate agrees
  - *Thresholds:* `>= 0.90` auto-act · `0.60–0.90` human confirmation · `< 0.60` unmatched
- **Privacy Safeguards:** Person classes are banned in all detectors; `save_crop` rejects crops larger than 60% of the frame; unmatched plates are stored as `SITE_SECRET` HMAC hashes and deleted after 24 hours; all driver, role, and device IDs are synthetic.

---

## Testing & Useful Commands

```powershell
# Run full test suite (offline, no API key required)
.\.venv\Scripts\python -m pytest -q

# Evaluate Amber AI offline or with a configured LLM provider
.\.venv\Scripts\python scripts\eval_amber.py --provider offline

# Verify MCP tool schemas over HTTP
.\.venv\Scripts\python scripts\mcp_smoke.py --http http://localhost:8000/mcp/

# Generate printable QR / ArUco labels (output/labels/)
.\.venv\Scripts\python scripts\make_labels.py

# Simulate an ESP32-C3 shelf light
.\.venv\Scripts\python firmware\shelf-light\sim.py --device shelf-light-01 --key dev-key-01

# Amber from the terminal (talks to the running server; macOS/Linux shortcut: ./amber)
.\.venv\Scripts\python scripts\amber_cli.py                      # interactive: numbers pick offers, 'yes' confirms
.\.venv\Scripts\python scripts\amber_cli.py ask "where is BV2401"
.\.venv\Scripts\python scripts\amber_cli.py tools                # all 29 Amber tools as commands, with options
.\.venv\Scripts\python scripts\amber_cli.py delivery-status DEL-2211
.\.venv\Scripts\python scripts\amber_cli.py request-move BV2401 L2-B3   # shows the preview, asks "Send it? [y/N]"
.\.venv\Scripts\python scripts\amber_cli.py investigate DM0401 --cameras 6
.\.venv\Scripts\python scripts\amber_cli.py stock-check --level 2
.\.venv\Scripts\python scripts\amber_cli.py dispute DEL-2211 --claimed 6
# With GEMINI_API_KEY in .env, these three run Gemini agents (one per camera / floor / check + a coordinator) and the
# terminal shows each agent live; without a key, the same checks run as code workers.
```

---

## Repository Structure

```text
├── app/
│   ├── amber/          # 22 tools, context memory, LLM & offline rule providers
│   ├── alerts/         # Zone routing, escalation, SSE stream
│   ├── routers/        # FastAPI endpoints (core, network, maps, bim)
│   ├── rules/          # Vehicle & carton state machines + confidence scoring
│   ├── services/       # Deliveries, equipment, evidence packs, 2D/3D routing, Kaya mocks
│   ├── vision/         # CameraWorker, ANPR, QR/ArUco, detector, confidence
│   ├── main.py         # FastAPI app entry point
│   └── mcp_server.py   # FastMCP server (stdio + streamable HTTP)
├── config/             # cameras.yaml, settings.yaml, site_map.yaml, zones.yaml
├── data/               # seed.json, kaya_mock/, sample images
├── firmware/           # ESP32-C3 PlatformIO firmware & Python simulator
├── scripts/            # setup, eval_amber, make_labels, mcp_smoke, make_cert
├── tests/              # Unit, integration, and Amber eval test suite
├── videos/             # Sample camera clips
└── web/                # Dashboard (/), Supervisor (/s), Phone (/m) frontends
```
