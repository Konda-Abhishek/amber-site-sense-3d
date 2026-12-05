# Amber Site Sense

**Contextual intelligence for construction logistics.** Amber watches site gates, hoists, aisles, and plant rooms through standard cameras, a phone/glasses POV, and ESP32 shelf lights—answering where deliveries, cartons, and equipment are using verified site records rather than guesses.

- **Grounded & verifiable:** Every tool returns a structured JSON envelope (`status`, `answer`, computed `confidence`, `sources`, `needs_human`, `model_info`). An `ok` response without sources is rejected by schema.
- **No invented answers:** Unrecognized plates, codes, or parts return `unmatched` and escalate to a supervisor.
- **Privacy-first:** No person class exists in any detector. Only cropped plates, cartons, and labels are stored; unmatched plates are kept as 24-hour expiring HMAC hashes.
- **22 MCP & AI tools:** The dashboard, supervisor inbox (`/s`), phone app (`/m`), Amber chat, and external MCP clients all share the same tool layer.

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
| **Dashboard** | `http://localhost:8000/` | Live camera tiles (with stream switcher), Deliveries log, Gates, Alerts, Cartons, Equipment, 2D Map, 3D Site, Amber chat |
| **Supervisor App** | `http://localhost:8000/s` | Role-filtered alert inbox, floor feed, SSE push notifications, voice alerts |
| **Phone / Glasses** | `http://localhost:8000/m` | On-device QR decoding, receiving count/POV clip, damage reports, equipment verification |
| **MCP (HTTP)** | `http://localhost:8000/mcp/` | Streamable HTTP MCP endpoint (`python -m app.mcp_server` for stdio) |

### Environment Configuration (`.env`)

Copy `.env.example` to `.env` to enable Gemini-powered Amber chat or remote MCP access:

```env
GEMINI_API_KEY=your_key_here
GEMINI_MODEL=gemini-3.5-flash-lite
AMBER_PROVIDER=auto            # auto | gemini | anthropic | offline
```

- Without an API key, Amber runs **100% locally** using deterministic offline rules and RapidOCR.
- Set `AMBER_KEEP_DB=1` to preserve the SQLite database across restarts, or `AMBER_AUTOPLAY=1` to auto-start camera feeds on boot.
- For phone camera access over Wi-Fi (HTTPS), run `.\.venv\Scripts\python scripts\make_cert.py` and pass `--port 8443 --ssl-keyfile certs/key.pem --ssl-certfile certs/cert.pem`.

---

## Workflows

### 1. End-to-End Site Intelligence Pipeline

```mermaid
flowchart LR
    A["Cameras / Webcam / RTSP<br/>(Gate, Hoist, Aisle, Room, POV)"] --> B["CameraWorker<br/>(Live Vision or Scripted Demo)"]
    P["Phone / Glasses (/m)<br/>On-device QR + POV"] --> C["Rules & Services<br/>(Vehicles, Cartons, Equipment)"]
    B --> C
    C --> D["SQLite (WAL) +<br/>Kaya Mocks (Last Mile / OFCI)"]
    C --> E["Alerts & Escalation<br/>(Zone Routing + SSE Push)"]
    C --> F["Shelf Lights<br/>(ESP32-C3 / Simulator)"]
    D --> G["22 Amber Tools<br/>(Chat + MCP Server)"]
    E --> H["Dashboard (/) &<br/>Supervisor Inbox (/s)"]
```

### 2. Gate Arrival & Verification Workflow

```mermaid
flowchart TD
    V["Vehicle at Gate<br/>(ANPR Plate + Pass QR)"] --> M{"Match Against<br/>Scheduled Bookings"}
    M -->|"Confidence >= 0.90<br/>Correct Gate"| OK["Mark Arrived +<br/>Update Last Mile"]
    M -->|"Confidence >= 0.90<br/>Wrong Gate"| WG["Alert: Wrong Gate<br/>(Redirect Driver Action)"]
    M -->|"0.60 <= Confidence < 0.90"| HC["Alert: Needs Human Confirm<br/>(Auto-resolves on clean read)"]
    M -->|"Confidence < 0.60 / Unknown"| UN["Unmatched Vehicle<br/>(Store 24h HMAC Hash Only)"]
```

### 3. Hoist, Shelf & Put-Away Workflow

```mermaid
flowchart LR
    H["Hoist Landing L3"] -->|"Wrong Floor Inbound"| WF["Alert: Wrong Floor<br/>(Notify L3 & L2 Supervisors)"]
    H -->|"Correct Floor / Outbound"| OK1["Log Sighting"]
    A["Store Aisle Camera"] -->|"Carton on Wrong Shelf"| WS["Alert: Wrong Shelf +<br/>Blink Wrong & Target Lights"]
    WS -->|"Moved to Correct Shelf"| AR["Auto-Resolve Alert +<br/>Turn Off Lights"]
    A -->|"Unlabelled Box"| UO["Alert: Unidentified Object"]
```

### 4. Amber AI Assistant & Safe Write Flow

```mermaid
sequenceDiagram
    participant U as User (/, /s, /m)
    participant C as Context Builder
    participant L as Gemini / Offline Rules
    participant T as 22 Amber Tools
    U->>C: Question + role + active screen state
    C->>L: Prompt + last 10 turns (30 min window)
    L->>T: Call read/action tools (confirm=false)
    T-->>L: Envelope (answer, confidence, sources, ui_action)
    alt Read or UI Action
        L-->>U: Grounded answer + Clip / Map / 3D / Camera buttons
    else Write Action (damage, alert, notify, confirm vehicle)
        L-->>U: Preview card with Confirm / Cancel buttons
        U->>T: Explicit POST /api/amber/confirm (confirm=true)
    end
```

---

## Core Capabilities

### Live Cameras & Stream Switching
- Each camera tile on `/` supports **▶ Play / replay**, **❚❚ Pause**, **⤢ Enlarge**, and an inline **stream selector dropdown** (`Webcam 0–2`, any `.mp4` clip in `videos/`, or a custom `rtsp://` / file path).
- Clicking any camera preview flies the **3D Site** view directly to that camera's coverage zone.
- Demo clips run in **scripted mode** (`script:` in `config/cameras.yaml`) for deterministic alerts and bounding-box tracking; remove `script:` on any camera to run the live OpenCV/ONNX vision pipeline.

### Plain-Language Deliveries Log
- Available on the **Overview** tab (and its own **Deliveries** tab on narrow screens `< 1024px`).
- Shows plain-language item titles, delivery status (`Arrived`, `Missing`, `Wrong floor`, `Wrong shelf`, `Wrong gate`, `Not arrived`, `Stored`), full journey timeline, event clip playback, and one-click **Evidence Pack** ZIP/PDF export.

### 2D "Find It" Map & 3D Site View
- **2D Map (`config/site_map.yaml`):** Plots Ground, Level 2, and Level 3 with sharp pins (shelf-verified) vs. shaded circles (gate/hoist sightings), walking routes across hoist edges, **Light up shelf**, and **Found / moved it** actions.
- **3D Site (`app/services/bim.py`):** Interactive Three.js building model synchronized with the 2D routing graph (`GET /api/bim/route`), supporting floor cutaway, camera view cones, and rack-level item pins.

### Amber AI & MCP Tools (`app/amber/tools.py`)
| Category | Tools |
|---|---|
| **Operations (12)** | `expected_arrivals`, `vehicle_status`, `confirm_vehicle_match` *(write)*, `find_material`, `where_does_this_go`, `locate`, `delivery_status`, `report_damage` *(write)*, `verify_equipment`, `list_open_alerts`, `post_supervisor_alert` *(write)*, `evidence_pack` |
| **UI & Dispatch (6)** | `open_camera`, `play_clip`, `camera_control`, `filter_view`, `show_on_map`, `notify_role` *(write)* |
| **Site Search (4)** | `search_everything`, `site_summary`, `explain_alert`, `item_history` |

> MCP exposes 20 tools (`camera_control` and `filter_view` are dashboard-only). Set `AMBER_MCP_TOKEN` before exposing `/mcp/` beyond localhost.

---

## Demo Walkthrough

| Camera / Page | Trigger | Expected Outcome |
|---|---|---|
| **Gate 1 North** (`04_gate_vehicles.mp4`) | Press Play | Misread plate → *needs confirm*; `KY01AB1234` + pass → *arrived* (auto-resolves); `KY02CD5678` → *wrong gate*; `KY99ZZ0000` → *unexpected vehicle* (hash only) |
| **Site entrance road** (`07_site_entrance.mp4`) | Press Play | Tracks plate `93H07560` and marks `DEL-2245` *arrived* |
| **Hoist landing L3** (`02_hoist_l3.mp4`) | Press Play | `BV2401` → *wrong floor* (red box); `CH0201` → *L3 ok* (green box) |
| **Floor 2 Store aisle** (`06_forklift_aisle.mp4`) | Press Play | Tracks `DM0401` to wrong shelf `L2-B1` (red, blinks shelf lights); unlabelled stack → *unidentified object* |
| **L3 plant room** (`05_install_room.mp4`) | Press Play | `CH-2` chiller tag in `L3-PR-01` → *wrong room, stop install* (critical) |
| **Phone `/m` → Receive** | Load `videos/01_gate_pov.mp4` | Counts 5 of 6 cartons → *short delivery*, `DM0402` missing + Evidence Pack ZIP |
| **Phone `/m` → Verify** | Upload `data/samples/nameplate_wrong.jpg` | Serial mismatch detected → *Hold receipt* |

---

## Confidence & Privacy Model

- **Computed Confidence:**
  - *Plate only:* `ocr_mean × (1 − 0.25·distance) × min(1, frames/5) × margin_factor × size_factor`
  - *Gate pass QR:* `0.97` standalone, `1.0` when plate agrees
  - *Thresholds:* `>= 0.90` auto-act · `0.60–0.90` human confirmation · `< 0.60` unmatched
- **Data Minimization:** `save_crop` rejects crops larger than 60% of the frame; person classes are banned from all detectors; unmatched plates are stored as `SITE_SECRET` HMAC hashes and purged after 24 hours.

---

## Testing & Useful Commands

```powershell
# Run full test suite (offline, no API key required)
.\.venv\Scripts\python -m pytest -q

# Evaluate Amber AI (offline vs. Gemini)
.\.venv\Scripts\python scripts\eval_amber.py --provider offline
.\.venv\Scripts\python scripts\eval_amber.py --provider gemini --delay 12

# Verify MCP tool schemas
.\.venv\Scripts\python scripts\mcp_smoke.py --http http://localhost:8000/mcp/

# Generate printable QR / ArUco labels (output/labels/)
.\.venv\Scripts\python scripts\make_labels.py

# Simulate an ESP32-C3 shelf light
.\.venv\Scripts\python firmware\shelf-light\sim.py --device shelf-light-01 --key dev-key-01
```

---

## Repository Structure

```text
├── app/
│   ├── amber/          # 22 tools, context memory, Gemini/Anthropic/offline providers
│   ├── alerts/         # Zone routing, escalation, SSE stream
│   ├── routers/        # FastAPI endpoints (core, network, maps, bim)
│   ├── rules/          # Vehicle & carton state machines + confidence scoring
│   ├── services/       # Deliveries, equipment, evidence packs, 2D/3D routing, Kaya mocks
│   ├── vision/         # CameraWorker, ANPR, QR/ArUco, detector, scripted playback
│   ├── main.py         # FastAPI app entry point
│   └── mcp_server.py   # FastMCP server (stdio + streamable HTTP)
├── config/             # cameras.yaml, settings.yaml, site_map.yaml, zones.yaml
├── data/               # seed.json, kaya_mock/, sample images
├── firmware/           # ESP32-C3 PlatformIO firmware & Python simulator
├── scripts/            # setup, eval_amber, track_box, make_labels, mcp_smoke, make_cert
├── tests/              # Unit, integration, and Amber eval test suite
├── videos/             # Demo clips & .script.json timelines
└── web/                # Dashboard (/), Supervisor (/s), Phone (/m) frontends
```
