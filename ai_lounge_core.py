# -*- coding: utf-8 -*-
"""AI Executive Lounge — Persistent Group Communication, Company Memory & Decision Log"""
import contextlib
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

import ai_os_core

_lounge_lock = threading.Lock()
_lounge_inited = set()

ALLOWED_EXTS = {".pdf", ".docx", ".xlsx", ".csv", ".txt", ".md", ".png", ".jpg", ".jpeg", ".webp"}
DEFAULT_LOUNGE_AGENTS = ["ceo", "coo", "exec_assistant", "head_research", "cso", "cmo", "cfo"]

LOUNGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation_rooms(
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT DEFAULT '',
    room_type TEXT DEFAULT 'project',
    project_tag TEXT DEFAULT '',
    access_mode TEXT DEFAULT 'private',
    is_archived INTEGER DEFAULT 0,
    created_by TEXT DEFAULT 'founder',
    created_at REAL NOT NULL,
    last_activity_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS conversation_participants(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    role_in_room TEXT DEFAULT 'member',
    is_active INTEGER DEFAULT 1,
    added_at REAL NOT NULL,
    removed_at REAL,
    UNIQUE(room_id, agent_id)
);
CREATE TABLE IF NOT EXISTS conversation_messages(
    id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    parent_message_id TEXT,
    author_type TEXT NOT NULL,
    author_id TEXT NOT NULL,
    author_name TEXT NOT NULL,
    author_role TEXT DEFAULT '',
    content TEXT NOT NULL,
    message_type TEXT DEFAULT 'chat',
    reply_mode TEXT DEFAULT 'auto',
    provider TEXT,
    model TEXT,
    task_ref_id TEXT,
    decision_ref_id TEXT,
    is_read INTEGER DEFAULT 1,
    edited_at REAL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS message_revisions(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL,
    previous_content TEXT NOT NULL,
    edited_by TEXT NOT NULL,
    reason TEXT DEFAULT '',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS message_attachments(
    id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    message_id TEXT,
    original_filename TEXT NOT NULL,
    stored_filename TEXT NOT NULL,
    mime_type TEXT DEFAULT '',
    size_bytes INTEGER DEFAULT 0,
    extracted_text TEXT DEFAULT '',
    uploaded_by TEXT DEFAULT 'founder',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS conversation_decisions(
    id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    message_id TEXT,
    title TEXT NOT NULL,
    description TEXT DEFAULT '',
    participants_json TEXT DEFAULT '[]',
    evidence TEXT DEFAULT '',
    responsible_agent_id TEXT DEFAULT 'ceo',
    follow_up_tasks TEXT DEFAULT '',
    status TEXT DEFAULT 'Proposed',
    approved_by TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS conversation_memory_references(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    source_room_id TEXT,
    source_message_id TEXT,
    source_decision_id TEXT,
    snippet TEXT NOT NULL,
    relevance_score REAL DEFAULT 1.0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS conversation_audit_logs(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target_type TEXT,
    target_id TEXT,
    details_json TEXT DEFAULT '{}',
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_lounge_msg_room_ts ON conversation_messages(room_id, created_at);
CREATE INDEX IF NOT EXISTS idx_lounge_part_room ON conversation_participants(room_id, is_active);
CREATE INDEX IF NOT EXISTS idx_lounge_part_agent ON conversation_participants(agent_id);
CREATE INDEX IF NOT EXISTS idx_lounge_rooms_type ON conversation_rooms(room_type, is_archived, last_activity_at);
CREATE INDEX IF NOT EXISTS idx_lounge_dec_room ON conversation_decisions(room_id, status);
CREATE INDEX IF NOT EXISTS idx_lounge_mem_msg ON conversation_memory_references(message_id);
"""

SEED_ROOMS = [
    ("exec-lounge", "Executive Lounge", "Permanent headquarters for daily Founder & C-suite discussions.", "lounge", "company"),
    ("hold-startup", "HOLD Startup", "Strategy, pricing, patents, and product roadmap for HOLD.", "project", "HOLD"),
    ("ai-bp-dev", "AI Business Partner Development", "Architecture, automation, and agent workforce planning.", "project", "AI-BP"),
    ("sales-strategy", "Sales Strategy", "Holmesburg outreach, lead qualification, and closing playbooks.", "department", "sales"),
    ("marketing-dept", "Marketing Department", "Campaigns, creative direction, copy, and video concepts.", "department", "marketing"),
    ("financial-planning", "Financial Planning", "Pricing tiers, margins, API cost monitoring, and budgets.", "department", "finance"),
]


def _uploads_dir():
    d = os.path.join(ai_os_core._data_dir(), "lounge_uploads")
    os.makedirs(d, exist_ok=True)
    return d


def _backups_dir():
    d = os.path.join(ai_os_core._data_dir(), "db_backups")
    os.makedirs(d, exist_ok=True)
    return d


@contextlib.contextmanager
def get_lounge_db():
    use_pg = ai_os_core.is_postgres()
    key = ai_os_core._pg_url() if use_pg else ai_os_core._db_path()
    with _lounge_lock:
        first = key not in _lounge_inited
        _lounge_inited.add(key)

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
            con.executescript(LOUNGE_SCHEMA)
            now = time.time()
            for rid, title, desc, rtype, ptag in SEED_ROOMS:
                con.execute(
                    """INSERT OR IGNORE INTO conversation_rooms(
                        id, title, description, room_type, project_tag, access_mode, is_archived, created_by, created_at, last_activity_at
                    ) VALUES(?,?,?,?,?,'private',0,'system',?,?)""",
                    (rid, title, desc, rtype, ptag, now, now),
                )
                for aid in DEFAULT_LOUNGE_AGENTS:
                    con.execute(
                        """INSERT OR IGNORE INTO conversation_participants(room_id, agent_id, role_in_room, is_active, added_at)
                           VALUES(?,?,?,1,?)""",
                        (rid, aid, "lead" if aid == "ceo" else "member", now),
                    )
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
    with get_lounge_db() as con:
        rows = con.execute(sql, args).fetchall()
        return (rows[0] if rows else None) if one else rows


def _exec(sql, args=()):
    with get_lounge_db() as con:
        return con.execute(sql, args).lastrowid


def audit(room_id, actor, action, target_type="", target_id="", details=None):
    _exec(
        """INSERT INTO conversation_audit_logs(room_id, actor, action, target_type, target_id, details_json, created_at)
           VALUES(?,?,?,?,?,?,?)""",
        (room_id, actor, action, target_type, target_id, json.dumps(details or {}, ensure_ascii=False), time.time()),
    )


def backup_database():
    """Creates a timestamped SQLite backup copy in db_backups."""
    if ai_os_core.is_postgres():
        return "postgres_managed_by_supabase"
    src = ai_os_core._db_path()
    dst = os.path.join(_backups_dir(), f"partner_v2_{time.strftime('%Y%m%d_%H%M%S')}.sqlite")
    shutil.copy2(src, dst)
    return dst


# ==============================================================================
# ROOMS & PARTICIPANTS
# ==============================================================================
def list_rooms(include_archived=False, search=""):
    sql = """
        SELECT r.id, r.title, r.description, r.room_type, r.project_tag, r.access_mode,
               r.is_archived, r.created_at, r.last_activity_at,
               COALESCE(p.pcount, 0), COALESCE(m.mcount, 0)
        FROM conversation_rooms r
        LEFT JOIN (
            SELECT room_id, COUNT(*) AS pcount
            FROM conversation_participants
            WHERE is_active=1
            GROUP BY room_id
        ) p ON p.room_id = r.id
        LEFT JOIN (
            SELECT room_id, COUNT(*) AS mcount
            FROM conversation_messages
            GROUP BY room_id
        ) m ON m.room_id = r.id
        WHERE 1=1
    """
    args = []
    if not include_archived:
        sql += " AND r.is_archived=0"
    if search.strip():
        sql += " AND (LOWER(r.title) LIKE ? OR LOWER(r.description) LIKE ? OR LOWER(r.project_tag) LIKE ?)"
        like = f"%{search.strip().lower()}%"
        args.extend([like, like, like])
    sql += " ORDER BY CASE WHEN r.id='exec-lounge' THEN 0 ELSE 1 END, r.last_activity_at DESC"
    rows = _q(sql, tuple(args))
    return [
        {
            "id": r[0], "title": r[1], "description": r[2], "room_type": r[3],
            "project_tag": r[4], "access_mode": r[5], "is_archived": bool(r[6]),
            "created_at": r[7], "last_activity_at": r[8],
            "participant_count": r[9], "message_count": r[10],
        }
        for r in rows
    ]


def create_room(title, description="", room_type="project", project_tag="", agent_ids=None, created_by="founder"):
    rid = f"{re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')[:24]}-{uuid.uuid4().hex[:6]}"
    now = time.time()
    _exec(
        """INSERT INTO conversation_rooms(id, title, description, room_type, project_tag, access_mode, is_archived, created_by, created_at, last_activity_at)
           VALUES(?,?,?,?,?,'private',0,?,?,?)""",
        (rid, title.strip()[:120], description.strip()[:500], room_type, project_tag.strip()[:60], created_by, now, now),
    )
    for aid in (agent_ids or DEFAULT_LOUNGE_AGENTS):
        _exec(
            """INSERT OR IGNORE INTO conversation_participants(room_id, agent_id, role_in_room, is_active, added_at)
               VALUES(?,?,?,1,?)""",
            (rid, aid, "lead" if aid == "ceo" else "member", now),
        )
    audit(rid, created_by, "create_room", "room", rid, {"title": title, "room_type": room_type})
    return {"id": rid, "title": title, "room_type": room_type, "created_at": now}


def archive_room(room_id, archived=True, actor="founder"):
    _exec("UPDATE conversation_rooms SET is_archived=?, last_activity_at=? WHERE id=?", (1 if archived else 0, time.time(), room_id))
    audit(room_id, actor, "archive_room" if archived else "restore_room", "room", room_id)
    return {"ok": True, "room_id": room_id, "is_archived": archived}


def get_room_participants(room_id, active_only=True):
    sql = """SELECT p.agent_id, p.role_in_room, p.is_active, a.name, a.role, a.department_id, a.status
             FROM conversation_participants p
             JOIN ai_agents a ON a.id = p.agent_id
             WHERE p.room_id=?"""
    if active_only:
        sql += " AND p.is_active=1"
    rows = _q(sql, (room_id,))
    return [
        {
            "agent_id": r[0], "role_in_room": r[1], "is_active": bool(r[2]),
            "name": r[3], "role": r[4], "department_id": r[5], "status": r[6],
        }
        for r in rows
    ]


def add_participant(room_id, agent_id, actor="founder"):
    now = time.time()
    _exec(
        """INSERT INTO conversation_participants(room_id, agent_id, role_in_room, is_active, added_at, removed_at)
           VALUES(?,?,'member',1,?,NULL)
           ON CONFLICT(room_id, agent_id) DO UPDATE SET is_active=1, removed_at=NULL""",
        (room_id, agent_id, now),
    )
    audit(room_id, actor, "add_participant", "agent", agent_id)
    return {"ok": True, "room_id": room_id, "agent_id": agent_id}


def remove_participant(room_id, agent_id, actor="founder"):
    """Removes agent from future replies without deleting any historical messages."""
    _exec(
        "UPDATE conversation_participants SET is_active=0, removed_at=? WHERE room_id=? AND agent_id=?",
        (time.time(), room_id, agent_id),
    )
    audit(room_id, actor, "remove_participant", "agent", agent_id)
    return {"ok": True, "room_id": room_id, "agent_id": agent_id}


# ==============================================================================
# COMPANY MEMORY RETRIEVAL (With Citations)
# ==============================================================================
def retrieve_company_memory(query_text, exclude_room_id=None, limit=5):
    tokens = [t.lower() for t in re.findall(r"[a-zA-Z0-9çğıöşüÇĞİÖŞÜ]+", query_text or "") if len(t) >= 3]
    if not tokens:
        return []
    stop = {"ve", "ile", "bir", "bu", "da", "de", "ne", "mi", "mu", "için", "gibi", "olan", "the", "and", "for", "with", "that", "this", "what", "how", "our", "are"}
    keywords = [t for t in tokens if t not in stop][:8]
    if not keywords:
        return []

    like_clauses = " OR ".join("LOWER(m.content) LIKE ?" for _ in keywords)
    args = [f"%{kw}%" for kw in keywords]
    sql = f"""SELECT m.id, m.room_id, r.title, m.author_name, m.content, m.created_at
              FROM conversation_messages m
              JOIN conversation_rooms r ON r.id = m.room_id
              WHERE ({like_clauses})"""
    if exclude_room_id:
        sql += " AND m.room_id != ?"
        args.append(exclude_room_id)
    sql += " ORDER BY m.created_at DESC LIMIT ?"
    args.append(limit)
    rows = _q(sql, tuple(args))
    memories = [
        {
            "source_type": "message",
            "source_room_id": r[1],
            "source_room_title": r[2],
            "source_message_id": r[0],
            "author_name": r[3],
            "snippet": r[4][:280],
            "created_at": r[5],
        }
        for r in rows
    ]

    # Also search saved company decisions
    d_clauses = " OR ".join("(LOWER(title) LIKE ? OR LOWER(description) LIKE ?)" for _ in keywords[:4])
    d_args = []
    for kw in keywords[:4]:
        d_args.extend([f"%{kw}%", f"%{kw}%"])
    d_rows = _q(
        f"SELECT id, room_id, title, description, status, updated_at FROM conversation_decisions WHERE ({d_clauses}) ORDER BY updated_at DESC LIMIT 3",
        tuple(d_args),
    )
    for d in d_rows:
        memories.append({
            "source_type": "decision",
            "source_room_id": d[1],
            "source_decision_id": d[0],
            "title": d[2],
            "snippet": f"[{d[4]}] {d[2]}: {d[3][:220]}",
            "created_at": d[5],
        })
    return memories[:limit + 2]


# ==============================================================================
# MESSAGES (Append-Only + Revision History + Search + Pagination, No N+1)
# ==============================================================================
def list_messages(room_id, limit=50, offset=0):
    rows = _q(
        """SELECT id, room_id, parent_message_id, author_type, author_id, author_name, author_role,
                  content, message_type, reply_mode, provider, model, task_ref_id, decision_ref_id,
                  edited_at, created_at
           FROM conversation_messages
           WHERE room_id=? ORDER BY created_at ASC LIMIT ? OFFSET ?""",
        (room_id, max(1, min(200, int(limit))), max(0, int(offset))),
    )
    if not rows:
        return []

    msg_ids = [r[0] for r in rows]
    placeholders = ",".join("?" for _ in msg_ids)

    atts_by_msg = {mid: [] for mid in msg_ids}
    for a in _q(
        f"SELECT message_id, id, original_filename, mime_type, size_bytes FROM message_attachments WHERE message_id IN ({placeholders})",
        tuple(msg_ids),
    ):
        atts_by_msg[a[0]].append({"id": a[1], "filename": a[2], "mime_type": a[3], "size_bytes": a[4]})

    mems_by_msg = {mid: [] for mid in msg_ids}
    for m in _q(
        f"SELECT message_id, source_room_id, source_message_id, source_decision_id, snippet FROM conversation_memory_references WHERE message_id IN ({placeholders})",
        tuple(msg_ids),
    ):
        mems_by_msg[m[0]].append({
            "source_room_id": m[1], "source_message_id": m[2], "source_decision_id": m[3], "snippet": m[4]
        })

    return [
        {
            "id": r[0], "room_id": r[1], "parent_message_id": r[2],
            "author_type": r[3], "author_id": r[4], "author_name": r[5], "author_role": r[6],
            "content": r[7], "message_type": r[8], "reply_mode": r[9],
            "provider": r[10], "model": r[11], "task_ref_id": r[12], "decision_ref_id": r[13],
            "edited_at": r[14], "created_at": r[15],
            "attachments": atts_by_msg.get(r[0], []),
            "memory_refs": mems_by_msg.get(r[0], []),
        }
        for r in rows
    ]


def edit_message_with_revision(message_id, new_content, actor="founder", reason="edit"):
    """Append-only edit: saves old version in message_revisions before updating."""
    row = _q("SELECT room_id, content FROM conversation_messages WHERE id=?", (message_id,), one=True)
    if not row:
        return {"error": "Message not found."}
    room_id, prev = row
    now = time.time()
    _exec(
        "INSERT INTO message_revisions(message_id, previous_content, edited_by, reason, created_at) VALUES(?,?,?,?,?)",
        (message_id, prev, actor, reason, now),
    )
    _exec("UPDATE conversation_messages SET content=?, edited_at=? WHERE id=?", (new_content.strip(), now, message_id))
    audit(room_id, actor, "edit_message", "message", message_id, {"reason": reason})
    return {"ok": True, "id": message_id, "edited_at": now}


def search_history(query, room_id=None, limit=30):
    if not (query or "").strip():
        return []
    like = f"%{query.strip().lower()}%"
    sql = """SELECT m.id, m.room_id, r.title, m.author_name, m.content, m.created_at
             FROM conversation_messages m
             JOIN conversation_rooms r ON r.id = m.room_id
             WHERE LOWER(m.content) LIKE ?"""
    args = [like]
    if room_id:
        sql += " AND m.room_id=?"
        args.append(room_id)
    sql += " ORDER BY m.created_at DESC LIMIT ?"
    args.append(max(1, min(100, int(limit))))
    rows = _q(sql, tuple(args))
    return [
        {"id": r[0], "room_id": r[1], "room_title": r[2], "author_name": r[3], "content": r[4][:300], "created_at": r[5]}
        for r in rows
    ]


# ==============================================================================
# REAL MULTI-AGENT CONVERSATION ENGINE (@Everyone, @AI CEO & Parallel Cross-Talk)
# ==============================================================================
def _resolve_target_agents(room_id, content, reply_mode="auto", selected_agent_ids=None):
    active = get_room_participants(room_id, active_only=True)
    active_ids = [p["agent_id"] for p in active]
    if reply_mode == "none":
        return []
    if reply_mode == "selected" and selected_agent_ids:
        return [aid for aid in selected_agent_ids if aid in active_ids][:10]
    if reply_mode == "all":
        return active_ids[:10]

    low = (content or "").lower()

    # @Everyone -> Bütün yönetim kadrosu konuşmaya katılır
    if "@everyone" in low or "@herkes" in low or "@all" in low:
        return active_ids

    # @AI CEO özel tetikleyicisi
    mentioned = []
    if "@ai ceo" in low or "@aiceo" in low or "@ceo" in low:
        if "ceo" in active_ids:
            mentioned.append("ceo")

    # Diğer @AgentName etiketlemeleri
    for p in active:
        if p["agent_id"] in mentioned:
            continue
        aid_l = p["agent_id"].lower()
        name_l = p["name"].lower().replace(" ", "")
        if f"@{aid_l}" in low or f"@{name_l}" in low.replace(" ", ""):
            mentioned.append(p["agent_id"])
    if mentioned:
        return mentioned[:6]

    # Akıllı konu yönlendirmesi (birden fazla ajan seçilerek gerçek tartışma başlar)
    if re.search(r"\b(strateji|strategy|hold|şirket|company|genel|değerlendir|evaluate|plan)\b", low):
        preferred = ["cfo", "coo", "head_research", "cmo", "exec_assistant", "ceo"]
        return [aid for aid in preferred if aid in active_ids][:6]
    if re.search(r"\b(fiyat|bütçe|maliyet|kâr|roi|pricing|budget|cost|revenue|finance)\b", low):
        return [aid for aid in ["cfo", "cso", "ceo"] if aid in active_ids]
    if re.search(r"\b(satış|müşteri|lead|dm|email|outreach|sales|crm)\b", low):
        return [aid for aid in ["cso", "sales_strategist", "cmo", "ceo"] if aid in active_ids][:3]
    if re.search(r"\b(reklam|kampanya|video|görsel|higgsfield|marketing|brand)\b", low):
        return [aid for aid in ["cmo", "creative_director", "cfo", "ceo"] if aid in active_ids][:3]
    if re.search(r"\b(rakip|pazar|araştır|competitor|market|research)\b", low):
        return [aid for aid in ["head_research", "market_analyst", "ceo"] if aid in active_ids][:3]
    if re.search(r"\b(özet|summary|karar|decision|toplantı|görev|task)\b", low):
        return [aid for aid in ["exec_assistant", "ceo"] if aid in active_ids][:2]

    return ["ceo"] if "ceo" in active_ids else active_ids[:1]


def post_message_and_respond(room_id, content, reply_mode="auto", selected_agent_ids=None, parent_message_id=None, attachment_ids=None, actor="founder"):
    if ai_os_core.is_os_paused():
        return {"error": "AI OS is currently paused. Resume agents to continue."}

    room = _q("SELECT id, title, description, project_tag FROM conversation_rooms WHERE id=?", (room_id,), one=True)
    if not room:
        return {"error": "Conversation room not found."}

    now = time.time()
    founder_msg_id = f"msg-{uuid.uuid4().hex[:12]}"
    _exec(
        """INSERT INTO conversation_messages(
            id, room_id, parent_message_id, author_type, author_id, author_name, author_role,
            content, message_type, reply_mode, is_read, created_at
        ) VALUES(?,?,?,'founder','founder','Founder','Founder',?,'chat',?,1,?)""",
        (founder_msg_id, room_id, parent_message_id, content.strip(), reply_mode, now),
    )
    _exec("UPDATE conversation_rooms SET last_activity_at=? WHERE id=?", (now, room_id))

    # Bind uploaded attachments if any
    att_context = ""
    for aid in (attachment_ids or []):
        _exec("UPDATE message_attachments SET message_id=? WHERE id=? AND room_id=?", (founder_msg_id, aid, room_id))
        att = _q("SELECT original_filename, extracted_text FROM message_attachments WHERE id=?", (aid,), one=True)
        if att and att[1]:
            att_context += f"\n[ATTACHED FILE: {att[0]}]\n{att[1][:1800]}\n"

    # Retrieve permanent company memory from prior rooms & decisions
    memories = retrieve_company_memory(content, exclude_room_id=room_id, limit=4)
    for m in memories:
        _exec(
            """INSERT INTO conversation_memory_references(room_id, message_id, source_room_id, source_message_id, source_decision_id, snippet, created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (room_id, founder_msg_id, m.get("source_room_id"), m.get("source_message_id"), m.get("source_decision_id"), m["snippet"], now),
        )

    mem_block = "\n".join(f"- [{m['source_type']}] {m['snippet']}" for m in memories) if memories else "No prior cross-room memories matched."
    live_ctx = ai_os_core.get_live_business_context()

    # Recent room history so agents genuinely interact with prior turns
    hist_rows = _q(
        """SELECT author_name, author_role, content FROM conversation_messages
           WHERE room_id=? ORDER BY created_at DESC LIMIT 12""",
        (room_id,),
    )[::-1]
    history_text = "\n".join(f"[{h[0]} ({h[1]})]: {h[2][:500]}" for h in hist_rows)

    targets = _resolve_target_agents(room_id, content, reply_mode=reply_mode, selected_agent_ids=selected_agent_ids)
    replies = []

    def _call_single_agent(agent_id, prior_summary=""):
        ag = _q(
            "SELECT id, name, role, system_prompt, preferred_task_type, assigned_provider, assigned_model FROM ai_agents WHERE id=?",
            (agent_id,),
            one=True,
        )
        if not ag:
            return None
        prov, model = ai_os_core.AIProviderManager.route(ag[4], ag[5], ag[6])
        if not prov:
            return None

        ai_os_core._set_agent_state(ag[0], "Working", room_id)
        is_ceo_wrap = (ag[0] == "ceo" and bool(prior_summary))
        ceo_instruction = (
            "\nAs AI CEO, directly synthesize the executives' viewpoints above, call out genuine disagreements between them, "
            "and deliver a clear final management evaluation for the Founder."
            if is_ceo_wrap else ""
        )
        user_prompt = (
            f"Room: {room[1]} ({room[2]})\n"
            f"Recent Room History:\n{history_text}\n\n"
            f"Retrieved Company Memory (cite when relevant):\n{mem_block}\n"
            f"{att_context}\n"
            f"{f'Live Discussion Earlier In This Turn (RESPOND DIRECTLY TO YOUR PEERS):\n{prior_summary}\n\n' if prior_summary else ''}"
            f"Latest Founder Message:\n{content}\n\n"
            "Respond naturally in Turkish from your own executive role. "
            "If another executive spoke above, explicitly reference them by name — agree, push back, or raise a risk/counter-point. "
            "Do NOT just give a generic standalone answer; treat this as a real executive room debate. "
            "Never invent facts or historical decisions."
            f"{ceo_instruction}"
        )
        res = ai_os_core.AIProviderManager.call(
            prov, model, ag[3] + live_ctx, user_prompt, agent_id=ag[0], task_id=room_id
        )
        ai_os_core._set_agent_state(ag[0], "Idle", None)

        reply_text = res.get("text") if res.get("ok") else f"[Provider error: {res.get('error')}]"
        rmsg_id = f"msg-{uuid.uuid4().hex[:12]}"
        rts = time.time()
        _exec(
            """INSERT INTO conversation_messages(
                id, room_id, parent_message_id, author_type, author_id, author_name, author_role,
                content, message_type, reply_mode, provider, model, is_read, created_at
            ) VALUES(?,?,?,'agent',?,?,?,?,'chat',?,?,?,1,?)""",
            (rmsg_id, room_id, founder_msg_id, ag[0], ag[1], ag[2], reply_text, reply_mode, res.get("provider", prov), res.get("model", model), rts),
        )
        _exec("UPDATE conversation_rooms SET last_activity_at=? WHERE id=?", (rts, room_id))
        return {
            "id": rmsg_id, "room_id": room_id, "parent_message_id": founder_msg_id,
            "author_type": "agent", "author_id": ag[0], "author_name": ag[1], "author_role": ag[2],
            "content": reply_text, "provider": res.get("provider", prov), "model": res.get("model", model),
            "created_at": rts,
        }

    # Önce CEO dışındaki yöneticileri paralel çalıştır, ardından CEO varsa özetlet
    has_ceo = "ceo" in targets and len(targets) > 1
    peer_targets = [t for t in targets if t != "ceo"] if has_ceo else targets

    if len(peer_targets) > 1:
        with ThreadPoolExecutor(max_workers=min(6, len(peer_targets))) as ex:
            futures = [ex.submit(_call_single_agent, aid) for aid in peer_targets]
            for fut in as_completed(futures):
                item = fut.result()
                if item:
                    replies.append(item)
    else:
        for aid in peer_targets:
            item = _call_single_agent(aid)
            if item:
                replies.append(item)

    if has_ceo:
        prior_text = "\n".join(
            f"[{r['author_name']} — {r['author_role']}]: {r['content'][:600]}"
            for r in replies
        )
        ceo_item = _call_single_agent("ceo", prior_summary=prior_text)
        if ceo_item:
            replies.append(ceo_item)

    return {
        "founder_message": {
            "id": founder_msg_id, "room_id": room_id, "author_type": "founder",
            "author_id": "founder", "author_name": "Founder", "content": content,
            "created_at": now, "memory_refs": memories,
        },
        "replies": replies,
        "memories_used": memories,
    }


# ==============================================================================
# DECISIONS & ATTACHMENTS & DAILY SUMMARY
# ==============================================================================
def list_decisions(room_id=None):
    if room_id:
        rows = _q(
            "SELECT id, room_id, message_id, title, description, participants_json, evidence, responsible_agent_id, follow_up_tasks, status, approved_by, created_at, updated_at FROM conversation_decisions WHERE room_id=? ORDER BY updated_at DESC",
            (room_id,),
        )
    else:
        rows = _q(
            "SELECT id, room_id, message_id, title, description, participants_json, evidence, responsible_agent_id, follow_up_tasks, status, approved_by, created_at, updated_at FROM conversation_decisions ORDER BY updated_at DESC LIMIT 50"
        )
    return [
        {
            "id": r[0], "room_id": r[1], "message_id": r[2], "title": r[3],
            "description": r[4], "participants": json.loads(r[5] or "[]"),
            "evidence": r[6], "responsible_agent_id": r[7], "follow_up_tasks": r[8],
            "status": r[9], "approved_by": r[10], "created_at": r[11], "updated_at": r[12],
        }
        for r in rows
    ]


def save_decision(room_id, title, description="", evidence="", responsible_agent_id="ceo", status="Proposed", actor="founder", message_id=None, follow_up_tasks=""):
    # Only human Founder can mark a decision as Approved
    if status == "Approved" and actor != "founder":
        status = "Proposed"
    did = f"dec-{uuid.uuid4().hex[:10]}"
    now = time.time()
    parts = [p["agent_id"] for p in get_room_participants(room_id, active_only=True)]
    _exec(
        """INSERT INTO conversation_decisions(
            id, room_id, message_id, title, description, participants_json, evidence,
            responsible_agent_id, follow_up_tasks, status, approved_by, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (did, room_id, message_id, title.strip()[:160], description.strip()[:2000], json.dumps(parts), evidence.strip()[:1000], responsible_agent_id, follow_up_tasks.strip()[:800], status, actor if status == "Approved" else None, now, now),
    )
    audit(room_id, actor, "create_decision", "decision", did, {"title": title, "status": status})
    return {"id": did, "title": title, "status": status, "created_at": now}


def save_attachment(room_id, file_storage, uploaded_by="founder"):
    orig = (file_storage.filename or "file.txt").strip()
    ext = os.path.splitext(orig)[1].lower()
    if ext not in ALLOWED_EXTS:
        return {"error": f"Unsupported file type ({ext}). Allowed: {', '.join(sorted(ALLOWED_EXTS))}"}
    att_id = f"att-{uuid.uuid4().hex[:10]}"
    stored = f"{att_id}{ext}"
    full_path = os.path.join(_uploads_dir(), stored)
    file_storage.save(full_path)
    size = os.path.getsize(full_path)

    extracted = ""
    if ext in {".txt", ".md", ".csv"}:
        try:
            with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                extracted = f.read(6000)
        except Exception:
            extracted = ""

    _exec(
        """INSERT INTO message_attachments(id, room_id, original_filename, stored_filename, mime_type, size_bytes, extracted_text, uploaded_by, created_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (att_id, room_id, orig, stored, file_storage.mimetype or "", size, extracted, uploaded_by, time.time()),
    )
    audit(room_id, uploaded_by, "upload_attachment", "attachment", att_id, {"filename": orig, "size": size})
    return {"id": att_id, "filename": orig, "size_bytes": size, "has_text_preview": bool(extracted)}


def generate_daily_summary():
    rooms = list_rooms(include_archived=False)
    decisions = list_decisions()
    pending_dec = [d for d in decisions if d["status"] in ("Proposed", "Under Discussion")]
    active_tasks = ai_os_core._q("SELECT title, status, assigned_agent_id FROM ai_tasks WHERE status IN ('Pending','Working') LIMIT 10")
    return {
        "generated_at": time.time(),
        "active_rooms": len(rooms),
        "pending_decisions": pending_dec[:8],
        "outstanding_tasks": [{"title": t[0], "status": t[1], "agent_id": t[2]} for t in active_tasks],
        "recent_rooms": rooms[:5],
    }
