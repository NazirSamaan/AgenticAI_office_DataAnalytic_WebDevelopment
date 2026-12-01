import type { BudgetStatus, Complexity, StreamEvent } from "./types";

export async function fetchBudget(): Promise<BudgetStatus> {
  const response = await fetch("/api/budget/status");
  if (!response.ok) throw new Error(`budget status failed: ${response.status}`);
  return response.json();
}

export interface ChatPayload {
  message: string;
  conversation_id?: string | null;
  complexity?: Complexity;
  task_kind?: string;
  critical?: boolean;
}

/**
 * Reads the backend's SSE stream. The browser never sees the API key:
 * every request goes to our own FastAPI server.
 */
export async function* streamChat(
  payload: ChatPayload,
  signal?: AbortSignal,
): AsyncGenerator<StreamEvent> {
  const response = await fetch("/api/atlas/stream", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal,
  });
  if (!response.ok || !response.body) {
    const detail = await response.text().catch(() => "");
    throw new Error(detail || `stream failed: ${response.status}`);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    let boundary = buffer.indexOf("\n\n");
    while (boundary !== -1) {
      const chunk = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 2);
      const line = chunk.split("\n").find((row) => row.startsWith("data: "));
      if (line) {
        try {
          yield JSON.parse(line.slice(6)) as StreamEvent;
        } catch {
          // ignore malformed keep-alive fragments
        }
      }
      boundary = buffer.indexOf("\n\n");
    }
  }
}
