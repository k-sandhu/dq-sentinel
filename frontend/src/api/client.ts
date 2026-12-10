// Thin typed fetch wrapper. All server state goes through TanStack Query using
// these helpers; never fetch() directly from components.

const BASE = "/api/v1";
const TOKEN_KEY = "dq_token";

export class ApiError extends Error {
  status: number;
  /** The raw `detail` of a JSON error body, when it was structured (e.g. a 409's
   * `{message, conflict_ids}` from triage) — callers that need more than text. */
  detail?: unknown;
  constructor(status: number, message: string, detail?: unknown) {
    super(message);
    this.status = status;
    this.detail = detail;
  }
}

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function setToken(token: string | null) {
  if (token) localStorage.setItem(TOKEN_KEY, token);
  else localStorage.removeItem(TOKEN_KEY);
}

function requestHeaders(hasJsonBody = false): Record<string, string> {
  const headers: Record<string, string> = {};
  const token = getToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  if (hasJsonBody) headers["Content-Type"] = "application/json";
  return headers;
}

async function parseError(resp: Response): Promise<{ message: string; detail?: unknown }> {
  let message = `${resp.status} ${resp.statusText}`;
  let detail: unknown;
  try {
    const data = await resp.json();
    detail = data?.detail;
    if (typeof data.detail === "string") message = data.detail;
    else if (Array.isArray(data.detail)) {
      message = data.detail
        .map((d: { loc?: unknown[]; msg?: string }) => `${(d.loc ?? []).join(".")}: ${d.msg}`)
        .join("; ");
    } else if (data.detail && typeof data.detail === "object" && typeof data.detail.message === "string") {
      message = data.detail.message; // structured detail, e.g. triage 409 {message, conflict_ids}
    }
  } catch {
    /* non-JSON error body */
  }
  return { message, detail };
}

async function ensureOk(resp: Response, path: string): Promise<void> {
  if (resp.status === 401 && !path.startsWith("/auth/login")) {
    setToken(null);
    // Hard navigation can't carry router state — pass the intended location as
    // ?from= so PostLoginRedirect can restore it after re-auth (deep links must
    // survive an expired token too, not just a cold logged-out visit).
    const from = window.location.pathname + window.location.search + window.location.hash;
    window.location.href =
      from && from !== "/" && !from.startsWith("/login")
        ? `/login?from=${encodeURIComponent(from)}`
        : "/login";
    throw new ApiError(401, "Session expired");
  }
  if (!resp.ok) {
    const { message, detail } = await parseError(resp);
    throw new ApiError(resp.status, message, detail);
  }
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const resp = await fetch(`${BASE}${path}`, {
    method,
    headers: requestHeaders(body !== undefined),
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });

  await ensureOk(resp, path);
  if (resp.status === 204) return undefined as T;
  return (await resp.json()) as T;
}

/** GET a list endpoint that reports its filtered total in `X-Total-Count` (incidents,
 * runs). `total` is null when the header is missing (e.g. not exposed cross-origin), so
 * callers can fall back instead of trusting a fabricated number. */
async function getWithTotal<T>(path: string): Promise<{ data: T; total: number | null }> {
  const resp = await fetch(`${BASE}${path}`, { method: "GET", headers: requestHeaders() });
  await ensureOk(resp, path);
  const raw = resp.headers.get("X-Total-Count");
  const parsed = raw == null ? NaN : Number(raw);
  return { data: (await resp.json()) as T, total: Number.isFinite(parsed) ? parsed : null };
}

async function download(path: string, filename: string): Promise<void> {
  const resp = await fetch(`${BASE}${path}`, {
    method: "GET",
    headers: requestHeaders(),
  });

  await ensureOk(resp, path);

  const blob = await resp.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.style.display = "none";
  try {
    document.body.appendChild(a);
    a.click();
  } finally {
    a.remove();
    URL.revokeObjectURL(url);
  }
}

export const api = {
  get: <T>(path: string) => request<T>("GET", path),
  getWithTotal,
  post: <T>(path: string, body?: unknown) => request<T>("POST", path, body),
  put: <T>(path: string, body?: unknown) => request<T>("PUT", path, body),
  patch: <T>(path: string, body?: unknown) => request<T>("PATCH", path, body),
  del: <T>(path: string) => request<T>("DELETE", path),
  download,
};
