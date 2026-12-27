# -*- coding: utf-8 -*-
"""AI Business Partner 2.0 — CEO Tools & Additive Orchestration Schema (Paket 1)

Mevcut tablolara ve çalışan modüllere dokunmadan:
- ceo_plans
- ceo_approvals
- ceo_daily_targets
- ceo_audit_log
tablolarını oluşturur ve güvenli, denetlenebilir backend araçları sunar.
"""
import contextlib
import json
import sqlite3
import threading
import time
import uuid

import ai_engine_v2
import ai_lounge_core
import ai_os_core

_tools_lock = threading.Lock()
_tools_inited = set()

# 7 durumlu resmi ajan görev makinesi
AGENT_STATES = (
    "IDLE",
    "ASSIGNED",
    "WORKING",
    "WAITING",
    "REVIEWING",
    "COMPLETED",
    "ERROR",
)

CEO_SCHEMA = """
CREATE TABLE IF NOT EXISTS ceo_plans(
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    objective TEXT DEFAULT '',
    status TEXT DEFAULT 'ACTIVE',
    steps_json TEXT DEFAULT '[]',
    assigned_agents_json TEXT DEFAULT '[]',
    created_by TEXT DEFAULT 'ai_ceo',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ceo_approvals(
    id TEXT PRIMARY KEY,
    plan_id TEXT,
    agent_id TEXT DEFAULT 'ceo',
    action_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    payload_json TEXT DEFAULT '{}',
    status TEXT DEFAULT 'PENDING',
    decision_note TEXT DEFAULT '',
    decided_by TEXT,
    created_at REAL NOT NULL,
    decided_at REAL
);
CREATE TABLE IF NOT EXISTS ceo_daily_targets(
    id TEXT PRIMARY KEY,
    target_date TEXT NOT NULL,
    metric_name TEXT NOT NULL,
    target_value REAL DEFAULT 0,
    actual_value REAL DEFAULT 0,
    status TEXT DEFAULT 'IN_PROGRESS',
    notes TEXT DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ceo_audit_log(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target_type TEXT DEFAULT '',
    target_id TEXT DEFAULT '',
    details_json TEXT DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ceo_approvals_status ON ceo_approvals(status, created_at);
CREATE INDEX IF NOT EXISTS idx_ceo_targets_date ON ceo_daily_targets(target_date);
"""


@contextlib.contextmanager
def get_ceo_db():
    """ai_os_core içindeki PostgreSQL pool veya SQLite bağlantısını paylaşır."""
    use_pg = ai_os_core.is_postgres()
    key = ai_os_core._pg_url() if use_pg else ai_os_core._db_path()
    with _tools_lock:
        first = key not in _tools_inited
        _tools_inited.add(key)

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
            con.executescript(CEO_SCHEMA)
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
    with get_ceo_db() as con:
        rows = con.execute(sql, args).fetchall()
        return (rows[0] if rows else None) if one else rows


def _exec(sql, args=()):
    with get_ceo_db() as con:
        return con.execute(sql, args).lastrowid


def log_audit(actor, action, target_type="", target_id="", details=None):
    _exec(
        """INSERT INTO ceo_audit_log(actor, action, target_type, target_id, details_json, created_at)
           VALUES(?,?,?,?,?,?)""",
        (
            str(actor),
            str(action),
            str(target_type),
            str(target_id),
            json.dumps(details or {}, ensure_ascii=False),
            time.time(),
        ),
    )


def set_agent_lifecycle_state(agent_id, state, task_id=None):
    """23 ajanın durumunu 7 durumlu görev makinesine göre günceller."""
    st = str(state or "IDLE").upper()
    if st not in AGENT_STATES:
        st = "IDLE"
    ai_os_core._set_agent_state(agent_id, st, task_id)
    log_audit("ceo_orchestrator", "agent_state_change", "agent", agent_id, {"state": st, "task_id": task_id})
    return {"agent_id": agent_id, "state": st, "task_id": task_id}


def create_plan(title, objective="", steps=None, assigned_agents=None, created_by="ai_ceo"):
    pid = f"plan-{uuid.uuid4().hex[:10]}"
    now = time.time()
    steps = steps or []
    assigned_agents = assigned_agents or ["ceo"]
    _exec(
        """INSERT INTO ceo_plans(id, title, objective, status, steps_json, assigned_agents_json, created_by, created_at, updated_at)
           VALUES(?,?,?,'ACTIVE',?,?,?,?,?)""",
        (
            pid,
            title.strip()[:200],
            objective.strip()[:1500],
            json.dumps(steps, ensure_ascii=False),
            json.dumps(assigned_agents, ensure_ascii=False),
            created_by,
            now,
            now,
        ),
    )
    log_audit(created_by, "create_plan", "plan", pid, {"title": title, "agents": assigned_agents})
    return {
        "id": pid,
        "title": title,
        "objective": objective,
        "status": "ACTIVE",
        "steps": steps,
        "assigned_agents": assigned_agents,
        "created_at": now,
    }


def list_plans(limit=20):
    rows = _q(
        """SELECT id, title, objective, status, steps_json, assigned_agents_json, created_by, created_at, updated_at
           FROM ceo_plans ORDER BY updated_at DESC LIMIT ?""",
        (max(1, min(100, int(limit))),),
    )
    return [
        {
            "id": r[0], "title": r[1], "objective": r[2], "status": r[3],
            "steps": json.loads(r[4] or "[]"),
            "assigned_agents": json.loads(r[5] or "[]"),
            "created_by": r[6], "created_at": r[7], "updated_at": r[8],
        }
        for r in rows
    ]


def request_approval(action_type, summary, payload=None, plan_id=None, agent_id="ceo"):
    """Kurucu onayı gerektiren dışa dönük veya maliyetli işlemler için onay kaydı açar."""
    aid = f"appr-{uuid.uuid4().hex[:10]}"
    now = time.time()
    _exec(
        """INSERT INTO ceo_approvals(id, plan_id, agent_id, action_type, summary, payload_json, status, created_at)
           VALUES(?,?,?,?,?,?,'PENDING',?)""",
        (
            aid,
            plan_id,
            agent_id,
            str(action_type)[:80],
            str(summary)[:500],
            json.dumps(payload or {}, ensure_ascii=False),
            now,
        ),
    )
    log_audit(agent_id, "request_approval", "approval", aid, {"action_type": action_type, "plan_id": plan_id})
    return {"id": aid, "status": "PENDING", "action_type": action_type, "summary": summary, "created_at": now}


def list_approvals(status=None, limit=30):
    if status:
        rows = _q(
            """SELECT id, plan_id, agent_id, action_type, summary, payload_json, status, decision_note, decided_by, created_at, decided_at
               FROM ceo_approvals WHERE status=? ORDER BY created_at DESC LIMIT ?""",
            (status.upper(), max(1, min(100, int(limit)))),
        )
    else:
        rows = _q(
            """SELECT id, plan_id, agent_id, action_type, summary, payload_json, status, decision_note, decided_by, created_at, decided_at
               FROM ceo_approvals ORDER BY created_at DESC LIMIT ?""",
            (max(1, min(100, int(limit))),),
        )
    return [
        {
            "id": r[0], "plan_id": r[1], "agent_id": r[2], "action_type": r[3],
            "summary": r[4], "payload": json.loads(r[5] or "{}"),
            "status": r[6], "decision_note": r[7], "decided_by": r[8],
            "created_at": r[9], "decided_at": r[10],
        }
        for r in rows
    ]


def decide_approval(approval_id, decision, note="", decided_by="founder"):
    dec = str(decision or "").upper()
    if dec not in ("APPROVED", "REJECTED"):
        return {"error": "Geçersiz karar. APPROVED veya REJECTED olmalı."}
    now = time.time()
    _exec(
        """UPDATE ceo_approvals
           SET status=?, decision_note=?, decided_by=?, decided_at=?
           WHERE id=?""",
        (dec, note.strip()[:500], decided_by, now, approval_id),
    )
    log_audit(decided_by, "decide_approval", "approval", approval_id, {"decision": dec, "note": note})
    return {"ok": True, "id": approval_id, "status": dec, "decided_at": now}


def upsert_daily_target(metric_name, target_value, actual_value=0, notes="", target_date=None):
    tdate = target_date or time.strftime("%Y-%m-%d")
    now = time.time()
    existing = _q(
        "SELECT id FROM ceo_daily_targets WHERE target_date=? AND LOWER(metric_name)=LOWER(?)",
        (tdate, metric_name.strip()),
        one=True,
    )
    status = "COMPLETED" if float(actual_value) >= float(target_value) and float(target_value) > 0 else "IN_PROGRESS"
    if existing:
        tid = existing[0]
        _exec(
            """UPDATE ceo_daily_targets
               SET target_value=?, actual_value=?, status=?, notes=?, updated_at=?
               WHERE id=?""",
            (float(target_value), float(actual_value), status, notes.strip()[:400], now, tid),
        )
        return {"id": tid, "target_date": tdate, "metric_name": metric_name, "status": status, "updated": True}

    tid = f"tgt-{uuid.uuid4().hex[:10]}"
    _exec(
        """INSERT INTO ceo_daily_targets(id, target_date, metric_name, target_value, actual_value, status, notes, created_at, updated_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (tid, tdate, metric_name.strip()[:120], float(target_value), float(actual_value), status, notes.strip()[:400], now, now),
    )
    return {"id": tid, "target_date": tdate, "metric_name": metric_name, "status": status, "updated": False}


def get_daily_report(target_date=None):
    """Tüm modüllerden (CRM/OS/Engine 2.0/Lounge/CEO) birleşik günlük rapor döner."""
    tdate = target_date or time.strftime("%Y-%m-%d")
    targets = _q(
        "SELECT id, metric_name, target_value, actual_value, status, notes FROM ceo_daily_targets WHERE target_date=?",
        (tdate,),
    )
    pending_approvals = list_approvals(status="PENDING", limit=20)
    queue_summary = ai_engine_v2.queue_stats()
    lounge_summary = ai_lounge_core.generate_daily_summary()
    return {
        "date": tdate,
        "generated_at": time.time(),
        "daily_targets": [
            {"id": r[0], "metric": r[1], "target": r[2], "actual": r[3], "status": r[4], "notes": r[5]}
            for r in targets
        ],
        "pending_approvals_count": len(pending_approvals),
        "pending_approvals": pending_approvals[:5],
        "engine2_queue": queue_summary,
        "lounge_summary": lounge_summary,
    }


def dispatch_to_engine2(title, description="", agent_id=None, priority=5, task_type=None):
    """CEO üzerinden Engine 2.0 kalıcı görev kuyruğuna görev gönderir ve ajanı ASSIGNED yapar."""
    res = ai_engine_v2.enqueue_task(
        title=title,
        description=description,
        agent_id=agent_id,
        priority=priority,
        task_type=task_type,
    )
    if res.get("task_id"):
        for aid in res.get("agents", [agent_id or "ceo"]):
            set_agent_lifecycle_state(aid, "ASSIGNED", res["task_id"])
        log_audit("ai_ceo", "dispatch_engine2", "task", res["task_id"], {"title": title, "agents": res.get("agents", [])})
    return res
