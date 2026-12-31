import { NextRequest } from "next/server";
import { getServerSession } from "next-auth";
import { authOptions } from "../../auth/[...nextauth]/route";
import { ProxyFetchInit } from "@/types/proxy";

const ORCHESTRATOR_BASE = process.env.BACKEND_API_BASE ?? "http://localhost:8000";

const ALLOWED_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"];

async function buildAuthorizationHeader(request: NextRequest): Promise<{
  header?: string;
  source: "request" | "session" | "missing";
}> {
  const existing = request.headers.get("authorization");
  if (existing) {
    return { header: existing, source: "request" };
  }

  const session = await getServerSession(authOptions);
  const idToken = session?.idToken;
  return idToken
    ? { header: `Bearer ${idToken}`, source: "session" }
    : { source: "missing" };
}

export async function handler(
  request: NextRequest,
  context: { params: Promise<{ path?: string[] }> }
) {
  if (!ALLOWED_METHODS.includes(request.method)) {
    return new Response("Method Not Allowed", { status: 405 });
  }

  const { path = [] } = await context.params;
  const targetPath = path.join("/");
  const privateTrial = path[0] === "proactive" || path[0] === "feedback";
  const url = new URL(`${ORCHESTRATOR_BASE}/${targetPath}`);

  request.nextUrl.searchParams.forEach((value, key) => {
    url.searchParams.append(key, value);
  });

  const headers = new Headers(request.headers);
  headers.delete("host");

  const snapshotStartedAt = performance.now();
  const snapshotId = request.method === "POST" && targetPath === "mobile/intelligence/top-of-mind"
    ? crypto.randomUUID()
    : null;
  if (snapshotId) {
    headers.set("x-brain-snapshot-id", snapshotId);
    console.info("[top_of_mind proxy] Request started", { request_id: snapshotId });
  }

  const auth = await buildAuthorizationHeader(request);
  const authMs = Math.round(performance.now() - snapshotStartedAt);
  if (auth.header) {
    headers.set("authorization", auth.header);
  } else {
    headers.delete("authorization");
  }

  console.info("[orchestrator-proxy] request", {
    method: request.method,
    path: privateTrial ? path[0] : targetPath,
    ...(snapshotId ? { request_id: snapshotId, auth_ms: authMs } : privateTrial ? {} : { url: url.toString() }),
    auth_source: auth.source,
    has_authorization: !!auth.header,
  });

  const init: ProxyFetchInit = {
    method: request.method,
    headers,
    body: ["GET", "HEAD"].includes(request.method) ? undefined : request.body,
    duplex: "half",
  };

  try {
    const backendResponse = await fetch(url, init);
    const responseHeaders = new Headers(backendResponse.headers);
    responseHeaders.delete("content-encoding");
    responseHeaders.delete("transfer-encoding");
    if (snapshotId) responseHeaders.set("x-brain-snapshot-id", snapshotId);

    console.info("[orchestrator-proxy] response", {
      method: request.method,
      path: privateTrial ? path[0] : targetPath,
      status: backendResponse.status,
      ok: backendResponse.ok,
      ...(snapshotId ? { request_id: snapshotId, duration_ms: Math.round(performance.now() - snapshotStartedAt) } : {}),
    });

    return new Response(backendResponse.body, {
      status: backendResponse.status,
      statusText: backendResponse.statusText,
      headers: responseHeaders,
    });
  } catch (error) {
    if (snapshotId) {
      console.error("[top_of_mind proxy] Upstream request failed", {
        request_id: snapshotId,
        error_type: error instanceof Error ? error.name : typeof error,
        duration_ms: Math.round(performance.now() - snapshotStartedAt),
      });
    } else if (!privateTrial) {
      console.error("Orchestrator proxy error", error);
    }
    return new Response(
      JSON.stringify({
        detail: "Failed to reach orchestrator service",
      }),
      {
        status: 502,
        headers: {
          "content-type": "application/json",
          ...(snapshotId ? { "x-brain-snapshot-id": snapshotId } : {}),
        },
      }
    );
  }
}

export { handler as GET, handler as POST, handler as PUT, handler as PATCH, handler as DELETE, handler as OPTIONS };
