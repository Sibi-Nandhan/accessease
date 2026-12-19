"""
AccessEase - voice-only healthcare appointment assistant (prototype).

One endpoint drives the whole conversation:  POST /api/turn
  audio -> Sarvam STT -> Gemini slot extraction -> state machine -> Sarvam TTS

Everything is a SIMULATION: no real hospital booking is ever made.
"""
import os
import re
import json
import time
import uuid
import sqlite3
import datetime as dt
from pathlib import Path
from urllib.parse import urlparse

import requests
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
from dotenv import load_dotenv
from google import genai
from google.genai import types

# =========================================================
# CONFIG
# =========================================================

BASE_DIR = Path(__file__).resolve().parent
DATABASE = BASE_DIR / "accessease.db"

load_dotenv(BASE_DIR / ".env")
load_dotenv(BASE_DIR.parent / ".env")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
SARVAM_API_KEY = os.getenv("SARVAM_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
SARVAM_TAMIL_SPEAKER = os.getenv("SARVAM_TAMIL_SPEAKER", "gokul_ta_narration")
SARVAM_ENGLISH_SPEAKER = os.getenv("SARVAM_ENGLISH_SPEAKER", "simran_en_customer")

if not GEMINI_API_KEY:
    raise RuntimeError("GEMINI_API_KEY is missing from your .env file.")
if not SARVAM_API_KEY:
    raise RuntimeError("SARVAM_API_KEY is missing from your .env file.")

app = Flask(__name__, static_folder=None)
CORS(app)

gemini_client = genai.Client(api_key=GEMINI_API_KEY,
                             http_options=types.HttpOptions(timeout=30000))  # 30 s
SARVAM_HEADERS = {"api-subscription-key": SARVAM_API_KEY}

DEFAULT_PACE = 0.9
SLOW_PACE = 0.75


# =========================================================
# DATABASE
# =========================================================

def get_db():
    db = sqlite3.connect(DATABASE, timeout=15)
    db.row_factory = sqlite3.Row
    return db


def add_column_if_missing(db, table, column, definition):
    existing = {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def initialize_database():
    db = get_db()
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, age INTEGER,
        language TEXT DEFAULT 'en', location TEXT);
    CREATE TABLE IF NOT EXISTS hospitals (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
        location TEXT, hospital_type TEXT, specialty TEXT, fee INTEGER);
    CREATE TABLE IF NOT EXISTS appointments (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
        hospital_id INTEGER, appointment_date TEXT, appointment_time TEXT,
        status TEXT DEFAULT 'confirmed');
    """)
    for col, ddl in [("address", "TEXT"), ("phone", "TEXT"), ("website", "TEXT"),
                     ("source_url", "TEXT"), ("source_name", "TEXT"),
                     ("source_type", "TEXT DEFAULT 'demo_seed'"),
                     ("last_verified", "TEXT")]:
        add_column_if_missing(db, "hospitals", col, ddl)
    for col, ddl in [("patient_name", "TEXT"), ("patient_phone", "TEXT"),
                     ("symptom", "TEXT"), ("simulation", "INTEGER DEFAULT 1")]:
        add_column_if_missing(db, "appointments", col, ddl)

    if db.execute("SELECT COUNT(*) FROM hospitals").fetchone()[0] == 0:
        db.executemany("""
            INSERT INTO hospitals (name, location, hospital_type, specialty, fee, source_type)
            VALUES (?, ?, ?, ?, ?, 'demo_seed')""", [
            ("Government Medical College Hospital", "Coimbatore", "Government", "General Medicine", 0),
            ("City Care Hospital", "Coimbatore", "Private", "General Medicine", 500),
            ("Hope Multispeciality Hospital", "Coimbatore", "Private", "Cardiology", 800),
            ("Government Hospital", "Pollachi", "Government", "General Medicine", 0),
        ])
    db.commit()
    db.close()


def get_hospital(hospital_id):
    db = get_db()
    row = db.execute("SELECT * FROM hospitals WHERE id = ?", (hospital_id,)).fetchone()
    db.close()
    return dict(row) if row else None


def database_hospitals(hospital_type=None, location=None):
    db = get_db()
    q, p = "SELECT * FROM hospitals WHERE 1=1", []
    if hospital_type in ("Government", "Private"):
        q += " AND hospital_type = ?"
        p.append(hospital_type)
    if location:
        q += " AND LOWER(COALESCE(location, '')) LIKE LOWER(?)"
        p.append(f"%{location}%")
    rows = db.execute(q + " ORDER BY name", p).fetchall()
    db.close()
    return [dict(r) for r in rows]


def normalize_type(value):
    v = str(value or "").lower()
    if v.startswith("gov"):
        return "Government"
    if v.startswith("priv"):
        return "Private"
    return None


def save_discovered_hospital(h):
    name = str(h.get("name", "")).strip()
    location = str(h.get("location", "")).strip()
    source_url = str(h.get("source_url", "")).strip()
    parsed = urlparse(source_url)
    if not name or not location or parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None

    db = get_db()
    existing = db.execute("""
        SELECT id FROM hospitals WHERE LOWER(name) = LOWER(?)
        AND LOWER(COALESCE(location, '')) = LOWER(?) LIMIT 1""",
        (name, location)).fetchone()
    vals = (normalize_type(h.get("hospital_type")), h.get("specialty"), None,
            h.get("address"), h.get("phone"), h.get("website"), source_url, parsed.netloc)
    if existing:
        db.execute("""
            UPDATE hospitals SET hospital_type = COALESCE(?, hospital_type),
              specialty = COALESCE(?, specialty), fee = COALESCE(?, fee),
              address = COALESCE(?, address), phone = COALESCE(?, phone),
              website = COALESCE(?, website), source_url = ?, source_name = ?,
              source_type = 'web_search', last_verified = CURRENT_TIMESTAMP
            WHERE id = ?""", (*vals, existing["id"]))
        hid = existing["id"]
    else:
        cur = db.execute("""
            INSERT INTO hospitals (name, location, hospital_type, specialty, fee,
              address, phone, website, source_url, source_name, source_type, last_verified)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'web_search', CURRENT_TIMESTAMP)""",
            (name, location, *vals))
        hid = cur.lastrowid
    db.commit()
    db.close()
    return hid


# =========================================================
# HOSPITAL SEARCH (Gemini + Google Search, DB fallback)
# =========================================================

def extract_json_array(text):
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    a, b = text.find("["), text.rfind("]")
    if a == -1 or b < a:
        raise ValueError("No JSON list found.")
    return json.loads(text[a:b + 1])


def search_hospitals_online(location, specialty, htype):
    prompt = f"""Find real hospitals in {location}, Tamil Nadu, India.
Specialty needed: {specialty or 'general medicine'}. Type preference: {htype or 'any'}.
Use official hospital websites or reputable directories. Return up to 5 results.
Return ONLY a JSON array. Each item: name, location, hospital_type ("Government" or "Private"),
specialty, address, phone, website, source_url (a real page you used).
Never invent details; use null when a detail is not found. No fees, no appointment slots."""
    resp = gemini_client.models.generate_content(
        model=GEMINI_MODEL, contents=prompt,
        config=types.GenerateContentConfig(
            tools=[types.Tool(google_search=types.GoogleSearch())],
            temperature=0.2, max_output_tokens=4000))
    ids = []
    for h in extract_json_array(resp.text):
        if isinstance(h, dict):
            hid = save_discovered_hospital(h)
            if hid:
                ids.append(hid)
    return ids


def find_hospitals(slots):
    loc, htype = slots["location"], slots.get("hospital_type")
    type_filter = htype if htype in ("Government", "Private") else None
    cached = database_hospitals(type_filter, loc)
    if len(cached) >= 3:
        return cached[:3]
    rows = []
    try:
        ids = search_hospitals_online(loc, slots.get("specialty", ""), type_filter or "")
        rows = [r for r in map(get_hospital, ids) if r]
        if type_filter:
            rows = [r for r in rows if r["hospital_type"] in (type_filter, None)]
    except Exception as e:
        print("Online hospital search failed:", repr(e))
    seen = {r["id"] for r in rows}
    if len(rows) < 3:
        rows += [r for r in database_hospitals(type_filter, loc) if r["id"] not in seen]
    return rows[:3]


# =========================================================
# SARVAM SPEECH
# =========================================================

def transcribe(file_storage, language):
    """Returns (transcript, detected_language_code)."""
    try:
        r = requests.post(
            "https://api.sarvam.ai/speech-to-text", headers=SARVAM_HEADERS,
            files={"file": (file_storage.filename or "recording.webm",
                            file_storage.stream,
                            file_storage.mimetype or "audio/webm")},
            data={"model": "saaras:v4", "language_code": language, "mode": "codemix"},
            timeout=60)
        if not r.ok:
            print("Sarvam STT error:", r.status_code, r.text[:200])
            return "", None
        j = r.json()
        return (j.get("transcript") or "").strip(), j.get("language_code")
    except requests.RequestException as e:
        print("Sarvam STT connection error:", repr(e))
        return "", None


def synthesize(text, language, pace):
    t0 = time.time()
    try:
        r = requests.post(
            "https://api.sarvam.ai/text-to-speech",
            headers={**SARVAM_HEADERS, "Content-Type": "application/json"},
            json={"text": text[:2400], "target_language_code": language,
                  "model": "bulbul:v4-flash",
                  "speaker": SARVAM_TAMIL_SPEAKER if language == "ta-IN" else SARVAM_ENGLISH_SPEAKER,
                  "pace": pace, "output_audio_codec": "wav"},
            timeout=60)
        if not r.ok:
            print("Sarvam TTS error:", r.status_code, r.text[:200])
            return None
        audios = r.json().get("audios", [])
        print(f"[tts] {time.time() - t0:.1f}s")
        return audios[0] if audios else None
    except requests.RequestException as e:
        print("Sarvam TTS connection error:", repr(e))
        return None


# =========================================================
# UNDERSTANDING: keywords + Gemini slot extraction
# =========================================================

YES = {"yes", "yeah", "yep", "ok", "okay", "sure", "correct", "right", "ஆம்", "ஆமா",
       "ஆமாம்", "ஆமாங்க", "சரி", "சரிங்க", "ஓகே", "வேணும்", "வேண்டும்"}
NO = {"no", "nope", "இல்ல", "இல்லை", "இல்லீங்க", "வேண்டாம்", "வேணாம்", "தப்பு", "next", "அடுத்தது"}

EMERGENCY_WORDS = [
    "chest pain", "can't breathe", "cannot breathe", "difficulty breathing", "breathless",
    "unconscious", "fainted", "stroke", "heavy bleeding", "bleeding a lot", "heart attack",
    "seizure", "poison", "snake bite", "nenju vali", "moochu thinaral",
    "நெஞ்சு வலி", "நெஞ்சுவலி", "மூச்சு விட", "மூச்சுத் திணறல்", "மூச்சு திணறல்",
    "மயங்கி", "மயக்கம் போட்டு", "பக்கவாதம்", "ரத்தம் கொட்ட", "இரத்தம் கொட்ட",
    "வலிப்பு", "விஷம்", "பாம்பு கடி", "மாரடைப்பு",
]
SELF_HARM_WORDS = ["suicide", "kill myself", "end my life", "தற்கொலை", "சாக வேண்டும்", "உயிரை மாய்"]

SPECIALTY_TA = {
    "General Medicine": "பொது மருத்துவர்", "Cardiology": "இதய மருத்துவர்",
    "Neurology": "நரம்பியல் மருத்துவர்", "Dermatology": "தோல் மருத்துவர்",
    "Orthopedics": "எலும்பு மருத்துவர்", "Pediatrics": "குழந்தை மருத்துவர்",
    "Gynecology": "மகப்பேறு மருத்துவர்", "Ophthalmology": "கண் மருத்துவர்",
    "Dental": "பல் மருத்துவர்", "ENT": "காது மூக்கு தொண்டை மருத்துவர்",
}


def tokens(text):
    return re.findall(r"[\w\u0B80-\u0BFF']+", (text or "").lower())


def quick_yes_no(text):
    t = tokens(text)
    if not t or len(t) > 5:
        return None
    y, n = any(w in YES for w in t), any(w in NO for w in t)
    if y and not n:
        return "yes"
    if n and not y:
        return "no"
    return None


def detect_command(text):
    t = (text or "").lower()
    if len(tokens(t)) > 6:
        return None
    if any(k in t for k in ("மெதுவா", "slow", "ஸ்லோ", "மெல்ல")):
        return "slower"
    if any(k in t for k in ("மீண்டும்", "மறுபடி", "திரும்ப", "repeat", "say again", "once more")):
        return "repeat"
    return None


def is_emergency(text):
    t = (text or "").lower()
    return any(w in t for w in EMERGENCY_WORDS)


def is_self_harm(text):
    t = (text or "").lower()
    return any(w in t for w in SELF_HARM_WORDS)


STAGE_QUESTION = {
    "symptom": "What health problem does the person have? Fill symptom, severity (if stated), specialty.",
    "severity": "How severe is the problem: mild, moderate or severe? Fill severity.",
    "hospital_type": "Government or private hospital? Fill hospital_type (use Any if they do not care).",
    "location": "Which town/city/area are they in? Fill location.",
    "hospital_choice": "Does the person want the hospital just described? Fill answer (yes/no).",
    "name": "The person's name. Fill name.",
    "name_confirm": "Is the name correct? Fill answer (yes/no).",
    "phone": "Their 10-digit mobile number. Fill phone (digits only).",
    "date": "Which day they want the appointment. Fill date.",
    "time": "What time. Fill time. Morning=10:00, afternoon=14:00, evening=16:00.",
    "confirm": "Are all the booking details correct? Fill answer (yes/no).",
}



def rule_extract(stage, text):
    """Cheap keyword rules so most turns need no Gemini call at all."""
    t = (text or "").lower()
    n = len(tokens(t))
    if stage == "severity":
        for sev, words in (("mild", ("mild", "little", "light", "லேசா", "லேசான", "கொஞ்ச", "சிறிய")),
                           ("moderate", ("moderate", "medium", "நடுத்தர", "மிதமான", "ஓரளவு")),
                           ("severe", ("severe", "very", "worst", "unbearable", "அதிக", "ரொம்ப", "கடுமை", "தாங்க", "மோசம்"))):
            if any(w in t for w in words):
                return {"severity": sev}
    elif stage == "hospital_type":
        gov = any(w in t for w in ("gov", "அரசு", "சர்க்கார்"))
        prv = any(w in t for w in ("private", "தனியார்"))
        if gov != prv:
            return {"hospital_type": "Government" if gov else "Private"}
        if any(w in t for w in ("any", "எது", "பரவாயில்ல", "whatever")):
            return {"hospital_type": "Any"}
    elif stage == "phone":
        digits = re.sub(r"\D", "", text or "")
        if len(digits) >= 10:
            return {"phone": digits}
    elif stage == "date":
        today = dt.date.today()
        for words, days in ((("நாளை மறுநாள்", "மறுநாள்", "day after"), 2),
                            (("tomorrow", "நாளை"), 1), (("today", "இன்று", "இன்னைக்கு"), 0)):
            if any(w in t for w in words):
                return {"date": (today + dt.timedelta(days=days)).isoformat()}
    elif stage == "time" and not re.search(r"\d", t):
        for words, hhmm in ((("morning", "காலை"), "10:00"), (("afternoon", "மதியம்"), "14:00"),
                            (("evening", "மாலை"), "16:00")):
            if any(w in t for w in words):
                return {"time": hhmm}
    elif stage == "name" and 0 < n <= 2:
        return {"name": (text or "").strip(" .")}
    elif stage == "location" and 0 < n <= 2 and (text or "").isascii():
        return {"location": (text or "").strip(" .").title()}
    return None


def extract(stage, text):
    """One Gemini call that turns a messy spoken utterance into structured fields."""
    if stage in ("hospital_choice", "name_confirm", "confirm"):
        q = quick_yes_no(text)
        if q:
            return {"answer": q}

    fast = rule_extract(stage, text)
    if fast:
        return fast

    today = dt.date.today()
    prompt = f"""You read speech-recognition text from an elderly user in Tamil Nadu
(Tamil, English or Tanglish; the text may contain recognition errors).
Question just asked: {STAGE_QUESTION.get(stage, '')}
Today is {today.isoformat()} ({today.strftime('%A')}).
Utterance: "{text}"

Return ONLY JSON with these keys (null when not stated):
symptom (short English phrase), severity ("mild"|"moderate"|"severe"),
specialty (one of General Medicine, Cardiology, Neurology, Dermatology, Orthopedics,
Pediatrics, Gynecology, Ophthalmology, Dental, ENT; default General Medicine, headache/fever/body pain = General Medicine),
hospital_type ("Government"|"Private"|"Any"), location (place name in English letters),
answer ("yes"|"no"), name (the person's name only, no filler words, keep the script spoken),
phone (digits only), date (YYYY-MM-DD, resolve words like tomorrow/நாளை/day after),
time (HH:MM 24-hour), emergency (true if chest pain, breathing trouble, stroke signs,
heavy bleeding, unconsciousness, poisoning, seizure)."""
    try:
        resp = None
        for think_off in (True, False):
            try:
                cfg = dict(temperature=0, max_output_tokens=1500, response_mime_type="application/json")
                if think_off:
                    cfg["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
                resp = gemini_client.models.generate_content(
                    model=GEMINI_MODEL, contents=prompt, config=types.GenerateContentConfig(**cfg))
                break
            except Exception as e:
                if not think_off:
                    raise
                print("thinking_budget=0 not accepted, retrying plain:", repr(e)[:120])
        data = json.loads(re.sub(r"^```(?:json)?|```$", "", (resp.text or "").strip()).strip())
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print("Gemini extract error:", repr(e))
        return {}


# =========================================================
# CONVERSATION STATE MACHINE
# =========================================================

SESSIONS = {}
TA_MONTHS = ["ஜனவரி", "பிப்ரவரி", "மார்ச்", "ஏப்ரல்", "மே", "ஜூன்", "ஜூலை", "ஆகஸ்ட்",
             "செப்டம்பர்", "அக்டோபர்", "நவம்பர்", "டிசம்பர்"]


def new_session():
    return {"id": uuid.uuid4().hex, "stage": "language", "lang": "ta-IN", "slots": {},
            "hospital_ids": [], "hindex": 0, "last_reply": "", "pace": DEFAULT_PACE,
            "silences": 0, "misheard": 0, "lang_tries": 0, "created": time.time()}


def get_session(sid):
    for k in [k for k, v in SESSIONS.items() if time.time() - v["created"] > 7200]:
        SESSIONS.pop(k, None)
    return SESSIONS.get(sid)


def L(s, ta, en):
    return ta if s["lang"] == "ta-IN" else en


def say_digits(number):
    d = re.sub(r"\D", "", number)
    return ", ".join(" ".join(d[i:i + 5]) for i in range(0, len(d), 5))


def say_date(s, iso):
    d = dt.date.fromisoformat(iso)
    if s["lang"] == "ta-IN":
        return f"{d.day} {TA_MONTHS[d.month - 1]} {d.year}"
    return d.strftime("%A, %d %B %Y")


def say_time(s, hhmm):
    h, m = map(int, hhmm.split(":"))
    mm = f":{m:02d}" if m else ""
    if s["lang"] == "ta-IN":
        part = "காலை" if h < 12 else "மதியம்" if h < 16 else "மாலை"
        return f"{part} {h if h <= 12 else h - 12}{mm} மணி"
    return f"{h if h <= 12 else h - 12}{mm} {'AM' if h < 12 else 'PM'}"


def short(text, n=110):
    text = (text or "").strip()
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0]


# ---------- questions ----------

def ask(s, key):
    s["stage"] = key
    sl = s["slots"]
    if key == "symptom":
        return L(s, "உங்களுக்கு என்ன பிரச்சனை? சொல்லுங்க.",
                 "What is the problem? Please tell me how you feel.")
    if key == "severity":
        return L(s, "எவ்வளவு கடுமையா இருக்கு? லேசா, நடுத்தரமா, இல்லை ரொம்ப அதிகமா?",
                 "How bad is it? Mild, medium, or very severe?")
    if key == "hospital_type":
        spec = sl.get("specialty") or "General Medicine"
        return L(s, f"{SPECIALTY_TA.get(spec, 'பொது மருத்துவர்')[:-2]}ரிடம் காட்டுவது நல்லது. "
                    "அரசு மருத்துவமனை வேணுமா, தனியார் மருத்துவமனை வேணுமா?",
                 f"It is best to see a {spec} doctor. "
                 "Do you want a government hospital or a private hospital?")
    if key == "location":
        return L(s, "நீங்க எந்த ஊரில் இருக்கீங்க?", "Which town or city are you in?")
    if key == "name":
        return L(s, "உங்க பேரச் சொல்லுங்க.", "Please say your name.")
    if key == "phone":
        return L(s, "உங்க மொபைல் நம்பரைச் சொல்லுங்க. ஐந்து ஐந்து இலக்கமா சொல்லுங்க.",
                 "Please say your mobile number, five digits at a time.")
    if key == "date":
        return L(s, "எந்த நாள் வர விரும்பறீங்க? இன்று, நாளை, இல்லை வேற நாள் சொல்லுங்க.",
                 "Which day would you like to come? Today, tomorrow, or another day?")
    if key == "time":
        return L(s, "எந்த நேரம் வசதி? காலை, மதியம், இல்லை மாலை? காலை ஒன்பது முதல் மாலை ஐந்து மணி வரை.",
                 "What time suits you? Morning, afternoon or evening? Between 9 in the morning and 5 in the evening.")
    raise KeyError(key)


def next_missing(s, prefix=""):
    sl = s["slots"]
    for key in ("symptom", "severity", "hospital_type", "location"):
        if not sl.get(key):
            return prefix + ask(s, key)
    return prefix + do_search(s)


def do_search(s):
    hospitals = find_hospitals(s["slots"])
    if not hospitals:
        loc = s["slots"]["location"]
        s["slots"]["location"] = None
        return L(s, f"மன்னிக்கவும், {loc}-ல் மருத்துவமனை கிடைக்கவில்லை. வேற ஊர் அல்லது பகுதி சொல்லுங்க.",
                 f"Sorry, I could not find a hospital in {loc}. Please tell me another town or area.") \
            + _stage(s, "location")
    s["hospital_ids"] = [h["id"] for h in hospitals]
    s["hindex"] = 0
    s["stage"] = "hospital_choice"
    online = any(h.get("source_type") == "web_search" for h in hospitals)
    n = len(hospitals)
    ta_note = "இவை இணையத்தில் கிடைத்த தகவல்கள், மாறியிருக்கலாம். " if online else "இவை மாதிரி தகவல்கள். "
    en_note = "This information is from the internet and may be out of date. " if online else "This is sample data. "
    intro = L(s, f"{n} மருத்துவமனை கிடைத்தது. {ta_note}முதலாவது: ",
              f"I found {n} hospitals. {en_note}The first one: ")
    return intro + describe_hospital(s)


def _stage(s, key):
    s["stage"] = key
    return ""


def describe_hospital(s):
    h = get_hospital(s["hospital_ids"][s["hindex"]])
    t = h.get("hospital_type")
    place = short(h.get("address") or h.get("location"))
    return L(s,
             f"{h['name']}. " + (f"இது ஒரு {'அரசு' if t == 'Government' else 'தனியார்'} மருத்துவமனை. " if t else "")
             + f"இடம்: {place}. இந்த மருத்துவமனை வேணுமா? வேண்டாம்னா அடுத்ததைச் சொல்றேன்.",
             f"{h['name']}. " + (f"It is a {t.lower()} hospital. " if t else "")
             + f"Location: {place}. Do you want this hospital? If not, I will tell you the next one.")


def confirm_text(s):
    sl = s["slots"]
    h = get_hospital(sl["hospital_id"])
    return L(s,
             f"ஒரு முறை சரிபார்க்கலாம். பெயர் {sl['name']}. மொபைல் {say_digits(sl['phone'])}. "
             f"மருத்துவமனை {h['name']}. தேதி {say_date(s, sl['date'])}. நேரம் {say_time(s, sl['time'])}. "
             "இது ஒரு மாதிரி பதிவு மட்டுமே. எல்லாம் சரியா? ஆம் அல்லது இல்லை என்று சொல்லுங்க.",
             f"Let us check. Name: {sl['name']}. Mobile: {say_digits(sl['phone'])}. "
             f"Hospital: {h['name']}. Date: {say_date(s, sl['date'])}. Time: {say_time(s, sl['time'])}. "
             "This is a demo booking only. Is everything correct? Please say yes or no.")


def clarify(s):
    return L(s, "மன்னிக்கவும், புரியவில்லை. ", "Sorry, I did not understand. ") + s["last_reply"]


# ---------- stage handlers: (session, text, extracted) -> reply ----------

def h_language(s, text, stt_lang):
    t = (text or "").lower()
    if any(k in t for k in ("english", "இங்கிலீஷ்", "ஆங்கிலம்")):
        s["lang"] = "en-IN"
    elif any(k in t for k in ("tamil", "தமிழ்", "தமிழில்")) or re.search(r"[\u0B80-\u0BFF]", t):
        s["lang"] = "ta-IN"
    elif (stt_lang or "").startswith("en"):
        s["lang"] = "en-IN"
    elif s["lang_tries"] < 1:
        s["lang_tries"] += 1
        return GREETING
    else:
        s["lang"] = "ta-IN"
    return L(s, "சரி, தமிழிலேயே பேசலாம். ", "Okay, English it is. ") + ask(s, "symptom")


def h_collect(s, text, ex):
    sl, stage = s["slots"], s["stage"]
    before = sl.get("severity")
    for k in ("symptom", "severity", "specialty", "hospital_type", "location"):
        v = ex.get(k)
        if v and (k not in sl or not sl[k] or k == stage):
            sl[k] = v
    if stage in ("symptom", "location") and not sl.get(stage):
        sl[stage] = (text or "").strip()[:80]            # fallback if Gemini failed
    if stage == "symptom" and not sl.get("specialty"):
        sl["specialty"] = "General Medicine"
    if sl.get("severity") not in (None, "mild", "moderate", "severe"):
        sl["severity"] = None
    prefix = ""
    if sl.get("severity") == "severe" and before != "severe":
        prefix = L(s, "ரொம்ப அதிகம்னா தாமதிக்காதீங்க. நிலைமை மோசமானால் உடனே 108-க்கு அழையுங்க. ",
                   "If it is very severe, please do not wait. If it gets worse, call 108 at once. ")
    if not sl.get(stage) and stage in STAGE_QUESTION:
        return clarify(s)
    return next_missing(s, prefix)


def h_hospital_choice(s, text, ex):
    ans = ex.get("answer")
    if ans == "yes":
        s["slots"]["hospital_id"] = s["hospital_ids"][s["hindex"]]
        return L(s, "நல்லது. ", "Good. ") + ask(s, "name")
    if ans == "no":
        s["hindex"] += 1
        if s["hindex"] >= len(s["hospital_ids"]):
            s["slots"]["location"] = None
            s["stage"] = "location"
            return L(s, "இவ்வளவுதான் கிடைத்தது. வேற ஊர் அல்லது பகுதி சொல்லுங்க.",
                     "That is all I found. Please tell me another town or area.")
        return L(s, "அடுத்தது: ", "Next one: ") + describe_hospital(s)
    return clarify(s)


def h_name(s, text, ex):
    name = (ex.get("name") or text or "").strip()[:60]
    if len(name) < 2:
        return clarify(s)
    s["slots"]["name_tmp"] = name
    s["stage"] = "name_confirm"
    return L(s, f"உங்க பெயர் {name}. சரியா?", f"Your name is {name}. Is that right?")


def h_name_confirm(s, text, ex):
    if ex.get("answer") == "yes":
        s["slots"]["name"] = s["slots"]["name_tmp"]
        return ask(s, "phone")
    if ex.get("answer") == "no":
        return L(s, "சரி, மெதுவா மறுபடி உங்க பேரச் சொல்லுங்க.", "Okay, please say your name again, slowly.") \
            + _stage(s, "name")
    return clarify(s)


def h_phone(s, text, ex):
    digits = re.sub(r"\D", "", str(ex.get("phone") or text or ""))
    if len(digits) >= 10:
        digits = digits[-10:]
    if len(digits) != 10:
        return L(s, "நம்பர் சரியாகக் கேட்கவில்லை. பத்து இலக்கம் வேணும். மறுபடி சொல்லுங்க.",
                 "I did not catch the number. I need ten digits. Please say it again.")
    s["slots"]["phone"] = digits
    return ask(s, "date")


def h_date(s, text, ex):
    try:
        d = dt.date.fromisoformat(str(ex.get("date")))
    except ValueError:
        return clarify(s)
    if d < dt.date.today():
        return L(s, "அந்த நாள் முடிந்துவிட்டது. வேற நாள் சொல்லுங்க.", "That day has passed. Please tell me another day.")
    s["slots"]["date"] = d.isoformat()
    return ask(s, "time")


def h_time(s, text, ex):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(ex.get("time") or ""))
    if not m:
        return clarify(s)
    mins = int(m[1]) * 60 + int(m[2])
    if not 9 * 60 <= mins <= 16 * 60 + 30:
        return L(s, "காலை ஒன்பது முதல் மாலை ஐந்து மணிக்குள் ஒரு நேரம் சொல்லுங்க.",
                 "Please choose a time between 9 in the morning and 5 in the evening.")
    s["slots"]["time"] = f"{int(m[1]):02d}:{m[2]}"
    s["stage"] = "confirm"
    return confirm_text(s)


def h_confirm(s, text, ex):
    if ex.get("answer") == "no":
        for k in ("name", "name_tmp", "phone", "date", "time"):
            s["slots"].pop(k, None)
        return L(s, "சரி, முதலிலிருந்து கேட்கிறேன். ", "Okay, let us go through it again. ") + ask(s, "name")
    if ex.get("answer") != "yes":
        return clarify(s)
    sl = s["slots"]
    db = get_db()
    cur = db.execute("""
        INSERT INTO appointments (user_id, hospital_id, appointment_date, appointment_time,
                                  patient_name, patient_phone, symptom, simulation)
        VALUES (1, ?, ?, ?, ?, ?, ?, 1)""",
        (sl["hospital_id"], sl["date"], sl["time"], sl["name"], sl["phone"], sl.get("symptom")))
    db.commit()
    db.close()
    s["appointment"] = {"reference": f"AE-{cur.lastrowid}", "name": sl["name"],
                        "hospital": get_hospital(sl["hospital_id"])["name"],
                        "date": sl["date"], "time": sl["time"], "simulation": True}
    s["stage"] = "done"
    hp = get_hospital(sl["hospital_id"]).get("phone")
    return L(s,
             f"உங்க மாதிரி சந்திப்பு பதிவாகிவிட்டது. குறிப்பு எண் AE {cur.lastrowid}. "
             "இது உண்மையான மருத்துவமனை பதிவு இல்லை. "
             + (f"உறுதி செய்ய மருத்துவமனைக்குப் போன் பண்ணுங்க: {say_digits(hp)}. " if hp else "")
             + "நன்றி. உடம்பைப் பார்த்துக்கோங்க.",
             f"Your demo appointment is saved. Reference AE {cur.lastrowid}. "
             "This is not a real hospital booking. "
             + (f"Please call the hospital to confirm: {say_digits(hp)}. " if hp else "")
             + "Thank you. Take care.")


HANDLERS = {
    "symptom": h_collect, "severity": h_collect, "hospital_type": h_collect, "location": h_collect,
    "hospital_choice": h_hospital_choice, "name": h_name, "name_confirm": h_name_confirm,
    "phone": h_phone, "date": h_date, "time": h_time, "confirm": h_confirm,
}

GREETING = ("வணக்கம்! Welcome to AccessEase. தமிழில் பேசலாமா? Or English?")


def emergency_reply(s):
    s["stage"] = "emergency"
    return L(s, "இது அவசரமாக இருக்கலாம். உடனே 108-க்கு அழையுங்க, அல்லது அருகிலுள்ள அவசர சிகிச்சைப் பிரிவுக்குப் போங்க. யாரிடமாவது உதவி கேளுங்க.",
             "This may be an emergency. Call 108 right now, or go to the nearest emergency department. Please ask someone near you for help.")


def self_harm_reply(s):
    s["stage"] = "emergency"
    return L(s, "நீங்க தனியா இல்லை. உடனே 14416 என்ற எண்ணில் அழையுங்க, அல்லது 108-க்கு அழையுங்க. உங்க அருகில் உள்ளவரிடம் சொல்லுங்க.",
             "You are not alone. Please call 14416 now, or 108 if you are in danger. Tell someone near you.")


# =========================================================
# API
# =========================================================

def respond(s, reply, done=False, **extra):
    s["last_reply"] = reply
    payload = {
        "session_id": s["id"], "reply": reply,
        "audio": synthesize(reply, s["lang"], s["pace"]), "content_type": "audio/wav",
        "lang": s["lang"], "stage": s["stage"], "done": done or s["stage"] in ("done", "emergency"),
        "silence_ms": 2500 if s["pace"] >= 0.85 else 3500, "status": "success",
    }
    if s["stage"] == "hospital_choice" and s["hospital_ids"]:
        h = get_hospital(s["hospital_ids"][s["hindex"]])
        payload["hospital"] = {k: h.get(k) for k in
                               ("name", "hospital_type", "address", "location", "phone", "website", "source_url")}
    if s["stage"] == "done":
        payload["appointment"] = s.get("appointment")
    payload.update(extra)
    return jsonify(payload)


@app.route("/api/turn", methods=["POST"])
def turn():
    try:
        s = get_session(request.form.get("session_id", ""))
        if request.form.get("start") == "1" or s is None or s["stage"] in ("done", "emergency"):
            s = new_session()
            SESSIONS[s["id"]] = s
            return respond(s, GREETING)

        if request.form.get("silence") == "1":
            s["silences"] += 1
            if s["silences"] >= 3:
                return respond(s, L(s, "சரி, தேவைப்படும்போது திரையைத் தட்டுங்க.",
                                    "Okay. Tap the screen whenever you need me."), done=True)
            return respond(s, L(s, "நான் இங்கேதான் இருக்கேன். மெதுவா சொல்லுங்க. ", "I am still here. Take your time. ")
                           + s["last_reply"])

        t0 = time.time()
        text, stt_lang = (request.form.get("text") or "").strip(), None
        audio = request.files.get("audio")
        if not text and audio:
            text, stt_lang = transcribe(audio, "unknown" if s["stage"] == "language" else s["lang"])
        print(f"[turn] stage={s['stage']} heard={text!r} ({time.time() - t0:.1f}s)")
        if not text:
            s["misheard"] += 1
            return respond(s, L(s, "மன்னிக்கவும், சரியாகக் கேட்கவில்லை. மறுபடி சொல்லுங்க.",
                                "Sorry, I could not hear that. Please say it again."))
        s["silences"] = s["misheard"] = 0

        if is_self_harm(text):
            return respond(s, self_harm_reply(s), transcript=text)
        if is_emergency(text):
            return respond(s, emergency_reply(s), transcript=text)

        cmd = detect_command(text) if s["stage"] != "language" else None
        if cmd == "slower":
            s["pace"] = SLOW_PACE
            return respond(s, L(s, "சரி, மெதுவாகப் பேசுகிறேன். ", "Okay, I will speak slower. ") + s["last_reply"],
                           transcript=text)
        if cmd == "repeat":
            return respond(s, s["last_reply"], transcript=text)

        if s["stage"] == "language":
            reply = h_language(s, text, stt_lang)
        else:
            ex = extract(s["stage"], text)
            print(f"[turn] extracted={ex} ({time.time() - t0:.1f}s)")
            if ex.get("emergency"):
                return respond(s, emergency_reply(s), transcript=text)
            reply = HANDLERS[s["stage"]](s, text, ex)
        return respond(s, reply, transcript=text)

    except Exception as e:
        print("Turn error:", repr(e))
        return jsonify({"error": "Something went wrong. Please try again."}), 500


# =========================================================
# STATIC FRONTEND + HEALTH
# =========================================================

@app.route("/")
def home():
    return send_from_directory(BASE_DIR, "index.html")


@app.route("/script.js")
def script_js():
    return send_from_directory(BASE_DIR, "script.js")


@app.route("/style.css")
def style_css():
    return send_from_directory(BASE_DIR, "style.css")


@app.route("/api/health")
def health():
    return jsonify({"status": "healthy", "gemini_model": GEMINI_MODEL})


initialize_database()

if __name__ == "__main__":
    debug = os.getenv("FLASK_DEBUG") == "1"
    print("\nAccessEase running at http://127.0.0.1:5000  (open this in Chrome)\n")
    app.run(host="127.0.0.1", port=5000, debug=debug)