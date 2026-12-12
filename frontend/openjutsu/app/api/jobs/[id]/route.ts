import { apiAccess, HttpError } from "../../../../lib/http.ts";
import { NextResponse } from "next/server";
import { getJob, publicJob } from "../../../../lib/comfy.ts";
import { getSwapJob, isSwapJob, swapQueue } from "../../../../lib/swapBackend.ts";

export const runtime = "nodejs";

export async function GET(request: Request, { params }: { params: Promise<{ id: string }> }) {
  const denied = apiAccess(request);
  if (denied) return denied;
  try {
    const { id } = await params;
    if (isSwapJob(id)) return NextResponse.json(await getSwapJob(id));
    return NextResponse.json(publicJob(await getJob(id)));
  } catch (error) {
    return NextResponse.json({ error: error instanceof Error ? error.message : "Unable to check the job." }, { status: error instanceof HttpError ? error.status : 502 });
  }
}

export async function DELETE(request: Request, { params }: { params: Promise<{ id: string }> }) {
  const denied = apiAccess(request);
  if (denied) return denied;
  try {
    const { id } = await params;
    if (isSwapJob(id)) {
      const response = await swapQueue({ action: "cancel", id });
      if (!response.ok) return response;
      return NextResponse.json(await getSwapJob(id));
    }
    const job = await getJob(id);
    return NextResponse.json(publicJob(await job.cancel()));
  } catch (error) {
    return NextResponse.json({ error: error instanceof Error ? error.message : "Unable to cancel the job." }, { status: error instanceof HttpError ? error.status : 502 });
  }
}
