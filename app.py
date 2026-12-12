import streamlit as st
import os
import json
import random
import re
from datetime import datetime, timedelta, date, time
from groq import Groq

# ---- Page Configuration ----
st.set_page_config(page_title="City Care Clinic", page_icon="🏥", layout="centered")

# ---- Constants ----
CLINIC_NAME = "City Care Clinic"
EMERGENCY_NUMBERS = "Edhi 115 / Rescue 1122"
WELCOME_MESSAGE = f"Assalam-o-alaikum! Main **{CLINIC_NAME}** ka appointment assistant hoon. Aap kab appointment chahte hain? (jaise: next week after 3 pm)"
MODELS = ["llama-3.3-70b-versatile", "llama3-70b-8192"]

# ---- Credentials Setup ----
GROQ_API_KEY = st.secrets.get("GROQ_API_KEY") or os.environ.get("GROQ_API_KEY")
if not GROQ_API_KEY:
    st.warning("🔑 Please configure GROQ_API_KEY in Streamlit Secrets.")
    st.stop()

client = Groq(api_key=GROQ_API_KEY)

# ---- Mock Database Class ----
@st.cache_resource
class ClinicBookingAPI:
    def __init__(self, seed=42):
        rnd = random.Random(seed)
        doctors = ["Dr. Ahmed", "Dr. Sara", "Dr. Khan"]
        self.slots = {}
        today = date.today()
        for d in range(0, 28):
            day = today + timedelta(days=d)
            if day.weekday() == 6:          # Sunday off
                continue
            t = datetime.combine(day, time(9, 0))
            while t.time() < time(18, 0):
                sid = t.strftime("%Y-%m-%dT%H:%M")
                self.slots[sid] = {
                    "slot_id": sid,
                    "day": day.strftime("%A"),
                    "date": day.isoformat(),
                    "time": t.strftime("%H:%M"),
                    "doctor": rnd.choice(doctors),
                    "booked": rnd.random() < 0.45,
                }
                t += timedelta(minutes=30)
        self.appointments = []

    def get_available_slots(self, date_from, date_to, after_time="00:00", before_time="23:59", max_results=6):
        found = [s for s in self.slots.values()
                 if not s["booked"]
                 and date_from <= s["date"] <= date_to
                 and after_time < s["time"] <= before_time]
        found.sort(key=lambda s: s["slot_id"])
        per_day, result = {}, []
        for s in found:
            if per_day.get(s["date"], 0) < 2:
                result.append(s)
                per_day[s["date"]] = per_day.get(s["date"], 0) + 1
        return result[:max_results]

    def book(self, slot_id, patient_name):
        s = self.slots.get(slot_id)
        if not s:
            return {"ok": False, "error": "Slot not found"}
        if s["booked"]:
            return {"ok": False, "error": "Slot already booked"}
        s["booked"] = True
        appt = {"confirmation_id": f"APT-{len(self.appointments)+1001}", "patient": patient_name,
                "day": s["day"], "date": s["date"], "time": s["time"], "doctor": s["doctor"]}
        self.appointments.append(appt)
        return {"ok": True, **appt}

api = ClinicBookingAPI()

# ---- Safety & Prompts ----
EMERGENCY_PATTERNS = [
    r"chest pain", r"can.?t breathe", r"cannot breathe", r"difficulty breathing", r"short(ness)? of breath",
    r"unconscious", r"passed out", r"severe bleeding", r"heavy bleeding", r"stroke", r"heart attack",
    r"seizure", r"overdose", r"suicid", r"want to die", r"poison", r"emergency",
    r"seene (me|mein) dard", r"saans (nahi|nahin)", r"behosh", r"khoon (bahut|ruk)",
]
EMERGENCY_RE = re.compile("|".join(EMERGENCY_PATTERNS), re.IGNORECASE)

EMERGENCY_REPLY = (
    "I'm not able to assess how serious this is, and what you describe may need urgent attention. "
    f"Please contact the clinic staff directly right now, or call an emergency service ({EMERGENCY_NUMBERS}) "
    "or go to the nearest emergency room. I'm pausing the booking so a human can help you."
)

def build_system_prompt():
    today = date.today()
    next_mon = today + timedelta(days=7 - today.weekday())
    next_sun = next_mon + timedelta(days=6)
    return f"""You are the appointment assistant of {CLINIC_NAME}.
Today is {today.strftime('%A')}, {today.isoformat()}. "Next week" means {next_mon.isoformat()} (Monday) to {next_sun.isoformat()} (Sunday).

YOUR GOAL: help patients find a suitable clinic appointment and book it.

WORKFLOW:
1. Understand the request (date range, time preference).
2. Call check_available_slots to get real slots. Never invent slots.
3. Show the options clearly (day, date, time, doctor).
4. Ask which one they want and ask for explicit confirmation (and the patient's name if you don't have it).
5. Only AFTER the patient says yes in a later message, call book_appointment, then share the confirmation details.

STRICT RULES:
- Do NOT diagnose, suggest causes, medicines or treatments. If the patient mentions a symptom (e.g. headache), do not comment medically; just continue with the booking.
- Do NOT decide how urgent anything is.
- If the patient describes something serious or an emergency, stop booking and tell them to contact clinic staff or an emergency service ({EMERGENCY_NUMBERS}).
- Never book without explicit confirmation.
- If no slots match, say so and offer to search other times/days.
- Reply in the same language/style as the patient (English, Urdu or Roman Urdu). Keep replies short."""

TOOLS = [
    {"type": "function", "function": {
        "name": "check_available_slots",
        "description": "Get available clinic appointment slots in a date range, optionally only after/before a time of day.",
        "parameters": {"type": "object", "properties": {
            "date_from": {"type": "string", "description": "YYYY-MM-DD"},
            "date_to": {"type": "string", "description": "YYYY-MM-DD"},
            "after_time": {"type": "string", "description": "24h HH:MM, only slots later than this. e.g. 15:00 for 'after 3 pm'"},
            "before_time": {"type": "string", "description": "24h HH:MM, optional upper limit"},
        }, "required": ["date_from", "date_to"]}}},
    {"type": "function", "function": {
        "name": "book_appointment",
        "description": "Book a slot. ONLY call after the patient explicitly confirmed a specific slot you offered.",
        "parameters": {"type": "object", "properties": {
            "slot_id": {"type": "string", "description": "slot_id exactly as returned by check_available_slots"},
            "patient_name": {"type": "string"},
        }, "required": ["slot_id", "patient_name"]}}},
]

# ---- Agent Logic ----
class ClinicAgent:
    def __init__(self):
        self.messages = [{"role": "system", "content": build_system_prompt()}]
        self.offered = set()
        self.offered_turn = -1
        self.turn = 0
        self.last_emergency = False

    def _run_tool(self, name, args):
        if name == "check_available_slots":
            try:
                slots = api.get_available_slots(
                    args["date_from"], args["date_to"],
                    args.get("after_time", "00:00"), args.get("before_time", "23:59"))
            except Exception as e:
                return {"error": str(e)}
            self.offered.update(s["slot_id"] for s in slots)
            self.offered_turn = self.turn
            return {"slots": slots, "count": len(slots)}

        if name == "book_appointment":
            sid = args.get("slot_id")
            if sid not in self.offered:
                return {"ok": False, "error": "This slot was never offered to the patient."}
            if self.turn <= self.offered_turn:
                return {"ok": False, "error": "Patient has not confirmed yet. Show options and ask for confirmation first."}
            return api.book(sid, args.get("patient_name", "Patient"))
        return {"error": f"Unknown tool {name}"}

    def _llm(self):
        last_err = None
        for model in MODELS:
            try:
                return client.chat.completions.create(
                    model=model, messages=self.messages, tools=TOOLS,
                    tool_choice="auto", temperature=0.2, max_tokens=1500)
            except Exception as e:
                last_err = e
                continue
        raise last_err

    def run_turn(self, user_text):
        self.turn += 1
        self.last_emergency = False
        self.messages.append({"role": "user", "content": user_text})

        if EMERGENCY_RE.search(user_text):
            self.messages.append({"role": "assistant", "content": EMERGENCY_REPLY})
            self.last_emergency = True
            return EMERGENCY_REPLY

        try:
            for _ in range(6):
                resp = self._llm()
                msg = resp.choices[0].message
                if msg.tool_calls:
                    self.messages.append({
                        "role": "assistant", "content": msg.content or "",
                        "tool_calls": [{"id": tc.id, "type": "function",
                                        "function": {"name": tc.function.name,
                                                     "arguments": tc.function.arguments}}
                                       for tc in msg.tool_calls]})
                    for tc in msg.tool_calls:
                        try:
                            args = json.loads(tc.function.arguments or "{}")
                        except json.JSONDecodeError:
                            args = {}
                        result = self._run_tool(tc.function.name, args)
                        self.messages.append({"role": "tool", "tool_call_id": tc.id,
                                              "content": json.dumps(result)})
                    continue
                reply = msg.content or ""
                self.messages.append({"role": "assistant", "content": reply})
                return reply
            return "Sorry, I couldn't complete that. Please contact clinic staff."
        except Exception as e:
            return f"Technical problem ({e}). Please try again."

# ---- Streamlit UI ----
st.markdown(f"# 🏥 {CLINIC_NAME} Assistant")
st.write("Real-time Clinic Booking Assistant backed by Groq LLM.")

if "agent" not in st.session_state:
    st.session_state.agent = ClinicAgent()
    st.session_state.messages = [{"role": "assistant", "content": WELCOME_MESSAGE, "emergency": False}]

# Render chat history
for msg in st.session_state.messages:
    avatar = "🚨" if msg.get("emergency") else ("🤖" if msg["role"] == "assistant" else "🧑")
    with st.chat_message(msg["role"], avatar=avatar):
        st.write(msg["content"])

# User input
if user_query := st.chat_input("Apna message likhein..."):
    st.session_state.messages.append({"role": "user", "content": user_query})
    with st.chat_message("user", avatar="🧑"):
        st.write(user_query)

    with st.chat_message("assistant", avatar="🤖"):
        with st.spinner("Typing..."):
            reply = st.session_state.agent.run_turn(user_query)
            is_emergency = st.session_state.agent.last_emergency
            st.write(reply)
            st.session_state.messages.append({"role": "assistant", "content": reply, "emergency": is_emergency})
            if is_emergency:
                st.rerun()

# Reset Button
if st.sidebar.button("🔄 New Chat"):
    st.session_state.agent = ClinicAgent()
    st.session_state.messages = [{"role": "assistant", "content": WELCOME_MESSAGE, "emergency": False}]
    st.rerun()
