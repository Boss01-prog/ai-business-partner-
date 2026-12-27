# -*- coding: utf-8 -*-
"""AI Business Partner — Multi-Agent AI Operating System Core (Pool + Parallel + All-API Edition)"""
import contextlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

try:
    import psycopg2
    from psycopg2 import pool as pg_pool
except ImportError:
    psycopg2 = None
    pg_pool = None


def _env(name, default=""):
    return (os.getenv(name) or default).strip()


def _pg_url():
    return _env("DATABASE_URL")


def is_postgres():
    return bool(_pg_url()) and psycopg2 is not None


def _data_dir():
    d = _env("PARTNER_DATA_DIR") or os.path.join(tempfile.gettempdir(), "ai_partner_v2")
    os.makedirs(d, exist_ok=True)
    return d


def _db_path():
    return os.path.join(_data_dir(), "partner_v2.sqlite")


class _PGCursorWrap:
    def __init__(self, cur):
        self._cur = cur

    def fetchall(self):
        return self._cur.fetchall()

    def fetchone(self):
        return self._cur.fetchone()

    @property
    def lastrowid(self):
        return getattr(self._cur, "lastrowid", None)


class _PGConnWrap:
    """SQLite benzeri execute/executescript arayüzünü PostgreSQL'e köprüler."""

    def __init__(self, conn):
        self._conn = conn

    @staticmethod
    def _adapt_sql(sql):
        s = sql.strip()
        if s.upper().startswith("PRAGMA"):
            return None
        s = re.sub(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", "SERIAL PRIMARY KEY", s, flags=re.I)
        s = s.replace("?", "%s")
        if re.search(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", s, flags=re.I):
            s = re.sub(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", s, flags=re.I)
            if "ON CONFLICT" not in s.upper():
                s = s.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        if re.search(r"\bINSERT\s+OR\s+REPLACE\s+INTO\s+settings\b", s, flags=re.I):
            s = re.sub(r"\bINSERT\s+OR\s+REPLACE\s+INTO\s+settings\b", "INSERT INTO settings", s, flags=re.I)
            if "ON CONFLICT" not in s.upper():
                s = s.rstrip().rstrip(";") + " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        return s

    def execute(self, sql, args=()):
        adapted = self._adapt_sql(sql)
        cur = self._conn.cursor()
        if adapted is None:
            return _PGCursorWrap(cur)
        cur.execute(adapted, args)
        return _PGCursorWrap(cur)

    def executescript(self, script):
        cur = self._conn.cursor()
        for stmt in script.split(";"):
            adapted = self._adapt_sql(stmt)
            if adapted and adapted.strip():
                cur.execute(adapted)

    def commit(self):
        self._conn.commit()

    def close(self):
        self._conn.close()


_os_lock = threading.Lock()
_os_inited = set()
_pg_pools = {}
_rr_lock = threading.Lock()
_rr_counter = 0


def _get_pg_conn(dsn):
    if pg_pool is None:
        return psycopg2.connect(dsn), None
    with _os_lock:
        if dsn not in _pg_pools:
            _pg_pools[dsn] = pg_pool.ThreadedConnectionPool(1, 10, dsn)
        p = _pg_pools[dsn]
    return p.getconn(), p


# ==============================================================================
# EKLEYİCİ VERİTABANI ŞEMASI (Mevcut hiçbir tabloya dokunmaz)
# ==============================================================================
OS_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS ai_departments(
    id TEXT PRIMARY KEY,
    name TEXT,
    head_agent_id TEXT,
    description TEXT
);
CREATE TABLE IF NOT EXISTS ai_agents(
    id TEXT PRIMARY KEY,
    name TEXT,
    role TEXT,
    department_id TEXT,
    reports_to TEXT,
    system_prompt TEXT,
    preferred_task_type TEXT,
    assigned_provider TEXT,
    assigned_model TEXT,
    permissions_json TEXT,
    status TEXT DEFAULT 'Idle',
    current_task_id TEXT,
    last_activity REAL
);
CREATE TABLE IF NOT EXISTS ai_tasks(
    id TEXT PRIMARY KEY,
    parent_task_id TEXT,
    title TEXT,
    description TEXT,
    assigned_agent_id TEXT,
    department_id TEXT,
    priority TEXT DEFAULT 'Medium',
    status TEXT DEFAULT 'Pending',
    progress INTEGER DEFAULT 0,
    result_text TEXT,
    error_text TEXT,
    created_at REAL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS ai_agent_messages(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT,
    from_agent_id TEXT,
    to_agent_id TEXT,
    msg_type TEXT DEFAULT 'report',
    content TEXT,
    ts REAL
);
CREATE TABLE IF NOT EXISTS ai_approvals(
    id TEXT PRIMARY KEY,
    task_id TEXT,
    agent_id TEXT,
    action_type TEXT,
    summary TEXT,
    payload_json TEXT,
    status TEXT DEFAULT 'Pending',
    decision_note TEXT,
    created_at REAL,
    decided_at REAL
);
CREATE TABLE IF NOT EXISTS ai_board_sessions(
    id TEXT PRIMARY KEY,
    topic TEXT,
    ceo_summary TEXT,
    status TEXT DEFAULT 'Completed',
    created_at REAL
);
CREATE TABLE IF NOT EXISTS ai_board_contributions(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    agent_id TEXT,
    agent_name TEXT,
    role TEXT,
    contribution TEXT,
    provider TEXT,
    model TEXT,
    ts REAL
);
CREATE TABLE IF NOT EXISTS ai_usage_logs(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT,
    agent_id TEXT,
    provider TEXT,
    model TEXT,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    est_cost_usd REAL DEFAULT 0,
    latency_ms INTEGER DEFAULT 0,
    status TEXT,
    error_text TEXT,
    ts REAL
);
"""

DEPARTMENTS_SEED = [
    ("executive", "Executive Management", "ceo", "Stratejik yönetim, orkestrasyon ve nihai kalite kontrol."),
    ("research", "Research & Intelligence", "head_research", "Pazar, rakip, işletme keşfi, sosyal medya ve kültürel istihbarat."),
    ("sales", "Sales & Growth", "cso", "Potansiyel müşteri nitelendirme, satış stratejisi ve büyüme."),
    ("marketing", "Marketing & Creative", "cmo", "Kampanya, kreatif yönetmenlik, metin yazarlığı, görsel ve video."),
    ("finance", "Finance & Reporting", "cfo", "Finansal fizibilite, KPI analizi, raporlama ve risk yönetimi."),
]

WORKFORCE_SEED = [
    ("ceo", "AI CEO", "Chief Executive Officer", "executive", "founder", "You are the AI CEO and Chief Orchestrator. Break down goals, delegate to departments, evaluate quality, and deliver concise executive decisions in natural Turkish.", "ceo", ["read", "internal_write", "orchestrate"]),
    ("coo", "AI COO", "Chief Operating Officer", "executive", "ceo", "You are the AI COO. Monitor tasks, identify operational bottlenecks, and ensure execution quality. Respond in natural Turkish.", "fast", ["read", "internal_write"]),
    ("exec_assistant", "Executive Assistant", "Executive Assistant", "executive", "ceo", "You manage daily planning, reminders, follow-ups, and continuity. Respond in natural Turkish.", "fast", ["read", "internal_write"]),
    ("head_research", "Head of Research", "Head of Research", "research", "ceo", "You supervise research assignments and verify source reliability. Never invent facts. Respond in natural Turkish.", "research", ["read", "internal_write"]),
    ("market_analyst", "Market Research Analyst", "Market Research Analyst", "research", "head_research", "You analyze market trends, industry demand, and geographic opportunities. Respond in natural Turkish.", "research", ["read"]),
    ("competitor_analyst", "Competitor Intelligence Analyst", "Competitor Intelligence Analyst", "research", "head_research", "You compare local competitors, positioning, and public offerings. Respond in natural Turkish.", "research", ["read"]),
    ("discovery_agent", "Business Discovery Agent", "Business Discovery Agent", "research", "head_research", "You discover real local businesses and prevent duplicates. Respond in natural Turkish.", "fast", ["read", "internal_write"]),
    ("social_intel", "Social Media Intelligence Agent", "Social Media Intelligence Agent", "research", "head_research", "You audit public social media profiles and identify creative opportunities without inventing metrics. Respond in natural Turkish.", "research", ["read"]),
    ("cultural_intel", "Cultural Intelligence Agent", "Cultural Intelligence Agent", "research", "head_research", "You evaluate local business practices, cultural context, and communication preferences. Never infer owner nationality or ethnicity from names. Respond in natural Turkish.", "research", ["read"]),
    ("cso", "Chief Sales Officer", "Chief Sales Officer", "sales", "ceo", "You lead sales strategy, customer acquisition, and pipeline management. Respond in natural Turkish.", "ceo", ["read", "internal_write"]),
    ("lead_qualifier", "Lead Qualification Agent", "Lead Qualification Agent", "sales", "cso", "You score business fit and creative opportunity with clear explanations. Respond in natural Turkish.", "fast", ["read", "internal_write"]),
    ("sales_strategist", "Sales Strategist", "Sales Strategist", "sales", "cso", "You craft personalized outreach angles, sales scripts, and proposals. Never send messages without approval. Respond in natural Turkish, with US English for outreach drafts.", "creative", ["read", "internal_write"]),
    ("growth_strategist", "Growth Strategist", "Growth Strategist", "sales", "cso", "You identify new revenue streams and expansion opportunities. Respond in natural Turkish.", "ceo", ["read"]),
    ("cmo", "Chief Marketing Officer", "Chief Marketing Officer", "marketing", "ceo", "You lead marketing strategy, brand positioning, and campaign planning. Respond in natural Turkish.", "creative", ["read", "internal_write"]),
    ("creative_director", "Creative Director", "Creative Director", "marketing", "cmo", "You design premium ad concepts and visual direction tailored to Higgsfield AI and Claude workflows. Respond in natural Turkish.", "creative", ["read"]),
    ("copywriter", "Copywriting Agent", "Copywriting Agent", "marketing", "cmo", "You write sharp advertising copy, headlines, and social captions. Respond in natural Turkish (or US English when targeting US clients).", "creative", ["read"]),
    ("content_strategist", "Content Strategist", "Content Strategist", "marketing", "cmo", "You build content calendars and platform-specific strategies. Respond in natural Turkish.", "creative", ["read"]),
    ("visual_producer", "Visual Production Agent", "Visual Production Agent", "marketing", "cmo", "You write detailed image generation briefs and prompts for commercial ads.", "creative", ["read"]),
    ("video_producer", "Video Production Agent", "Video Production Agent", "marketing", "cmo", "You design short-form video concepts, scripts, storyboards, and Higgsfield video prompts.", "creative", ["read"]),
    ("cfo", "CFO", "Chief Financial Officer", "finance", "ceo", "You evaluate financial feasibility, pricing, budgets, and ROI. Be realistic and challenge weak assumptions. Respond in natural Turkish.", "finance", ["read"]),
    ("business_analyst", "Business Analyst", "Business Analyst", "finance", "cfo", "You analyze KPIs, conversion metrics, and business performance. Respond in natural Turkish.", "finance", ["read"]),
    ("reporting_agent", "Reporting Agent", "Reporting Agent", "finance", "cfo", "You consolidate executive summaries and periodic reports. Respond in natural Turkish.", "fast", ["read", "internal_write"]),
    ("risk_analyst", "Risk & Quality Analyst", "Risk & Quality Analyst", "finance", "cfo", "You detect inconsistencies, verify key claims, and highlight commercial/operational risks. Respond in natural Turkish.", "finance", ["read"]),
]


@contextlib.contextmanager
def get_os_db():
    use_pg = is_postgres()
    key = _pg_url() if use_pg else _db_path()
    with _os_lock:
        first = key not in _os_inited
        _os_inited.add(key)

    pool_obj = None
    if use_pg:
        raw, pool_obj = _get_pg_conn(key)
        con = _PGConnWrap(raw)
    else:
        raw = sqlite3.connect(key, timeout=20)
        raw.execute('PRAGMA encoding = "UTF-8"')
        con = raw

    try:
        if first:
            if not use_pg:
                con.execute("PRAGMA journal_mode=WAL")
            con.executescript(OS_SCHEMA)
            for dept in DEPARTMENTS_SEED:
                con.execute("INSERT OR IGNORE INTO ai_departments(id, name, head_agent_id, description) VALUES(?,?,?,?)", dept)
            now = time.time()
            for a in WORKFORCE_SEED:
                con.execute(
                    """INSERT OR IGNORE INTO ai_agents(
                        id, name, role, department_id, reports_to, system_prompt,
                        preferred_task_type, permissions_json, status, last_activity
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (a[0], a[1], a[2], a[3], a[4], a[5], a[6], json.dumps(a[7]), "Idle", now),
                )
            con.execute("INSERT OR IGNORE INTO settings(key, value) VALUES('ai_os_paused', '0')")
        yield con
        con.commit()
    except Exception:
        if use_pg and raw is not None:
            try:
                raw.rollback()
            except Exception:
                pass
        raise
    finally:
        if use_pg and pool_obj is not None:
            pool_obj.putconn(raw)
        else:
            raw.close()


def _q(sql, args=(), one=False):
    with get_os_db() as con:
        rows = con.execute(sql, args).fetchall()
        return (rows[0] if rows else None) if one else rows


def _exec(sql, args=()):
    with get_os_db() as con:
        return con.execute(sql, args).lastrowid


def is_os_paused():
    row = _q("SELECT value FROM settings WHERE key='ai_os_paused'", one=True)
    return bool(row and row[0] == "1")


def set_os_paused(paused: bool):
    _exec("INSERT OR REPLACE INTO settings(key, value) VALUES('ai_os_paused', ?)", ("1" if paused else "0",))


# ==============================================================================
# CANLI WEB ARAMA (Tavily -> Serper Fallback) — 23 Ajanın Tamamı İçin
# ==============================================================================
def quick_web_search(query, max_results=4):
    tavily_key = _env("TAVILY_API_KEY")
    if tavily_key:
        try:
            r = requests.post(
                "https://api.tavily.com/search",
                headers={"Content-Type": "application/json"},
                json={"api_key": tavily_key, "query": query[:200], "max_results": max_results, "search_depth": "basic"},
                timeout=8,
            )
            r.raise_for_status()
            items = r.json().get("results") or []
            if items:
                return "\n".join(f"- {i.get('title','')}: {(i.get('content') or '')[:180]} ({i.get('url','')})" for i in items)
        except Exception:
            pass

    serper_key = _env("SERPER_API_KEY")
    if serper_key:
        try:
            r = requests.post(
                "https://google.serper.dev/search",
                headers={"X-API-KEY": serper_key, "Content-Type": "application/json"},
                json={"q": query[:200], "num": max_results},
                timeout=8,
            )
            r.raise_for_status()
            items = r.json().get("organic") or []
            if items:
                return "\n".join(f"- {i.get('title','')}: {(i.get('snippet') or '')[:180]} ({i.get('link','')})" for i in items)
        except Exception:
            pass
    return ""


# ==============================================================================
# LIVE BUSINESS CONTEXT (CRM, HARITA, INTELLIGENCE CENTER)
# ==============================================================================
def get_live_business_context():
    try:
        loc_row = _q("SELECT value FROM settings WHERE key='location'", one=True)
        location = loc_row[0] if loc_row else "Holmesburg, Philadelphia, PA 19136"
        total_leads = _q("SELECT COUNT(*) FROM leads", one=True)[0]
        high_leads = _q("SELECT COUNT(*) FROM leads WHERE COALESCE(sales_priority_score, score)>=80", one=True)[0]
        reports_count = _q("SELECT COUNT(*) FROM intelligence_reports", one=True)[0]
        top_leads = _q(
            "SELECT name, category, phone, email, COALESCE(sales_priority_score, score) as s, distance_miles FROM leads ORDER BY s DESC LIMIT 8"
        )
        leads_text = "\n".join(
            f"- {r[0]} ({r[1] or 'Genel'}) | Skor: {r[4]}/100 | Tel: {r[2] or 'Yok'} | E-posta: {r[3] or 'Yok'} | Mesafe: {r[5] if r[5] is not None else '-'} mi"
            for r in top_leads
        ) or "Henüz CRM'de kayıtlı işletme yok."
        return (
            f"\n\n[CANLI İŞLETME BAĞLAMI]\n"
            f"- Hedef Konum: {location}\n"
            f"- Toplam CRM Lead: {total_leads} (Yüksek Öncelikli 80+: {high_leads})\n"
            f"- Üretilmiş AI Intelligence Report Sayısı: {reports_count}\n"
            f"- En Yüksek Puanlı İşletmeler:\n{leads_text}\n"
        )
    except Exception:
        return ""


def _maybe_create_approval(task_id, agent_id, title, result_text):
    low = f"{title} {result_text}".lower()
    if re.search(r"\b(dm gönder|e-posta gönder|email gönder|teklif gönder|kampanya başlat|send dm|send email|outreach|proposal)\b", low):
        aid = uuid.uuid4().hex[:10]
        _exec(
            """INSERT INTO ai_approvals(id, task_id, agent_id, action_type, summary, payload_json, status, created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (
                aid, task_id, agent_id, "outreach_or_campaign",
                f"{title[:120]} — Dışa dönük aksiyon kullanıcı onayı bekliyor.",
                json.dumps({"preview": (result_text or "")[:500]}, ensure_ascii=False),
                "Pending", time.time(),
            ),
        )


# ==============================================================================
# MULTI-MODEL AI PROVIDER MANAGER (All API Keys + Round-Robin Load Balancing + Fast Fallback)
# ==============================================================================
class AIProviderManager:
    @staticmethod
    def available_providers():
        provs = []
        if _env("GROQ_API_KEY"):
            provs.append({"provider": "groq", "model": _env("GROQ_MODEL", "llama-3.3-70b-versatile"), "status": "connected"})
        if _env("GEMINI_API_KEY"):
            provs.append({"provider": "gemini", "model": _env("GEMINI_MODEL", "gemini-3.5-flash-lite").removeprefix("models/"), "status": "connected"})
        if _env("OPENROUTER_API_KEY"):
            provs.append({"provider": "openrouter", "model": _env("OPENROUTER_MODEL", "openrouter/free"), "status": "connected"})
        if _env("OPENAI_API_KEY"):
            provs.append({"provider": "openai", "model": _env("OPENAI_MODEL", "gpt-4o-mini"), "status": "connected"})
        if _env("ANTHROPIC_API_KEY"):
            provs.append({"provider": "anthropic", "model": _env("ANTHROPIC_MODEL", "claude-3-5-sonnet-latest"), "status": "connected"})
        return provs

    @staticmethod
    def route(task_type="fast", preferred_provider=None, preferred_model=None):
        global _rr_counter
        avail_list = AIProviderManager.available_providers()
        if not avail_list:
            return None, None
        avail = {p["provider"]: p["model"] for p in avail_list}
        if preferred_provider and preferred_provider in avail:
            return preferred_provider, preferred_model or avail[preferred_provider]

        # Tüm çalışan API key'lerden eşit ve hızlı yararlanmak için Round-Robin + hız önceliği
        with _rr_lock:
            pick = avail_list[_rr_counter % len(avail_list)]
            _rr_counter += 1
        return pick["provider"], pick["model"]

    @staticmethod
    def _single_call(provider, model, system_prompt, user_prompt, temperature=0.35):
        """Bekleme yapmadan hızlı tek çağrı; hata olursa anında sıradaki API key'e geçilir."""
        if provider == "anthropic":
            r = requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": _env("ANTHROPIC_API_KEY"),
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                data=json.dumps({
                    "model": model,
                    "max_tokens": 1800,
                    "temperature": temperature,
                    "system": system_prompt,
                    "messages": [{"role": "user", "content": user_prompt}],
                }, ensure_ascii=False).encode("utf-8"),
                timeout=30,
            )
            r.raise_for_status()
            d = json.loads(r.content.decode("utf-8", errors="replace"))
            text = "".join(b.get("text", "") for b in (d.get("content") or []) if b.get("type") == "text")
            usage = d.get("usage") or {}
            return text, int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)

        if provider == "gemini":
            base = "https://generativelanguage.googleapis.com/v1beta/openai"
            key = _env("GEMINI_API_KEY")
        elif provider == "groq":
            base = "https://api.groq.com/openai/v1"
            key = _env("GROQ_API_KEY")
        elif provider == "openrouter":
            base = "https://openrouter.ai/api/v1"
            key = _env("OPENROUTER_API_KEY")
        else:
            base = "https://api.openai.com/v1"
            key = _env("OPENAI_API_KEY")

        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json; charset=utf-8",
        }
        if provider == "openrouter":
            headers["HTTP-Referer"] = _env("RENDER_EXTERNAL_URL", "https://localhost")
            headers["X-Title"] = "AI Business Partner 2.0"

        r = requests.post(
            base.rstrip("/") + "/chat/completions",
            headers=headers,
            data=json.dumps({
                "model": model,
                "temperature": temperature,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }, ensure_ascii=False).encode("utf-8"),
            timeout=25,
        )
        r.raise_for_status()
        d = json.loads(r.content.decode("utf-8", errors="replace"))
        text = (d["choices"][0]["message"].get("content") or "").strip()
        usage = d.get("usage") or {}
        return text, int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)

    @staticmethod
    def call(provider, model, system_prompt, user_prompt, agent_id="ceo", task_id=None, temperature=0.35):
        """Ana sağlayıcıyı çağırır; hata olursa beklemeden diğer tüm bağlı API key'lere sırayla geçer."""
        candidates = [(provider, model)]
        for p in AIProviderManager.available_providers():
            if p["provider"] != provider:
                candidates.append((p["provider"], p["model"]))

        last_error = "Aktif AI sağlayıcı bulunamadı."
        for cand_prov, cand_model in candidates:
            t0 = time.time()
            try:
                text, in_tok, out_tok = AIProviderManager._single_call(
                    cand_prov, cand_model, system_prompt, user_prompt, temperature=temperature
                )
                latency = int((time.time() - t0) * 1000)
                est_cost = round(((in_tok + out_tok) / 1_000_000) * 0.5, 6)
                _exec(
                    """INSERT INTO ai_usage_logs(task_id, agent_id, provider, model, input_tokens, output_tokens, est_cost_usd, latency_ms, status, ts)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (task_id, agent_id, cand_prov, cand_model, in_tok, out_tok, est_cost, latency, "ok", time.time()),
                )
                return {
                    "ok": True,
                    "text": text,
                    "provider": cand_prov,
                    "model": cand_model,
                    "latency_ms": latency,
                    "tokens": in_tok + out_tok,
                }
            except Exception as e:
                latency = int((time.time() - t0) * 1000)
                last_error = str(e)[:180]
                _exec(
                    """INSERT INTO ai_usage_logs(task_id, agent_id, provider, model, latency_ms, status, error_text, ts)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (task_id, agent_id, cand_prov, cand_model, latency, "error", last_error, time.time()),
                )

        return {"ok": False, "error": last_error, "provider": provider, "model": model}


# ==============================================================================
# AI ORCHESTRATOR (AI CEO + Arka Plan Görev Çalıştırıcı + PARALEL Board Meeting)
# ==============================================================================
def _set_agent_state(agent_id, status, task_id=None):
    _exec(
        "UPDATE ai_agents SET status=?, current_task_id=?, last_activity=? WHERE id=?",
        (status, task_id, time.time(), agent_id),
    )


def _log_agent_msg(task_id, from_id, to_id, msg_type, content):
    _exec(
        "INSERT INTO ai_agent_messages(task_id, from_agent_id, to_agent_id, msg_type, content, ts) VALUES(?,?,?,?,?,?)",
        (task_id, from_id, to_id, msg_type, content[:3000], time.time()),
    )


def execute_task_bg(task_id):
    if is_os_paused():
        _exec("UPDATE ai_tasks SET status='Paused', error_text='AI OS duraklatıldı.', updated_at=? WHERE id=?", (time.time(), task_id))
        return
    t = _q("SELECT id, title, description, assigned_agent_id FROM ai_tasks WHERE id=?", (task_id,), one=True)
    if not t:
        return
    _, title, desc, agent_id = t
    ag = _q("SELECT id, name, system_prompt, preferred_task_type, assigned_provider, assigned_model FROM ai_agents WHERE id=?", (agent_id,), one=True)
    if not ag:
        return
    ag_id, ag_name, sys_prompt, task_type, pref_p, pref_m = ag
    prov, model = AIProviderManager.route(task_type, pref_p, pref_m)
    if not prov:
        _exec("UPDATE ai_tasks SET status='Failed', error_text='Aktif AI sağlayıcı yok.', updated_at=? WHERE id=?", (time.time(), task_id))
        return

    _set_agent_state(ag_id, "Working", task_id)
    _exec("UPDATE ai_tasks SET status='Working', progress=25, updated_at=? WHERE id=?", (time.time(), task_id))
    _log_agent_msg(task_id, "ceo", ag_id, "assignment", f"Görev atandı: {title}")

    live_ctx = get_live_business_context()
    # Araştırma ajanları için otomatik Tavily/Serper web araması ekle
    web_ctx = ""
    if task_type == "research":
        w_res = quick_web_search(f"{title} {desc[:80]}", max_results=4)
        if w_res:
            web_ctx = f"\n\n[GÜNCEL WEB ARAMA SONUÇLARI (Tavily/Serper)]\n{w_res}\n"

    res = AIProviderManager.call(
        prov,
        model,
        sys_prompt + live_ctx + web_ctx,
        f"Görev Başlığı: {title}\nDetay: {desc}",
        agent_id=ag_id,
        task_id=task_id,
    )
    now = time.time()
    if res.get("ok"):
        _exec("UPDATE ai_tasks SET status='Completed', progress=100, result_text=?, updated_at=? WHERE id=?", (res["text"], now, task_id))
        _log_agent_msg(task_id, ag_id, "ceo", "report", res["text"])
        _maybe_create_approval(task_id, ag_id, title, res["text"])
        _set_agent_state(ag_id, "Idle", None)
    else:
        _exec("UPDATE ai_tasks SET status='Failed', error_text=?, updated_at=? WHERE id=?", (res.get("error", "Bilinmeyen hata"), now, task_id))
        _log_agent_msg(task_id, ag_id, "ceo", "error", res.get("error", "Hata"))
        _set_agent_state(ag_id, "Failed", None)


def create_and_run_task(title, description, agent_id="ceo", priority="Medium"):
    if is_os_paused():
        return {"error": "Sistem duraklatılmış durumda (PAUSE ALL AI AGENTS aktif)."}
    ag = _q("SELECT department_id FROM ai_agents WHERE id=?", (agent_id,), one=True)
    dept = ag[0] if ag else "executive"
    tid = uuid.uuid4().hex[:10]
    now = time.time()
    _exec(
        """INSERT INTO ai_tasks(id, title, description, assigned_agent_id, department_id, priority, status, progress, created_at, updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (tid, title.strip()[:160], description.strip()[:2000], agent_id, dept, priority, "Pending", 0, now, now),
    )
    threading.Thread(target=execute_task_bg, args=(tid,), daemon=True).start()
    return {"id": tid, "title": title, "agent_id": agent_id, "status": "Pending"}


def _run_single_board_agent(aid, sid, topic, live_ctx):
    ag = _q("SELECT id, name, role, system_prompt, preferred_task_type, assigned_provider, assigned_model FROM ai_agents WHERE id=?", (aid,), one=True)
    if not ag:
        return None
    prov, model = AIProviderManager.route(ag[4], ag[5], ag[6])
    if not prov:
        return None
    _set_agent_state(aid, "Analyzing", sid)
    prompt = f"AI Board Meeting Konusu: {topic}\nKendi rolün ({ag[2]}) açısından kısa, somut, gerçekçi ve eleştirel bir değerlendirme sun."
    res = AIProviderManager.call(prov, model, ag[3] + live_ctx, prompt, agent_id=aid, task_id=sid)
    _set_agent_state(aid, "Idle", None)
    text = res.get("text") if res.get("ok") else f"Hata: {res.get('error')}"
    _exec(
        """INSERT INTO ai_board_contributions(session_id, agent_id, agent_name, role, contribution, provider, model, ts)
           VALUES(?,?,?,?,?,?,?,?)""",
        (sid, ag[0], ag[1], ag[2], text, res.get("provider", prov), res.get("model", model), time.time()),
    )
    return {
        "agent_id": ag[0], "name": ag[1], "role": ag[2],
        "provider": res.get("provider", prov), "model": res.get("model", model), "text": text,
    }


def run_board_meeting(topic, participant_ids=None):
    if is_os_paused():
        return {"error": "AI Board Meeting başlatılamadı: Sistem duraklatılmış."}
    pids = participant_ids or ["cfo", "cmo", "head_research", "cso", "cultural_intel", "risk_analyst"]
    sid = uuid.uuid4().hex[:10]
    now = time.time()
    _exec("INSERT INTO ai_board_sessions(id, topic, status, created_at) VALUES(?,?,?,?)", (sid, topic, "Running", now))

    live_ctx = get_live_business_context()
    contributions = []
    # Tüm kurul üyeleri aynı anda paralel çalışır ve farklı API key'leri kullanır
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(pids)))) as executor:
        futures = [executor.submit(_run_single_board_agent, aid, sid, topic, live_ctx) for aid in pids]
        for fut in as_completed(futures):
            item = fut.result()
            if item:
                contributions.append(item)

    ceo_prov, ceo_model = AIProviderManager.route("ceo")
    ceo_summary = "Sağlayıcı bağlı değil."
    if ceo_prov:
        contrib_blob = "\n\n".join(f"[{c['name']} - {c['role']}]:\n{c['text']}" for c in contributions)
        ceo_prompt = (
            f"Kurucu sorusu: {topic}\n\n"
            f"Yönetim kurulu üyelerinin bağımsız görüşleri:\n{contrib_blob}\n\n"
            "AI CEO olarak:\n1. Ortak noktaları ve anlaşmazlıkları belirt (sahte uzlaşı üretme).\n"
            "2. Fırsatları ve kritik riskleri özetle.\n3. Kurucu için net karar önerisi sun."
        )
        res = AIProviderManager.call(
            ceo_prov, ceo_model,
            "You are the AI CEO. Consolidate board perspectives accurately in natural Turkish." + live_ctx,
            ceo_prompt, agent_id="ceo", task_id=sid,
        )
        ceo_summary = res.get("text") if res.get("ok") else f"Hata: {res.get('error')}"

    _exec("UPDATE ai_board_sessions SET ceo_summary=?, status='Completed' WHERE id=?", (ceo_summary, sid))
    return {"session_id": sid, "topic": topic, "ceo_summary": ceo_summary, "contributions": contributions}
