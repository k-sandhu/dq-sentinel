// WebSocket client for the assistant chat. One socket per selected session;
// events stream to the caller, sends are fire-and-forget JSON frames.
import { useCallback, useEffect, useRef, useState } from "react";
import { getToken } from "../api/client";
import type { ChatWsEvent } from "../api/types";

export type SocketState = "connecting" | "open" | "closed";

export function useChatSocket(sessionId: number | null, onEvent: (e: ChatWsEvent) => void) {
  const wsRef = useRef<WebSocket | null>(null);
  // Start "connecting" when a session is given so the first paint doesn't flash
  // the page's "disconnected" notice before the effect opens the socket.
  const [state, setState] = useState<SocketState>(sessionId === null ? "closed" : "connecting");
  // Close code of the CURRENT socket's last close (e.g. 4401 = token expired),
  // so the page can explain a dead composer instead of silently disabling it.
  const [closeCode, setCloseCode] = useState<number | null>(null);
  const [generation, setGeneration] = useState(0);
  // Keep the latest handler without re-opening the socket on every render.
  const handlerRef = useRef(onEvent);
  handlerRef.current = onEvent;

  useEffect(() => {
    setCloseCode(null);
    if (sessionId === null) {
      setState("closed");
      return;
    }
    const proto = window.location.protocol === "https:" ? "wss" : "ws";
    // Read the token per connect (not once per mount) so a reconnect after
    // re-auth uses the fresh token.
    const token = encodeURIComponent(getToken() ?? "");
    const ws = new WebSocket(`${proto}://${window.location.host}/api/v1/chat/ws/${sessionId}?token=${token}`);
    wsRef.current = ws;
    setState("connecting");
    // Every handler is gated on "am I still the current socket": close() is
    // async, so a superseded socket (session switch, StrictMode double-mount,
    // manual reconnect) can still deliver buffered frames — which would append
    // session A's history/tokens into session B's thread.
    const current = () => wsRef.current === ws;
    ws.onopen = () => {
      if (current()) setState("open");
    };
    ws.onmessage = (e) => {
      if (!current()) return;
      try {
        handlerRef.current(JSON.parse(e.data) as ChatWsEvent);
      } catch {
        /* ignore non-JSON frames */
      }
    };
    ws.onclose = (e) => {
      if (!current()) return;
      setCloseCode(e.code);
      setState("closed");
    };
    return () => {
      if (wsRef.current === ws) wsRef.current = null;
      ws.onopen = null;
      ws.onmessage = null;
      ws.onclose = null;
      ws.close();
    };
  }, [sessionId, generation]);

  /** Returns false (and sends nothing) unless the socket is OPEN — calling
   *  WebSocket.send while CONNECTING throws InvalidStateError, and on a CLOSED
   *  socket the frame is silently dropped, leaving the caller "busy" forever. */
  const sendFrame = useCallback((frame: object): boolean => {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    ws.send(JSON.stringify(frame));
    return true;
  }, []);

  const send = useCallback(
    (content: string) => sendFrame({ type: "user_message", content }),
    [sendFrame],
  );

  const stop = useCallback(() => sendFrame({ type: "stop" }), [sendFrame]);

  const reconnect = useCallback(() => setGeneration((g) => g + 1), []);

  return { state, closeCode, send, stop, reconnect };
}
