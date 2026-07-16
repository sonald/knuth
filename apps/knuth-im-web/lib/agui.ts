import { HttpAgent, type BaseEvent, type RunAgentInput } from "@ag-ui/client";

export const DEFAULT_AGENT_URL =
  process.env.NEXT_PUBLIC_KNUTH_AGUI_URL ?? "http://127.0.0.1:8000";

export type AgentConnection = {
  baseUrl: string;
  headers?: Record<string, string>;
  status?: string;
  mode?: string;
  workspace?: string;
  settings?: {
    authMode: "api_key" | "chatgpt";
    modelBaseUrl: string;
    model: string;
    timeout: number;
    workspace: string;
    dbPath: string;
    hasApiKey: boolean;
    hasChatgptAuth?: boolean;
    needsLogin?: boolean;
    apiKeySource: "stored" | "environment" | null;
    secretStorage?: "local-file" | null;
    missing: string[];
    ready: boolean;
  };
  chatgptLogin?: {
    url: string;
    code: string;
  };
  error?: string;
};

export type AgentEndpoint = string | AgentConnection;

export type ThreadSummary = {
  threadId: string;
  runId: string;
  status: string;
  query: string;
  createdAt: string;
  updatedAt: string;
  steps: number;
  lastSeq: number;
  parentRunId?: string | null;
  parentToolCallId?: string | null;
  childKey?: string | null;
  children?: ThreadSummary[];
};

export type PendingApproval = {
  approvalId: string;
  runId: string;
  toolCallId: string;
  status: string;
  title: string;
  reason: string;
  risk: string;
  preview?: Record<string, unknown>;
  createdAt?: string;
};

export type ClientToolRequest = {
  runId: string;
  threadId: string;
  toolCallId: string;
  toolName: string;
  args: unknown;
};

export type AGUIEvent = {
  type: string;
  [key: string]: unknown;
};

export type WireMessage = {
  id?: string;
  role: "system" | "developer" | "user" | "assistant" | "tool";
  content?: unknown;
  toolCallId?: string;
  toolCalls?: Array<{
    id: string;
    function?: {
      name: string;
      arguments: string;
    };
  }>;
};

export type ThreadHistory = {
  messages: WireMessage[];
  lastSeq: number;
};

// AG-UI multimodal content parts. Matches the ag-ui-protocol InputContent
// union: a user message's ``content`` is either a plain string or a list of
// these parts. Images use a ``data`` source (inline base64) for input and a
// ``url`` source for history replay (lazy-loaded by the browser).
export type TextInputPart = { type: "text"; text: string };
export type ImageInputPart = {
  type: "image";
  source:
    | { type: "data"; value: string; mimeType: string }
    | { type: "url"; value: string; mimeType?: string };
};
export type InputPart = TextInputPart | ImageInputPart;

export type ClientToolSpec = {
  name: string;
  description: string;
  parameters: Record<string, unknown>;
};

export type ToolResultInput = {
  runId: string;
  toolCallId: string;
  outcome?: "succeeded" | "failed";
  result?: unknown;
  error?: unknown;
};

export type ForegroundDelegateResult =
  | {
      status: "resolved";
      childRunId: string;
      childStatus: string;
      outcome: "succeeded" | "failed";
    }
  | {
      status: "blocked";
      childRunId: string;
      childStatus: string;
    };

export type WorkflowResult =
  | {
      status: "resolved";
      workflowId: string;
      outcome: "succeeded" | "failed";
    }
  | {
      status: "failed";
      workflowId: string;
      error: string;
    };

function normalizeEndpoint(endpoint: AgentEndpoint): AgentConnection {
  if (typeof endpoint === "string") {
    return { baseUrl: endpoint, headers: {} };
  }
  return { ...endpoint, headers: endpoint.headers ?? {} };
}

function jsonHeaders(endpoint: AgentConnection): Record<string, string> {
  return { ...endpoint.headers, "content-type": "application/json" };
}

export async function fetchThreads(endpoint: AgentEndpoint): Promise<ThreadSummary[]> {
  const connection = normalizeEndpoint(endpoint);
  const response = await fetch(`${connection.baseUrl}/threads`, {
    cache: "no-store",
    headers: connection.headers,
  });
  if (!response.ok) {
    throw new Error(await response.text());
  }
  const data = (await response.json()) as { threads?: ThreadSummary[] };
  return data.threads ?? [];
}

export async function fetchHistory(
  endpoint: AgentEndpoint,
  threadId: string,
): Promise<ThreadHistory> {
  const connection = normalizeEndpoint(endpoint);
  const response = await fetch(`${connection.baseUrl}/threads/${threadId}/history`, {
    cache: "no-store",
    headers: connection.headers,
  });
  if (!response.ok) {
    throw new Error(await response.text());
  }
  const data = (await response.json()) as {
    messages?: WireMessage[];
    lastSeq?: number;
  };
  return {
    messages: data.messages ?? [],
    lastSeq: data.lastSeq ?? 0,
  };
}

export async function fetchPendingApprovals(
  endpoint: AgentEndpoint,
  threadId: string,
): Promise<PendingApproval[]> {
  const connection = normalizeEndpoint(endpoint);
  const response = await fetch(`${connection.baseUrl}/threads/${threadId}/approvals`, {
    cache: "no-store",
    headers: connection.headers,
  });
  if (!response.ok) {
    throw new Error(await response.text());
  }
  const data = (await response.json()) as { approvals?: PendingApproval[] };
  return data.approvals ?? [];
}

export async function fetchPendingToolRequests(
  endpoint: AgentEndpoint,
  threadId: string,
): Promise<ClientToolRequest[]> {
  const connection = normalizeEndpoint(endpoint);
  const response = await fetch(`${connection.baseUrl}/threads/${threadId}/tool-requests`, {
    cache: "no-store",
    headers: connection.headers,
  });
  if (!response.ok) {
    throw new Error(await response.text());
  }
  const data = (await response.json()) as {
    requests?: Omit<ClientToolRequest, "threadId">[];
  };
  return (data.requests ?? []).map((request) => ({ ...request, threadId }));
}

export async function pauseRun(endpoint: AgentEndpoint, runId: string): Promise<void> {
  const connection = normalizeEndpoint(endpoint);
  const response = await fetch(`${connection.baseUrl}/pause`, {
    method: "POST",
    headers: jsonHeaders(connection),
    body: JSON.stringify({ runId }),
  });
  if (!response.ok) {
    throw new Error(await response.text());
  }
}

// UI stop: interrupt active model/tool work via the live manager. Unlike
// pauseRun (a resumable runtime pause), this discards in-flight work so the run
// resolves to INTERRUPTED rather than a replayable PAUSED — matching ADR-007's
// "UI stop -> /stop -> live interrupt" semantics.
export async function stopRun(endpoint: AgentEndpoint, runId: string): Promise<void> {
  const connection = normalizeEndpoint(endpoint);
  const response = await fetch(`${connection.baseUrl}/stop`, {
    method: "POST",
    headers: jsonHeaders(connection),
    body: JSON.stringify({ runId }),
  });
  if (!response.ok) {
    throw new Error(await response.text());
  }
}

export async function resolveApproval(
  endpoint: AgentEndpoint,
  approvalId: string,
  decision: "approved" | "denied",
): Promise<void> {
  const connection = normalizeEndpoint(endpoint);
  const response = await fetch(`${connection.baseUrl}/approve`, {
    method: "POST",
    headers: jsonHeaders(connection),
    body: JSON.stringify({ approvalId, decision }),
  });
  if (!response.ok) {
    throw new Error(await response.text());
  }
}

export async function submitToolResult(
  endpoint: AgentEndpoint,
  input: ToolResultInput,
): Promise<void> {
  const connection = normalizeEndpoint(endpoint);
  const response = await fetch(`${connection.baseUrl}/tool_result`, {
    method: "POST",
    headers: jsonHeaders(connection),
    body: JSON.stringify(input),
  });
  if (!response.ok) {
    throw new Error(await response.text());
  }
}

export async function resolveForegroundDelegate(
  endpoint: AgentEndpoint,
  input: Pick<ClientToolRequest, "runId" | "toolCallId">,
): Promise<ForegroundDelegateResult> {
  const connection = normalizeEndpoint(endpoint);
  const response = await fetch(`${connection.baseUrl}/delegate`, {
    method: "POST",
    headers: jsonHeaders(connection),
    body: JSON.stringify({
      runId: input.runId,
      toolCallId: input.toolCallId,
    }),
  });
  if (!response.ok) {
    throw new Error(await response.text());
  }
  return (await response.json()) as ForegroundDelegateResult;
}

export async function resolveWorkflow(
  endpoint: AgentEndpoint,
  input: Pick<ClientToolRequest, "runId" | "toolCallId">,
): Promise<WorkflowResult> {
  const connection = normalizeEndpoint(endpoint);
  const response = await fetch(`${connection.baseUrl}/workflow`, {
    method: "POST",
    headers: jsonHeaders(connection),
    body: JSON.stringify({
      runId: input.runId,
      toolCallId: input.toolCallId,
    }),
  });
  if (!response.ok) {
    throw new Error(await response.text());
  }
  return (await response.json()) as WorkflowResult;
}

export async function streamAgent(
  endpoint: AgentEndpoint,
  input: {
    threadId?: string;
    messages: WireMessage[];
    tools?: ClientToolSpec[];
    mode?: "invoke" | "attach";
    afterSeq?: number;
  },
  onEvent: (event: AGUIEvent) => void,
  signal?: AbortSignal,
): Promise<{ reconnectAfterSeq?: number }> {
  const connection = normalizeEndpoint(endpoint);
  const threadId = input.threadId ?? "";
  const agent = new HttpAgent({
    url: `${connection.baseUrl}/agent`,
    headers: connection.headers,
  });
  const runInput = {
    threadId,
    runId: threadId,
    messages: input.messages,
    tools: input.tools ?? [],
    context: [],
    state: {},
    forwardedProps: {
      knuthMode: input.mode ?? "invoke",
      ...(input.afterSeq == null ? {} : { afterSeq: input.afterSeq }),
    },
  } as RunAgentInput;

  let reconnectAfterSeq: number | undefined;
  await new Promise<void>((resolve, reject) => {
    const subscription = agent.run(runInput).subscribe({
      next: (event: BaseEvent) => {
        const agEvent = event as AGUIEvent;
        if (
          agEvent.type === "CUSTOM" &&
          agEvent.name === "knuth.subscription_overflow"
        ) {
          const value = agEvent.value as { afterSeq?: unknown } | undefined;
          if (typeof value?.afterSeq === "number") {
            reconnectAfterSeq = value.afterSeq;
          }
        }
        onEvent(agEvent);
      },
      error: reject,
      complete: resolve,
    });
    signal?.addEventListener(
      "abort",
      () => {
        agent.abortRun();
        subscription.unsubscribe();
        reject(new DOMException("Aborted", "AbortError"));
      },
      { once: true },
    );
  });
  return { reconnectAfterSeq };
}
