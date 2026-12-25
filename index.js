"use strict";

/**
 * WhatsApp bot: receives POST /send from webhook_server.py and delivers the
 * message through WhatsApp Web (whatsapp-web.js, headless Chromium).
 * Pair it once by scanning the QR code printed on first start.
 */

try {
  process.loadEnvFile(); // ./.env for local runs; variables already set take precedence
} catch (err) {
  if (err.code !== "ENOENT") throw err;
}

const { Client, LocalAuth } = require("whatsapp-web.js");
const qrcode = require("qrcode-terminal");
const { ConfigError, Delivery, createApp, describeGroups, loadConfig, maskChatId } = require("./bot-app");

let config;
try {
  config = loadConfig(process.env);
} catch (err) {
  if (!(err instanceof ConfigError)) throw err;
  console.error(err.message);
  process.exit(2);
}

const chromiumArgs = ["--disable-dev-shm-usage", "--disable-gpu"];
if (config.chromiumNoSandbox) {
  chromiumArgs.push("--no-sandbox", "--disable-setuid-sandbox");
  console.warn("Chromium sandbox disabled (CHROMIUM_NO_SANDBOX=true)");
}

const client = new Client({
  authStrategy: new LocalAuth({ clientId: "grafana-bot", dataPath: config.sessionDir }),
  puppeteer: {
    headless: true,
    executablePath: config.chromiumPath,
    args: chromiumArgs,
  },
  authTimeoutMs: 60000,
  qrMaxRetries: 5,
});

const delivery = new Delivery({
  sendMessage: (chatId, text) => client.sendMessage(chatId, text),
  chatIds: config.chatIds,
  maxQueue: config.maxQueue,
});

client.on("qr", (qr) => {
  console.log("\nScan this QR code in WhatsApp: Settings → Linked devices → Link a device\n");
  qrcode.generate(qr, { small: true });
});

client.on("authenticated", () => {
  console.log("WhatsApp: authenticated");
});

client.on("ready", async () => {
  console.log(`WhatsApp: ready; recipients: ${config.chatIds.map(maskChatId).join(", ") || "none"}`);
  delivery.setState("ready");
  if (config.listGroups) {
    try {
      const lines = describeGroups(await client.getChats());
      console.log(lines.length ? `Groups (use the ID as TARGET_GROUP):\n${lines.join("\n")}` : "No groups found");
    } catch (err) {
      console.error(`Could not list groups: ${err.message}`);
    }
  }
});

client.on("auth_failure", (msg) => {
  delivery.setState("auth_failure");
  console.error(`WhatsApp: authentication failed (${msg}). Remove ${config.sessionDir} and pair again.`);
});

client.on("disconnected", (reason) => {
  delivery.setState("connecting");
  console.warn(`WhatsApp: disconnected (${reason}); reconnecting in 10 s`);
  setTimeout(() => {
    client.initialize().catch((err) => console.error(`Reconnect failed: ${err.message}`));
  }, 10000);
});

const app = createApp({ config, delivery });
const server = app.listen(config.port, config.host, () => {
  console.log(`HTTP API on http://${config.host}:${config.port} (POST /send, GET /health)`);
  if (!["127.0.0.1", "::1", "localhost"].includes(config.host)) {
    console.warn(`Listening on ${config.host}: allow only the webhook receiver to reach this port`);
  }
});
server.on("error", (err) => {
  console.error(`HTTP server error: ${err.message}`);
  process.exit(1);
});

console.log("Starting the WhatsApp client...");
client.initialize().catch((err) => {
  console.error(`WhatsApp client failed to start: ${err.message}`);
  process.exit(1);
});

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, async () => {
    console.log(`${signal} received, shutting down`);
    server.close();
    await client.destroy().catch(() => {});
    process.exit(0);
  });
}
