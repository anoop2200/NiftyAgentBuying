import sqlite3
import sys

import pytest

from oba.alerts.telegram import make_sender
from oba.core.audit import AuditLog
from oba.core.env import import_env, parse_env
from oba.core.secretbox import DpapiBox
from oba.core.settings import SettingsService
from oba.lab.llm import LLMRouter
from oba.lab.providers import gemini_provider, ollama_provider

FAKE = """# comment
EXECUTION_MODE=paper
LIVE_CONFIRM=no
GEMINI_API_KEY=FAKEGEMINIKEY123
GEMINI_MODEL=gemini-test
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=gemma-test
OPENALGO_API_KEY=
TELEGRAM_BOT_TOKEN= 111:FAKETELEGRAMTOKEN
TELEGRAM_CHAT_ID= -100123456
OPTIONCHAIN_DSN=postgresql://admin:FAKEDBPASSWORD@localhost:5432/db
DHAN_CLIENT_ID=999000111
DHAN_ACCESS_TOKEN=FAKEDHANJWTTOKEN
SOMETHING_ELSE="quoted value" # trailing comment
"""
SECRETS = ["FAKEGEMINIKEY123", "FAKETELEGRAMTOKEN", "FAKEDBPASSWORD", "FAKEDHANJWTTOKEN", "999000111", "-100123456"]


def test_parse_env_handles_spaces_quotes_and_comments():
    e = parse_env(FAKE)
    assert e["TELEGRAM_BOT_TOKEN"] == "111:FAKETELEGRAMTOKEN" and e["TELEGRAM_CHAT_ID"] == "-100123456"
    assert e["SOMETHING_ELSE"] == "quoted value" and e["OPENALGO_API_KEY"] == ""


@pytest.fixture
def imported(tmp_path):
    src = tmp_path / "src.env"
    src.write_text(FAKE)
    audit = AuditLog(str(tmp_path / "audit.db"))
    s = SettingsService(audit, str(tmp_path / "settings.db"), DpapiBox())
    return import_env(src, s), s, audit, tmp_path


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows-only")
def test_only_allow_listed_keys_are_imported_and_token_and_dsn_are_not(imported):
    res, s, _, _ = imported
    assert set(res["applied"]) == {"gemini.api_key", "gemini.model", "ollama.base_url", "ollama.model",
                                   "telegram.bot_token", "telegram.chat_id", "dhan.client_id"}
    assert "DHAN_ACCESS_TOKEN" in res["skipped"] and "OPTIONCHAIN_DSN" in res["skipped"]
    assert s.get("dhan.access_token") == "" and "OPENALGO_API_KEY" in res["skipped"] and "SOMETHING_ELSE" in res["unknown"]
    assert s.get("telegram.enabled") is False                    # import alone never turns alerts on
    assert s.get("live" if False else "mode.live_enabled") is False
    assert s.get("telegram.bot_token") == "111:FAKETELEGRAMTOKEN" and s.get("telegram.chat_id") == "-100123456"
    assert s.masked("gemini.api_key").startswith("••••") and "FAKEGEMINIKEY" not in str(s.all_masked())


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows-only")
def test_secrets_are_encrypted_on_disk_and_absent_from_audit_and_result(imported):
    res, s, audit, tmp = imported
    blob = (tmp / "settings.db").read_bytes() + (tmp / "audit.db").read_bytes()
    for secret in SECRETS:
        assert secret.encode() not in blob, f"{secret[:6]}… found in plaintext on disk"
        assert secret not in str(res) and secret not in str(audit.rows())
    raw = sqlite3.connect(str(tmp / "settings.db")).execute("SELECT value FROM settings WHERE key='gemini.api_key'").fetchone()[0]
    assert "dpapi:" in raw


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows-only")
def test_dpapi_roundtrip_and_refuses_plaintext():
    b = DpapiBox()
    sealed = b.seal("héllo secret ✓")
    assert sealed.startswith("dpapi:") and "secret" not in sealed and b.open(sealed) == "héllo secret ✓"
    with pytest.raises(ValueError):
        b.open("plain:oops")                                     # a plaintext value in the DB is rejected, not trusted


def test_telegram_sender_builds_request_without_sending():
    seen = {}
    send = make_sender("TOK", "42", lambda url, body: seen.update(url=url, body=body) or True)
    assert send("hi") is True and seen["body"]["chat_id"] == "42" and seen["url"].endswith("/botTOK/sendMessage")


def test_llm_providers_and_sensitivity_policy():
    calls = []
    post = lambda url, h, b: calls.append((url, h)) or {"response": "local-ok", "candidates": [{"content": {"parts": [{"text": "remote-ok"}]}}]}
    r = LLMRouter(providers={"ollama": ollama_provider("http://localhost:11434", "gemma", post),
                             "gemini": gemini_provider("KEY", "gm", post)})
    assert r.call("generate", "x") == "local-ok"                 # sensitive -> local
    assert r.call("explain_ops", "x") == "remote-ok"            # non-sensitive -> gemini
    gem = next(c for c in calls if "googleapis" in c[0])
    assert gem[1] == {"x-goog-api-key": "KEY"} and "KEY" not in gem[0]      # key in a header, never the URL
    r.routing["sensitive"] = "gemini"
    assert r.call("generate", "x") is None                       # sensitive data is never sent to the remote provider
