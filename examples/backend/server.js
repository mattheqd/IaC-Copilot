const express = require("express");

const app = express();
const PORT = Number(process.env.PORT || 3000);
const APP_NAME = process.env.APP_NAME || "iac-copilot-backend";

app.use(express.json());

app.get("/", (_req, res) => {
  res.json({ ok: true, app: APP_NAME, hint: "try GET /api/hello or /api/items" });
});

app.get("/health", (_req, res) => {
  res.json({ status: "ok" });
});

app.get("/api/hello", (_req, res) => {
  res.json({
    message: `Hello from ${APP_NAME}`,
    time: new Date().toISOString(),
    pid: process.pid,
  });
});

app.get("/api/items", (_req, res) => {
  res.json({
    items: [
      { id: 1, name: "kind cluster", emoji: "k8s" },
      { id: 2, name: "helm chart", emoji: "chart" },
      { id: 3, name: "langgraph agent", emoji: "graph" },
    ],
  });
});

app.listen(PORT, "0.0.0.0", () => {
  console.log(`[${APP_NAME}] listening on http://0.0.0.0:${PORT}`);
});
