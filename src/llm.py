"""One small door to Claude, with JSON-only answers.

Backends, first available wins:
  1. Anthropic API      — ANTHROPIC_API_KEY (or ANTHROPIC_AUTH_TOKEN) is set.
                          This is the GitHub Actions path.
  2. Claude Code CLI    — `claude` is on PATH (your laptop). Uses your Claude
                          subscription, so local testing costs nothing extra.
                          Set LLM_BACKEND=none to stop it being used.
  3. Nothing            — every call returns None and the AI features
                          (fit scores, resumes) quietly switch off. Alerts
                          still go out exactly as before.

Models live in config/ai.yaml so they can be changed without code.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
AI_CONFIG = ROOT / "config" / "ai.yaml"


def load_ai_config() -> dict:
    try:
        return yaml.safe_load(AI_CONFIG.read_text()) or {}
    except OSError:
        return {}


class LLM:
    def __init__(self, backend: str | None = None):
        choice = (backend or os.environ.get("LLM_BACKEND") or "auto").lower()
        self.backend = "none"
        self.error = ""
        self._client = None
        has_key = bool(os.environ.get("ANTHROPIC_API_KEY")
                       or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
        if choice in ("auto", "api") and has_key:
            try:
                import anthropic
                self._client = anthropic.Anthropic(max_retries=3)
                self.backend = "api"
            except ImportError:
                self.error = "anthropic package not installed"
        elif choice in ("auto", "cli") and shutil.which("claude"):
            self.backend = "cli"

    @property
    def available(self) -> bool:
        return self.backend != "none"

    def json(self, *, system: str, prompt: str, schema: dict, model: str,
             effort: str = "medium", max_tokens: int = 8000,
             cache_system: bool = True) -> dict | None:
        """Ask for a JSON object matching `schema`. None on any failure —
        callers treat AI output as optional and must not crash a run."""
        try:
            if self.backend == "api":
                return self._api(system, prompt, schema, model, effort,
                                 max_tokens, cache_system)
            if self.backend == "cli":
                return self._cli(system, prompt, schema, model)
        except Exception as e:  # noqa: BLE001 - AI is best-effort
            self.error = f"{type(e).__name__}: {e}"[:300]
            print(f"  ! llm ({self.backend}): {self.error}")
        return None

    # -- backends ----------------------------------------------------------
    def _api(self, system, prompt, schema, model, effort, max_tokens,
             cache_system) -> dict | None:
        import anthropic

        sys_block = {"type": "text", "text": system}
        if cache_system:
            # The system prompt carries the whole profile and is identical
            # across every job in a run — cache it.
            sys_block["cache_control"] = {"type": "ephemeral"}
        kwargs = dict(
            model=model,
            max_tokens=max_tokens,
            system=[sys_block],
            messages=[{"role": "user", "content": prompt}],
            output_config={
                "effort": effort,
                "format": {"type": "json_schema", "schema": schema},
            },
        )
        try:
            # Server-side fallback if the model declines (see claude-api docs).
            resp = self._client.beta.messages.create(
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                **kwargs,
            )
        except anthropic.BadRequestError:
            # Model doesn't take fallbacks (e.g. a Haiku) — plain request.
            resp = self._client.messages.create(**kwargs)

        if resp.stop_reason == "refusal":
            self.error = "model declined"
            return None
        text = next((b.text for b in resp.content if b.type == "text"), "")
        return json.loads(text) if text else None

    def _cli(self, system, prompt, schema, model) -> dict | None:
        # The CLI takes aliases; map full ids onto the family name.
        alias = next((a for a in ("opus", "sonnet", "haiku", "fable")
                      if a in model), "sonnet")
        cmd = [
            "claude", "-p",
            "--output-format", "json",
            "--model", alias,
            "--system-prompt", system,
            "--json-schema", json.dumps(schema),
            "--no-session-persistence",
        ]
        out = subprocess.run(cmd, input=prompt, capture_output=True,
                             text=True, timeout=600, cwd="/tmp")
        if out.returncode != 0:
            raise RuntimeError((out.stderr or out.stdout)[:300])
        envelope = json.loads(out.stdout)
        if envelope.get("is_error"):
            raise RuntimeError(str(envelope.get("result"))[:300])
        data = envelope.get("structured_output")
        if isinstance(data, dict):
            return data
        result = envelope.get("result") or ""
        start, end = result.find("{"), result.rfind("}")
        return json.loads(result[start:end + 1]) if start >= 0 else None
