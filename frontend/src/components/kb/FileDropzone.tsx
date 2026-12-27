"use client";

import React, { useRef, useState } from "react";
import { CloudUpload, FileText, X } from "lucide-react";
import { cn } from "@/lib/utils";

export const KB_UPLOAD_ACCEPT =
  ".pdf,.docx,.pptx,.xlsx,.csv,.tsv,.html,.htm,.md,.markdown,.txt,.json";
export const KB_UPLOAD_MAX_MB = 15;

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

interface FileDropzoneProps {
  file: File | null;
  onChange: (file: File | null) => void;
  disabled?: boolean;
  error?: string | null;
}

/** Click-or-drop file picker for knowledge uploads. */
export function FileDropzone({ file, onChange, disabled, error }: FileDropzoneProps) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);

  const pick = (f: File | undefined | null) => {
    if (f) onChange(f);
  };

  if (file) {
    return (
      <div className="flex items-center gap-3 rounded-[8px] border border-[var(--border-hairline)] px-3 py-2.5">
        <FileText className="h-4 w-4 shrink-0 text-[var(--ink-muted)]" />
        <div className="min-w-0 flex-1">
          <p className="truncate text-[13px] font-medium text-[var(--ink-primary)]">
            {file.name}
          </p>
          <p className="text-[11.5px] tabular-nums text-[var(--ink-muted)]">
            {formatSize(file.size)}
          </p>
        </div>
        <button
          type="button"
          aria-label="Remove file"
          disabled={disabled}
          onClick={() => onChange(null)}
          className="rounded-[5px] p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-hover)] hover:text-[var(--ink-primary)] cursor-pointer disabled:opacity-50"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>
    );
  }

  return (
    <div>
      <button
        type="button"
        disabled={disabled}
        onClick={() => inputRef.current?.click()}
        onDragOver={(e) => {
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragging(false);
          pick(e.dataTransfer.files?.[0]);
        }}
        className={cn(
          "flex w-full flex-col items-center justify-center gap-1.5 rounded-[8px] border border-dashed px-4 py-8 text-center transition-colors cursor-pointer",
          dragging
            ? "border-[var(--accent)] bg-[var(--bg-hover)]"
            : "border-[var(--border-strong,var(--border-hairline))] hover:bg-[var(--bg-hover)]"
        )}
      >
        <CloudUpload className="h-5 w-5 text-[var(--ink-muted)]" />
        <span className="text-[13px] font-medium text-[var(--ink-primary)]">
          Drop a file here, or click to browse
        </span>
        <span className="text-[11.5px] text-[var(--ink-muted)]">
          PDF, Word, PowerPoint, Excel, CSV, HTML, Markdown or text · up to{" "}
          {KB_UPLOAD_MAX_MB} MB
        </span>
      </button>
      <input
        ref={inputRef}
        type="file"
        accept={KB_UPLOAD_ACCEPT}
        className="hidden"
        onChange={(e) => {
          pick(e.target.files?.[0]);
          e.target.value = "";
        }}
      />
      {error ? (
        <p className="mt-1.5 text-[12px] text-[var(--danger,#d93025)]">{error}</p>
      ) : null}
    </div>
  );
}
