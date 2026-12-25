# -*- coding: utf-8 -*-
"""Ultimate AI Business Partner 2.0 — UTF-8 + Email Discovery + Geographic Map + AI Command Center 2.0 Edition"""
import contextlib
import hmac
import ipaddress
import json
import math
import os
import re
import socket
import sqlite3
import tempfile
import threading
import time
import uuid
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request, stream_with_context

load_dotenv()

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False

EMAIL_REGEX = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
IGNORED_EMAIL_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".css", ".js", ".woff")
DEFAULT_CENTER_LAT = 40.0365
DEFAULT_CENTER_LNG = -75.0268


def env(name, default=""):
    return (os.getenv(name) or default).strip()


def data_dir():
    d = env("PARTNER_DATA_DIR") or os.path.join(tempfile.gettempdir(), "ai_partner_v2")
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
    r = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 2)


def _ip_public(ip_text):
    ip = ipaddress.ip_address(ip_text.split("%")[0])
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global


def safe_url(url):
    url = (url or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("Geçersiz URL (http/https gerekli).")
    if p.username or p.password:
        raise ValueError("Kullanıcı bilgisi içeren URL kabul edilmez.")
    try:
        infos = socket.getaddrinfo(p.hostname, None)
        if not all(_ip_public(i[4][0]) for i in infos):
            raise ValueError("Yerel/özel ağ adresleri taranamaz.")
    except socket.gaierror:
        raise ValueError("Alan adı çözümlenemedi.")
    return url


def safe_get(url, timeout=10, max_bytes=1_000_000):
    cur = url
    for _ in range(5):
        cur = safe_url(cur)
        r = requests.get(
            cur,
            timeout=timeout,
            allow_redirects=False,
            stream=True,
            headers={"User-Agent": "Mozilla/5.0 (compatible; AIBusinessPartner/2.0)"},
        )
        try:
            loc = r.headers.get("Location")
            if r.status_code in (301, 302, 303, 307, 308) and loc:
                cur = urljoin(cur, loc)
                continue
            buf = bytearray()
            for ch in r.iter_content(16384):
                buf += ch
                if len(buf) >= max_bytes:
                    break
            return r.status_code, cur, bytes(buf[:max_bytes])
        finally:
            r.close()
    raise ValueError("Çok fazla yönlendirme.")


def extract_emails_from_html(html_text):
    found = []
    seen = set()
    for m in EMAIL_REGEX.findall(html_text or ""):
        e = m.strip().lower()
        if e.endswith(IGNORED_EMAIL_EXT):
            continue
        if any(bad in e for bad in ("example.com", "sentry.io", "wixpress.com", "domain.com", "email.com")):
            continue
        if e not in seen:
            seen.add(e)
            found.append(e)
    return found[:5]


def quick_find_email(website_url):
    if not website_url:
        return ""
    try:
        code, _, body = safe_get(website_url, timeout=3.5, max_bytes=300_000)
        if code >= 400:
            return ""
        html = body.decode("utf-8", errors="replace")
        emails = extract_emails_from_html(html)
        return emails[0] if emails else ""
    except Exception:
        return ""


def normalize_domain(url):
    if not url:
        return ""
    u = url.strip().lower()
    if "://" not in u:
        u = "https://" + u
    return (urlparse(u).hostname or "").removeprefix("www.")


# ==============================================================================
# VERİTABANI (SQLite UTF-8 + Ekleyici Migration)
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
    category TEXT DEFAULT 'general',
    text TEXT,
    status TEXT DEFAULT 'confirmed',
    ts REAL
);
CREATE TABLE IF NOT EXISTS leads(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    place_id TEXT,
    name TEXT,
    category TEXT,
    address TEXT,
    location TEXT,
    phone TEXT,
    email TEXT,
    website TEXT,
    domain TEXT,
    maps_url TEXT,
    instagram TEXT,
    rating REAL DEFAULT 0,
    reviews INTEGER DEFAULT 0,
    score INTEGER DEFAULT 0,
    priority TEXT DEFAULT 'Moderate',
    status TEXT DEFAULT 'New Prospect',
    deal_value INTEGER DEFAULT 0,
    notes TEXT,
    source TEXT DEFAULT 'manual',
    created_at REAL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS intelligence_reports(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER,
    scan_depth TEXT DEFAULT 'standard',
    business_fit_score INTEGER DEFAULT 0,
    creative_opportunity_score INTEGER DEFAULT 0,
    sales_priority_score INTEGER DEFAULT 0,
    priority_label TEXT,
    opening_status TEXT DEFAULT 'Opening date unknown',
    report_json TEXT,
    sources_json TEXT,
    confidence TEXT DEFAULT 'Medium confidence',
    created_at REAL,
    updated_at REAL
);
"""
_db_lock = threading.Lock()
_db_inited = set()


def _apply_additive_migrations(con):
    """Mevcut verileri koruyarak sadece eksik coğrafi ve intelligence sütunlarını ekler."""
    cols = {row[1] for row in con.execute("PRAGMA table_info(leads)").fetchall()}
    add_cols = (
        ("lat", "REAL"),
        ("lng", "REAL"),
        ("distance_miles", "REAL"),
        ("opening_status", "TEXT DEFAULT 'Opening date unknown'"),
        ("business_fit_score", "INTEGER"),
        ("creative_opportunity_score", "INTEGER"),
        ("sales_priority_score", "INTEGER"),
        ("instagram_status", "TEXT DEFAULT 'Search incomplete'"),
        ("facebook_status", "TEXT DEFAULT 'Search incomplete'"),
        ("tiktok_status", "TEXT DEFAULT 'Search incomplete'"),
    )
    for col_name, col_type in add_cols:
        if col_name not in cols:
            con.execute(f"ALTER TABLE leads ADD COLUMN {col_name} {col_type}")


@contextlib.contextmanager
def get_db():
    path = os.path.join(data_dir(), "partner_v2.sqlite")
    with _db_lock:
        first = path not in _db_inited
        _db_inited.add(path)
    con = sqlite3.connect(path, timeout=20)
    con.execute('PRAGMA encoding = "UTF-8"')
    try:
        if first:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(SCHEMA)
            _apply_additive_migrations(con)
            defaults = {
                "location": "Holmesburg, Philadelphia, PA 19136",
                "radius_miles": "10",
                "center_lat": str(DEFAULT_CENTER_LAT),
                "center_lng": str(DEFAULT_CENTER_LNG),
                "primary_provider": "gemini",
                "gemini_model": env("GEMINI_MODEL", "gemini-3.5-flash-lite"),
                "allow_fallback": "1",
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


def calc_priority(score):
    if score >= 80:
        return "High Priority"
    if score >= 60:
        return "Medium Priority"
    if score >= 40:
        return "Low Priority"
    return "Unqualified"


# ==============================================================================
# ARAÇLAR (Mevcut tüm araçlar korundu + Command Center 2.0 araçları eklendi)
# ==============================================================================
def tool_harita_ara(args):
    api_key = env("SERPAPI_KEY")
    if not api_key:
        return {"hata": "SERPAPI_KEY tanımlı değil."}
    category = str(args.get("kategori") or args.get("sorgu") or "").strip()
    location = str(args.get("konum") or get_setting("location", "Holmesburg, Philadelphia, PA 19136")).strip()
    limit = max(1, min(20, int(args.get("adet") or 10)))
    query = f"{category} in {location}" if location and location.lower() not in category.lower() else category
    c_lat = float(get_setting("center_lat", str(DEFAULT_CENTER_LAT)))
    c_lng = float(get_setting("center_lng", str(DEFAULT_CENTER_LNG)))
    try:
        r = requests.get(
            "https://serpapi.com/search.json",
            params={"engine": "google_maps", "q": query, "type": "search", "api_key": api_key, "hl": "en"},
            timeout=18,
        )
        r.raise_for_status()
        payload = json.loads(r.content.decode("utf-8", errors="replace"))
        local_results = payload.get("local_results") or []
        businesses = []
        for item in local_results[:limit]:
            website = item.get("website", "")
            email = quick_find_email(website) if website else ""
            gps = item.get("gps_coordinates") or {}
            lat = gps.get("latitude")
            lng = gps.get("longitude")
            dist = haversine_miles(c_lat, c_lng, float(lat), float(lng)) if (lat is not None and lng is not None) else None
            businesses.append({
                "place_id": item.get("place_id", ""),
                "name": item.get("title", ""),
                "category": item.get("type", category),
                "address": item.get("address", ""),
                "phone": item.get("phone", ""),
                "email": email,
                "website": website,
                "lat": lat,
                "lng": lng,
                "distance_miles": dist,
                "rating": float(item.get("rating") or 0),
                "reviews": int(item.get("reviews") or 0),
                "maps_url": item.get("links", {}).get("directions") or (
                    f"https://www.google.com/maps/search/?api=1&query={requests.utils.quote(item.get('title','') + ' ' + item.get('address',''))}"
                ),
            })
        return {"sorgu": query, "toplam_bulunan": len(businesses), "isletmeler": businesses}
    except Exception as e:
        return {"hata": f"SerpAPI hatası: {str(e)[:150]}"}


def tool_web_ara(args):
    serper_key = env("SERPER_API_KEY")
    if not serper_key:
        return {"hata": "SERPER_API_KEY tanımlı değil."}
    query = str(args.get("sorgu") or "").strip()[:200]
    try:
        r = requests.post(
            "https://google.serper.dev/search",
            headers={"X-API-KEY": serper_key, "Content-Type": "application/json; charset=utf-8"},
            data=json.dumps({"q": query, "num": min(8, int(args.get("adet") or 6))}, ensure_ascii=False).encode("utf-8"),
            timeout=10,
        )
        r.raise_for_status()
        payload = json.loads(r.content.decode("utf-8", errors="replace"))
        organic = payload.get("organic") or []
        return {
            "sorgu": query,
            "sonuclar": [
                {"baslik": o.get("title", ""), "url": o.get("link", ""), "ozet": (o.get("snippet") or "")[:240]}
                for o in organic[:8]
            ],
        }
    except Exception as e:
        return {"hata": f"Serper hatası: {str(e)[:120]}"}


def tool_sayfa_oku(args):
    url = str(args.get("url") or "").strip()
    try:
        code, final_url, body = safe_get(url)
        if code >= 400:
            return {"http": code, "hata": "Sayfa okunamadı."}
        raw_html = body.decode("utf-8", "replace")
        emails = extract_emails_from_html(raw_html)
        soup = BeautifulSoup(raw_html, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg"]):
            tag.decompose()
        title = (soup.title.get_text(" ", strip=True) if soup.title else "")[:150]
        text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:4000]
        return {"url": final_url, "http": code, "baslik": title, "emails": emails, "ozet_metin": text}
    except Exception as e:
        return {"hata": str(e)[:140]}


def search_business_social_profiles(business_name, location="", website=""):
    """Meşru arama sağlayıcısıyla (Serper) herkese açık sosyal medya hesaplarını araştırır."""
    platforms = {
        "instagram": {"status": "Search incomplete", "url": "", "confidence": "Unknown", "snippet": ""},
        "facebook": {"status": "Search incomplete", "url": "", "confidence": "Unknown", "snippet": ""},
        "tiktok": {"status": "Search incomplete", "url": "", "confidence": "Unknown", "snippet": ""},
        "youtube": {"status": "Search incomplete", "url": "", "confidence": "Unknown", "snippet": ""},
        "linkedin": {"status": "Search incomplete", "url": "", "confidence": "Unknown", "snippet": ""},
        "website": {"status": "Verified account found" if website else "No account discovered", "url": website or "", "confidence": "Verified" if website else "Medium confidence", "snippet": ""},
    }
    sources = []
    if not env("SERPER_API_KEY"):
        return {"platforms": platforms, "sources": sources, "note": "SERPER_API_KEY tanımlı olmadığı için otomatik sosyal medya taraması tamamlanamadı."}

    domain_map = {
        "instagram": "instagram.com",
        "facebook": "facebook.com",
        "tiktok": "tiktok.com",
        "youtube": "youtube.com",
        "linkedin": "linkedin.com",
    }
    q = f'"{business_name}" {location} (site:instagram.com OR site:facebook.com OR site:tiktok.com OR site:youtube.com OR site:linkedin.com)'
    res = tool_web_ara({"sorgu": q, "adet": 8})
    if res.get("hata"):
        return {"platforms": platforms, "sources": sources, "note": res["hata"]}

    for plat, dom in domain_map.items():
        platforms[plat]["status"] = "No account discovered"
        platforms[plat]["confidence"] = "Low confidence"

    name_tokens = [t.lower() for t in re.findall(r"[a-zA-Z0-9]+", business_name) if len(t) > 2]
    for item in res.get("sonuclar") or []:
        url = (item.get("url") or "").strip()
        title = (item.get("baslik") or "").strip()
        snippet = (item.get("ozet") or "").strip()
        u_low = url.lower()
        t_low = (title + " " + snippet).lower()
        for plat, dom in domain_map.items():
            if dom in u_low and platforms[plat]["status"] != "Verified account found":
                matches = sum(1 for tok in name_tokens if tok in t_low or tok in u_low)
                if matches >= max(1, min(2, len(name_tokens))):
                    platforms[plat] = {
                        "status": "Verified account found" if matches >= 2 else "Probable account found — requires verification",
                        "url": url,
                        "confidence": "High confidence" if matches >= 2 else "Medium confidence",
                        "snippet": snippet[:180],
                    }
                    sources.append({"type": f"social_{plat}", "url": url, "date": time.strftime("%Y-%m-%d"), "confidence": platforms[plat]["confidence"]})
    return {"platforms": platforms, "sources": sources}


def tool_yeni_isletme_ara(args):
    """Yakın zamanda açılan işletmeleri tespit etmek için Google arama göstergelerini araştırır."""
    loc = str(args.get("konum") or get_setting("location", "Holmesburg, Philadelphia, PA 19136")).strip()
    cat = str(args.get("kategori") or "business restaurant salon").strip()
    q = f'("grand opening" OR "newly opened" OR "now open" OR "opening soon") {cat} {loc} 2026'
    res = tool_web_ara({"sorgu": q, "adet": 8})
    if res.get("hata"):
        return res
    return {
        "sorgu": q,
        "siniflandirma_notu": "Google Maps kaydı yeni diye eski işletmeler yeni sayılmaz; sadece açık açılış duyurusu bulunan sonuçlar 'Probably newly opened' veya 'Newly opened — verified evidence' olarak işaretlenir.",
        "sonuclar": res.get("sonuclar") or [],
    }


def tool_rekabet_analizi(args):
    category = str(args.get("kategori") or "").strip()
    location = str(args.get("konum") or get_setting("location", "Holmesburg, Philadelphia, PA 19136")).strip()
    exclude_name = str(args.get("haric_isletme") or "").strip().lower()
    if not category:
        return {"hata": "Kategori gerekli."}
    found = tool_harita_ara({"kategori": category, "konum": location, "adet": 6})
    if found.get("hata"):
        return found
    comps = [b for b in (found.get("isletmeler") or []) if b.get("name", "").lower() != exclude_name][:4]
    return {"kategori": category, "konum": location, "rakipler": comps}


def upsert_lead(args):
    name = str(args.get("name") or "").strip()
    if not name:
        return {"hata": "İşletme adı gerekli."}
    place_id = str(args.get("place_id") or "").strip()
    website = str(args.get("website") or "").strip()
    domain = normalize_domain(website)
    phone = str(args.get("phone") or "").strip()
    email = str(args.get("email") or "").strip()
    score = max(0, min(100, int(args.get("score") or 0)))
    priority = calc_priority(score)

    lat = args.get("lat")
    lng = args.get("lng")
    dist = args.get("distance_miles")
    if lat is not None and lng is not None and dist is None:
        try:
            c_lat = float(get_setting("center_lat", str(DEFAULT_CENTER_LAT)))
            c_lng = float(get_setting("center_lng", str(DEFAULT_CENTER_LNG)))
            dist = haversine_miles(c_lat, c_lng, float(lat), float(lng))
        except Exception:
            dist = None

    existing = None
    if place_id:
        existing = db_query("SELECT id FROM leads WHERE place_id=?", (place_id,), one=True)
    if not existing and domain:
        existing = db_query("SELECT id FROM leads WHERE domain=?", (domain,), one=True)
    if not existing and phone:
        existing = db_query("SELECT id FROM leads WHERE phone=?", (phone,), one=True)
    if not existing:
        existing = db_query("SELECT id FROM leads WHERE LOWER(name)=LOWER(?)", (name,), one=True)

    now = time.time()
    if existing:
        lid = existing[0]
        db_exec(
            """UPDATE leads SET
                phone=COALESCE(NULLIF(?,''), phone),
                email=COALESCE(NULLIF(?,''), email),
                website=COALESCE(NULLIF(?,''), website),
                domain=COALESCE(NULLIF(?,''), domain),
                address=COALESCE(NULLIF(?,''), address),
                lat=COALESCE(?, lat),
                lng=COALESCE(?, lng),
                distance_miles=COALESCE(?, distance_miles),
                rating=CASE WHEN ?>0 THEN ? ELSE rating END,
                reviews=CASE WHEN ?>0 THEN ? ELSE reviews END,
                score=CASE WHEN ?>0 THEN ? ELSE score END,
                priority=CASE WHEN ?>0 THEN ? ELSE priority END,
                notes=COALESCE(NULLIF(?,''), notes),
                updated_at=?
               WHERE id=?""",
            (
                phone, email, website, domain, str(args.get("address") or ""),
                lat, lng, dist,
                float(args.get("rating") or 0), float(args.get("rating") or 0),
                int(args.get("reviews") or 0), int(args.get("reviews") or 0),
                score, score, score, priority,
                str(args.get("notes") or ""), now, lid,
            ),
        )
        return {"durum": "guncellendi", "id": lid, "name": name, "email": email, "distance_miles": dist}

    lid = db_exec(
        """INSERT INTO leads(
            place_id, name, category, address, location, phone, email, website, domain,
            maps_url, instagram, rating, reviews, score, priority, status, deal_value,
            notes, source, lat, lng, distance_miles, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            place_id, name,
            str(args.get("category") or "").strip(),
            str(args.get("address") or "").strip(),
            str(args.get("location") or get_setting("location", "Holmesburg, PA 19136")).strip(),
            phone,
            email,
            website, domain,
            str(args.get("maps_url") or "").strip(),
            str(args.get("instagram") or "").strip(),
            float(args.get("rating") or 0),
            int(args.get("reviews") or 0),
            score, priority,
            str(args.get("status") or "New Prospect").strip(),
            int(args.get("deal_value") or 0),
            str(args.get("notes") or "").strip(),
            str(args.get("source") or "ai_agent").strip(),
            lat, lng, dist,
            now, now,
        ),
    )
    return {"durum": "kaydedildi", "id": lid, "name": name, "email": email, "score": score, "priority": priority, "distance_miles": dist}


def tool_lead_listele(args):
    limit = max(1, min(50, int(args.get("limit") or 20)))
    rows = db_query(
        "SELECT id, name, category, address, phone, email, website, rating, reviews, score, priority, status, notes, distance_miles, sales_priority_score, opening_status FROM leads ORDER BY COALESCE(sales_priority_score, score) DESC, id DESC LIMIT ?",
        (limit,),
    )
    return {
        "toplam": len(rows),
        "leads": [
            {
                "id": r[0], "name": r[1], "category": r[2], "address": r[3],
                "phone": r[4], "email": r[5], "website": r[6], "rating": r[7], "reviews": r[8],
                "score": r[9], "priority": r[10], "status": r[11], "notes": r[12],
                "distance_miles": r[13], "sales_priority_score": r[14], "opening_status": r[15],
            }
            for r in rows
        ],
    }


def tool_harita_istatistik(args):
    max_radius = float(args.get("yaricap_mil") or 30.0)
    rows = db_query(
        "SELECT name, category, phone, email, score, priority, distance_miles, lat, lng FROM leads WHERE lat IS NOT NULL AND lng IS NOT NULL ORDER BY score DESC"
    )
    inside = [r for r in rows if r[6] is None or float(r[6]) <= max_radius]
    return {
        "toplam_koordinatli": len(rows),
        "yaricap_mil": max_radius,
        "yaricap_icindeki_isletme": len(inside),
        "yuksek_oncelikli": sum(1 for r in inside if (r[4] or 0) >= 80),
        "ornek_isletmeler": [
            {"name": r[0], "category": r[1], "phone": r[2], "email": r[3], "score": r[4], "distance_miles": r[6]}
            for r in inside[:10]
        ],
    }


def generate_intelligence_report(lead_id, scan_depth="standard"):
    """AI Command Center 2.0: 15 adımlı kapsamlı işletme zekası raporu üretir ve kaydeder."""
    row = db_query(
        "SELECT id, name, category, address, location, phone, email, website, rating, reviews, distance_miles FROM leads WHERE id=?",
        (lead_id,),
        one=True,
    )
    if not row:
        return {"hata": "İşletme bulunamadı."}

    lead = {
        "id": row[0], "name": row[1], "category": row[2] or "Local Business",
        "address": row[3] or "", "location": row[4] or get_setting("location", "Holmesburg, PA 19136"),
        "phone": row[5] or "", "email": row[6] or "", "website": row[7] or "",
        "rating": row[8] or 0, "reviews": row[9] or 0, "distance_miles": row[10],
    }

    # Step 3-4: Social media discovery
    social_data = search_business_social_profiles(lead["name"], lead["location"], lead["website"])
    platforms = social_data["platforms"]
    sources = list(social_data.get("sources") or [])

    # Step 6: Website analysis (Quick/Standard/Deep)
    website_info = {"status": "No website", "title": "", "text_preview": ""}
    if lead["website"]:
        w = tool_sayfa_oku({"url": lead["website"]})
        if not w.get("hata"):
            website_info = {
                "status": "Verified accessible",
                "title": w.get("baslik", ""),
                "emails_found": w.get("emails") or [],
                "text_preview": (w.get("ozet_metin") or "")[:900],
            }
            sources.append({"type": "official_website", "url": lead["website"], "date": time.strftime("%Y-%m-%d"), "confidence": "Verified"})

    # Step 7: Opening intelligence
    opening_status = "Opening date unknown"
    if scan_depth in ("standard", "deep") and env("SERPER_API_KEY"):
        op_res = tool_web_ara({"sorgu": f'"{lead["name"]}" ("grand opening" OR "now open" OR "opened") {lead["location"]}', "adet": 4})
        hits = op_res.get("sonuclar") or []
        if hits:
            opening_status = "Probably newly opened — supporting indicators"
            sources.append({"type": "opening_search", "url": hits[0].get("url", ""), "date": time.strftime("%Y-%m-%d"), "confidence": "Medium confidence"})

    # Step 9: Competitors (Deep or Standard)
    competitors = []
    if scan_depth == "deep" and env("SERPAPI_KEY"):
        comp_res = tool_rekabet_analizi({"kategori": lead["category"], "konum": lead["location"], "haric_isletme": lead["name"]})
        competitors = comp_res.get("rakipler") or []

    chain = get_provider_chain()
    if not chain:
        return {"hata": "Hiçbir AI sağlayıcı yapılandırılmadı."}

    prompt = f"""Analyze this real local business and produce a strict JSON AI Intelligence Report (no markdown fences).
Do NOT invent fake metrics, fake opening dates, owner nationality, ethnicity, or religion. Mark unknown items as "Unknown".
Use natural Turkish for analysis fields, and natural American English for outreach_messages.

BUSINESS DATA:
{json.dumps(lead, ensure_ascii=False)}

SOCIAL MEDIA DISCOVERY:
{json.dumps(platforms, ensure_ascii=False)}

WEBSITE PREVIEW:
{json.dumps(website_info, ensure_ascii=False)}

OPENING STATUS: {opening_status}
COMPETITORS FOUND: {json.dumps(competitors[:3], ensure_ascii=False)}

Return ONLY valid JSON with these exact keys:
{{
  "business_fit_score": 0-100,
  "creative_opportunity_score": 0-100,
  "content_audit": {{
    "social_presence_score": 0-100,
    "visual_quality_score": "0-100 or Unknown",
    "content_consistency_score": "0-100 or Unknown",
    "video_marketing_score": "0-100 or Unknown",
    "branding_quality_score": "0-100 or Unknown",
    "opportunity_summary": "short explanation"
  }},
  "cultural_intelligence": {{
    "local_market_characteristics": "...",
    "seasonal_opportunities": "...",
    "recommended_themes": "...",
    "messaging_tone": "..."
  }},
  "competitor_analysis": {{
    "summary": "...",
    "differentiation_opportunity": "..."
  }},
  "identified_problems": ["..."],
  "recommended_services": ["..."],
  "sales_strategy": {{
    "opportunity_summary": "...",
    "sales_angle": "...",
    "entry_channel": "Instagram DM | Business email | Website contact form | Phone call",
    "why_this_channel": "...",
    "conversion_sequence": ["Day 1: ...", "Day 3: ...", "Day 5-7: ..."]
  }},
  "outreach_messages": {{
    "instagram_dm": "concise American English draft",
    "professional_email": "concise American English draft",
    "follow_up": "concise American English draft"
  }},
  "creative_concepts": [
    {{"type": "Image Concept 1", "name": "...", "visual_style": "...", "headline": "...", "higgsfield_prompt": "..."}},
    {{"type": "Video Concept 1", "name": "...", "visual_style": "...", "headline": "...", "higgsfield_prompt": "..."}}
  ],
  "confidence": "High confidence | Medium confidence | Low confidence"
}}"""

    try:
        msg = call_llm_with_retry(chain[0], [{"role": "user", "content": prompt}], "You are a senior business intelligence & AI advertising strategist. Output pure valid JSON only.", tools=False)
        raw = (msg.get("content") or "").strip()
        raw = re.sub(r"^```json\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
        parsed = json.loads(raw)
    except Exception as e:
        return {"hata": f"AI analiz raporu oluşturulamadı: {str(e)[:140]}"}

    fit = max(0, min(100, int(parsed.get("business_fit_score") or 65)))
    opp = max(0, min(100, int(parsed.get("creative_opportunity_score") or 65)))
    overall = round((fit * 0.55) + (opp * 0.45))
    priority_label = calc_priority(overall)

    report_payload = {
        "lead": lead,
        "scan_depth": scan_depth,
        "opening_status": opening_status,
        "social_media": platforms,
        "website_analysis": website_info,
        "competitors_raw": competitors,
        "scores": {
            "business_fit_score": fit,
            "creative_opportunity_score": opp,
            "sales_priority_score": overall,
            "priority_label": priority_label,
        },
        **parsed,
        "sources": sources,
        "analyzed_at": time.strftime("%Y-%m-%d %H:%M"),
        "approval_notice": "Mesaj gönderme, arama veya kampanya başlatma işlemleri açık kullanıcı onayı gerektirir.",
    }

    now = time.time()
    db_exec(
        """INSERT INTO intelligence_reports(
            lead_id, scan_depth, business_fit_score, creative_opportunity_score,
            sales_priority_score, priority_label, opening_status, report_json,
            sources_json, confidence, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            lead_id, scan_depth, fit, opp, overall, priority_label, opening_status,
            json.dumps(report_payload, ensure_ascii=False),
            json.dumps(sources, ensure_ascii=False),
            parsed.get("confidence", "Medium confidence"),
            now, now,
        ),
    )

    db_exec(
        """UPDATE leads SET
            opening_status=?, business_fit_score=?, creative_opportunity_score=?,
            sales_priority_score=?, score=?, priority=?,
            instagram_status=?, facebook_status=?, tiktok_status=?, updated_at=?
           WHERE id=?""",
        (
            opening_status, fit, opp, overall, overall, priority_label,
            platforms["instagram"]["status"], platforms["facebook"]["status"], platforms["tiktok"]["status"],
            now, lead_id,
        ),
    )
    return report_payload


def tool_isletme_analiz_et(args):
    lead_id = int(args.get("lead_id") or 0)
    depth = str(args.get("derinlik") or "standard").strip().lower()
    if depth not in ("quick", "standard", "deep"):
        depth = "standard"
    if not lead_id:
        return {"hata": "Geçerli bir lead_id gerekli."}
    return generate_intelligence_report(lead_id, depth)


def tool_hafiza_kaydet(args):
    text = str(args.get("bilgi") or "").strip()[:400]
    cat = str(args.get("kategori") or "strategy").strip()
    if not text:
        return {"hata": "Boş bilgi."}
    mid = db_exec("INSERT INTO mem(category, text, status, ts) VALUES(?,?,?,?)", (cat, text, "confirmed", time.time()))
    return {"durum": "kaydedildi", "id": mid, "bilgi": text}


TOOLS_DEF = [
    {
        "name": "harita_ara",
        "description": "SerpAPI Google Maps ile belirtilen şehir/mahalledeki gerçek yerel işletmeleri (isim, adres, telefon, e-posta, koordinat, mesafe, Google puanı, yorum sayısı, web sitesi, place_id) bulur.",
        "parameters": {
            "type": "object",
            "properties": {
                "kategori": {"type": "string"},
                "konum": {"type": "string"},
                "adet": {"type": "integer"},
            },
            "required": ["kategori"],
        },
    },
    {
        "name": "web_ara",
        "description": "Serper ile Google web/sosyal medya araması yapar.",
        "parameters": {
            "type": "object",
            "properties": {"sorgu": {"type": "string"}, "adet": {"type": "integer"}},
            "required": ["sorgu"],
        },
    },
    {
        "name": "sayfa_oku",
        "description": "Bir işletmenin web sitesini okuyup hizmetlerini, iletişim bilgilerini ve e-posta adreslerini çıkarır.",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
    {
        "name": "sosyal_medya_tara",
        "description": "Bir işletmenin herkese açık Instagram, Facebook, TikTok, YouTube ve LinkedIn hesaplarını arar ve durumlarını sınıflandırır.",
        "parameters": {
            "type": "object",
            "properties": {
                "isletme_adi": {"type": "string"},
                "konum": {"type": "string"},
                "website": {"type": "string"},
            },
            "required": ["isletme_adi"],
        },
    },
    {
        "name": "yeni_isletme_ara",
        "description": "Belirtilen bölgede yakın zamanda açılan veya açılış duyurusu yapan yeni işletmeleri arar.",
        "parameters": {
            "type": "object",
            "properties": {"kategori": {"type": "string"}, "konum": {"type": "string"}},
        },
    },
    {
        "name": "isletme_analiz_et",
        "description": "CRM'deki bir işletme (lead_id) için tam AI Intelligence Report, skorlar, kültürel analiz, satış stratejisi ve reklam konseptleri üretir.",
        "parameters": {
            "type": "object",
            "properties": {
                "lead_id": {"type": "integer"},
                "derinlik": {"type": "string", "enum": ["quick", "standard", "deep"]},
            },
            "required": ["lead_id"],
        },
    },
    {
        "name": "rekabet_analizi",
        "description": "Aynı sektör ve bölgedeki yakın rakipleri Google Maps üzerinden bulup karşılaştırır.",
        "parameters": {
            "type": "object",
            "properties": {
                "kategori": {"type": "string"},
                "konum": {"type": "string"},
                "haric_isletme": {"type": "string"},
            },
            "required": ["kategori"],
        },
    },
    {
        "name": "lead_kaydet",
        "description": "Duplikasyon kontrolü yaparak potansiyel işletmeyi CRM veritabanına kaydeder veya günceller.",
        "parameters": {
            "type": "object",
            "properties": {
                "place_id": {"type": "string"},
                "name": {"type": "string"},
                "category": {"type": "string"},
                "address": {"type": "string"},
                "phone": {"type": "string"},
                "email": {"type": "string"},
                "website": {"type": "string"},
                "maps_url": {"type": "string"},
                "lat": {"type": "number"},
                "lng": {"type": "number"},
                "rating": {"type": "number"},
                "reviews": {"type": "integer"},
                "score": {"type": "integer"},
                "status": {"type": "string"},
                "notes": {"type": "string"},
            },
            "required": ["name", "score"],
        },
    },
    {
        "name": "lead_listele",
        "description": "CRM veritabanındaki kayıtlı işletmeleri puan sırasına göre listeler.",
        "parameters": {"type": "object", "properties": {"limit": {"type": "integer"}}},
    },
    {
        "name": "harita_istatistik",
        "description": "Geographic Customer Map üzerindeki koordinatlı işletmeleri ve belirtilen mil yarıçapındaki dağılımı raporlar.",
        "parameters": {"type": "object", "properties": {"yaricap_mil": {"type": "number"}}},
    },
    {
        "name": "hafiza_kaydet",
        "description": "Kullanıcının iş stratejisi, fiyatları, hedefleri veya tercihlerini kalıcı hafızaya kaydeder.",
        "parameters": {
            "type": "object",
            "properties": {"bilgi": {"type": "string"}, "kategori": {"type": "string"}},
            "required": ["bilgi"],
        },
    },
]


def execute_tool(name, args):
    if name == "harita_ara":
        return tool_harita_ara(args)
    if name == "web_ara":
        return tool_web_ara(args)
    if name == "sayfa_oku":
        return tool_sayfa_oku(args)
    if name == "sosyal_medya_tara":
        return search_business_social_profiles(args.get("isletme_adi", ""), args.get("konum", ""), args.get("website", ""))
    if name == "yeni_isletme_ara":
        return tool_yeni_isletme_ara(args)
    if name == "isletme_analiz_et":
        return tool_isletme_analiz_et(args)
    if name == "rekabet_analizi":
        return tool_rekabet_analizi(args)
    if name == "lead_kaydet":
        return upsert_lead(args)
    if name == "lead_listele":
        return tool_lead_listele(args)
    if name == "harita_istatistik":
        return tool_harita_istatistik(args)
    if name == "hafiza_kaydet":
        return tool_hafiza_kaydet(args)
    return {"hata": f"Bilinmeyen araç: {name}"}


# ==============================================================================
# SAĞLAYICI & SAF UTF-8 İSTEK/YANIT
# ==============================================================================
def get_provider_chain():
    chain = []
    pref = get_setting("primary_provider", "gemini")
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
        oai = {
            "provider": "openai",
            "base": "https://api.openai.com/v1",
            "key": env("OPENAI_API_KEY"),
            "model": env("OPENAI_MODEL", "gpt-4o-mini"),
        }
        if pref == "openai":
            chain.insert(0, oai)
        else:
            chain.append(oai)
    return chain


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
                headers={
                    "Authorization": f"Bearer {cfg['key']}",
                    "Content-Type": "application/json; charset=utf-8",
                },
                data=payload_bytes,
                timeout=55,
            )
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(1.2 * (attempt + 1))
                continue
            r.raise_for_status()
            parsed = json.loads(r.content.decode("utf-8", errors="replace"))
            return parsed["choices"][0]["message"]
        except requests.RequestException as e:
            last_err = e
            if attempt < 2:
                time.sleep(1.2 * (attempt + 1))
    raise last_err


def stream_llm_text(cfg, messages, system_prompt):
    body = {
        "model": cfg["model"],
        "messages": [{"role": "system", "content": system_prompt}] + messages,
        "temperature": 0.45,
        "stream": True,
    }
    payload_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
    r = requests.post(
        cfg["base"].rstrip("/") + "/chat/completions",
        headers={
            "Authorization": f"Bearer {cfg['key']}",
            "Content-Type": "application/json; charset=utf-8",
        },
        data=payload_bytes,
        stream=True,
        timeout=60,
    )
    r.raise_for_status()
    r.encoding = "utf-8"
    for raw_line in r.iter_lines(decode_unicode=False):
        if not raw_line:
            continue
        line = raw_line.decode("utf-8", errors="replace")
        if not line.startswith("data: "):
            continue
        data = line[6:].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
            delta = chunk["choices"][0].get("delta", {}).get("content", "")
            if delta:
                yield delta
        except Exception:
            continue


def build_system_prompt():
    loc = get_setting("location", "Holmesburg, Philadelphia, PA 19136")
    radius = get_setting("radius_miles", "10")
    mems = db_query("SELECT category, text FROM mem WHERE status='confirmed' ORDER BY id DESC LIMIT 12")
    mem_block = "\n".join(f"- [{m[0]}] {m[1]}" for m in mems) if mems else "Henüz kayıtlı not yok."

    return f"""Sen benim kişisel AI İş Ortağımsın ve AI Command Center 2.0 merkezi zekasısın.

İŞ MODELİ:
- Claude AI ile yaratıcı strateji ve prompt yazıp, Higgsfield AI ile ticari düzeyde görsel/video reklamlar üretiyorum.
- Yerel işletmelere özel reklam paketleri ve aylık abonelikler satıyorum.

HEDEF PAZAR:
- Konum: {loc} (Arama yarıçapı: {radius} mil).

YAZIM, DOĞRULUK VE KİŞİLİK KURALLARI:
- Doğal, net ve zeki Türkçe konuş. Robotik kalıpları kullanma.
- Hiçbir sosyal medya hesabını, açılış tarihini, iletişim bilgisini, sahibiyle ilgili milliyet/etnik köken bilgisini veya metriği uydurma.
- Bilinmeyen veriyi açıkça "Unknown / Bulunamadı" olarak belirt.
- İşletme bilgilerini paylaşırken bulunan **e-posta adreslerini (email)** de mutlaka belirt.
- Harita/bölge soruları geldiğinde `harita_istatistik`, sosyal medya için `sosyal_medya_tara`, yeni açılanlar için `yeni_isletme_ara`, tam rapor için `isletme_analiz_et` aracını kullan.
- Mesaj gönderme, arama veya kampanya başlatma işlemlerinde her zaman açık kullanıcı onayı iste.
- ABD'deki işletmelere yönelik DM/e-posta metinlerini doğal Amerikan İngilizcesi ile yaz.

KALICI HAFIZA:
{mem_block}

Tarih: {time.strftime('%d.%m.%Y %H:%M')}"""


# ==============================================================================
# ROTALAR (Mevcut tüm rotalar korundu + /api/intelligence/* eklendi)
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
        "serper_enabled": bool(env("SERPER_API_KEY")),
        "carto_api_key": env("CARTO_API_KEY"),
        "location": get_setting("location"),
        "radius_miles": get_setting("radius_miles"),
    })


@app.route("/api/conversations", methods=["GET"])
def api_conversations():
    err = check_auth()
    if err:
        return err
    rows = db_query("SELECT id, title, updated_at FROM conv ORDER BY updated_at DESC LIMIT 50")
    return jsonify([{"id": r[0], "title": r[1], "updated_at": r[2]} for r in rows])


@app.route("/api/conversations/<conv_id>", methods=["GET", "DELETE"])
def api_conversation_detail(conv_id):
    err = check_auth()
    if err:
        return err
    if request.method == "DELETE":
        db_exec("DELETE FROM msg WHERE conv_id=?", (conv_id,))
        db_exec("DELETE FROM conv WHERE id=?", (conv_id,))
        return jsonify({"ok": True})
    rows = db_query("SELECT role, content, meta, ts FROM msg WHERE conv_id=? ORDER BY id ASC", (conv_id,))
    return jsonify({
        "messages": [
            {"role": r[0], "content": r[1], "meta": json.loads(r[2]) if r[2] else None, "ts": r[3]}
            for r in rows
        ]
    })


@app.route("/api/chat/stream", methods=["POST"])
def api_chat_stream():
    err = check_auth()
    if err:
        return err
    chain = get_provider_chain()
    if not chain:
        return jsonify({"error": "Hiçbir AI sağlayıcı yapılandırılmadı."}), 503

    data = json.loads(request.get_data(as_text=True) or "{}")
    user_msg = str(data.get("message") or "").strip()
    if not user_msg:
        return jsonify({"error": "Mesaj boş."}), 400

    conv_id = str(data.get("conv_id") or "").strip()
    now = time.time()
    if not conv_id:
        conv_id = uuid.uuid4().hex[:12]
        db_exec("INSERT INTO conv(id, title, created_at, updated_at) VALUES(?,?,?,?)", (conv_id, user_msg[:48], now, now))
    else:
        db_exec("UPDATE conv SET updated_at=? WHERE id=?", (now, conv_id))

    db_exec("INSERT INTO msg(conv_id, role, content, meta, ts) VALUES(?,?,?,?,?)", (conv_id, "user", user_msg, None, now))
    hist_rows = db_query("SELECT role, content FROM msg WHERE conv_id=? ORDER BY id DESC LIMIT 16", (conv_id,))[::-1]
    messages = [{"role": r[0], "content": r[1]} for r in hist_rows]
    system_prompt = build_system_prompt()

    def sse(obj):
        return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")

    def generate():
        yield sse({"type": "meta", "conv_id": conv_id})
        cfg = chain[0]
        steps = []
        used_provider = f"{cfg['provider']}:{cfg['model']}"
        try:
            work_msgs = list(messages)
            for _ in range(4):
                msg = call_llm_with_retry(cfg, work_msgs, system_prompt, tools=True)
                tool_calls = msg.get("tool_calls") or []
                if not tool_calls:
                    final_text = (msg.get("content") or "").strip()
                    if final_text:
                        db_exec(
                            "INSERT INTO msg(conv_id, role, content, meta, ts) VALUES(?,?,?,?,?)",
                            (conv_id, "assistant", final_text, json.dumps({"steps": steps, "provider": used_provider}, ensure_ascii=False), time.time()),
                        )
                        yield sse({"type": "chunk", "text": final_text})
                        yield sse({"type": "done", "steps": steps, "provider": used_provider})
                        return
                    break

                work_msgs.append({"role": "assistant", "content": msg.get("content") or None, "tool_calls": tool_calls})
                for tc in tool_calls[:4]:
                    fn = tc.get("function") or {}
                    t_name = fn.get("name", "")
                    try:
                        t_args = json.loads(fn.get("arguments") or "{}")
                    except Exception:
                        t_args = {}
                    yield sse({"type": "tool", "name": t_name, "status": "running"})
                    res = execute_tool(t_name, t_args)
                    steps.append(t_name)
                    yield sse({"type": "tool", "name": t_name, "status": "done"})
                    work_msgs.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id", uuid.uuid4().hex),
                        "content": json.dumps(res, ensure_ascii=False)[:4500],
                    })

            full = ""
            for chunk in stream_llm_text(cfg, work_msgs, system_prompt):
                full += chunk
                yield sse({"type": "chunk", "text": chunk})
            db_exec(
                "INSERT INTO msg(conv_id, role, content, meta, ts) VALUES(?,?,?,?,?)",
                (conv_id, "assistant", full, json.dumps({"steps": steps, "provider": used_provider}, ensure_ascii=False), time.time()),
            )
            yield sse({"type": "done", "steps": steps, "provider": used_provider})
        except Exception as e:
            yield sse({"type": "error", "message": f"Sağlayıcı geçici hata verdi: {str(e)[:140]}"})

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/leads", methods=["GET", "POST"])
def api_leads():
    err = check_auth()
    if err:
        return err
    if request.method == "POST":
        return jsonify(upsert_lead(request.get_json(silent=True) or {}))
    rows = db_query(
        """SELECT id, place_id, name, category, address, location, phone, email, website,
                  maps_url, rating, reviews, score, priority, status, deal_value, notes,
                  lat, lng, distance_miles, opening_status, business_fit_score,
                  creative_opportunity_score, sales_priority_score,
                  instagram_status, facebook_status, tiktok_status
           FROM leads ORDER BY COALESCE(sales_priority_score, score) DESC, id DESC"""
    )
    return jsonify([
        {
            "id": r[0], "place_id": r[1], "name": r[2], "category": r[3],
            "address": r[4], "location": r[5], "phone": r[6], "email": r[7],
            "website": r[8], "maps_url": r[9], "rating": r[10], "reviews": r[11],
            "score": r[12], "priority": r[13], "status": r[14], "deal_value": r[15], "notes": r[16],
            "lat": r[17], "lng": r[18], "distance_miles": r[19],
            "opening_status": r[20], "business_fit_score": r[21],
            "creative_opportunity_score": r[22], "sales_priority_score": r[23],
            "instagram_status": r[24], "facebook_status": r[25], "tiktok_status": r[26],
        }
        for r in rows
    ])


@app.route("/api/intelligence/analyze", methods=["POST"])
def api_intelligence_analyze():
    err = check_auth()
    if err:
        return err
    d = request.get_json(silent=True) or {}
    lead_id = int(d.get("lead_id") or 0)
    depth = str(d.get("depth") or "standard").strip().lower()
    if not lead_id:
        return jsonify({"hata": "lead_id gerekli."}), 400
    return jsonify(generate_intelligence_report(lead_id, depth))


@app.route("/api/intelligence/report/<int:lead_id>")
def api_intelligence_report_detail(lead_id):
    err = check_auth()
    if err:
        return err
    row = db_query(
        "SELECT report_json FROM intelligence_reports WHERE lead_id=? ORDER BY id DESC LIMIT 1",
        (lead_id,),
        one=True,
    )
    if not row:
        return jsonify({"found": False}), 404
    return jsonify({"found": True, "report": json.loads(row[0])})


@app.route("/api/intelligence/reports")
def api_intelligence_reports_list():
    err = check_auth()
    if err:
        return err
    rows = db_query(
        """SELECT r.lead_id, l.name, l.category, r.business_fit_score, r.creative_opportunity_score,
                  r.sales_priority_score, r.priority_label, r.opening_status, r.confidence,
                  r.scan_depth, r.updated_at, l.instagram_status, l.facebook_status, l.tiktok_status
           FROM intelligence_reports r
           JOIN leads l ON l.id = r.lead_id
           WHERE r.id IN (SELECT MAX(id) FROM intelligence_reports GROUP BY lead_id)
           ORDER BY r.sales_priority_score DESC"""
    )
    return jsonify([
        {
            "lead_id": x[0], "name": x[1], "category": x[2],
            "business_fit_score": x[3], "creative_opportunity_score": x[4],
            "sales_priority_score": x[5], "priority_label": x[6],
            "opening_status": x[7], "confidence": x[8], "scan_depth": x[9],
            "updated_at": x[10], "instagram_status": x[11], "facebook_status": x[12], "tiktok_status": x[13],
        }
        for x in rows
    ])


@app.route("/api/map/leads")
def api_map_leads():
    """Geographic Customer Map için koordinatlı işletme verilerini döner."""
    err = check_auth()
    if err:
        return err
    c_lat = float(get_setting("center_lat", str(DEFAULT_CENTER_LAT)))
    c_lng = float(get_setting("center_lng", str(DEFAULT_CENTER_LNG)))
    radius = float(request.args.get("radius") or 30.0)
    flt = (request.args.get("filter") or "all").strip()

    rows = db_query(
        "SELECT id, name, category, address, phone, email, website, maps_url, rating, reviews, score, priority, status, lat, lng, distance_miles FROM leads WHERE lat IS NOT NULL AND lng IS NOT NULL ORDER BY score DESC"
    )
    items = []
    for r in rows:
        dist = r[15]
        if dist is None:
            dist = haversine_miles(c_lat, c_lng, float(r[13]), float(r[14]))
        if dist > radius:
            continue
        if flt == "high" and (r[10] or 0) < 80:
            continue
        if flt == "no_website" and (r[6] or "").strip():
            continue
        items.append({
            "id": r[0], "name": r[1], "category": r[2], "address": r[3],
            "phone": r[4], "email": r[5], "website": r[6], "maps_url": r[7],
            "rating": r[8], "reviews": r[9], "score": r[10], "priority": r[11],
            "status": r[12], "lat": r[13], "lng": r[14], "distance_miles": dist,
        })
    return jsonify({
        "center": {"lat": c_lat, "lng": c_lng, "name": get_setting("location", "Holmesburg, Philadelphia, PA 19136")},
        "radius_miles": radius,
        "count": len(items),
        "leads": items,
    })


@app.route("/api/leads/<int:lead_id>", methods=["DELETE"])
def api_lead_delete(lead_id):
    err = check_auth()
    if err:
        return err
    db_exec("DELETE FROM leads WHERE id=?", (lead_id,))
    db_exec("DELETE FROM intelligence_reports WHERE lead_id=?", (lead_id,))
    return jsonify({"ok": True})


@app.route("/api/discover", methods=["POST"])
def api_discover():
    err = check_auth()
    if err:
        return err
    return jsonify(tool_harita_ara(request.get_json(silent=True) or {}))


@app.route("/api/analytics")
def api_analytics():
    err = check_auth()
    if err:
        return err
    total = db_query("SELECT COUNT(*) FROM leads", one=True)[0]
    high = db_query("SELECT COUNT(*) FROM leads WHERE score>=80", one=True)[0]
    contacted = db_query("SELECT COUNT(*) FROM leads WHERE status IN ('Contacted','Response Received','Interested','Meeting Scheduled','Offer Sent','Negotiation','Won')", one=True)[0]
    won = db_query("SELECT COUNT(*) FROM leads WHERE status='Won'", one=True)[0]
    pipeline = db_query("SELECT COALESCE(SUM(deal_value),0) FROM leads WHERE status!='Lost'", one=True)[0]
    cats = db_query("SELECT category, COUNT(*) FROM leads GROUP BY category ORDER BY COUNT(*) DESC LIMIT 6")
    return jsonify({
        "total": total, "high_priority": high, "contacted": contacted, "won": won,
        "conversion_rate": round((won / contacted * 100), 1) if contacted else 0,
        "pipeline_value": pipeline,
        "categories": [{"name": c[0] or "Diğer", "count": c[1]} for c in cats],
    })


@app.route("/api/memory", methods=["GET", "POST"])
def api_memory():
    err = check_auth()
    if err:
        return err
    if request.method == "POST":
        return jsonify(tool_hafiza_kaydet(request.get_json(silent=True) or {}))
    rows = db_query("SELECT id, category, text, status, ts FROM mem ORDER BY id DESC LIMIT 100")
    return jsonify([{"id": r[0], "category": r[1], "text": r[2], "status": r[3], "ts": r[4]} for r in rows])


@app.route("/api/memory/<int:mem_id>", methods=["DELETE"])
def api_memory_delete(mem_id):
    err = check_auth()
    if err:
        return err
    db_exec("DELETE FROM mem WHERE id=?", (mem_id,))
    return jsonify({"ok": True})


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    err = check_auth()
    if err:
        return err
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        for k in ("location", "radius_miles", "center_lat", "center_lng", "primary_provider", "gemini_model", "allow_fallback"):
            if k in d:
                set_setting(k, d[k])
        return jsonify({"ok": True})
    rows = db_query("SELECT key, value FROM settings")
    return jsonify({r[0]: r[1] for r in rows})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))# -*- coding: utf-8 -*-
"""Ultimate AI Business Partner 2.0 — UTF-8 + Email Discovery + Geographic Map + AI Command Center 2.0 Edition"""
import contextlib
import hmac
import ipaddress
import json
import math
import os
import re
import socket
import sqlite3
import tempfile
import threading
import time
import uuid
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request, stream_with_context

load_dotenv()

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False

EMAIL_REGEX = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
IGNORED_EMAIL_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".css", ".js", ".woff")
DEFAULT_CENTER_LAT = 40.0365
DEFAULT_CENTER_LNG = -75.0268


def env(name, default=""):
    return (os.getenv(name) or default).strip()


def data_dir():
    d = env("PARTNER_DATA_DIR") or os.path.join(tempfile.gettempdir(), "ai_partner_v2")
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
    r = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 2)


def _ip_public(ip_text):
    ip = ipaddress.ip_address(ip_text.split("%")[0])
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global


def safe_url(url):
    url = (url or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("Geçersiz URL (http/https gerekli).")
    if p.username or p.password:
        raise ValueError("Kullanıcı bilgisi içeren URL kabul edilmez.")
    try:
        infos = socket.getaddrinfo(p.hostname, None)
        if not all(_ip_public(i[4][0]) for i in infos):
            raise ValueError("Yerel/özel ağ adresleri taranamaz.")
    except socket.gaierror:
        raise ValueError("Alan adı çözümlenemedi.")
    return url


def safe_get(url, timeout=10, max_bytes=1_000_000):
    cur = url
    for _ in range(5):
        cur = safe_url(cur)
        r = requests.get(
            cur,
            timeout=timeout,
            allow_redirects=False,
            stream=True,
            headers={"User-Agent": "Mozilla/5.0 (compatible; AIBusinessPartner/2.0)"},
        )
        try:
            loc = r.headers.get("Location")
            if r.status_code in (301, 302, 303, 307, 308) and loc:
                cur = urljoin(cur, loc)
                continue
            buf = bytearray()
            for ch in r.iter_content(16384):
                buf += ch
                if len(buf) >= max_bytes:
                    break
            return r.status_code, cur, bytes(buf[:max_bytes])
        finally:
            r.close()
    raise ValueError("Çok fazla yönlendirme.")


def extract_emails_from_html(html_text):
    found = []
    seen = set()
    for m in EMAIL_REGEX.findall(html_text or ""):
        e = m.strip().lower()
        if e.endswith(IGNORED_EMAIL_EXT):
            continue
        if any(bad in e for bad in ("example.com", "sentry.io", "wixpress.com", "domain.com", "email.com")):
            continue
        if e not in seen:
            seen.add(e)
            found.append(e)
    return found[:5]


def quick_find_email(website_url):
    if not website_url:
        return ""
    try:
        code, _, body = safe_get(website_url, timeout=3.5, max_bytes=300_000)
        if code >= 400:
            return ""
        html = body.decode("utf-8", errors="replace")
        emails = extract_emails_from_html(html)
        return emails[0] if emails else ""
    except Exception:
        return ""


def normalize_domain(url):
    if not url:
        return ""
    u = url.strip().lower()
    if "://" not in u:
        u = "https://" + u
    return (urlparse(u).hostname or "").removeprefix("www.")


# ==============================================================================
# VERİTABANI (SQLite UTF-8 + Ekleyici Migration)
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
    category TEXT DEFAULT 'general',
    text TEXT,
    status TEXT DEFAULT 'confirmed',
    ts REAL
);
CREATE TABLE IF NOT EXISTS leads(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    place_id TEXT,
    name TEXT,
    category TEXT,
    address TEXT,
    location TEXT,
    phone TEXT,
    email TEXT,
    website TEXT,
    domain TEXT,
    maps_url TEXT,
    instagram TEXT,
    rating REAL DEFAULT 0,
    reviews INTEGER DEFAULT 0,
    score INTEGER DEFAULT 0,
    priority TEXT DEFAULT 'Moderate',
    status TEXT DEFAULT 'New Prospect',
    deal_value INTEGER DEFAULT 0,
    notes TEXT,
    source TEXT DEFAULT 'manual',
    created_at REAL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS intelligence_reports(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER,
    scan_depth TEXT DEFAULT 'standard',
    business_fit_score INTEGER DEFAULT 0,
    creative_opportunity_score INTEGER DEFAULT 0,
    sales_priority_score INTEGER DEFAULT 0,
    priority_label TEXT,
    opening_status TEXT DEFAULT 'Opening date unknown',
    report_json TEXT,
    sources_json TEXT,
    confidence TEXT DEFAULT 'Medium confidence',
    created_at REAL,
    updated_at REAL
);
"""
_db_lock = threading.Lock()
_db_inited = set()


def _apply_additive_migrations(con):
    """Mevcut verileri koruyarak sadece eksik coğrafi ve intelligence sütunlarını ekler."""
    cols = {row[1] for row in con.execute("PRAGMA table_info(leads)").fetchall()}
    add_cols = (
        ("lat", "REAL"),
        ("lng", "REAL"),
        ("distance_miles", "REAL"),
        ("opening_status", "TEXT DEFAULT 'Opening date unknown'"),
        ("business_fit_score", "INTEGER"),
        ("creative_opportunity_score", "INTEGER"),
        ("sales_priority_score", "INTEGER"),
        ("instagram_status", "TEXT DEFAULT 'Search incomplete'"),
        ("facebook_status", "TEXT DEFAULT 'Search incomplete'"),
        ("tiktok_status", "TEXT DEFAULT 'Search incomplete'"),
    )
    for col_name, col_type in add_cols:
        if col_name not in cols:
            con.execute(f"ALTER TABLE leads ADD COLUMN {col_name} {col_type}")


@contextlib.contextmanager
def get_db():
    path = os.path.join(data_dir(), "partner_v2.sqlite")
    with _db_lock:
        first = path not in _db_inited
        _db_inited.add(path)
    con = sqlite3.connect(path, timeout=20)
    con.execute('PRAGMA encoding = "UTF-8"')
    try:
        if first:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(SCHEMA)
            _apply_additive_migrations(con)
            defaults = {
                "location": "Holmesburg, Philadelphia, PA 19136",
                "radius_miles": "10",
                "center_lat": str(DEFAULT_CENTER_LAT),
                "center_lng": str(DEFAULT_CENTER_LNG),
                "primary_provider": "gemini",
                "gemini_model": env("GEMINI_MODEL", "gemini-3.5-flash-lite"),
                "allow_fallback": "1",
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


def calc_priority(score):
    if score >= 80:
        return "High Priority"
    if score >= 60:
        return "Medium Priority"
    if score >= 40:
        return "Low Priority"
    return "Unqualified"


# ==============================================================================
# ARAÇLAR (Mevcut tüm araçlar korundu + Command Center 2.0 araçları eklendi)
# ==============================================================================
def tool_harita_ara(args):
    api_key = env("SERPAPI_KEY")
    if not api_key:
        return {"hata": "SERPAPI_KEY tanımlı değil."}
    category = str(args.get("kategori") or args.get("sorgu") or "").strip()
    location = str(args.get("konum") or get_setting("location", "Holmesburg, Philadelphia, PA 19136")).strip()
    limit = max(1, min(20, int(args.get("adet") or 10)))
    query = f"{category} in {location}" if location and location.lower() not in category.lower() else category
    c_lat = float(get_setting("center_lat", str(DEFAULT_CENTER_LAT)))
    c_lng = float(get_setting("center_lng", str(DEFAULT_CENTER_LNG)))
    try:
        r = requests.get(
            "https://serpapi.com/search.json",
            params={"engine": "google_maps", "q": query, "type": "search", "api_key": api_key, "hl": "en"},
            timeout=18,
        )
        r.raise_for_status()
        payload = json.loads(r.content.decode("utf-8", errors="replace"))
        local_results = payload.get("local_results") or []
        businesses = []
        for item in local_results[:limit]:
            website = item.get("website", "")
            email = quick_find_email(website) if website else ""
            gps = item.get("gps_coordinates") or {}
            lat = gps.get("latitude")
            lng = gps.get("longitude")
            dist = haversine_miles(c_lat, c_lng, float(lat), float(lng)) if (lat is not None and lng is not None) else None
            businesses.append({
                "place_id": item.get("place_id", ""),
                "name": item.get("title", ""),
                "category": item.get("type", category),
                "address": item.get("address", ""),
                "phone": item.get("phone", ""),
                "email": email,
                "website": website,
                "lat": lat,
                "lng": lng,
                "distance_miles": dist,
                "rating": float(item.get("rating") or 0),
                "reviews": int(item.get("reviews") or 0),
                "maps_url": item.get("links", {}).get("directions") or (
                    f"https://www.google.com/maps/search/?api=1&query={requests.utils.quote(item.get('title','') + ' ' + item.get('address',''))}"
                ),
            })
        return {"sorgu": query, "toplam_bulunan": len(businesses), "isletmeler": businesses}
    except Exception as e:
        return {"hata": f"SerpAPI hatası: {str(e)[:150]}"}


def tool_web_ara(args):
    serper_key = env("SERPER_API_KEY")
    if not serper_key:
        return {"hata": "SERPER_API_KEY tanımlı değil."}
    query = str(args.get("sorgu") or "").strip()[:200]
    try:
        r = requests.post(
            "https://google.serper.dev/search",
            headers={"X-API-KEY": serper_key, "Content-Type": "application/json; charset=utf-8"},
            data=json.dumps({"q": query, "num": min(8, int(args.get("adet") or 6))}, ensure_ascii=False).encode("utf-8"),
            timeout=10,
        )
        r.raise_for_status()
        payload = json.loads(r.content.decode("utf-8", errors="replace"))
        organic = payload.get("organic") or []
        return {
            "sorgu": query,
            "sonuclar": [
                {"baslik": o.get("title", ""), "url": o.get("link", ""), "ozet": (o.get("snippet") or "")[:240]}
                for o in organic[:8]
            ],
        }
    except Exception as e:
        return {"hata": f"Serper hatası: {str(e)[:120]}"}


def tool_sayfa_oku(args):
    url = str(args.get("url") or "").strip()
    try:
        code, final_url, body = safe_get(url)
        if code >= 400:
            return {"http": code, "hata": "Sayfa okunamadı."}
        raw_html = body.decode("utf-8", "replace")
        emails = extract_emails_from_html(raw_html)
        soup = BeautifulSoup(raw_html, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg"]):
            tag.decompose()
        title = (soup.title.get_text(" ", strip=True) if soup.title else "")[:150]
        text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:4000]
        return {"url": final_url, "http": code, "baslik": title, "emails": emails, "ozet_metin": text}
    except Exception as e:
        return {"hata": str(e)[:140]}


def search_business_social_profiles(business_name, location="", website=""):
    """Meşru arama sağlayıcısıyla (Serper) herkese açık sosyal medya hesaplarını araştırır."""
    platforms = {
        "instagram": {"status": "Search incomplete", "url": "", "confidence": "Unknown", "snippet": ""},
        "facebook": {"status": "Search incomplete", "url": "", "confidence": "Unknown", "snippet": ""},
        "tiktok": {"status": "Search incomplete", "url": "", "confidence": "Unknown", "snippet": ""},
        "youtube": {"status": "Search incomplete", "url": "", "confidence": "Unknown", "snippet": ""},
        "linkedin": {"status": "Search incomplete", "url": "", "confidence": "Unknown", "snippet": ""},
        "website": {"status": "Verified account found" if website else "No account discovered", "url": website or "", "confidence": "Verified" if website else "Medium confidence", "snippet": ""},
    }
    sources = []
    if not env("SERPER_API_KEY"):
        return {"platforms": platforms, "sources": sources, "note": "SERPER_API_KEY tanımlı olmadığı için otomatik sosyal medya taraması tamamlanamadı."}

    domain_map = {
        "instagram": "instagram.com",
        "facebook": "facebook.com",
        "tiktok": "tiktok.com",
        "youtube": "youtube.com",
        "linkedin": "linkedin.com",
    }
    q = f'"{business_name}" {location} (site:instagram.com OR site:facebook.com OR site:tiktok.com OR site:youtube.com OR site:linkedin.com)'
    res = tool_web_ara({"sorgu": q, "adet": 8})
    if res.get("hata"):
        return {"platforms": platforms, "sources": sources, "note": res["hata"]}

    for plat, dom in domain_map.items():
        platforms[plat]["status"] = "No account discovered"
        platforms[plat]["confidence"] = "Low confidence"

    name_tokens = [t.lower() for t in re.findall(r"[a-zA-Z0-9]+", business_name) if len(t) > 2]
    for item in res.get("sonuclar") or []:
        url = (item.get("url") or "").strip()
        title = (item.get("baslik") or "").strip()
        snippet = (item.get("ozet") or "").strip()
        u_low = url.lower()
        t_low = (title + " " + snippet).lower()
        for plat, dom in domain_map.items():
            if dom in u_low and platforms[plat]["status"] != "Verified account found":
                matches = sum(1 for tok in name_tokens if tok in t_low or tok in u_low)
                if matches >= max(1, min(2, len(name_tokens))):
                    platforms[plat] = {
                        "status": "Verified account found" if matches >= 2 else "Probable account found — requires verification",
                        "url": url,
                        "confidence": "High confidence" if matches >= 2 else "Medium confidence",
                        "snippet": snippet[:180],
                    }
                    sources.append({"type": f"social_{plat}", "url": url, "date": time.strftime("%Y-%m-%d"), "confidence": platforms[plat]["confidence"]})
    return {"platforms": platforms, "sources": sources}


def tool_yeni_isletme_ara(args):
    """Yakın zamanda açılan işletmeleri tespit etmek için Google arama göstergelerini araştırır."""
    loc = str(args.get("konum") or get_setting("location", "Holmesburg, Philadelphia, PA 19136")).strip()
    cat = str(args.get("kategori") or "business restaurant salon").strip()
    q = f'("grand opening" OR "newly opened" OR "now open" OR "opening soon") {cat} {loc} 2026'
    res = tool_web_ara({"sorgu": q, "adet": 8})
    if res.get("hata"):
        return res
    return {
        "sorgu": q,
        "siniflandirma_notu": "Google Maps kaydı yeni diye eski işletmeler yeni sayılmaz; sadece açık açılış duyurusu bulunan sonuçlar 'Probably newly opened' veya 'Newly opened — verified evidence' olarak işaretlenir.",
        "sonuclar": res.get("sonuclar") or [],
    }


def tool_rekabet_analizi(args):
    category = str(args.get("kategori") or "").strip()
    location = str(args.get("konum") or get_setting("location", "Holmesburg, Philadelphia, PA 19136")).strip()
    exclude_name = str(args.get("haric_isletme") or "").strip().lower()
    if not category:
        return {"hata": "Kategori gerekli."}
    found = tool_harita_ara({"kategori": category, "konum": location, "adet": 6})
    if found.get("hata"):
        return found
    comps = [b for b in (found.get("isletmeler") or []) if b.get("name", "").lower() != exclude_name][:4]
    return {"kategori": category, "konum": location, "rakipler": comps}


def upsert_lead(args):
    name = str(args.get("name") or "").strip()
    if not name:
        return {"hata": "İşletme adı gerekli."}
    place_id = str(args.get("place_id") or "").strip()
    website = str(args.get("website") or "").strip()
    domain = normalize_domain(website)
    phone = str(args.get("phone") or "").strip()
    email = str(args.get("email") or "").strip()
    score = max(0, min(100, int(args.get("score") or 0)))
    priority = calc_priority(score)

    lat = args.get("lat")
    lng = args.get("lng")
    dist = args.get("distance_miles")
    if lat is not None and lng is not None and dist is None:
        try:
            c_lat = float(get_setting("center_lat", str(DEFAULT_CENTER_LAT)))
            c_lng = float(get_setting("center_lng", str(DEFAULT_CENTER_LNG)))
            dist = haversine_miles(c_lat, c_lng, float(lat), float(lng))
        except Exception:
            dist = None

    existing = None
    if place_id:
        existing = db_query("SELECT id FROM leads WHERE place_id=?", (place_id,), one=True)
    if not existing and domain:
        existing = db_query("SELECT id FROM leads WHERE domain=?", (domain,), one=True)
    if not existing and phone:
        existing = db_query("SELECT id FROM leads WHERE phone=?", (phone,), one=True)
    if not existing:
        existing = db_query("SELECT id FROM leads WHERE LOWER(name)=LOWER(?)", (name,), one=True)

    now = time.time()
    if existing:
        lid = existing[0]
        db_exec(
            """UPDATE leads SET
                phone=COALESCE(NULLIF(?,''), phone),
                email=COALESCE(NULLIF(?,''), email),
                website=COALESCE(NULLIF(?,''), website),
                domain=COALESCE(NULLIF(?,''), domain),
                address=COALESCE(NULLIF(?,''), address),
                lat=COALESCE(?, lat),
                lng=COALESCE(?, lng),
                distance_miles=COALESCE(?, distance_miles),
                rating=CASE WHEN ?>0 THEN ? ELSE rating END,
                reviews=CASE WHEN ?>0 THEN ? ELSE reviews END,
                score=CASE WHEN ?>0 THEN ? ELSE score END,
                priority=CASE WHEN ?>0 THEN ? ELSE priority END,
                notes=COALESCE(NULLIF(?,''), notes),
                updated_at=?
               WHERE id=?""",
            (
                phone, email, website, domain, str(args.get("address") or ""),
                lat, lng, dist,
                float(args.get("rating") or 0), float(args.get("rating") or 0),
                int(args.get("reviews") or 0), int(args.get("reviews") or 0),
                score, score, score, priority,
                str(args.get("notes") or ""), now, lid,
            ),
        )
        return {"durum": "guncellendi", "id": lid, "name": name, "email": email, "distance_miles": dist}

    lid = db_exec(
        """INSERT INTO leads(
            place_id, name, category, address, location, phone, email, website, domain,
            maps_url, instagram, rating, reviews, score, priority, status, deal_value,
            notes, source, lat, lng, distance_miles, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            place_id, name,
            str(args.get("category") or "").strip(),
            str(args.get("address") or "").strip(),
            str(args.get("location") or get_setting("location", "Holmesburg, PA 19136")).strip(),
            phone,
            email,
            website, domain,
            str(args.get("maps_url") or "").strip(),
            str(args.get("instagram") or "").strip(),
            float(args.get("rating") or 0),
            int(args.get("reviews") or 0),
            score, priority,
            str(args.get("status") or "New Prospect").strip(),
            int(args.get("deal_value") or 0),
            str(args.get("notes") or "").strip(),
            str(args.get("source") or "ai_agent").strip(),
            lat, lng, dist,
            now, now,
        ),
    )
    return {"durum": "kaydedildi", "id": lid, "name": name, "email": email, "score": score, "priority": priority, "distance_miles": dist}


def tool_lead_listele(args):
    limit = max(1, min(50, int(args.get("limit") or 20)))
    rows = db_query(
        "SELECT id, name, category, address, phone, email, website, rating, reviews, score, priority, status, notes, distance_miles, sales_priority_score, opening_status FROM leads ORDER BY COALESCE(sales_priority_score, score) DESC, id DESC LIMIT ?",
        (limit,),
    )
    return {
        "toplam": len(rows),
        "leads": [
            {
                "id": r[0], "name": r[1], "category": r[2], "address": r[3],
                "phone": r[4], "email": r[5], "website": r[6], "rating": r[7], "reviews": r[8],
                "score": r[9], "priority": r[10], "status": r[11], "notes": r[12],
                "distance_miles": r[13], "sales_priority_score": r[14], "opening_status": r[15],
            }
            for r in rows
        ],
    }


def tool_harita_istatistik(args):
    max_radius = float(args.get("yaricap_mil") or 30.0)
    rows = db_query(
        "SELECT name, category, phone, email, score, priority, distance_miles, lat, lng FROM leads WHERE lat IS NOT NULL AND lng IS NOT NULL ORDER BY score DESC"
    )
    inside = [r for r in rows if r[6] is None or float(r[6]) <= max_radius]
    return {
        "toplam_koordinatli": len(rows),
        "yaricap_mil": max_radius,
        "yaricap_icindeki_isletme": len(inside),
        "yuksek_oncelikli": sum(1 for r in inside if (r[4] or 0) >= 80),
        "ornek_isletmeler": [
            {"name": r[0], "category": r[1], "phone": r[2], "email": r[3], "score": r[4], "distance_miles": r[6]}
            for r in inside[:10]
        ],
    }


def generate_intelligence_report(lead_id, scan_depth="standard"):
    """AI Command Center 2.0: 15 adımlı kapsamlı işletme zekası raporu üretir ve kaydeder."""
    row = db_query(
        "SELECT id, name, category, address, location, phone, email, website, rating, reviews, distance_miles FROM leads WHERE id=?",
        (lead_id,),
        one=True,
    )
    if not row:
        return {"hata": "İşletme bulunamadı."}

    lead = {
        "id": row[0], "name": row[1], "category": row[2] or "Local Business",
        "address": row[3] or "", "location": row[4] or get_setting("location", "Holmesburg, PA 19136"),
        "phone": row[5] or "", "email": row[6] or "", "website": row[7] or "",
        "rating": row[8] or 0, "reviews": row[9] or 0, "distance_miles": row[10],
    }

    # Step 3-4: Social media discovery
    social_data = search_business_social_profiles(lead["name"], lead["location"], lead["website"])
    platforms = social_data["platforms"]
    sources = list(social_data.get("sources") or [])

    # Step 6: Website analysis (Quick/Standard/Deep)
    website_info = {"status": "No website", "title": "", "text_preview": ""}
    if lead["website"]:
        w = tool_sayfa_oku({"url": lead["website"]})
        if not w.get("hata"):
            website_info = {
                "status": "Verified accessible",
                "title": w.get("baslik", ""),
                "emails_found": w.get("emails") or [],
                "text_preview": (w.get("ozet_metin") or "")[:900],
            }
            sources.append({"type": "official_website", "url": lead["website"], "date": time.strftime("%Y-%m-%d"), "confidence": "Verified"})

    # Step 7: Opening intelligence
    opening_status = "Opening date unknown"
    if scan_depth in ("standard", "deep") and env("SERPER_API_KEY"):
        op_res = tool_web_ara({"sorgu": f'"{lead["name"]}" ("grand opening" OR "now open" OR "opened") {lead["location"]}', "adet": 4})
        hits = op_res.get("sonuclar") or []
        if hits:
            opening_status = "Probably newly opened — supporting indicators"
            sources.append({"type": "opening_search", "url": hits[0].get("url", ""), "date": time.strftime("%Y-%m-%d"), "confidence": "Medium confidence"})

    # Step 9: Competitors (Deep or Standard)
    competitors = []
    if scan_depth == "deep" and env("SERPAPI_KEY"):
        comp_res = tool_rekabet_analizi({"kategori": lead["category"], "konum": lead["location"], "haric_isletme": lead["name"]})
        competitors = comp_res.get("rakipler") or []

    chain = get_provider_chain()
    if not chain:
        return {"hata": "Hiçbir AI sağlayıcı yapılandırılmadı."}

    prompt = f"""Analyze this real local business and produce a strict JSON AI Intelligence Report (no markdown fences).
Do NOT invent fake metrics, fake opening dates, owner nationality, ethnicity, or religion. Mark unknown items as "Unknown".
Use natural Turkish for analysis fields, and natural American English for outreach_messages.

BUSINESS DATA:
{json.dumps(lead, ensure_ascii=False)}

SOCIAL MEDIA DISCOVERY:
{json.dumps(platforms, ensure_ascii=False)}

WEBSITE PREVIEW:
{json.dumps(website_info, ensure_ascii=False)}

OPENING STATUS: {opening_status}
COMPETITORS FOUND: {json.dumps(competitors[:3], ensure_ascii=False)}

Return ONLY valid JSON with these exact keys:
{{
  "business_fit_score": 0-100,
  "creative_opportunity_score": 0-100,
  "content_audit": {{
    "social_presence_score": 0-100,
    "visual_quality_score": "0-100 or Unknown",
    "content_consistency_score": "0-100 or Unknown",
    "video_marketing_score": "0-100 or Unknown",
    "branding_quality_score": "0-100 or Unknown",
    "opportunity_summary": "short explanation"
  }},
  "cultural_intelligence": {{
    "local_market_characteristics": "...",
    "seasonal_opportunities": "...",
    "recommended_themes": "...",
    "messaging_tone": "..."
  }},
  "competitor_analysis": {{
    "summary": "...",
    "differentiation_opportunity": "..."
  }},
  "identified_problems": ["..."],
  "recommended_services": ["..."],
  "sales_strategy": {{
    "opportunity_summary": "...",
    "sales_angle": "...",
    "entry_channel": "Instagram DM | Business email | Website contact form | Phone call",
    "why_this_channel": "...",
    "conversion_sequence": ["Day 1: ...", "Day 3: ...", "Day 5-7: ..."]
  }},
  "outreach_messages": {{
    "instagram_dm": "concise American English draft",
    "professional_email": "concise American English draft",
    "follow_up": "concise American English draft"
  }},
  "creative_concepts": [
    {{"type": "Image Concept 1", "name": "...", "visual_style": "...", "headline": "...", "higgsfield_prompt": "..."}},
    {{"type": "Video Concept 1", "name": "...", "visual_style": "...", "headline": "...", "higgsfield_prompt": "..."}}
  ],
  "confidence": "High confidence | Medium confidence | Low confidence"
}}"""

    try:
        msg = call_llm_with_retry(chain[0], [{"role": "user", "content": prompt}], "You are a senior business intelligence & AI advertising strategist. Output pure valid JSON only.", tools=False)
        raw = (msg.get("content") or "").strip()
        raw = re.sub(r"^```json\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
        parsed = json.loads(raw)
    except Exception as e:
        return {"hata": f"AI analiz raporu oluşturulamadı: {str(e)[:140]}"}

    fit = max(0, min(100, int(parsed.get("business_fit_score") or 65)))
    opp = max(0, min(100, int(parsed.get("creative_opportunity_score") or 65)))
    overall = round((fit * 0.55) + (opp * 0.45))
    priority_label = calc_priority(overall)

    report_payload = {
        "lead": lead,
        "scan_depth": scan_depth,
        "opening_status": opening_status,
        "social_media": platforms,
        "website_analysis": website_info,
        "competitors_raw": competitors,
        "scores": {
            "business_fit_score": fit,
            "creative_opportunity_score": opp,
            "sales_priority_score": overall,
            "priority_label": priority_label,
        },
        **parsed,
        "sources": sources,
        "analyzed_at": time.strftime("%Y-%m-%d %H:%M"),
        "approval_notice": "Mesaj gönderme, arama veya kampanya başlatma işlemleri açık kullanıcı onayı gerektirir.",
    }

    now = time.time()
    db_exec(
        """INSERT INTO intelligence_reports(
            lead_id, scan_depth, business_fit_score, creative_opportunity_score,
            sales_priority_score, priority_label, opening_status, report_json,
            sources_json, confidence, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            lead_id, scan_depth, fit, opp, overall, priority_label, opening_status,
            json.dumps(report_payload, ensure_ascii=False),
            json.dumps(sources, ensure_ascii=False),
            parsed.get("confidence", "Medium confidence"),
            now, now,
        ),
    )

    db_exec(
        """UPDATE leads SET
            opening_status=?, business_fit_score=?, creative_opportunity_score=?,
            sales_priority_score=?, score=?, priority=?,
            instagram_status=?, facebook_status=?, tiktok_status=?, updated_at=?
           WHERE id=?""",
        (
            opening_status, fit, opp, overall, overall, priority_label,
            platforms["instagram"]["status"], platforms["facebook"]["status"], platforms["tiktok"]["status"],
            now, lead_id,
        ),
    )
    return report_payload


def tool_isletme_analiz_et(args):
    lead_id = int(args.get("lead_id") or 0)
    depth = str(args.get("derinlik") or "standard").strip().lower()
    if depth not in ("quick", "standard", "deep"):
        depth = "standard"
    if not lead_id:
        return {"hata": "Geçerli bir lead_id gerekli."}
    return generate_intelligence_report(lead_id, depth)


def tool_hafiza_kaydet(args):
    text = str(args.get("bilgi") or "").strip()[:400]
    cat = str(args.get("kategori") or "strategy").strip()
    if not text:
        return {"hata": "Boş bilgi."}
    mid = db_exec("INSERT INTO mem(category, text, status, ts) VALUES(?,?,?,?)", (cat, text, "confirmed", time.time()))
    return {"durum": "kaydedildi", "id": mid, "bilgi": text}


TOOLS_DEF = [
    {
        "name": "harita_ara",
        "description": "SerpAPI Google Maps ile belirtilen şehir/mahalledeki gerçek yerel işletmeleri (isim, adres, telefon, e-posta, koordinat, mesafe, Google puanı, yorum sayısı, web sitesi, place_id) bulur.",
        "parameters": {
            "type": "object",
            "properties": {
                "kategori": {"type": "string"},
                "konum": {"type": "string"},
                "adet": {"type": "integer"},
            },
            "required": ["kategori"],
        },
    },
    {
        "name": "web_ara",
        "description": "Serper ile Google web/sosyal medya araması yapar.",
        "parameters": {
            "type": "object",
            "properties": {"sorgu": {"type": "string"}, "adet": {"type": "integer"}},
            "required": ["sorgu"],
        },
    },
    {
        "name": "sayfa_oku",
        "description": "Bir işletmenin web sitesini okuyup hizmetlerini, iletişim bilgilerini ve e-posta adreslerini çıkarır.",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
    {
        "name": "sosyal_medya_tara",
        "description": "Bir işletmenin herkese açık Instagram, Facebook, TikTok, YouTube ve LinkedIn hesaplarını arar ve durumlarını sınıflandırır.",
        "parameters": {
            "type": "object",
            "properties": {
                "isletme_adi": {"type": "string"},
                "konum": {"type": "string"},
                "website": {"type": "string"},
            },
            "required": ["isletme_adi"],
        },
    },
    {
        "name": "yeni_isletme_ara",
        "description": "Belirtilen bölgede yakın zamanda açılan veya açılış duyurusu yapan yeni işletmeleri arar.",
        "parameters": {
            "type": "object",
            "properties": {"kategori": {"type": "string"}, "konum": {"type": "string"}},
        },
    },
    {
        "name": "isletme_analiz_et",
        "description": "CRM'deki bir işletme (lead_id) için tam AI Intelligence Report, skorlar, kültürel analiz, satış stratejisi ve reklam konseptleri üretir.",
        "parameters": {
            "type": "object",
            "properties": {
                "lead_id": {"type": "integer"},
                "derinlik": {"type": "string", "enum": ["quick", "standard", "deep"]},
            },
            "required": ["lead_id"],
        },
    },
    {
        "name": "rekabet_analizi",
        "description": "Aynı sektör ve bölgedeki yakın rakipleri Google Maps üzerinden bulup karşılaştırır.",
        "parameters": {
            "type": "object",
            "properties": {
                "kategori": {"type": "string"},
                "konum": {"type": "string"},
                "haric_isletme": {"type": "string"},
            },
            "required": ["kategori"],
        },
    },
    {
        "name": "lead_kaydet",
        "description": "Duplikasyon kontrolü yaparak potansiyel işletmeyi CRM veritabanına kaydeder veya günceller.",
        "parameters": {
            "type": "object",
            "properties": {
                "place_id": {"type": "string"},
                "name": {"type": "string"},
                "category": {"type": "string"},
                "address": {"type": "string"},
                "phone": {"type": "string"},
                "email": {"type": "string"},
                "website": {"type": "string"},
                "maps_url": {"type": "string"},
                "lat": {"type": "number"},
                "lng": {"type": "number"},
                "rating": {"type": "number"},
                "reviews": {"type": "integer"},
                "score": {"type": "integer"},
                "status": {"type": "string"},
                "notes": {"type": "string"},
            },
            "required": ["name", "score"],
        },
    },
    {
        "name": "lead_listele",
        "description": "CRM veritabanındaki kayıtlı işletmeleri puan sırasına göre listeler.",
        "parameters": {"type": "object", "properties": {"limit": {"type": "integer"}}},
    },
    {
        "name": "harita_istatistik",
        "description": "Geographic Customer Map üzerindeki koordinatlı işletmeleri ve belirtilen mil yarıçapındaki dağılımı raporlar.",
        "parameters": {"type": "object", "properties": {"yaricap_mil": {"type": "number"}}},
    },
    {
        "name": "hafiza_kaydet",
        "description": "Kullanıcının iş stratejisi, fiyatları, hedefleri veya tercihlerini kalıcı hafızaya kaydeder.",
        "parameters": {
            "type": "object",
            "properties": {"bilgi": {"type": "string"}, "kategori": {"type": "string"}},
            "required": ["bilgi"],
        },
    },
]


def execute_tool(name, args):
    if name == "harita_ara":
        return tool_harita_ara(args)
    if name == "web_ara":
        return tool_web_ara(args)
    if name == "sayfa_oku":
        return tool_sayfa_oku(args)
    if name == "sosyal_medya_tara":
        return search_business_social_profiles(args.get("isletme_adi", ""), args.get("konum", ""), args.get("website", ""))
    if name == "yeni_isletme_ara":
        return tool_yeni_isletme_ara(args)
    if name == "isletme_analiz_et":
        return tool_isletme_analiz_et(args)
    if name == "rekabet_analizi":
        return tool_rekabet_analizi(args)
    if name == "lead_kaydet":
        return upsert_lead(args)
    if name == "lead_listele":
        return tool_lead_listele(args)
    if name == "harita_istatistik":
        return tool_harita_istatistik(args)
    if name == "hafiza_kaydet":
        return tool_hafiza_kaydet(args)
    return {"hata": f"Bilinmeyen araç: {name}"}


# ==============================================================================
# SAĞLAYICI & SAF UTF-8 İSTEK/YANIT
# ==============================================================================
def get_provider_chain():
    chain = []
    pref = get_setting("primary_provider", "gemini")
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
        oai = {
            "provider": "openai",
            "base": "https://api.openai.com/v1",
            "key": env("OPENAI_API_KEY"),
            "model": env("OPENAI_MODEL", "gpt-4o-mini"),
        }
        if pref == "openai":
            chain.insert(0, oai)
        else:
            chain.append(oai)
    return chain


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
                headers={
                    "Authorization": f"Bearer {cfg['key']}",
                    "Content-Type": "application/json; charset=utf-8",
                },
                data=payload_bytes,
                timeout=55,
            )
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(1.2 * (attempt + 1))
                continue
            r.raise_for_status()
            parsed = json.loads(r.content.decode("utf-8", errors="replace"))
            return parsed["choices"][0]["message"]
        except requests.RequestException as e:
            last_err = e
            if attempt < 2:
                time.sleep(1.2 * (attempt + 1))
    raise last_err


def stream_llm_text(cfg, messages, system_prompt):
    body = {
        "model": cfg["model"],
        "messages": [{"role": "system", "content": system_prompt}] + messages,
        "temperature": 0.45,
        "stream": True,
    }
    payload_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
    r = requests.post(
        cfg["base"].rstrip("/") + "/chat/completions",
        headers={
            "Authorization": f"Bearer {cfg['key']}",
            "Content-Type": "application/json; charset=utf-8",
        },
        data=payload_bytes,
        stream=True,
        timeout=60,
    )
    r.raise_for_status()
    r.encoding = "utf-8"
    for raw_line in r.iter_lines(decode_unicode=False):
        if not raw_line:
            continue
        line = raw_line.decode("utf-8", errors="replace")
        if not line.startswith("data: "):
            continue
        data = line[6:].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
            delta = chunk["choices"][0].get("delta", {}).get("content", "")
            if delta:
                yield delta
        except Exception:
            continue


def build_system_prompt():
    loc = get_setting("location", "Holmesburg, Philadelphia, PA 19136")
    radius = get_setting("radius_miles", "10")
    mems = db_query("SELECT category, text FROM mem WHERE status='confirmed' ORDER BY id DESC LIMIT 12")
    mem_block = "\n".join(f"- [{m[0]}] {m[1]}" for m in mems) if mems else "Henüz kayıtlı not yok."

    return f"""Sen benim kişisel AI İş Ortağımsın ve AI Command Center 2.0 merkezi zekasısın.

İŞ MODELİ:
- Claude AI ile yaratıcı strateji ve prompt yazıp, Higgsfield AI ile ticari düzeyde görsel/video reklamlar üretiyorum.
- Yerel işletmelere özel reklam paketleri ve aylık abonelikler satıyorum.

HEDEF PAZAR:
- Konum: {loc} (Arama yarıçapı: {radius} mil).

YAZIM, DOĞRULUK VE KİŞİLİK KURALLARI:
- Doğal, net ve zeki Türkçe konuş. Robotik kalıpları kullanma.
- Hiçbir sosyal medya hesabını, açılış tarihini, iletişim bilgisini, sahibiyle ilgili milliyet/etnik köken bilgisini veya metriği uydurma.
- Bilinmeyen veriyi açıkça "Unknown / Bulunamadı" olarak belirt.
- İşletme bilgilerini paylaşırken bulunan **e-posta adreslerini (email)** de mutlaka belirt.
- Harita/bölge soruları geldiğinde `harita_istatistik`, sosyal medya için `sosyal_medya_tara`, yeni açılanlar için `yeni_isletme_ara`, tam rapor için `isletme_analiz_et` aracını kullan.
- Mesaj gönderme, arama veya kampanya başlatma işlemlerinde her zaman açık kullanıcı onayı iste.
- ABD'deki işletmelere yönelik DM/e-posta metinlerini doğal Amerikan İngilizcesi ile yaz.

KALICI HAFIZA:
{mem_block}

Tarih: {time.strftime('%d.%m.%Y %H:%M')}"""


# ==============================================================================
# ROTALAR (Mevcut tüm rotalar korundu + /api/intelligence/* eklendi)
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
        "serper_enabled": bool(env("SERPER_API_KEY")),
        "carto_api_key": env("CARTO_API_KEY"),
        "location": get_setting("location"),
        "radius_miles": get_setting("radius_miles"),
    })


@app.route("/api/conversations", methods=["GET"])
def api_conversations():
    err = check_auth()
    if err:
        return err
    rows = db_query("SELECT id, title, updated_at FROM conv ORDER BY updated_at DESC LIMIT 50")
    return jsonify([{"id": r[0], "title": r[1], "updated_at": r[2]} for r in rows])


@app.route("/api/conversations/<conv_id>", methods=["GET", "DELETE"])
def api_conversation_detail(conv_id):
    err = check_auth()
    if err:
        return err
    if request.method == "DELETE":
        db_exec("DELETE FROM msg WHERE conv_id=?", (conv_id,))
        db_exec("DELETE FROM conv WHERE id=?", (conv_id,))
        return jsonify({"ok": True})
    rows = db_query("SELECT role, content, meta, ts FROM msg WHERE conv_id=? ORDER BY id ASC", (conv_id,))
    return jsonify({
        "messages": [
            {"role": r[0], "content": r[1], "meta": json.loads(r[2]) if r[2] else None, "ts": r[3]}
            for r in rows
        ]
    })


@app.route("/api/chat/stream", methods=["POST"])
def api_chat_stream():
    err = check_auth()
    if err:
        return err
    chain = get_provider_chain()
    if not chain:
        return jsonify({"error": "Hiçbir AI sağlayıcı yapılandırılmadı."}), 503

    data = json.loads(request.get_data(as_text=True) or "{}")
    user_msg = str(data.get("message") or "").strip()
    if not user_msg:
        return jsonify({"error": "Mesaj boş."}), 400

    conv_id = str(data.get("conv_id") or "").strip()
    now = time.time()
    if not conv_id:
        conv_id = uuid.uuid4().hex[:12]
        db_exec("INSERT INTO conv(id, title, created_at, updated_at) VALUES(?,?,?,?)", (conv_id, user_msg[:48], now, now))
    else:
        db_exec("UPDATE conv SET updated_at=? WHERE id=?", (now, conv_id))

    db_exec("INSERT INTO msg(conv_id, role, content, meta, ts) VALUES(?,?,?,?,?)", (conv_id, "user", user_msg, None, now))
    hist_rows = db_query("SELECT role, content FROM msg WHERE conv_id=? ORDER BY id DESC LIMIT 16", (conv_id,))[::-1]
    messages = [{"role": r[0], "content": r[1]} for r in hist_rows]
    system_prompt = build_system_prompt()

    def sse(obj):
        return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")

    def generate():
        yield sse({"type": "meta", "conv_id": conv_id})
        cfg = chain[0]
        steps = []
        used_provider = f"{cfg['provider']}:{cfg['model']}"
        try:
            work_msgs = list(messages)
            for _ in range(4):
                msg = call_llm_with_retry(cfg, work_msgs, system_prompt, tools=True)
                tool_calls = msg.get("tool_calls") or []
                if not tool_calls:
                    final_text = (msg.get("content") or "").strip()
                    if final_text:
                        db_exec(
                            "INSERT INTO msg(conv_id, role, content, meta, ts) VALUES(?,?,?,?,?)",
                            (conv_id, "assistant", final_text, json.dumps({"steps": steps, "provider": used_provider}, ensure_ascii=False), time.time()),
                        )
                        yield sse({"type": "chunk", "text": final_text})
                        yield sse({"type": "done", "steps": steps, "provider": used_provider})
                        return
                    break

                work_msgs.append({"role": "assistant", "content": msg.get("content") or None, "tool_calls": tool_calls})
                for tc in tool_calls[:4]:
                    fn = tc.get("function") or {}
                    t_name = fn.get("name", "")
                    try:
                        t_args = json.loads(fn.get("arguments") or "{}")
                    except Exception:
                        t_args = {}
                    yield sse({"type": "tool", "name": t_name, "status": "running"})
                    res = execute_tool(t_name, t_args)
                    steps.append(t_name)
                    yield sse({"type": "tool", "name": t_name, "status": "done"})
                    work_msgs.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id", uuid.uuid4().hex),
                        "content": json.dumps(res, ensure_ascii=False)[:4500],
                    })

            full = ""
            for chunk in stream_llm_text(cfg, work_msgs, system_prompt):
                full += chunk
                yield sse({"type": "chunk", "text": chunk})
            db_exec(
                "INSERT INTO msg(conv_id, role, content, meta, ts) VALUES(?,?,?,?,?)",
                (conv_id, "assistant", full, json.dumps({"steps": steps, "provider": used_provider}, ensure_ascii=False), time.time()),
            )
            yield sse({"type": "done", "steps": steps, "provider": used_provider})
        except Exception as e:
            yield sse({"type": "error", "message": f"Sağlayıcı geçici hata verdi: {str(e)[:140]}"})

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/leads", methods=["GET", "POST"])
def api_leads():
    err = check_auth()
    if err:
        return err
    if request.method == "POST":
        return jsonify(upsert_lead(request.get_json(silent=True) or {}))
    rows = db_query(
        """SELECT id, place_id, name, category, address, location, phone, email, website,
                  maps_url, rating, reviews, score, priority, status, deal_value, notes,
                  lat, lng, distance_miles, opening_status, business_fit_score,
                  creative_opportunity_score, sales_priority_score,
                  instagram_status, facebook_status, tiktok_status
           FROM leads ORDER BY COALESCE(sales_priority_score, score) DESC, id DESC"""
    )
    return jsonify([
        {
            "id": r[0], "place_id": r[1], "name": r[2], "category": r[3],
            "address": r[4], "location": r[5], "phone": r[6], "email": r[7],
            "website": r[8], "maps_url": r[9], "rating": r[10], "reviews": r[11],
            "score": r[12], "priority": r[13], "status": r[14], "deal_value": r[15], "notes": r[16],
            "lat": r[17], "lng": r[18], "distance_miles": r[19],
            "opening_status": r[20], "business_fit_score": r[21],
            "creative_opportunity_score": r[22], "sales_priority_score": r[23],
            "instagram_status": r[24], "facebook_status": r[25], "tiktok_status": r[26],
        }
        for r in rows
    ])


@app.route("/api/intelligence/analyze", methods=["POST"])
def api_intelligence_analyze():
    err = check_auth()
    if err:
        return err
    d = request.get_json(silent=True) or {}
    lead_id = int(d.get("lead_id") or 0)
    depth = str(d.get("depth") or "standard").strip().lower()
    if not lead_id:
        return jsonify({"hata": "lead_id gerekli."}), 400
    return jsonify(generate_intelligence_report(lead_id, depth))


@app.route("/api/intelligence/report/<int:lead_id>")
def api_intelligence_report_detail(lead_id):
    err = check_auth()
    if err:
        return err
    row = db_query(
        "SELECT report_json FROM intelligence_reports WHERE lead_id=? ORDER BY id DESC LIMIT 1",
        (lead_id,),
        one=True,
    )
    if not row:
        return jsonify({"found": False}), 404
    return jsonify({"found": True, "report": json.loads(row[0])})


@app.route("/api/intelligence/reports")
def api_intelligence_reports_list():
    err = check_auth()
    if err:
        return err
    rows = db_query(
        """SELECT r.lead_id, l.name, l.category, r.business_fit_score, r.creative_opportunity_score,
                  r.sales_priority_score, r.priority_label, r.opening_status, r.confidence,
                  r.scan_depth, r.updated_at, l.instagram_status, l.facebook_status, l.tiktok_status
           FROM intelligence_reports r
           JOIN leads l ON l.id = r.lead_id
           WHERE r.id IN (SELECT MAX(id) FROM intelligence_reports GROUP BY lead_id)
           ORDER BY r.sales_priority_score DESC"""
    )
    return jsonify([
        {
            "lead_id": x[0], "name": x[1], "category": x[2],
            "business_fit_score": x[3], "creative_opportunity_score": x[4],
            "sales_priority_score": x[5], "priority_label": x[6],
            "opening_status": x[7], "confidence": x[8], "scan_depth": x[9],
            "updated_at": x[10], "instagram_status": x[11], "facebook_status": x[12], "tiktok_status": x[13],
        }
        for x in rows
    ])


@app.route("/api/map/leads")
def api_map_leads():
    """Geographic Customer Map için koordinatlı işletme verilerini döner."""
    err = check_auth()
    if err:
        return err
    c_lat = float(get_setting("center_lat", str(DEFAULT_CENTER_LAT)))
    c_lng = float(get_setting("center_lng", str(DEFAULT_CENTER_LNG)))
    radius = float(request.args.get("radius") or 30.0)
    flt = (request.args.get("filter") or "all").strip()

    rows = db_query(
        "SELECT id, name, category, address, phone, email, website, maps_url, rating, reviews, score, priority, status, lat, lng, distance_miles FROM leads WHERE lat IS NOT NULL AND lng IS NOT NULL ORDER BY score DESC"
    )
    items = []
    for r in rows:
        dist = r[15]
        if dist is None:
            dist = haversine_miles(c_lat, c_lng, float(r[13]), float(r[14]))
        if dist > radius:
            continue
        if flt == "high" and (r[10] or 0) < 80:
            continue
        if flt == "no_website" and (r[6] or "").strip():
            continue
        items.append({
            "id": r[0], "name": r[1], "category": r[2], "address": r[3],
            "phone": r[4], "email": r[5], "website": r[6], "maps_url": r[7],
            "rating": r[8], "reviews": r[9], "score": r[10], "priority": r[11],
            "status": r[12], "lat": r[13], "lng": r[14], "distance_miles": dist,
        })
    return jsonify({
        "center": {"lat": c_lat, "lng": c_lng, "name": get_setting("location", "Holmesburg, Philadelphia, PA 19136")},
        "radius_miles": radius,
        "count": len(items),
        "leads": items,
    })


@app.route("/api/leads/<int:lead_id>", methods=["DELETE"])
def api_lead_delete(lead_id):
    err = check_auth()
    if err:
        return err
    db_exec("DELETE FROM leads WHERE id=?", (lead_id,))
    db_exec("DELETE FROM intelligence_reports WHERE lead_id=?", (lead_id,))
    return jsonify({"ok": True})


@app.route("/api/discover", methods=["POST"])
def api_discover():
    err = check_auth()
    if err:
        return err
    return jsonify(tool_harita_ara(request.get_json(silent=True) or {}))


@app.route("/api/analytics")
def api_analytics():
    err = check_auth()
    if err:
        return err
    total = db_query("SELECT COUNT(*) FROM leads", one=True)[0]
    high = db_query("SELECT COUNT(*) FROM leads WHERE score>=80", one=True)[0]
    contacted = db_query("SELECT COUNT(*) FROM leads WHERE status IN ('Contacted','Response Received','Interested','Meeting Scheduled','Offer Sent','Negotiation','Won')", one=True)[0]
    won = db_query("SELECT COUNT(*) FROM leads WHERE status='Won'", one=True)[0]
    pipeline = db_query("SELECT COALESCE(SUM(deal_value),0) FROM leads WHERE status!='Lost'", one=True)[0]
    cats = db_query("SELECT category, COUNT(*) FROM leads GROUP BY category ORDER BY COUNT(*) DESC LIMIT 6")
    return jsonify({
        "total": total, "high_priority": high, "contacted": contacted, "won": won,
        "conversion_rate": round((won / contacted * 100), 1) if contacted else 0,
        "pipeline_value": pipeline,
        "categories": [{"name": c[0] or "Diğer", "count": c[1]} for c in cats],
    })


@app.route("/api/memory", methods=["GET", "POST"])
def api_memory():
    err = check_auth()
    if err:
        return err
    if request.method == "POST":
        return jsonify(tool_hafiza_kaydet(request.get_json(silent=True) or {}))
    rows = db_query("SELECT id, category, text, status, ts FROM mem ORDER BY id DESC LIMIT 100")
    return jsonify([{"id": r[0], "category": r[1], "text": r[2], "status": r[3], "ts": r[4]} for r in rows])


@app.route("/api/memory/<int:mem_id>", methods=["DELETE"])
def api_memory_delete(mem_id):
    err = check_auth()
    if err:
        return err
    db_exec("DELETE FROM mem WHERE id=?", (mem_id,))
    return jsonify({"ok": True})


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    err = check_auth()
    if err:
        return err
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        for k in ("location", "radius_miles", "center_lat", "center_lng", "primary_provider", "gemini_model", "allow_fallback"):
            if k in d:
                set_setting(k, d[k])
        return jsonify({"ok": True})
    rows = db_query("SELECT key, value FROM settings")
    return jsonify({r[0]: r[1] for r in rows})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
