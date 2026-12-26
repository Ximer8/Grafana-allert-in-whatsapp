"""Tests for webhook_server.py. Nothing is sent to WhatsApp: the bot is replaced by a fake."""

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import requests

import webhook_server as ws

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
SECRET = "test-secret-token-0123456789abcdef"
BOT_TOKEN = "test-bot-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {SECRET}"}
VALID_ENV = {"SECRET_TOKEN": SECRET, "BOT_API_TOKEN": BOT_TOKEN}


def load_fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = {"status": "sent"} if body is None else body
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class FakeBot:
    """Replaces the `requests` module: records POSTs instead of sending them."""

    def __init__(self, response=None, error=None):
        self.response = response or FakeResponse()
        self.error = error
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if self.error:
            raise self.error
        return self.response

    @property
    def messages(self):
        return [call["json"]["message"] for call in self.calls]


@pytest.fixture
def settings():
    return ws.Settings(secret_token=SECRET, bot_api_token=BOT_TOKEN)


@pytest.fixture
def bot():
    return FakeBot()


@pytest.fixture
def client(settings, bot):
    return ws.create_app(settings, http=bot).test_client()


# ─── configuration ───────────────────────────────────────────────────────────

def test_settings_default_to_loopback():
    s = ws.Settings.from_env(VALID_ENV)
    assert (s.host, s.port, s.bot_url) == ("127.0.0.1", 5000, "http://127.0.0.1:5055/send")


@pytest.mark.parametrize("override, error", [
    ({"SECRET_TOKEN": ""}, "SECRET_TOKEN is not set"),
    ({"BOT_API_TOKEN": "short"}, "at least 16"),
    ({"SECRET_TOKEN": SECRET + "  # Grafana token"}, "inline comments"),
    ({"FLASK_PORT": "5000 # webhook port"}, "FLASK_PORT"),
    ({"FLASK_PORT": "70000"}, "FLASK_PORT"),
    ({"WHATSAPP_BOT_URL": "127.0.0.1:5055/send"}, "WHATSAPP_BOT_URL"),
    ({"LOG_LEVEL": "verbose"}, "LOG_LEVEL"),
])
def test_settings_reject_invalid_environment(override, error):
    with pytest.raises(ws.ConfigError, match=error):
        ws.Settings.from_env({**VALID_ENV, **override})


def test_main_exits_with_code_2_without_tokens(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("SECRET_TOKEN", raising=False)
    monkeypatch.delenv("BOT_API_TOKEN", raising=False)
    with pytest.raises(SystemExit) as exc:
        ws.main()
    assert exc.value.code == 2


# ─── formatting ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value, expected", [
    ("2026-12-25T10:00:00.123456789Z", "2026-12-25 10:00:00 UTC"),
    ("2026-12-25T11:30:00+02:00", "2026-12-25 09:30:00 UTC"),
    ("2026-12-25T10:00:00", "2026-12-25 10:00:00 UTC"),
    ("0001-01-01T00:00:00Z", ""),
    ("", ""),
    (None, ""),
    ("not a date", "not a date"),
])
def test_timestamps_are_rendered_in_utc(value, expected):
    assert ws._ts(value) == expected


def test_unified_alert_message():
    msg = ws.parse_and_format(load_fixture("grafana-unified.json"))
    assert msg.startswith("🔴 *GRAFANA ALERT*")
    assert "*[FIRING:1, RESOLVED:1] (Lab)*" in msg
    assert "*HighCPU*" in msg and "Severity: `WARNING`" in msg
    assert "📝 CPU usage above 90 %" in msg
    assert "🏷 grafana_folder=Lab, instance=lab-host-01:9100, job=node" in msg
    assert "⏱ Started: 2026-12-25 10:00:00 UTC" in msg
    # Converted to UTC; the zero end time of the firing alert is not shown
    assert "⏹ Ended:   2026-12-25 09:30:00 UTC" in msg
    assert msg.count("⏹ Ended") == 1
    # panelURL is preferred; generatorURL is used when panel and dashboard URLs are empty
    assert "🔗 http://grafana.lab.example:3000/d/lab-node?orgId=1&viewPanel=3" in msg
    assert "🔗 http://grafana.lab.example:3000/alerting/grafana/disk-low/view?orgId=1" in msg
    assert "🌐 Grafana: http://grafana.lab.example:3000/" in msg


def test_internal_labels_are_hidden():
    payload = load_fixture("grafana-unified.json")
    payload["alerts"][0]["labels"]["__alert_rule_uid__"] = "abc123"
    assert "__alert_rule_uid__" not in ws.parse_and_format(payload)


def test_long_notifications_are_capped():
    payload = {"status": "firing", "title": "Many", "alerts": [
        {"status": "firing", "labels": {"alertname": f"A{i}"}} for i in range(12)
    ]}
    msg = ws.parse_and_format(payload)
    assert "*A9*" in msg and "*A10*" not in msg
    assert "… and 2 more alert(s)" in msg


def test_legacy_alert_message():
    msg = ws.parse_and_format(load_fixture("grafana-legacy.json"))
    assert msg.startswith("🔴 *GRAFANA ALERT (legacy)*")
    assert "📊 State: `ALERTING`" in msg
    assert "• lab-host-01 cpu: `97.5`" in msg
    assert "🔗 http://grafana.lab.example:3000/d/lab-node/node?tab=alert&panelId=2&orgId=1" in msg


@pytest.mark.parametrize("payload", [
    "plain text body",
    ["a", "list"],
    {"some": "json"},
    {"status": "firing", "alerts": [{"labels": ["not", "a", "dict"]}]},  # formatter fails
])
def test_unrecognised_payloads_are_forwarded_raw(payload):
    msg = ws.parse_and_format(payload)
    assert msg.startswith("❓ *GRAFANA ALERT (unrecognised format)*")


# ─── HTTP API ────────────────────────────────────────────────────────────────

def test_health_needs_no_token(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok"}


@pytest.mark.parametrize("headers, query", [
    ({}, ""),
    ({"Authorization": "Bearer wrong-token-0123456789"}, ""),
    ({"X-Grafana-Token": "wrong-token-0123456789"}, ""),
    ({"Authorization": f"Basic {SECRET}"}, ""),
    ({}, f"?token={SECRET}"),  # tokens in URLs end up in logs, so they are not accepted
])
def test_webhook_rejects_missing_or_wrong_token(client, bot, headers, query):
    resp = client.post("/grafana-webhook" + query,
                       json=load_fixture("grafana-unified.json"), headers=headers)
    assert resp.status_code == 401
    assert bot.calls == []


def test_rejected_tokens_are_not_logged(client, caplog):
    with caplog.at_level(logging.INFO, logger="grafana_webhook"):
        client.post("/grafana-webhook", json={},
                    headers={"Authorization": "Bearer guessed-token-123456"})
    assert "invalid token" in caplog.text
    assert "guessed-token-123456" not in caplog.text


@pytest.mark.parametrize("headers", [AUTH, {"X-Grafana-Token": SECRET}])
def test_webhook_forwards_formatted_alert_to_bot(client, bot, settings, headers):
    resp = client.post("/grafana-webhook", json=load_fixture("grafana-unified.json"), headers=headers)
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "sent"}
    (call,) = bot.calls
    assert call["url"] == settings.bot_url
    assert call["headers"] == {"Authorization": f"Bearer {BOT_TOKEN}"}
    assert call["timeout"] == settings.bot_timeout
    assert "*HighCPU*" in call["json"]["message"]


def test_non_json_body_is_forwarded_as_text(client, bot):
    resp = client.post("/grafana-webhook", data="disk almost full",
                       content_type="text/plain", headers=AUTH)
    assert resp.status_code == 200
    assert "disk almost full" in bot.messages[0]


def test_oversized_body_is_rejected(client, bot):
    resp = client.post("/grafana-webhook", data=b"x" * (ws.MAX_REQUEST_BYTES + 1), headers=AUTH)
    assert resp.status_code == 413
    assert bot.calls == []


def test_message_queued_by_bot_returns_202(settings):
    bot = FakeBot(FakeResponse(202, {"status": "queued", "queued": 1}))
    client = ws.create_app(settings, http=bot).test_client()
    resp = client.post("/grafana-webhook", json=load_fixture("grafana-legacy.json"), headers=AUTH)
    assert resp.status_code == 202
    assert resp.get_json() == {"status": "queued"}


@pytest.mark.parametrize("fake_bot", [
    FakeBot(error=requests.ConnectionError("connection refused")),
    FakeBot(error=requests.Timeout("timed out")),
    FakeBot(FakeResponse(500, {"error": "delivery failed"})),
    FakeBot(FakeResponse(401, {"error": "unauthorized"})),
], ids=["unreachable", "timeout", "http-500", "http-401"])
def test_bot_failure_returns_502(settings, fake_bot):
    client = ws.create_app(settings, http=fake_bot).test_client()
    resp = client.post("/grafana-webhook", json=load_fixture("grafana-unified.json"), headers=AUTH)
    assert resp.status_code == 502
    assert resp.get_json()["status"] == "error"


def test_test_endpoint_requires_token_and_post(client, bot):
    assert client.post("/test").status_code == 401
    assert client.get("/test", headers=AUTH).status_code == 405
    assert bot.calls == []


def test_test_endpoint_sends_synthetic_alert(client, bot):
    resp = client.post("/test", headers=AUTH)
    assert resp.status_code == 200
    assert "*BridgeTest*" in bot.messages[0]


# ─── contract with the Node.js bot ───────────────────────────────────────────

NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None or not (ROOT / "node_modules" / "express").is_dir(),
                    reason="needs Node.js and `npm ci`")
def test_contract_with_bot_http_api():
    """The real bot API (bot-app.js, fake WhatsApp sender) accepts what the receiver sends."""
    proc = subprocess.Popen(
        [NODE, str(ROOT / "tests" / "helpers" / "fake-bot.js")],
        stdout=subprocess.PIPE, text=True, env={**os.environ, "BOT_API_TOKEN": BOT_TOKEN},
    )
    try:
        port = json.loads(proc.stdout.readline())["port"]
        bot_url = f"http://127.0.0.1:{port}/send"

        good = ws.Settings(secret_token=SECRET, bot_api_token=BOT_TOKEN, bot_url=bot_url)
        resp = ws.create_app(good).test_client().post(
            "/grafana-webhook", json=load_fixture("grafana-unified.json"), headers=AUTH)
        assert resp.status_code == 200, resp.get_json()
        sent = requests.get(f"http://127.0.0.1:{port}/_sent", timeout=5).json()
        assert len(sent) == 1
        assert "*HighCPU*" in sent[0]["text"]

        wrong = ws.Settings(secret_token=SECRET, bot_api_token="wrong-bot-token-0123456789",
                            bot_url=bot_url)
        resp = ws.create_app(wrong).test_client().post("/test", headers=AUTH)
        assert resp.status_code == 502  # the bot rejected the token
    finally:
        proc.terminate()
        proc.wait(timeout=5)
