# -*- coding: utf-8 -*-
"""AI Business Partner — Agency Growth OS & Prospect Intelligence Engine 1.0"""
import contextlib
import csv
import hmac
import io
import json
import math
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request, stream_with_context

load_dotenv()

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False

# ==============================================================================
# VARSAYILAN KONFİGÜRASYON (Holmesburg, PA 19136 — 30 Mil)
# ==============================================================================
DEFAULT_CENTER = {
    "name": "Holmesburg, Philadelphia, PA 19136",
    "lat": 40.0365,
    "lng": -75.0268,
    "radius_miles": 30.0,
    "target_count": 100,
}

INDUSTRY_TAXONOMY = {
    "automotive": [
        "auto detailing", "car wash", "ceramic coating", "window tinting", "auto body shop",
    ],
    "food": [
        "restaurant", "cafe", "bakery", "coffee shop", "catering company",
    ],
    "beauty": [
        "beauty salon", "hair salon", "barbershop", "nail salon", "med spa", "skincare clinic",
    ],
    "fitness": [
        "gym", "fitness studio", "yoga studio", "pilates studio", "martial arts studio",
    ],
    "healthcare": [
        "dental clinic", "optometry", "veterinary clinic",
    ],
    "home_services": [
        "real estate agency", "interior designer", "roofing company", "landscaping", "contractor",
    ],
    "retail": [
        "jewelry store", "furniture store", "boutique fashion store",
    ],
    "professional": [
        "law firm", "accounting firm", "photography studio", "event venue",
    ],
}

HIGH_FIT_SECTORS = {
    "automotive": 28, "beauty": 28, "food": 26, "fitness": 24,
    "healthcare": 25, "home_services": 24, "retail": 22, "professional": 20,
}

_active_cancel_flags = {}


def env(name, default=""):
    return (os.getenv(name) or default).strip()


def data_dir():
    d = env("PARTNER_DATA_DIR") or os.path.join(tempfile.gettempdir(), "ai_partner_v3")
    os.makedirs(d, exist_ok=True)
    return d


def access_token():
    return env("PARTNER_API_TOKEN") or env("MALT_AI_TOKEN")


def check_auth():
    tok = access_token()
    if not tok:
        return None
    provided = (request.headers.get("X-API-Token") or "").strip()
    if not hmac.compare_digest(provided.encode("utf-8"), tok.encode("utf-8")):
        return jsonify({"error": "Geçersiz veya eksik X-API-Token."}), 401
    return None


def haversine_miles(lat1, lon1, lat2, lon2):
    """İki koordinat arasındaki gerçek mil mesafesi (Haversine)."""
    r = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def normalize_domain(url):
    if not url:
        return ""
    u = url.strip().lower()
    if "://" not in u:
        u = "https://" + u
    return (urlparse(u).hostname or "").removeprefix("www.")


# ==============================================================================
# VERİTABANI (İlişkisel SQLite — UTF-8)
# ==============================================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS conv(
    id TEXT PRIMARY KEY,
    title TEXT,
    created_at REAL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS msg(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conv_id TEXT,
    role TEXT,
    content TEXT,
    meta TEXT,
    ts REAL
);
CREATE TABLE IF NOT EXISTS mem(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT DEFAULT 'strategy',
    text TEXT,
    status TEXT DEFAULT 'confirmed',
    ts REAL
);
CREATE TABLE IF NOT EXISTS research_sessions(
    id TEXT PRIMARY KEY,
    center_name TEXT,
    center_lat REAL,
    center_lng REAL,
    radius_miles REAL,
    target_count INTEGER,
    industries_json TEXT,
    status TEXT DEFAULT 'pending',
    current_stage TEXT,
    current_query TEXT,
    queries_completed INTEGER DEFAULT 0,
    queries_total INTEGER DEFAULT 0,
    discovered_count INTEGER DEFAULT 0,
    unique_count INTEGER DEFAULT 0,
    duplicate_count INTEGER DEFAULT 0,
    out_of_radius_count INTEGER DEFAULT 0,
    high_priority_count INTEGER DEFAULT 0,
    failed_requests INTEGER DEFAULT 0,
    api_requests INTEGER DEFAULT 0,
    created_at REAL,
    finished_at REAL
);
CREATE TABLE IF NOT EXISTS leads(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    place_id TEXT,
    cid TEXT,
    name TEXT,
    category TEXT,
    industry_group TEXT,
    address TEXT,
    location TEXT,
    lat REAL,
    lng REAL,
    distance_miles REAL,
    phone TEXT,
    email TEXT,
    website TEXT,
    domain TEXT,
    maps_url TEXT,
    instagram TEXT,
    rating REAL DEFAULT 0,
    reviews INTEGER DEFAULT 0,
    business_fit_score INTEGER DEFAULT 0,
    creative_opp_score INTEGER DEFAULT 0,
    score INTEGER DEFAULT 0,
    score_explanation TEXT,
    priority TEXT DEFAULT 'MEDIUM PRIORITY',
    status TEXT DEFAULT 'New Prospect',
    research_status TEXT DEFAULT 'Discovered',
    deal_value INTEGER DEFAULT 0,
    notes TEXT,
    source TEXT DEFAULT 'serpapi_maps',
    session_id TEXT,
    created_at REAL,
    updated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_leads_place_id ON leads(place_id);
CREATE INDEX IF NOT EXISTS idx_leads_score ON leads(score DESC);
CREATE INDEX IF NOT EXISTS idx_leads_session ON leads(session_id);

CREATE TABLE IF NOT EXISTS approvals(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action_type TEXT,
    recipient_name TEXT,
    recipient_contact TEXT,
    content TEXT,
    status TEXT DEFAULT 'pending',
    created_at REAL,
    decided_at REAL
);
CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT
);
"""
_db_lock = threading.Lock()
_db_inited = set()


@contextlib.contextmanager
def get_db():
    path = os.path.join(data_dir(), "agency_os.sqlite")
    with _db_lock:
        first = path not in _db_inited
        _db_inited.add(path)
    con = sqlite3.connect(path, timeout=25)
    con.execute('PRAGMA encoding = "UTF-8"')
    try:
        if first:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(SCHEMA)
            defaults = {
                "location": DEFAULT_CENTER["name"],
                "center_lat": str(DEFAULT_CENTER["lat"]),
                "center_lng": str(DEFAULT_CENTER["lng"]),
                "radius_miles": str(int(DEFAULT_CENTER["radius_miles"])),
                "target_count": str(DEFAULT_CENTER["target_count"]),
                "weight_fit": "55",
                "weight_creative": "45",
                "gemini_model": env("GEMINI_MODEL", "gemini-3.5-flash-lite"),
            }
            for k, v in defaults.items():
                con.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?,?)", (k, v))
        yield con
        con.commit()
    finally:
        con.close()


def db_query(sql, args=(), one=False):
    with get_db() as con:
        rows = con.execute(sql, args).fetchall()
        return (rows[0] if rows else None) if one else rows


def db_exec(sql, args=()):
    with get_db() as con:
        return con.execute(sql, args).lastrowid


def get_setting(key, default=""):
    row = db_query("SELECT value FROM settings WHERE key=?", (key,), one=True)
    return row[0] if row else default


def set_setting(key, value):
    db_exec("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)", (key, str(value)))


# ==============================================================================
# İKİLİ SKORLAMA MOTORU (Business Fit + Creative Opportunity)
# ==============================================================================
def calculate_scores(item, industry_group):
    """
    Mevcut ve doğrulanmış verilerden iki ayrı skor üretir.
    Eksik veri otomatik negatif ceza değildir; açıklama üretir.
    """
    reviews = int(item.get("reviews") or 0)
    has_website = bool((item.get("website") or "").strip())
    has_phone = bool((item.get("phone") or "").strip())
    dist = item.get("distance_miles")

    # A. Business Fit Score (0-100)
    fit = HIGH_FIT_SECTORS.get(industry_group, 20)
    fit_reasons = [f"Sektör uyumu ({industry_group})"]
    if reviews >= 50:
        fit += 28
        fit_reasons.append(f"Güçlü ticari aktivite ({reviews} yorum)")
    elif reviews >= 15:
        fit += 20
        fit_reasons.append(f"Orta ticari aktivite ({reviews} yorum)")
    elif reviews >= 1:
        fit += 10
        fit_reasons.append(f"Düşük/yeni yorum hacmi ({reviews})")
    else:
        fit += 8
        fit_reasons.append("Yorum sayısı bilinmiyor")

    if has_website:
        fit += 18
        fit_reasons.append("Web sitesi mevcut")
    if has_phone:
        fit += 12
        fit_reasons.append("Telefon doğrulanmış")
    if dist is not None:
        if dist <= 10:
            fit += 14
        elif dist <= 20:
            fit += 10
        else:
            fit += 6
    fit = min(100, fit)

    # B. Creative Opportunity Score (0-100)
    creative = 35
    cr_reasons = []
    if industry_group in ("automotive", "beauty", "food", "fitness", "home_services"):
        creative += 25
        cr_reasons.append("Görsel/video reklam potansiyeli çok yüksek sektör")
    else:
        creative += 15
        cr_reasons.append("Kurumsal görsel içerik fırsatı")

    if not has_website:
        creative += 22
        cr_reasons.append("Web sitesi eksik (yüksek dijital geliştirme fırsatı)")
    else:
        creative += 12
        cr_reasons.append("Mevcut web varlığını ticari video ile güçlendirme fırsatı")

    if reviews >= 20:
        creative += 15
        cr_reasons.append("Memnun müşteri kitlesi reklam yatırımına dönüşebilir")

    creative = min(100, creative)

    w_fit = int(get_setting("weight_fit", "55"))
    w_cr = int(get_setting("weight_creative", "45"))
    total_w = max(1, w_fit + w_cr)
    priority_score = round((fit * w_fit + creative * w_cr) / total_w)

    if priority_score >= 80:
        priority = "HIGH PRIORITY"
    elif priority_score >= 60:
        priority = "MEDIUM PRIORITY"
    elif priority_score >= 40:
        priority = "LOW PRIORITY"
    else:
        priority = "UNQUALIFIED"

    explanation = "Fit: " + ", ".join(fit_reasons) + " | Creative: " + ", ".join(cr_reasons)
    return fit, creative, priority_score, priority, explanation


# ==============================================================================
# DUPLİKASYON KONTROLLÜ CRM UPSERT
# ==============================================================================
def upsert_lead(args):
    name = str(args.get("name") or "").strip()
    if not name:
        return {"durum": "hata", "mesaj": "İşletme adı gerekli."}

    place_id = str(args.get("place_id") or "").strip()
    cid = str(args.get("cid") or "").strip()
    website = str(args.get("website") or "").strip()
    domain = normalize_domain(website)
    phone = str(args.get("phone") or "").strip()
    address = str(args.get("address") or "").strip()

    existing = None
    if place_id:
        existing = db_query("SELECT id FROM leads WHERE place_id=?", (place_id,), one=True)
    if not existing and cid:
        existing = db_query("SELECT id FROM leads WHERE cid=?", (cid,), one=True)
    if not existing and domain and phone:
        existing = db_query("SELECT id FROM leads WHERE domain=? AND phone=?", (domain, phone), one=True)
    if not existing and phone and address:
        existing = db_query("SELECT id FROM leads WHERE phone=? AND LOWER(address)=LOWER(?)", (phone, address), one=True)
    if not existing:
        existing = db_query("SELECT id FROM leads WHERE LOWER(name)=LOWER(?) AND LOWER(address)=LOWER(?)", (name, address), one=True)

    now = time.time()
    if existing:
        lid = existing[0]
        db_exec(
            """UPDATE leads SET
                phone=COALESCE(NULLIF(?,''), phone),
                website=COALESCE(NULLIF(?,''), website),
                domain=COALESCE(NULLIF(?,''), domain),
                rating=CASE WHEN ?>0 THEN ? ELSE rating END,
                reviews=CASE WHEN ?>0 THEN ? ELSE reviews END,
                distance_miles=CASE WHEN ? IS NOT NULL THEN ? ELSE distance_miles END,
                updated_at=?
               WHERE id=?""",
            (
                phone, website, domain,
                float(args.get("rating") or 0), float(args.get("rating") or 0),
                int(args.get("reviews") or 0), int(args.get("reviews") or 0),
                args.get("distance_miles"), args.get("distance_miles"),
                now, lid,
            ),
        )
        return {"durum": "guncellendi", "id": lid, "name": name}

    ind_group = str(args.get("industry_group") or "other")
    fit, cr, pri_score, pri_label, expl = calculate_scores(args, ind_group)
    if args.get("score"):
        pri_score = int(args["score"])

    lid = db_exec(
        """INSERT INTO leads(
            place_id, cid, name, category, industry_group, address, location,
            lat, lng, distance_miles, phone, email, website, domain, maps_url,
            instagram, rating, reviews, business_fit_score, creative_opp_score,
            score, score_explanation, priority, status, research_status,
            deal_value, notes, source, session_id, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            place_id, cid, name,
            str(args.get("category") or "").strip(),
            ind_group,
            address,
            str(args.get("location") or get_setting("location", DEFAULT_CENTER["name"])).strip(),
            args.get("lat"), args.get("lng"), args.get("distance_miles"),
            phone,
            str(args.get("email") or "").strip(),
            website, domain,
            str(args.get("maps_url") or "").strip(),
            str(args.get("instagram") or "").strip(),
            float(args.get("rating") or 0),
            int(args.get("reviews") or 0),
            fit, cr, pri_score, expl, pri_label,
            str(args.get("status") or "New Prospect").strip(),
            str(args.get("research_status") or "Basic Enrichment Complete"),
            int(args.get("deal_value") or 0),
            str(args.get("notes") or "").strip(),
            str(args.get("source") or "serpapi_maps").strip(),
            str(args.get("session_id") or "").strip(),
            now, now,
        ),
    )
    return {"durum": "kaydedildi", "id": lid, "name": name, "score": pri_score, "priority": pri_label}


# ==============================================================================
# PROSPECT INTELLIGENCE ENGINE — ARKA PLAN ARAŞTIRMA ORKESTRATÖRÜ
# ==============================================================================
def run_research_job(session_id, center_lat, center_lng, radius_miles, target_count, industry_keys):
    api_key = env("SERPAPI_KEY")
    if not api_key:
        db_exec("UPDATE research_sessions SET status='failed', current_stage='SERPAPI_KEY eksik' WHERE id=?", (session_id,))
        return

    queries = []
    for ik in industry_keys:
        for term in INDUSTRY_TAXONOMY.get(ik, []):
            queries.append((ik, term))

    db_exec(
        "UPDATE research_sessions SET status='running', current_stage='Arama sorguları hazırlanıyor', queries_total=? WHERE id=?",
        (len(queries), session_id),
    )

    seen_keys = set()
    discovered = 0
    unique_saved = 0
    duplicates = 0
    out_of_radius = 0
    high_pri = 0
    failed = 0
    api_reqs = 0
    q_done = 0

    for ind_group, term in queries:
        if _active_cancel_flags.get(session_id):
            db_exec("UPDATE research_sessions SET status='cancelled', current_stage='Kullanıcı tarafından iptal edildi', finished_at=? WHERE id=?", (time.time(), session_id))
            return
        if unique_saved >= target_count:
            break

        db_exec(
            "UPDATE research_sessions SET current_stage=?, current_query=? WHERE id=?",
            (f"Google Maps taranıyor ({ind_group})", term, session_id),
        )

        try:
            r = requests.get(
                "https://serpapi.com/search.json",
                params={
                    "engine": "google_maps",
                    "type": "search",
                    "q": term,
                    "ll": f"@{center_lat},{center_lng},11z",
                    "hl": "en",
                    "gl": "us",
                    "api_key": api_key,
                },
                timeout=20,
            )
            api_reqs += 1
            r.raise_for_status()
            payload = json.loads(r.content.decode("utf-8", errors="replace"))
            items = payload.get("local_results") or []

            for item in items:
                if unique_saved >= target_count:
                    break
                discovered += 1
                pid = item.get("place_id") or ""
                gps = item.get("gps_coordinates") or {}
                lat = gps.get("latitude")
                lng = gps.get("longitude")

                dist = None
                if lat is not None and lng is not None:
                    dist = round(haversine_miles(center_lat, center_lng, float(lat), float(lng)), 2)
                    if dist > radius_miles:
                        out_of_radius += 1
                        continue

                dedup_key = pid or (item.get("title", "").lower() + "|" + item.get("address", "").lower())
                if dedup_key in seen_keys:
                    duplicates += 1
                    continue
                seen_keys.add(dedup_key)

                res = upsert_lead({
                    "place_id": pid,
                    "cid": str(item.get("data_id") or ""),
                    "name": item.get("title", ""),
                    "category": item.get("type", term),
                    "industry_group": ind_group,
                    "address": item.get("address", ""),
                    "lat": lat,
                    "lng": lng,
                    "distance_miles": dist,
                    "phone": item.get("phone", ""),
                    "website": item.get("website", ""),
                    "rating": float(item.get("rating") or 0),
                    "reviews": int(item.get("reviews") or 0),
                    "maps_url": f"https://www.google.com/maps/search/?api=1&query={requests.utils.quote(item.get('title','') + ' ' + item.get('address',''))}",
                    "session_id": session_id,
                    "source": "serpapi_maps",
                })
                if res.get("durum") == "kaydedildi":
                    unique_saved += 1
                    if res.get("priority") == "HIGH PRIORITY":
                        high_pri += 1
                elif res.get("durum") == "guncellendi":
                    duplicates += 1
        except Exception:
            failed += 1

        q_done += 1
        db_exec(
            """UPDATE research_sessions SET
                queries_completed=?, discovered_count=?, unique_count=?,
                duplicate_count=?, out_of_radius_count=?, high_priority_count=?,
                failed_requests=?, api_requests=?
               WHERE id=?""",
            (q_done, discovered, unique_saved, duplicates, out_of_radius, high_pri, failed, api_reqs, session_id),
        )

    final_stage = f"Tamamlandı ({unique_saved}/{target_count} benzersiz işletme)"
    db_exec(
        "UPDATE research_sessions SET status='completed', current_stage=?, finished_at=? WHERE id=?",
        (final_stage, time.time(), session_id),
    )


# ==============================================================================
# AI SAĞLAYICI & ARAÇLAR (UTF-8 Garantili)
# ==============================================================================
def get_provider_chain():
    chain = []
    gem_model = get_setting("gemini_model", "gemini-3.5-flash-lite").removeprefix("models/")
    if gem_model == "gemini-2.5-flash":
        gem_model = "gemini-3.5-flash-lite"
    if env("GEMINI_API_KEY"):
        chain.append({
            "provider": "gemini",
            "base": "https://generativelanguage.googleapis.com/v1beta/openai",
            "key": env("GEMINI_API_KEY"),
            "model": gem_model,
        })
    if env("OPENAI_API_KEY"):
        chain.append({
            "provider": "openai",
            "base": "https://api.openai.com/v1",
            "key": env("OPENAI_API_KEY"),
            "model": env("OPENAI_MODEL", "gpt-4o-mini"),
        })
    return chain


TOOLS_DEF = [
    {
        "name": "start_prospect_research",
        "description": "Holmesburg merkezli 30 mil yarıçapında çoklu sektör Google Maps araştırması başlatır.",
        "parameters": {
            "type": "object",
            "properties": {
                "target_count": {"type": "integer"},
                "radius_miles": {"type": "number"},
                "industries": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "lead_listele",
        "description": "CRM veritabanındaki en yüksek puanlı işletmeleri listeler.",
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer"},
                "only_no_website": {"type": "boolean"},
            },
        },
    },
    {
        "name": "create_approval_draft",
        "description": "Bir işletmeye gönderilecek mesaj/e-posta taslağını İnsan Onay Merkezi'ne (approvals) kaydeder.",
        "parameters": {
            "type": "object",
            "properties": {
                "action_type": {"type": "string"},
                "recipient_name": {"type": "string"},
                "recipient_contact": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["recipient_name", "content"],
        },
    },
]


def execute_tool(name, args):
    if name == "start_prospect_research":
        sid = uuid.uuid4().hex[:10]
        target = max(1, min(150, int(args.get("target_count") or 100)))
        radius = float(args.get("radius_miles") or 30.0)
        inds = args.get("industries") or list(INDUSTRY_TAXONOMY.keys())
        inds = [k for k in inds if k in INDUSTRY_TAXONOMY] or list(INDUSTRY_TAXONOMY.keys())
        lat = float(get_setting("center_lat", str(DEFAULT_CENTER["lat"])))
        lng = float(get_setting("center_lng", str(DEFAULT_CENTER["lng"])))
        cname = get_setting("location", DEFAULT_CENTER["name"])
        db_exec(
            """INSERT INTO research_sessions(id, center_name, center_lat, center_lng, radius_miles, target_count, industries_json, status, created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (sid, cname, lat, lng, radius, target, json.dumps(inds), "pending", time.time()),
        )
        threading.Thread(target=run_research_job, args=(sid, lat, lng, radius, target, inds), daemon=True).start()
        return {"durum": "baslatildi", "session_id": sid, "hedef": target, "yaricap_mil": radius, "sektorler": inds}

    if name == "lead_listele":
        limit = max(1, min(50, int(args.get("limit") or 15)))
        if args.get("only_no_website"):
            rows = db_query(
                "SELECT name, category, phone, distance_miles, business_fit_score, creative_opp_score, score, priority FROM leads WHERE website='' OR website IS NULL ORDER BY score DESC LIMIT ?",
                (limit,),
            )
        else:
            rows = db_query(
                "SELECT name, category, phone, distance_miles, business_fit_score, creative_opp_score, score, priority FROM leads ORDER BY score DESC LIMIT ?",
                (limit,),
            )
        return {
            "toplam": len(rows),
            "isletmeler": [
                {"name": r[0], "category": r[1], "phone": r[2], "distance_miles": r[3], "fit": r[4], "creative": r[5], "score": r[6], "priority": r[7]}
                for r in rows
            ],
        }

    if name == "create_approval_draft":
        aid = db_exec(
            "INSERT INTO approvals(action_type, recipient_name, recipient_contact, content, status, created_at) VALUES(?,?,?,?,?,?)",
            (str(args.get("action_type") or "outreach_draft"), str(args.get("recipient_name")), str(args.get("recipient_contact") or ""), str(args.get("content")), "pending", time.time()),
        )
        return {"durum": "onay_merkezine_eklendi", "approval_id": aid}
    return {"hata": "Bilinmeyen araç"}


def call_llm_with_retry(cfg, messages, system_prompt, tools=True):
    body = {
        "model": cfg["model"],
        "messages": [{"role": "system", "content": system_prompt}] + messages,
        "temperature": 0.4,
    }
    if tools:
        body["tools"] = [{"type": "function", "function": t} for t in TOOLS_DEF]
        body["tool_choice"] = "auto"
    payload_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
    last_err = None
    for attempt in range(3):
        try:
            r = requests.post(
                cfg["base"].rstrip("/") + "/chat/completions",
                headers={"Authorization": f"Bearer {cfg['key']}", "Content-Type": "application/json; charset=utf-8"},
                data=payload_bytes,
                timeout=55,
            )
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(1.2 * (attempt + 1))
                continue
            r.raise_for_status()
            return json.loads(r.content.decode("utf-8", errors="replace"))["choices"][0]["message"]
        except requests.RequestException as e:
            last_err = e
            if attempt < 2:
                time.sleep(1.2 * (attempt + 1))
    raise last_err


def build_system_prompt():
    return f"""Sen benim özel AI Reklam Ajansı İşletim Sistemimin merkez asistanısın.
Hedef pazar: {get_setting('location', DEFAULT_CENTER['name'])} (30 mil yarıçap).
Otonomi kuralı: Araştırma, skorlama, CRM kaydı ve taslak hazırlama otonomdur. Dış iletişim/e-posta/DM gönderimi KESİNLİKLE insan onayı gerektirir (`create_approval_draft`).
Doğal, net ve zeki Türkçe konuş; robotik açılışlar kullanma. Markdown ile düzenli yanıt ver.
Eksik işletme bilgilerini asla uydurma. Bugünün tarihi: {time.strftime('%d.%m.%Y %H:%M')}."""


# ==============================================================================
# ROTALAR
# ==============================================================================
@app.route("/")
def home():
    return Response(render_template("index.html"), mimetype="text/html; charset=utf-8")


@app.route("/api/health")
def api_health():
    chain = get_provider_chain()
    return jsonify({
        "ok": True,
        "provider": chain[0]["provider"] if chain else None,
        "model": chain[0]["model"] if chain else None,
        "serpapi_enabled": bool(env("SERPAPI_KEY")),
        "location": get_setting("location", DEFAULT_CENTER["name"]),
        "radius_miles": get_setting("radius_miles", "30"),
    })


@app.route("/api/research/start", methods=["POST"])
def api_research_start():
    err = check_auth()
    if err:
        return err
    d = request.get_json(silent=True) or {}
    target = max(1, min(150, int(d.get("target_count") or 100)))
    radius = float(d.get("radius_miles") or 30.0)
    inds = d.get("industries") or list(INDUSTRY_TAXONOMY.keys())
    if inds == ["ALL"] or "ALL" in inds:
        inds = list(INDUSTRY_TAXONOMY.keys())
    lat = float(d.get("lat") or get_setting("center_lat", str(DEFAULT_CENTER["lat"])))
    lng = float(d.get("lng") or get_setting("center_lng", str(DEFAULT_CENTER["lng"])))
    cname = str(d.get("center_name") or get_setting("location", DEFAULT_CENTER["name"]))

    sid = uuid.uuid4().hex[:10]
    db_exec(
        """INSERT INTO research_sessions(id, center_name, center_lat, center_lng, radius_miles, target_count, industries_json, status, current_stage, created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (sid, cname, lat, lng, radius, target, json.dumps(inds), "pending", "Başlatılıyor", time.time()),
    )
    threading.Thread(target=run_research_job, args=(sid, lat, lng, radius, target, inds), daemon=True).start()
    return jsonify({"ok": True, "session_id": sid})


@app.route("/api/research/status/<sid>")
def api_research_status(sid):
    row = db_query(
        """SELECT id, center_name, radius_miles, target_count, status, current_stage, current_query,
                  queries_completed, queries_total, discovered_count, unique_count, duplicate_count,
                  out_of_radius_count, high_priority_count, failed_requests, api_requests
           FROM research_sessions WHERE id=?""",
        (sid,), one=True,
    )
    if not row:
        return jsonify({"error": "Oturum bulunamadı."}), 404
    return jsonify({
        "id": row[0], "center_name": row[1], "radius_miles": row[2], "target_count": row[3],
        "status": row[4], "current_stage": row[5], "current_query": row[6],
        "queries_completed": row[7], "queries_total": row[8], "discovered_count": row[9],
        "unique_count": row[10], "duplicate_count": row[11], "out_of_radius_count": row[12],
        "high_priority_count": row[13], "failed_requests": row[14], "api_requests": row[15],
    })


@app.route("/api/research/cancel/<sid>", methods=["POST"])
def api_research_cancel(sid):
    _active_cancel_flags[sid] = True
    return jsonify({"ok": True})


@app.route("/api/research/sessions")
def api_research_sessions():
    rows = db_query("SELECT id, center_name, radius_miles, target_count, status, unique_count, high_priority_count, created_at FROM research_sessions ORDER BY created_at DESC LIMIT 15")
    return jsonify([
        {"id": r[0], "center_name": r[1], "radius_miles": r[2], "target_count": r[3], "status": r[4], "unique_count": r[5], "high_priority_count": r[6], "created_at": r[7]}
        for r in rows
    ])


@app.route("/api/leads", methods=["GET", "POST"])
def api_leads():
    err = check_auth()
    if err:
        return err
    if request.method == "POST":
        return jsonify(upsert_lead(request.get_json(silent=True) or {}))
    flt = request.args.get("filter") or "all"
    if flt == "high":
        sql = "SELECT id, name, category, industry_group, address, distance_miles, phone, website, maps_url, rating, reviews, business_fit_score, creative_opp_score, score, priority, status, score_explanation FROM leads WHERE score>=80 ORDER BY score DESC"
    elif flt == "no_website":
        sql = "SELECT id, name, category, industry_group, address, distance_miles, phone, website, maps_url, rating, reviews, business_fit_score, creative_opp_score, score, priority, status, score_explanation FROM leads WHERE website='' OR website IS NULL ORDER BY score DESC"
    else:
        sql = "SELECT id, name, category, industry_group, address, distance_miles, phone, website, maps_url, rating, reviews, business_fit_score, creative_opp_score, score, priority, status, score_explanation FROM leads ORDER BY score DESC, id DESC"
    rows = db_query(sql)
    return jsonify([
        {
            "id": r[0], "name": r[1], "category": r[2], "industry_group": r[3],
            "address": r[4], "distance_miles": r[5], "phone": r[6], "website": r[7],
            "maps_url": r[8], "rating": r[9], "reviews": r[10],
            "business_fit_score": r[11], "creative_opp_score": r[12],
            "score": r[13], "priority": r[14], "status": r[15], "score_explanation": r[16],
        }
        for r in rows
    ])


@app.route("/api/leads/export")
def api_leads_export():
    rows = db_query("SELECT name, category, industry_group, address, distance_miles, phone, website, rating, reviews, business_fit_score, creative_opp_score, score, priority, status FROM leads ORDER BY score DESC")
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Name", "Category", "Industry", "Address", "Distance (mi)", "Phone", "Website", "Rating", "Reviews", "Fit Score", "Creative Score", "Priority Score", "Priority", "Status"])
    w.writerows(rows)
    return Response(out.getvalue().encode("utf-8-sig"), mimetype="text/csv; charset=utf-8", headers={"Content-Disposition": "attachment; filename=prospects.csv"})


@app.route("/api/leads/<int:lead_id>", methods=["DELETE"])
def api_lead_delete(lead_id):
    db_exec("DELETE FROM leads WHERE id=?", (lead_id,))
    return jsonify({"ok": True})


@app.route("/api/approvals", methods=["GET", "POST"])
def api_approvals():
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        aid = db_exec(
            "INSERT INTO approvals(action_type, recipient_name, recipient_contact, content, status, created_at) VALUES(?,?,?,?,?,?)",
            (d.get("action_type", "outreach_draft"), d.get("recipient_name", ""), d.get("recipient_contact", ""), d.get("content", ""), "pending", time.time()),
        )
        return jsonify({"ok": True, "id": aid})
    rows = db_query("SELECT id, action_type, recipient_name, recipient_contact, content, status, created_at FROM approvals ORDER BY id DESC")
    return jsonify([{"id": r[0], "action_type": r[1], "recipient_name": r[2], "recipient_contact": r[3], "content": r[4], "status": r[5], "created_at": r[6]} for r in rows])


@app.route("/api/approvals/<int:aid>/decide", methods=["POST"])
def api_approval_decide(aid):
    decision = (request.get_json(silent=True) or {}).get("decision", "rejected")
    if decision not in ("approved", "rejected"):
        return jsonify({"error": "Geçersiz karar"}), 400
    db_exec("UPDATE approvals SET status=?, decided_at=? WHERE id=?", (decision, time.time(), aid))
    return jsonify({"ok": True})


@app.route("/api/analytics")
def api_analytics():
    total = db_query("SELECT COUNT(*) FROM leads", one=True)[0]
    high = db_query("SELECT COUNT(*) FROM leads WHERE score>=80", one=True)[0]
    no_web = db_query("SELECT COUNT(*) FROM leads WHERE website='' OR website IS NULL", one=True)[0]
    pending_app = db_query("SELECT COUNT(*) FROM approvals WHERE status='pending'", one=True)[0]
    return jsonify({"total": total, "high_priority": high, "no_website": no_web, "pending_approvals": pending_app})


@app.route("/api/conversations")
def api_conversations():
    rows = db_query("SELECT id, title, updated_at FROM conv ORDER BY updated_at DESC LIMIT 40")
    return jsonify([{"id": r[0], "title": r[1], "updated_at": r[2]} for r in rows])


@app.route("/api/conversations/<conv_id>")
def api_conv_detail(conv_id):
    rows = db_query("SELECT role, content FROM msg WHERE conv_id=? ORDER BY id ASC", (conv_id,))
    return jsonify({"messages": [{"role": r[0], "content": r[1]} for r in rows]})


@app.route("/api/chat/stream", methods=["POST"])
def api_chat_stream():
    chain = get_provider_chain()
    if not chain:
        return jsonify({"error": "AI sağlayıcı yapılandırılmadı."}), 503
    data = json.loads(request.get_data(as_text=True) or "{}")
    user_msg = str(data.get("message") or "").strip()
    conv_id = str(data.get("conv_id") or "").strip() or uuid.uuid4().hex[:12]
    now = time.time()
    if not db_query("SELECT id FROM conv WHERE id=?", (conv_id,), one=True):
        db_exec("INSERT INTO conv(id, title, created_at, updated_at) VALUES(?,?,?,?)", (conv_id, user_msg[:45], now, now))
    db_exec("INSERT INTO msg(conv_id, role, content, meta, ts) VALUES(?,?,?,?,?)", (conv_id, "user", user_msg, None, now))
    hist = [{"role": r[0], "content": r[1]} for r in db_query("SELECT role, content FROM msg WHERE conv_id=? ORDER BY id DESC LIMIT 12", (conv_id,))[::-1]]

    def sse(obj):
        return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")

    def generate():
        yield sse({"type": "meta", "conv_id": conv_id})
        cfg = chain[0]
        try:
            work = list(hist)
            for _ in range(3):
                msg = call_llm_with_retry(cfg, work, build_system_prompt(), tools=True)
                tcs = msg.get("tool_calls") or []
                if not tcs:
                    text = (msg.get("content") or "").strip()
                    db_exec("INSERT INTO msg(conv_id, role, content, meta, ts) VALUES(?,?,?,?,?)", (conv_id, "assistant", text, None, time.time()))
                    yield sse({"type": "chunk", "text": text})
                    yield sse({"type": "done"})
                    return
                work.append({"role": "assistant", "content": msg.get("content") or None, "tool_calls": tcs})
                for tc in tcs:
                    fn = tc.get("function") or {}
                    t_name = fn.get("name", "")
                    yield sse({"type": "tool", "name": t_name, "status": "running"})
                    res = execute_tool(t_name, json.loads(fn.get("arguments") or "{}"))
                    yield sse({"type": "tool", "name": t_name, "status": "done"})
                    work.append({"role": "tool", "tool_call_id": tc.get("id", uuid.uuid4().hex), "content": json.dumps(res, ensure_ascii=False)[:4000]})
        except Exception as e:
            yield sse({"type": "error", "message": f"Hata: {str(e)[:140]}"})

    return Response(stream_with_context(generate()), mimetype="text/event-stream; charset=utf-8", headers={"Cache-Control": "no-cache"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
