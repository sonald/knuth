"use client";

import {
  AlertTriangle,
  ArrowUp,
  Brain,
  Bug,
  Check,
  ChevronRight,
  CircleStop,
  FilePen,
  FilePlus,
  FileText,
  FolderOpen,
  FolderSearch,
  KeyRound,
  Loader2,
  Paperclip,
  Play,
  Plus,
  RefreshCw,
  Save,
  Search,
  Settings2,
  ShieldAlert,
  Sparkles,
  Square,
  Terminal,
  User,
  X,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  FormEvent,
  Fragment,
  ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type {
  KnuthDesktopSettings,
  KnuthDesktopSettingsInput,
} from "../types/knuth-desktop";
import {
  PresentUI,
  PresentUIRequest,
  PresentUIResult,
  parsePresentUIRequest,
} from "./PresentUI";
import {
  AGUIEvent,
  AgentConnection,
  ClientToolRequest,
  ClientToolSpec,
  DEFAULT_AGENT_URL,
  PendingApproval,
  ThreadSummary,
  ToolResultInput,
  WireMessage,
  fetchHistory,
  fetchPendingApprovals,
  fetchPendingToolRequests,
  fetchThreads,
  resolveApproval,
  resolveForegroundDelegate,
  resolveWorkflow,
  stopRun,
  streamAgent,
  submitToolResult,
} from "../lib/agui";

type TimelineKind =
  | "run"
  | "user"
  | "assistant"
  | "thinking"
  | "tool"
  | "ui"
  | "approval"
  | "error"
  | "context";

type TimelineStatus =
  | "queued"
  | "running"
  | "done"
  | "waiting"
  | "failed"
  | "approved"
  | "denied"
  | "info";

// An image staged in the composer, not yet sent. ``url`` is an object URL for
// instant local preview; ``base64`` is what goes on the wire to the backend.
type PendingImage = {
  id: string;
  url: string;
  base64: string;
  mimeType: string;
  name: string;
};

const ACCEPTED_IMAGE_TYPES = ["image/png", "image/jpeg", "image/gif", "image/webp"];
const MAX_IMAGE_BYTES_CLIENT = 10 * 1024 * 1024;

type TimelineItem = {
  id: string;
  kind: TimelineKind;
  title: string;
  label: string;
  body?: string;
  images?: { url: string; alt?: string }[];
  timestamp?: string;
  status: TimelineStatus;
  toolCallId?: string;
  approvalId?: string;
  args?: string;
  result?: string;
  raw?: unknown;
};

type ApprovalView = {
  approvalId: string;
  toolCallId: string;
  title: string;
  reason: string;
  risk: string;
  preview: string;
};

type ThreadGroup = {
  label: string;
  threads: ThreadSummary[];
};

type SettingsDraft = {
  authMode: "api_key" | "chatgpt";
  permissionMode: "manual" | "auto";
  modelBaseUrl: string;
  model: string;
  timeout: string;
  workspace: string;
  dbPath: string;
  apiKey: string;
  clearApiKey: boolean;
};

const EXAMPLE_PROMPTS = [
  "What files are in this project?",
  "Summarize the runtime architecture.",
  "Find every TODO in the codebase.",
];

const EMPTY_SETTINGS_DRAFT: SettingsDraft = {
  authMode: "api_key",
  permissionMode: "manual",
  modelBaseUrl: "",
  model: "",
  timeout: "60",
  workspace: "",
  dbPath: "",
  apiKey: "",
  clearApiKey: false,
};

const CLIENT_TOOLS: ClientToolSpec[] = [
  {
    name: "browser_context",
    description:
      "Return the current browser page context, locale, timezone, viewport, and client clock.",
    parameters: {
      type: "object",
      properties: {},
      additionalProperties: false,
    },
  },
];

function clientToolKey(request: Pick<ClientToolRequest, "runId" | "toolCallId">) {
  return `${request.runId}:${request.toolCallId}`;
}

async function executeClientTool(
  name: string,
  _args: unknown,
): Promise<unknown> {
  if (name !== "browser_context") {
    throw new Error(`Unknown client tool: ${name}`);
  }
  return {
    href: window.location.href,
    title: document.title,
    locale: navigator.language,
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    now: new Date().toISOString(),
    viewport: {
      width: window.innerWidth,
      height: window.innerHeight,
    },
  };
}

function renderContent(value: unknown): string {
  if (typeof value === "string") {
    return value;
  }
  if (value == null) {
    return "";
  }
  if (Array.isArray(value)) {
    return value.map(renderContent).filter(Boolean).join("\n");
  }
  if (typeof value === "object") {
    return JSON.stringify(value, null, 2);
  }
  return String(value);
}

// Split a message's ``content`` into text + images for rendering. Image parts
// from input use a ``data`` source (inline base64 -> a data: URL); history
// replay uses a ``url`` source (a relative path the frontend resolves against
// its base url). Unknown parts fall back to their JSON so nothing is silently
// dropped during debugging.
type ExtractedParts = { text: string; images: { url: string; alt?: string }[] };

function resolveImageUrl(source: unknown, baseUrl: string): string | null {
  if (typeof source !== "object" || source === null) return null;
  const src = source as { type?: string; value?: unknown; mimeType?: string };
  if (src.type === "data" && typeof src.value === "string") {
    const mime = src.mimeType ?? "image/png";
    return `data:${mime};base64,${src.value}`;
  }
  if (src.type === "url" && typeof src.value === "string") {
    // History serves a relative path like "threads/<id>/artifacts/<aid>".
    return src.value.startsWith("http") || src.value.startsWith("data:")
      ? src.value
      : `${baseUrl.replace(/\/$/, "")}/${src.value}`;
  }
  return null;
}

function extractParts(value: unknown, baseUrl: string): ExtractedParts {
  if (typeof value === "string") {
    return { text: value, images: [] };
  }
  if (value == null) {
    return { text: "", images: [] };
  }
  if (!Array.isArray(value)) {
    return { text: renderContent(value), images: [] };
  }
  const textPieces: string[] = [];
  const images: { url: string; alt?: string }[] = [];
  for (const part of value) {
    if (typeof part === "string") {
      textPieces.push(part);
      continue;
    }
    if (typeof part !== "object" || part === null) continue;
    const p = part as { type?: string; text?: unknown; source?: unknown };
    if (p.type === "text" && typeof p.text === "string") {
      textPieces.push(p.text);
    } else if (p.type === "image") {
      const url = resolveImageUrl(p.source, baseUrl);
      if (url) images.push({ url, alt: "attached image" });
    } else {
      textPieces.push(renderContent(part));
    }
  }
  return { text: textPieces.join("\n").trim(), images };
}

function formatJsonish(value: unknown): string {
  const rendered = renderContent(value);
  const trimmed = rendered.trim();
  if (!trimmed || (!trimmed.startsWith("{") && !trimmed.startsWith("["))) {
    return rendered;
  }
  try {
    return JSON.stringify(JSON.parse(trimmed), null, 2);
  } catch {
    return rendered;
  }
}

function compactId(value: string | undefined): string {
  if (!value) {
    return "";
  }
  if (value.length <= 18) {
    return value;
  }
  return `${value.slice(0, 10)}…${value.slice(-5)}`;
}

function shortStatus(status: string): string {
  return status.replaceAll("_", " ");
}

function statusTone(status: string): TimelineStatus | "info" {
  if (["succeeded", "done", "approved"].includes(status)) {
    return "done";
  }
  if (["running", "queued"].includes(status)) {
    return "running";
  }
  if (["waiting", "waiting_approval", "waiting_tool_result", "paused"].includes(status)) {
    return "waiting";
  }
  if (["failed", "denied"].includes(status)) {
    return "failed";
  }
  return "info";
}

function nowTime(): string {
  return new Intl.DateTimeFormat(undefined, {
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date());
}

function formatThreadTime(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return "";
  }
  return new Intl.DateTimeFormat(undefined, {
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}

function formatThreadDate(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return "Earlier";
  }
  const today = new Date();
  const startOfToday = new Date(today.getFullYear(), today.getMonth(), today.getDate());
  const startOfDate = new Date(date.getFullYear(), date.getMonth(), date.getDate());
  const days = Math.round(
    (startOfToday.getTime() - startOfDate.getTime()) / 86_400_000,
  );
  if (days === 0) {
    return "Today";
  }
  if (days === 1) {
    return "Yesterday";
  }
  return new Intl.DateTimeFormat(undefined, {
    month: "short",
    day: "numeric",
    year: date.getFullYear() === today.getFullYear() ? undefined : "numeric",
  }).format(date);
}

// -- markdown rendering (react-markdown + GFM, XSS-safe by default) ------

function MarkdownView({ text }: { text: string }) {
  return (
    <div className="prose">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          a: ({ node: _node, ...props }) => (
            <a {...props} target="_blank" rel="noreferrer noopener" />
          ),
        }}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}

function historyToTimeline(
  messages: WireMessage[],
  baseUrl: string = "",
): TimelineItem[] {
  const items: TimelineItem[] = [];
  const toolIndexById = new Map<string, number>();

  messages.forEach((message, index) => {
    const id = message.id ?? `history_${index}`;
    const parts = extractParts(message.content, baseUrl);
    const content = parts.text;

    if (message.role === "user") {
      items.push({
        id,
        kind: "user",
        title: "You",
        label: "Input",
        body: content,
        images: parts.images.length ? parts.images : undefined,
        status: "done",
      });
      return;
    }

    if (message.role === "assistant") {
      if (content) {
        items.push({
          id,
          kind: "assistant",
          title: "Knuth",
          label: "Output",
          body: content,
          status: "done",
        });
      }
      for (const call of message.toolCalls ?? []) {
        const toolId = `tool_${call.id}`;
        toolIndexById.set(call.id, items.length);
        items.push({
          id: toolId,
          kind: "tool",
          title: call.function?.name ?? "tool",
          label: "Done",
          status: "done",
          toolCallId: call.id,
          args: formatJsonish(call.function?.arguments ?? ""),
        });
      }
      return;
    }

    if (message.role === "tool") {
      // Attach the result to the planned call so one card shows name+args+result.
      const existing = message.toolCallId
        ? toolIndexById.get(message.toolCallId)
        : undefined;
      if (existing !== undefined) {
        items[existing] = { ...items[existing], result: content, status: "done" };
        return;
      }
      items.push({
        id: `tool_${message.toolCallId ?? id}_result`,
        kind: "tool",
        title: "tool result",
        label: "Result",
        result: content,
        status: "done",
        toolCallId: message.toolCallId,
      });
      return;
    }

    if (content) {
      items.push({
        id,
        kind: "context",
        title: `${message.role} note`,
        label: "Context",
        body: content,
        status: "info",
      });
    }
  });

  return items;
}

function approvalToView(approval: PendingApproval): ApprovalView {
  return {
    approvalId: approval.approvalId,
    toolCallId: approval.toolCallId,
    title: approval.title || "approval requested",
    reason: approval.reason || "",
    risk: approval.risk || "",
    preview: formatJsonish(approval.preview ?? ""),
  };
}

function appendApprovalItems(
  items: TimelineItem[],
  approvals: ApprovalView[],
): TimelineItem[] {
  return approvals.reduce(
    (current, approval) =>
      upsertItem(current, {
        id: `approval_${approval.approvalId}`,
        kind: "approval",
        title: approval.title,
        label: "Approval",
        body: approval.reason || approval.title,
        args: approval.preview,
        status: "waiting",
        toolCallId: approval.toolCallId,
        approvalId: approval.approvalId,
      }),
    items,
  );
}

function appendClientToolItems(
  items: TimelineItem[],
  requests: ClientToolRequest[],
): TimelineItem[] {
  return requests.reduce(
    (current, request) => {
      const presentUI = parsePresentUIRequest(request);
      return upsertItem(
        current,
        presentUI
          ? {
              id: `tool_${request.toolCallId}`,
              kind: "ui",
              title: presentUI.args.title ?? "Interactive UI",
              label: "Input required",
              status: "waiting",
              toolCallId: request.toolCallId,
              raw: presentUI,
            }
          : {
              id: `tool_${request.toolCallId}`,
              kind: "tool",
              title: request.toolName,
              label: "Client",
              body: request.toolName,
              args: formatJsonish(request.args),
              status: "waiting",
              toolCallId: request.toolCallId,
            },
      );
    },
    items,
  );
}

function groupThreads(threads: ThreadSummary[]): ThreadGroup[] {
  const groups = new Map<string, ThreadSummary[]>();
  for (const thread of threads) {
    const label = formatThreadDate(thread.updatedAt || thread.createdAt);
    groups.set(label, [...(groups.get(label) ?? []), thread]);
  }
  return Array.from(groups, ([label, groupedThreads]) => ({
    label,
    threads: groupedThreads,
  }));
}

function flattenThreads(threads: ThreadSummary[]): ThreadSummary[] {
  return threads.flatMap((thread) => [
    thread,
    ...flattenThreads(thread.children ?? []),
  ]);
}

function upsertItem(items: TimelineItem[], next: TimelineItem): TimelineItem[] {
  const index = items.findIndex((item) => item.id === next.id);
  if (index === -1) {
    return [...items, next];
  }
  const copy = [...items];
  copy[index] = { ...copy[index], ...next };
  return copy;
}

function appendItemText(
  items: TimelineItem[],
  id: string,
  delta: string,
  fallback: TimelineItem,
): TimelineItem[] {
  const index = items.findIndex((item) => item.id === id);
  if (index === -1) {
    return [...items, { ...fallback, body: delta }];
  }
  const copy = [...items];
  copy[index] = { ...copy[index], body: `${copy[index].body ?? ""}${delta}` };
  return copy;
}

function appendItemArgs(
  items: TimelineItem[],
  id: string,
  delta: string,
  fallback: TimelineItem,
): TimelineItem[] {
  const index = items.findIndex((item) => item.id === id);
  if (index === -1) {
    return [...items, { ...fallback, args: delta }];
  }
  const copy = [...items];
  copy[index] = { ...copy[index], args: `${copy[index].args ?? ""}${delta}` };
  return copy;
}

function threadTitle(thread: ThreadSummary | undefined): string {
  if (!thread) {
    return "New conversation";
  }
  return thread.query?.trim() || compactId(thread.threadId);
}

function settingsDraftFrom(settings: KnuthDesktopSettings): SettingsDraft {
  return {
    authMode: settings.authMode,
    permissionMode: settings.permissionMode,
    modelBaseUrl: settings.modelBaseUrl,
    model: settings.model,
    timeout: String(settings.timeout || 60),
    workspace: settings.workspace,
    dbPath: settings.dbPath,
    apiKey: "",
    clearApiKey: false,
  };
}

function desktopConnectionFrom(backend: AgentConnection): AgentConnection {
  return {
    baseUrl: backend.baseUrl,
    headers: backend.headers ?? {},
    status: backend.status,
    mode: backend.mode,
    workspace: backend.workspace,
    settings: backend.settings,
    chatgptLogin: backend.chatgptLogin,
    error: backend.error,
  };
}

export function KnuthIMApp() {
  const [baseUrl, setBaseUrl] = useState(DEFAULT_AGENT_URL);
  const [desktopConnection, setDesktopConnection] =
    useState<AgentConnection | null>(null);
  const [threads, setThreads] = useState<ThreadSummary[]>([]);
  const [activeThreadId, setActiveThreadId] = useState<string>();
  const [timelineItems, setTimelineItems] = useState<TimelineItem[]>([]);
  const [approvals, setApprovals] = useState<ApprovalView[]>([]);
  const [clientToolQueue, setClientToolQueue] = useState<ClientToolRequest[]>([]);
  const [draft, setDraft] = useState("");
  const [pendingImages, setPendingImages] = useState<PendingImage[]>([]);
  const [running, setRunning] = useState(false);
  const [hostToolRunId, setHostToolRunId] = useState<string>();
  const [error, setError] = useState<string>();
  const [connected, setConnected] = useState(false);
  const [desktopDetected, setDesktopDetected] = useState(false);
  const [desktopLoading, setDesktopLoading] = useState(false);
  const [showSettings, setShowSettings] = useState(false);
  const [desktopSettings, setDesktopSettings] =
    useState<KnuthDesktopSettings | null>(null);
  const [settingsDraft, setSettingsDraft] =
    useState<SettingsDraft>(EMPTY_SETTINGS_DRAFT);
  const [settingsSaving, setSettingsSaving] = useState(false);
  const [settingsError, setSettingsError] = useState<string>();
  const [settingsMessage, setSettingsMessage] = useState<string>();

  const abortRef = useRef<AbortController | null>(null);
  const streamGenerationRef = useRef(0);
  const threadSelectionRef = useRef(0);
  const activeThreadIdRef = useRef<string | undefined>(undefined);
  const thinkingIdRef = useRef<string | null>(null);
  const submittedClientToolsRef = useRef<Set<string>>(new Set());
  const processingClientToolsRef = useRef(false);
  const nativeApprovalPromptedRef = useRef<Set<string>>(new Set());
  const transcriptRef = useRef<HTMLDivElement | null>(null);
  const atBottomRef = useRef(true);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [nativeApprovalInFlight, setNativeApprovalInFlight] = useState(false);

  const allThreads = useMemo(() => flattenThreads(threads), [threads]);
  const activeThread = useMemo(
    () => allThreads.find((thread) => thread.threadId === activeThreadId),
    [activeThreadId, allThreads],
  );

  const groupedThreads = useMemo(() => groupThreads(threads), [threads]);
  const backendNeedsSettings = desktopConnection?.status === "needs_settings";
  const desktopBackendFailed = desktopConnection?.status === "failed";
  const desktopBackendStarting =
    desktopDetected &&
    (desktopLoading ||
      desktopConnection === null ||
      desktopConnection.status === "starting");
  const backendUnavailable =
    Boolean(backendNeedsSettings) || desktopBackendFailed || desktopBackendStarting;
  const desktopMode = Boolean(desktopConnection || desktopSettings);
  const agentConnection = useMemo<AgentConnection>(() => {
    if (desktopConnection && desktopConnection.baseUrl === baseUrl) {
      return desktopConnection;
    }
    return { baseUrl, headers: {} };
  }, [baseUrl, desktopConnection]);

  useEffect(() => {
    activeThreadIdRef.current = activeThreadId;
    nativeApprovalPromptedRef.current.clear();
  }, [activeThreadId]);

  const canResume =
    activeThread?.status === "waiting_approval" ||
    activeThread?.status === "waiting_tool_result" ||
    activeThread?.status === "paused";
  const busy =
    running ||
    (hostToolRunId !== undefined && hostToolRunId === activeThreadId);

  // In the desktop app this opens a dedicated event-viewer window (main
  // process). In the browser it falls back to the /debug route.
  const openEventViewer = useCallback(() => {
    if (window.knuthDesktop?.openEventViewer) {
      void window.knuthDesktop.openEventViewer();
      return;
    }
    window.open("/debug", "_blank", "noopener");
  }, []);

  const connectionLabel = useMemo(() => {
    if (backendNeedsSettings) {
      return "Settings needed";
    }
    if (desktopBackendFailed) {
      return "Backend failed";
    }
    if (desktopBackendStarting) {
      return "Starting";
    }
    return connected ? "Connected" : "Disconnected";
  }, [backendNeedsSettings, connected, desktopBackendFailed, desktopBackendStarting]);

  const statusLabel = useMemo(() => {
    if (busy) {
      return "Working…";
    }
    if (desktopBackendStarting) {
      return "Starting backend…";
    }
    if (activeThread) {
      return `${shortStatus(activeThread.status)} · ${activeThread.steps} steps`;
    }
    return "Ready";
  }, [activeThread, busy, desktopBackendStarting]);

  const refresh = useCallback(async () => {
    if (desktopBackendStarting) {
      setConnected(false);
      return;
    }
    if (backendNeedsSettings) {
      setConnected(false);
      setError("Model settings required");
      return;
    }
    if (desktopBackendFailed) {
      setConnected(false);
      setError(desktopConnection?.error ?? "Backend failed");
      return;
    }
    try {
      const nextThreads = await fetchThreads(agentConnection);
      setThreads(nextThreads);
      setConnected(true);
      setError(undefined);
    } catch {
      setConnected(false);
      setError("AG-UI backend unavailable");
    }
  }, [
    agentConnection,
    backendNeedsSettings,
    desktopConnection,
    desktopBackendFailed,
    desktopConnection?.error,
    desktopBackendStarting,
  ]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    let cancelled = false;
    async function loadDesktopBackend() {
      if (!window.knuthDesktop?.backend) {
        return;
      }
      setDesktopDetected(true);
      setDesktopLoading(true);
      setConnected(false);
      try {
        const settings = await window.knuthDesktop.getSettings?.();
        if (cancelled) {
          return;
        }
        if (settings) {
          setDesktopSettings(settings);
          setSettingsDraft(settingsDraftFrom(settings));
          if (!settings.ready) {
            setShowSettings(true);
          }
        }
        const backend = await window.knuthDesktop.backend();
        if (cancelled) {
          return;
        }
        const next = desktopConnectionFrom(backend);
        setDesktopConnection(next);
        setBaseUrl(next.baseUrl);
        if (backend.status === "needs_settings") {
          setConnected(false);
          setError("Model settings required");
          setShowSettings(true);
        } else if (backend.status === "failed" && backend.error) {
          setConnected(false);
          setError(backend.error);
        }
      } catch (err) {
        if (!cancelled) {
          setError(String(err));
          setConnected(false);
        }
      } finally {
        if (!cancelled) {
          setDesktopLoading(false);
        }
      }
    }
    void loadDesktopBackend();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    const node = transcriptRef.current;
    if (node && atBottomRef.current) {
      node.scrollTop = node.scrollHeight;
    }
  }, [timelineItems]);

  const onTranscriptScroll = useCallback(() => {
    const node = transcriptRef.current;
    if (!node) {
      return;
    }
    atBottomRef.current =
      node.scrollHeight - node.scrollTop - node.clientHeight < 80;
  }, []);

  const chooseWorkspace = useCallback(async () => {
    try {
      const selected = await window.knuthDesktop?.chooseWorkspace?.();
      if (selected) {
        setSettingsDraft((current) => ({ ...current, workspace: selected }));
        setSettingsMessage(undefined);
      }
    } catch (err) {
      setSettingsError(String(err));
    }
  }, []);

  const saveDesktopSettings = useCallback(
    async (event: FormEvent<HTMLFormElement>) => {
      event.preventDefault();
      if (!window.knuthDesktop?.saveSettings) {
        return;
      }
      setSettingsSaving(true);
      setSettingsError(undefined);
      setSettingsMessage(undefined);
      const payload: KnuthDesktopSettingsInput = {
        authMode: settingsDraft.authMode,
        permissionMode: settingsDraft.permissionMode,
        modelBaseUrl: settingsDraft.modelBaseUrl,
        model: settingsDraft.model,
        timeout: settingsDraft.timeout,
        workspace: settingsDraft.workspace,
        dbPath: settingsDraft.dbPath,
      };
      if (settingsDraft.apiKey.trim()) {
        payload.apiKey = settingsDraft.apiKey;
      }
      if (settingsDraft.clearApiKey) {
        payload.clearApiKey = true;
      }

      try {
        const result = await window.knuthDesktop.saveSettings(payload);
        setDesktopSettings(result.settings);
        setSettingsDraft(settingsDraftFrom(result.settings));
        setSettingsMessage("Saved");
        const next = desktopConnectionFrom(result.backend);
        setDesktopConnection(next);
        setBaseUrl(next.baseUrl);
        if (next.status === "ready" || next.status === "external") {
          const nextThreads = await fetchThreads(next);
          setThreads(nextThreads);
          setConnected(true);
          setError(undefined);
        } else if (next.status === "needs_settings") {
          setConnected(false);
          setError("Model settings required");
          setShowSettings(true);
        } else if (next.status === "failed") {
          setConnected(false);
          setError(next.error ?? "Backend failed");
        }
      } catch (err) {
        setSettingsError(err instanceof Error ? err.message : String(err));
      } finally {
        setSettingsSaving(false);
      }
    },
    [settingsDraft],
  );

  const clearChatgptAuth = useCallback(async () => {
    if (!window.knuthDesktop?.clearChatgptAuth) {
      return;
    }
    setSettingsSaving(true);
    setSettingsError(undefined);
    setSettingsMessage(undefined);
    try {
      const result = await window.knuthDesktop.clearChatgptAuth();
      setDesktopSettings(result.settings);
      setSettingsDraft(settingsDraftFrom(result.settings));
      const next = desktopConnectionFrom(result.backend);
      setDesktopConnection(next);
      setBaseUrl(next.baseUrl);
      setSettingsMessage("ChatGPT login cleared");
    } catch (err) {
      setSettingsError(String(err));
    } finally {
      setSettingsSaving(false);
    }
  }, []);

  const verifyChatgptLogin = useCallback(() => {
    setSettingsError(undefined);
    setSettingsMessage("Waiting for ChatGPT login…");
    if (window.knuthDesktop?.restartBackend) {
      void window.knuthDesktop
        .restartBackend()
        .then((backend) => {
          const next = desktopConnectionFrom(backend);
          setDesktopConnection(next);
          setBaseUrl(next.baseUrl);
          if (backend.chatgptLogin) {
            setSettingsMessage(undefined);
          }
          void fetch(`${next.baseUrl}/agent`, {
            method: "POST",
            headers: {
              "content-type": "application/json",
              ...(next.headers ?? {}),
            },
            body: JSON.stringify({
              messages: [{ role: "user", content: "Reply with ok." }],
            }),
          }).catch(() => {
            setSettingsError("ChatGPT login check failed");
          });
        })
        .catch((err) => {
          setSettingsError(err instanceof Error ? err.message : String(err));
        });
      return;
    }
    void fetch(`${agentConnection.baseUrl}/agent`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        ...(agentConnection.headers ?? {}),
      },
      body: JSON.stringify({
        messages: [{ role: "user", content: "Reply with ok." }],
      }),
    }).catch(() => {
      setSettingsError("ChatGPT login check failed");
    });
  }, [agentConnection]);

  useEffect(() => {
    if (
      !showSettings ||
      desktopSettings?.authMode !== "chatgpt" ||
      !window.knuthDesktop?.backend
    ) {
      return;
    }
    const interval = window.setInterval(() => {
      void window.knuthDesktop?.backend?.().then((backend) => {
        const next = desktopConnectionFrom(backend);
        setDesktopConnection(next);
        setBaseUrl(next.baseUrl);
        if (backend.chatgptLogin) {
          setSettingsMessage(undefined);
        }
      });
    }, 1000);
    return () => window.clearInterval(interval);
  }, [desktopSettings?.authMode, showSettings]);

  const restartDesktopBackend = useCallback(async () => {
    if (!window.knuthDesktop?.restartBackend) {
      return;
    }
    setSettingsError(undefined);
    setSettingsMessage(undefined);
    try {
      const backend = await window.knuthDesktop.restartBackend();
      const next = desktopConnectionFrom(backend);
      setDesktopConnection(next);
      setBaseUrl(next.baseUrl);
      setSettingsMessage("Restarted");
      if (next.status === "ready" || next.status === "external") {
        const nextThreads = await fetchThreads(next);
        setThreads(nextThreads);
        setConnected(true);
        setError(undefined);
      } else if (next.status === "needs_settings") {
        setConnected(false);
        setError("Model settings required");
        setShowSettings(true);
      } else if (next.status === "failed") {
        setConnected(false);
        setError(next.error ?? "Backend failed");
      }
    } catch (err) {
      setSettingsError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const applyEvent = useCallback(
    (event: AGUIEvent) => {
      switch (event.type) {
        case "RUN_STARTED": {
          const threadId = String(event.threadId ?? "");
          const runId = String(event.runId ?? threadId);
          if (threadId) {
            setActiveThreadId(threadId);
          }
          setRunning(true);
          setError(undefined);
          void refresh();
          setTimelineItems((current) =>
            upsertItem(current, {
              id: `run_${runId}`,
              kind: "run",
              title: "Run started",
              label: "Run",
              timestamp: nowTime(),
              status: "running",
            }),
          );
          break;
        }
        case "MESSAGES_SNAPSHOT": {
          const messages = Array.isArray(event.messages)
            ? (event.messages as WireMessage[])
            : [];
          setTimelineItems(historyToTimeline(messages, agentConnection.baseUrl));
          break;
        }
        case "THINKING_START":
        case "THINKING_TEXT_MESSAGE_START": {
          if (!thinkingIdRef.current) {
            thinkingIdRef.current = `thinking_${Date.now()}`;
          }
          const itemId = thinkingIdRef.current;
          setTimelineItems((current) =>
            upsertItem(current, {
              id: itemId,
              kind: "thinking",
              title: "Reasoning",
              label: "Thinking",
              timestamp: nowTime(),
              status: "running",
            }),
          );
          break;
        }
        case "THINKING_TEXT_MESSAGE_CONTENT": {
          if (!thinkingIdRef.current) {
            thinkingIdRef.current = `thinking_${Date.now()}`;
          }
          const itemId = thinkingIdRef.current;
          const delta = String(event.delta ?? "");
          setTimelineItems((current) =>
            appendItemText(current, itemId, delta, {
              id: itemId,
              kind: "thinking",
              title: "Reasoning",
              label: "Thinking",
              timestamp: nowTime(),
              status: "running",
            }),
          );
          break;
        }
        case "THINKING_TEXT_MESSAGE_END":
        case "THINKING_END": {
          const itemId = thinkingIdRef.current;
          if (itemId) {
            setTimelineItems((current) =>
              current.map((item) =>
                item.id === itemId ? { ...item, status: "done" as const } : item,
              ),
            );
          }
          if (event.type === "THINKING_END") {
            thinkingIdRef.current = null;
          }
          break;
        }
        case "TEXT_MESSAGE_START": {
          const id = String(event.messageId);
          setTimelineItems((current) =>
            upsertItem(current, {
              id,
              kind: "assistant",
              title: "Knuth",
              label: "Output",
              timestamp: nowTime(),
              status: "running",
            }),
          );
          break;
        }
        case "TEXT_MESSAGE_CONTENT": {
          const id = String(event.messageId);
          const delta = String(event.delta ?? "");
          setTimelineItems((current) =>
            appendItemText(current, id, delta, {
              id,
              kind: "assistant",
              title: "Knuth",
              label: "Output",
              timestamp: nowTime(),
              status: "running",
            }),
          );
          break;
        }
        case "TEXT_MESSAGE_END": {
          const id = String(event.messageId);
          setTimelineItems((current) =>
            current.map((item) =>
              item.id === id ? { ...item, status: "done" as const } : item,
            ),
          );
          break;
        }
        case "TOOL_CALL_START": {
          const toolCallId = String(event.toolCallId);
          setTimelineItems((current) =>
            upsertItem(current, {
              id: `tool_${toolCallId}`,
              kind: "tool",
              title: String(event.toolCallName ?? "tool"),
              label: "Started",
              body: String(event.toolCallName ?? "tool"),
              timestamp: nowTime(),
              status: "running",
              toolCallId,
            }),
          );
          break;
        }
        case "TOOL_CALL_ARGS": {
          const toolCallId = String(event.toolCallId);
          const delta = String(event.delta ?? "");
          setTimelineItems((current) =>
            appendItemArgs(current, `tool_${toolCallId}`, delta, {
              id: `tool_${toolCallId}`,
              kind: "tool",
              title: "tool",
              label: "Started",
              timestamp: nowTime(),
              status: "running",
              toolCallId,
            }),
          );
          break;
        }
        case "TOOL_CALL_RESULT": {
          const toolCallId = String(event.toolCallId);
          const result = renderContent(event.content);
          setTimelineItems((current) =>
            current.map((item) =>
              item.id === `tool_${toolCallId}`
                ? {
                    ...item,
                    label: "Done",
                    status: "done" as const,
                    result,
                  }
                : item,
            ),
          );
          break;
        }
        case "CUSTOM": {
          if (event.name === "knuth.tool_result_required") {
            const value = event.value as Partial<ClientToolRequest> | undefined;
            if (!value?.runId || !value?.toolCallId || !value?.toolName) {
              break;
            }
            const request: ClientToolRequest = {
              runId: value.runId,
              threadId: value.threadId || value.runId,
              toolCallId: value.toolCallId,
              toolName: value.toolName,
              args: value.args ?? {},
            };
            const presentUI = parsePresentUIRequest(request);
            setTimelineItems((current) =>
              appendClientToolItems(current, [request]),
            );
            if (presentUI) {
              break;
            }
            setClientToolQueue((current) => {
              const key = clientToolKey(request);
              if (
                submittedClientToolsRef.current.has(key) ||
                current.some((item) => clientToolKey(item) === key)
              ) {
                return current;
              }
              return [...current, request];
            });
            break;
          }

          if (event.name !== "knuth.approval_requested") {
            break;
          }
          const value = event.value as Partial<ApprovalView> | undefined;
          if (!value?.approvalId) {
            break;
          }
          const approval: ApprovalView = {
            approvalId: value.approvalId,
            toolCallId: value.toolCallId ?? "",
            title: value.title ?? "approval requested",
            reason: value.reason ?? "",
            risk: value.risk ?? "",
            preview: formatJsonish(value.preview ?? ""),
          };
          setApprovals((current) => [
            ...current.filter((item) => item.approvalId !== approval.approvalId),
            approval,
          ]);
          setTimelineItems((current) =>
            upsertItem(current, {
              id: `approval_${approval.approvalId}`,
              kind: "approval",
              title: approval.title,
              label: "Approval",
              body: approval.reason || approval.title,
              args: approval.preview,
              timestamp: nowTime(),
              status: "waiting",
              toolCallId: approval.toolCallId,
              approvalId: approval.approvalId,
            }),
          );
          break;
        }
        case "RUN_ERROR": {
          const message = String(event.message ?? "run failed");
          setRunning(false);
          setError(message);
          setTimelineItems((current) => [
            ...current,
            {
              id: `error_${Date.now()}`,
              kind: "error",
              title: "Run error",
              label: "Error",
              body: message,
              timestamp: nowTime(),
              status: "failed",
              raw: event,
            },
          ]);
          break;
        }
        case "RUN_FINISHED": {
          const threadId = String(event.threadId ?? activeThreadId ?? "");
          const runId = String(event.runId ?? threadId);
          setRunning(false);
          setTimelineItems((current) =>
            current.map((item) =>
              item.id === `run_${runId}`
                ? { ...item, title: "Completed", status: "done" as const }
                : item,
            ),
          );
          void refresh();
          break;
        }
      }
    },
    [activeThreadId, refresh],
  );

  const runStream = useCallback(
    async (payload: {
      threadId?: string;
      messages: WireMessage[];
      mode?: "invoke" | "attach";
      afterSeq?: number;
    }) => {
      abortRef.current?.abort();
      const controller = new AbortController();
      const generation = ++streamGenerationRef.current;
      abortRef.current = controller;
      setRunning(true);
      setError(undefined);
      try {
        let nextMode = payload.mode ?? "invoke";
        let nextAfterSeq = payload.afterSeq;
        for (;;) {
          const result = await streamAgent(
            agentConnection,
            {
              ...payload,
              mode: nextMode,
              afterSeq: nextAfterSeq,
              tools: CLIENT_TOOLS,
            },
            (event) => {
              if (streamGenerationRef.current === generation) {
                applyEvent(event);
              }
            },
            controller.signal,
          );
          if (result.reconnectAfterSeq == null || controller.signal.aborted) {
            break;
          }
          nextMode = "attach";
          nextAfterSeq = result.reconnectAfterSeq;
        }
      } catch (err) {
        if (
          streamGenerationRef.current === generation &&
          !(err instanceof DOMException && err.name === "AbortError")
        ) {
          setError(String(err));
        }
      } finally {
        if (streamGenerationRef.current === generation) {
          setRunning(false);
          abortRef.current = null;
          void refresh();
        }
      }
    },
    [agentConnection, applyEvent, refresh],
  );

  const submitPresentUI = useCallback(
    async (request: PresentUIRequest, result: PresentUIResult) => {
      const key = clientToolKey(request);
      if (submittedClientToolsRef.current.has(key)) {
        return;
      }
      submittedClientToolsRef.current.add(key);
      setTimelineItems((current) =>
        current.map((item) =>
          item.id === `tool_${request.toolCallId}`
            ? { ...item, label: "Submitting", status: "running" as const }
            : item,
        ),
      );
      try {
        await submitToolResult(agentConnection, {
          runId: request.runId,
          toolCallId: request.toolCallId,
          outcome: "succeeded",
          result,
        });
      } catch (err) {
        submittedClientToolsRef.current.delete(key);
        setTimelineItems((current) =>
          current.map((item) =>
            item.id === `tool_${request.toolCallId}`
              ? { ...item, label: "Retry", status: "waiting" as const }
              : item,
          ),
        );
        setError(err instanceof Error ? err.message : String(err));
        return;
      }
      setTimelineItems((current) =>
        current.map((item) =>
          item.id === `tool_${request.toolCallId}`
            ? {
                ...item,
                label: "Submitted",
                status: "done" as const,
                result: renderContent(result),
              }
            : item,
        ),
      );
      await runStream({
        threadId: request.threadId || request.runId,
        messages: [],
      });
    },
    [agentConnection, runStream],
  );

  useEffect(() => {
    if (running || clientToolQueue.length === 0 || processingClientToolsRef.current) {
      return;
    }
    const request = clientToolQueue[0];
    const key = clientToolKey(request);
    if (submittedClientToolsRef.current.has(key)) {
      setClientToolQueue((current) =>
        current.filter((item) => clientToolKey(item) !== key),
      );
      return;
    }
    let cancelled = false;
    processingClientToolsRef.current = true;

    async function executeAndResume() {
      const id = `tool_${request.toolCallId}`;
      const hostOwnedTool =
        request.toolName === "delegate" || request.toolName === "workflow";
      if (hostOwnedTool) {
        setHostToolRunId(request.runId);
      }
      try {
        setTimelineItems((current) =>
          upsertItem(current, {
            id,
            kind: "tool",
            title: request.toolName,
            label: "Executing",
            body: request.toolName,
            args: formatJsonish(request.args),
            timestamp: nowTime(),
            status: "running",
            toolCallId: request.toolCallId,
          }),
        );

        let submission: ToolResultInput | null;
        let renderedResult: string;
        let executionFailed = false;
        let resolvedOutcomeFailed = false;
        try {
          if (request.toolName === "delegate") {
            const result = await resolveForegroundDelegate(
              agentConnection,
              request,
            );
            if (result.status !== "resolved") {
              throw new Error(
                `Child run ${result.childRunId} is ${result.childStatus}; resolve it before retrying the delegate.`,
              );
            }
            submission = null;
            renderedResult = renderContent(result);
            resolvedOutcomeFailed = result.outcome === "failed";
          } else if (request.toolName === "workflow") {
            const result = await resolveWorkflow(agentConnection, request);
            if (result.status !== "resolved") {
              throw new Error(result.error);
            }
            submission = null;
            renderedResult = renderContent(result);
            resolvedOutcomeFailed = result.outcome === "failed";
          } else {
            const result = await executeClientTool(request.toolName, request.args);
            submission = {
              runId: request.runId,
              toolCallId: request.toolCallId,
              outcome: "succeeded",
              result,
            };
            renderedResult = renderContent(result);
          }
        } catch (err) {
          executionFailed = true;
          renderedResult = err instanceof Error ? err.message : String(err);
          submission =
            hostOwnedTool
              ? null
              : {
                  runId: request.runId,
                  toolCallId: request.toolCallId,
                  outcome: "failed",
                  error: renderedResult,
                };
        }

        // ponytail: one immediate retry; reopening the thread is the durable
        // retry path if the backend remains unavailable.
        if (submission !== null) {
          for (let attempt = 0; attempt < 2; attempt += 1) {
            try {
              await submitToolResult(agentConnection, submission);
              break;
            } catch (err) {
              const pending = await fetchPendingToolRequests(
                agentConnection,
                request.threadId,
              );
              if (!pending.some((item) => clientToolKey(item) === key)) {
                break;
              }
              if (attempt === 1) {
                throw err;
              }
            }
          }
        }

        if (executionFailed && hostOwnedTool) {
          throw new Error(renderedResult);
        }
        submittedClientToolsRef.current.add(key);
        if (!cancelled) {
          setTimelineItems((current) =>
            upsertItem(current, {
              id,
              kind: "tool",
              title: request.toolName,
              label:
                executionFailed || resolvedOutcomeFailed
                  ? "Failed"
                  : "Done",
              body: request.toolName,
              args: formatJsonish(request.args),
              result: renderedResult,
              timestamp: nowTime(),
              status:
                executionFailed || resolvedOutcomeFailed
                  ? "failed"
                  : "done",
              toolCallId: request.toolCallId,
            }),
          );
          await runStream({
            threadId: request.threadId || request.runId,
            messages: [],
          });
        }
      } catch (err) {
        if (!cancelled) {
          setTimelineItems((current) =>
            upsertItem(current, {
              id,
              kind: "tool",
              title: request.toolName,
              label: "Submit failed",
              body: request.toolName,
              args: formatJsonish(request.args),
              result: err instanceof Error ? err.message : String(err),
              timestamp: nowTime(),
              status: "waiting",
              toolCallId: request.toolCallId,
            }),
          );
          setError(
            `Could not submit ${request.toolName} result; reopen the conversation to retry.`,
          );
        }
      } finally {
        if (hostOwnedTool) {
          setHostToolRunId((current) =>
            current === request.runId ? undefined : current,
          );
        }
        processingClientToolsRef.current = false;
        setClientToolQueue((current) =>
          current.filter((item) => clientToolKey(item) !== key),
        );
      }
    }

    void executeAndResume();
    return () => {
      cancelled = true;
    };
  }, [agentConnection, clientToolQueue, runStream, running]);

  const addImageFiles = useCallback(
    (files: FileList | File[]) => {
      const incoming = Array.from(files).filter((file) =>
        ACCEPTED_IMAGE_TYPES.includes(file.type),
      );
      for (const file of Array.from(files)) {
        if (!ACCEPTED_IMAGE_TYPES.includes(file.type)) {
          setError(`Unsupported image type: ${file.type || file.name}`);
        } else if (file.size > MAX_IMAGE_BYTES_CLIENT) {
          setError(`Image too large (>10MB): ${file.name}`);
        }
      }
      if (incoming.length === 0) return;
      void Promise.all(
        incoming.map(
          (file) =>
            new Promise<PendingImage>((resolve, reject) => {
              const reader = new FileReader();
              reader.onload = () => {
                const result = reader.result;
                if (typeof result !== "string") {
                  reject(new Error("could not read image"));
                  return;
                }
                // result is "data:<mime>;base64,<...>"; strip the prefix.
                const comma = result.indexOf(",");
                const base64 = comma >= 0 ? result.slice(comma + 1) : result;
                resolve({
                  id: `img_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
                  url: URL.createObjectURL(file),
                  base64,
                  mimeType: file.type,
                  name: file.name,
                });
              };
              reader.onerror = () => reject(reader.error ?? new Error("read failed"));
              reader.readAsDataURL(file);
            }),
        ),
      )
        .then((images) => {
          setPendingImages((current) => [...current, ...images]);
          setError(undefined);
        })
        .catch((err) => setError(String(err)));
    },
    [],
  );

  const removePendingImage = useCallback((id: string) => {
    setPendingImages((current) => {
      const removed = current.find((image) => image.id === id);
      if (removed) URL.revokeObjectURL(removed.url);
      return current.filter((image) => image.id !== id);
    });
  }, []);

  const sendMessage = useCallback(
    async (content: string, images: PendingImage[] = []) => {
      const trimmed = content.trim();
      if (backendNeedsSettings) {
        setShowSettings(true);
        setError("Model settings required");
        return;
      }
      if (desktopBackendStarting) {
        setError("Backend is still starting");
        return;
      }
      if (desktopBackendFailed) {
        setError(desktopConnection?.error ?? "Backend failed");
        return;
      }
      if ((!trimmed && images.length === 0) || busy) {
        return;
      }
      setDraft("");
      setPendingImages([]);
      setApprovals([]);
      setClientToolQueue([]);
      thinkingIdRef.current = null;
      atBottomRef.current = true;
      const userContent: unknown =
        images.length > 0
          ? [
              ...(trimmed ? [{ type: "text", text: trimmed } as const] : []),
              ...images.map((image) => ({
                type: "image" as const,
                source: {
                  type: "data" as const,
                  value: image.base64,
                  mimeType: image.mimeType,
                },
              })),
            ]
          : trimmed;
      const userItem: TimelineItem = {
        id: `local_${Date.now()}`,
        kind: "user",
        title: "You",
        label: "Input",
        body: trimmed,
        images: images.length
          ? images.map((image) => ({ url: image.url, alt: image.name }))
          : undefined,
        timestamp: nowTime(),
        status: "done",
      };
      setTimelineItems((current) => [...current, userItem]);
      await runStream({
        threadId: activeThreadId,
        messages: [{ role: "user", content: userContent }],
      });
      // Local preview URLs are no longer needed once sent; history replay
      // re-fetches via the artifact URL.
      images.forEach((image) => URL.revokeObjectURL(image.url));
    },
    [
      activeThreadId,
      backendNeedsSettings,
      desktopBackendFailed,
      desktopBackendStarting,
      desktopConnection?.error,
      busy,
      runStream,
    ],
  );

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const images = pendingImages;
    void sendMessage(draft, images);
  };

  const selectThread = async (threadId: string) => {
    const selection = ++threadSelectionRef.current;
    streamGenerationRef.current += 1;
    const thread = allThreads.find((item) => item.threadId === threadId);
    abortRef.current?.abort();
    abortRef.current = null;
    setRunning(false);
    setActiveThreadId(threadId);
    setApprovals([]);
    setClientToolQueue([]);
    thinkingIdRef.current = null;
    setError(undefined);
    atBottomRef.current = true;
    try {
      const [history, pendingApprovals, pendingToolRequests] = await Promise.all([
        fetchHistory(agentConnection, threadId),
        fetchPendingApprovals(agentConnection, threadId),
        fetchPendingToolRequests(agentConnection, threadId),
      ]);
      if (threadSelectionRef.current !== selection) {
        return;
      }
      const approvalViews = pendingApprovals.map(approvalToView);
      setApprovals(approvalViews);
      for (const request of pendingToolRequests) {
        submittedClientToolsRef.current.delete(clientToolKey(request));
      }
      setClientToolQueue(
        pendingToolRequests.filter(
          (request) => parsePresentUIRequest(request) === null,
        ),
      );
      setTimelineItems(
        appendClientToolItems(
          appendApprovalItems(
            historyToTimeline(history.messages, agentConnection.baseUrl),
            approvalViews,
          ),
          pendingToolRequests,
        ),
      );
      if (
        thread?.status === "waiting_tool_result" &&
        pendingToolRequests.length === 0
      ) {
        await runStream({ threadId, messages: [] });
      } else if (thread?.status === "running") {
        await runStream({
          threadId,
          messages: [],
          mode: "attach",
          afterSeq: history.lastSeq,
        });
      }
    } catch (err) {
      if (threadSelectionRef.current === selection) {
        setError(String(err));
      }
    }
  };

  const newThread = () => {
    threadSelectionRef.current += 1;
    streamGenerationRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    setRunning(false);
    setActiveThreadId(undefined);
    setTimelineItems([]);
    setApprovals([]);
    setClientToolQueue([]);
    thinkingIdRef.current = null;
    setError(undefined);
    void refresh();
  };

  // UI stop: interrupt active work server-side, then drop the local SSE
  // subscription. Aborting the stream is only an unsubscribe now (the backend
  // live manager keeps the run), so the interrupt must go through /stop.
  const stop = async () => {
    if (!activeThreadId) {
      abortRef.current?.abort();
      setRunning(false);
      return;
    }
    streamGenerationRef.current += 1;
    try {
      await stopRun(agentConnection, activeThreadId);
    } catch (err) {
      setError(String(err));
    }
    abortRef.current?.abort();
    abortRef.current = null;
    setRunning(false);
    void refresh();
  };

  const resume = () => {
    if (!activeThreadId || busy) {
      return;
    }
    void runStream({ threadId: activeThreadId, messages: [] });
  };

  const syncPendingApprovals = useCallback(
    async (threadId: string) => {
      const pending = await fetchPendingApprovals(agentConnection, threadId);
      const views = pending.map(approvalToView);
      if (activeThreadIdRef.current !== threadId) {
        return views;
      }
      const pendingIds = new Set(views.map((item) => item.approvalId));
      setApprovals(views);
      setTimelineItems((current) =>
        appendApprovalItems(
          current.map((item) =>
            item.kind === "approval" &&
            item.status === "waiting" &&
            item.approvalId &&
            !pendingIds.has(item.approvalId)
              ? { ...item, label: "Resolved elsewhere", status: "done" as const }
              : item,
          ),
          views,
        ),
      );
      return views;
    },
    [agentConnection],
  );

  const finishApprovalResolution = useCallback(
    async (
      threadId: string,
      approval: ApprovalView,
      decision: "approved" | "denied",
    ) => {
      if (activeThreadIdRef.current === threadId) {
        const decisionStatus: TimelineStatus =
          decision === "approved" ? "approved" : "denied";
        setTimelineItems((current) =>
          current.map((item) =>
            item.approvalId === approval.approvalId
              ? {
                  ...item,
                  label: decision === "approved" ? "Approved" : "Denied",
                  status: decisionStatus,
                }
              : item,
          ),
        );
      }
      const pending = await syncPendingApprovals(threadId);
      if (
        pending.length === 0 &&
        activeThreadIdRef.current === threadId
      ) {
        await runStream({ threadId, messages: [] });
      } else {
        void refresh();
      }
    },
    [refresh, runStream, syncPendingApprovals],
  );

  const decide = useCallback(
    async (approval: ApprovalView, decision: "approved" | "denied") => {
      const threadId = activeThreadIdRef.current;
      if (!threadId) {
        return;
      }
      try {
        await resolveApproval(agentConnection, approval.approvalId, decision);
        await finishApprovalResolution(threadId, approval, decision);
      } catch (err) {
        setError(String(err));
      }
    },
    [agentConnection, finishApprovalResolution],
  );

  useEffect(() => {
    const requestNativeApproval = window.knuthDesktop?.requestNativeApproval;
    if (
      !requestNativeApproval ||
      !activeThreadId ||
      busy ||
      nativeApprovalInFlight
    ) {
      return;
    }
    const approval = approvals.find(
      (item) => !nativeApprovalPromptedRef.current.has(item.approvalId),
    );
    if (!approval) {
      return;
    }

    const threadId = activeThreadId;
    nativeApprovalPromptedRef.current.add(approval.approvalId);
    setNativeApprovalInFlight(true);
    void requestNativeApproval({
      threadId,
      approvalId: approval.approvalId,
    })
      .then(async (result) => {
        if (result.status === "resolved") {
          await finishApprovalResolution(threadId, approval, result.decision);
          return;
        }
        if (
          (result.status === "stale" || result.status === "conflict") &&
          activeThreadIdRef.current === threadId
        ) {
          await syncPendingApprovals(threadId);
          void refresh();
        }
      })
      .catch((err) => {
        if (activeThreadIdRef.current === threadId) {
          setError(err instanceof Error ? err.message : String(err));
        }
      })
      .finally(() => {
        setNativeApprovalInFlight(false);
      });
  }, [
    activeThreadId,
    approvals,
    finishApprovalResolution,
    nativeApprovalInFlight,
    refresh,
    busy,
    syncPendingApprovals,
  ]);

  const renderThread = (thread: ThreadSummary, depth = 0): ReactNode => (
    <Fragment key={thread.threadId}>
      <button
        type="button"
        className={
          thread.threadId === activeThreadId
            ? "convItem active"
            : "convItem"
        }
        style={{ paddingLeft: `${14 + depth * 16}px` }}
        onClick={() => void selectThread(thread.threadId)}
      >
        {depth > 0 ? <ChevronRight size={12} aria-hidden="true" /> : null}
        <span className={`convDot ${statusTone(thread.status)}`} />
        <span className="convBody">
          <span className="convTitle">{threadTitle(thread)}</span>
          <span className="convMeta">
            <span className="convStatus">{shortStatus(thread.status)}</span>
            <span>·</span>
            <span>{formatThreadTime(thread.updatedAt || thread.createdAt)}</span>
          </span>
        </span>
      </button>
      {(thread.children ?? []).map((child) =>
        renderThread(child, depth + 1),
      )}
    </Fragment>
  );

  return (
    <div className="app">
      <aside className="sidebar" aria-label="Conversations">
        <div className="brand">
          <div className="brandMark">K</div>
          <div>
            <div className="brandName">Knuth</div>
            <div className="brandSub">literate agent</div>
          </div>
        </div>

        <button className="newChat" type="button" onClick={newThread}>
          <Plus size={17} />
          <span>New conversation</span>
        </button>

        <div className="convList">
          {groupedThreads.length ? (
            groupedThreads.map((group) => (
              <section key={group.label} className="convGroup">
                <div className="convGroupLabel">{group.label}</div>
                {group.threads.map((thread) => renderThread(thread))}
              </section>
            ))
          ) : (
            <div className="convEmpty">No conversations yet</div>
          )}
        </div>

        <div className="sidebarFoot">
          <button
            type="button"
            className={showSettings ? "endpointToggle open" : "endpointToggle"}
            onClick={() => setShowSettings((value) => !value)}
          >
            <span
              className={
                connected && !backendNeedsSettings && !desktopBackendFailed
                  ? "connDot"
                  : "connDot down"
              }
            />
            <span>{connectionLabel}</span>
            <Settings2 size={14} className="chev" />
          </button>
          {showSettings ? (
            <div className="settingsPanel">
              {desktopMode ? (
                <form className="settingsForm" onSubmit={saveDesktopSettings}>
                  <label className="settingsField">
                    <span>Auth</span>
                    <select
                      value={settingsDraft.authMode}
                      onChange={(event) => {
                        const authMode = event.target
                          .value as SettingsDraft["authMode"];
                        setSettingsMessage(undefined);
                        setSettingsDraft((current) => ({
                          ...current,
                          authMode,
                          modelBaseUrl:
                            authMode === "chatgpt" ? "" : current.modelBaseUrl,
                          apiKey: authMode === "chatgpt" ? "" : current.apiKey,
                          clearApiKey:
                            authMode === "chatgpt" ? false : current.clearApiKey,
                        }));
                      }}
                    >
                      <option value="api_key">API key</option>
                      <option value="chatgpt">ChatGPT subscription</option>
                    </select>
                  </label>
                  {settingsDraft.authMode === "api_key" ? (
                    <label className="settingsField">
                      <span>Model endpoint</span>
                      <input
                        value={settingsDraft.modelBaseUrl}
                        onChange={(event) => {
                          setSettingsMessage(undefined);
                          setSettingsDraft((current) => ({
                            ...current,
                            modelBaseUrl: event.target.value,
                          }));
                        }}
                        placeholder="https://api.example.com/v1"
                        spellCheck={false}
                      />
                    </label>
                  ) : null}
                  <label className="settingsField">
                    <span>Model</span>
                    <input
                      value={settingsDraft.model}
                      onChange={(event) => {
                        setSettingsMessage(undefined);
                        setSettingsDraft((current) => ({
                          ...current,
                          model: event.target.value,
                        }));
                      }}
                      placeholder="provider/model"
                      spellCheck={false}
                    />
                  </label>
                  {settingsDraft.authMode === "api_key" ? (
                    <label className="settingsField">
                      <span>
                        API key
                        {desktopSettings?.hasApiKey ? (
                          <span className="savedKey">saved</span>
                        ) : null}
                      </span>
                      <span className="secretInput">
                        <KeyRound size={14} />
                        <input
                          type="password"
                          value={settingsDraft.apiKey}
                          onChange={(event) => {
                            setSettingsMessage(undefined);
                            setSettingsDraft((current) => ({
                              ...current,
                              apiKey: event.target.value,
                              clearApiKey: false,
                            }));
                          }}
                          placeholder={
                            desktopSettings?.hasApiKey ? "Saved API key" : "API key"
                          }
                          spellCheck={false}
                        />
                      </span>
                    </label>
                  ) : (
                    <div className="settingsNotice">
                      {desktopSettings?.needsLogin
                        ? "ChatGPT login required"
                        : "ChatGPT login ready"}
                      <button
                        type="button"
                        className="inlineSettingsButton"
                        onClick={verifyChatgptLogin}
                      >
                        Login/Verify
                      </button>
                    </div>
                  )}
                  {settingsDraft.authMode === "api_key" &&
                  desktopSettings?.hasApiKey ? (
                    <label className="settingsCheck">
                      <input
                        type="checkbox"
                        checked={settingsDraft.clearApiKey}
                        onChange={(event) => {
                          setSettingsMessage(undefined);
                          setSettingsDraft((current) => ({
                            ...current,
                            clearApiKey: event.target.checked,
                            apiKey: event.target.checked ? "" : current.apiKey,
                          }));
                        }}
                      />
                      <span>Forget saved key</span>
                    </label>
                  ) : null}
                  <label className="settingsField">
                    <span>Workspace</span>
                    <span className="pathInput">
                      <input
                        value={settingsDraft.workspace}
                        onChange={(event) => {
                          setSettingsMessage(undefined);
                          setSettingsDraft((current) => ({
                            ...current,
                            workspace: event.target.value,
                          }));
                        }}
                        spellCheck={false}
                      />
                      <button
                        type="button"
                        className="pathButton"
                        title="Choose workspace"
                        onClick={() => void chooseWorkspace()}
                      >
                        <FolderOpen size={15} />
                      </button>
                    </span>
                  </label>
                  <label className="settingsField">
                    <span>Database</span>
                    <input
                      value={settingsDraft.dbPath}
                      onChange={(event) => {
                        setSettingsMessage(undefined);
                        setSettingsDraft((current) => ({
                          ...current,
                          dbPath: event.target.value,
                        }));
                      }}
                      spellCheck={false}
                    />
                  </label>
                  <label className="settingsField short">
                    <span>Timeout</span>
                    <input
                      type="number"
                      min="1"
                      max="3600"
                      step="1"
                      value={settingsDraft.timeout}
                      onChange={(event) => {
                        setSettingsMessage(undefined);
                        setSettingsDraft((current) => ({
                          ...current,
                          timeout: event.target.value,
                        }));
                      }}
                    />
                  </label>
                  <label className="settingsCheck">
                    <input
                      type="checkbox"
                      checked={settingsDraft.permissionMode === "auto"}
                      onChange={(event) => {
                        setSettingsMessage(undefined);
                        setSettingsDraft((current) => ({
                          ...current,
                          permissionMode: event.target.checked ? "auto" : "manual",
                        }));
                      }}
                    />
                    <span>Automatically approve file edits inside the workspace</span>
                  </label>
                  <div className="settingsMeta">
                    <span>AG-UI</span>
                    <code>{baseUrl}</code>
                  </div>
                  {settingsError ? (
                    <div className="settingsNotice danger">{settingsError}</div>
                  ) : settingsMessage ? (
                    <div className="settingsNotice ok">{settingsMessage}</div>
                  ) : desktopConnection?.chatgptLogin ? (
                    <div className="settingsNotice">
                      Visit {desktopConnection.chatgptLogin.url} and enter{" "}
                      <code>{desktopConnection.chatgptLogin.code}</code>
                    </div>
                  ) : null}
                  <div className="settingsActions">
                    <button
                      type="submit"
                      className="settingsSave"
                      disabled={settingsSaving}
                    >
                      {settingsSaving ? (
                        <Loader2 size={14} className="spin" />
                      ) : (
                        <Save size={14} />
                      )}
                      Save
                    </button>
                    <button
                      type="button"
                      className="settingsRestart"
                      onClick={() => void restartDesktopBackend()}
                    >
                      <RefreshCw size={14} />
                      Restart
                    </button>
                    {settingsDraft.authMode === "chatgpt" ? (
                      <button
                        type="button"
                        className="settingsRestart"
                        onClick={() => void clearChatgptAuth()}
                        disabled={settingsSaving}
                      >
                        <KeyRound size={14} />
                        Clear Login
                      </button>
                    ) : null}
                  </div>
                </form>
              ) : (
                <label className="endpointField">
                  <span>AG-UI endpoint</span>
                  <input
                    value={baseUrl}
                    onChange={(event) => setBaseUrl(event.target.value)}
                    spellCheck={false}
                  />
                </label>
              )}
            </div>
          ) : null}
        </div>
      </aside>

      <section className="chat" aria-label="Conversation">
        <header className="chatHeader">
          <div className="chatTitleBlock">
            <div className="chatTitle">{threadTitle(activeThread)}</div>
            <div className="chatStatus">
              {busy ? <Loader2 size={13} className="spin" /> : null}
              <span>{statusLabel}</span>
            </div>
          </div>
          <div className="chatActions">
            <button
              className="iconBtn"
              type="button"
              title="Event viewer (⌘⇧E)"
              onClick={openEventViewer}
            >
              <Bug size={16} />
            </button>
            <button
              className="iconBtn"
              type="button"
              title="Refresh"
              onClick={() => void refresh()}
            >
              <RefreshCw size={16} />
            </button>
            {busy ? (
              <button
                className="iconBtn danger"
                type="button"
                title="Stop run"
                onClick={() => void stop()}
              >
                <CircleStop size={16} />
              </button>
            ) : canResume ? (
              <button
                className="iconBtn accent"
                type="button"
                title="Resume run"
                onClick={resume}
              >
                <Play size={16} />
              </button>
            ) : null}
          </div>
        </header>

        <div className="transcript" ref={transcriptRef} onScroll={onTranscriptScroll}>
          {timelineItems.length ? (
            <div className="thread">
              {timelineItems.map((item) => (
                <TranscriptItem
                  key={item.id}
                  item={item}
                  approval={
                    item.approvalId
                      ? approvals.find((a) => a.approvalId === item.approvalId)
                      : undefined
                  }
                  running={busy}
                  onDecide={decide}
                  endpoint={agentConnection}
                  onPresentUI={submitPresentUI}
                />
              ))}
              {error ? (
                <div className="errorMsg">
                  <AlertTriangle size={16} />
                  <span>{error}</span>
                </div>
              ) : null}
            </div>
          ) : (
            <div className="empty">
              <div className="emptyMark">K</div>
              <div className="emptyTitle">Ask Knuth anything</div>
              <p className="emptyText">
                A literate agent over your codebase — it reasons in the open,
                runs tools, and asks before anything risky.
              </p>
              <div className="examples">
                {EXAMPLE_PROMPTS.map((prompt) => (
                  <button
                    key={prompt}
                    type="button"
                    className="exampleChip"
                    disabled={backendUnavailable}
                    onClick={() => void sendMessage(prompt)}
                  >
                    {prompt}
                  </button>
                ))}
              </div>
              {error ? (
                <div className="errorMsg" style={{ marginTop: 18 }}>
                  <AlertTriangle size={16} />
                  <span>{error}</span>
                </div>
              ) : null}
            </div>
          )}
        </div>

        <form className="composer" onSubmit={submit}>
          {pendingImages.length > 0 ? (
            <div className="composerPreviews">
              {pendingImages.map((image) => (
                <div className="composerPreview" key={image.id}>
                  <img src={image.url} alt={image.name} />
                  <button
                    type="button"
                    className="composerPreviewRemove"
                    title="Remove image"
                    onClick={() => removePendingImage(image.id)}
                  >
                    <X size={12} />
                  </button>
                </div>
              ))}
            </div>
          ) : null}
          <div className="composerInner">
            <input
              ref={(input) => {
                fileInputRef.current = input;
              }}
              type="file"
              accept={ACCEPTED_IMAGE_TYPES.join(",")}
              multiple
              hidden
              onChange={(event) => {
                if (event.target.files) addImageFiles(event.target.files);
                event.target.value = "";
              }}
            />
            <button
              className="iconBtn"
              type="button"
              title="Attach image"
              disabled={backendUnavailable || busy}
              onClick={() => fileInputRef.current?.click()}
            >
              <Paperclip size={16} />
            </button>
            <textarea
              id="knuth-composer"
              name="message"
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              placeholder={
                backendNeedsSettings
                  ? "Configure model settings…"
                  : desktopBackendStarting
                    ? "Starting backend…"
                    : "Message Knuth…"
              }
              rows={1}
              disabled={backendUnavailable}
              onPaste={(event) => {
                const files = event.clipboardData?.files;
                if (files && files.length > 0) {
                  const images = Array.from(files).filter((file) =>
                    ACCEPTED_IMAGE_TYPES.includes(file.type),
                  );
                  if (images.length > 0) {
                    event.preventDefault();
                    addImageFiles(images);
                  }
                }
              }}
              onDragOver={(event) => {
                if (event.dataTransfer.types.includes("Files")) {
                  event.preventDefault();
                }
              }}
              onDrop={(event) => {
                if (event.dataTransfer.files.length > 0) {
                  event.preventDefault();
                  addImageFiles(event.dataTransfer.files);
                }
              }}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey) {
                  event.preventDefault();
                  event.currentTarget.form?.requestSubmit();
                }
              }}
            />
            {busy ? (
              <button
                className="stop"
                type="button"
                title="Stop"
                onClick={() => void stop()}
              >
                <Square size={15} />
              </button>
            ) : (
              <button
                className="send"
                type="submit"
                title="Send"
                disabled={
                  (!draft.trim() && pendingImages.length === 0) ||
                  backendUnavailable
                }
              >
                <ArrowUp size={18} />
              </button>
            )}
          </div>
          <div className="composerHint">
            Enter to send · Shift + Enter for a new line · paste / drop / 📎 to
            attach images
          </div>
        </form>
      </section>
    </div>
  );
}

function TranscriptItem({
  item,
  approval,
  running,
  onDecide,
  endpoint,
  onPresentUI,
}: {
  item: TimelineItem;
  approval: ApprovalView | undefined;
  running: boolean;
  onDecide: (approval: ApprovalView, decision: "approved" | "denied") => void;
  endpoint: AgentConnection;
  onPresentUI: (request: PresentUIRequest, result: PresentUIResult) => void;
}) {
  switch (item.kind) {
    case "user":
      return (
        <div className="turn user">
          <div className="msgRole">
            <span className="roleIcon">
              <User size={13} />
            </span>
            You
          </div>
          <div className="bubble">
            {item.body ? <div>{item.body}</div> : null}
            {item.images && item.images.length > 0 ? (
              <div className="bubbleImages">
                {item.images.map((image, index) => (
                  <img
                    key={`${image.url}-${index}`}
                    src={image.url}
                    alt={image.alt ?? "attached image"}
                    className="bubbleImage"
                  />
                ))}
              </div>
            ) : null}
          </div>
        </div>
      );

    case "assistant":
      return (
        <div className="turn assistant">
          <div className="msgRole">
            <span className="roleIcon">
              <Sparkles size={13} />
            </span>
            Knuth
          </div>
          {item.body ? (
            <MarkdownView text={item.body} />
          ) : item.status === "running" ? (
            <div className="typing">
              <span />
              <span />
              <span />
            </div>
          ) : null}
        </div>
      );

    case "thinking": {
      const isRunning = item.status === "running";
      return (
        <div className="turn">
          <details className="think" data-running={isRunning} open={isRunning}>
            <summary>
              <ChevronRight size={14} className="chev" />
              <Brain size={14} />
              <span className={isRunning ? "shimmer" : undefined}>
                {isRunning ? "Thinking…" : "Reasoning"}
              </span>
            </summary>
            {item.body ? <div className="thinkBody">{item.body}</div> : null}
          </details>
        </div>
      );
    }

    case "tool":
      return (
        <div className="turn">
          <ToolCard item={item} />
        </div>
      );

    case "ui": {
      const request = parsePresentUIRequest(item.raw as ClientToolRequest);
      return (
        <div className="turn">
          {request ? (
            <PresentUI
              request={request}
              endpoint={endpoint}
              disabled={running || item.status !== "waiting"}
              onSubmit={(result) => onPresentUI(request, result)}
            />
          ) : (
            <div className="errorMsg">
              <AlertTriangle size={16} />
              <span>Invalid present_ui payload</span>
            </div>
          )}
        </div>
      );
    }

    case "approval":
      return (
        <div className="turn">
          <ApprovalCard
            item={item}
            approval={approval}
            running={running}
            onDecide={onDecide}
          />
        </div>
      );

    case "error":
      return (
        <div className="turn">
          <div className="errorMsg">
            <AlertTriangle size={16} />
            <span>{item.body}</span>
          </div>
        </div>
      );

    case "context":
      return (
        <div className="turn">
          <details className="think">
            <summary>
              <ChevronRight size={14} className="chev" />
              <span>{item.title}</span>
            </summary>
            {item.body ? <div className="thinkBody">{item.body}</div> : null}
          </details>
        </div>
      );

    case "run":
      return (
        <div className="turn">
          <div className="divider">
            {item.title}
            {item.timestamp ? ` · ${item.timestamp}` : ""}
          </div>
        </div>
      );
  }
}

function statusChip(status: TimelineStatus, label: string): ReactNode {
  const showSpinner = status === "running" || status === "queued";
  return (
    <span className={`chip ${status}`}>
      {showSpinner ? <Loader2 size={11} className="spin" /> : null}
      {label}
    </span>
  );
}

type ToolPresentation = {
  kicker: string;
  glyph: LucideIcon;
  target?: string;
};

function parseArgs(raw?: string): Record<string, unknown> {
  if (!raw) {
    return {};
  }
  try {
    const value = JSON.parse(raw);
    return value && typeof value === "object" ? (value as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}

function asString(value: unknown): string {
  if (typeof value === "string") {
    return value;
  }
  return value == null ? "" : String(value);
}

const PROCESS_RE =
  /^<process_output>\n<stdout>([\s\S]*?)<\/stdout>\n<stderr>([\s\S]*?)<\/stderr>\n<return_code>(-?\d+)<\/return_code>\n<offload>([\s\S]*?)<\/offload>\n<\/process_output>$/;

function unescapeXml(value: string): string {
  return value.replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");
}

function parseProcessOutput(
  result: string,
): { stdout: string; stderr: string; code: number } | null {
  const match = PROCESS_RE.exec(result.trim());
  if (!match) {
    return null;
  }
  return {
    stdout: unescapeXml(match[1]),
    stderr: unescapeXml(match[2]),
    code: Number(match[3]),
  };
}

function toolPresentation(
  name: string,
  args: Record<string, unknown>,
): ToolPresentation {
  switch (name) {
    case "shell":
      return { kicker: "Ran command", glyph: Terminal, target: asString(args.command) };
    case "python":
      return {
        kicker: "Ran Python",
        glyph: Terminal,
        target: asString(args.command || args.code),
      };
    case "read_file":
      return { kicker: "Read file", glyph: FileText, target: asString(args.path) };
    case "write_file":
      return { kicker: "Wrote file", glyph: FilePlus, target: asString(args.path) };
    case "edit_file":
      return { kicker: "Edited file", glyph: FilePen, target: asString(args.path) };
    case "grep":
      return { kicker: "Searched", glyph: Search, target: asString(args.pattern) };
    case "glob":
      return { kicker: "Listed files", glyph: FolderSearch, target: asString(args.pattern) };
    default:
      return { kicker: "Tool", glyph: Terminal, target: name };
  }
}

function ToolCard({ item }: { item: TimelineItem }) {
  const name = item.title;
  const rawArgs = item.args ?? "";
  const args = parseArgs(item.args);
  const result = item.result?.trim() ?? "";
  const present = toolPresentation(name, args);
  const Glyph = present.glyph;
  const target = present.target?.trim() || name;

  return (
    <div className="tool">
      <div className="toolHead">
        <span className="toolGlyph">
          <Glyph size={15} />
        </span>
        <span className="toolHeadText">
          <span className="toolKicker">{present.kicker}</span>
          <span className="toolTarget">{target}</span>
        </span>
        {statusChip(item.status, item.label)}
      </div>
      <ToolBody
        name={name}
        args={args}
        rawArgs={rawArgs}
        result={result}
        status={item.status}
      />
    </div>
  );
}

function ToolBody({
  name,
  args,
  rawArgs,
  result,
  status,
}: {
  name: string;
  args: Record<string, unknown>;
  rawArgs: string;
  result: string;
  status: TimelineStatus;
}) {
  if (status === "running" && !result) {
    return rawArgs ? (
      <div className="toolBody">
        <pre className="io">{formatJsonish(rawArgs)}</pre>
      </div>
    ) : null;
  }

  if ((name === "shell" || name === "python") && result) {
    const proc = parseProcessOutput(result);
    if (proc) {
      const empty = !proc.stdout.trim() && !proc.stderr.trim();
      return (
        <div className="toolBody">
          <span className={proc.code === 0 ? "exitChip ok" : "exitChip bad"}>
            exit {proc.code}
          </span>
          {proc.stdout.trim() ? (
            <pre className="io">{proc.stdout.replace(/\n$/, "")}</pre>
          ) : null}
          {proc.stderr.trim() ? (
            <pre className="io err">{proc.stderr.replace(/\n$/, "")}</pre>
          ) : null}
          {empty ? <div className="toolNote">No output</div> : null}
        </div>
      );
    }
  }

  if (name === "read_file" && result) {
    const lines = result.split("\n");
    const body = lines[0]?.startsWith("File(") ? lines.slice(1).join("\n") : result;
    return (
      <div className="toolBody">
        <pre className="io fileView">{body}</pre>
      </div>
    );
  }

  if (name === "write_file") {
    const content = asString(args.content);
    return (
      <div className="toolBody">
        {content ? (
          <pre className="io diffAdd">{content}</pre>
        ) : result ? (
          <div className="toolNote">{result}</div>
        ) : null}
      </div>
    );
  }

  if (name === "edit_file") {
    const oldStr = asString(args.old_string);
    const newStr = asString(args.new_string);
    if (oldStr || newStr) {
      return (
        <div className="toolBody">
          <pre className="io diff">
            {oldStr.split("\n").map((line, i) => (
              <div key={`d${i}`} className="diffLine del">{`- ${line}`}</div>
            ))}
            {newStr.split("\n").map((line, i) => (
              <div key={`a${i}`} className="diffLine add">{`+ ${line}`}</div>
            ))}
          </pre>
          {result ? <div className="toolNote">{result}</div> : null}
        </div>
      );
    }
  }

  if ((name === "grep" || name === "glob") && result) {
    return (
      <div className="toolBody">
        <pre className="io">{result}</pre>
      </div>
    );
  }

  const argText = Object.keys(args).length ? JSON.stringify(args, null, 2) : "";
  if (!argText && !result) {
    return null;
  }
  return (
    <div className="toolBody">
      {result ? (
        <details className="toolField" open>
          <summary>Result</summary>
          <pre className="io">{formatJsonish(result)}</pre>
        </details>
      ) : null}
      {argText ? (
        <details className="toolField" open={!result}>
          <summary>Arguments</summary>
          <pre className="io">{argText}</pre>
        </details>
      ) : null}
    </div>
  );
}

function ApprovalCard({
  item,
  approval,
  running,
  onDecide,
}: {
  item: TimelineItem;
  approval: ApprovalView | undefined;
  running: boolean;
  onDecide: (approval: ApprovalView, decision: "approved" | "denied") => void;
}) {
  const pending = Boolean(approval) && item.status === "waiting";
  return (
    <div className="approval">
      <div className="approvalHead">
        <ShieldAlert size={15} />
        Approval required
      </div>
      <div className="approvalTitle">{item.title}</div>
      {item.body && item.body !== item.title ? (
        <div className="approvalReason">{item.body}</div>
      ) : null}
      {approval?.risk ? <span className="riskBadge">{approval.risk}</span> : null}
      {item.args && item.args.trim() ? (
        <details className="approvalPreview">
          <summary>Preview</summary>
          <pre className="io">{formatJsonish(item.args)}</pre>
        </details>
      ) : null}
      {pending && approval ? (
        <div className="approvalActions">
          <button
            type="button"
            className="btnApprove"
            disabled={running}
            onClick={() => onDecide(approval, "approved")}
          >
            <Check size={16} />
            Approve
          </button>
          <button
            type="button"
            className="btnDeny"
            disabled={running}
            onClick={() => onDecide(approval, "denied")}
          >
            <X size={16} />
            Deny
          </button>
        </div>
      ) : (
        <div
          className={
            item.status === "denied" ? "resolvedNote denied" : "resolvedNote approved"
          }
        >
          {item.status === "denied" ? <X size={15} /> : <Check size={15} />}
          {item.status === "denied"
            ? "Denied"
            : item.status === "approved"
              ? "Approved"
              : "Resolved"}
        </div>
      )}
    </div>
  );
}
