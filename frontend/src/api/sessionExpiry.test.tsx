// Session expiry must not destroy in-progress work (#209).

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthProvider } from "../auth";
import LoginPage from "../pages/LoginPage";
import { SESSION_EXPIRED_FLAG, api, getToken, setReauthHandler, setToken } from "./client";

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

const USER = { id: 7, email: "ana@example.com", name: "Ana", role: "editor", is_active: true, created_at: "2026-01-01T00:00:00Z" };

let hrefSet: string[];

beforeEach(() => {
  hrefSet = [];
  localStorage.clear();
  sessionStorage.clear();
  setReauthHandler(null);
  vi.stubGlobal("location", {
    pathname: "/datasets/4",
    search: "?tab=knowledge",
    hash: "",
    set href(v: string) {
      hrefSet.push(v);
    },
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("api client 401 handling", () => {
  it("without a re-auth handler: flags expiry and hard-redirects once with a safe ?from=", async () => {
    setToken("old");
    vi.stubGlobal("fetch", vi.fn(async () => json(401, { detail: "expired" })));
    await expect(api.get("/datasets")).rejects.toMatchObject({ status: 401 });
    expect(sessionStorage.getItem(SESSION_EXPIRED_FLAG)).toBe("1");
    expect(hrefSet).toEqual([`/login?from=${encodeURIComponent("/datasets/4?tab=knowledge")}`]);
    expect(getToken()).toBeNull();
  });

  it("a 401 while already on /login does not navigate again (no poll loop)", async () => {
    (window.location as unknown as { pathname: string }).pathname = "/login";
    vi.stubGlobal("fetch", vi.fn(async () => json(401, { detail: "expired" })));
    await expect(api.get("/status")).rejects.toMatchObject({ status: 401 });
    expect(hrefSet).toEqual([]);
  });

  it("concurrent 401s share ONE re-auth and each request is retried with the fresh token", async () => {
    setToken("old");
    const fetchMock = vi.fn(async (_url: string, init: RequestInit) => {
      const auth = (init.headers as Record<string, string>).Authorization;
      return auth === "Bearer fresh" ? json(200, { ok: true }) : json(401, { detail: "expired" });
    });
    vi.stubGlobal("fetch", fetchMock);
    const handler = vi.fn(async () => {
      setToken("fresh");
      return true;
    });
    setReauthHandler(handler);

    const [a, b] = await Promise.all([api.get("/a"), api.post("/b", { note: "draft" })]);
    expect(a).toEqual({ ok: true });
    expect(b).toEqual({ ok: true });
    expect(handler).toHaveBeenCalledTimes(1);
    expect(hrefSet).toEqual([]);
    // The mutation body is re-sent intact on retry.
    const retried = fetchMock.mock.calls.filter(([u]) => u.endsWith("/b"));
    expect(retried.map(([, i]) => i.body)).toEqual([JSON.stringify({ note: "draft" }), JSON.stringify({ note: "draft" })]);
  });

  it("declining re-auth falls back to the flagged redirect", async () => {
    setToken("old");
    vi.stubGlobal("fetch", vi.fn(async () => json(401, {})));
    setReauthHandler(async () => false);
    await expect(api.get("/a")).rejects.toMatchObject({ status: 401 });
    expect(hrefSet).toHaveLength(1);
    expect(sessionStorage.getItem(SESSION_EXPIRED_FLAG)).toBe("1");
  });
});

function Editor() {
  const [draft, setDraft] = useState("");
  const [saved, setSaved] = useState("");
  return (
    <div>
      <textarea aria-label="Knowledge draft" value={draft} onChange={(e) => setDraft(e.target.value)} />
      <button onClick={() => api.post<{ ok: boolean }>("/knowledge", { draft }).then(() => setSaved("saved"))}>Save</button>
      <span>{saved}</span>
    </div>
  );
}

describe("re-auth dialog keeps the app mounted", () => {
  it("expiry mid-edit: the dialog appears, sign-in retries the save, and the draft survives", async () => {
    setToken("old");
    let sessionValid = true;
    const fetchMock = vi.fn(async (url: string, init: RequestInit) => {
      const auth = (init.headers as Record<string, string>).Authorization;
      if (url.endsWith("/auth/me")) return json(200, USER);
      if (url.endsWith("/auth/login")) {
        const body = JSON.parse(init.body as string);
        expect(body.email).toBe("ana@example.com");
        sessionValid = true;
        return json(200, { access_token: "fresh", token_type: "bearer", user: USER });
      }
      if (!sessionValid || auth !== "Bearer fresh") return json(401, { detail: "expired" });
      return json(200, { ok: true });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(
      <MemoryRouter>
        <AuthProvider>
          <Editor />
        </AuthProvider>
      </MemoryRouter>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalled()); // /auth/me
    sessionValid = false;
    fireEvent.change(screen.getByLabelText("Knowledge draft"), { target: { value: "20 minutes of notes" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    const dialog = await screen.findByRole("dialog", { name: "Session expired" });
    expect(screen.getByDisplayValue("ana@example.com")).toHaveAttribute("readonly");
    expect(hrefSet).toEqual([]); // no hard redirect
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "pw" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByText("saved")).toBeInTheDocument();
    expect(dialog).not.toBeInTheDocument();
    expect(screen.getByLabelText("Knowledge draft")).toHaveValue("20 minutes of notes");
    expect(getToken()).toBe("fresh");
    expect(hrefSet).toEqual([]);
  });
});

describe("LoginPage", () => {
  it("explains the expiry when flagged, then clears the flag", async () => {
    sessionStorage.setItem(SESSION_EXPIRED_FLAG, "1");
    render(
      <MemoryRouter>
        <AuthProvider>
          <LoginPage />
        </AuthProvider>
      </MemoryRouter>,
    );
    expect(screen.getByRole("alert")).toHaveTextContent(/Session expired — sign in to continue/);
    await waitFor(() => expect(sessionStorage.getItem(SESSION_EXPIRED_FLAG)).toBeNull());
  });

  it("shows no notice on a normal visit", () => {
    render(
      <MemoryRouter>
        <AuthProvider>
          <LoginPage />
        </AuthProvider>
      </MemoryRouter>,
    );
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
