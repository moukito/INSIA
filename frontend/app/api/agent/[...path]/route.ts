import {proxyCalendarRequest} from "@/lib/calendar-proxy";

type Context = { params: Promise<{ path: string[] }> };

async function forward(request: Request, context: Context) {
    const {path} = await context.params;
    const search = new URL(request.url).search;
    const target = `/api/agent/${path.map(encodeURIComponent).join("/")}${search}`;
    const hasBody = !["GET", "HEAD", "DELETE"].includes(request.method);
    return proxyCalendarRequest(target, {
        method: request.method,
        headers: hasBody ? {"Content-Type": "application/json"} : undefined,
        body: hasBody ? await request.text() : undefined,
    });
}

export const GET = forward;
export const POST = forward;
export const PATCH = forward;
export const DELETE = forward;
