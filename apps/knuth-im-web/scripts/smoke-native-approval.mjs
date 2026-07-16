import nativeApprovalModule from "../electron/native-approval.cjs";

const { boundedJson, createNativeApprovalAdapter } = nativeApprovalModule;

function assert(condition, message) {
  if (!condition) {
    throw new Error(message);
  }
}

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

const calls = [];
let dialogCalls = 0;
const adapter = createNativeApprovalAdapter({
  backendManager: {
    connection: () => ({
      status: "ready",
      baseUrl: "http://127.0.0.1:8123",
      headers: { Authorization: "Bearer test-token" },
    }),
    nativeApprovalHeaders: () => ({
      Authorization: "Bearer test-token",
      "X-Knuth-Native-Approval-Token": "native-test-token",
    }),
  },
  getParentWindow: () => ({ id: "main-window" }),
  dialog: {
    async showMessageBox(_parent, options) {
      dialogCalls += 1;
      assert(options.defaultId === 0, "native dialog must default to no action");
      assert(options.detail.includes("[REDACTED]"), "dialog should show server-redacted preview");
      await Promise.resolve();
      return { response: 2 };
    },
  },
  async fetchImpl(url, options = {}) {
    calls.push({ url, options });
    if (url.endsWith("/threads/run_native_smoke/approvals")) {
      return jsonResponse({
        approvals: [
          {
            approvalId: "appr-native-smoke",
            title: "Approve shell",
            reason: "Run a command",
            risk: "high",
            preview: { command: "[REDACTED]" },
          },
        ],
      });
    }
    if (url.endsWith("/approve")) {
      return jsonResponse({
        status: "approved",
        resolvedBy: "native:user",
      });
    }
    return jsonResponse({ detail: "not found" }, 404);
  },
});

const request = {
  threadId: "run_native_smoke",
  approvalId: "appr-native-smoke",
};
const [first, duplicate] = await Promise.all([
  adapter.request(request),
  adapter.request(request),
]);

assert(first.status === "resolved", "native approval should resolve");
assert(duplicate.status === "resolved", "duplicate request should share the resolution");
assert(dialogCalls === 1, "duplicate renderer requests must show one native dialog");
assert(calls.length === 2, "adapter should perform one pending query and one resolution");
assert(
  calls[1].options.headers.Authorization === "Bearer test-token",
  "native adapter must use sidecar authentication",
);
assert(
  calls[1].options.headers["X-Knuth-Native-Approval-Token"] ===
    "native-test-token",
  "native adapter must prove the host-only capability",
);
const resolutionBody = JSON.parse(calls[1].options.body);
assert(!("actor" in resolutionBody), "renderer-controlled body must not choose actor");
assert(resolutionBody.decision === "approved", "dialog choice must map to approval");
assert(boundedJson({ text: "x".repeat(5000) }).endsWith("…"), "preview must be bounded");

console.log("Native approval smoke passed");
