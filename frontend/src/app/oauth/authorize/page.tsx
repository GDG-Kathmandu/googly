"use client";

import React, { Suspense, useEffect, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { AlertCircle, Check, Loader2, ShieldCheck } from "lucide-react";
import { api, ApiError } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import type { OAuthAuthorizeInfoOut } from "@/lib/types";
import { BrandMark, Button } from "@/components/ui";

function OAuthAuthorizeInner() {
  const { user, loading: authLoading } = useAuth();
  const router = useRouter();
  const searchParams = useSearchParams();

  const clientId = searchParams.get("client_id") || "";
  const redirectUri = searchParams.get("redirect_uri") || "";
  const scope = searchParams.get("scope");
  const state = searchParams.get("state");
  const codeChallenge = searchParams.get("code_challenge");
  const codeChallengeMethod = searchParams.get("code_challenge_method");
  const resource = searchParams.get("resource");

  const [info, setInfo] = useState<OAuthAuthorizeInfoOut | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loadingInfo, setLoadingInfo] = useState(true);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (authLoading) return;
    if (!user) {
      const next =
        typeof window !== "undefined"
          ? `${window.location.pathname}${window.location.search}`
          : "/oauth/authorize";
      router.replace(`/login?next=${encodeURIComponent(next)}`);
      return;
    }

    if (!clientId || !redirectUri) {
      setError("Missing OAuth client_id or redirect_uri.");
      setLoadingInfo(false);
      return;
    }

    let cancelled = false;
    setLoadingInfo(true);
    api.mcp
      .getOAuthAuthorizeInfo({
        client_id: clientId,
        redirect_uri: redirectUri,
        scope,
      })
      .then((res) => {
        if (!cancelled) setInfo(res);
      })
      .catch((err) => {
        if (!cancelled) {
          setError(
            err instanceof ApiError
              ? err.detail
              : "Could not load OAuth authorization details."
          );
        }
      })
      .finally(() => {
        if (!cancelled) setLoadingInfo(false);
      });

    return () => {
      cancelled = true;
    };
  }, [authLoading, user, router, clientId, redirectUri, scope]);

  const handleDecision = async (approve: boolean) => {
    setSubmitting(true);
    setError(null);
    try {
      const res = await api.mcp.submitOAuthDecision({
        approve,
        client_id: clientId,
        redirect_uri: redirectUri,
        scope,
        state,
        code_challenge: codeChallenge,
        code_challenge_method: codeChallengeMethod,
        resource,
      });
      window.location.assign(res.redirect_to);
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.detail
          : "Authorization failed. Please try again."
      );
      setSubmitting(false);
    }
  };

  let redirectHost = redirectUri;
  try {
    redirectHost = new URL(redirectUri).host || redirectUri;
  } catch {
    // keep raw string
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-[var(--bg-canvas)] px-4 py-12">
      <div className="w-full max-w-[420px] rounded-[12px] border border-[var(--border-hairline)] bg-[var(--bg-surface)] p-6 space-y-5">
        <div className="flex items-center gap-2.5">
          <BrandMark size="md" />
          <div>
            <h1 className="text-[16px] font-semibold text-[var(--ink-primary)]">
              Connect to Googly MCP
            </h1>
            <p className="text-[12px] text-[var(--ink-muted)]">
              OAuth 2.1 authorization
            </p>
          </div>
        </div>

        {authLoading || loadingInfo ? (
          <div className="flex items-center justify-center py-10 gap-2 text-[13px] text-[var(--ink-secondary)]">
            <Loader2 className="h-4 w-4 animate-spin text-[var(--ink-muted)]" />
            <span>Verifying request...</span>
          </div>
        ) : error ? (
          <div className="flex items-start gap-2.5 rounded-[8px] border border-[var(--danger-border)] bg-[var(--danger-tint)] p-3.5 text-[13px] text-[var(--status-danger)]">
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
            <span>{error}</span>
          </div>
        ) : info ? (
          <>
            <div className="rounded-[8px] bg-[var(--bg-hover)] p-3.5 space-y-1.5">
              <div className="flex items-center gap-2 text-[13.5px] font-medium text-[var(--ink-primary)]">
                <ShieldCheck className="h-4 w-4 shrink-0 text-[var(--accent)]" />
                <span>{info.client_name}</span>
              </div>
              <p className="text-[12px] text-[var(--ink-secondary)]">
                Signed in as{" "}
                <strong className="font-medium text-[var(--ink-primary)]">
                  {info.user_email}
                </strong>
                . Callback target:{" "}
                <code className="font-mono text-[11.5px]">{redirectHost}</code>
              </p>
            </div>

            <div className="space-y-2">
              <div className="text-[12.5px] font-medium text-[var(--ink-primary)]">
                Requested permissions ({info.scopes.length})
              </div>
              <div className="grid grid-cols-2 gap-1.5">
                {info.scopes.map((sc) => (
                  <div
                    key={sc}
                    className="flex items-center gap-1.5 rounded-[6px] border border-[var(--border-hairline)] px-2.5 py-1.5 font-mono text-[11.5px] text-[var(--ink-secondary)]"
                  >
                    <Check className="h-3 w-3 shrink-0 text-[var(--status-success)]" />
                    <span className="truncate">{sc}</span>
                  </div>
                ))}
              </div>
            </div>

            <div className="flex items-center justify-end gap-2 pt-2">
              <Button
                variant="ghost"
                size="sm"
                disabled={submitting}
                onClick={() => void handleDecision(false)}
              >
                Deny
              </Button>
              <Button
                variant="primary"
                size="sm"
                loading={submitting}
                onClick={() => void handleDecision(true)}
              >
                Allow access
              </Button>
            </div>
          </>
        ) : null}
      </div>
    </div>
  );
}

export default function OAuthAuthorizePage() {
  return (
    <Suspense
      fallback={
        <div className="flex min-h-screen items-center justify-center bg-[var(--bg-canvas)] text-[13px] text-[var(--ink-muted)]">
          Loading authorization...
        </div>
      }
    >
      <OAuthAuthorizeInner />
    </Suspense>
  );
}
