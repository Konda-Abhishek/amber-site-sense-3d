"""Rule-based Amber (no API key needed, and the fallback when the model is down: "AI offline").
Maps intents to tools; replies are the tools' own answers. Understands the role's level ("here"), the current
selection ("this") and "the other one" after a choice."""
from __future__ import annotations

import re
from typing import Any

from app.amber import actions as A
from app.amber import context as ctx
from app.amber import resolve as R
from app.amber import tools as T
from app.amber.base import AmberProvider
from app.envelope import Envelope

VERDICT_Q = re.compile(r"\b(right|correct|wrong|ok|okay)\b.*\b(place|shelf|rack|spot|floor|location)\b|"
                       r"\bis (this|it|that)\b.*\b(right|correct|ok|okay|wrong)\b|"
                       r"\bwhat (should|do) i do( next)?\b|\bwhat next\b|\bnext step\b", re.I)
CODE = r"(?:KYC1:)?([A-Z]{2}\d{4})"
DEL = r"(DEL-?\d{4})"
PLATE = r"\b(KY\s?\d{1,2}\s?[A-Z]{1,3}\s?\d{4})\b"
CAMWORD = r"\b(cctv|cam|cams|camera|cameras|feed|tile)s?\b"
TIME = r"\b(\d{1,2}[:.]\d{2}\s*(?:am|pm)?|\d{1,2}\s*(?:am|pm)|(?:half|quarter) (?:past|to) \w+)\b"
EQUIP = {"chiller": "CH-2", "ch-2": "CH-2", "ch2": "CH-2", "switchgear": "SWGR-A", "swgr": "SWGR-A"}


def _d(s: str) -> str:
    s = s.upper()
    return s if "-" in s else s.replace("DEL", "DEL-")


def _level(low: str, c: dict[str, Any]) -> int | None:
    m = re.search(r"\b(?:level|floor|l)\s*(\d)\b", low)
    if m:
        return int(m.group(1))
    if re.search(r"\b(gate|gates|yard)\b", low) and not re.search(r"\bcam|cctv\b", low):
        return 0
    if re.search(r"\b(here|my level|my floor|this level)\b", low):
        return c.get("level")
    return None


def _strip(text: str, *pats: str) -> str:
    s = text
    for p in pats:
        s = re.sub(p, " ", s, flags=re.I)
    return " ".join(s.replace("?", " ").split()).strip(" ,.")


def _camera_words(low: str) -> str | None:
    """The words naming a camera in a sentence: 'cctv 2', or up to 3 words before 'camera' ('gate 1 (north)')."""
    m = re.search(r"\b(cctv|cam|camera)\s*#?\s*(\d)\b", low)
    if m:
        return f"{m.group(1)} {m.group(2)}"
    m = re.search(CAMWORD, low)
    if not m:
        return None
    before = re.split(r"\b(?:on|of|from|at|replay|play|show|me|clip|footage|recording|rewind|the|open|view)\b",
                      low[:m.start()])[-1]
    words = before.split()[-3:]
    return " ".join(words) if words else m.group(0)


class OfflineProvider(AmberProvider):
    name = "offline-rules"

    def route(self, text: str, c: dict[str, Any] | None = None) -> list[tuple[str, dict[str, Any]]]:
        c = c or ctx.current()
        t = text.strip()
        scan = ctx.scan_code(c)
        if scan and not re.search(CODE, t.upper()):
            # a photo was just scanned in Shared Perception: "this", "it", "its shelf" mean that item
            t = re.sub(r"\b(this|that|its|it)\b(\s+(box|item|carton|one))?", scan, t, flags=re.I)
        u = t.upper()
        low = t.lower().replace("\u2019", "'").replace("\u2018", "'")  # phones and speech type curly apostrophes: can’t -> can't
        code = re.search(CODE, u)
        if scan and (m := re.match(r"^(?:please )?(?:notify|tell|alert|ping|message)\s+(?:the |my )?(?:supervisor|sup|super)\b\s*[:,.]?\s*(.*)$", low)):
            sc = c.get("shared_scan") or {}
            lvl = sc.get("level") if isinstance(sc.get("level"), int) else c.get("level")
            role = R.resolve_role(f"L{lvl} supervisor") if lvl is not None and lvl > 0 else R.resolve_role("gate supervisor")
            if role:
                said = t[len(t) - len(m.group(1)):].strip() if m.group(1) else ""
                msg = said or f"{scan.split(':')[1]}: {sc.get('answer') or 'check this item'}"
                return [("notify_role", {"role": role, "message": msg, "confirm": False})]
        if scan and VERDICT_Q.search(low) and not re.search(r"\b(alert|map|camera|clip)\b", low):
            return [("where_does_this_go", {"carton_code": scan.split(":")[1]})]
        dl = re.search(DEL, u)
        plate = re.search(PLATE, u)
        tm = re.search(TIME, low)
        # ---- "the other one" after Amber offered choices
        other = ctx.resolve_other(low, c.get("history_id"))
        if other:
            return self.route(other["say"], c)
        # ---- writes: ask a shelf's supervisor to move a box (preview only; the person confirms)
        mv = A.parse_move(t)
        if mv:
            return [("request_move", {"carton": mv[0], "shelf": mv[1], "confirm": False})]
        # ---- open the hold-to-talk recorder for an instruction to a supervisor
        if re.search(r"\b(record|dictate|voice)\b.*\b(instruction|message|note)\b|\bflag\b.*\bsupervisor\b|"
                     r"\bspeak an instruction\b", low):
            who_m = re.search(r"\b(?:for|to) (?:the )?(.+?supervisor|.+?lead)\b", low)
            return [("record_instruction", {"to": R.resolve_role(who_m.group(1)) if who_m else None})]
        # ---- Investigation Pack: read-only investigations split across parallel workers
        if dl and re.search(r"\b(dispute|disputes|disputing|supplier (?:says|said|claims|claimed)|they (?:say|claim)|claims?)\b", low):
            n = re.search(r"\b(\d{1,3})\s+(?:boxes|cartons|packages|items)\b", low)
            return [("delivery_dispute", {"delivery_id": _d(dl.group(1)), "claimed_count": int(n.group(1)) if n else None})]
        if re.search(r"\bstock[ -]?(?:check|take)\b|\bend[- ]of[- ](?:the )?(?:day|shift) check\b|\breconcile\b", low):
            lv = re.search(r"\b(?:level|floor|l)\s*(\d)\b", low)
            return [("floor_stock_check", {"level": int(lv.group(1)) if lv else 0 if re.search(r"\bground\b", low) else None})]
        m = (re.match(r"^(?:please\s+)?(?:investigate|trace)\s+(?:where\s+)?(?:the\s+|box\s+|carton\s+)*(.+?)"
                      r"(?:\s+went|\s+from the gate|\s+journey)?\s*\??$", low)
             or re.match(r"^where did\s+(?:the\s+|box\s+|carton\s+)*(.+?)\s+go\s*\??$", low))
        if m:
            return [("investigate_lost_box", {"item": code.group(1) if code else t[m.start(1):m.end(1)].strip()})]
        # ---- writes: notify a role (preview only; the person confirms)
        m = re.search(r"^(?:please )?(?:notify|tell|message|ping|text|let)\s+(?:the\s+)?(.+?)(?:\s+know)?(?:\s+that|\s*:|\s*,|\s+to\s+|\s+about\s+)\s*(.+)$", low)
        if m and R.resolve_role(m.group(1)):
            msg = t[m.start(2):].strip()
            return [("notify_role", {"role": R.resolve_role(m.group(1)), "message": msg, "confirm": False})]
        m = re.match(r"^(?:please )?(?:notify|tell|message|ping|text)\s+(?:the\s+)?(.+)$", low)
        if m:  # no separator: "notify the L3 supervisor the hoist is blocked"
            words = m.group(1).split()
            for i in range(min(4, len(words) - 1), 0, -1):
                if re.search(r"(supervisor|sup|super|lead|manager|pm|receiver|foreman)$", words[i - 1]) and \
                        R.resolve_role(" ".join(words[:i])):
                    rest = " ".join(t.split()[len(t.split()) - (len(words) - i):])
                    return [("notify_role", {"role": R.resolve_role(" ".join(words[:i])), "message": rest, "confirm": False})]
        # ---- camera tiles: pause / play / replay a camera (no time, no thing)
        if re.search(r"\b(pause|freeze|stop)\b", low) and (re.search(CAMWORD, low) or "all" in low):
            cam = "all" if re.search(r"\ball\b|\bevery", low) else _strip(low, r"\b(pause|freeze|stop|the|please)\b")
            return [("camera_control", {"camera": cam, "action": "pause"})]
        if re.search(r"\b(play|start|replay|restart)\b", low) and re.search(r"\ball\b", low) and re.search(CAMWORD, low):
            return [("camera_control", {"camera": "all", "action": "replay" if "re" in low.split()[0] else "play"})]
        # ---- clips: "replay the truck at 2:30", "show me the clip of the ball valves"
        if re.search(r"\b(replay|play back|rewind|clip|footage|recording)\b", low) or (re.search(r"\bplay\b", low) and tm):
            cam_words = _camera_words(low)
            on = re.search(r"\b(?:on|at|from) the ([a-z0-9 ]+?)\s*(?:camera|cam)?$", low)  # "... on the hoist"
            if not cam_words and on and R.resolve_camera(on.group(1))["camera"]:
                cam_words = on.group(1)
                low = low[:on.start()].strip()
            off = re.search(r"at (\d+(?:\.\d+)?) ?(?:s|sec|seconds)\b", low)
            what = _strip(low, TIME, r"\bat\b", r"\b(replay|play back|play|rewind|show me|show|the|clip|of|footage|recording|"
                                               r"camera|cam|cctv|seconds|sec|s)\b", r"\d+(?:\.\d+)?")
            if cam_words and not tm and not off and not re.search(r"\b(truck|box|valve|damper|chiller|carton)", low):
                return [("camera_control", {"camera": _strip(cam_words, r"\bthe\b"), "action": "replay"})]
            args: dict[str, Any] = {"camera": _strip(cam_words, r"\bthe\b") if cam_words else None,
                                    "time": tm.group(1).strip() if tm else None, "offset_s": float(off.group(1)) if off else None,
                                    "what": None}
            if what and not off and not (cam_words and R.resolve_camera(what)["camera"]):
                args["what"] = what
            return [("play_clip", args)]
        # ---- open a camera
        if re.search(r"\b(open|show|view|pull up|go to|watch|bring up|look at)\b", low) and re.search(CAMWORD, low) \
                and "alert" not in low:
            cam = _strip(low, r"\b(open|show|view|pull up|go to|watch|bring up|look at|me|the|please|up|live)\b")
            return [("open_camera", {"camera": cam})]
        if re.match(r"^(open|show me|view)\s+(the\s+)?(gate \d|south gate|north gate|hoist|plant room|aisle|store)\b", low):
            return [("open_camera", {"camera": _strip(low, r"\b(open|show|me|view|the)\b")})]
        # ---- filter a screen: "only level 3 alerts", "show wrong floor deliveries"
        if re.search(r"\b(only|just|filter|show)\b", low) and re.search(r"\balerts?\b", low):
            lv = _level(low, c)
            typ = next((ty for ty in ("wrong_floor", "wrong_shelf", "wrong_room", "short_delivery", "damaged")
                        if ty.replace("_", " ") in low), None)
            f: dict[str, Any] = {}
            if lv is not None:
                f["level"] = lv
            if typ:
                f["type"] = typ
            return [("filter_view", {"tab": "alerts", "filters": f})]
        if re.search(r"\b(only|just|filter|show)\b", low) and re.search(r"\bdeliveries\b", low):
            st = next((w for w in ("missing", "wrong floor", "wrong shelf", "wrong room", "wrong gate", "stored", "received",
                                   "waiting", "not arrived") if w in low), None)
            return [("filter_view", {"tab": "deliveries", "filters": {"status": st.capitalize()} if st else {}})]
        # ---- the map
        if re.search(r"\bmap\b", low):
            item = _strip(low, r"\b(show|me|on|the|map|find|where|is|are|it|please|put|in)\b")
            if (not item or re.fullmatch(r"(level|floor) ?\d", item)) and re.search(r"\b(level|floor)\s*\d", low):
                return [("filter_view", {"tab": "map", "filters": {"level": _level(low, c)}})]
            return [("show_on_map", {"item": code.group(1) if code else item})]
        # ---- what needs attention
        if re.search(r"anything stuck|what'?s stuck|\bstuck\b|what should i do|do first|first thing|priorit|"
                     r"what needs (attention|me|doing)|summary|how('?s| is) (my level|level \d|the site|it going|things)|"
                     r"what'?s (wrong|going on|happening)|any (problems|issues)", low):
            return [("site_summary", {"level": _level(low, c)})]
        # ---- explain an alert
        if re.search(r"\b(explain|why)\b", low) and re.search(r"\b(alert|this|that|it)\b", low) or \
                re.search(r"what does (this|that)( alert)? mean", low):
            n = re.search(r"\b(?:alert|#)\s*#?(\d+)", low)
            return [("explain_alert", {"id": n.group(1) if n else None})]
        # ---- item history
        if re.search(r"\b(history|journey|what happened to|where has|where have|track record)\b", low):
            item = code.group(1) if code else _strip(low, r"\b(history|journey|what happened to|where has|where have|"
                                                          r"track record|of|the|been|show|me|for)\b")
            return [("item_history", {"item": item})]
        # ---- equipment in the right place
        if re.search(r"\b(right|wrong|correct)\s+(place|room|spot)|installed|in place\b", low):
            key = next((v for k, v in EQUIP.items() if k in low), None)
            if key:
                return [("verify_equipment", {"serial_or_tag": key})]
        # ---- lights
        if re.search(r"\b(light|blink|flash)\b", low) and (code or re.search(r"\b(light (it )?up|blink|flash|for)\b", low)):
            q = code.group(1) if code else _strip(re.sub(r".*\b(light (it )?up|blink|flash)\b", "", low),
                                                  r"\b(the|shelf|for|light|it|up|please|where|are|is)\b")
            return [("locate", {"carton_code": q})]
        # ---- vague: "did the ferguson stuff come", "that box near the hoist whose is it"
        if re.search(r"\b(did|has|have) (the )?\w+( \w+)? (stuff|things|order|delivery|come|arrive|turn up|show up)|"
                     r"\bwhose\b|\bnear the\b|\bthat box\b", low) and not dl and not plate:
            return [("search_everything", {"query": t})]
        # ---- the original intents
        if re.search(r"\b(verify|check)\b.*\b(serial|sn|chiller|ch-?2|swgr|switchgear|equipment)\b", low) or \
                re.search(r"\b[A-Z0-9]+-SN-\d+\b", u):
            m2 = re.search(r"\b([A-Z0-9]+-SN-\d+)\b", u) or re.search(r"\b(CH-?2|SWGR-?A)\b", u)
            room = re.search(r"\b(L\d-[A-Z]+-\d{2})\b", u)
            key = m2.group(1) if m2 else next((v for k, v in EQUIP.items() if k in low), t.split()[-1])
            return [("verify_equipment", {"serial_or_tag": key, **({"room_code": room.group(1)} if room else {})})]
        if "damage" in low and code:
            note = re.sub(r".*damaged?\s*[:,-]?\s*", "", t) or "reported damaged"
            return [("report_damage", {"carton_code": code.group(1), "note": note or "damaged", "confirm": False})]
        if re.search(r"where (does|do|should) .* go", low) and code:
            return [("where_does_this_go", {"carton_code": code.group(1)})]
        if re.search(r"\b(arrived|arrive|here yet|at the gate)\b", low) and (dl or plate):
            return [("vehicle_status", {"delivery_id_or_plate": _d(dl.group(1)) if dl else plate.group(1).replace(" ", "")})]
        if dl and re.search(r"\b(status|missing|short|count|counted|pod)\b", low):
            return [("delivery_status", {"delivery_id": _d(dl.group(1))})]
        if "evidence" in low and dl:
            return [("evidence_pack", {"delivery_id": _d(dl.group(1))})]
        if dl:
            return [("delivery_status", {"delivery_id": _d(dl.group(1))})]
        if re.search(r"(arriving|expected|deliveries|due) (today|at gate|now)|what'?s arriving|what is arriving|"
                     r"what'?s coming|who'?s coming", low):
            g = re.search(r"gate\s*(\d)", low)
            return [("expected_arrivals", {"gate_id": f"GATE-{g.group(1)}" if g else None})]
        if "alert" in low:
            lv = _level(low, c)
            return [("list_open_alerts", {"zone_id": ("Z-GATE" if lv == 0 else f"Z-L{lv}") if lv is not None else None})]
        m = re.match(r"^(?:i )?(?:can'?t|cannot|could ?n'?t|can not|am unable to) find\s+(?:the\s+|my\s+|a\s+)?(?:box|package|carton|parcel)?\s*(.*)$", low)
        if m:  # "I can't find box DM0401": a missing-box investigation, not a destination question
            return [("find_item", {"item": t[m.start(1):].strip() or t})]
        m = re.match(r"^(?:please )?(?:go )?(?:find|search for|look for|track down)\s+(.+)$", low)
        if m:  # a search: records first, then what a camera can prove now
            return [("find_item", {"item": t[m.start(1):].strip()})]
        m = re.search(r"where (?:is|are|'s)\s+(.+?)\??$", low) or re.search(r"(?:find|locate)\s+(.+?)\??$", low)
        if m or code:
            q = code.group(1) if code else m.group(1)
            return [("find_material", {"query": q})]
        if plate:
            return [("vehicle_status", {"delivery_id_or_plate": plate.group(1).replace(" ", "")})]
        words = _strip(low, r"\b(the|a|an|um|uh|ok|okay|so|and|please|amber|hey)\b")
        if words and len(words) > 2:
            return [("search_everything", {"query": t})]
        return []

    def chat(self, text: str, context: dict[str, Any] | None = None,
             history: list[dict[str, Any]] | None = None) -> tuple[str, list[Envelope], dict[str, Any]]:
        calls = self.route(text, context)
        envs = [T.call(name, {k: v for k, v in args.items() if v is not None}) for name, args in calls]
        if not envs:
            return ("I can find material, show it on the map, open cameras and clips, filter alerts, summarise what's "
                    "stuck, explain an alert and message a supervisor. Try 'anything stuck?' or 'open cctv 2'.", [],
                    {"models": ["amber-offline"], "cost_usd": 0.0})
        from app.display import plain_codes

        e = envs[-1]
        reply = plain_codes(e.answer)
        if calls[-1][0] == "where_does_this_go" and ctx.scan_code(context) and VERDICT_Q.search(text):
            v = ctx.verdict(context)
            sc = (context or {}).get("shared_scan") or {}
            nxt = f" {sc['human_action']}" if sc.get("human_action") and re.search(r"\bwhat\b|\bnext\b", text, re.I) else ""
            reply = f"{plain_codes(v)}{nxt} Its record: {reply}" if v else reply
        if e.status == "ok" and e.confidence < 0.9:
            reply += f" (confidence {e.confidence:.2f})"
        if e.status in ("needs_human", "unmatched") and e.human_action and not e.data.get("choices") \
                and not e.data.get("needs_confirmation"):
            reply += f" {e.human_action}"
        return reply, envs, {"models": ["amber-offline"], "cost_usd": 0.0}
