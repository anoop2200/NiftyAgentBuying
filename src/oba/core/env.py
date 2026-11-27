"""Import selected keys from another project's .env into the settings service (encrypted, audited, never echoed).

Only an explicit allow-list is imported. Everything else is skipped with a reason. Values are never returned or logged:
callers get key NAMES only.
"""
from __future__ import annotations

from pathlib import Path

# env var -> settings key
MAP = {
    "TELEGRAM_BOT_TOKEN": "telegram.bot_token",
    "TELEGRAM_CHAT_ID": "telegram.chat_id",
    "DHAN_CLIENT_ID": "dhan.client_id",
    "GEMINI_API_KEY": "gemini.api_key",
    "GEMINI_MODEL": "gemini.model",
    "OLLAMA_BASE_URL": "ollama.base_url",
    "OLLAMA_MODEL": "ollama.model",
}
# deliberately NOT imported, with the reason shown to the owner
SKIP_REASON = {
    "DHAN_ACCESS_TOKEN": "daily token is entered manually on the Settings page / shared separately (D49)",
    "OPTIONCHAIN_DSN": "no component uses it yet; carries an admin database role (use a read-only role when needed)",
    "OPENALGO_HOST": "OpenAlgo is not used by this platform",
    "OPENALGO_API_KEY": "OpenAlgo is not used by this platform",
    "EXECUTION_MODE": "live trading has its own gate here (mode.live_enabled, off)",
    "LIVE_CONFIRM": "live trading has its own gate here (mode.live_enabled, off)",
}


def parse_env(text: str) -> dict[str, str]:
    """Minimal .env parser: KEY=VALUE, '#' comments, optional quotes, whitespace around '=' and value trimmed."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k, v = k.strip().removeprefix("export ").strip(), v.strip()
        if v[:1] in ("'", '"'):
            end = v.find(v[0], 1)                      # quoted: take what is inside the quotes, ignore any trailing comment
            v = v[1:end] if end > 0 else v[1:]
        elif " #" in v:
            v = v.split(" #", 1)[0].rstrip()
        out[k] = v
    return out


def import_env(path: str | Path, settings, actor: str = "env-import") -> dict:
    """Returns {'applied': [setting keys], 'empty': [env names], 'skipped': {env name: reason}, 'unknown': [env names]}."""
    env = parse_env(Path(path).read_text(encoding="utf-8", errors="replace"))
    res = {"applied": [], "empty": [], "skipped": {}, "unknown": []}
    for name, val in env.items():
        if name in MAP:
            if val == "":
                res["empty"].append(name)
                continue
            if name == "TELEGRAM_CHAT_ID":
                val = val.strip()
            settings.set(MAP[name], val, actor)        # audited as a hash for secrets
            res["applied"].append(MAP[name])
        elif name in SKIP_REASON:
            res["skipped"][name] = SKIP_REASON[name]
        else:
            res["unknown"].append(name)
    return res
