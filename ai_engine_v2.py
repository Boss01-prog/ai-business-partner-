# -*- coding: utf-8 -*-
"""AI Business Partner 2.0 — AI Engine 2.0: Orchestrator + Persistent Task Queue + Worker
(PHASE 4, 5 & 6 — Additive Module)

Mevcut app.py, ai_os_core.py, ai_lounge_core.py ve 23 AI çalışanına dokunmadan
yan katman olarak çalışır. Ücretsiz kota öncelikli ai_provider_manager kullanır.
"""
import contextlib
import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

import ai_os_core
from ai_provider_manager import provider_manager

_e2_lock = threading.Lock()
_e2_inited = set()
_worker_lock = threading.Lock()

ENGINE2_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_task_queue(
    task_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    task_type TEXT NOT NULL DEFAULT 'general',
    task_status TEXT NOT NULL DEFAULT 'Pending',
    title TEXT NOT NULL,
    description TEXT DEFAULT '',
    assigned_agent TEXT DEFAULT 'ceo',
    assigned_agents_json TEXT DEFAULT '[]',
    assigned_engine TEXT DEFAULT 'engine_2',
    assigned_provider TEXT,
    priority INTEGER DEFAULT 5,
    progress INTEGER DEFAULT 0,
    result_text TEXT,
    error_message TEXT,
    retry_count INTEGER DEFAULT 0,
    max_retries INTEGER DEFAULT 2,
    estimated_cost REAL DEFAULT 0.0,
    actual_cost REAL DEFAULT 0.0,
    worker_id TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    completed_at REAL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_e2_queue_status_prio ON ai_task_queue(task_status, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_e2_queue_agent ON ai_task_queue(assigned_agent);
"""


@contextlib.contextmanager
def get_e2_db():
    """ai_os_core içindeki PostgreSQL ThreadedConnectionPool havuzunu paylaşır."""
    use_pg = ai_os_core.is_postgres()
    key = ai_os_core._pg_url() if use_pg else ai_os_core._db_path()
    with _e2_lock:
        first = key not in _e2_inited
        _e2_inited.add(key)

    pool_obj = None
    if use_pg:
        raw, pool_obj = ai_os_core._get_pg_conn(key)
        con = ai_os_core._PGConnWrap(raw)
    else:
        raw = sqlite3.connect(key, timeout=20)
        raw.execute('PRAGMA encoding = "UTF-8"')
        con = raw

    try:
        if first:
            if not use_pg:
                con.execute("PRAGMA journal_mode=WAL")
            con.executescript(ENGINE2_SCHEMA)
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
    with get_e2_db() as con:
        rows = con.execute(sql, args).fetchall()
        return (rows[0] if rows else None) if one else rows


def _exec(sql, args=()):
    with get_e2_db() as con:
        return con.execute(sql, args).lastrowid


def _make_idempotency_key(title, description, agent_id):
    raw = f"{(title or '').strip().lower()}|{(description or '').strip().lower()[:300]}|{agent_id or 'auto'}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


# ==============================================================================
# PHASE 4 — AI ORCHESTRATOR (Engine 1.0 vs Engine 2.0 + Minimum Yeterli Ekip)
# ==============================================================================
class Orchestrator:
    """Görevin karmaşıklığına göre motor ve minimum yeterli AI ekibini seçer."""

    @staticmethod
    def analyze(title, description="", requested_agent=None):
        text = f"{title} {description}".lower()
        words = len(text.split())

        is_multi_agent = bool(re.search(
            r"\b(kapsamlı|detaylı|araştır|pazar analizi|rakip|rapor|strateji|almanya|philadelphia|"
            r"yeni açılan|değerlendir|karşılaştır|comprehensive|market research|competitor|full report)\b",
            text,
        ))
        is_finance = bool(re.search(r"\b(fiyat|bütçe|maliyet|kâr|roi|pricing|budget|cost|finance)\b", text))
        is_sales = bool(re.search(r"\b(satış|müşteri|lead|dm|e-posta|email|outreach|sales|crm)\b", text))
        is_creative = bool(re.search(r"\b(reklam|kampanya|video|görsel|higgsfield|copy|creative|marketing)\b", text))

        # Karmaşık değilse Engine 1.0 (hızlı tekli ajan)
        if not is_multi_agent and words < 25:
            primary = requested_agent or ("cfo" if is_finance else "cso" if is_sales else "cmo" if is_creative else "ceo")
            return {
                "engine": "engine_1",
                "task_type": "fast",
                "agents": [primary],
                "primary_agent": primary,
                "reason": "Simple/short request routed to Engine 1.0 (single fast agent).",
            }

        # Karmaşık / çok aşamalı görev -> Engine 2.0 (minimum yeterli ekip)
        team = []
        if is_multi_agent:
            team.extend(["head_research", "market_analyst"])
            if re.search(r"\b(rakip|competitor)\b", text):
                team.append("competitor_analyst")
            if re.search(r"\b(sosyal|instagram|tiktok|social)\b", text):
                team.append("social_intel")
        if is_sales:
            team.extend(["cso", "sales_strategist"])
        if is_creative:
            team.extend(["cmo", "creative_director"])
        if is_finance:
            team.append("cfo")

        # Duplikasyonu temizle ve en fazla 4 uzman + finalde AI CEO ile sınırla
        uniq = []
        for aid in team:
            if aid != "ceo" and aid not in uniq:
                uniq.append(aid)
        if requested_agent and requested_agent != "ceo" and requested_agent not in uniq:
            uniq.insert(0, requested_agent)

        agents = uniq[:4] + ["ceo"]
        return {
            "engine": "engine_2",
            "task_type": "research" if is_multi_agent else "analysis",
            "agents": agents,
            "primary_agent": agents[0],
            "reason": f"Complex/multi-step request routed to Engine 2.0 ({len(agents)} agents).",
        }


# ==============================================================================
# PHASE 5 — PERSISTENT TASK QUEUE (Idempotency + Status Management)
# ==============================================================================
def enqueue_task(title, description="", agent_id=None, priority=5, task_type=None, idempotency_key=None):
    """Görevi kalıcı ai_task_queue tablosuna ekler; aynı görev zaten bekliyorsa tekrar eklemez."""
    if ai_os_core.is_os_paused():
        return {"error": "AI OS duraklatılmış durumda (PAUSE ALL AI AGENTS aktif)."}

    plan = Orchestrator.analyze(title, description, requested_agent=agent_id)
    idem = idempotency_key or _make_idempotency_key(title, description, plan["primary_agent"])

    existing = _q(
        "SELECT task_id, task_status, assigned_engine, assigned_agent FROM ai_task_queue WHERE idempotency_key=?",
        (idem,),
        one=True,
    )
    if existing and existing[1] in ("Pending", "Queued", "Processing", "Waiting for Agent", "Waiting for Provider"):
        return {
            "task_id": existing[0],
            "status": existing[1],
            "engine": existing[2],
            "assigned_agent": existing[3],
            "duplicate_prevented": True,
        }

    tid = f"e2-{uuid.uuid4().hex[:12]}"
    now = time.time()
    _exec(
        """INSERT INTO ai_task_queue(
            task_id, idempotency_key, task_type, task_status, title, description,
            assigned_agent, assigned_agents_json, assigned_engine, priority,
            progress, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            tid,
            idem if not existing else f"{idem}-{uuid.uuid4().hex[:4]}",
            task_type or plan["task_type"],
            "Queued",
            title.strip()[:200],
            description.strip()[:4000],
            plan["primary_agent"],
            json.dumps(plan["agents"]),
            plan["engine"],
            int(priority),
            0,
            now,
            now,
        ),
    )
    return {
        "task_id": tid,
        "status": "Queued",
        "engine": plan["engine"],
        "agents": plan["agents"],
        "reason": plan["reason"],
        "duplicate_prevented": False,
    }


def get_task(task_id):
    r = _q(
        """SELECT task_id, task_type, task_status, title, description, assigned_agent,
                  assigned_agents_json, assigned_engine, assigned_provider, priority,
                  progress, result_text, error_message, retry_count, estimated_cost,
                  actual_cost, created_at, started_at, completed_at, updated_at
           FROM ai_task_queue WHERE task_id=?""",
        (task_id,),
        one=True,
    )
    if not r:
        return None
    return {
        "task_id": r[0], "task_type": r[1], "task_status": r[2], "title": r[3],
        "description": r[4], "assigned_agent": r[5],
        "assigned_agents": json.loads(r[6] or "[]"),
        "assigned_engine": r[7], "assigned_provider": r[8], "priority": r[9],
        "progress": r[10], "result_text": r[11], "error_message": r[12],
        "retry_count": r[13], "estimated_cost": r[14], "actual_cost": r[15],
        "created_at": r[16], "started_at": r[17], "completed_at": r[18], "updated_at": r[19],
    }


def list_tasks(status=None, limit=30):
    sql = """SELECT task_id, task_type, task_status, title, assigned_agent, assigned_engine,
                    assigned_provider, priority, progress, error_message, retry_count,
                    actual_cost, created_at, started_at, completed_at
             FROM ai_task_queue"""
    args = []
    if status:
        sql += " WHERE task_status=?"
        args.append(status)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(max(1, min(100, int(limit))))
    rows = _q(sql, tuple(args))
    return [
        {
            "task_id": r[0], "task_type": r[1], "task_status": r[2], "title": r[3],
            "assigned_agent": r[4], "assigned_engine": r[5], "assigned_provider": r[6],
            "priority": r[7], "progress": r[8], "error_message": r[9],
            "retry_count": r[10], "actual_cost": r[11], "created_at": r[12],
            "started_at": r[13], "completed_at": r[14],
        }
        for r in rows
    ]


def cancel_task(task_id):
    _exec(
        "UPDATE ai_task_queue SET task_status='Cancelled', updated_at=? WHERE task_id=? AND task_status IN ('Pending','Queued')",
        (time.time(), task_id),
    )
    return {"ok": True, "task_id": task_id}


def queue_stats():
    rows = _q("SELECT task_status, COUNT(*) FROM ai_task_queue GROUP BY task_status")
    counts = {r[0]: r[1] for r in rows}
    return {
        "counts": counts,
        "queued": counts.get("Queued", 0) + counts.get("Pending", 0),
        "processing": counts.get("Processing", 0),
        "completed": counts.get("Completed", 0),
        "failed": counts.get("Failed", 0),
    }


# ==============================================================================
# PHASE 6 — CONTROLLED BACKGROUND WORKER (Single-Worker + Parallel Sub-Agents)
# ==============================================================================
def _claim_next_task(worker_id):
    """Kuyruktan önceliği en yüksek 1 görevi güvenli şekilde sahiplenir."""
    with _worker_lock:
        row = _q(
            """SELECT task_id, task_type, title, description, assigned_agents_json, retry_count, max_retries
               FROM ai_task_queue
               WHERE task_status IN ('Pending', 'Queued')
               ORDER BY priority ASC, created_at ASC
               LIMIT 1""",
            one=True,
        )
        if not row:
            return None
        tid = row[0]
        now = time.time()
        _exec(
            """UPDATE ai_task_queue
               SET task_status='Processing', worker_id=?, started_at=?, progress=10, updated_at=?
               WHERE task_id=? AND task_status IN ('Pending', 'Queued')""",
            (worker_id, now, now, tid),
        )
        return row


def _run_sub_agent(agent_id, title, description, live_ctx, web_ctx, task_id):
    ag = ai_os_core._q(
        "SELECT id, name, role, system_prompt, preferred_task_type, assigned_provider FROM ai_agents WHERE id=?",
        (agent_id,),
        one=True,
    )
    if not ag:
        return None
    ai_os_core._set_agent_state(ag[0], "Working", task_id)
    res = provider_manager.generate(
        system_prompt=ag[3] + live_ctx + web_ctx,
        user_prompt=f"Görev: {title}\nDetay: {description}\nKendi rolün ({ag[2]}) açısından kısa, somut ve doğrulanabilir çıktı üret.",
        task_type=ag[4] or "research",
        preferred_provider=ag[5],
        load_balance=True,
    )
    ai_os_core._set_agent_state(ag[0], "Idle", None)
    return {
        "agent_id": ag[0],
        "name": ag[1],
        "role": ag[2],
        "ok": res.get("ok"),
        "text": res.get("text") if res.get("ok") else f"Hata: {res.get('error')}",
        "provider": res.get("provider"),
        "model": res.get("model"),
        "cost": res.get("est_cost_usd", 0.0),
    }


def process_one_tick(worker_id="e2-worker-1"):
    """Kuyruktan en fazla 1 görev alıp işler (cron veya arka plan thread tarafından çağrılabilir)."""
    if ai_os_core.is_os_paused():
        return {"processed": False, "reason": "AI OS paused"}

    claimed = _claim_next_task(worker_id)
    if not claimed:
        return {"processed": False, "reason": "Queue empty"}

    tid, task_type, title, desc, agents_json, retry_count, max_retries = claimed
    agents = json.loads(agents_json or '["ceo"]')
    live_ctx = ai_os_core.get_live_business_context()

    try:
        # Araştırma göreviyse tek seferlik Tavily/Serper araması yapıp ekiple paylaş
        web_ctx = ""
        if task_type == "research":
            w_res = ai_os_core.quick_web_search(f"{title} {desc[:80]}", max_results=4)
            if w_res:
                web_ctx = f"\n\n[GÜNCEL WEB VERİLERİ]\n{w_res}\n"

        _exec("UPDATE ai_task_queue SET progress=30, updated_at=? WHERE task_id=?", (time.time(), tid))

        has_ceo_wrap = "ceo" in agents and len(agents) > 1
        peers = [a for a in agents if a != "ceo"] if has_ceo_wrap else agents

        results = []
        total_cost = 0.0
        used_providers = set()

        if len(peers) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(peers))) as ex:
                futs = [ex.submit(_run_sub_agent, aid, title, desc, live_ctx, web_ctx, tid) for aid in peers]
                for f in as_completed(futs):
                    r = f.result()
                    if r:
                        results.append(r)
                        total_cost += r.get("cost", 0.0)
                        if r.get("provider"):
                            used_providers.add(r["provider"])
        else:
            for aid in peers:
                r = _run_sub_agent(aid, title, desc, live_ctx, web_ctx, tid)
                if r:
                    results.append(r)
                    total_cost += r.get("cost", 0.0)
                    if r.get("provider"):
                        used_providers.add(r["provider"])

        _exec("UPDATE ai_task_queue SET progress=75, updated_at=? WHERE task_id=?", (time.time(), tid))

        if has_ceo_wrap and results:
            blob = "\n\n".join(f"[{r['name']} - {r['role']}]:\n{r['text']}" for r in results)
            ceo_res = provider_manager.generate(
                system_prompt="You are the AI CEO. Synthesize specialist findings into one concise, realistic Turkish executive report." + live_ctx,
                user_prompt=f"Görev: {title}\nDetay: {desc}\n\nEkip Bulguları:\n{blob}",
                task_type="ceo",
            )
            final_text = ceo_res.get("text") if ceo_res.get("ok") else blob
            total_cost += ceo_res.get("est_cost_usd", 0.0)
            if ceo_res.get("provider"):
                used_providers.add(ceo_res["provider"])
        elif results:
            final_text = "\n\n".join(f"### {r['name']} ({r['role']})\n{r['text']}" for r in results)
        else:
            raise RuntimeError("Hiçbir AI sağlayıcısından yanıt alınamadı.")

        now = time.time()
        _exec(
            """UPDATE ai_task_queue
               SET task_status='Completed', progress=100, result_text=?, assigned_provider=?,
                   actual_cost=?, completed_at=?, updated_at=?
               WHERE task_id=?""",
            (final_text, ",".join(sorted(used_providers)), round(total_cost, 6), now, now, tid),
        )
        return {"processed": True, "task_id": tid, "status": "Completed", "providers": sorted(used_providers)}

    except Exception as e:
        now = time.time()
        err = str(e)[:300]
        if retry_count < max_retries:
            _exec(
                """UPDATE ai_task_queue
                   SET task_status='Queued', retry_count=?, error_message=?, updated_at=?
                   WHERE task_id=?""",
                (retry_count + 1, err, now, tid),
            )
            return {"processed": True, "task_id": tid, "status": "Requeued", "error": err}
        _exec(
            """UPDATE ai_task_queue
               SET task_status='Failed', error_message=?, completed_at=?, updated_at=?
               WHERE task_id=?""",
            (err, now, now, tid),
        )
        return {"processed": True, "task_id": tid, "status": "Failed", "error": err}
