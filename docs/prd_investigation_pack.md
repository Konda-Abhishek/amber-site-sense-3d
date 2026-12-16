# PRD: Investigation Pack (subagents for Amber)

| | |
|---|---|
| **Status** | Draft, for team review |
| **Date** | 16 Dec 2026 |
| **Builds on** | Item search (`find_item`), sightings, evidence pack, Steps view |
| **Scope** | One feature pack with three read-only tools that Amber can call at any time |

---

## 1. Problem

Amber answers "where is X?" from the **last recorded sighting**. That works until a box goes missing between checkpoints. Then someone has to:

- scrub hours of footage from several cameras by hand,
- cross-check records floor by floor at the end of the day, or
- assemble proof when a supplier disputes a delivery count.

These jobs are slow, repetitive, and spread across many cameras and floors. Each piece can be done on its own and the results merged at the end, which is the case where parallel workers (subagents) beat a single agent.

## 2. Goals

1. **Lost-box investigation:** rebuild a box's journey (gate → hoist → floor → shelf) from camera footage and report where it was last seen, with evidence.
2. **End-of-day stock check:** list every box whose records and sightings disagree, per floor and per supervisor.
3. **Delivery dispute:** compare a supplier's claim with gate footage, records and later sightings, and produce an evidence pack.
4. Make all three callable **from Amber** (chat, voice, MCP), as one **Investigation Pack**.

## 3. Non-goals

- **No continuous real-time tracking.** Live detection stays with the existing vision pipeline and rules.
- **No people tracking.** Workers look for box labels only; no person detection, faces or worker IDs.
- **No automatic writes.** The pack never raises alerts, moves boxes or edits records by itself.
- **No external agent framework** (for example Hermes Agent). Everything runs inside this project.
- **No new database tables** in v1. Results live in the tool's response, not in storage.

## 4. Users

| User | Uses |
|---|---|
| Floor supervisor (SUP-L2 …) | Lost-box investigation, stock check for their floor |
| Logistics lead (LEAD-LOG) | Stock check across floors, delivery disputes |
| Project manager | Dispute evidence, summaries |
| Kaya's Amber (via MCP) | Any of the three, on a user's behalf |

## 5. The three tools

All three return the standard envelope (`status`, `answer`, `data`, `confidence`, `sources`) and are **read-only**.

### 5.1 `investigate_lost_box`

**Say:** "Investigate where DM0401 went", "Trace BV2401 from the gate".

**Input:** `item` (box code or item name), optional `since` and `until` times, optional `max_cameras`.

**Flow:**
1. The coordinator resolves the item to its boxes (same resolver as `find_item`; several matches return `choices`, never a guess).
2. It sets the **time window**: from receipt at the gate (or delivery slot) until now.
3. It builds the **route**: gate camera → hoist camera(s) → aisle camera on the destination floor, plus any camera that already has a sighting of the box.
4. It starts **one worker per camera**, in parallel. Each worker scans that camera's footage in the window for the box's label and returns its sightings: time, clip second, shelf if resting, and confidence.
5. It **merges** the results into a timeline and finds the **last confirmed place** and any **gap** (seen at the gate, never at the hoist).
6. It answers with the timeline, the last place, next places to check, and an **offer**, never an automatic send: "Send a move request?" or "Flag to SUP-L2?". That offer uses the existing preview → Confirm flow.

**Example answer:** "DM0401: Gate 1 10:02 → Hoist L3 10:20 (wrong floor) → not seen since. Last confirmed: hoist landing L3. Check the L3 landing area first."

### 5.2 `floor_stock_check`

**Say:** "Run the end-of-day stock check", "Stock check level 2".

**Input:** optional `level` (default all floors).

**Flow:**
1. **One worker per floor**, in parallel. Each compares the boxes that should be on that floor (destination) with what sightings and scans show.
2. Each worker returns the problem boxes in five groups:
   - **missing**: received, never seen on the floor
   - **wrong shelf**: resting on another shelf
   - **wrong floor**: seen on another level
   - **stale**: not seen for N hours
   - **unknown**: labels seen that are not in any record
3. The coordinator merges them into **one report per supervisor**, sorted by severity.

This first version uses **records and sightings only**, not footage, so it is fast and works offline.

### 5.3 `delivery_dispute`

**Say:** "Supplier says DEL-2211 had 6 boxes", "Build dispute evidence for DEL-2211".

**Input:** `delivery_id`, optional `claimed_count` and `claimed_codes`.

**Flow (three workers in parallel):**
1. **Gate footage worker:** counts and lists the box labels seen at receipt (POD clip, gate camera).
2. **Records worker:** PO lines, booking, receipt time, declared issues.
3. **After-receipt worker:** for each box, whether it was seen anywhere on site after receipt.

The coordinator compares the claim with the evidence ("claimed 6, counted 5 at the gate, DM0402 never seen anywhere") and links to the existing **evidence pack** (ZIP/PDF) for the delivery.

## 6. How the subagents work

```
Amber ── tool call ──▶ Coordinator (plans: items, time window, cameras or floors)
                          │
            ┌─────────────┼─────────────┐   parallel, each with its own time budget
         Worker A      Worker B      Worker C
         (camera /     (camera /     (records /
          floor)        floor)        sightings)
            └─────────────┼─────────────┘
                          ▼
                Coordinator merges ──▶ one envelope: answer, timeline, sources, offers
```

- **With `GEMINI_API_KEY` set, every worker is an AI agent** (`app/amber/packs/agents.py`): a Gemini model with
  its own role prompt and its own read-only tools (camera agents: `read_camera_records`, `scan_camera_footage`;
  scans agent: `read_phone_and_map_scans`; floor agents: `list_floor_problems`; dispute agents:
  `read_delivery_records`, `read_gate_count`, `find_boxes_after_receipt`). Each runs its own function-calling loop
  in parallel and writes a finding. A **coordinator agent** writes the final answer from the findings.
- **Grounding.** Positions and counts come only from what the agents' tools returned, never from their prose. An
  agent that answers without calling a tool is replaced by the code worker. The coordinator's text is accepted only
  if every box code and shelf it names is in the evidence; otherwise the checked answer is used.
- **Looking at footage is done by vision code** (QR decode, scripted replay), called as a tool by the agent.
- **No key, network error or timeout:** the same checks run as code workers, labelled `⚙ code worker` in Steps, so
  the demo never stops. `AMBER_PACK_AGENTS=off` forces code workers. Models: `AMBER_AGENT_MODEL` and
  `AMBER_COORDINATOR_MODEL` (default `GEMINI_MODEL`).
- **Visible.** Every agent event (start, tool call, finding, fallback) goes out on `/api/stream` as `agent`; `./amber`
  prints them live. Steps lists each agent with model, tools called, finding and time; `data.ai` has tokens and cost.
- **A worker that fails or times out** returns a `needs_human` part ("Hoist camera: footage not available for 10:00–11:00"). The investigation still completes with what the others found.

### Footage sources

| Mode | What workers scan |
|---|---|
| **Demo (v1)** | The demo clips. For scripted cameras, the worker reads the clip's `script.json` carton events. Otherwise it runs real vision on the clip. |
| **Live site (later)** | A rolling recording of each camera (for example the last 24 h). **This does not exist yet** and needs a privacy decision (see §11). |

## 7. Integration with Amber

- **Code:** a new module `app/amber/packs/investigations.py`. Tools are registered in `app/amber/tools.py` (`EXTRA`, `PARAMS`) and are **not** in `WRITE_TOOLS`.
- **Offline router (`app/amber/offline.py`):** routes "investigate / trace … box", "stock check" and "supplier says … / dispute DEL-…".
- **LLM prompt (`app/amber/base.py`):** one line per tool describing when to use it.
- **MCP (`app/mcp_server.py`):** the three tools, annotated read-only.
- **UI:**
  - the **Steps** button shows each worker as its own step, with status and findings
  - the timeline is shown in the answer card
  - offers appear as buttons that open the normal preview and **Confirm**
- **Harness:** each investigation records its outcome label and worker count and duration, never box contents or words (the existing trace rules).

## 8. Guardrails

1. **Read-only:** no tool in the pack changes data. Writes happen only through existing write tools, after **Confirm**.
2. **Evidence or nothing:** every sighting in a timeline carries a source (camera, clip, second). With no sources, the result is `needs_human`, not `ok`.
3. **No guessing:** ambiguous items return `choices`; gaps are reported as gaps, not filled in.
4. **Box-only vision:** workers decode labels; no person class, no face crops, and crops follow the existing 60% frame limit.
5. **Limits per call:** maximum cameras (default 4, cap 8), maximum time window (default 8 h, cap 24 h), total time budget (default 20 s). Over the limit returns a partial result that says what was skipped.
6. **Labels on every answer:** demo-replay sightings are labelled *demo replay*, as `find_item` does today.

## 9. Acceptance criteria (v1, demo data)

- [ ] "Investigate where DM0401 went" returns a timeline built from at least two cameras, each step with a source, and the last confirmed place.
- [ ] An item that matches several boxes returns `choices`; nothing is investigated until one is picked.
- [ ] A worker that times out or has no footage does not break the investigation; its step shows `needs_human`.
- [ ] "Stock check level 2" lists wrong-shelf box DM0401 (after the aisle clip has played) and boxes never seen on the floor.
- [ ] "Supplier says DEL-2211 had 6 boxes" reports 5 counted at the gate, DM0402 missing, and links the evidence pack.
- [ ] No pack tool creates an alert, sighting or record change (checked by test).
- [ ] All three work with **no AI key** (offline) and are callable over **MCP**.
- [ ] Steps shows one entry per worker.
- [ ] The existing test suite still passes; new tests cover each tool, timeouts, limits and the read-only rule.

## 10. Success metrics

| Metric | Target |
|---|---|
| Lost-box: correct last location (demo set) | ≥ 90% |
| Lost-box: time to answer (4 cameras, demo) | < 20 s |
| Stock check: discrepancies found vs. hand-made list | 100% recall, < 5% false |
| Dispute: claim vs. gate count correct | 100% on demo deliveries |
| Writes made by the pack | 0 |

## 11. Open questions

1. **Recording for live sites:** should cameras keep a rolling recording (how long, who can see it, auto-delete)? Investigating "earlier" on a real site is impossible without it, and the footage will contain workers.
2. **Clip time vs. wall-clock time:** demo clips have seconds, not times of day. Do we map each clip to a start time for timelines, or show clip offsets only?
3. **Stale threshold:** after how many hours unseen is a box "stale" in the stock check?
4. **Who can run what:** should stock checks across all floors be limited to LEAD-LOG and the PM?
5. **Scheduling:** should the stock check also run automatically at end of shift (later version)?

## 12. Risks

| Risk | Mitigation |
|---|---|
| CCTV too far away to read labels | Checkpoint cameras close to the flow; bigger labels or pallet labels; report "not readable" rather than guess |
| Same-looking boxes confused across cameras | Only count a sighting when the **label is decoded**; never match on appearance |
| Long footage windows are slow | Per-worker time budget, window cap, parallel workers |
| Privacy (footage shows workers) | Box-only decoding, no person class, recording policy decided before any live rollout |
| Demo results mistaken for live evidence | *demo replay* labels on every step |

## 13. Milestones

1. **M1, pack skeleton and `investigate_lost_box` on demo clips:** coordinator, parallel workers, merge, Steps view, offline route, tests.
2. **M2, `floor_stock_check`:** records and sightings only.
3. **M3, `delivery_dispute`:** reuse the POD and evidence pack.
4. **M4, Amber wiring:** LLM prompt lines, MCP tools, offers that open preview → Confirm.
5. **Later:** a rolling recording buffer for live sites (after the privacy decision), and a scheduled end-of-shift stock check.
