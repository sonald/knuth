"use client";

import { FormEvent, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { AgentConnection, ClientToolRequest } from "../lib/agui";

type UIScalar = string | number | boolean | null;

type PresentUIComponent =
  | { type: "text"; text: string }
  | { type: "markdown"; markdown: string }
  | {
      type: "card";
      title: string;
      body?: string;
      body_format: "text" | "markdown";
      tone: "neutral" | "info" | "success" | "warning";
    }
  | {
      type: "table";
      columns: { key: string; label: string }[];
      rows: Record<string, UIScalar>[];
    }
  | {
      type: "form";
      form_id: string;
      title?: string;
      fields: {
        name: string;
        label: string;
        input: "text" | "textarea" | "select" | "checkbox";
        required: boolean;
        placeholder?: string;
        options?: string[];
      }[];
      submit_label: string;
    }
  | {
      type: "action";
      action_id: string;
      label: string;
      style: "primary" | "secondary";
    }
  | { type: "artifact"; artifact_id: string; label?: string };

type PresentUIPayload = {
  schema_version: 1;
  title?: string;
  components: PresentUIComponent[];
};

export type PresentUIRequest = Omit<ClientToolRequest, "args"> & {
  args: PresentUIPayload;
};

export type PresentUIResult =
  | { kind: "action"; action_id: string }
  | {
      kind: "form_submit";
      form_id: string;
      values: Record<string, string | boolean>;
    };

const ID = /^[A-Za-z_][A-Za-z0-9_-]{0,63}$/;
const ARTIFACT_ID = /^art_[A-Za-z0-9_-]{1,80}$/;
const COMPONENT_LIMIT = 24;
const PAYLOAD_CHAR_LIMIT = 65_536;

function record(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function exact(value: Record<string, unknown>, keys: string[]): boolean {
  return Object.keys(value).every((key) => keys.includes(key));
}

function text(value: unknown, max: number): string | null {
  return typeof value === "string" && value.length <= max ? value : null;
}

function optionalText(value: unknown, max: number): string | undefined | null {
  return value === undefined ? undefined : text(value, max);
}

function parseComponent(value: unknown): PresentUIComponent | null {
  const item = record(value);
  if (!item || typeof item.type !== "string") return null;

  switch (item.type) {
    case "text": {
      const content = text(item.text, 4000);
      return exact(item, ["type", "text"]) && content !== null
        ? { type: "text", text: content }
        : null;
    }
    case "markdown": {
      const markdown = text(item.markdown, 8000);
      return exact(item, ["type", "markdown"]) && markdown !== null
        ? { type: "markdown", markdown }
        : null;
    }
    case "card": {
      const title = text(item.title, 200);
      const body = optionalText(item.body, 8000);
      const bodyFormat = item.body_format ?? "text";
      const tone = item.tone ?? "neutral";
      if (
        !exact(item, ["type", "title", "body", "body_format", "tone"]) ||
        title === null ||
        body === null ||
        !["text", "markdown"].includes(String(bodyFormat)) ||
        !["neutral", "info", "success", "warning"].includes(String(tone))
      ) {
        return null;
      }
      return {
        type: "card",
        title,
        body,
        body_format: bodyFormat as "text" | "markdown",
        tone: tone as "neutral" | "info" | "success" | "warning",
      };
    }
    case "table": {
      if (
        !exact(item, ["type", "columns", "rows"]) ||
        !Array.isArray(item.columns) ||
        item.columns.length < 1 ||
        item.columns.length > 8 ||
        !Array.isArray(item.rows) ||
        item.rows.length > 50
      ) {
        return null;
      }
      const columns = item.columns.map((value) => {
        const column = record(value);
        const key = column && text(column.key, 64);
        const label = column && text(column.label, 100);
        return column &&
          exact(column, ["key", "label"]) &&
          key !== null &&
          ID.test(key) &&
          label !== null
          ? { key, label }
          : null;
      });
      if (columns.some((column) => column === null)) return null;
      const rows = item.rows.map((value) => {
        const row = record(value);
        if (!row || Object.keys(row).length > 8) return null;
        for (const cell of Object.values(row)) {
          if (
            !(
              cell === null ||
              typeof cell === "number" ||
              typeof cell === "boolean" ||
              (typeof cell === "string" && cell.length <= 1000)
            )
          ) {
            return null;
          }
        }
        return row as Record<string, UIScalar>;
      });
      return rows.some((row) => row === null)
        ? null
        : {
            type: "table",
            columns: columns as { key: string; label: string }[],
            rows: rows as Record<string, UIScalar>[],
          };
    }
    case "form": {
      const formId = text(item.form_id, 64);
      const title = optionalText(item.title, 200);
      const submitLabel = optionalText(item.submit_label, 80);
      if (
        !exact(item, [
          "type",
          "form_id",
          "title",
          "fields",
          "submit_label",
        ]) ||
        formId === null ||
        !ID.test(formId) ||
        title === null ||
        submitLabel === null ||
        !Array.isArray(item.fields) ||
        item.fields.length < 1 ||
        item.fields.length > 16
      ) {
        return null;
      }
      const fields = item.fields.map((value) => {
        const field = record(value);
        const name = field && text(field.name, 64);
        const label = field && text(field.label, 120);
        const input = field?.input;
        const placeholder = field && optionalText(field.placeholder, 200);
        const options = field?.options;
        if (
          !field ||
          !exact(field, [
            "name",
            "label",
            "input",
            "required",
            "placeholder",
            "options",
          ]) ||
          name === null ||
          !ID.test(name) ||
          label === null ||
          !["text", "textarea", "select", "checkbox"].includes(String(input)) ||
          (field.required !== undefined && typeof field.required !== "boolean") ||
          placeholder === null ||
          (options !== undefined &&
            (!Array.isArray(options) ||
              options.length > 20 ||
              options.some((option) => text(option, 120) === null))) ||
          (input === "select" &&
            (!Array.isArray(options) || options.length < 1))
        ) {
          return null;
        }
        return {
          name,
          label,
          input: input as "text" | "textarea" | "select" | "checkbox",
          required: field.required === true,
          placeholder,
          options: options as string[] | undefined,
        };
      });
      const names = fields.map((field) => field?.name);
      if (
        fields.some((field) => field === null) ||
        new Set(names).size !== names.length
      ) {
        return null;
      }
      return {
        type: "form",
        form_id: formId,
        title,
        fields: fields as Extract<
          PresentUIComponent,
          { type: "form" }
        >["fields"],
        submit_label: submitLabel ?? "Submit",
      };
    }
    case "action": {
      const actionId = text(item.action_id, 64);
      const label = text(item.label, 80);
      const style = item.style ?? "primary";
      return exact(item, ["type", "action_id", "label", "style"]) &&
        actionId !== null &&
        ID.test(actionId) &&
        label !== null &&
        ["primary", "secondary"].includes(String(style))
        ? {
            type: "action",
            action_id: actionId,
            label,
            style: style as "primary" | "secondary",
          }
        : null;
    }
    case "artifact": {
      const artifactId = text(item.artifact_id, 84);
      const label = optionalText(item.label, 120);
      return exact(item, ["type", "artifact_id", "label"]) &&
        artifactId !== null &&
        ARTIFACT_ID.test(artifactId) &&
        label !== null
        ? { type: "artifact", artifact_id: artifactId, label }
        : null;
    }
    default:
      return null;
  }
}

export function parsePresentUIRequest(
  request: ClientToolRequest,
): PresentUIRequest | null {
  if (request.toolName !== "present_ui") return null;
  let encoded: string;
  try {
    encoded = JSON.stringify(request.args);
  } catch {
    return null;
  }
  const value = record(request.args);
  if (
    encoded.length > PAYLOAD_CHAR_LIMIT ||
    !value ||
    !exact(value, ["schema_version", "title", "components"]) ||
    value.schema_version !== 1 ||
    !Array.isArray(value.components) ||
    value.components.length < 1 ||
    value.components.length > COMPONENT_LIMIT
  ) {
    return null;
  }
  const title = optionalText(value.title, 200);
  const components = value.components.map(parseComponent);
  if (
    title === null ||
    components.some((component) => component === null) ||
    !components.some(
      (component) => component?.type === "form" || component?.type === "action",
    )
  ) {
    return null;
  }
  const identities = components.flatMap((component) =>
    component?.type === "form"
      ? [`form:${component.form_id}`]
      : component?.type === "action"
        ? [`action:${component.action_id}`]
        : [],
  );
  if (new Set(identities).size !== identities.length) return null;
  return {
    ...request,
    args: {
      schema_version: 1,
      title,
      components: components as PresentUIComponent[],
    },
  };
}

function allowedLink(href: string | undefined): string | undefined {
  if (!href) return undefined;
  try {
    const url = new URL(href);
    return url.protocol === "https:" || url.protocol === "http:" ? href : undefined;
  } catch {
    return undefined;
  }
}

function SafeMarkdown({ children }: { children: string }) {
  return (
    <div className="prose">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          a: ({ node: _node, href, children: label, ...props }) => {
            const safeHref = allowedLink(href);
            return safeHref ? (
              <a
                {...props}
                href={safeHref}
                target="_blank"
                rel="noreferrer noopener"
              >
                {label}
              </a>
            ) : (
              <span>{label}</span>
            );
          },
          img: ({ alt }) => <span>{alt ?? "image"}</span>,
        }}
      >
        {children}
      </ReactMarkdown>
    </div>
  );
}

function PresentForm({
  request,
  component,
  disabled,
  onSubmit,
}: {
  request: PresentUIRequest;
  component: Extract<PresentUIComponent, { type: "form" }>;
  disabled: boolean;
  onSubmit: (result: PresentUIResult) => void;
}) {
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const values = Object.fromEntries(
      component.fields.map((field) => [
        field.name,
        field.input === "checkbox"
          ? data.get(field.name) === "on"
          : String(data.get(field.name) ?? ""),
      ]),
    );
    onSubmit({ kind: "form_submit", form_id: component.form_id, values });
  };

  return (
    <form className="genUIForm" onSubmit={submit}>
      {component.title ? <h4>{component.title}</h4> : null}
      {component.fields.map((field) => {
        const id = `${request.toolCallId}-${component.form_id}-${field.name}`;
        return (
          <label
            className={field.input === "checkbox" ? "genUICheck" : "genUIField"}
            key={field.name}
            htmlFor={id}
          >
            {field.input === "checkbox" ? (
              <>
                <input
                  id={id}
                  name={field.name}
                  type="checkbox"
                  required={field.required}
                  disabled={disabled}
                />
                <span>{field.label}</span>
              </>
            ) : (
              <>
                <span>{field.label}</span>
                {field.input === "textarea" ? (
                  <textarea
                    id={id}
                    name={field.name}
                    placeholder={field.placeholder}
                    required={field.required}
                    disabled={disabled}
                    maxLength={4000}
                    rows={4}
                  />
                ) : field.input === "select" ? (
                  <select
                    id={id}
                    name={field.name}
                    required={field.required}
                    disabled={disabled}
                  >
                    {field.options?.map((option) => (
                      <option key={option} value={option}>
                        {option}
                      </option>
                    ))}
                  </select>
                ) : (
                  <input
                    id={id}
                    name={field.name}
                    type="text"
                    placeholder={field.placeholder}
                    required={field.required}
                    disabled={disabled}
                    maxLength={1000}
                  />
                )}
              </>
            )}
          </label>
        );
      })}
      <button className="genUIAction primary" type="submit" disabled={disabled}>
        {component.submit_label}
      </button>
    </form>
  );
}

function PresentArtifact({
  endpoint,
  threadId,
  component,
  disabled,
}: {
  endpoint: AgentConnection;
  threadId: string;
  component: Extract<PresentUIComponent, { type: "artifact" }>;
  disabled: boolean;
}) {
  const [state, setState] = useState<"idle" | "loading" | "error">("idle");

  const download = async () => {
    setState("loading");
    try {
      const response = await fetch(
        `${endpoint.baseUrl}/threads/${encodeURIComponent(
          threadId,
        )}/artifacts/${encodeURIComponent(component.artifact_id)}`,
        { headers: endpoint.headers ?? {} },
      );
      if (!response.ok) {
        throw new Error(await response.text());
      }
      const blobUrl = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = blobUrl;
      link.download = component.artifact_id;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(blobUrl), 30_000);
      setState("idle");
    } catch {
      setState("error");
    }
  };

  return (
    <button
      className="genUIArtifact"
      type="button"
      disabled={disabled || state === "loading"}
      onClick={() => void download()}
    >
      {state === "loading"
        ? "Loading artifact…"
        : state === "error"
          ? "Artifact unavailable — retry"
          : component.label ?? component.artifact_id}
    </button>
  );
}

export function PresentUI({
  request,
  endpoint,
  disabled,
  onSubmit,
}: {
  request: PresentUIRequest;
  endpoint: AgentConnection;
  disabled: boolean;
  onSubmit: (result: PresentUIResult) => void;
}) {
  return (
    <section className="genUI" aria-label={request.args.title ?? "Interactive UI"}>
      {request.args.title ? <h3>{request.args.title}</h3> : null}
      <div className="genUIComponents">
        {request.args.components.map((component, index) => {
          const key = `${component.type}-${index}`;
          switch (component.type) {
            case "text":
              return (
                <p className="genUIText" key={key}>
                  {component.text}
                </p>
              );
            case "markdown":
              return (
                <SafeMarkdown key={key}>{component.markdown}</SafeMarkdown>
              );
            case "card":
              return (
                <article className="genUICard" data-tone={component.tone} key={key}>
                  <h4>{component.title}</h4>
                  {component.body ? (
                    component.body_format === "markdown" ? (
                      <SafeMarkdown>{component.body}</SafeMarkdown>
                    ) : (
                      <p>{component.body}</p>
                    )
                  ) : null}
                </article>
              );
            case "table":
              return (
                <div className="genUITableWrap" key={key}>
                  <table className="genUITable">
                    <thead>
                      <tr>
                        {component.columns.map((column) => (
                          <th key={column.key}>{column.label}</th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {component.rows.map((row, rowIndex) => (
                        <tr key={rowIndex}>
                          {component.columns.map((column) => (
                            <td key={column.key}>{String(row[column.key] ?? "")}</td>
                          ))}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              );
            case "form":
              return (
                <PresentForm
                  key={key}
                  request={request}
                  component={component}
                  disabled={disabled}
                  onSubmit={onSubmit}
                />
              );
            case "action":
              return (
                <button
                  className={`genUIAction ${component.style}`}
                  type="button"
                  disabled={disabled}
                  key={key}
                  onClick={() =>
                    onSubmit({ kind: "action", action_id: component.action_id })
                  }
                >
                  {component.label}
                </button>
              );
            case "artifact":
              return (
                <PresentArtifact
                  endpoint={endpoint}
                  threadId={request.threadId}
                  component={component}
                  disabled={disabled}
                  key={key}
                />
              );
          }
        })}
      </div>
    </section>
  );
}
