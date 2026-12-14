import { getServerSession } from "next-auth";
import { NextRequest, NextResponse } from "next/server";
import { authOptions } from "@/app/api/auth/[...nextauth]/route";
import { createOAuthState } from "@/lib/oauth-state";
import { getOAuthCallbackUrl } from "@/lib/oauth-callback-url";
import { ownerState, SLACK_COOKIE_PATH, SLACK_STATE_COOKIE, slackBackend, slackRedirect } from "../oauth";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

export async function GET(request: NextRequest) {
  const session = await getServerSession(authOptions);
  if (!session?.user?.email || !session.idToken) {
    return NextResponse.redirect(new URL("/auth/signin", request.url));
  }
  try {
    const configResponse = await fetch(slackBackend("oauth"), {
      headers: { Authorization: `Bearer ${session.idToken}` },
      cache: "no-store",
      signal: AbortSignal.timeout(5000),
    });
    if (!configResponse.ok) return slackRedirect(request, true);
    const config = await configResponse.json();
    if (config.redirect_uri !== getOAuthCallbackUrl(request.url, "/api/slack/callback")) {
      return slackRedirect(request, true);
    }
    const state = createOAuthState();
    const url = new URL("https://slack.com/oauth/v2/authorize");
    url.search = new URLSearchParams({
      client_id: config.client_id,
      team: config.workspace_id,
      user_scope: config.user_scope,
      redirect_uri: config.redirect_uri,
      state,
    }).toString();
    const response = NextResponse.redirect(url);
    response.cookies.set(SLACK_STATE_COOKIE, `${state}.${ownerState(state, session.user.email)}`, {
      httpOnly: true, secure: true, sameSite: "lax", path: SLACK_COOKIE_PATH, maxAge: 600,
    });
    return response;
  } catch {
    return slackRedirect(request, true);
  }
}
