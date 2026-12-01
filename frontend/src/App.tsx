import { useEffect, useRef, useState } from "react";
import {
  engageEmergencyStop,
  fetchBudget,
  fetchSystem,
  pauseAgent,
  releaseEmergencyStop,
  resumeAgent,
  streamChat,
} from "./api";
import type { BudgetStatus, Complexity, Routing, SystemStatus, Usage } from "./types";

interface Message {
  role: "user" | "assistant";
  content: string;
  routing?: Routing;
  usage?: Usage;
  cost_bnd?: number;
  pending?: boolean;
}

type ControlForm = "stop" | "release" | "pause" | "resume";

const CONTROL_COPY: Record<ControlForm, { title: string; action: string }> = {
  stop: { title: "Engage the global emergency stop", action: "Stop all paid work" },
  release: { title: "Release the global emergency stop", action: "Release" },
  pause: { title: "Pause Atlas", action: "Pause Atlas" },
  resume: { title: "Resume Atlas", action: "Resume Atlas" },
};

function patchLast(list: Message[], patch: Partial<Message>): Message[] {
  if (list.length === 0) return list;
  const copy = list.slice();
  const index = copy.length - 1;
  copy[index] = { ...copy[index], ...patch };
  return copy;
}

/** A failed turn should not leave an empty "Atlas" bubble behind. */
function dropEmptyLast(list: Message[]): Message[] {
  const last = list[list.length - 1];
  if (last && last.role === "assistant" && !last.content && last.pending) {
    return list.slice(0, -1);
  }
  return patchLast(list, { pending: false });
}

function routingLabel(routing?: Routing): string {
  if (!routing) return "";
  const effort = routing.thinking ? (routing.reasoning_effort ?? "on") : "off";
  return `${routing.model} · thinking ${effort}`;
}

/** Four decimals hide the difference between sub-cent turns, so show six
 *  below a cent: 0.000216 reads as a real number, not 0.0002. */
const money = (value: number) => (value < 0.01 ? value.toFixed(6) : value.toFixed(4));

export default function App() {
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [budget, setBudget] = useState<BudgetStatus | null>(null);
  const [system, setSystem] = useState<SystemStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [complexity, setComplexity] = useState<Complexity>("routine");
  const [controlForm, setControlForm] = useState<ControlForm | null>(null);
  const [controlReason, setControlReason] = useState("");
  const [controlError, setControlError] = useState<string | null>(null);
  const [controlBusy, setControlBusy] = useState(false);
  const logRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    fetchBudget().then(setBudget).catch(() => undefined);
    fetchSystem().then(setSystem).catch(() => undefined);
  }, []);

  useEffect(() => {
    logRef.current?.scrollTo({ top: logRef.current.scrollHeight, behavior: "smooth" });
  }, [messages]);

  const stopped = system?.emergency_stop.active ?? false;
  const atlasState = system?.agents.find((agent) => agent.name === "atlas");
  const atlasPaused = atlasState?.paused ?? false;
  const blocked = stopped || atlasPaused;

  async function send() {
    const text = input.trim();
    if (!text || busy || blocked) return;

    setError(null);
    setBusy(true);
    setInput("");
    setMessages((current) => [
      ...current,
      { role: "user", content: text },
      { role: "assistant", content: "", pending: true },
    ]);

    let accumulated = "";
    try {
      for await (const event of streamChat({
        message: text,
        conversation_id: conversationId,
        complexity,
      })) {
        if (event.type === "routing") {
          // The server has already persisted the user turn under this id, so
          // adopt it immediately; otherwise a failed stream would orphan it.
          if (event.conversation_id) setConversationId(event.conversation_id);
          setMessages((current) => patchLast(current, { routing: event.routing }));
        } else if (event.type === "delta") {
          accumulated += event.text ?? "";
          setMessages((current) => patchLast(current, { content: accumulated }));
        } else if (event.type === "done") {
          if (event.conversation_id) setConversationId(event.conversation_id);
          setMessages((current) =>
            patchLast(current, {
              content: event.reply ?? accumulated,
              usage: event.usage,
              cost_bnd: event.cost_bnd,
              pending: false,
            }),
          );
        } else if (event.type === "error") {
          setError(event.detail ?? event.error ?? "Unknown error");
          setMessages((current) => dropEmptyLast(current));
          fetchSystem().then(setSystem).catch(() => undefined);
        }
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setMessages((current) => dropEmptyLast(current));
    } finally {
      setBusy(false);
      fetchBudget().then(setBudget).catch(() => undefined);
    }
  }

  function reset() {
    setMessages([]);
    setConversationId(null);
    setError(null);
  }

  async function submitControl() {
    if (!controlForm) return;
    const reason = controlReason.trim();
    if (reason.length < 3) return;

    setControlBusy(true);
    setControlError(null);
    try {
      const next =
        controlForm === "stop"
          ? await engageEmergencyStop(reason)
          : controlForm === "release"
            ? await releaseEmergencyStop(reason)
            : controlForm === "pause"
              ? await pauseAgent("atlas", reason)
              : await resumeAgent("atlas", reason);
      setSystem(next);
      setControlForm(null);
      setControlReason("");
    } catch (err) {
      setControlError(err instanceof Error ? err.message : String(err));
    } finally {
      setControlBusy(false);
    }
  }

  const usedRatio = budget ? Math.min(1, budget.month_spend_bnd / budget.preferred_bnd) : 0;
  const copy = controlForm ? CONTROL_COPY[controlForm] : null;

  return (
    <div className="app">
      <header className="header">
        <div className="brand">
          <h1>Nexus AI Office</h1>
          <span className="subtitle">Atlas · CEO</span>
        </div>
        <div className="budget">
          {budget ? (
            <>
              <div className="budget-line">
                <span>
                  {budget.month}: BND {money(budget.month_spend_bnd)} /{" "}
                  {budget.preferred_bnd.toFixed(2)}
                </span>
                <span className="muted">
                  cap {budget.hard_cap_bnd.toFixed(2)} · today {money(budget.day_spend_bnd)} /{" "}
                  {budget.daily_target_bnd.toFixed(2)}
                </span>
              </div>
              <div className="bar">
                <div className="bar-fill" style={{ width: `${usedRatio * 100}%` }} />
              </div>
            </>
          ) : (
            <span className="muted">budget unavailable</span>
          )}
        </div>
        {stopped ? (
          <button
            className="ghost"
            onClick={() => {
              setControlForm("release");
              setControlReason("");
              setControlError(null);
            }}
          >
            Release stop
          </button>
        ) : (
          <button
            className="danger"
            onClick={() => {
              setControlForm("stop");
              setControlReason("");
              setControlError(null);
            }}
            disabled={busy}
          >
            Emergency stop
          </button>
        )}
        <button className="ghost" onClick={reset} disabled={busy || messages.length === 0}>
          New chat
        </button>
      </header>

      {stopped && (
        <div className="banner stop">
          <strong>EMERGENCY STOP</strong>
          <span>
            {system?.emergency_stop.reason ?? "engaged"}
            {system?.emergency_stop.changed_by
              ? ` — by ${system.emergency_stop.changed_by}`
              : ""}
          </span>
          <span className="muted">No paid work can run.</span>
        </div>
      )}

      {!stopped && atlasPaused && (
        <div className="banner pause">
          <strong>Atlas paused</strong>
          <span>{atlasState?.reason ?? "paused by the operator"}</span>
          <button
            className="ghost"
            onClick={() => {
              setControlForm("resume");
              setControlReason("");
              setControlError(null);
            }}
          >
            Resume Atlas
          </button>
        </div>
      )}

      {controlForm && copy && (
        <div className="control-panel">
          <div className="control-title">{copy.title}</div>
          <input
            value={controlReason}
            autoFocus
            placeholder="Reason (required, at least 3 characters) — it goes into the audit log"
            onChange={(event) => setControlReason(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && controlReason.trim().length >= 3) {
                event.preventDefault();
                void submitControl();
              }
              if (event.key === "Escape") setControlForm(null);
            }}
          />
          <div className="control-actions">
            <button className="ghost" onClick={() => setControlForm(null)} disabled={controlBusy}>
              Cancel
            </button>
            <button
              className={controlForm === "stop" || controlForm === "pause" ? "danger" : ""}
              onClick={() => void submitControl()}
              disabled={controlBusy || controlReason.trim().length < 3}
            >
              {controlBusy ? "Working…" : copy.action}
            </button>
          </div>
          {controlError && <div className="error">{controlError}</div>}
        </div>
      )}

      <main className="log" ref={logRef}>
        {messages.length === 0 && (
          <div className="empty">
            <p>
              Atlas is ready. Routine chat runs on Flash with thinking off; the router logs
              every upgrade.
            </p>
            <p className="muted">Nothing is running while idle, so idle time costs nothing.</p>
          </div>
        )}

        {messages.map((message, index) => (
          <article key={index} className={`bubble ${message.role}`}>
            <div className="who">{message.role === "user" ? "Founder" : "Atlas"}</div>
            <div className="content">
              {message.content}
              {message.pending && <span className="cursor">▍</span>}
            </div>
            {message.role === "assistant" && message.routing && (
              <footer className="meta">
                <span className="chip" title={message.routing.reason}>
                  {routingLabel(message.routing)}
                </span>
                {message.usage && (
                  <span className="muted">
                    in {message.usage.prompt_tokens} · out {message.usage.completion_tokens}
                    {message.usage.reasoning_tokens > 0 &&
                      ` (reasoning ${message.usage.reasoning_tokens})`}
                    {" · "}BND {money(message.cost_bnd ?? 0)}
                  </span>
                )}
              </footer>
            )}
          </article>
        ))}

        {error && <div className="error">{error}</div>}
      </main>

      <footer className="composer">
        <textarea
          value={input}
          placeholder={blocked ? "Paused — no paid work can run" : "Message Atlas…"}
          onChange={(event) => setInput(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              void send();
            }
          }}
          rows={2}
          disabled={blocked}
        />
        <div className="composer-side">
          <label className="muted">
            effort
            <select
              value={complexity}
              onChange={(event) => setComplexity(event.target.value as Complexity)}
              disabled={busy || blocked}
            >
              <option value="routine">routine (flash, no thinking)</option>
              <option value="standard">standard (flash, low)</option>
              <option value="hard">hard (router decides)</option>
            </select>
          </label>
          <button
            onClick={() => void send()}
            disabled={busy || blocked || input.trim().length === 0}
          >
            {busy ? "Working…" : "Send"}
          </button>
        </div>
      </footer>
    </div>
  );
}
