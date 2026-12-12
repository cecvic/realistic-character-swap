import { apiAccess } from "../../../lib/http.ts";
import { swapBackendEnabled, swapQueue } from "../../../lib/swapBackend.ts";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  const denied = apiAccess(request);
  if (denied) return denied;
  if (!swapBackendEnabled()) return Response.json({ enabled: false });
  return swapQueue();
}

export async function POST(request: Request) {
  const denied = apiAccess(request);
  if (denied) return denied;
  if (!swapBackendEnabled()) return Response.json({ error: "Swap queue disabled." }, { status: 404 });
  const body = await request.json().catch(() => null);
  if (!body || !["group", "pause", "resume", "first", "cancel", "retry"].includes(body.action) ||
      (!["group", "pause", "resume"].includes(body.action) && !/^[0-9a-f]{12}$/.test(body.id))) {
    return Response.json({ error: "Invalid queue action." }, { status: 400 });
  }
  return swapQueue({ action: body.action, id: body.id });
}
