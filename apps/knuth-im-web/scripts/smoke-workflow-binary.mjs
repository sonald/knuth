import { spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import backendManager from "../electron/backend-manager.cjs";

const { getFreePort, waitForHealth } = backendManager;

const appRoot = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const host = "127.0.0.1";
const modelPort = await getFreePort(host);
const sidecarPort = await getFreePort(host);
const baseUrl = `http://${host}:${sidecarPort}`;
const modelBaseUrl = `http://${host}:${modelPort}/v1`;
const token = crypto.randomBytes(32).toString("hex");
const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), "knuth-workflow-binary-"));
const workspace = path.join(tempRoot, "workspace");
const dbPath = path.join(tempRoot, "knuth-im.db");
fs.mkdirSync(workspace);

const executable = process.platform === "win32" ? "knuth-im.exe" : "knuth-im";
const binaryCandidates = [
  path.join(appRoot, "sidecar", "knuth-im", executable),
  path.join(appRoot, "sidecar", executable),
];
const binaryPath = binaryCandidates.find((candidate) => fs.existsSync(candidate));
if (!binaryPath) {
  throw new Error(
    `Sidecar binary not found at ${binaryCandidates.join(" or ")}; run npm run sidecar:build first.`,
  );
}

const workflowScript = `
const outputs = await pipeline(args.items, async (item, index) => {
  return await agent(
    \`review:\${index}\`,
    \`child:\${item}\`,
    {label: item, maxTurns: 2},
  );
});
return outputs.map(output => output.answer);
`;
const modelRequests = [];

function assert(condition, message) {
  if (!condition) {
    throw new Error(message);
  }
}

function readBody(request) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    request.on("data", (chunk) => chunks.push(chunk));
    request.on("end", () => {
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString("utf8")));
      } catch (error) {
        reject(error);
      }
    });
    request.on("error", reject);
  });
}

function streamChunks(response, chunks) {
  response.writeHead(200, {
    "content-type": "text/event-stream",
    "cache-control": "no-cache",
    connection: "keep-alive",
  });
  for (const chunk of chunks) {
    response.write(`data: ${JSON.stringify(chunk)}\n\n`);
  }
  response.end("data: [DONE]\n\n");
}

function contentChunks(content) {
  const id = `chatcmpl_${crypto.randomBytes(8).toString("hex")}`;
  return [
    {
      id,
      object: "chat.completion.chunk",
      created: Math.floor(Date.now() / 1000),
      model: "workflow-smoke-model",
      choices: [
        {
          index: 0,
          delta: { role: "assistant", content },
          finish_reason: null,
        },
      ],
    },
    {
      id,
      object: "chat.completion.chunk",
      created: Math.floor(Date.now() / 1000),
      model: "workflow-smoke-model",
      choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
    },
    {
      id,
      object: "chat.completion.chunk",
      created: Math.floor(Date.now() / 1000),
      model: "workflow-smoke-model",
      choices: [],
      usage: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 },
    },
  ];
}

function workflowToolChunks() {
  const id = `chatcmpl_${crypto.randomBytes(8).toString("hex")}`;
  return [
    {
      id,
      object: "chat.completion.chunk",
      created: Math.floor(Date.now() / 1000),
      model: "workflow-smoke-model",
      choices: [
        {
          index: 0,
          delta: {
            role: "assistant",
            tool_calls: [
              {
                index: 0,
                id: "workflow-call-1",
                type: "function",
                function: {
                  name: "workflow",
                  arguments: JSON.stringify({
                    name: "packaged-parallel-review",
                    script: workflowScript,
                    args: { items: ["one", "two"] },
                  }),
                },
              },
            ],
          },
          finish_reason: null,
        },
      ],
    },
    {
      id,
      object: "chat.completion.chunk",
      created: Math.floor(Date.now() / 1000),
      model: "workflow-smoke-model",
      choices: [{ index: 0, delta: {}, finish_reason: "tool_calls" }],
    },
  ];
}

const modelServer = http.createServer(async (request, response) => {
  try {
    if (request.method !== "POST" || !request.url?.endsWith("/chat/completions")) {
      response.writeHead(404).end();
      return;
    }
    const body = await readBody(request);
    modelRequests.push(body);
    const messages = Array.isArray(body.messages) ? body.messages : [];
    const tools = Array.isArray(body.tools) ? body.tools : [];
    const latestUser = [...messages]
      .reverse()
      .find((message) => message?.role === "user")?.content;
    const hasToolResult = messages.some((message) => message?.role === "tool");

    if (typeof latestUser === "string" && latestUser.startsWith("child:")) {
      const toolNames = tools.map((tool) => tool?.function?.name);
      assert(
        !toolNames.includes("workflow"),
        "Workflow child model request must not expose the workflow tool.",
      );
      streamChunks(response, contentChunks(`answer:${latestUser}`));
      return;
    }
    if (hasToolResult) {
      streamChunks(response, contentChunks("parent saw packaged workflow result"));
      return;
    }
    streamChunks(response, workflowToolChunks());
  } catch (error) {
    response.writeHead(500, { "content-type": "application/json" });
    response.end(
      JSON.stringify({ error: error instanceof Error ? error.message : String(error) }),
    );
  }
});

await new Promise((resolve, reject) => {
  modelServer.once("error", reject);
  modelServer.listen(modelPort, host, resolve);
});

const child = spawn(
  binaryPath,
  [
    "--host",
    host,
    "--port",
    String(sidecarPort),
    "--db-path",
    dbPath,
    "--workspace",
    workspace,
  ],
  {
    cwd: workspace,
    env: {
      ...process.env,
      KNUTH_API_KEY: "workflow-binary-smoke-key",
      KNUTH_BASE_URL: modelBaseUrl,
      KNUTH_MODEL: "workflow-smoke-model",
      KNUTH_TIMEOUT: "15",
      KNUTH_IM_AUTH_TOKEN: token,
    },
    stdio: ["ignore", "pipe", "pipe"],
  },
);

let stdout = "";
let stderr = "";
child.stdout.on("data", (chunk) => {
  stdout += chunk.toString();
});
child.stderr.on("data", (chunk) => {
  stderr += chunk.toString();
});

const headers = {
  Authorization: `Bearer ${token}`,
  "content-type": "application/json",
};
const runId = "run_workflow_binary_smoke";

async function requestJson(url, init = {}) {
  const response = await fetch(url, {
    ...init,
    headers: { ...headers, ...(init.headers ?? {}) },
  });
  const text = await response.text();
  if (!response.ok) {
    throw new Error(`${init.method ?? "GET"} ${url} returned ${response.status}: ${text}`);
  }
  return text ? JSON.parse(text) : {};
}

async function invokeAgent(messages) {
  const response = await fetch(`${baseUrl}/agent`, {
    method: "POST",
    headers,
    body: JSON.stringify({
      threadId: runId,
      runId,
      messages,
      tools: [],
      context: [],
      state: {},
      forwardedProps: {},
    }),
  });
  const body = await response.text();
  if (!response.ok) {
    throw new Error(`POST /agent returned ${response.status}: ${body}`);
  }
  return body;
}

function stop() {
  if (!child.killed) {
    child.kill("SIGTERM");
  }
  modelServer.close();
}

try {
  await waitForHealth(baseUrl, 120_000);

  const approvalStream = await invokeAgent([
    { role: "user", content: "Run the packaged workflow smoke." },
  ]);
  assert(
    approvalStream.includes("knuth.approval_requested"),
    "Initial parent stream did not request workflow launch approval.",
  );

  const approvals = await requestJson(`${baseUrl}/threads/${runId}/approvals`);
  assert(approvals.approvals?.length === 1, "Expected one pending workflow approval.");
  assert(
    approvals.approvals[0].toolCallId === "workflow-call-1",
    "Workflow approval did not target the expected tool call.",
  );
  await requestJson(`${baseUrl}/approve`, {
    method: "POST",
    body: JSON.stringify({
      approvalId: approvals.approvals[0].approvalId,
      decision: "approved",
    }),
  });

  const toolWaitStream = await invokeAgent([]);
  assert(
    toolWaitStream.includes("knuth.tool_result_required"),
    "Approved parent stream did not reach the workflow result wait.",
  );
  const pending = await requestJson(`${baseUrl}/threads/${runId}/tool-requests`);
  assert(pending.requests?.length === 1, "Expected one pending workflow request.");
  assert(pending.requests[0].toolName === "workflow", "Pending tool must be workflow.");

  const resolution = await requestJson(`${baseUrl}/workflow`, {
    method: "POST",
    body: JSON.stringify({
      runId,
      toolCallId: pending.requests[0].toolCallId,
    }),
  });
  assert(resolution.status === "resolved", "Packaged workflow did not resolve.");
  assert(resolution.outcome === "succeeded", "Packaged workflow did not succeed.");

  const finalStream = await invokeAgent([]);
  assert(
    finalStream.includes("parent saw packaged workflow result"),
    "Parent run did not resume with the durable workflow result.",
  );

  const threads = await requestJson(`${baseUrl}/threads`);
  assert(threads.threads?.length === 1, "Expected one root workflow thread.");
  const root = threads.threads[0];
  assert(root.threadId === runId, "Unexpected workflow root run id.");
  assert(root.status === "succeeded", `Expected succeeded parent, got ${root.status}.`);
  assert(root.children?.length === 2, "Expected two deterministic workflow child runs.");
  assert(
    new Set(root.children.map((item) => item.childKey)).size === 2 &&
      root.children.some((item) => item.childKey === "review:0") &&
      root.children.some((item) => item.childKey === "review:1"),
    "Workflow child runs did not retain their call keys.",
  );
  assert(
    root.children.every((item) => item.status === "succeeded"),
    "Every workflow child run must succeed.",
  );
  assert(
    modelRequests.filter((request) =>
      request.messages?.some(
        (message) =>
          message?.role === "user" &&
          typeof message.content === "string" &&
          message.content.startsWith("child:"),
      ),
    ).length === 2,
    "Expected exactly two child model calls.",
  );

  console.log(`Packaged workflow smoke passed at ${baseUrl}`);
} catch (error) {
  console.error(error instanceof Error ? error.message : String(error));
  if (stdout.trim()) {
    console.error("sidecar stdout:");
    console.error(stdout.trim());
  }
  if (stderr.trim()) {
    console.error("sidecar stderr:");
    console.error(stderr.trim());
  }
  process.exitCode = 1;
} finally {
  stop();
  fs.rmSync(tempRoot, { recursive: true, force: true });
}
