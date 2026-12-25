"use strict";

// Tests for bot-app.js. WhatsApp is replaced by a fake sender; nothing is sent.

const test = require("node:test");
const assert = require("node:assert/strict");
const { once } = require("node:events");

const {
  ConfigError, Delivery, QueueFullError, createApp, describeGroups, loadConfig, maskChatId,
} = require("../bot-app");

const TOKEN = "test-bot-token-0123456789abcdef";
const PHONE = "380000000000"; // placeholder in the documented format, not a real number
const GROUP = "120000000000000000";
const silent = { log() {}, warn() {}, error() {} };

function fakeSender({ failFor = [], delayMs = 0 } = {}) {
  const sent = [];
  const sendMessage = async (chatId, text) => {
    if (delayMs) await new Promise((resolve) => setTimeout(resolve, delayMs));
    if (failFor.includes(chatId)) throw new Error("not connected");
    sent.push([chatId, text]);
  };
  return { sent, sendMessage };
}

async function startApi(t, { state = "ready", maxQueue = 100, failFor } = {}) {
  const config = loadConfig({ BOT_API_TOKEN: TOKEN, TARGET_PHONE: PHONE });
  const sender = fakeSender({ failFor });
  const delivery = new Delivery({
    sendMessage: sender.sendMessage, chatIds: config.chatIds, maxQueue, throttleMs: 0, logger: silent,
  });
  delivery.state = state;
  const server = createApp({ config, delivery, logger: silent }).listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => {
    server.closeAllConnections();
    server.close();
  });
  const base = `http://127.0.0.1:${server.address().port}`;
  const send = (body, { token = TOKEN, raw } = {}) => fetch(`${base}/send`, {
    method: "POST",
    headers: { "content-type": "application/json", ...(token ? { authorization: `Bearer ${token}` } : {}) },
    body: raw ?? JSON.stringify(body),
  });
  return { base, send, sender, delivery };
}

// ─── configuration ──────────────────────────────────────────────────────────

test("loadConfig: loopback defaults and normalised recipients", () => {
  const config = loadConfig({
    BOT_API_TOKEN: TOKEN, TARGET_PHONE: "+380 00 000 0000", TARGET_GROUP: `${GROUP}@g.us`,
  });
  assert.equal(config.host, "127.0.0.1");
  assert.equal(config.port, 5055);
  assert.equal(config.targetPhone, PHONE);
  assert.deepEqual(config.chatIds, [`${PHONE}@c.us`, `${GROUP}@g.us`]);
  assert.equal(config.chromiumNoSandbox, false);
});

test("loadConfig: rejects missing, weak or malformed settings", () => {
  const cases = [
    [{ TARGET_PHONE: PHONE }, /BOT_API_TOKEN is not set/],
    [{ BOT_API_TOKEN: `${TOKEN} # bot token`, TARGET_PHONE: PHONE }, /inline comments/],
    [{ BOT_API_TOKEN: "short", TARGET_PHONE: PHONE }, /at least 16/],
    [{ BOT_API_TOKEN: TOKEN }, /TARGET_PHONE, TARGET_GROUP or both/],
    [{ BOT_API_TOKEN: TOKEN, TARGET_PHONE: "380-00-000" }, /TARGET_PHONE must be/],
    [{ BOT_API_TOKEN: TOKEN, TARGET_GROUP: "my group" }, /TARGET_GROUP must be/],
    [{ BOT_API_TOKEN: TOKEN, TARGET_PHONE: PHONE, BOT_PORT: "5055 # port" }, /BOT_PORT/],
  ];
  for (const [env, expected] of cases) {
    assert.throws(() => loadConfig(env), (err) => err instanceof ConfigError && expected.test(err.message),
      JSON.stringify(env));
  }
});

test("maskChatId keeps only the last four digits", () => {
  assert.equal(maskChatId("380000001234@c.us"), "********1234@c.us");
  assert.equal(maskChatId(`${GROUP}@g.us`), "**************0000@g.us");
});

test("LIST_GROUPS works before a recipient is configured and lists only groups", async () => {
  const config = loadConfig({ BOT_API_TOKEN: TOKEN, LIST_GROUPS: "true" });
  assert.deepEqual(config.chatIds, []);
  const chats = [
    { isGroup: true, name: "Lab alerts", id: { _serialized: `${GROUP}@g.us` } },
    { isGroup: false, name: "Someone", id: { _serialized: `${PHONE}@c.us` } },
  ];
  assert.deepEqual(describeGroups(chats), [`${GROUP}@g.us  Lab alerts`]);

  const delivery = new Delivery({ sendMessage: async () => {}, chatIds: config.chatIds, logger: silent });
  delivery.state = "ready";
  await assert.rejects(delivery.deliver("hi"), /no recipients/);
});

// ─── delivery ───────────────────────────────────────────────────────────────

test("Delivery: sends to every recipient when ready", async () => {
  const { sent, sendMessage } = fakeSender();
  const delivery = new Delivery({ sendMessage, chatIds: ["a@c.us", "b@g.us"], logger: silent });
  await delivery.setState("ready");
  assert.equal(await delivery.deliver("hello"), "sent");
  assert.deepEqual(sent, [["a@c.us", "hello"], ["b@g.us", "hello"]]);
});

test("Delivery: queues while connecting and flushes in order once ready", async () => {
  const { sent, sendMessage } = fakeSender();
  const delivery = new Delivery({ sendMessage, chatIds: ["a@c.us"], throttleMs: 0, logger: silent });
  assert.equal(await delivery.deliver("one"), "queued");
  assert.equal(await delivery.deliver("two"), "queued");
  assert.deepEqual(sent, []);
  await delivery.setState("ready");
  assert.deepEqual(sent.map(([, text]) => text), ["one", "two"]);
  assert.equal(delivery.queueLength, 0);
});

test("Delivery: messages arriving during a flush keep their order", async () => {
  const { sent, sendMessage } = fakeSender({ delayMs: 5 });
  const delivery = new Delivery({ sendMessage, chatIds: ["a@c.us"], throttleMs: 0, logger: silent });
  await delivery.deliver("one");
  await delivery.deliver("two");
  const flushing = delivery.setState("ready");
  assert.equal(await delivery.deliver("three"), "queued");
  await flushing;
  assert.deepEqual(sent.map(([, text]) => text), ["one", "two", "three"]);
});

test("Delivery: the queue is bounded", async () => {
  const delivery = new Delivery({ sendMessage: async () => {}, chatIds: ["a@c.us"], maxQueue: 2, logger: silent });
  await delivery.deliver("1");
  await delivery.deliver("2");
  await assert.rejects(delivery.deliver("3"), QueueFullError);
});

test("Delivery: a failed send while ready is reported, not queued", async () => {
  const { sent, sendMessage } = fakeSender({ failFor: ["b@g.us"] });
  const delivery = new Delivery({ sendMessage, chatIds: ["a@c.us", "b@g.us"], logger: silent });
  await delivery.setState("ready");
  await assert.rejects(delivery.deliver("hello"), /1 of 2 recipient/);
  assert.deepEqual(sent, [["a@c.us", "hello"]]);
  assert.equal(delivery.queueLength, 0);
});

// ─── HTTP API ───────────────────────────────────────────────────────────────

test("GET /health reports the WhatsApp state without personal data", async (t) => {
  const api = await startApi(t, { state: "connecting" });
  let res = await fetch(`${api.base}/health`);
  assert.equal(res.status, 503);
  const body = await res.json();
  assert.deepEqual(body, { status: "connecting", queued: 0 });
  api.delivery.state = "ready";
  res = await fetch(`${api.base}/health`);
  assert.equal(res.status, 200);
  assert.ok(!(await res.text()).includes(PHONE));
});

test("POST /send checks the bearer token before parsing the body", async (t) => {
  const api = await startApi(t);
  for (const token of [null, "wrong-token-0123456789abcdef"]) {
    const res = await api.send({ message: "hi" }, { token });
    assert.equal(res.status, 401);
    assert.equal(res.headers.get("www-authenticate"), "Bearer");
  }
  const res = await api.send(undefined, { token: null, raw: "{not json" });
  assert.equal(res.status, 401);
  assert.deepEqual(api.sender.sent, []);
});

test("POST /send delivers to the configured recipient", async (t) => {
  const api = await startApi(t);
  const res = await api.send({ message: "CPU high" });
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), { status: "sent", queued: 0 });
  assert.deepEqual(api.sender.sent, [[`${PHONE}@c.us`, "CPU high"]]);
  assert.equal(res.headers.get("x-powered-by"), null);
});

test("POST /send validates the request and never changes the recipient", async (t) => {
  const api = await startApi(t);
  const cases = [
    [{ raw: "{not json" }, 400],
    [{ body: {} }, 400],
    [{ body: { message: 42 } }, 400],
    [{ body: { message: "   " } }, 400],
    [{ body: { message: "x".repeat(60001) } }, 413],
    [{ raw: JSON.stringify({ message: "x".repeat(200 * 1024) }) }, 413],
    [{ body: { message: "hi", phone: "380000000001" } }, 403],
  ];
  for (const [{ body, raw }, status] of cases) {
    const res = await api.send(body, { raw });
    assert.equal(res.status, status, String(raw ?? JSON.stringify(body)).slice(0, 60));
  }
  assert.deepEqual(api.sender.sent, []);

  const res = await api.send({ message: "hi", phone: `+${PHONE}` });
  assert.equal(res.status, 200);
});

test("POST /send queues while WhatsApp is connecting and reports a full queue", async (t) => {
  const api = await startApi(t, { state: "connecting", maxQueue: 1 });
  let res = await api.send({ message: "first" });
  assert.equal(res.status, 202);
  assert.deepEqual(await res.json(), { status: "queued", queued: 1 });
  res = await api.send({ message: "second" });
  assert.equal(res.status, 503);
});

test("POST /send returns 502 when WhatsApp rejects the message", async (t) => {
  const api = await startApi(t, { failFor: [`${PHONE}@c.us`] });
  const res = await api.send({ message: "hi" });
  assert.equal(res.status, 502);
});
