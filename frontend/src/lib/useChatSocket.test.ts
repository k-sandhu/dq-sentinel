import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api/client", () => ({ getToken: () => "tok" }));

import { useChatSocket } from "./useChatSocket";

class FakeSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 3;
  static instances: FakeSocket[] = [];
  readyState = FakeSocket.CONNECTING;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((e: { data: string }) => void) | null = null;
  onclose: ((e: { code: number }) => void) | null = null;
  constructor(public url: string) {
    FakeSocket.instances.push(this);
  }
  send(data: string) {
    if (this.readyState === FakeSocket.CONNECTING) throw new Error("InvalidStateError");
    this.sent.push(data);
  }
  // Real close() is async: the socket stays alive (and may still deliver
  // buffered frames) until the close handshake completes.
  close() {}
  // test helpers
  open() {
    this.readyState = FakeSocket.OPEN;
    this.onopen?.();
  }
  deliver(obj: unknown) {
    this.onmessage?.({ data: JSON.stringify(obj) });
  }
  drop(code: number) {
    this.readyState = FakeSocket.CLOSED;
    this.onclose?.({ code });
  }
}

const realWs = globalThis.WebSocket;
beforeEach(() => {
  FakeSocket.instances = [];
  (globalThis as unknown as { WebSocket: unknown }).WebSocket = FakeSocket;
});
afterEach(() => {
  (globalThis as unknown as { WebSocket: unknown }).WebSocket = realWs;
});

describe("useChatSocket lifecycle (#214)", () => {
  it("ignores frames a superseded socket delivers after a session switch", () => {
    const onEvent = vi.fn();
    const { rerender } = renderHook(({ id }) => useChatSocket(id, onEvent), { initialProps: { id: 1 as number | null } });
    const first = FakeSocket.instances[0];
    act(() => first.open());

    rerender({ id: 2 });
    const second = FakeSocket.instances[1];
    // Session 1's socket is closing but still flushes a buffered frame.
    act(() => first.deliver({ type: "history", messages: [] }));
    expect(onEvent).not.toHaveBeenCalled();

    act(() => second.open());
    act(() => second.deliver({ type: "done" }));
    expect(onEvent).toHaveBeenCalledTimes(1);
  });

  it("send reports failure instead of throwing while the socket is still connecting", () => {
    const { result } = renderHook(() => useChatSocket(1, vi.fn()));
    let ok: boolean | undefined;
    expect(() => {
      ok = result.current.send("hi");
    }).not.toThrow();
    expect(ok).toBe(false);

    act(() => FakeSocket.instances[0].open());
    expect(result.current.send("hi")).toBe(true);
    expect(FakeSocket.instances[0].sent).toHaveLength(1);
  });

  it("exposes the close code so an expired token can be explained", () => {
    const { result } = renderHook(() => useChatSocket(1, vi.fn()));
    act(() => FakeSocket.instances[0].open());
    expect(result.current.state).toBe("open");
    act(() => FakeSocket.instances[0].drop(4401));
    expect(result.current.state).toBe("closed");
    expect(result.current.closeCode).toBe(4401);
    expect(result.current.send("hi")).toBe(false);
  });
});
