import os
import json
import datetime
import requests
import re
import itertools
from icalendar import Calendar
from slack_sdk import WebClient
from google import genai
from drive_storage import load_ledger, save_ledger, get_calendar_service

SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN")
CHANNEL_ID = os.environ.get("SLACK_CHANNEL_ID")
CALENDAR_URL = os.environ.get("ICAL_URL")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

CHORE_DETAILS = {
    "Kitchen": "Disinfectant wipe of counters, clean stove/walls, clean sink/tap area, vacuum/sweep and mop, trash & recycling, check microwave/airfryer",
    "Living Room": "Vacuum and sweep, tidy table, wash/replace tablecloth if needed, fluff cushions, fold blankets, water plants",
    "Hallways": "Vacuum/sweep and mop hallways, sweep stairs, tidy hallway tables and entry area, water plants",
    "Garden": "Clear ashtrays, weed concrete patio, wipe table/chairs, tidy basin, quick clean outside toilet",
    "Upstairs Bathroom": "Scrub shower (floor/walls), wipe sink, toilet disinfectant, take out trash, vacuum/mop floors",
    "Downstairs Bathroom": "Scrub shower (floor/walls), wipe sink, toilet disinfectant, take out trash, vacuum/mop floors"
}

MAIN_ZONES = ["Kitchen", "Living Room", "Hallways", "Garden"]

client = WebClient(token=SLACK_BOT_TOKEN)

if GEMINI_API_KEY:
    ai_client = genai.Client(api_key=GEMINI_API_KEY)
    model_id = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
else:
    ai_client = None
    model_id = None

AWAY_KEYWORDS = (
    "away", "gone", "out of town", "holiday", "vacation",
    "travel", "traveling", "travelling", "visiting", "flying", "trip"
)

def get_calendar_id():
    if not CALENDAR_URL: return None
    match = re.search(r'/ical/([^/]+)/private', CALENDAR_URL)
    if match:
        return match.group(1).replace('%40', '@')
    return None

def parse_absences_fallback(messages, ledger):
    """Regex/keyword fallback for explicit YYYY-MM-DD date ranges when Gemini is unavailable."""
    print("💡 [Discovery] Using fallback regex/keyword absence parser...")
    absences = []
    users = ledger.get("users", {})

    for msg in messages:
        text = msg.get("text") or ""
        lower = text.lower()
        if not any(kw in lower for kw in AWAY_KEYWORDS):
            continue

        dates = re.findall(r'\b(\d{4}-\d{2}-\d{2})\b', text)
        if len(dates) < 2:
            continue

        try:
            d1 = datetime.date.fromisoformat(dates[0])
            d2 = datetime.date.fromisoformat(dates[1])
        except ValueError:
            continue

        start_d, end_d = (d1, d2) if d1 <= d2 else (d2, d1)
        if start_d == end_d:
            end_d = start_d + datetime.timedelta(days=1)

        # Prefer a housemate explicitly named in the message (e.g. "Britu is away..."), else the sender
        matched_uid = None
        for uid, udata in users.items():
            name = (udata.get("name") or "").strip()
            if name and re.search(rf'\b{re.escape(name.lower())}\b', lower):
                matched_uid = uid
                break

        if not matched_uid:
            sender = msg.get("user")
            if sender in users:
                matched_uid = sender

        if not matched_uid:
            continue

        is_sublet = "sublet" in lower or "guest" in lower
        absences.append({
            "user_id": matched_uid,
            "name": users[matched_uid]["name"],
            "start": start_d.isoformat(),
            "end": end_d.isoformat(),
            "sublet": is_sublet,
            "thread_ts": msg.get("thread_ts") or msg.get("ts"),
        })

    return absences

def _fetch_recent_human_messages(lookback_days=14):
    """Fetches top-level messages and their thread replies from the last lookback_days, excluding bots."""
    oldest = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=lookback_days)).timestamp()
    res = client.conversations_history(channel=CHANNEL_ID, oldest=oldest)
    top_messages = res.get("messages", [])
    collected = []

    for m in top_messages:
        is_bot = bool(m.get("bot_id")) or m.get("subtype") == "bot_message"
        if not is_bot and m.get("user") and m.get("text"):
            collected.append(m)

        # Also inspect thread replies (including replies under bot chore posts)
        if m.get("reply_count", 0) > 0 and m.get("ts"):
            try:
                rep_res = client.conversations_replies(channel=CHANNEL_ID, ts=m["ts"], oldest=oldest)
                for r in rep_res.get("messages", [])[1:]:
                    r_is_bot = bool(r.get("bot_id")) or r.get("subtype") == "bot_message"
                    if not r_is_bot and r.get("user") and r.get("text"):
                        collected.append(r)
            except Exception as e:
                print(f"⚠️ [Discovery] Could not fetch replies for thread {m['ts']}: {e}")

    return collected

def discover_absences_with_ai(ledger):
    calendar_id = get_calendar_id()
    if not calendar_id:
        print("⚠️ [Discovery] No valid ICAL_URL / calendar_id configured. Skipping absence discovery.")
        return

    print(f"🔍 [Discovery] Scanning Slack (last 14 days, including threads) for absence mentions...")
    try:
        messages = _fetch_recent_human_messages(lookback_days=14)
    except Exception as e:
        print(f"❌ Slack Error during absence discovery: {e}")
        return

    if not messages:
        print("ℹ️ [Discovery] No human Slack messages found in the lookback window.")
        return

    new_absences = None
    if ai_client:
        thread_text = "\n".join([f"[ts:{m.get('thread_ts') or m.get('ts')}] <@{m.get('user')}>: {m.get('text')}" for m in messages])
        user_context = ", ".join([f"{u['name']} (ID: {uid})" for uid, u in ledger["users"].items()])
        today_str = datetime.date.today().strftime("%Y-%m-%d")

        prompt = f"""
        Identify anyone mentioned as currently away, or going away/out/on holiday/vacation/traveling, overlapping today or the next 60 days.
        Today: {today_str}. Housemates: {user_context}.
        Messages:
        {thread_text}

        Return a JSON list of objects: [{{"user_id": "...", "name": "...", "start": "YYYY-MM-DD", "end": "YYYY-MM-DD", "sublet": bool, "thread_ts": "..."}}]
        Use the exact housemate name and ID from the list above. Use the ts value in brackets for thread_ts.
        If nobody is mentioned as away, return [].
        """
        try:
            print(f"🤖 [Discovery] Querying Gemini ({model_id})...")
            response = ai_client.models.generate_content(
                model=model_id,
                contents=prompt,
                config={"response_mime_type": "application/json"},
            )
            raw_text = (response.text or "").strip()
            print(f"🤖 [Discovery] Gemini response: {raw_text}")
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError:
                json_match = re.search(r'\[[\s\S]*\]', raw_text)
                parsed = json.loads(json_match.group(0)) if json_match else None

            if isinstance(parsed, list):
                new_absences = parsed
            else:
                print("⚠️ [Discovery] Gemini returned unexpected non-list JSON; falling back.")
        except Exception as e:
            print(f"❌ AI Discovery failed: {e}")
    else:
        print("⚠️ [Discovery] GEMINI_API_KEY not set; skipping AI call.")

    if new_absences is None:
        new_absences = parse_absences_fallback(messages, ledger)

    if not new_absences:
        print("ℹ️ [Discovery] No new absences detected.")
        return

    try:
        cal_service = get_calendar_service()
        for abs_info in new_absences:
            name = (abs_info.get("name") or "").strip()
            start_s = abs_info.get("start")
            end_s = abs_info.get("end")
            if not name or not start_s or not end_s:
                continue
            try:
                s_date = datetime.date.fromisoformat(str(start_s)[:10])
                e_date = datetime.date.fromisoformat(str(end_s)[:10])
            except ValueError:
                print(f"⚠️ [Discovery] Skipping invalid dates for {name}: {start_s} -> {end_s}")
                continue
            if e_date <= s_date:
                e_date = s_date + datetime.timedelta(days=1)

            start_s, end_s = s_date.isoformat(), e_date.isoformat()
            event_title = f"Away: {name}" + (" (Sublet)" if abs_info.get("sublet") else "")
            time_min = f"{start_s}T00:00:00Z"
            time_max = f"{end_s}T23:59:59Z"
            existing = cal_service.events().list(
                calendarId=calendar_id, q=event_title, timeMin=time_min, timeMax=time_max
            ).execute()
            if not existing.get("items"):
                print(f"📅 [Calendar] Creating: {event_title} ({start_s} to {end_s})")
                event_body = {"summary": event_title, "start": {"date": start_s}, "end": {"date": end_s}}
                cal_service.events().insert(calendarId=calendar_id, body=event_body).execute()

                reply_ts = abs_info.get("thread_ts")
                if reply_ts:
                    try:
                        client.chat_postMessage(
                            channel=CHANNEL_ID,
                            thread_ts=reply_ts,
                            text=f"📅 Noted! Added *{event_title}* ({start_s} to {end_s}) to the calendar.",
                        )
                    except Exception as e:
                        print(f"⚠️ [Discovery] Could not post Slack confirmation: {e}")
            else:
                print(f"ℹ️ [Calendar] Already exists: {event_title} ({start_s} to {end_s})")
    except Exception as e:
        print(f"❌ Calendar sync failed during absence discovery: {e}")

def get_away_status(ledger, week_start, week_end):
    """Checks Calendar for overlaps with the chore week."""
    away_skip = []
    away_sublet = []
    calendar_id = get_calendar_id()
    if not calendar_id: return [], []

    try:
        cal_service = get_calendar_service()
        # Fetch events for the next month to be safe
        time_min = week_start.strftime("%Y-%m-%dT00:00:00Z")
        time_max = (week_end + datetime.timedelta(days=30)).strftime("%Y-%m-%dT23:59:59Z")
        
        events_result = cal_service.events().list(
            calendarId=calendar_id, timeMin=time_min, timeMax=time_max,
            singleEvents=True, orderBy='startTime'
        ).execute()
        events = events_result.get('items', [])

        for event in events:
            summary = event.get('summary', '').lower()
            if not any(word in summary for word in ['away', 'holiday', 'out', 'vacation']):
                continue
            
            start_raw = event['start'].get('date') or event['start'].get('dateTime')
            end_raw = event['end'].get('date') or event['end'].get('dateTime')
            ev_start = datetime.datetime.fromisoformat(start_raw.split('T')[0]).date()
            ev_end = datetime.datetime.fromisoformat(end_raw.split('T')[0]).date()

            # CHECK OVERLAP WITH CHORE WEEK (week_start to week_end)
            # Overlap exists if (start1 <= end2) AND (end1 >= start2)
            if ev_start < week_end and ev_end > week_start:
                is_sublet = "sublet" in summary or "guest" in summary
                for user_id, user_data in ledger["users"].items():
                    if user_data["name"].lower() in summary:
                        print(f"🚩 [Status] {user_data['name']} OVERLAPS with this week ({ev_start} to {ev_end})")
                        if is_sublet:
                            away_sublet.append(user_id)
                        else:
                            away_skip.append(user_id)
            else:
                print(f"⏭️ [Status] Skipping future/past event '{summary}' ({ev_start} to {ev_end})")
                        
    except Exception as e:
        print(f"❌ Calendar API check failed: {e}")
        
    return list(set(away_skip)), list(set(away_sublet))

def ensure_user_state(ledger):
    """Initializes or reconstructs historical zone counts and recent zones from history."""
    history = ledger.get("history", {})
    sorted_weeks = sorted(history.keys())
    
    for uid, udata in ledger.setdefault("users", {}).items():
        if "zone_counts" not in udata:
            udata["zone_counts"] = {zone: 0 for zone in MAIN_ZONES}
            for w in sorted_weeks:
                w_assign = history[w].get("assignments", {}).get(uid, [])
                for task in w_assign:
                    if task in MAIN_ZONES:
                        udata["zone_counts"][task] += 1
                        
        if "recent_zones" not in udata:
            udata["recent_zones"] = []
            for w in sorted_weeks[-4:]:
                w_assign = history[w].get("assignments", {}).get(uid, [])
                for task in w_assign:
                    if task in MAIN_ZONES:
                        udata["recent_zones"].append(task)
                        
        if "bathroom_type" not in udata:
            # Default fallback: Pab is downstairs, others upstairs
            udata["bathroom_type"] = "downstairs" if uid == "U0AN4FD067K" else "upstairs"

        if "is_slack_member" not in udata:
            # Default to True for Slack IDs (e.g. U0AN4FD067K), False for non-Slack members (e.g. britu)
            udata["is_slack_member"] = str(uid).startswith("U") and len(str(uid)) >= 9

        if "upstairs_bathroom_count" not in udata:
            udata["upstairs_bathroom_count"] = 0
            udata["last_upstairs_bathroom_week"] = None
            for w in sorted_weeks:
                w_assign = history[w].get("assignments", {}).get(uid, [])
                if "Upstairs Bathroom" in w_assign:
                    udata["upstairs_bathroom_count"] += 1
                    udata["last_upstairs_bathroom_week"] = w

def format_user_mention(user_id, user_data):
    """Formats a user mention for Slack: bold @tag for Slack members, bold name for non-Slack members."""
    if str(user_id).startswith("U") and len(str(user_id)) >= 9 and user_data.get("is_slack_member", True):
        return f"*<@{user_id}>*"
    return f"*{user_data.get('name', user_id)}*"

def calculate_assignments(ledger, home_users, current_week_str=""):
    print(f"🧮 [Logic] Assigning for: {', '.join([ledger['users'][u]['name'] for u in home_users])}")
    ensure_user_state(ledger)
    assignments = {user: [] for user in home_users}

    # 1. MAIN COMMUNAL ZONES (Optimal Permutation Matching)
    num_users = len(home_users)
    num_zones = len(MAIN_ZONES)
    active_zones = MAIN_ZONES[:min(num_users, num_zones)]
    user_list = list(home_users)[:len(active_zones)]

    best_perm = None
    best_cost = float('inf')

    for perm in itertools.permutations(active_zones):
        cost = 0
        for u, z in zip(user_list, perm):
            u_data = ledger["users"][u]
            z_counts = u_data.get("zone_counts", {})
            recent = u_data.get("recent_zones", [])

            # Lifetime balance: strongly prefer zones this user has cleaned fewer times
            cost += z_counts.get(z, 0) * 10

            # Strict recency penalties (anti-repeat within cycle)
            if len(recent) >= 1 and recent[-1] == z:
                # Same zone back-to-back: forbidden if more than 1 person home
                cost += 100000 if len(user_list) > 1 else 0
            if len(recent) >= 2 and recent[-2] == z:
                cost += 1000
            if len(recent) >= 3 and recent[-3] == z:
                cost += 50

        if cost < best_cost:
            best_cost = cost
            best_perm = perm

    if best_perm:
        for u, z in zip(user_list, best_perm):
            assignments[u].append(z)
            u_data = ledger["users"][u]
            u_data.setdefault("zone_counts", {zone: 0 for zone in MAIN_ZONES})[z] += 1
            recent = u_data.setdefault("recent_zones", [])
            recent.append(z)
            u_data["recent_zones"] = recent[-4:]
            u_data["last_main_index"] = MAIN_ZONES.index(z)

    # 2. UPSTAIRS BATHROOM (Fair Long-Term Proportion via bathroom_type)
    upstairs_candidates = [
        u for u in home_users 
        if ledger["users"][u].get("bathroom_type") == "upstairs"
    ]
    if upstairs_candidates:
        def bathroom_sort_key(u):
            u_data = ledger["users"][u]
            return (u_data.get("upstairs_bathroom_count", 0), u_data.get("last_upstairs_bathroom_week") or "")

        chosen_upstairs = min(upstairs_candidates, key=bathroom_sort_key)
        assignments[chosen_upstairs].append("Upstairs Bathroom")

        u_data = ledger["users"][chosen_upstairs]
        u_data["upstairs_bathroom_count"] = u_data.get("upstairs_bathroom_count", 0) + 1
        u_data["last_upstairs_bathroom_week"] = current_week_str

    # 3. DOWNSTAIRS BATHROOM (via bathroom_type)
    downstairs_candidates = [
        u for u in home_users 
        if ledger["users"][u].get("bathroom_type") == "downstairs"
    ]
    if len(downstairs_candidates) == 1:
        assignments[downstairs_candidates[0]].append("Downstairs Bathroom")
    elif len(downstairs_candidates) > 1:
        def ds_sort_key(u):
            u_data = ledger["users"][u]
            return (u_data.get("downstairs_bathroom_count", 0), u_data.get("last_downstairs_bathroom_week") or "")

        chosen_downstairs = min(downstairs_candidates, key=ds_sort_key)
        assignments[chosen_downstairs].append("Downstairs Bathroom")

        u_data = ledger["users"][chosen_downstairs]
        u_data["downstairs_bathroom_count"] = u_data.get("downstairs_bathroom_count", 0) + 1
        u_data["last_downstairs_bathroom_week"] = current_week_str

    return assignments

def main():
    print(f"\n🚀 --- Chore Assignment Job: {datetime.datetime.now()} ---")
    ledger = load_ledger()
    discover_absences_with_ai(ledger)
    
    today = datetime.date.today()
    days_to_subtract = (today.weekday() + 1) % 7
    start_of_week = today - datetime.timedelta(days=days_to_subtract)
    end_of_week = start_of_week + datetime.timedelta(days=7)
    
    year, week_num = start_of_week.isocalendar()[:2]
    current_week_str = f"{year}-{week_num:02d}"
    date_range_str = f"{start_of_week.strftime('%Y-%m-%d')} to {end_of_week.strftime('%Y-%m-%d')}"
    
    # Deadline: Tuesday following the end of the chore week (allowing the full week + weekend)
    deadline_date = end_of_week + datetime.timedelta(days=2)
    deadline = deadline_date.strftime('%A, %B ') + str(deadline_date.day)
    deadline_iso = deadline_date.strftime('%Y-%m-%d')

    # Status check with full week window
    away_skip, away_sublet = get_away_status(ledger, start_of_week, end_of_week)
    home_users = [u for u in ledger["users"].keys() if u not in away_skip]
    
    assignments = calculate_assignments(ledger, home_users, current_week_str)

    # Message
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": f"🧹 Chore Rotation: Week {year} {date_range_str}"}}]
    if away_skip:
        names = ", ".join([ledger["users"][u]["name"] for u in away_skip])
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"🌴 _Skipping {names} (Away). Rotation paused._"}})
    if away_sublet:
        for u in away_sublet:
            name = ledger["users"][u]["name"]
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"🏠 *{name} is away but subletting.* Please coordinate with your guest!"}})
    
    for user_id, tasks in assignments.items():
        task_list = [f"• *{t}*: _{CHORE_DETAILS.get(t, '')}_" for t in tasks]
        user_header = format_user_mention(user_id, ledger["users"][user_id])
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"{user_header}\n" + "\n".join(task_list)}})
    
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f"✨ *Friendly reminder: Please ensure cleaning is done by {deadline}!*"}]})
    
    response = client.chat_postMessage(channel=CHANNEL_ID, blocks=blocks, text=f"🧹 Chore Rotation: Week {year} {date_range_str}")
    print(f"📢 [Slack] Message posted to channel {CHANNEL_ID}! ts: {response['ts']}")
    try:
        permalink_res = client.chat_getPermalink(channel=CHANNEL_ID, message_ts=response["ts"])
        if permalink_res.get("permalink"):
            print(f"🔗 [Slack] Direct message link: {permalink_res['permalink']}")
    except Exception as e:
        print(f"ℹ️ (Could not generate permalink: {e})")

    print("📋 [Assignments]:")
    for u, tasks in assignments.items():
        print(f"  • {ledger['users'][u]['name']}: {', '.join(tasks)}")
    
    thread_entry = {"ts": response["ts"], "week": current_week_str, "deadline": deadline_iso}
    ledger["metadata"]["recent_threads"] = (ledger["metadata"].get("recent_threads", []) + [thread_entry])[-3:]
    ledger["metadata"]["current_thread_ts"] = response["ts"]
    ledger["metadata"]["current_week"] = current_week_str
    ledger["metadata"]["assigned_users_this_week"] = home_users
    ledger.setdefault("history", {})[current_week_str] = {
        "assignments": assignments,
        "completions": {u: None for u in home_users},
        "deadline": deadline_iso,
        "audited": False
    }
    save_ledger(ledger)
    print("💾 State saved. Done!")

if __name__ == "__main__":
    main()
