import { createHash } from "node:crypto";
import { NextRequest, NextResponse } from "next/server";
import { getPublicAppUrl } from "@/lib/oauth-callback-url";

export const SLACK_COOKIE_PATH = "/api/slack";

export function isSlackWorkspaceId(value: string | null): value is string {
  return typeof value === "string" && /^T[A-Z0-9]{1,39}$/.test(value);
}

export function slackStateCookie(workspaceId: string) {
  return `slack_oauth_state_${workspaceId}`;
}

export function ownerState(state: string, owner: string) {
  return createHash("sha256").update(state).update("\0").update(owner).digest("base64url");
}

export function slackBackend(path: string) {
  return new URL(`/messaging/slack/${path}`, process.env.BACKEND_API_BASE ?? "http://localhost:8000");
}

export function slackRedirect(request: NextRequest, error = false, workspaceId?: string) {
  const url = new URL("/system/messengers?provider=slack", getPublicAppUrl(request.url).origin);
  if (error) url.searchParams.set("error", "authorization_failed");
  if (workspaceId) url.searchParams.set("workspace_id", workspaceId);
  const response = NextResponse.redirect(url);
  if (workspaceId) response.cookies.set(slackStateCookie(workspaceId), "", { path: SLACK_COOKIE_PATH, maxAge: 0 });
  return response;
}
