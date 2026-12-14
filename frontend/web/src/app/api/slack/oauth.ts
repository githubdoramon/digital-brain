import { createHash } from "node:crypto";
import { NextRequest, NextResponse } from "next/server";
import { getPublicAppUrl } from "@/lib/oauth-callback-url";

export const SLACK_STATE_COOKIE = "slack_oauth_state";
export const SLACK_COOKIE_PATH = "/api/slack";

export function ownerState(state: string, owner: string) {
  return createHash("sha256").update(state).update("\0").update(owner).digest("base64url");
}

export function slackBackend(path: string) {
  return new URL(`/messaging/slack/${path}`, process.env.BACKEND_API_BASE ?? "http://localhost:8000");
}

export function slackRedirect(request: NextRequest, error = false) {
  const url = new URL("/system/messengers?provider=slack", getPublicAppUrl(request.url).origin);
  if (error) url.searchParams.set("error", "authorization_failed");
  const response = NextResponse.redirect(url);
  response.cookies.set(SLACK_STATE_COOKIE, "", { path: SLACK_COOKIE_PATH, maxAge: 0 });
  return response;
}
