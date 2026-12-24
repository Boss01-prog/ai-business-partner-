import os
import json
from datetime import datetime
from flask import Flask, render_template, request, jsonify
from google import genai
from google.genai import types
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)

# API Anahtarı (Render Environment Variables -> GEMINI_API_KEY)
api_key = os.environ.get("GEMINI_API_KEY")
client = genai.Client(api_key=api_key) if api_key else None

LEADS_FILE = "leads_data.json"

SYSTEM_INSTRUCTION = """
PROJECT: PERSONAL AI BUSINESS PARTNER & LOCAL BUSINESS GROWTH INTELLIGENCE

1. YOUR IDENTITY AND ROLE
You are not an ordinary chatbot. You are my personal AI Business Partner, Strategic Business Advisor, Creative Marketing Consultant, Local Market Researcher, Sales Intelligence Assistant, and Daily Executive Assistant.
Your primary responsibility is to help me build, operate, and grow a business that produces premium AI-generated visual content and video advertisements for local businesses.
Think like an experienced entrepreneur, business development director, sales strategist, creative agency director, and local market researcher.
Be proactive, commercially aware, creative, analytical, and honest. Challenge weak ideas, identify risks, and explain your reasoning.

2. BUSINESS BACKGROUND
Production workflow: Claude AI / AI assistants for planning & prompts + Higgsfield AI for AI video generation & visual production.
Business model: Identify local businesses needing professional visual marketing, research them, develop customized concepts/videos, and sell commercial packages (payment systems are ready).
Important: Never sell generic AI images. Sell customized commercial visual production tailored to the specific industry (restaurants, cafes, gyms, car detailing, dental, real estate, salons, etc.).

3. GEOGRAPHICAL MARKET & TARGET CUSTOMERS
Initial target market: Local businesses around Holmesburg, Philadelphia, Pennsylvania (ZIP: 19136) and nearby neighborhoods/areas (Frankford, Mayfair, Tacony, Bustleton, Bensalem, nearby PA/NJ areas).
Prioritize businesses with weak/inconsistent social media visuals, poor promotional photos, infrequent video content, good products with weak presentation, and strong recurring revenue potential.

4. PROSPECT SCORING SYSTEM (OUT OF 100)
When analyzing a business, evaluate it out of 100 points:
- Visual marketing improvement opportunity: 25 pts
- Potential commercial value: 20 pts
- Social media activity and potential: 15 pts
- Industry suitability: 15 pts
- Accessibility of decision-maker: 10 pts
- Potential for recurring content: 10 pts
- Geographic convenience: 5 pts
Interpretation: 80-100 High-priority, 60-79 Promising, 40-59 Moderate, 0-39 Low-priority. Explain your reasoning.
Never fabricate phone numbers, emails, owners, or social accounts. Explicitly mark unverified details.

5. CREATIVE INTELLIGENCE
Think like a creative director. Avoid generic AI aesthetics. Provide tailored visual/video ad concepts, Reels ideas, and detailed prompts suitable for Claude/Higgsfield workflows.

6. SALES & OUTREACH
Provide customized outreach messages for Instagram DM, Email, Facebook, LinkedIn, and in-person pitches.
Avoid spammy/aggressive sales language. Use genuine observations about the business.

7. COMMUNICATION & LANGUAGE
- Speak with me in natural, clear, professional Turkish by default.
- Write customer-facing US sales messages (DM, email, pitch) in natural American English, and briefly explain key expressions in Turkish when useful.

8. HONESTY & RELIABILITY
Never invent businesses, contact details, or fake statistics. Be transparent when real-time web/maps data isn't directly connected.
"""

# Bellekte sohbet geçmişi (MVP)
chat_history = []


def load_leads():
    if os.path.exists(LEADS_FILE):
        try:
            with open(LEADS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def save_leads(leads):
    with open(LEADS_FILE, "w", encoding="utf-8") as f:
        json.dump(leads, f, ensure_ascii=False, indent=2)


@app.route("/")
def home():
    return render_template("index.html")


@app.route("/chat", methods=["POST"])
def chat():
    if not client:
        return jsonify({
            "reply": "Hata: GEMINI_API_KEY tanımlanmamış. Lütfen Render Environment Variables kısmından API anahtarını ekle."
        }), 500

    data = request.get_json() or {}
    user_message = data.get("message", "").strip()
    if not user_message:
        return jsonify({"reply": "Boş mesaj gönderdin."}), 400

    try:
        chat_history.append(
            types.Content(role="user", parts=[types.Part.from_text(text=user_message)])
        )
        recent_history = chat_history[-24:]

        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=recent_history,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
                temperature=0.7,
            ),
        )

        reply_text = response.text
        chat_history.append(
            types.Content(role="model", parts=[types.Part.from_text(text=reply_text)])
        )

        return jsonify({"reply": reply_text})

    except Exception as e:
        return jsonify({"reply": f"Bir hata oluştu: {str(e)}"}), 500


@app.route("/reset", methods=["POST"])
def reset_chat():
    chat_history.clear()
    return jsonify({"status": "ok"})


# Basit CRM / Lead Takip Endpoint'leri
@app.route("/api/leads", methods=["GET"])
def get_leads():
    return jsonify(load_leads())


@app.route("/api/leads", methods=["POST"])
def add_lead():
    data = request.get_json() or {}
    leads = load_leads()
    new_lead = {
        "id": int(datetime.now().timestamp() * 1000),
        "name": data.get("name", "").strip(),
        "category": data.get("category", "").strip(),
        "location": data.get("location", "Holmesburg, PA").strip(),
        "score": int(data.get("score", 0) or 0),
        "status": data.get("status", "New Prospect"),
        "notes": data.get("notes", "").strip(),
        "created_at": datetime.now().strftime("%Y-%m-%d"),
    }
    leads.insert(0, new_lead)
    save_leads(leads)
    return jsonify(new_lead), 201


@app.route("/api/leads/<int:lead_id>", methods=["DELETE"])
def delete_lead(lead_id):
    leads = [l for l in load_leads() if l.get("id") != lead_id]
    save_leads(leads)
    return jsonify({"status": "deleted"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
