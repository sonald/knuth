const RUN_ID = /^run_[A-Za-z0-9_-]{1,80}$/;

function boundedJson(value, limit = 4000) {
  let text;
  try {
    text = JSON.stringify(value, null, 2);
  } catch {
    text = String(value);
  }
  return text.length <= limit ? text : `${text.slice(0, limit)}\n…`;
}

function validateRequest(input) {
  if (
    !input ||
    typeof input !== "object" ||
    typeof input.threadId !== "string" ||
    !RUN_ID.test(input.threadId) ||
    typeof input.approvalId !== "string" ||
    input.approvalId.length < 1 ||
    input.approvalId.length > 512
  ) {
    throw new Error("Invalid native approval request");
  }
  return { threadId: input.threadId, approvalId: input.approvalId };
}

function dialogOptions(approval) {
  const detail = [
    approval.risk ? `Risk: ${approval.risk}` : "",
    approval.reason || "",
    approval.preview ? boundedJson(approval.preview) : "",
  ]
    .filter(Boolean)
    .join("\n\n");
  return {
    type: "warning",
    buttons: ["Not Now", "Deny", "Approve"],
    defaultId: 0,
    cancelId: 0,
    noLink: true,
    title: "Knuth tool approval",
    message: approval.title || "Approve tool call?",
    detail,
  };
}

function createNativeApprovalAdapter({
  dialog,
  backendManager,
  getParentWindow,
  fetchImpl = fetch,
}) {
  const inFlight = new Map();

  async function request(input) {
    const { threadId, approvalId } = validateRequest(input);
    const existing = inFlight.get(approvalId);
    if (existing) {
      return existing;
    }
    const pending = resolve(threadId, approvalId).finally(() => {
      inFlight.delete(approvalId);
    });
    inFlight.set(approvalId, pending);
    return pending;
  }

  async function resolve(threadId, approvalId) {
    const connection = backendManager.connection();
    if (!connection?.baseUrl || connection.status === "failed") {
      return { status: "unavailable" };
    }
    const headers = connection.headers ?? {};
    const nativeHeaders = backendManager.nativeApprovalHeaders?.();
    if (!nativeHeaders) {
      return { status: "unavailable" };
    }
    const response = await fetchImpl(
      `${connection.baseUrl}/threads/${encodeURIComponent(threadId)}/approvals`,
      { cache: "no-store", headers },
    );
    if (response.status === 404) {
      return { status: "stale" };
    }
    if (!response.ok) {
      throw new Error(await response.text());
    }
    const body = await response.json();
    const approval = Array.isArray(body.approvals)
      ? body.approvals.find((item) => item?.approvalId === approvalId)
      : undefined;
    if (!approval) {
      return { status: "stale" };
    }

    const parent = getParentWindow();
    const choice = parent
      ? await dialog.showMessageBox(parent, dialogOptions(approval))
      : await dialog.showMessageBox(dialogOptions(approval));
    const decision =
      choice.response === 2
        ? "approved"
        : choice.response === 1
          ? "denied"
          : undefined;
    if (!decision) {
      return { status: "dismissed" };
    }

    const resolved = await fetchImpl(`${connection.baseUrl}/approve`, {
      method: "POST",
      headers: { ...nativeHeaders, "content-type": "application/json" },
      body: JSON.stringify({
        approvalId,
        decision,
      }),
    });
    if (resolved.status === 404) {
      return { status: "stale" };
    }
    if (resolved.status === 409) {
      return { status: "conflict" };
    }
    if (!resolved.ok) {
      throw new Error(await resolved.text());
    }
    const resolution = await resolved.json();
    const resolvedBy = resolution.resolvedBy ?? resolution.resolved_by;
    if (resolvedBy && resolvedBy !== "native:user") {
      return { status: "stale" };
    }
    return { status: "resolved", decision };
  }

  return { request };
}

module.exports = {
  boundedJson,
  createNativeApprovalAdapter,
  dialogOptions,
};
