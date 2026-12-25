"use strict";

/**
 * HTTP API and delivery logic of the WhatsApp bot, kept separate from the
 * WhatsApp client (index.js) so that it can be tested with a fake sender.
 */

const crypto = require("node:crypto");
const express = require("express");

const MAX_MESSAGE_LENGTH = 60000; // WhatsApp rejects text messages longer than 65536 characters
const MIN_TOKEN_LENGTH = 16;

class ConfigError extends Error {
  constructor(problems) {
    super(`Invalid configuration:\n- ${problems.join("\n- ")}`);
    this.problems = problems;
  }
}

class QueueFullError extends Error {}

/** "+380 XX..." or "380XX...@c.us" -> "380XX..."; "" when empty; null when invalid. */
function normalisePhone(value) {
  const text = String(value ?? "").replace(/\s+/g, "").replace(/^\+/, "").replace(/@c\.us$/, "");
  if (!text) return "";
  return /^\d{7,15}$/.test(text) ? text : null;
}

/** "120XXX" or "120XXX@g.us" -> "120XXX"; "" when empty; null when invalid. */
function normaliseGroup(value) {
  const text = String(value ?? "").trim().replace(/@g\.us$/, "");
  if (!text) return "";
  return /^\d{6,}(-\d+)?$/.test(text) ? text : null;
}

function loadConfig(env = process.env) {
  const problems = [];
  const get = (name) => String(env[name] ?? "").trim();

  const apiToken = get("BOT_API_TOKEN");
  if (!apiToken) {
    problems.push("BOT_API_TOKEN is not set (generate one with: openssl rand -hex 32)");
  } else if (/\s/.test(apiToken) || apiToken.startsWith("#")) {
    problems.push("BOT_API_TOKEN contains whitespace or starts with '#'; remove inline comments from the environment file");
  } else if (apiToken.length < MIN_TOKEN_LENGTH) {
    problems.push(`BOT_API_TOKEN must be at least ${MIN_TOKEN_LENGTH} characters long`);
  }

  const listGroups = get("LIST_GROUPS").toLowerCase() === "true";
  const phone = normalisePhone(get("TARGET_PHONE"));
  if (phone === null) problems.push("TARGET_PHONE must be an international number, digits only (for example 380XXXXXXXXX)");
  const group = normaliseGroup(get("TARGET_GROUP"));
  if (group === null) problems.push("TARGET_GROUP must be a group ID, for example 120XXXXXXXXXXXXXXX or 120XXXXXXXXXXXXXXX@g.us");
  if (phone === "" && group === "" && !listGroups) problems.push("set TARGET_PHONE, TARGET_GROUP or both");

  const port = Number(get("BOT_PORT") || 5055);
  if (!Number.isInteger(port) || port < 1 || port > 65535) problems.push("BOT_PORT must be a port number");

  const maxQueue = Number(get("BOT_MAX_QUEUE") || 100);
  if (!Number.isInteger(maxQueue) || maxQueue < 1) problems.push("BOT_MAX_QUEUE must be a positive integer");

  if (problems.length) throw new ConfigError(problems);

  return {
    host: get("BOT_HOST") || "127.0.0.1",
    port,
    apiToken,
    targetPhone: phone,
    targetGroup: group,
    chatIds: [phone && `${phone}@c.us`, group && `${group}@g.us`].filter(Boolean),
    maxQueue,
    chromiumPath: get("CHROMIUM_PATH") || undefined,
    chromiumNoSandbox: get("CHROMIUM_NO_SANDBOX").toLowerCase() === "true",
    sessionDir: get("WWEBJS_DATA_PATH") || ".wwebjs_auth",
    listGroups,
  };
}

/** For LIST_GROUPS=true: one line per group of the linked account, ID first. */
function describeGroups(chats) {
  return chats
    .filter((chat) => chat.isGroup)
    .map((chat) => `${chat.id._serialized}  ${chat.name}`);
}

/** Keep only the last four digits of a chat ID in logs. */
function maskChatId(chatId) {
  return String(chatId).replace(/\d(?=(?:\D*\d){4})/g, "*");
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Sends each message to every configured chat. While WhatsApp is not ready,
 * messages wait in a bounded in-memory queue that is flushed once it is.
 */
class Delivery {
  constructor({ sendMessage, chatIds, maxQueue = 100, throttleMs = 700, logger = console }) {
    this.sendMessage = sendMessage;
    this.chatIds = chatIds;
    this.maxQueue = maxQueue;
    this.throttleMs = throttleMs;
    this.logger = logger;
    this.queue = [];
    this.state = "connecting";
    this.flushing = null;
  }

  get queueLength() {
    return this.queue.length;
  }

  setState(state) {
    this.state = state;
    return state === "ready" ? this.flush() : Promise.resolve();
  }

  async deliver(message) {
    if (this.state === "ready" && !this.flushing && !this.queue.length) {
      await this.sendToAll(message);
      return "sent";
    }
    if (this.queue.length >= this.maxQueue) throw new QueueFullError(`queue is full (${this.maxQueue})`);
    this.queue.push(message);
    if (this.state === "ready") this.flush();
    return "queued";
  }

  async sendToAll(message) {
    if (!this.chatIds.length) throw new Error("no recipients configured");
    let failed = 0;
    for (const chatId of this.chatIds) {
      try {
        await this.sendMessage(chatId, message);
        this.logger.log(`Sent to ${maskChatId(chatId)}`);
      } catch (err) {
        failed += 1;
        this.logger.error(`Sending to ${maskChatId(chatId)} failed: ${err.message}`);
      }
    }
    if (failed) throw new Error(`${failed} of ${this.chatIds.length} recipient(s) failed`);
  }

  flush() {
    if (!this.flushing) {
      // .finally() runs after the assignment, even when there is nothing to send
      this.flushing = this.drain().finally(() => {
        this.flushing = null;
        if (this.queue.length && this.state === "ready") this.flush();
      });
    }
    return this.flushing;
  }

  async drain() {
    while (this.queue.length && this.state === "ready") {
      const message = this.queue.shift();
      try {
        await this.sendToAll(message);
      } catch (err) {
        this.logger.error(`Dropped a queued message: ${err.message}`);
      }
      if (this.queue.length) await sleep(this.throttleMs);
    }
  }
}

function sha256(text) {
  return crypto.createHash("sha256").update(text, "utf8").digest();
}

function requireBearerToken(expected) {
  const expectedDigest = sha256(expected);
  return (req, res, next) => {
    const match = /^Bearer\s+(\S+)\s*$/i.exec(req.get("authorization") || "");
    if (match && crypto.timingSafeEqual(sha256(match[1]), expectedDigest)) return next();
    res.set("WWW-Authenticate", "Bearer").status(401).json({ error: "unauthorized" });
  };
}

function createApp({ config, delivery, logger = console }) {
  const app = express();
  app.disable("x-powered-by");

  app.get("/health", (req, res) => {
    res.status(delivery.state === "ready" ? 200 : 503)
      .json({ status: delivery.state, queued: delivery.queueLength });
  });

  app.post("/send", requireBearerToken(config.apiToken), express.json({ limit: "100kb" }), async (req, res) => {
    const body = req.body ?? {};
    const message = body.message;
    if (typeof message !== "string" || !message.trim()) {
      return res.status(400).json({ error: "message must be a non-empty string" });
    }
    if (message.length > MAX_MESSAGE_LENGTH) {
      return res.status(413).json({ error: `message longer than ${MAX_MESSAGE_LENGTH} characters` });
    }
    // Recipients are fixed by configuration; a request cannot redirect messages.
    if (body.phone !== undefined && normalisePhone(body.phone) !== config.targetPhone) {
      return res.status(403).json({ error: "recipient not allowed" });
    }

    try {
      const status = await delivery.deliver(message);
      return res.status(status === "sent" ? 200 : 202).json({ status, queued: delivery.queueLength });
    } catch (err) {
      if (err instanceof QueueFullError) return res.status(503).json({ error: err.message });
      logger.error(`Delivery failed: ${err.message}`);
      return res.status(502).json({ error: "delivery failed" });
    }
  });

  app.use((err, req, res, next) => {
    if (err.type === "entity.parse.failed") return res.status(400).json({ error: "invalid JSON" });
    if (err.type === "entity.too.large") return res.status(413).json({ error: "request body too large" });
    logger.error(err);
    return res.status(500).json({ error: "internal error" });
  });

  return app;
}

module.exports = {
  ConfigError,
  Delivery,
  QueueFullError,
  createApp,
  describeGroups,
  loadConfig,
  maskChatId,
  normaliseGroup,
  normalisePhone,
};
