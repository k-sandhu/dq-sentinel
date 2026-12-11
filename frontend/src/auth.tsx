import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { api, getToken, setReauthHandler, setToken } from "./api/client";
import ReauthDialog from "./components/ReauthDialog";
import type { TokenOut, User } from "./api/types";

interface AuthState {
  user: User | null;
  loading: boolean;
  login: (email: string, password: string) => Promise<void>;
  logout: () => void;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    if (!getToken()) {
      setLoading(false);
      return;
    }
    api
      .get<User>("/auth/me")
      .then(setUser)
      .catch(() => setToken(null))
      .finally(() => setLoading(false));
  }, []);

  const login = useCallback(async (email: string, password: string) => {
    const result = await api.post<TokenOut>("/auth/login", { email, password });
    setToken(result.access_token);
    setUser(result.user);
  }, []);

  const logout = useCallback(() => {
    setToken(null);
    setUser(null);
    window.location.href = "/login";
  }, []);

  // Session expiry (#209): keep the app mounted and ask for the password over
  // it; api/client retries the 401'd requests once this resolves true. Same
  // user only (email is fixed) — switching user goes through the full login,
  // so no one ever lands in another user's in-progress work.
  const userRef = useRef<User | null>(null);
  userRef.current = user;
  const [reauth, setReauth] = useState<{ email: string; resolve: (ok: boolean) => void } | null>(null);
  useEffect(() => {
    setReauthHandler(
      () =>
        new Promise<boolean>((resolve) => {
          const current = userRef.current;
          if (!current) return resolve(false); // never signed in: plain redirect
          setReauth({ email: current.email, resolve });
        }),
    );
    return () => setReauthHandler(null);
  }, []);

  const reauthSubmit = useCallback(
    async (password: string) => {
      if (!reauth) return;
      const result = await api.post<TokenOut>("/auth/login", { email: reauth.email, password });
      setToken(result.access_token);
      setUser(result.user);
      reauth.resolve(true);
      setReauth(null);
    },
    [reauth],
  );
  const reauthDecline = useCallback(() => {
    reauth?.resolve(false); // client.ts falls back to the flagged hard redirect
    setReauth(null);
  }, [reauth]);

  const value = useMemo(() => ({ user, loading, login, logout }), [user, loading, login, logout]);
  return (
    <AuthContext.Provider value={value}>
      {children}
      {reauth && <ReauthDialog email={reauth.email} onSubmit={reauthSubmit} onSignOut={reauthDecline} />}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth outside AuthProvider");
  return ctx;
}

export function canEdit(user: User | null): boolean {
  return user?.role === "editor" || user?.role === "admin";
}

export function isAdmin(user: User | null): boolean {
  return user?.role === "admin";
}
