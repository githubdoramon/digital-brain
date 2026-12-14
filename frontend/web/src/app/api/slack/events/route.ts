import { NextRequest, NextResponse } from "next/server";
import { slackBackend } from "../oauth";

const MAX_BODY_BYTES = 512 * 1024;

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function POST(request: NextRequest) {
  const signature = request.headers.get("x-slack-signature");
  const timestamp = request.headers.get("x-slack-request-timestamp");
  if (!signature || !timestamp) return new NextResponse(null, { status: 401 });
  const reader = request.body?.getReader();
  if (!reader) return new NextResponse(null, { status: 400 });
  const chunks: Uint8Array[] = [];
  let size = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > MAX_BODY_BYTES) {
        await reader.cancel();
        return new NextResponse(null, { status: 413 });
      }
      chunks.push(value);
    }
    const upstream = await fetch(slackBackend("events"), {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Slack-Signature": signature,
        "X-Slack-Request-Timestamp": timestamp,
      },
      body: new Uint8Array(Buffer.concat(chunks, size)),
      cache: "no-store",
      signal: AbortSignal.timeout(2400),
    });
    return new NextResponse(await upstream.text(), {
      status: upstream.status,
      headers: { "Content-Type": upstream.headers.get("content-type") || "text/plain" },
    });
  } catch {
    return new NextResponse(null, { status: 503 });
  }
}
