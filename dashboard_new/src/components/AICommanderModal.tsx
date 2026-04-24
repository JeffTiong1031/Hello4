"use client";

import {
  Fragment,
  FormEvent,
  KeyboardEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import { AnimatePresence, motion } from "framer-motion";
import {
  Activity,
  AlertTriangle,
  Bot,
  Brain,
  Building2,
  CheckCircle2,
  ChevronDown,
  Cpu,
  Flag,
  Heart,
  Layers,
  type LucideIcon,
  Mic,
  Navigation,
  Paperclip,
  Play,
  Rocket,
  Search,
  Send,
  Sparkles,
  X,
} from "lucide-react";
import {
  useSwarmStore,
  type ReasoningHistory,
  type ReasoningTurn,
} from "@/store/useSwarmStore";

interface Props {
  isOpen: boolean;
  onClose: () => void;
  orchestratorHistory: ReasoningHistory[];
}

/** Delay before a newly-arrived turn's commander card reveals. */
const COMMANDER_REVEAL_MS = 600;
/** Additional delay before the grouped agent card reveals. */
const GROUP_REVEAL_OFFSET_MS = 900;
/** Stagger between multiple turns that arrive in the same tick. */
const TURN_STAGGER_MS = 350;

interface UserMessage {
  id: string;
  text: string;
  timestamp: number;
}

export default function AICommanderModal({
  isOpen,
  onClose,
  orchestratorHistory: _orchestratorHistory,
}: Props) {
  void _orchestratorHistory;

  const reasoningTurns = useSwarmStore((s) => s.reasoningTurns);
  const aiCommanderStarted = useSwarmStore((s) => s.aiCommanderStarted);
  const setAiCommanderStarted = useSwarmStore((s) => s.setAiCommanderStarted);

  // Reveal state — two phases per turn: commander, then grouped agents.
  const [revealedCommanders, setRevealedCommanders] = useState<Set<string>>(new Set());
  const [revealedGroups, setRevealedGroups] = useState<Set<string>>(new Set());
  const seenTurnIdsRef = useRef<Set<string>>(new Set());
  const revealTimersRef = useRef<Set<number>>(new Set());

  const [userMessages, setUserMessages] = useState<UserMessage[]>([]);
  const [draft, setDraft] = useState("");

  useEffect(() => {
    if (!aiCommanderStarted) return;
    let staggerIndex = 0;
    for (const t of reasoningTurns) {
      if (seenTurnIdsRef.current.has(t.id)) continue;
      seenTurnIdsRef.current.add(t.id);

      const base = staggerIndex * TURN_STAGGER_MS;
      staggerIndex += 1;

      if (t.agentsOnly) {
        // No commander card — reveal agents at the base commander delay.
        if (t.agents.length > 0) {
          const groupTimer = window.setTimeout(() => {
            setRevealedGroups((prev) => {
              if (prev.has(t.id)) return prev;
              const next = new Set(prev);
              next.add(t.id);
              return next;
            });
            revealTimersRef.current.delete(groupTimer);
          }, base + COMMANDER_REVEAL_MS);
          revealTimersRef.current.add(groupTimer);
        }
      } else {
        const cmdTimer = window.setTimeout(() => {
          setRevealedCommanders((prev) => {
            if (prev.has(t.id)) return prev;
            const next = new Set(prev);
            next.add(t.id);
            return next;
          });
          revealTimersRef.current.delete(cmdTimer);
        }, base + COMMANDER_REVEAL_MS);
        revealTimersRef.current.add(cmdTimer);

        if (t.agents.length > 0) {
          const groupTimer = window.setTimeout(() => {
            setRevealedGroups((prev) => {
              if (prev.has(t.id)) return prev;
              const next = new Set(prev);
              next.add(t.id);
              return next;
            });
            revealTimersRef.current.delete(groupTimer);
          }, base + COMMANDER_REVEAL_MS + GROUP_REVEAL_OFFSET_MS);
          revealTimersRef.current.add(groupTimer);
        }
      }
    }
  }, [reasoningTurns, aiCommanderStarted]);

  useEffect(() => {
    if (aiCommanderStarted) return;
    seenTurnIdsRef.current = new Set();
    setRevealedCommanders(new Set());
    setRevealedGroups(new Set());
    for (const t of revealTimersRef.current) window.clearTimeout(t);
    revealTimersRef.current.clear();
  }, [aiCommanderStarted]);

  useEffect(() => {
    const timers = revealTimersRef.current;
    return () => {
      for (const t of timers) window.clearTimeout(t);
      timers.clear();
    };
  }, []);

  const cotTurns = useMemo(() => reasoningTurns.slice(-12), [reasoningTurns]);
  const chatTurns = useMemo(() => reasoningTurns.slice(-30), [reasoningTurns]);

  const isCommanderRevealed = useCallback(
    (id: string) => revealedCommanders.has(id),
    [revealedCommanders],
  );
  const isGroupRevealed = useCallback(
    (id: string) => revealedGroups.has(id),
    [revealedGroups],
  );

  const handleStart = () => setAiCommanderStarted(true);

  const submitDraft = () => {
    const text = draft.trim();
    if (!text) return;
    setUserMessages((prev) => [
      ...prev,
      { id: `user-${Date.now()}`, text, timestamp: Date.now() },
    ]);
    setDraft("");
  };

  const handleSend = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    submitDraft();
  };

  const handleComposerKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      submitDraft();
    }
  };

  if (!isOpen) return null;

  return (
    <div className="absolute inset-0 z-[30] pointer-events-auto bg-gradient-to-br from-blue-50 via-slate-50 to-blue-100/40">
      <div className="h-full w-full px-6 pt-16 pb-6">
        <div className="relative h-full w-full rounded-3xl bg-gradient-to-br from-blue-100/70 via-sky-100/55 to-cyan-100/55 backdrop-blur-xl shadow-[0_16px_50px_rgba(59,130,246,0.12)] overflow-hidden flex flex-col">
          <button
            onClick={onClose}
            className="absolute top-3 right-3 z-20 text-slate-500 hover:text-slate-800 transition-all duration-200 p-1.5 rounded-md hover:bg-white/80 hover:scale-105"
            aria-label="Close AI Commander"
          >
            <X className="w-5 h-5" />
          </button>

          {!aiCommanderStarted ? (
            <IdleStartPane onStart={handleStart} />
          ) : (
            <div className="flex-1 min-h-0 p-4 pt-8 bg-transparent">
              <div className="grid grid-cols-1 xl:grid-cols-[1.05fr_1fr] gap-4 h-full">
                <ChainOfThoughtPanel
                  turns={cotTurns}
                  isCommanderRevealed={isCommanderRevealed}
                />

                <ChatboxPanel
                  turns={chatTurns}
                  userMessages={userMessages}
                  isCommanderRevealed={isCommanderRevealed}
                  isGroupRevealed={isGroupRevealed}
                  draft={draft}
                  onDraftChange={setDraft}
                  onSend={handleSend}
                  onKeyDown={handleComposerKeyDown}
                  canSend={draft.trim().length > 0}
                />
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Idle pane — Start gate
// ---------------------------------------------------------------------------

function IdleStartPane({ onStart }: { onStart: () => void }) {
  return (
    <div className="flex-1 min-h-0 flex items-center justify-center p-6">
      <div className="max-w-xl w-full rounded-3xl bg-white/85 shadow-[0_20px_60px_rgba(37,99,235,0.15)] border border-blue-200/70 p-8 flex flex-col items-center text-center">
        <div className="mb-4 inline-flex items-center justify-center w-16 h-16 rounded-full bg-gradient-to-br from-blue-500 to-cyan-500 text-white shadow-lg">
          <Bot className="w-8 h-8" />
        </div>
        <h2 className="text-xl font-extrabold text-slate-800 tracking-tight mb-2">
          AI Commander standing by
        </h2>
        <p className="text-sm text-slate-600 leading-relaxed mb-6">
          Commander reasoning and agent responses are paused. Press Start to
          begin the reasoning stream — the Commander will coordinate sector
          agents, detection, database, and Best Route Agent as events occur.
        </p>
        <button
          onClick={onStart}
          className="inline-flex items-center gap-2 rounded-xl bg-gradient-to-r from-blue-600 to-cyan-600 px-6 py-3 text-sm font-semibold text-white shadow-[0_10px_22px_rgba(37,99,235,0.35)] transition-all duration-200 hover:scale-[1.03] hover:shadow-[0_14px_28px_rgba(37,99,235,0.45)] active:scale-95"
        >
          <Play className="w-4 h-4" />
          Start Reasoning
        </button>
        <p className="mt-4 text-[11px] text-slate-400 uppercase tracking-wider">
          Idle — no live stream
        </p>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// CHAIN_OF_THOUGHT — one summary cell per turn, assignment line included.
// ---------------------------------------------------------------------------

function getTurnIcon(kind: ReasoningTurn["kind"]): { Icon: LucideIcon; color: string; bg: string } {
  switch (kind) {
    case "seed":        return { Icon: Rocket,        color: "text-violet-600", bg: "bg-violet-100" };
    case "phase":       return { Icon: Layers,         color: "text-sky-600",    bg: "bg-sky-100" };
    case "strategy":    return { Icon: Navigation,     color: "text-blue-600",   bg: "bg-blue-100" };
    case "survivor":    return { Icon: Heart,          color: "text-rose-600",   bg: "bg-rose-100" };
    case "survivor_stage1": return { Icon: Search,     color: "text-amber-600",  bg: "bg-amber-100" };
    case "survivor_stage2": return { Icon: CheckCircle2, color: "text-emerald-600", bg: "bg-emerald-100" };
    case "survivor_alert":  return { Icon: AlertTriangle, color: "text-orange-600", bg: "bg-orange-100" };
    case "drone_failure":   return { Icon: AlertTriangle, color: "text-red-600",    bg: "bg-red-100" };
    case "lifecycle":   return { Icon: Activity,       color: "text-cyan-600",   bg: "bg-cyan-100" };
    case "mission_end": return { Icon: Flag,           color: "text-green-600",  bg: "bg-green-100" };
    default:            return { Icon: Cpu,            color: "text-slate-500",  bg: "bg-slate-100" };
  }
}

interface ChainOfThoughtPanelProps {
  turns: ReasoningTurn[];
  isCommanderRevealed: (id: string) => boolean;
}

function ChainOfThoughtPanel({
  turns,
  isCommanderRevealed,
}: ChainOfThoughtPanelProps) {
  return (
    <section className="h-full min-h-[240px] rounded-2xl bg-gradient-to-br from-blue-100/70 via-sky-50/70 to-cyan-100/60 p-4 flex flex-col shadow-sm overflow-hidden">
      <div className="flex items-center gap-2 text-blue-600 mb-3">
        <Brain className="w-5 h-5" />
        <h3 className="text-[16px] font-extrabold uppercase tracking-wider font-mono">
          CHAIN_OF_THOUGHT
        </h3>
        <span className="ml-auto inline-flex items-center rounded-full bg-blue-100/85 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-blue-700">
          commander reasoning
        </span>
      </div>

      <div className="flex-1 min-h-0 overflow-y-auto styled-scrollbar pr-1 rounded-xl border border-dashed border-blue-300/70 bg-gradient-to-br from-blue-100/50 via-slate-50 to-emerald-100/40 p-3">
        {turns.length === 0 ? (
          <div className="h-full flex items-center justify-center text-center px-6">
            <p className="text-slate-600 text-xs leading-relaxed max-w-sm">
              Commander reasoning will appear here as the mission progresses.
            </p>
          </div>
        ) : (
          <div className="flex flex-col">
            <AnimatePresence initial={false}>
              {turns.map((turn, idx) => {
                const { Icon, color, bg } = getTurnIcon(turn.kind);
                const isLast = idx === turns.length - 1;
                return (
                  <div key={turn.id} className={`flex flex-row items-start gap-3 ${!isLast ? "pb-4" : ""}`}>
                    {/* Icon column with straight connector line */}
                    <div className="flex flex-col items-center flex-shrink-0 w-10 self-stretch">
                      <span className={`w-10 h-10 rounded-full flex items-center justify-center flex-shrink-0 ${bg} border-2 border-white shadow-md z-10`}>
                        <Icon className={`w-5 h-5 ${color}`} />
                      </span>
                      {!isLast && (
                        <div className="w-0.5 flex-1 bg-blue-300 mt-1" />
                      )}
                    </div>

                    {/* Box */}
                    <motion.div
                      initial={{ opacity: 0, y: 10 }}
                      animate={{ opacity: 1, y: 0 }}
                      transition={{ duration: 0.25, ease: "easeOut" }}
                      className="flex-1 rounded-lg border border-blue-200/80 bg-white/90 px-4 py-3 shadow-sm"
                    >
                      <div className="mb-2 flex items-center justify-between gap-2">
                        <span className="inline-flex items-center rounded-md bg-blue-600 px-2.5 py-0.5 text-[12px] font-bold uppercase tracking-wide text-white">
                          {turn.commander.name}
                        </span>
                        {turn.phase && (
                          <span
                            className={`inline-flex items-center rounded-md px-2.5 py-0.5 text-[12px] font-semibold uppercase tracking-wide ${
                              turn.phase === "scan_building"
                                ? "bg-amber-100 text-amber-700"
                                : "bg-emerald-100 text-emerald-700"
                            }`}
                          >
                            {turn.phase}
                          </span>
                        )}
                      </div>
                      {isCommanderRevealed(turn.id) ? (
                        <CotSummary turn={turn} />
                      ) : (
                        <ThinkingLine name={turn.commander.name} />
                      )}
                    </motion.div>
                  </div>
                );
              })}
            </AnimatePresence>
          </div>
        )}
      </div>
    </section>
  );
}

function CotSummary({ turn }: { turn: ReasoningTurn }) {
  return (
    <div className="text-[15px] leading-snug text-slate-800 space-y-1">
      <p className="font-medium">{turn.commander.reasoning}</p>
      {typeof turn.discoveredCount === "number" && (
        <p className="text-slate-700">
          {turn.discoveredCount} survivors confirmed.
        </p>
      )}
      {turn.assignmentSummary && (
        <p className="text-slate-700">
          <span className="font-semibold">Assignment:</span> {turn.assignmentSummary}.
        </p>
      )}
      <div className="flex items-center gap-1.5 flex-wrap">
        <span className="text-[11px] font-bold uppercase tracking-wider text-blue-600">MCP</span>
        <code className="rounded-md border border-blue-400 bg-blue-50 px-2 py-0.5 text-[13px] font-mono font-semibold text-blue-800">
          {turn.commander.mcp}
        </code>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// CHATBOX_SECTION — commander card → chain connector → grouped agent card
// ---------------------------------------------------------------------------

interface ChatboxPanelProps {
  turns: ReasoningTurn[];
  userMessages: UserMessage[];
  isCommanderRevealed: (id: string) => boolean;
  isGroupRevealed: (id: string) => boolean;
  draft: string;
  onDraftChange: (value: string) => void;
  onSend: (event: FormEvent<HTMLFormElement>) => void;
  onKeyDown: (event: KeyboardEvent<HTMLTextAreaElement>) => void;
  canSend: boolean;
}

function ChatboxPanel({
  turns,
  userMessages,
  isCommanderRevealed,
  isGroupRevealed,
  draft,
  onDraftChange,
  onSend,
  onKeyDown,
  canSend,
}: ChatboxPanelProps) {
  const scrollContainerRef = useRef<HTMLDivElement | null>(null);
  const messagesEndRef = useRef<HTMLDivElement | null>(null);
  const [isAtBottom, setIsAtBottom] = useState(true);
  const [unreadCount, setUnreadCount] = useState(0);
  const prevTurnsLenRef = useRef(turns.length);

  const handleScroll = useCallback(() => {
    const el = scrollContainerRef.current;
    if (!el) return;
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight <= 80;
    if (atBottom) {
      setIsAtBottom(true);
      setUnreadCount(0);
    } else {
      setIsAtBottom(false);
    }
  }, []);

  const scrollToBottom = useCallback(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
    setIsAtBottom(true);
    setUnreadCount(0);
  }, []);

  // Auto-scroll if at bottom; track unread when scrolled up.
  useEffect(() => {
    const newCount = turns.length - prevTurnsLenRef.current;
    prevTurnsLenRef.current = turns.length;
    if (newCount <= 0) return;
    if (isAtBottom) {
      messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
    } else {
      setUnreadCount((c) => c + newCount);
    }
  }, [turns.length, isAtBottom]);

  // Always scroll and clear unread on user send.
  useEffect(() => {
    if (userMessages.length === 0) return;
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
    setIsAtBottom(true);
    setUnreadCount(0);
  }, [userMessages]);

  return (
    <section className="relative h-full min-h-[240px] rounded-2xl bg-gradient-to-br from-blue-100/70 via-sky-50/75 to-cyan-100/65 flex flex-col overflow-hidden shadow-sm">
      <div className="px-4 py-3 bg-gradient-to-r from-blue-100/45 via-sky-100/40 to-transparent">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Bot className="w-5 h-5 text-blue-600" />
            <h3 className="text-[17px] font-extrabold uppercase tracking-wider text-blue-700 font-mono">
              WORKFLOW_SECTION
            </h3>
          </div>
          <span className="inline-flex items-center gap-1 rounded-full bg-emerald-100/85 px-2 py-0.5 text-[11px] font-semibold uppercase tracking-wide text-emerald-700">
            live preview
          </span>
        </div>
      </div>

      <div
        ref={scrollContainerRef}
        onScroll={handleScroll}
        className="flex-1 min-h-0 overflow-y-auto px-4 py-4 styled-scrollbar"
      >
        {turns.length === 0 ? (
          <div className="h-full flex items-center justify-center text-center text-slate-600 text-xs">
            Reasoning turns will appear here once the Commander dispatches the
            first task.
          </div>
        ) : (
          <div className="flex flex-col">
            {turns.map((turn, idx) => {
              const nextTurn = turns[idx + 1];
              const needsChainToNext =
                !turn.agentsOnly &&
                turn.agents.length === 0 &&
                nextTurn?.agentsOnly === true;
              return (
                <Fragment key={turn.id}>
                  <div className={needsChainToNext ? "mb-2" : "mb-6"}>
                    <TurnBlock
                      turn={turn}
                      commanderRevealed={isCommanderRevealed(turn.id)}
                      groupRevealed={isGroupRevealed(turn.id)}
                    />
                  </div>
                  {needsChainToNext && <ChainConnector variant="chat" />}
                </Fragment>
              );
            })}
          </div>
        )}

        {userMessages.length > 0 && (
          <div className="mt-4 flex flex-col gap-2">
            {userMessages.map((m) => (
              <div key={m.id} className="flex justify-end">
                <article className="max-w-[88%] rounded-2xl px-4 py-3 text-sm leading-relaxed bg-gradient-to-r from-blue-600 via-cyan-600 to-emerald-600 text-white shadow-[0_10px_24px_rgba(14,116,144,0.28)]">
                  <div className="mb-1 text-[10px] font-semibold uppercase tracking-wide text-white/80">
                    You
                  </div>
                  <p>{m.text}</p>
                </article>
              </div>
            ))}
          </div>
        )}

        <div ref={messagesEndRef} />
      </div>

      {/* Jump to latest button — appears when scrolled up */}
      {!isAtBottom && (
        <button
          onClick={scrollToBottom}
          className="absolute bottom-[76px] right-4 z-20 flex flex-col items-center gap-1"
          aria-label="Jump to latest"
        >
          {unreadCount > 0 && (
            <span className="px-2 py-0.5 rounded-full bg-blue-600 text-white text-[11px] font-bold shadow-lg leading-none">
              {unreadCount} new
            </span>
          )}
          <span className="flex items-center justify-center w-9 h-9 rounded-full bg-white/95 border border-blue-200 shadow-[0_4px_14px_rgba(0,0,0,0.15)] text-blue-600 hover:bg-blue-50 transition-colors">
            <ChevronDown className="w-5 h-5" />
          </span>
        </button>
      )}

      <form onSubmit={onSend} className="p-3 bg-gradient-to-r from-blue-100/40 via-sky-100/35 to-blue-50/10">
        <div className="rounded-2xl bg-gradient-to-br from-blue-50/95 via-sky-50/90 to-cyan-50/90 p-2.5 shadow-[0_8px_24px_rgba(15,23,42,0.08)]">
          <div className="flex items-end gap-2">
            <button
              type="button"
              onClick={() => undefined}
              className="rounded-xl bg-slate-100/90 p-2 text-slate-500 transition-all duration-200 hover:scale-105 hover:bg-slate-200/90 hover:text-slate-700"
              aria-label="Attach file"
              title="Attachments in next phase"
            >
              <Paperclip className="w-4 h-4" />
            </button>

            <textarea
              value={draft}
              onChange={(e) => onDraftChange(e.target.value)}
              onKeyDown={onKeyDown}
              rows={1}
              placeholder="Type commander instruction... (Enter to send, Shift+Enter for newline)"
              className="flex-1 resize-none rounded-xl bg-white/95 px-3 py-2.5 text-base text-slate-800 outline-none transition-all duration-200 focus:ring-2 focus:ring-blue-200"
              style={{ minHeight: "44px", maxHeight: "120px" }}
            />

            <button
              type="button"
              onClick={() => undefined}
              className="rounded-xl p-2 transition-all duration-200 hover:scale-105 bg-slate-100/90 text-slate-500 hover:bg-slate-200/90 hover:text-slate-700"
              aria-label="Voice command"
              title="Voice command in next phase"
            >
              <Mic className="w-4 h-4" />
            </button>

            <button
              type="submit"
              disabled={!canSend}
              className="inline-flex items-center gap-1.5 rounded-xl bg-gradient-to-r from-blue-600 to-cyan-600 px-3.5 py-2.5 text-sm font-semibold text-white shadow-[0_8px_18px_rgba(37,99,235,0.35)] transition-all duration-200 hover:scale-105 hover:shadow-[0_10px_22px_rgba(37,99,235,0.45)] active:scale-95 disabled:cursor-not-allowed disabled:opacity-50 disabled:hover:scale-100 disabled:hover:shadow-[0_8px_18px_rgba(37,99,235,0.35)]"
            >
              <Send className="w-3.5 h-3.5" />
              Send
            </button>
          </div>

          <div className="mt-2.5 flex items-center justify-between gap-3 text-[10px] text-slate-500">
            <div className="flex items-center gap-1.5">
              <Sparkles className="w-3.5 h-3.5 text-blue-500" />
              <span className="font-medium">Routing mode: commander to agent mesh (UI preview)</span>
            </div>
            <span className="font-mono text-[10px] uppercase tracking-wide text-slate-400">channel main.ops</span>
          </div>
        </div>
      </form>
    </section>
  );
}

// ---------------------------------------------------------------------------
// Turn block — commander → chain connector → grouped agent card
// ---------------------------------------------------------------------------

function TurnBlock({
  turn,
  commanderRevealed,
  groupRevealed,
}: {
  turn: ReasoningTurn;
  commanderRevealed: boolean;
  groupRevealed: boolean;
}) {
  if (turn.agentsOnly) {
    return (
      <motion.div
        initial={{ opacity: 0, y: 10 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.3, ease: "easeOut" }}
        className="flex flex-col items-stretch"
      >
        <AgentGroupCard turn={turn} revealed={groupRevealed} />
      </motion.div>
    );
  }
  return (
    <motion.div
      initial={{ opacity: 0, y: 10 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.3, ease: "easeOut" }}
      className="flex flex-col items-stretch"
    >
      <CommanderCard turn={turn} revealed={commanderRevealed} />

      {turn.agents.length > 0 && <ChainConnector variant="chat" />}

      {turn.agents.length > 0 && (
        <AgentGroupCard turn={turn} revealed={groupRevealed} />
      )}
    </motion.div>
  );
}

function CommanderCard({ turn, revealed }: { turn: ReasoningTurn; revealed: boolean }) {
  const isSurvivorAlert = turn.kind === "survivor_alert";
  const isFailure = turn.kind === "drone_failure";
  const isAlert = isSurvivorAlert || isFailure;
  const articleClass = isAlert
    ? "commander-alert-card relative rounded-2xl border-2 border-rose-400/90 bg-gradient-to-br from-rose-50 via-red-50 to-rose-100 px-4 py-3"
    : "rounded-2xl border border-red-200 bg-red-50/90 px-4 py-3 shadow-sm";
  const badgeClass = isAlert
    ? "inline-flex items-center gap-1 rounded-full bg-rose-600 px-2.5 py-0.5 text-[11px] font-bold uppercase tracking-wide text-white shadow-[0_0_10px_rgba(244,63,94,0.55)]"
    : "inline-flex items-center rounded-full bg-red-600 px-2 py-0.5 text-[11px] font-bold uppercase tracking-wide text-white";
  return (
    <article className={articleClass}>
      <div className="mb-1.5 flex items-center gap-2">
        <span className={badgeClass}>
          {isAlert && <span aria-hidden="true">⚠</span>}
          {turn.commander.name}
        </span>
        {isSurvivorAlert && (
          <span className="inline-flex items-center rounded-full bg-white/90 px-2 py-0.5 text-[10px] font-bold uppercase tracking-wider text-rose-700 border border-rose-300">
            Survivor Alert
          </span>
        )}
        {isFailure && (
          <span className="inline-flex items-center rounded-full bg-white/90 px-2 py-0.5 text-[10px] font-bold uppercase tracking-wider text-red-700 border border-red-300">
            Drone Failure
          </span>
        )}
        {turn.phase && (
          <span
            className={`inline-flex items-center rounded-full px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${
              turn.phase === "scan_building"
                ? "bg-amber-100 text-amber-700"
                : "bg-emerald-100 text-emerald-700"
            }`}
          >
            {turn.phase}
          </span>
        )}
      </div>
      {revealed ? (
        <StructuredBody
          reasoning={turn.commander.reasoning}
          mcp={turn.commander.mcp}
          accent={isAlert ? "alert" : "red"}
        />
      ) : (
        <ThinkingLine name={turn.commander.name} />
      )}
    </article>
  );
}

function AgentGroupCard({ turn, revealed }: { turn: ReasoningTurn; revealed: boolean }) {
  return (
    <article className="rounded-2xl border border-sky-200 bg-sky-50/90 px-4 py-3 shadow-sm">
      <div className="mb-2 flex items-center gap-2">
        <span className="inline-flex items-center rounded-full bg-sky-600 px-2 py-0.5 text-[11px] font-bold uppercase tracking-wide text-white">
          Agent Responses
        </span>
        <span className="text-[10px] text-sky-800/70 uppercase tracking-wide">
          {turn.agents.length} agent{turn.agents.length === 1 ? "" : "s"}
        </span>
      </div>

      {revealed ? (
        <div className="flex flex-col divide-y divide-sky-200/70">
          {turn.agents.map((a) => (
            <div key={a.id} className="py-2 first:pt-0 last:pb-0">
              <div className="mb-1 flex items-center gap-2">
                <span className="inline-flex items-center rounded-full bg-white px-2 py-0.5 text-[10px] font-bold uppercase tracking-wide text-sky-700 border border-sky-200">
                  {a.name}
                </span>
              </div>
              <StructuredBody reasoning={a.reasoning} mcp={a.mcp} accent="sky" />
            </div>
          ))}
        </div>
      ) : (
        <GroupThinking agents={turn.agents.map((a) => a.name)} />
      )}
    </article>
  );
}

function StructuredBody({
  reasoning,
  mcp,
  accent,
}: {
  reasoning: string;
  mcp: string;
  accent: "red" | "sky" | "alert";
}) {
  let label: { r: string; m: string };
  if (accent === "red") {
    label = { r: "text-red-700", m: "text-red-900 bg-red-100/70" };
  } else if (accent === "alert") {
    label = { r: "text-rose-700", m: "text-rose-900 bg-rose-100/80" };
  } else {
    label = { r: "text-sky-700", m: "text-sky-900 bg-sky-100/70" };
  }
  return (
    <div className="text-[15px] leading-relaxed">
      <div className="mb-1.5">
        <span className={`mr-1.5 text-[11px] font-bold uppercase tracking-wider ${label.r}`}>
          Reasoning
        </span>
        <span className="text-slate-800">{reasoning}</span>
      </div>
      <div className="flex items-center gap-1.5 flex-wrap">
        <span className={`text-[11px] font-bold uppercase tracking-wider ${label.r}`}>
          MCP
        </span>
        <code className={`rounded-md px-2 py-0.5 text-[13px] font-mono font-semibold border ${label.m} border-current/20 shadow-sm`}>
          {mcp}
        </code>
      </div>
    </div>
  );
}

function ThinkingLine({ name }: { name: string }) {
  return (
    <div className="flex items-center gap-2 text-[12px] text-slate-500">
      <span className="font-medium text-slate-600">{name}</span>
      <span>thinking</span>
      <span className="inline-flex items-center gap-0.5">
        <span className="h-1.5 w-1.5 rounded-full bg-slate-400 animate-bounce" />
        <span
          className="h-1.5 w-1.5 rounded-full bg-slate-400 animate-bounce"
          style={{ animationDelay: "0.15s" }}
        />
        <span
          className="h-1.5 w-1.5 rounded-full bg-slate-400 animate-bounce"
          style={{ animationDelay: "0.3s" }}
        />
      </span>
    </div>
  );
}

function GroupThinking({ agents }: { agents: string[] }) {
  const preview = agents.slice(0, 3).join(", ");
  const extra = agents.length > 3 ? ` +${agents.length - 3}` : "";
  return (
    <div className="flex items-center gap-2 text-[12px] text-slate-500">
      <span className="font-medium text-slate-600">{preview}{extra}</span>
      <span>coordinating</span>
      <span className="inline-flex items-center gap-0.5">
        <span className="h-1.5 w-1.5 rounded-full bg-sky-400 animate-bounce" />
        <span
          className="h-1.5 w-1.5 rounded-full bg-sky-400 animate-bounce"
          style={{ animationDelay: "0.15s" }}
        />
        <span
          className="h-1.5 w-1.5 rounded-full bg-sky-400 animate-bounce"
          style={{ animationDelay: "0.3s" }}
        />
      </span>
    </div>
  );
}

// Chain-style animated connector. `variant="chat"` is taller with larger
// links (Commander → Agent Responses). `variant="cot"` is compact.
function ChainConnector({ variant }: { variant: "cot" | "chat" }) {
  const linkCount = variant === "chat" ? 4 : 3;
  return (
    <div
      className={`flex flex-col items-center ${variant === "chat" ? "my-2" : "my-1"}`}
      aria-hidden="true"
    >
      {Array.from({ length: linkCount }).map((_, i) => (
        <span
          key={i}
          className={`chain-link ${variant === "chat" ? "chain-link--chat" : "chain-link--cot"}`}
          style={{ animationDelay: `${i * 0.15}s` }}
        />
      ))}
    </div>
  );
}
