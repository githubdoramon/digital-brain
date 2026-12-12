import { getServerSession } from "next-auth";
import { NextRequest, NextResponse } from "next/server";
import { authOptions } from "@/app/api/auth/[...nextauth]/route";
import { getOAuthCallbackUrl, getPublicAppUrl } from "@/lib/oauth-callback-url";
import { getMicrosoftOAuthConfig, isValidOAuthState } from "@/app/api/microsoft-calendar/oauth";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";
const scope = "openid profile email offline_access User.Read Chat.Read Team.ReadBasic.All Channel.ReadBasic.All ChannelMessage.Read.All Files.Read.All";

export async function GET(request: NextRequest) {
  const redirect = (error?: string) => {
    const response = NextResponse.redirect(new URL(`/system/messengers?provider=teams${error ? `&error=${error}` : ""}`, getPublicAppUrl(request.url).origin));
    response.cookies.set("teams_oauth_state", "", { path: "/api/teams", maxAge: 0 });
    return response;
  };
  const session = await getServerSession(authOptions);
  if (!session?.googleSubject || !session.idToken) return redirect("sign_in_required");
  const code = request.nextUrl.searchParams.get("code") || "";
  if (!code || !isValidOAuthState(request.nextUrl.searchParams.get("state") || "", request.cookies.get("teams_oauth_state")?.value || "", session.googleSubject)) return redirect("authorization_failed");
  try {
    const config = getMicrosoftOAuthConfig();
    const tokenResponse = await fetch("https://login.microsoftonline.com/organizations/oauth2/v2.0/token", {
      method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" }, cache: "no-store",
      body: new URLSearchParams({ client_id: config.clientId, client_secret: config.clientSecret,
        grant_type: "authorization_code", code, scope,
        redirect_uri: getOAuthCallbackUrl(request.url, "/api/teams/callback") }),
    });
    const tokens = await tokenResponse.json();
    if (!tokenResponse.ok || !tokens.access_token || !tokens.refresh_token || !tokens.id_token) return redirect("token_exchange_failed");
    const identity = JSON.parse(Buffer.from(tokens.id_token.split(".")[1], "base64url").toString("utf8"));
    if (!identity.tid) return redirect("account_check_failed");
    const profileResponse = await fetch("https://graph.microsoft.com/v1.0/me?$select=id,mail,userPrincipalName", {
      headers: { Authorization: `Bearer ${tokens.access_token}` }, cache: "no-store" });
    if (!profileResponse.ok) return redirect("account_check_failed");
    const profile = await profileResponse.json();
    if (!profile.id || !(profile.mail || profile.userPrincipalName)) return redirect("account_check_failed");
    const saved = await fetch(new URL("/messaging/teams/connection", process.env.BACKEND_API_BASE ?? "http://localhost:8000"), {
      method: "POST", headers: { Authorization: `Bearer ${session.idToken}`, "Content-Type": "application/json" }, cache: "no-store",
      body: JSON.stringify({ tenant_id: identity.tid, user_id: profile.id, email: profile.mail || profile.userPrincipalName, refresh_token: tokens.refresh_token }),
    });
    return redirect(saved.ok ? undefined : "connection_save_failed");
  } catch {
    return redirect("connection_failed");
  }
}
