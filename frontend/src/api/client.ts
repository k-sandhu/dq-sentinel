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
    // Structured detail ({message, conflict_ids, ...}) — e.g. the 409 optimistic-
    // concurrency conflict (#156/#166): surface its human message.
    else if (data.detail && typeof data.detail.message === "string") message = data.detail.message;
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

// ---- session expiry (#209) -------------------------------------------------
// Nearly every page polls, so an expired token surfaces mid-edit, not on submit.
// A hard redirect would destroy whatever the analyst was typing. Instead the
// AuthProvider registers a re-auth handler (a modal over the still-mounted
// app); every request that 401s waits on ONE shared re-auth and is retried
// once with the fresh token, so in-flight saves land and drafts survive. Only
// when no handler is mounted, or the user declines, do we fall back to the
// hard redirect — which then flags the expiry so the login card can say why.

/** sessionStorage flag read (and cleared) by LoginPage. Content-free. */
export const SESSION_EXPIRED_FLAG = "dq:expired";

/** Resolves true once a fresh token is stored, false if the user declined. */
type ReauthHandler = () => Promise<boolean>;
let reauthHandler: ReauthHandler | null = null;
let pendingReauth: Promise<boolean> | null = null;

export function setReauthHandler(handler: ReauthHandler | null): void {
  reauthHandler = handler;
}

function redirectToLogin(): void {
  try {
    sessionStorage.setItem(SESSION_EXPIRED_FLAG, "1");
  } catch {
    /* storage unavailable: the notice is a nicety */
  }
  const { pathname, search, hash } = window.location;
  // Already on the login page: navigating again would loop with every poll.
  if (pathname === "/login" || pathname.startsWith("/login/")) return;
  // Hard navigation can't carry router state — pass the intended location as
  // ?from= so PostLoginRedirect can restore it (validated by safeInternalPath).
  const from = pathname + search + hash;
  window.location.href = from && from !== "/" ? `/login?from=${encodeURIComponent(from)}` : "/login";
}

/** true → the caller should retry with the (new) current token. */
async function recoverFromUnauthorized(sentToken: string | null): Promise<boolean> {
  // A request sent with an older token 401'd after a re-auth already stored a
  // fresh one: just retry — never clear the fresh token.
  const current = getToken();
  if (current && current !== sentToken) return true;
  setToken(null);
  if (!reauthHandler) {
    redirectToLogin();
    return false;
  }
  if (!pendingReauth) {
    pendingReauth = reauthHandler()
      .catch(() => false)
      .finally(() => {
        pendingReauth = null;
      });
  }
  const ok = await pendingReauth;
  if (!ok) redirectToLogin();
  return ok;
}

async function ensureOk(resp: Response): Promise<void> {
  if (!resp.ok) {
    const { message, detail } = await parseError(resp);
    throw new ApiError(resp.status, message, detail);
  }
}

/** fetch + the 401 → re-auth → single-retry policy shared by request/download. */
async function send(path: string, init: { method: string; body?: string; json?: boolean }): Promise<Response> {
  for (let attempt = 0; ; attempt++) {
    const sentToken = getToken();
    const resp = await fetch(`${BASE}${path}`, {
      method: init.method,
      headers: requestHeaders(init.json ?? false),
      body: init.body,
    });
    if (resp.status !== 401 || path.startsWith("/auth/login")) return resp;
    if (attempt === 0 && (await recoverFromUnauthorized(sentToken))) continue;
    if (attempt > 0) redirectToLogin(); // fresh token rejected too: give up
    throw new ApiError(401, "Session expired");
  }
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const resp = await send(path, {
    method,
    json: body !== undefined,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });

  await ensureOk(resp);
  if (resp.status === 204) return undefined as T;
  return (await resp.json()) as T;
}

/** GET a list endpoint that reports its filtered total in `X-Total-Count` (incidents,
 * runs). `total` is null when the header is missing (e.g. not exposed cross-origin), so
 * callers can fall back instead of trusting a fabricated number. */
async function getWithTotal<T>(path: string): Promise<{ data: T; total: number | null }> {
  // Through send() so an expired session re-authenticates and retries (#209).
  const resp = await send(path, { method: "GET" });
  await ensureOk(resp);
  const raw = resp.headers.get("X-Total-Count");
  const parsed = raw == null ? NaN : Number(raw);
  return { data: (await resp.json()) as T, total: Number.isFinite(parsed) ? parsed : null };
}

async function download(path: string, filename: string): Promise<void> {
  const resp = await send(path, { method: "GET" });

  await ensureOk(resp);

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
