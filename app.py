# -*- coding: utf-8 -*-
"""AI Business Partner & Local Business Growth Intelligence — Holmesburg, PA (19136)"""
import contextlib
import hashlib
import hmac
import ipaddress
import json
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
from flask import Flask, jsonify, render_template, request

load_dotenv()

app = Flask(__name__)


# ==============================================================================
# AYARLAR & GÜVENLİK
# ==============================================================================
def env(name, default=""):
    return (os.getenv(name) or default).strip()


def data_dir():
    d = env("PARTNER_DATA_DIR") or os.path.join(tempfile.gettempdir(), "ai_partner_data")
    os.makedirs(d, exist_ok=True)
    return d


def access_token():
    return env("PARTNER_API_TOKEN") or env("MALT_AI_TOKEN")


def check_auth():
    tok = access_token()
    if not tok:
        return None
    provided = (request.headers.get("X-API-Token") or "").strip()
    if not hmac.compare_digest(provided.encode(), tok.encode()):
        return jsonify({"error": "Geçersiz veya eksik X-API-Token."}), 401
    return None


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
            headers={"User-Agent": "Mozilla/5.0 (compatible; AIBusinessPartner/1.0)"},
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


# ==============================================================================
# VERİTABANI (SQLite: Sohbet, Onaylı Hafıza, CRM Leads)
# ==============================================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS msg(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sid TEXT, role TEXT, content TEXT, ts REAL
);
CREATE TABLE IF NOT EXISTS mem(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sid TEXT, text TEXT, status TEXT, ts REAL
);
CREATE TABLE IF NOT EXISTS leads(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    category TEXT,
    location TEXT,
    website TEXT,
    instagram TEXT,
    phone TEXT,
    score INTEGER DEFAULT 0,
    status TEXT DEFAULT 'New Prospect',
    notes TEXT,
    created_at REAL
);
"""
_db_lock = threading.Lock()
_db_inited = set()


@contextlib.contextmanager
def get_db():
    path = os.path.join(data_dir(), "partner.sqlite")
    with _db_lock:
        first = path not in _db_inited
        _db_inited.add(path)
    con = sqlite3.connect(path, timeout=20)
    try:
        if first:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(SCHEMA)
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


# ==============================================================================
# ARAÇLAR (Yerel İşletme Arama, Sayfa Okuma, CRM Kayıt, Hafıza)
# ==============================================================================
def tool_web_ara(args):
    serper_key = env("SERPER_API_KEY")
    if not serper_key:
        return {"hata": "SERPER_API_KEY tanımlı değil. Render Environment Variables'a ekleyebilirsin."}
    query = str(args.get("sorgu") or "").strip()[:200]
    if not query:
        return {"hata": "Arama sorgusu boş."}
    try:
        r = requests.post(
            "https://google.serper.dev/search",
            headers={"X-API-KEY": serper_key, "Content-Type": "application/json"},
            json={"q": query, "num": min(8, int(args.get("adet") or 6))},
            timeout=10,
        )
        r.raise_for_status()
        organic = r.json().get("organic") or []
        return {
            "sorgu": query,
            "sonuclar": [
                {"baslik": o.get("title", ""), "url": o.get("link", ""), "ozet": (o.get("snippet") or "")[:240]}
                for o in organic[:8]
            ],
        }
    except Exception as e:
        return {"hata": f"Arama başarısız: {str(e)[:120]}"}


def tool_sayfa_oku(args):
    url = str(args.get("url") or "").strip()
    try:
        code, final_url, body = safe_get(url)
        if code >= 400:
            return {"http": code, "hata": "Sayfa okunamadı."}
        soup = BeautifulSoup(body.decode("utf-8", "replace"), "html.parser")
        for tag in soup(["script", "style", "noscript", "svg"]):
            tag.decompose()
        title = (soup.title.get_text(" ", strip=True) if soup.title else "")[:150]
        text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:4000]
        return {"url": final_url, "http": code, "baslik": title, "ozet_metin": text}
    except Exception as e:
        return {"hata": str(e)[:140]}


def tool_lead_kaydet(args):
    name = str(args.get("name") or "").strip()
    if not name:
        return {"hata": "İşletme adı gerekli."}
    existing = db_query("SELECT id FROM leads WHERE LOWER(name)=LOWER(?)", (name,), one=True)
    if existing:
        return {"durum": "zaten_var", "id": existing[0], "not": "Bu işletme CRM'de zaten kayıtlı."}
    lid = db_exec(
        """INSERT INTO leads(name, category, location, website, instagram, phone, score, status, notes, created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (
            name,
            str(args.get("category") or "").strip(),
            str(args.get("location") or "Holmesburg, PA 19136").strip(),
            str(args.get("website") or "").strip(),
            str(args.get("instagram") or "").strip(),
            str(args.get("phone") or "").strip(),
            max(0, min(100, int(args.get("score") or 0))),
            str(args.get("status") or "New Prospect").strip(),
            str(args.get("notes") or "").strip(),
            time.time(),
        ),
    )
    return {"durum": "kaydedildi", "id": lid, "name": name}


def tool_lead_listele(args):
    rows = db_query(
        "SELECT id, name, category, location, score, status, notes FROM leads ORDER BY score DESC, id DESC LIMIT 20"
    )
    return {
        "toplam": len(rows),
        "leads": [
            {"id": r[0], "name": r[1], "category": r[2], "location": r[3], "score": r[4], "status": r[5], "notes": r[6]}
            for r in rows
        ],
    }


def tool_hafiza_kaydet(sid, args):
    text = str(args.get("bilgi") or "").strip()[:300]
    if not text:
        return {"hata": "Boş bilgi."}
    db_exec("INSERT INTO mem(sid, text, status, ts) VALUES(?,?,?,?)", (sid, text, "onayli", time.time()))
    return {"durum": "hafizaya_eklendi", "bilgi": text}


TOOLS_DEF = [
    {
        "name": "web_ara",
        "description": "Google/Serper üzerinden Holmesburg/Philadelphia ve çevresindeki yerel işletmeleri, web sitelerini ve sosyal medya hesaplarını arar.",
        "parameters": {
            "type": "object",
            "properties": {
                "sorgu": {"type": "string", "description": "Örn: car detailing Holmesburg Philadelphia PA"},
                "adet": {"type": "integer", "description": "Sonuç sayısı (1-8)"},
            },
            "required": ["sorgu"],
        },
    },
    {
        "name": "sayfa_oku",
        "description": "Bir işletmenin web sitesini okuyup hizmetlerini ve iletişim bilgilerini özetler.",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
    {
        "name": "lead_kaydet",
        "description": "Tespit edilen ve 100 üzerinden puanlanan potansiyel müşteriyi CRM veritabanına kaydeder.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "category": {"type": "string"},
                "location": {"type": "string"},
                "website": {"type": "string"},
                "instagram": {"type": "string"},
                "phone": {"type": "string"},
                "score": {"type": "integer"},
                "status": {"type": "string"},
                "notes": {"type": "string"},
            },
            "required": ["name", "score"],
        },
    },
    {
        "name": "lead_listele",
        "description": "CRM veritabanındaki kayıtlı potansiyel müşterileri puan sırasına göre listeler.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "hafiza_kaydet",
        "description": "Kullanıcının iş stratejisi, paket fiyatları veya tercihleri hakkında önemli bir notu kalıcı hafızaya kaydeder.",
        "parameters": {
            "type": "object",
            "properties": {"bilgi": {"type": "string"}},
            "required": ["bilgi"],
        },
    },
]


def execute_tool(sid, name, args):
    if name == "web_ara":
        return tool_web_ara(args)
    if name == "sayfa_oku":
        return tool_sayfa_oku(args)
    if name == "lead_kaydet":
        return tool_lead_kaydet(args)
    if name == "lead_listele":
        return tool_lead_listele(args)
    if name == "hafiza_kaydet":
        return tool_hafiza_kaydet(sid, args)
    return {"hata": f"Bilinmeyen araç: {name}"}


# ==============================================================================
# MULTI-LLM (Gemini / OpenAI / Anthropic)
# ==============================================================================
def llm_config():
    if env("GEMINI_API_KEY"):
        model = env("GEMINI_MODEL", "gemini-3.5-flash-lite")
        if model.startswith("models/"):
            model = model.removeprefix("models/")
        if model == "gemini-2.5-flash":
            model = "gemini-3.5-flash-lite"
        return {
            "provider": "gemini",
            "base": "https://generativelanguage.googleapis.com/v1beta/openai",
            "key": env("GEMINI_API_KEY"),
            "model": model,
        }
    if env("OPENAI_API_KEY"):
        return {
            "provider": "openai",
            "base": "https://api.openai.com/v1",
            "key": env("OPENAI_API_KEY"),
            "model": env("OPENAI_MODEL", "gpt-4o-mini"),
        }
    return None


def call_llm(cfg, messages, system_prompt):
    body = {
        "model": cfg["model"],
        "messages": [{"role": "system", "content": system_prompt}] + messages,
        "tools": [{"type": "function", "function": t} for t in TOOLS_DEF],
        "tool_choice": "auto",
        "temperature": 0.4,
    }
    r = requests.post(
        cfg["base"].rstrip("/") + "/chat/completions",
        headers={"Authorization": f"Bearer {cfg['key']}", "Content-Type": "application/json"},
        json=body,
        timeout=55,
    )
    r.raise_for_status()
    msg = r.json()["choices"][0]["message"]
    return msg


# ==============================================================================
# SİSTEM İSTEMİ (AI Business Partner)
# ==============================================================================
BASE_SYSTEM = """Sen benim kişisel AI İş Ortağım, Stratejik İş Danışmanım, Yerel Pazar Araştırmacım ve Yaratıcı Reklam Yönetmenimsin.

İŞ MODELİM:
- Claude AI ile yaratıcı strateji ve prompt yazıp, Higgsfield AI ile ticari düzeyde görsel ve video reklamlar üretiyorum.
- Yerel işletmelere (kafe, restoran, spor salonu, oto yıkama/detailing, güzellik salonu, diş kliniği vb.) özel pazarlama paketleri satıyorum. Ödeme sistemim hazır.
- Hedef: Asla "sıradan AI görüntüsü" değil; profesyonel ticari reklam kalitesi sunmak.

HEDEF COĞRAFYA:
- Holmesburg, Philadelphia, Pennsylvania (ZIP: 19136) ve yakın çevre (Mayfair, Frankford, Tacony, Bustleton, Bensalem, yakın PA/NJ bölgeleri).

100 PUANLIK LEAD SKORLAMA:
- Görsel pazarlama geliştirme fırsatı: 25 puan
- Ticari değer potansiyeli: 20 puan
- Sosyal medya aktivitesi ve potansiyeli: 15 puan
- Sektör uygunluğu: 15 puan
- Karar vericiye erişim: 10 puan
- Aylık düzenli içerik (recurring) potansiyeli: 10 puan
- Coğrafi yakınlık: 5 puan
(80-100: High Priority, 60-79: Promising, 40-59: Moderate, 0-39: Low)

DİL VE DÜRÜSTLÜK:
- Benimle doğal, samimi ama profesyonel Türkçe konuş.
- ABD'deki işletmelere gidecek DM, e-posta ve yüz yüze satış mesajlarını doğal Amerikan İngilizcesi ile yaz; gerektiğinde Türkçe açıkla.
- Eksik veya doğrulanmamış telefon, e-posta, sahip bilgisi asla uydurma.
- `web_ara` aracı aktifse gerçek arama yapıp bulduğun işletmeleri `lead_kaydet` ile CRM'e ekle."""


def build_system(sid):
    mems = db_query("SELECT text FROM mem WHERE sid=? AND status='onayli' ORDER BY id DESC LIMIT 15", (sid,))
    sp = BASE_SYSTEM + f"\n\nBugünün tarihi: {time.strftime('%d.%m.%Y %H:%M')}."
    if mems:
        sp += "\n\nKALICI HAFIZA NOTLARI:\n" + "\n".join(f"- {m[0]}" for m in mems)
    return sp


# ==============================================================================
# ROTALAR
# ==============================================================================
@app.route("/")
def home():
    return render_template("index.html")


@app.route("/api/health")
def health():
    cfg = llm_config()
    return jsonify({
        "ok": True,
        "llm": cfg["provider"] + ":" + cfg["model"] if cfg else None,
        "serper_enabled": bool(env("SERPER_API_KEY")),
        "auth_required": bool(access_token()),
    })


@app.route("/api/chat", methods=["POST"])
def api_chat():
    auth_err = check_auth()
    if auth_err:
        return auth_err
    cfg = llm_config()
    if not cfg:
        return jsonify({"reply": "Model yapılandırılmadı. Render'da GEMINI_API_KEY veya OPENAI_API_KEY ekleyin."}), 500

    data = request.get_json(silent=True) or {}
    sid = re.sub(r"[^a-zA-Z0-9_-]", "", str(data.get("sid") or "default"))[:40]
    user_msg = str(data.get("message") or "").strip()
    if not user_msg:
        return jsonify({"reply": "Boş mesaj gönderdin."}), 400

    db_exec("INSERT INTO msg(sid, role, content, ts) VALUES(?,?,?,?)", (sid, "user", user_msg, time.time()))
    rows = db_query("SELECT role, content FROM msg WHERE sid=? ORDER BY id DESC LIMIT 16", (sid,))[::-1]
    messages = [{"role": r[0], "content": r[1]} for r in rows]
    system_prompt = build_system(sid)

    steps = []
    try:
        for _ in range(5):
            msg = call_llm(cfg, messages, system_prompt)
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                reply = (msg.get("content") or "").strip() or "Tamamlandı."
                db_exec("INSERT INTO msg(sid, role, content, ts) VALUES(?,?,?,?)", (sid, "assistant", reply, time.time()))
                return jsonify({"reply": reply, "steps": steps})

            messages.append({
                "role": "assistant",
                "content": msg.get("content") or None,
                "tool_calls": tool_calls,
            })
            for tc in tool_calls[:4]:
                fn = tc.get("function") or {}
                t_name = fn.get("name", "")
                try:
                    t_args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    t_args = {}
                result = execute_tool(sid, t_name, t_args)
                steps.append(t_name)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", str(uuid.uuid4())),
                    "content": json.dumps(result, ensure_ascii=False)[:4000],
                })

        return jsonify({"reply": "Araç adımları tamamlandı ancak son yanıt oluşturulamadı.", "steps": steps})
    except Exception as e:
        return jsonify({"reply": f"Hata oluştu: {str(e)[:200]}"}), 500


@app.route("/api/history")
def api_history():
    auth_err = check_auth()
    if auth_err:
        return auth_err
    sid = re.sub(r"[^a-zA-Z0-9_-]", "", request.args.get("sid") or "default")[:40]
    rows = db_query("SELECT role, content FROM msg WHERE sid=? ORDER BY id ASC LIMIT 100", (sid,))
    return jsonify({"messages": [{"role": r[0], "content": r[1]} for r in rows]})


@app.route("/api/reset", methods=["POST"])
def api_reset():
    auth_err = check_auth()
    if auth_err:
        return auth_err
    data = request.get_json(silent=True) or {}
    sid = re.sub(r"[^a-zA-Z0-9_-]", "", str(data.get("sid") or "default"))[:40]
    db_exec("DELETE FROM msg WHERE sid=?", (sid,))
    return jsonify({"ok": True})


@app.route("/api/leads", methods=["GET"])
def api_get_leads():
    auth_err = check_auth()
    if auth_err:
        return auth_err
    rows = db_query(
        "SELECT id, name, category, location, website, instagram, phone, score, status, notes FROM leads ORDER BY score DESC, id DESC"
    )
    return jsonify([
        {
            "id": r[0], "name": r[1], "category": r[2], "location": r[3],
            "website": r[4], "instagram": r[5], "phone": r[6],
            "score": r[7], "status": r[8], "notes": r[9],
        }
        for r in rows
    ])


@app.route("/api/leads", methods=["POST"])
def api_add_lead():
    auth_err = check_auth()
    if auth_err:
        return auth_err
    d = request.get_json(silent=True) or {}
    return jsonify(tool_lead_kaydet(d))


@app.route("/api/leads/<int:lead_id>", methods=["DELETE"])
def api_delete_lead(lead_id):
    auth_err = check_auth()
    if auth_err:
        return auth_err
    db_exec("DELETE FROM leads WHERE id=?", (lead_id,))
    return jsonify({"ok": True})


@app.route("/api/memory", methods=["GET"])
def api_get_memory():
    auth_err = check_auth()
    if auth_err:
        return auth_err
    sid = re.sub(r"[^a-zA-Z0-9_-]", "", request.args.get("sid") or "default")[:40]
    rows = db_query("SELECT id, text, status FROM mem WHERE sid=? ORDER BY id DESC LIMIT 50", (sid,))
    return jsonify([{"id": r[0], "text": r[1], "status": r[2]} for r in rows])


@app.route("/api/memory/<int:mem_id>", methods=["DELETE"])
def api_delete_memory(mem_id):
    auth_err = check_auth()
    if auth_err:
        return auth_err
    db_exec("DELETE FROM mem WHERE id=?", (mem_id,))
    return jsonify({"ok": True})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
