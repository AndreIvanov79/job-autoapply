"""One entry point for every model and provider: LiteLLM for APIs, cli_llm for subscription programs.

Model names:
  qwen3.7-plus, deepseek-chat …   — a model of the OpenAI-compatible server from LLM_API_BASE (Qwen/DashScope,
                                    DeepSeek, vLLM, LM Studio, Venice, …)
  openai/gpt-5-mini               — OpenAI API (OPENAI_API_KEY)
  anthropic/claude-sonnet-4-5     — Anthropic API (ANTHROPIC_API_KEY); also gemini/…, xai/…, mistral/…, groq/…
  openrouter/<vendor>/<model>     — OpenRouter (OPENROUTER_API_KEY)
  ollama/<model>                  — local Ollama (OLLAMA_API_BASE, default http://localhost:11434)
  claude-code/…, codex/…, gemini-cli/…, qwen-code/…  — subscriptions through their CLIs (see cli_llm.py)

Each tier (fast / smart / agent / fallback) may use its own server and key: LLM_<TIER>_API_BASE and
LLM_<TIER>_API_KEY in .env, otherwise LLM_API_BASE / LLM_API_KEY. When a model hits a usage limit or quota
(e.g. a subscription's 5-hour limit), requests go to LLM_FALLBACK_MODEL for a while.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time

import litellm

from . import cli_llm
from .cli_llm import split_model

litellm.drop_params = True
litellm.suppress_debug_info = True
log = logging.getLogger("llm")

TIERS = ("fast", "smart", "agent")
LIMIT_COOLDOWN_S = 30 * 60  # how long a model that hit its limit is skipped
QUOTA_RE = re.compile(r"(quota|insufficient_quota|usage limit|limit reached|billing|credit|exceeded your)", re.I)
OLLAMA_DEFAULT = "http://localhost:11434"


def parse_json(text: str) -> dict:
    text = (text or "").strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()  # some models "think" in the answer
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        text = text[start : end + 1]
    return json.loads(text)


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip().strip('"').strip("'")


class LLM:
    def __init__(self, models: dict[str, str], api_base: str = "", api_key: str = "", vision: bool = True,
                 max_tokens: int = 4000, thinking: bool | None = False, extra_body: dict | None = None,
                 endpoints: dict[str, tuple[str, str]] | None = None):
        self.models = {t: models.get(t) or models.get("smart") for t in TIERS}
        self.fallback = (models.get("fallback") or "").strip()
        self.api_base = (api_base or "").rstrip("/")
        self.api_key = api_key or ""
        # per-tier (api_base, api_key); missing tiers use the global pair
        self.endpoints = {k: ((b or "").rstrip("/"), key or "") for k, (b, key) in (endpoints or {}).items()}
        self.vision = vision
        self.max_tokens = max_tokens
        self.extra_body = dict(extra_body or {})
        self.thinking = thinking
        self.usage = {"input": 0, "output": 0, "calls": 0, "cost": 0.0, "by_model": {}}
        self._cli_sem = asyncio.Semaphore(2)  # at most two CLI programs at once
        self.cli_timeout = 300
        self.limited_until: dict[str, float] = {}  # model → time until which it is skipped (usage limit)

    @classmethod
    def from_config(cls, cfg) -> "LLM":
        c = cfg.llm
        endpoints = {}
        for tier in (*TIERS, "fallback"):
            base, key = _env(f"LLM_{tier.upper()}_API_BASE"), _env(f"LLM_{tier.upper()}_API_KEY")
            if base or key:
                endpoints[tier] = (base, key)
        return cls(
            {"fast": c.fast_model, "smart": c.smart_model, "agent": c.get("agent_model") or c.smart_model,
             "fallback": c.get("fallback_model") or ""},
            api_base=c.get("api_base") or "", api_key=cfg.llm_api_key, vision=bool(c.vision),
            max_tokens=int(c.max_tokens), thinking=c.get("thinking", False), extra_body=c.get("extra_body") or {},
            endpoints=endpoints,
        )

    # ---------- routing ----------
    def endpoint(self, tier: str) -> tuple[str, str]:
        base, key = self.endpoints.get(tier, ("", ""))
        if tier == "fallback" and tier not in self.endpoints:
            return self.api_base, self.api_key
        return (base or self.api_base), (key or self.api_key)

    def _route(self, model: str, tier: str = "fast") -> tuple[str, dict]:
        """→ (model name for LiteLLM, extra parameters: api_base, api_key, extra_body)."""
        base, key = self.endpoint(tier)
        own_key = self.endpoints.get(tier, ("", ""))[1]
        head = model.split("/", 1)[0].lower()
        if head in ("ollama", "ollama_chat"):
            name = "ollama_chat/" + model.split("/", 1)[1]
            return name, {"api_base": _env("OLLAMA_API_BASE") or (base if tier in self.endpoints else "")
                          or OLLAMA_DEFAULT}
        compatible = bool(base) and ("/" not in model or model.startswith("openai/"))
        if not compatible:  # a provider prefix: LiteLLM finds the provider and its key (OPENROUTER_API_KEY, …)
            return model, ({"api_key": own_key} if own_key else {})
        kw: dict = {"api_base": base, "api_key": key or "none"}
        extra = dict(self.extra_body)
        if self.thinking is not None:
            extra.setdefault("enable_thinking", bool(self.thinking))
        if extra:
            kw["extra_body"] = extra
        return (model if model.startswith("openai/") else "openai/" + model), kw

    def _supports_cache(self, model: str) -> bool:
        return model.startswith("anthropic/") or model.startswith("claude")

    def describe(self) -> list[str]:
        """Human-readable list of tiers → model (server) for `check`."""
        out = []
        for tier in (*TIERS, "fallback"):
            model = self.fallback if tier == "fallback" else self.models[tier]
            if not model:
                continue
            if split_model(model):
                where = "subscription CLI"
            else:
                name, kw = self._route(model, tier)
                where = kw.get("api_base") or name.split("/", 1)[0]
            out.append(f"{tier}: {model} ({where})")
        return out

    # ---------- requests ----------
    async def chat(
        self,
        tier: str,
        system: str,
        user: str,
        images: list[str] | None = None,
        max_tokens: int | None = None,
        cached_prefix: str | None = None,
    ) -> str:
        """images — base64 JPEG or ready data: URIs. cached_prefix — a long unchanging context: cached explicitly
        by Anthropic, implicitly by Qwen/OpenAI-compatible servers (so it goes to the start of the system prompt)."""
        model = self.models[tier]
        if self.fallback and self.limited_until.get(model, 0) > time.time():
            return await self._call(self.fallback, "fallback", system, user, images, max_tokens, cached_prefix)
        try:
            return await self._call(model, tier, system, user, images, max_tokens, cached_prefix)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if not self.fallback or self.fallback == model:
                raise
            limited = isinstance(e, cli_llm.CliLimit) or bool(QUOTA_RE.search(str(e)))
            if limited:
                self.limited_until[model] = time.time() + LIMIT_COOLDOWN_S
                log.warning("%s hit its usage limit — using fallback %s for %d min", model, self.fallback,
                            LIMIT_COOLDOWN_S // 60)
            else:
                log.warning("%s failed (%s) — trying fallback %s", model, str(e)[:150], self.fallback)
            return await self._call(self.fallback, "fallback", system, user, images, max_tokens, cached_prefix)

    async def _call(self, model: str, tier: str, system: str, user: str, images, max_tokens, cached_prefix) -> str:
        sys_content: list | str = system
        if cached_prefix:
            if self._supports_cache(model):
                sys_content = [
                    {"type": "text", "text": system},
                    {"type": "text", "text": cached_prefix, "cache_control": {"type": "ephemeral"}},
                ]
            else:
                sys_content = system + "\n\n" + cached_prefix
        content: list | str = user
        if images and self.vision:
            content = [{"type": "text", "text": user}] + [
                {"type": "image_url",
                 "image_url": {"url": img if img.startswith("data:") else f"data:image/jpeg;base64,{img}"}}
                for img in images
            ]
        cli = split_model(model)
        if cli:
            sys_text = sys_content if isinstance(sys_content, str) else system + "\n\n" + (cached_prefix or "")
            return await self._chat_cli(model, cli, sys_text, user, images if self.vision else None)
        messages = [{"role": "system", "content": sys_content}, {"role": "user", "content": content}]
        name, extra = self._route(model, tier)

        last_err = None
        for attempt in range(4):
            try:
                resp = await litellm.acompletion(
                    model=name,
                    messages=messages,
                    max_tokens=max_tokens or self.max_tokens,
                    temperature=0.2,
                    timeout=180,
                    **extra,
                )
                self._track(model, resp)
                return resp.choices[0].message.content or ""
            except (litellm.RateLimitError, litellm.APIConnectionError, litellm.Timeout,
                    litellm.ServiceUnavailableError, litellm.InternalServerError) as e:
                last_err = e
                if self.fallback and tier != "fallback" and QUOTA_RE.search(str(e)):
                    break  # out of quota: waiting will not help, the fallback model takes over
                wait = 5 * (2 ** attempt)
                log.warning("LLM %s: %s — retrying in %ss", model, type(e).__name__, wait)
                await asyncio.sleep(wait)
        raise RuntimeError(f"LLM unavailable: {last_err}")

    async def _chat_cli(self, model: str, cli: tuple[str, str], system: str, user: str,
                        images: list[str] | None) -> str:
        program, name = cli
        last = None
        for attempt in range(3):
            try:
                async with self._cli_sem:
                    text, usage = await cli_llm.complete(program, name, system, user, images,
                                                         timeout=self.cli_timeout)
                self._track_usage(model, usage.get("input", 0), usage.get("output", 0))
                return text
            except cli_llm.CliMissing:
                raise
            except cli_llm.CliLimit:
                if self.fallback and self.fallback != model:
                    raise  # chat() switches to the fallback model right away
                last = cli_llm.CliLimit(f"{model}: usage limit reached")
                wait = 60 * (attempt + 1)
            except cli_llm.CliError as e:
                last = e
                wait = 10 * (attempt + 1)
            log.warning("%s: %s — retrying in %ss", model, str(last)[:200], wait)
            await asyncio.sleep(wait)
        if isinstance(last, cli_llm.CliLimit):
            raise last
        raise RuntimeError(f"{model}: {last}")

    async def json(self, tier: str, system: str, user: str, **kw) -> dict:
        text = await self.chat(tier, system, user, **kw)
        try:
            return parse_json(text)
        except Exception:
            log.warning("invalid JSON from the model, asking to fix it")
            fix = await self.chat(
                "fast",
                "Convert the input into one valid JSON object. Output only JSON.",
                text[:12000],
                max_tokens=kw.get("max_tokens"),
            )
            return parse_json(fix)

    async def list_models(self, tier: str = "fast") -> list[str]:
        """Models of the OpenAI-compatible server (GET /models) — hints for `./run.sh check`."""
        base, key = self.endpoint(tier)
        if not base:
            return []
        import httpx

        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"})
            r.raise_for_status()
            return sorted(m.get("id", "") for m in r.json().get("data", []))

    def _track_usage(self, model: str, i: int, o: int) -> None:
        self.usage["calls"] += 1
        self.usage["input"] += i
        self.usage["output"] += o
        bm = self.usage["by_model"].setdefault(model, [0, 0])
        bm[0] += i
        bm[1] += o

    def _track(self, model: str, resp) -> None:
        u = getattr(resp, "usage", None)
        self._track_usage(model, getattr(u, "prompt_tokens", 0) or 0 if u else 0,
                          getattr(u, "completion_tokens", 0) or 0 if u else 0)
        try:
            self.usage["cost"] += litellm.completion_cost(completion_response=resp) or 0.0
        except Exception:
            pass
