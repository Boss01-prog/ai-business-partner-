# -*- coding: utf-8 -*-
"""AI Business Partner 2.0 — AI CEO Orchestrator Core (Paket 1)

Doğal dildeki kurucu komutlarını analiz eder:
1. Uygun departman/ajan ekibini seçer.
2. ceo_plans tablosuna kalıcı operasyon planı kaydeder.
3. Gerekli adımları Engine 2.0 kuyruğuna atar.
4. Dışa dönük veya maliyetli aksiyonlar için ceo_approvals kaydı açar.
"""
import re
import time

import ai_os_core
import ceo_tools
from ai_provider_manager import provider_manager

SENSITIVE_ACTION_PATTERN = re.compile(
    r"\b(dm gönder|e-posta gönder|email gönder|teklif gönder|kampanya başlat|"
    r"reklam çık|higgsfield|ücretli|satın al|bütçe harca|send dm|send email|outreach|publish)\b",
    re.I,
)


def _select_team(prompt_text):
    low = (prompt_text or "").lower()
    team = []
    if re.search(r"\b(araştır|pazar|rakip|yeni açılan|harita|market|research|competitor)\b", low):
        team.extend(["head_research", "market_analyst"])
    if re.search(r"\b(sosyal|instagram|tiktok|facebook|social)\b", low):
        team.append("social_intel")
    if re.search(r"\b(satış|müşteri|lead|crm|dm|e-posta|email|outreach|sales)\b", low):
        team.extend(["cso", "sales_strategist"])
    if re.search(r"\b(reklam|kampanya|video|görsel|higgsfield|kreatif|marketing|creative)\b", low):
        team.extend(["cmo", "creative_director"])
    if re.search(r"\b(fiyat|bütçe|maliyet|kâr|roi|finans|pricing|budget|cost|finance)\b", low):
        team.append("cfo")

    uniq = []
    for aid in team:
        if aid != "ceo" and aid not in uniq:
            uniq.append(aid)
    if not uniq:
        uniq = ["exec_assistant"]
    return uniq[:4] + ["ceo"]


def create_operational_plan(user_goal, auto_enqueue=True, priority=5):
    """Kurucu hedefini yapılandırılmış operasyon planına ve görevlere çevirir."""
    if ai_os_core.is_os_paused():
        return {"error": "AI OS şu anda duraklatılmış durumda (PAUSE ALL AI AGENTS aktif)."}

    team = _select_team(user_goal)
    needs_approval = bool(SENSITIVE_ACTION_PATTERN.search(user_goal or ""))

    steps = [
        {"step": 1, "action": "Hedef analizi ve bağlam toplama", "owner": "ceo", "status": "COMPLETED"},
        {"step": 2, "action": "Uzman ekip görev dağılımı (Engine 2.0 kuyruğu)", "owner": team[0], "status": "ASSIGNED" if auto_enqueue else "WAITING"},
    ]
    if needs_approval:
        steps.append({"step": 3, "action": "Kurucu onayı (dış iletişim / maliyetli işlem)", "owner": "founder", "status": "WAITING"})
    steps.append({"step": len(steps) + 1, "action": "AI CEO nihai inceleme ve raporlama", "owner": "ceo", "status": "WAITING"})

    title = (user_goal or "AI CEO Operasyon Planı").strip()[:100]
    plan = ceo_tools.create_plan(
        title=title,
        objective=user_goal,
        steps=steps,
        assigned_agents=team,
        created_by="ai_ceo",
    )

    queued_task = None
    if auto_enqueue:
        queued_task = ceo_tools.dispatch_to_engine2(
            title=title,
            description=user_goal,
            agent_id=team[0],
            priority=priority,
        )

    approval_record = None
    if needs_approval:
        approval_record = ceo_tools.request_approval(
            action_type="sensitive_execution",
            summary=f"Onay gerekiyor: {title}",
            payload={"goal": user_goal[:600], "team": team},
            plan_id=plan["id"],
            agent_id="ceo",
        )

    return {
        "plan": plan,
        "queued_task": queued_task,
        "approval_required": needs_approval,
        "approval": approval_record,
        "created_at": time.time(),
    }


def summarize_with_ceo(user_message, extra_context=""):
    """AI CEO için hızlı, bağlam farkındalıklı yönetici yanıtı üretir."""
    live_ctx = ai_os_core.get_live_business_context()
    sys_prompt = (
        "You are the AI CEO Orchestrator of AI Business Partner 2.0. "
        "Respond concisely in natural Turkish. Never invent metrics, emails, or completed external actions. "
        "Clearly state when an action is queued or waiting for Founder approval."
        + live_ctx
        + (f"\n\n{extra_context}" if extra_context else "")
    )
    res = provider_manager.generate(
        system_prompt=sys_prompt,
        user_prompt=user_message,
        task_type="ceo",
    )
    if res.get("ok"):
        return res["text"]
    return f"AI CEO geçici olarak yanıt veremedi: {res.get('error', 'bilinmeyen hata')}"
