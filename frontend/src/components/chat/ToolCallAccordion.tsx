"use client";

import React, { useState } from "react";
import {
  AlertCircle,
  Check,
  ChevronDown,
  ChevronRight,
  Loader2,
  Plug,
  Wrench,
} from "lucide-react";
import type { ToolCallOut } from "@/lib/types";
import { cn } from "@/lib/utils";

function formatToolLabel(name: string, running = false): string {
  const labels: Record<string, [string, string]> = {
    search_knowledge_base: ["Searching Knowledge Base", "Searched Knowledge Base"],
    get_kb_document: ["Reading Knowledge Base doc", "Read Knowledge Base doc"],
    search_memories: ["Checking memory", "Checked memory"],
    save_user_memory: ["Saving memory", "Saved memory"],
    save_global_memory: ["Saving memory", "Saved memory"],
    update_memory: ["Updating memory", "Updated memory"],
    delete_memory: ["Forgetting memory", "Forgot memory"],
    generate_image: ["Generating image", "Generated image"],
    render_html_artifact: ["Rendering visual", "Rendered visual"],
    list_google_docs: ["Listing Google Docs", "Listed Google Docs"],
    read_google_doc: ["Reading Google Doc", "Read Google Doc"],
    export_to_google_doc: ["Exporting Google Doc", "Exported Google Doc"],
    append_google_doc: ["Appending Google Doc", "Appended Google Doc"],
    update_google_doc: ["Updating Google Doc", "Updated Google Doc"],
    list_google_sheets: ["Listing Google Sheets", "Listed Google Sheets"],
    read_google_sheet: ["Reading Google Sheet", "Read Google Sheet"],
    create_google_sheet: ["Creating Google Sheet", "Created Google Sheet"],
    append_google_sheet_rows: ["Appending sheet rows", "Appended sheet rows"],
    update_google_sheet_values: ["Updating sheet cells", "Updated sheet cells"],
    manage_google_sheet_tabs: ["Managing sheet tabs", "Managed sheet tabs"],
    batch_update_google_sheet_values: ["Batch updating sheet", "Batch updated sheet"],
    clear_google_sheet_range: ["Clearing sheet range", "Cleared sheet range"],
    format_google_sheet: ["Formatting Google Sheet", "Formatted Google Sheet"],
    sort_google_sheet_range: ["Sorting sheet range", "Sorted sheet range"],
    find_replace_google_sheet: ["Find & replace in Sheet", "Replaced in Sheet"],
    modify_google_sheet_dimension: ["Updating rows/columns", "Updated rows/columns"],
    add_google_sheet_chart: ["Adding sheet chart", "Added sheet chart"],
    add_google_sheet_dropdown: ["Adding sheet dropdowns", "Added sheet dropdowns"],
    list_google_slides: ["Listing Google Slides", "Listed Google Slides"],
    read_google_presentation: ["Reading Google Slides", "Read Google Slides"],
    create_google_presentation: ["Creating Google Slides", "Created Google Slides"],
    add_google_slide: ["Adding Google Slide", "Added Google Slide"],
  };
  const pair = labels[name];
  if (pair) return running ? pair[0] : pair[1];
  return name;
}

function formatArgSummary(args: Record<string, unknown> | undefined): string {
  if (!args || typeof args !== "object") return "";
  for (const key of ["title", "query", "range_a1", "action", "chart_type", "tab", "new_title", "find", "id_or_slug", "file_id", "spreadsheet_id"]) {
    const v = args[key];
    if (typeof v === "string" && v.trim()) {
      const clean = v.trim();
      return clean.length > 44 ? `${clean.slice(0, 44)}…` : clean;
    }
  }
  return "";
}

function formatJsonPreview(val: unknown): string {
  if (val === undefined || val === null) return "";
  if (typeof val === "string") {
    return val.length > 600 ? `${val.slice(0, 600)}…` : val;
  }
  try {
    const str = JSON.stringify(val, null, 2);
    return str.length > 800 ? `${str.slice(0, 800)}\n…` : str;
  } catch {
    return String(val);
  }
}

export function ToolCallAccordion({
  toolCalls,
  defaultExpanded = false,
  isStreaming = false,
}: {
  toolCalls: ToolCallOut[];
  defaultExpanded?: boolean;
  isStreaming?: boolean;
}) {
  const [userExpanded, setUserExpanded] = useState<boolean | null>(null);
  const [openToolIds, setOpenToolIds] = useState<Record<string, boolean>>({});

  if (!toolCalls || toolCalls.length === 0) return null;

  const isRunning = toolCalls.some((t) => t.status === "running");
  const hasError = toolCalls.some((t) => t.status === "error");
  const totalMs = toolCalls.reduce((sum, t) => sum + (t.duration_ms || 0), 0);
  const expanded =
    userExpanded !== null
      ? userExpanded
      : isRunning || isStreaming
        ? true
        : defaultExpanded;

  const toggleItem = (id: string) => {
    setOpenToolIds((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  const activeCall = toolCalls.find((t) => t.status === "running");

  return (
    <div className="mb-2.5">
      {/* Compact Collapsible Status Line */}
      <button
        type="button"
        onClick={() => setUserExpanded(!expanded)}
        className="inline-flex items-center gap-1.5 rounded-[6px] py-1 pr-2 text-[12.5px] text-[var(--ink-secondary)] transition-colors hover:text-[var(--ink-primary)] cursor-pointer"
      >
        {isRunning ? (
          <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-[var(--accent)]" />
        ) : hasError ? (
          <AlertCircle className="h-3.5 w-3.5 shrink-0 text-[var(--status-danger)]" />
        ) : (
          <Check className="h-3.5 w-3.5 shrink-0 text-[var(--status-success)]" />
        )}
        <span className="font-medium">
          {isRunning && activeCall
            ? `${formatToolLabel(activeCall.name, true)}...`
            : `Used ${toolCalls.length} ${toolCalls.length === 1 ? "tool" : "tools"}`}
        </span>
        {!isRunning && totalMs > 0 && (
          <span className="font-mono text-[11.5px] tabular-nums text-[var(--ink-muted)]">
            {totalMs >= 1000 ? `${(totalMs / 1000).toFixed(1)}s` : `${totalMs}ms`}
          </span>
        )}
        {expanded ? (
          <ChevronDown className="h-3.5 w-3.5 text-[var(--ink-muted)]" />
        ) : (
          <ChevronRight className="h-3.5 w-3.5 text-[var(--ink-muted)]" />
        )}
      </button>

      {/* Indented Hairline Trace */}
      {expanded && (
        <div className="mt-1 ml-1.5 border-l border-[var(--border-hairline)] pl-3.5 space-y-1.5">
          {toolCalls.map((tc, idx) => {
            const key = tc.id || `${tc.name}-${idx}`;
            const isMcp = tc.source?.startsWith("mcp:");
            const mcpServerName = isMcp ? tc.source.slice(4) : null;
            const detailOpen = Boolean(openToolIds[key]);
            const argSummary = formatArgSummary(tc.args);

            return (
              <div key={key} className="py-0.5">
                <button
                  type="button"
                  onClick={() => toggleItem(key)}
                  className="flex w-full items-center justify-between gap-2 text-left text-[12px] cursor-pointer group"
                >
                  <div className="flex items-center gap-2 min-w-0">
                    {tc.status === "running" ? (
                      <Loader2 className="h-3 w-3 shrink-0 animate-spin text-[var(--accent)]" />
                    ) : isMcp ? (
                      <Plug className="h-3 w-3 shrink-0 text-[var(--ink-muted)]" />
                    ) : (
                      <Wrench className="h-3 w-3 shrink-0 text-[var(--ink-muted)]" />
                    )}
                    <span className="font-mono text-[12px] text-[var(--ink-primary)] truncate">
                      {formatToolLabel(tc.name, tc.status === "running")}
                    </span>
                    {argSummary && (
                      <span className="truncate text-[11.5px] text-[var(--ink-muted)]">
                        {argSummary}
                      </span>
                    )}
                    {mcpServerName && (
                      <span className="text-[11.5px] text-[var(--ink-muted)] truncate">
                        {mcpServerName}
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-2 shrink-0">
                    {tc.duration_ms !== undefined && (
                      <span className="font-mono text-[11px] tabular-nums text-[var(--ink-muted)]">
                        {tc.duration_ms}ms
                      </span>
                    )}
                    <span
                      className={cn(
                        "h-1.5 w-1.5 rounded-full",
                        tc.status === "running" &&
                          "bg-[var(--ink-muted)] animate-pulse",
                        tc.status === "ok" && "bg-[var(--status-success)]",
                        tc.status === "error" && "bg-[var(--status-danger)]"
                      )}
                    />
                    {detailOpen ? (
                      <ChevronDown className="h-3 w-3 text-[var(--ink-muted)]" />
                    ) : (
                      <ChevronRight className="h-3 w-3 text-[var(--ink-muted)]" />
                    )}
                  </div>
                </button>

                {detailOpen && (
                  <div className="mt-2 grid gap-3 sm:grid-cols-2 rounded-[7px] bg-[var(--bg-hover)] p-2.5">
                    <div className="min-w-0">
                      <div className="mb-1 text-[11.5px] font-medium text-[var(--ink-muted)]">
                        Input
                      </div>
                      <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-words font-mono text-[11.5px] leading-relaxed text-[var(--ink-secondary)]">
                        {formatJsonPreview(tc.args) || "{}"}
                      </pre>
                    </div>
                    <div className="min-w-0">
                      <div className="mb-1 text-[11.5px] font-medium text-[var(--ink-muted)]">
                        Output
                      </div>
                      <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-words font-mono text-[11.5px] leading-relaxed text-[var(--ink-secondary)]">
                        {tc.status === "running"
                          ? "Running..."
                          : formatJsonPreview(tc.result) || "(empty)"}
                      </pre>
                    </div>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
