"use strict";

// Starts the real bot HTTP API (bot-app.js) with a fake WhatsApp sender on a
// random loopback port, for the Python <-> Node contract test.
// Prints {"port": N} on stdout; GET /_sent returns the messages "sent" so far.

const { Delivery, createApp, loadConfig } = require("../../bot-app");

const silent = { log() {}, warn() {}, error() {} };
const config = loadConfig({ BOT_API_TOKEN: process.env.BOT_API_TOKEN, TARGET_PHONE: "380000000000" });
const sent = [];
const delivery = new Delivery({
  sendMessage: async (chatId, text) => {
    sent.push({ chatId, text });
  },
  chatIds: config.chatIds,
  logger: silent,
});
delivery.setState("ready");

const app = createApp({ config, delivery, logger: silent });
app.get("/_sent", (req, res) => res.json(sent));

const server = app.listen(0, "127.0.0.1", () => {
  console.log(JSON.stringify({ port: server.address().port }));
});
process.on("SIGTERM", () => server.close(() => process.exit(0)));
