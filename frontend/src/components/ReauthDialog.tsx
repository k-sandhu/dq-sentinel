// Re-authenticate over the still-mounted app when the session expires (#209):
// whatever the analyst was editing stays on screen, and the request that hit
// the 401 is retried once they sign back in. Deliberately NOT dismissable by
// Escape/backdrop — an accidental dismiss would mean a hard redirect.

import { useEffect, useRef, useState } from "react";
import type { FormEvent, KeyboardEvent } from "react";

export default function ReauthDialog({
  email,
  onSubmit,
  onSignOut,
}: {
  email: string;
  onSubmit: (password: string) => Promise<void>;
  onSignOut: () => void;
}) {
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const dialogRef = useRef<HTMLDivElement>(null);
  const passwordRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    passwordRef.current?.focus();
  }, []);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      await onSubmit(password);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Sign-in failed");
      setBusy(false);
    }
  }

  // Trap Tab inside the dialog (aria-modal).
  function onKeyDown(e: KeyboardEvent<HTMLDivElement>) {
    if (e.key !== "Tab" || !dialogRef.current) return;
    const nodes = dialogRef.current.querySelectorAll<HTMLElement>("input:not([readonly]), button:not([disabled])");
    if (!nodes.length) return;
    const first = nodes[0];
    const last = nodes[nodes.length - 1];
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  }

  return (
    <div className="modal-backdrop">
      <div
        ref={dialogRef}
        className="modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="reauth-title"
        aria-describedby="reauth-desc"
        onKeyDown={onKeyDown}
      >
        <form onSubmit={submit}>
          <div className="modal-head">
            <h3 id="reauth-title">Session expired</h3>
          </div>
          <div className="modal-body">
            <p id="reauth-desc">
              Sign in again to continue. Your unsaved work is still here, and the change you were making will be
              retried.
            </p>
            {error && (
              <div className="error-box" role="alert">
                {error}
              </div>
            )}
            <label className="field">
              Email
              <input type="email" value={email} readOnly />
            </label>
            <label className="field">
              Password
              <input
                ref={passwordRef}
                type="password"
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                required
              />
            </label>
          </div>
          <div className="modal-foot">
            <button type="button" onClick={onSignOut}>
              Sign out instead
            </button>
            <button className="primary" type="submit" disabled={busy || !password}>
              {busy ? "Signing in…" : "Sign in"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
