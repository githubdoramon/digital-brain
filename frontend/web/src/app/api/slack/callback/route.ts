import { getServerSession } from "next-auth";
import { NextRequest } from "next/server";
import { authOptions } from "@/app/api/auth/[...nextauth]/route";
import { isValidOAuthState } from "@/lib/oauth-state";
import { isSlackWorkspaceId, ownerState, slackBackend, slackRedirect, slackStateCookie } from "../oauth";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

export async function GET(request: NextRequest) {
  const session = await getServerSession(authOptions);
  const state = request.nextUrl.searchParams.get("state");
  const code = request.nextUrl.searchParams.get("code");
  const separator = state?.indexOf(".") ?? -1;
  const workspaceId = state && separator > 0 ? state.slice(0, separator) : null;
  if (!state || !isSlackWorkspaceId(workspaceId)) return slackRedirect(request, true);
  const signedState = state.slice(separator + 1);
  const cookie = request.cookies.get(slackStateCookie(workspaceId))?.value || "";
  const split = cookie.lastIndexOf(".");
  const cookieState = split > 0 ? cookie.slice(0, split) : "";
  const binding = split > 0 ? cookie.slice(split + 1) : "";
  if (!session?.user?.email || !session.idToken || !code ||
      binding !== ownerState(state, session.user.email) || !isValidOAuthState(signedState, cookieState)) {
    return slackRedirect(request, true, workspaceId);
  }
  try {
    const response = await fetch(slackBackend("connection"), {
      method: "POST",
      headers: { Authorization: `Bearer ${session.idToken}`, "Content-Type": "application/json" },
      body: JSON.stringify({ code, workspace_id: workspaceId }),
      cache: "no-store",
      signal: AbortSignal.timeout(28000),
    });
    return slackRedirect(request, !response.ok, workspaceId);
  } catch {
    return slackRedirect(request, true, workspaceId);
  }
}
