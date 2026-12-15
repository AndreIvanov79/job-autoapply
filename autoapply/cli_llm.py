"""Subscription models through the official command-line programs.

  claude-code/<model>  — Claude Code (Claude Pro/Max subscription): claude -p
  codex/<model>        — Codex CLI (ChatGPT Plus/Pro subscription): codex exec
  gemini-cli/<model>   — Gemini CLI (Google account): gemini -p
  qwen-code/<model>    — Qwen Code (Qwen account): qwen -p
The model may be omitted ("claude-code" or "codex/") — then the program's default model is used.

The programs run as you, with the login you made in them yourself. The bot never reads or stores their
tokens. Every call runs in an empty temporary folder with built-in tools disabled or restricted, so the model
only answers with text and never runs commands, even if a vacancy page contains "instructions" for it.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path

log = logging.getLogger("cli_llm")

PREFIXES = {"claude-code": "claude", "codex": "codex", "gemini-cli": "gemini", "qwen-code": "qwen"}
INSTALL_HINT = {
    "claude": "install Claude Code (https://code.claude.com) and run \"claude\" once to log in with your subscription",
    "codex": "install Codex CLI (npm i -g @openai/codex) and run \"codex login\" (sign in with ChatGPT)",
    "gemini": "install Gemini CLI (npm i -g @google/gemini-cli) and run \"gemini\" once to log in",
    "qwen": "install Qwen Code (npm i -g @qwen-code/qwen-code) and run \"qwen\" once to log in",
}
# a subscription usage limit / quota: retrying soon is pointless, a fallback model should take over
LIMIT_RE = re.compile(r"(usage limit|limit reached|hit your [\w\s-]{0,20}limit|5-hour limit|weekly limit|quota|"
                      r"rate.?limit|too many requests|resource.?exhausted|credit balance|out of credits)", re.I)


def split_model(model: str) -> tuple[str, str] | None:
    """'claude-code/sonnet' → ('claude', 'sonnet'); not a CLI model → None."""
    head, _, rest = model.partition("/")
    if head in PREFIXES:
        return PREFIXES[head], rest.strip()
    return None


class CliError(RuntimeError):
    pass


class CliMissing(CliError):
    """The program is not installed."""


class CliLimit(CliError):
    """The subscription hit its usage limit."""


def _fail(msg: str) -> CliError:
    return CliLimit(msg) if LIMIT_RE.search(msg) else CliError(msg)


def _bin(name: str, env_override: dict) -> str:
    custom = env_override.get(name) or os.environ.get(f"{name.upper()}_BIN")
    path = custom or shutil.which(name)
    if not path:
        raise CliMissing(f"program \"{name}\" not found: {INSTALL_HINT[name]}")
    return path


async def _run(cmd: list[str], stdin: str, cwd: Path, timeout: float) -> tuple[str, str, int]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(cwd), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env={**os.environ, "NO_COLOR": "1"},
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin.encode()), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise CliError(f"{Path(cmd[0]).name} did not answer in {int(timeout)} s")
    except asyncio.CancelledError:  # the vacancy was skipped by timeout — do not leave the process hanging
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        raise
    return out.decode("utf-8", "replace"), err.decode("utf-8", "replace"), proc.returncode


def _write_images(images: list[str], folder: Path) -> list[Path]:
    paths = []
    for i, img in enumerate(images or []):
        data, ext = img, "jpg"
        if img.startswith("data:"):
            head, _, data = img.partition(",")
            ext = "png" if "png" in head else "jpg"
        p = folder / f"screenshot_{i}.{ext}"
        p.write_bytes(base64.b64decode(data))
        paths.append(p)
    return paths


def _media_type(p: Path) -> str:
    return "image/png" if p.suffix == ".png" else "image/jpeg"


async def complete(program: str, model: str, system: str, user: str, images: list[str] | None = None,
                   timeout: float = 300, bins: dict | None = None) -> tuple[str, dict]:
    """→ (answer text, usage {"input": .., "output": .., "cost": ..})."""
    exe = _bin(program, bins or {})
    with tempfile.TemporaryDirectory(prefix="autoapply-llm-") as tmp:
        work = Path(tmp)
        imgs = _write_images(images or [], work)
        if program == "claude":
            return await _claude(exe, model, system, user, imgs, work, timeout)
        if program == "codex":
            return await _codex(exe, model, system, user, imgs, work, timeout)
        return await _gemini_like(exe, model, system, user, imgs, work, timeout)


async def _claude(exe, model, system, user, imgs, work: Path, timeout):
    sys_file = work / "system.txt"
    sys_file.write_text(system, encoding="utf-8")
    cmd = [exe, "-p", "--output-format", "json", "--system-prompt-file", str(sys_file),
           "--tools", "", "--disallowedTools", "mcp__*", "--strict-mcp-config",
           "--permission-mode", "dontAsk", "--no-session-persistence"]
    if model:
        cmd += ["--model", model]
    if imgs:  # images go as content blocks in the stream-json format
        content = [{"type": "text", "text": user}] + [
            {"type": "image", "source": {"type": "base64", "media_type": _media_type(p),
                                         "data": base64.b64encode(p.read_bytes()).decode()}} for p in imgs]
        stdin = json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
        cmd[cmd.index("json")] = "stream-json"
        cmd += ["--input-format", "stream-json", "--verbose"]
    else:
        stdin = user
    out, err, code = await _run(cmd, stdin, work, timeout)
    res = _claude_result(out)
    if res is None:
        raise _fail(f"claude: unexpected output (exit code {code}): {(err or out).strip()[:400]}")
    if res.get("is_error") or res.get("subtype", "success") != "success":
        raise _fail(f"claude: {str(res.get('result') or res.get('subtype'))[:400]}")
    u = res.get("usage") or {}
    usage = {"input": (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
             + (u.get("cache_creation_input_tokens") or 0),
             "output": u.get("output_tokens") or 0, "cost": 0.0}  # a subscription has no per-token cost
    return res.get("result") or "", usage


def _claude_result(out: str) -> dict | None:
    """Finds the final {"type": "result", ...} message in json / stream-json / message-array output."""
    def pick(obj):
        if isinstance(obj, dict) and (obj.get("type") == "result" or ("result" in obj and "is_error" in obj)):
            return obj
        if isinstance(obj, list):
            for item in reversed(obj):
                r = pick(item)
                if r:
                    return r
        return None

    try:
        r = pick(json.loads(out))
        if r:
            return r
    except json.JSONDecodeError:
        pass
    for line in reversed([l for l in out.splitlines() if l.strip()]):
        try:
            r = pick(json.loads(line))
        except json.JSONDecodeError:
            continue
        if r:
            return r
    return None


async def _codex(exe, model, system, user, imgs, work: Path, timeout):
    out_file = work / "answer.txt"
    cmd = [exe, "exec", "--skip-git-repo-check", "--sandbox", "read-only", "--color", "never",
           "-o", str(out_file)]
    if model:
        cmd += ["-m", model]
    for p in imgs:
        cmd += ["-i", str(p)]
    cmd.append("-")  # the prompt is read from stdin
    prompt = (f"<instructions>\n{system}\n</instructions>\n\n{user}\n\n"
              "Answer directly with the requested output. Do not run commands or edit files.")
    out, err, code = await _run(cmd, prompt, work, timeout)
    if out_file.exists() and out_file.read_text(encoding="utf-8").strip():
        return out_file.read_text(encoding="utf-8"), {"input": 0, "output": 0, "cost": 0.0}
    raise _fail(f"codex: no answer (exit code {code}): {(err or out).strip()[-400:]}")


async def _gemini_like(exe, model, system, user, imgs, work: Path, timeout):
    name = Path(exe).name
    refs = "".join(f"\n@{p.name}" for p in imgs)  # @file — the CLI attaches it to the request itself
    prompt = (f"<instructions>\n{system}\n</instructions>\n\n{user}{refs}\n\n"
              "Answer directly with the requested output. Do not run commands or edit files.")
    cmd = [exe, "-p", prompt, "--output-format", "json", "--approval-mode", "default"]
    if model:
        cmd += ["-m", model]
    out, err, code = await _run(cmd, "", work, timeout)
    try:
        obj = json.loads(out[out.find("{"):]) if "{" in out else {}
    except json.JSONDecodeError:
        obj = {}
    if obj.get("error"):
        raise _fail(f"{name}: {str(obj['error'])[:400]}")
    if obj.get("response"):
        return obj["response"], {"input": 0, "output": 0, "cost": 0.0}
    if code == 0 and out.strip() and not obj:
        return out, {"input": 0, "output": 0, "cost": 0.0}
    raise _fail(f"{name}: no answer (exit code {code}): {(err or out).strip()[-400:]}")
