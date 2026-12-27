# -*- coding: utf-8 -*-
"""AI Business Partner 2.0 — Centralized Multi-Model AI Provider Manager (PHASE 3)
Additive module: Free-tier priority, health tracking, circuit breaker, fast fallback,
and explicit routing reason logging without modifying existing code.
"""
import json
import os
import threading
import time
from collections import defaultdict

import requests


def _env(name, default=""):
    return (os.getenv(name) or default).strip()


def _bool_env(name, default=False):
    val = _env(name).lower()
    if not val:
        return default
    return val in ("1", "true", "yes", "on")


# Sağlayıcı metadata: tier='free' öncelikli, tier='paid' yalnızca ALLOW_PAID_AI=1 ise otomatik seçilir
PROVIDER_REGISTRY = {
    "groq": {
        "env_key": "GROQ_API_KEY",
        "model_env": "GROQ_MODEL",
        "default_model": "llama-3.3-70b-versatile",
        "base": "https://api.groq.com/openai/v1",
        "tier": "free",
        "strengths": ("fast", "chat", "classification", "summary"),
        "est_cost_per_1m_tokens": 0.0,
    },
    "gemini": {
        "env_key": "GEMINI_API_KEY",
        "model_env": "GEMINI_MODEL",
        "default_model": "gemini-3.5-flash-lite",
        "base": "https://generativelanguage.googleapis.com/v1beta/openai",
        "tier": "free",
        "strengths": ("chat", "analysis", "research", "long_context", "creative"),
        "est_cost_per_1m_tokens": 0.0,
    },
    "openrouter": {
        "env_key": "OPENROUTER_API_KEY",
        "model_env": "OPENROUTER_MODEL",
        "default_model": "openrouter/free",
        "base": "https://openrouter.ai/api/v1",
        "tier": "free",
        "strengths": ("fallback", "chat", "research", "creative"),
        "est_cost_per_1m_tokens": 0.0,
    },
    "cerebras": {
        "env_key": "CEREBRAS_API_KEY",
        "model_env": "CEREBRAS_MODEL",
        "default_model": "llama3.1-8b",
        "base": "https://api.cerebras.ai/v1",
        "tier": "free",
        "strengths": ("fast", "classification", "chat"),
        "est_cost_per_1m_tokens": 0.0,
    },
    "openai": {
        "env_key": "OPENAI_API_KEY",
        "model_env": "OPENAI_MODEL",
        "default_model": "gpt-4o-mini",
        "base": "https://api.openai.com/v1",
        "tier": "paid",
        "strengths": ("ceo", "finance", "analysis", "research", "creative"),
        "est_cost_per_1m_tokens": 0.60,
    },
    "anthropic": {
        "env_key": "ANTHROPIC_API_KEY",
        "model_env": "ANTHROPIC_MODEL",
        "default_model": "claude-3-5-sonnet-latest",
        "base": "https://api.anthropic.com/v1/messages",
        "tier": "paid",
        "strengths": ("ceo", "creative", "analysis", "long_context"),
        "est_cost_per_1m_tokens": 3.00,
    },
}

# Görev tipine göre öncelik sırası (önce ücretsizler, izin varsa ücretliler)
TASK_ROUTING_ORDER = {
    "fast": ["groq", "cerebras", "gemini", "openrouter", "openai", "anthropic"],
    "chat": ["gemini", "groq", "cerebras", "openrouter", "openai", "anthropic"],
    "classification": ["groq", "cerebras", "gemini", "openrouter", "openai"],
    "research": ["gemini", "openrouter", "groq", "openai", "anthropic"],
    "analysis": ["gemini", "groq", "openrouter", "anthropic", "openai"],
    "creative": ["gemini", "openrouter", "groq", "anthropic", "openai"],
    "ceo": ["gemini", "groq", "openrouter", "anthropic", "openai"],
    "finance": ["gemini", "groq", "openrouter", "openai", "anthropic"],
}


class ProviderManager:
    """Thread-safe merkezi AI sağlayıcı yöneticisi."""

    def __init__(self):
        self._lock = threading.Lock()
        self._rr_index = 0
        self._stats = defaultdict(lambda: {
            "calls": 0,
            "ok": 0,
            "errors": 0,
            "rate_limits": 0,
            "consecutive_errors": 0,
            "cooldown_until": 0.0,
            "total_latency_ms": 0,
            "total_tokens": 0,
            "last_error": "",
            "last_used_at": 0.0,
        })

    def allow_paid(self):
        """Kullanıcı onayı olmadan ücretli API kullanılmaz."""
        return _bool_env("ALLOW_PAID_AI", default=False)

    def get_configured_providers(self, include_paid=None):
        if include_paid is None:
            include_paid = self.allow_paid()
        out = []
        now = time.time()
        with self._lock:
            for name, meta in PROVIDER_REGISTRY.items():
                if not _env(meta["env_key"]):
                    continue
                if meta["tier"] == "paid" and not include_paid:
                    continue
                st = self._stats[name]
                model = _env(meta["model_env"], meta["default_model"]).removeprefix("models/")
                cooling = st["cooldown_until"] > now
                out.append({
                    "provider": name,
                    "model": model,
                    "tier": meta["tier"],
                    "healthy": not cooling,
                    "cooldown_remaining_s": max(0, int(st["cooldown_until"] - now)) if cooling else 0,
                    "calls": st["calls"],
                    "errors": st["errors"],
                    "rate_limits": st["rate_limits"],
                    "avg_latency_ms": int(st["total_latency_ms"] / st["ok"]) if st["ok"] else 0,
                    "total_tokens": st["total_tokens"],
                    "last_error": st["last_error"],
                })
        return out

    def select_candidates(self, task_type="chat", preferred_provider=None, load_balance=False):
        """Görev türüne ve ücretsiz kota politikasına göre sıralı aday listesi + seçim nedeni döner."""
        configured = {p["provider"]: p for p in self.get_configured_providers()}
        if not configured:
            return [], "No API providers configured under current cost policy."

        now = time.time()
        order = list(TASK_ROUTING_ORDER.get(task_type, TASK_ROUTING_ORDER["chat"]))

        # Kullanıcının veya ajanın açıkça istediği sağlayıcı varsa ve uygunsa başa al
        reason = f"task_type={task_type}, free_tier_priority=true"
        if preferred_provider and preferred_provider in configured:
            if preferred_provider in order:
                order.remove(preferred_provider)
            order.insert(0, preferred_provider)
            reason = f"preferred={preferred_provider}, task_type={task_type}"

        # Sadece konfigüre edilmiş olanları filtrele
        ordered = [configured[p] for p in order if p in configured]

        # Yük dengeleme (Round-Robin) istenirse sağlıklı ücretsiz sağlayıcıları kaydır
        if load_balance and len(ordered) > 1:
            with self._lock:
                shift = self._rr_index % len(ordered)
                self._rr_index += 1
            ordered = ordered[shift:] + ordered[:shift]
            reason += ", load_balanced=round_robin"

        # Sağlıklı olanları öne, cooldown'da olanları en sona koy
        healthy = [p for p in ordered if p["healthy"]]
        cooling = [p for p in ordered if not p["healthy"]]
        final_list = healthy + cooling

        if not healthy and cooling:
            reason += " (all providers cooling down, retrying earliest)"
        return final_list, reason

    def _record_success(self, provider, latency_ms, tokens):
        with self._lock:
            st = self._stats[provider]
            st["calls"] += 1
            st["ok"] += 1
            st["consecutive_errors"] = 0
            st["cooldown_until"] = 0.0
            st["total_latency_ms"] += latency_ms
            st["total_tokens"] += tokens
            st["last_used_at"] = time.time()

    def _record_error(self, provider, error_msg, is_rate_limit=False):
        with self._lock:
            st = self._stats[provider]
            st["calls"] += 1
            st["errors"] += 1
            st["consecutive_errors"] += 1
            st["last_error"] = str(error_msg)[:180]
            st["last_used_at"] = time.time()
            if is_rate_limit:
                st["rate_limits"] += 1
                st["cooldown_until"] = time.time() + 45.0  # 45 sn beklemeden diğer sağlayıcıya geç
            elif st["consecutive_errors"] >= 2:
                st["cooldown_until"] = time.time() + 30.0

    def _invoke_http(self, provider, model, system_prompt, user_prompt, temperature=0.35, timeout=25):
        meta = PROVIDER_REGISTRY[provider]
        key = _env(meta["env_key"])

        if provider == "anthropic":
            r = requests.post(
                meta["base"],
                headers={
                    "x-api-key": key,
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
                timeout=timeout,
            )
            r.raise_for_status()
            d = json.loads(r.content.decode("utf-8", errors="replace"))
            text = "".join(b.get("text", "") for b in (d.get("content") or []) if b.get("type") == "text")
            usage = d.get("usage") or {}
            return text, int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)

        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json; charset=utf-8",
        }
        if provider == "openrouter":
            headers["HTTP-Referer"] = _env("RENDER_EXTERNAL_URL", "https://localhost")
            headers["X-Title"] = "AI Business Partner 2.0"

        r = requests.post(
            meta["base"].rstrip("/") + "/chat/completions",
            headers=headers,
            data=json.dumps({
                "model": model,
                "temperature": temperature,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }, ensure_ascii=False).encode("utf-8"),
            timeout=timeout,
        )
        r.raise_for_status()
        d = json.loads(r.content.decode("utf-8", errors="replace"))
        text = (d["choices"][0]["message"].get("content") or "").strip()
        usage = d.get("usage") or {}
        return text, int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)

    def generate(
        self,
        system_prompt,
        user_prompt,
        task_type="chat",
        preferred_provider=None,
        temperature=0.35,
        timeout=25,
        load_balance=False,
    ):
        """Aday sağlayıcıları dener; ilk başarılı yanıtı ve routing metadata'sını döner."""
        candidates, reason = self.select_candidates(
            task_type=task_type,
            preferred_provider=preferred_provider,
            load_balance=load_balance,
        )
        if not candidates:
            return {
                "ok": False,
                "error": reason,
                "provider": None,
                "model": None,
                "reason": reason,
            }

        last_err = "All providers failed."
        tried = []
        for cand in candidates:
            prov = cand["provider"]
            model = cand["model"]
            tried.append(prov)
            t0 = time.time()
            try:
                text, in_tok, out_tok = self._invoke_http(
                    prov, model, system_prompt, user_prompt,
                    temperature=temperature, timeout=timeout,
                )
                latency = int((time.time() - t0) * 1000)
                total_tok = in_tok + out_tok
                self._record_success(prov, latency, total_tok)
                cost_rate = PROVIDER_REGISTRY[prov]["est_cost_per_1m_tokens"]
                est_cost = round((total_tok / 1_000_000) * cost_rate, 6)
                return {
                    "ok": True,
                    "text": text,
                    "provider": prov,
                    "model": model,
                    "tier": cand["tier"],
                    "latency_ms": latency,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "tokens": total_tok,
                    "est_cost_usd": est_cost,
                    "reason": f"{reason}; tried={','.join(tried)}",
                }
            except requests.HTTPError as e:
                status = e.response.status_code if e.response is not None else 0
                is_rl = status == 429
                last_err = f"{prov} HTTP {status}: {str(e)[:120]}"
                self._record_error(prov, last_err, is_rate_limit=is_rl)
            except Exception as e:
                last_err = f"{prov}: {str(e)[:140]}"
                self._record_error(prov, last_err, is_rate_limit=False)

        return {
            "ok": False,
            "error": last_err,
            "provider": tried[-1] if tried else None,
            "model": None,
            "reason": f"{reason}; tried={','.join(tried)}",
        }

    def health_snapshot(self):
        """AI Command Center 2.0 ve System Health Monitor için özet."""
        return {
            "allow_paid": self.allow_paid(),
            "providers": self.get_configured_providers(include_paid=True),
        }


# Tekil merkezi örnek (singleton)
provider_manager = ProviderManager()
