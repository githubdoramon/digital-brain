import { getServerSession } from "next-auth";
import { NextRequest, NextResponse } from "next/server";
import { authOptions } from "@/app/api/auth/[...nextauth]/route";
import { getOAuthCallbackUrl } from "@/lib/oauth-callback-url";
import { createOAuthState, getMicrosoftOAuthConfig } from "@/app/api/microsoft-calendar/oauth";

const scopes = "openid profile email offline_access User.Read Chat.Read Team.ReadBasic.All Channel.ReadBasic.All ChannelMessage.Read.All Files.Read.All";
export const dynamic = "force-dynamic";

export async function GET(request: NextRequest) {
  const session = await getServerSession(authOptions);
  if (!session?.googleSubject) return NextResponse.redirect(new URL("/auth/signin", request.url));
  try {
    const { clientId } = getMicrosoftOAuthConfig();
    const state = createOAuthState(session.googleSubject);
    const url = new URL("https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize");
    url.search = new URLSearchParams({ client_id: clientId, response_type: "code", response_mode: "query",
      redirect_uri: getOAuthCallbackUrl(request.url, "/api/teams/callback"), scope: scopes,
      prompt: "select_account", state }).toString();
    const response = NextResponse.redirect(url);
    response.cookies.set("teams_oauth_state", state, { httpOnly: true, sameSite: "lax", path: "/api/teams",
      secure: request.nextUrl.protocol === "https:" || process.env.NODE_ENV === "production", maxAge: 600 });
    return response;
  } catch {
    return NextResponse.redirect(new URL("/system/messengers?provider=teams&error=oauth_config", request.url));
  }
}
