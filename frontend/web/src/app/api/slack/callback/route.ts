import { getServerSession } from "next-auth";
import { NextRequest } from "next/server";
import { authOptions } from "@/app/api/auth/[...nextauth]/route";
import { isValidOAuthState } from "@/lib/oauth-state";
import { ownerState, SLACK_STATE_COOKIE, slackBackend, slackRedirect } from "../oauth";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

export async function GET(request: NextRequest) {
  const session = await getServerSession(authOptions);
  const state = request.nextUrl.searchParams.get("state");
  const code = request.nextUrl.searchParams.get("code");
  const cookie = request.cookies.get(SLACK_STATE_COOKIE)?.value || "";
  const split = cookie.lastIndexOf(".");
  const cookieState = split > 0 ? cookie.slice(0, split) : "";
  const binding = split > 0 ? cookie.slice(split + 1) : "";
  if (!session?.user?.email || !session.idToken || !code || !state ||
      binding !== ownerState(state, session.user.email) || !isValidOAuthState(state, cookieState)) {
    return slackRedirect(request, true);
  }
  try {
    const response = await fetch(slackBackend("connection"), {
      method: "POST",
      headers: { Authorization: `Bearer ${session.idToken}`, "Content-Type": "application/json" },
      body: JSON.stringify({ code }),
      cache: "no-store",
      signal: AbortSignal.timeout(28000),
    });
    return slackRedirect(request, !response.ok);
  } catch {
    return slackRedirect(request, true);
  }
}
