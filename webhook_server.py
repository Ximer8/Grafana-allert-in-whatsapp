#!/usr/bin/env python3
"""Grafana -> WhatsApp alert bridge: webhook receiver.

Accepts Grafana alert notifications on POST /grafana-webhook, formats them as a
text message and forwards the message to the WhatsApp bot (index.js) on POST /send.
Grafana unified alerting payloads, legacy alerting payloads and, as a fallback,
any other JSON or text body are accepted.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

import requests
from flask import Flask, jsonify, request

log = logging.getLogger("grafana_webhook")

MAX_ALERTS_PER_MESSAGE = 10
MAX_RAW_CHARS = 3000
MIN_TOKEN_LENGTH = 16
MAX_REQUEST_BYTES = 1024 * 1024

STATUS_EMOJI = {
    "firing":   "🔴",
    "resolved": "✅",
    "pending":  "🟡",
    "no_data":  "⚪",
    "nodata":   "⚪",
    "unknown":  "❓",
    "ok":       "✅",
    "alerting": "🔴",
    "error":    "💥",
}

SEVERITY_EMOJI = {
    "critical": "🚨",
    "high":     "🔥",
    "warning":  "⚠️",
    "info":     "ℹ️",
    "low":      "🔵",
}


# ─── CONFIGURATION ───────────────────────────────────────────────────────────

class ConfigError(ValueError):
    """The environment does not contain a usable configuration."""


def _check_token(name: str, value: str) -> None:
    if not value:
        raise ConfigError(f"{name} is not set (generate one with: openssl rand -hex 32)")
    if any(ch.isspace() for ch in value) or value.startswith("#"):
        raise ConfigError(
            f"{name} contains whitespace or starts with '#'; "
            "remove inline comments from the environment file"
        )
    if len(value) < MIN_TOKEN_LENGTH:
        raise ConfigError(f"{name} must be at least {MIN_TOKEN_LENGTH} characters long")


@dataclass(frozen=True)
class Settings:
    secret_token: str
    bot_api_token: str
    bot_url: str = "http://127.0.0.1:5055/send"
    host: str = "127.0.0.1"
    port: int = 5000
    bot_timeout: float = 10.0
    log_file: str = ""
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env

        def get(name: str, default: str = "") -> str:
            return (env.get(name) or "").strip() or default

        secret_token = get("SECRET_TOKEN")
        bot_api_token = get("BOT_API_TOKEN")
        _check_token("SECRET_TOKEN", secret_token)
        _check_token("BOT_API_TOKEN", bot_api_token)

        port_text = get("FLASK_PORT", "5000")
        if not port_text.isdigit() or not 0 < int(port_text) < 65536:
            raise ConfigError(f"FLASK_PORT must be a port number, got {port_text!r}")

        bot_url = get("WHATSAPP_BOT_URL", cls.bot_url)
        if not bot_url.startswith(("http://", "https://")):
            raise ConfigError(f"WHATSAPP_BOT_URL must be an http(s) URL, got {bot_url!r}")

        log_level = get("LOG_LEVEL", cls.log_level).upper()
        if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
            raise ConfigError(f"LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR, got {log_level!r}")

        return cls(
            secret_token=secret_token,
            bot_api_token=bot_api_token,
            bot_url=bot_url,
            host=get("FLASK_HOST", cls.host),
            port=int(port_text),
            log_file=get("LOG_FILE"),
            log_level=log_level,
        )


def configure_logging(log_file: str = "", level: str = "INFO") -> None:
    """Log to stderr (the journal under systemd) and optionally to a file. Idempotent."""
    log.setLevel(level)
    if log.handlers:
        return
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    for handler in handlers:
        handler.setFormatter(formatter)
        log.addHandler(handler)


# ─── FORMATTING ──────────────────────────────────────────────────────────────

_EXTRA_FRACTION = re.compile(r"(\.\d{6})\d+")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _ts(value: Any) -> str:
    """Render an RFC 3339 timestamp in UTC; Grafana's zero time ("0001-...") becomes ""."""
    if not isinstance(value, str) or not value.strip() or value.startswith("0001-"):
        return ""
    text = _EXTRA_FRACTION.sub(r"\1", value.strip())
    if text[-1] in "Zz":
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return value[:40]
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _text(value: Any, default: str = "") -> str:
    return default if value is None else str(value)


def _link(value: Any) -> str:
    return value if isinstance(value, str) and value.startswith(("http://", "https://")) else ""


def format_unified_alert(payload: dict) -> str:
    """Grafana unified alerting (Grafana 8+): title, status, alerts[], externalURL, ..."""
    title     = _text(payload.get("title"), "Grafana Alert")
    status    = _text(payload.get("status"), "unknown").lower()
    group_key = _text(payload.get("groupKey"))
    alerts    = [a for a in payload.get("alerts") or [] if isinstance(a, dict)]

    lines = [
        f"{STATUS_EMOJI.get(status, '❓')} *GRAFANA ALERT*",
        f"📋 *{title}*",
        f"📊 Status: `{status.upper()}`",
        f"🕒 Received: {_utc_now()}",
    ]
    if group_key:
        lines.append(f"🔑 Group: `{group_key}`")

    for i, alert in enumerate(alerts[:MAX_ALERTS_PER_MESSAGE], 1):
        a_status  = _text(alert.get("status"), "unknown").lower()
        labels    = alert.get("labels") or {}
        annots    = alert.get("annotations") or {}
        a_name    = _text(labels.get("alertname"), f"Alert #{i}")
        severity  = _text(labels.get("severity"))
        summary   = _text(annots.get("summary"))
        desc      = _text(annots.get("description") or annots.get("message"))
        starts_at = _ts(alert.get("startsAt"))
        ends_at   = _ts(alert.get("endsAt"))
        link      = (_link(alert.get("panelURL")) or _link(alert.get("dashboardURL"))
                     or _link(alert.get("generatorURL")))

        lines.append(f"\n{'─' * 28}")
        lines.append(f"{STATUS_EMOJI.get(a_status, '❓')} "
                     f"{SEVERITY_EMOJI.get(severity.lower(), '')} *{a_name}*")
        if severity:
            lines.append(f"   Severity: `{severity.upper()}`")
        if summary:
            lines.append(f"   📝 {summary}")
        if desc:
            lines.append(f"   {desc}")

        extra = {k: v for k, v in labels.items()
                 if k not in {"alertname", "severity"} and not str(k).startswith("__")}
        if extra:
            lines.append("   🏷 " + ", ".join(f"{k}={v}" for k, v in list(extra.items())[:6]))
        if starts_at:
            lines.append(f"   ⏱ Started: {starts_at}")
        if ends_at:
            lines.append(f"   ⏹ Ended:   {ends_at}")
        if link:
            lines.append(f"   🔗 {link}")

    hidden = len(alerts) - MAX_ALERTS_PER_MESSAGE
    if hidden > 0:
        lines.append(f"\n… and {hidden} more alert(s) in this notification")

    ext_url = _link(payload.get("externalURL"))
    if ext_url:
        lines.append(f"\n🌐 Grafana: {ext_url}")

    return "\n".join(lines)


def format_legacy_alert(payload: dict) -> str:
    """Grafana legacy alerting (before Grafana 11): title, state, message, ruleUrl, evalMatches[]."""
    title    = _text(payload.get("title"), "Grafana Alert")
    state    = _text(payload.get("state"), "unknown").lower()
    message  = _text(payload.get("message"))
    rule_url = _link(payload.get("ruleUrl"))

    lines = [
        f"{STATUS_EMOJI.get(state, '❓')} *GRAFANA ALERT (legacy)*",
        f"📋 *{title}*",
        f"📊 State: `{state.upper()}`",
        f"🕒 Received: {_utc_now()}",
    ]
    if message:
        lines.append(f"\n📝 {message}")

    matches = [m for m in payload.get("evalMatches") or [] if isinstance(m, dict)]
    if matches:
        lines.append("\n📈 *Metrics:*")
        for m in matches:
            lines.append(f"   • {_text(m.get('metric'), 'N/A')}: `{m.get('value')}`")

    if rule_url:
        lines.append(f"\n🔗 {rule_url}")

    return "\n".join(lines)


def format_unknown_payload(payload: Any) -> str:
    """Fallback for any other body: forward it as readable text, truncated."""
    if isinstance(payload, str):
        body = payload
    else:
        try:
            body = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        except (TypeError, ValueError):
            body = str(payload)
    return "\n".join([
        "❓ *GRAFANA ALERT (unrecognised format)*",
        f"🕒 Received: {_utc_now()}",
        "",
        "```",
        body[:MAX_RAW_CHARS],
        "```",
    ])


def parse_and_format(payload: Any) -> str:
    """Pick a formatter for the payload. Never raises: falls back to a raw dump."""
    if not isinstance(payload, dict):
        return format_unknown_payload(payload)
    try:
        if isinstance(payload.get("alerts"), list):
            return format_unified_alert(payload)
        if "state" in payload or "evalMatches" in payload:
            return format_legacy_alert(payload)
        if "status" in payload and "title" in payload:
            return format_unified_alert(payload)
    except Exception:  # a malformed payload must still reach the recipient
        log.exception("Formatter failed; forwarding the raw payload")
    return format_unknown_payload(payload)


def build_test_payload() -> dict:
    """A synthetic unified-alerting notification used by POST /test."""
    return {
        "receiver": "whatsapp",
        "status": "firing",
        "title": "[FIRING:1] Test alert from the Grafana → WhatsApp bridge",
        "orgId": 1,
        "alerts": [{
            "status": "firing",
            "labels": {"alertname": "BridgeTest", "severity": "info"},
            "annotations": {"summary": "Test notification; no action needed"},
            "startsAt": datetime.now(timezone.utc).isoformat(),
            "endsAt": "0001-01-01T00:00:00Z",
        }],
    }


# ─── HTTP APP ────────────────────────────────────────────────────────────────

def create_app(settings: Settings | None = None, http: Any = None) -> Flask:
    """Build the Flask app. `http` is anything with a requests-compatible post()."""
    if settings is None:
        _load_dotenv()
        settings = Settings.from_env()
    configure_logging(settings.log_file, settings.log_level)
    http = http or requests
    expected = settings.secret_token.encode()

    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES

    def authorized() -> bool:
        presented = request.headers.get("X-Grafana-Token", "")
        auth = request.headers.get("Authorization", "")
        if not presented and auth[:7].lower() == "bearer ":
            presented = auth[7:].strip()
        return bool(presented) and hmac.compare_digest(presented.encode(), expected)

    def unauthorized():
        log.warning("Rejected %s %s from %s: missing or invalid token",
                    request.method, request.path, request.remote_addr)
        return jsonify(error="unauthorized"), 401

    def deliver(text: str):
        try:
            resp = http.post(
                settings.bot_url,
                json={"message": text},
                headers={"Authorization": f"Bearer {settings.bot_api_token}"},
                timeout=settings.bot_timeout,
            )
        except requests.RequestException as exc:
            log.error("WhatsApp bot unreachable at %s: %s", settings.bot_url, exc)
            return jsonify(status="error", error="whatsapp bot unreachable"), 502

        if not 200 <= resp.status_code < 300:
            log.error("WhatsApp bot returned HTTP %s: %s", resp.status_code, resp.text[:200])
            return jsonify(status="error",
                           error=f"whatsapp bot returned HTTP {resp.status_code}"), 502

        try:
            bot_status = resp.json().get("status", "sent")
        except (ValueError, AttributeError):
            bot_status = "sent"
        log.info("Handed over to the WhatsApp bot (status: %s)", bot_status)
        return jsonify(status=bot_status), 200 if bot_status == "sent" else 202

    @app.get("/health")
    def health():
        return jsonify(status="ok")

    @app.post("/grafana-webhook")
    def grafana_webhook():
        if not authorized():
            return unauthorized()

        payload = request.get_json(force=True, silent=True)
        if payload is None:
            payload = request.get_data(as_text=True)
            log.warning("Body is not JSON (%d bytes); forwarding it as text", len(payload))

        if isinstance(payload, dict):
            alerts = payload.get("alerts")
            log.info("Alert received: title=%r status=%r alerts=%d",
                     payload.get("title"), payload.get("status") or payload.get("state"),
                     len(alerts) if isinstance(alerts, list) else 0)
        if log.isEnabledFor(logging.DEBUG):
            log.debug("Payload: %s", json.dumps(payload, ensure_ascii=False, default=str)[:2000])

        return deliver(parse_and_format(payload))

    @app.post("/test")
    def send_test_alert():
        if not authorized():
            return unauthorized()
        log.info("Sending a test alert")
        return deliver(parse_and_format(build_test_payload()))

    return app


def _load_dotenv() -> None:
    """Load ./.env for local runs. Variables already in the environment win."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(os.path.join(os.getcwd(), ".env"), override=False)


def main() -> None:
    _load_dotenv()
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        configure_logging()
        log.error("Configuration error: %s", exc)
        raise SystemExit(2) from None

    app = create_app(settings)
    log.info("Webhook receiver: http://%s:%d/grafana-webhook (Flask development server)",
             settings.host, settings.port)
    log.info("Forwarding to:    %s", settings.bot_url)
    if settings.host not in {"127.0.0.1", "::1", "localhost"}:
        log.warning("Listening on %s: allow only Grafana to reach this port", settings.host)
    app.run(host=settings.host, port=settings.port, debug=False)


if __name__ == "__main__":
    main()
