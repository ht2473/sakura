// Правая панель чата Liquid Obsidian Glass:
// стеклянная колонка с мягким затуханием краёв скролла, выразительные бабблы Мастера и Сакуры,
// парящая стеклянная капсула поля ввода с неоновым фокусом и чипами быстрых фраз.
import { Check, CheckCheck, Clock3, Copy, Download, Mic, MicOff, PanelRightClose, PanelRightOpen, Search, Send, Trash2, Volume2, Zap } from "lucide-react";
import { type FormEvent, useEffect, useRef, useState } from "react";

import type { Message } from "../api/types";
import { bridge } from "../bridge";
import { usePrefs } from "../layout/prefs";
import { errorText, useApp } from "../store";
import { SakuraLogo } from "./SakuraLogo";
import { EmptyState, Loadable, timeHM } from "./ui";

export const DEFAULT_PROMPTS = ["Что у меня сегодня?", "Погода", "Включи музыку"];

const STATE_LABEL = { idle: "", listening: "слушаю…", thinking: "думаю…", speaking: "говорю…" } as const;

const SOURCE_LABEL: Record<NonNullable<Message["source"]>, string> = {
  mic: "микрофон", ui: "окно", e2e: "проверка", api: "API", server: "", system: "система",
};

/** Метка источника: сразу видно, сказано ли голосом, набрано в окне, в Telegram или отправлено проверкой. */
export function sourceLabel(m: Message): string {
  if (m.role === "system") return "система";
  if (m.channel === "telegram") return "Telegram";
  if (m.source) return SOURCE_LABEL[m.source];
  return m.role === "user" && m.channel === "voice" ? "микрофон" : "";
}

/** Цветная метка вида ответа. */
export function kindChip(m: Message): { text: string; tone: "accent" | "dim" | "error" } | null {
  switch (m.kind) {
    case "ack": case "template": return { text: "быстрый ответ", tone: "dim" };
    case "error": return { text: "ошибка", tone: "error" };
    case "proactive": return { text: "проактивно", tone: "accent" };
    case "command": return { text: "команда", tone: "dim" };
    default: return null;
  }
}

function Chip({ m }: { m: Message }) {
  const c = kindChip(m);
  if (!c) return null;
  const tone =
    c.tone === "error"
      ? "border-coral-alert/50 bg-coral-alert/15 text-coral-alert"
      : c.tone === "accent"
        ? "border-accent/35 bg-accent/15 text-accent-light"
        : "border-white/[0.10] bg-white/[0.04] text-ink-dim";
  return <span className={"rounded-full border px-2 py-px text-[10px] font-medium " + tone}>{c.text}</span>;
}

/** Копирует текст в буфер обмена (с запасным вариантом через textarea). */
async function copyToClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fallback ниже
  }
  try {
    const el = document.createElement("textarea");
    el.value = text;
    el.setAttribute("readonly", "");
    el.style.position = "fixed";
    el.style.opacity = "0";
    document.body.appendChild(el);
    el.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(el);
    return ok;
  } catch {
    return false;
  }
}

/** Кнопка копирования сообщения в буфер обмена (при наведении → галочка после копирования). */
function CopyControl({ text, onCopied }: { text: string; onCopied?(): void }) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<number | null>(null);
  useEffect(() => () => { if (timerRef.current !== null) window.clearTimeout(timerRef.current); }, []);
  if (!text) return null;
  const handleCopy = async () => {
    const ok = await copyToClipboard(text);
    if (!ok) return;
    setCopied(true);
    onCopied?.();
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => setCopied(false), 1500);
  };
  return (
    <button
      type="button"
      aria-label={copied ? "Скопировано" : "Копировать сообщение"}
      title={copied ? "Скопировано" : "Копировать сообщение"}
      onClick={() => void handleCopy()}
      className={
        "ml-1 transition-opacity hover:text-accent-light focus-visible:opacity-100 " +
        (copied ? "text-accent-light opacity-100" : "opacity-0 group-hover:opacity-100")
      }
    >
      {copied ? <Check size={11} /> : <Copy size={11} />}
    </button>
  );
}

/** Результат команды — приглушённой строкой «действие», без пузыря. */
function ActionLine({ m }: { m: Message }) {
  return (
    <div className={"group flex items-center gap-2 pl-9 text-xs " + (m.kind === "error" ? "text-coral-alert" : "text-ink-dim")} role="note">
      <Zap size={12} className="shrink-0 text-cyan-neural" />
      <span className="min-w-0 flex-1 select-text cursor-text truncate" title={m.text}>{m.text}</span>
      <Chip m={m} />
      <CopyControl text={m.text} />
      <span className="font-mono text-[10px] tabular-nums">{timeHM(m.ts)}</span>
    </div>
  );
}

/** Удаление сообщения из истории: значок при наведении → «Удалить?» Да/Нет. */
function DeleteControl({ m, onDelete }: { m: Message; onDelete?(id: string): void }) {
  const [ask, setAsk] = useState(false);
  if (!onDelete || m.pending || m.streaming || m.id.startsWith("local-") || m.id.startsWith("stream-")) return null;
  return ask ? (
    <span className="ml-2 inline-flex items-center gap-1 text-warn">Удалить?
      <button type="button" onClick={() => { setAsk(false); onDelete(m.id); }} className="underline">Да</button>
      <button type="button" onClick={() => setAsk(false)} className="text-ink-dim underline">Нет</button></span>
  ) : (
    <button type="button" aria-label="Удалить сообщение" onClick={() => setAsk(true)}
            className="ml-1 opacity-0 transition-opacity hover:text-warn group-hover:opacity-100"><Trash2 size={11} /></button>
  );
}

function Bubble({ m, onDelete }: { m: Message; onDelete?(id: string): void }) {
  const label = sourceLabel(m);
  if (m.role === "system" && (m.kind === "command" || m.kind === "error")) return <ActionLine m={m} />;
  if (m.role === "user") {
    return (
      <div className="group stage-in flex justify-end">
        <div className="max-w-[85%] rounded-2xl rounded-br-sm border border-accent/35 bg-gradient-to-br from-accent/[0.22] via-purple-neural/[0.18] to-panel2/85 px-4 py-2.5 text-sm text-ink shadow-[inset_0_1px_0_rgba(255,255,255,0.14),0_8px_24px_rgba(0,0,0,0.32)] backdrop-blur-md">
          <p className="select-text cursor-text whitespace-pre-wrap break-words leading-relaxed">{m.text}</p>
          <div className="mt-1.5 flex items-center justify-end gap-1.5 text-[10px] tabular-nums text-ink-dim">
            {label && <span className={m.source === "e2e" ? "text-accent-light" : ""} aria-label={`источник: ${label}`}>{label} ·</span>}
            <span className="font-mono">{timeHM(m.ts)}</span>
            {m.pending ? <Clock3 size={11} aria-label="отправляется" /> : <CheckCheck size={13} className="text-accent-light" aria-label="доставлено" />}
            <CopyControl text={m.text} />
            <DeleteControl m={m} onDelete={onDelete} />
          </div>
        </div>
      </div>
    );
  }
  if (m.role === "system") {
    return (
      <div className="group stage-in flex justify-center" aria-label="Системное сообщение">
        <div className="max-w-[90%] rounded-full border border-white/[0.07] bg-white/[0.04] px-3.5 py-1 text-center text-[11px] text-ink-dim backdrop-blur-md">
          <span className="select-text cursor-text text-ink/85">{m.text}</span> · <span className="font-mono tabular-nums">{timeHM(m.ts)}</span>
          <CopyControl text={m.text} />
          <DeleteControl m={m} onDelete={onDelete} />
        </div>
      </div>
    );
  }
  return (
    <div className="group stage-in flex items-end gap-2.5">
      <span className="mb-1 grid h-7 w-7 shrink-0 place-items-center rounded-xl border border-accent/25 bg-accent/10 shadow-[0_0_12px_rgba(255,100,164,0.22)]">
        <SakuraLogo size={20} />
      </span>
      <div className="max-w-[85%] rounded-2xl rounded-bl-sm border border-white/[0.08] border-l-2 border-l-accent/80 bg-gradient-to-br from-panel2/80 via-panel/85 to-panel/90 px-4 py-2.5 text-sm text-ink shadow-[inset_0_1px_0_rgba(255,255,255,0.08),0_10px_28px_rgba(0,0,0,0.34)] backdrop-blur-md">
        <div className="mb-1 flex items-center gap-1.5 text-xs font-semibold tracking-wide text-accent-light">
          Sakura <Chip m={m} />
        </div>
        {m.kind === "voice_only" ? (
          <p className="flex select-text cursor-text items-center gap-1.5 italic text-ink-dim"><Volume2 size={14} /> {m.text}</p>
        ) : (
          <p className="select-text cursor-text whitespace-pre-wrap break-words leading-relaxed text-ink/95">
            {m.text}
            {m.streaming ? <span className="ml-0.5 inline-block animate-pulse text-accent-light">▍</span> : null}
          </p>
        )}
        <div className="mt-1.5 flex items-center justify-end gap-1 text-[10px] tabular-nums text-ink-dim">
          {label && `${label} · `}
          <span className="font-mono">{timeHM(m.ts)}</span>
          <CopyControl text={m.text} />
          <DeleteControl m={m} onDelete={onDelete} />
        </div>
      </div>
    </div>
  );
}

export function Chat({ onCollapse }: { onCollapse(): void }) {
  const chat = useApp((s) => s.chat);
  const showCommands = usePrefs((p) => p.showCommandResults);
  const saved = useApp((s) => s.settings?.quick_prompts);
  const prompts = saved?.length ? saved : DEFAULT_PROMPTS;
  const sendText = useApp((s) => s.sendText);
  const loadHistory = useApp((s) => s.loadHistory);
  const noHistory = useApp((s) => s.historyUnsupported);
  const coreState = useApp((s) => s.coreState);
  const mic = useApp((s) => s.settings?.mic_enabled ?? true);
  const listenNow = useApp((s) => s.listenNow);
  const toggleMic = useApp((s) => s.toggleMic);
  const chatMore = useApp((s) => s.chatMore);
  const loadOlder = useApp((s) => s.loadOlder);
  const searchHistory = useApp((s) => s.searchHistory);
  const deleteMessage = useApp((s) => s.deleteMessage);
  const [text, setText] = useState("");
  const [searchOpen, setSearchOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [found, setFound] = useState<Message[] | null>(null);
  const [note, setNote] = useState<string | null>(null);

  const runSearch = async (e?: FormEvent) => {
    e?.preventDefault();
    if (!query.trim()) { setFound(null); return; }
    try { setFound(await searchHistory(query.trim())); setNote(null); } catch (err) { setNote(errorText(err)); }
  };
  const remove = async (id: string) => {
    try { await deleteMessage(id); setFound((f) => f?.filter((m) => m.id !== id) ?? null); } catch (err) { setNote(errorText(err)); }
  };
  const older = async () => {
    try { await loadOlder(); } catch (err) { setNote(errorText(err)); }
  };
  const exportChat = async () => {
    const lines = chat.data.map((m) => `[${new Date(m.ts * 1000).toLocaleString()}] ${m.role === "user" ? "Вы" : m.role === "system" ? "Система" : "Sakura"}: ${m.text}`);
    const ok = await bridge().exportChat(lines.join("\n"));
    setNote(ok ? "Переписка сохранена в файл" : null);
  };
  const listRef = useRef<HTMLDivElement>(null);
  const latestText = chat.data.at(-1)?.text;

  useEffect(() => {
    const el = listRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [chat.data.length, latestText]);

  const submit = (e?: FormEvent) => {
    e?.preventDefault();
    if (!text.trim()) return;
    void sendText(text);
    setText("");
  };

  return (
    <section aria-label="Чат" className="liquid-glass flex h-full min-w-0 flex-col overflow-hidden rounded-card">
      <header className="flex h-12 shrink-0 items-center gap-2 border-b border-white/[0.05] bg-white/[0.015] px-5">
        <h2 className="text-[11px] font-semibold uppercase tracking-[0.16em] text-ink/90">Чат</h2>
        {coreState !== "idle" && (
          <span className="rounded-full border border-accent/35 bg-accent/15 px-2 py-0.5 text-[10px] font-medium text-accent-light">
            {STATE_LABEL[coreState]}
          </span>
        )}
        <button type="button" onClick={() => { setSearchOpen(!searchOpen); setFound(null); }} aria-label="Поиск по переписке"
                title="Поиск по переписке" className="ml-auto grid h-8 w-8 place-items-center rounded-xl text-ink-dim transition-colors hover:bg-white/[0.08] hover:text-ink">
          <Search size={15} />
        </button>
        <button type="button" onClick={() => void exportChat()} aria-label="Экспорт переписки" title="Сохранить переписку в файл"
                className="grid h-8 w-8 place-items-center rounded-xl text-ink-dim transition-colors hover:bg-white/[0.08] hover:text-ink">
          <Download size={15} />
        </button>
        <button type="button" onClick={onCollapse} aria-label="Свернуть чат" title="Свернуть чат"
                className="grid h-8 w-8 place-items-center rounded-xl text-ink-dim transition-colors hover:bg-white/[0.08] hover:text-ink">
          <PanelRightClose size={16} />
        </button>
      </header>

      {searchOpen && (
        <form onSubmit={(e) => void runSearch(e)} className="mx-4 mt-2.5 flex gap-2">
          <input value={query} onChange={(e) => setQuery(e.target.value)} aria-label="Искать в переписке" placeholder="Искать в переписке…"
                 autoFocus className="liquid-input min-w-0 flex-1 rounded-xl px-3 py-1.5 text-xs text-ink outline-none placeholder:text-ink-dim" />
          <button type="submit" className="liquid-pill rounded-xl px-3.5 text-xs font-medium text-ink hover:border-accent/45 hover:text-accent-light">Найти</button>
        </form>
      )}
      {note && <div role="status" className="mx-4 mt-2 text-xs text-accent-light">{note}</div>}
      {noHistory && (
        <div className="liquid-subcard mx-4 mt-2 rounded-xl px-3 py-1.5 text-xs text-ink-dim">
          История переписки: сервер не поддерживает — видны сообщения с момента запуска
        </div>
      )}

      <div ref={listRef} className="chat-scroll-fade flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto px-4 py-4" aria-live="polite">
        {found ? (
          <div aria-label="Результаты поиска" className="flex flex-col gap-3">
            <div className="text-xs text-ink-dim">Найдено: {found.length}</div>
            {found.map((m) => <Bubble key={m.id} m={m} onDelete={(id) => void remove(id)} />)}
          </div>
        ) : (
        <Loadable status={chat.status} error={chat.error} onRetry={() => void loadHistory()} lines={5}>
          {chatMore && !noHistory && (
            <button type="button" onClick={() => void older()}
                    className="liquid-pill self-center rounded-full px-3.5 py-1 text-xs text-ink-dim transition-colors hover:border-accent/40 hover:text-ink">
              Загрузить раньше
            </button>
          )}
          {chat.data.length === 0 ? (
            <EmptyState text="Здесь будет ваша переписка. Напишите или скажите «Сакура…»" />
          ) : (
            chat.data.filter((m) => showCommands || m.kind !== "command").map((m) => (
              <Bubble key={m.id} m={m} onDelete={noHistory ? undefined : (id) => void remove(id)} />))
          )}
        </Loadable>
        )}
      </div>

      {/* Чипы быстрых фраз */}
      <div className="flex flex-wrap gap-1.5 px-4 pt-1">
        {prompts.map((p) => (
          <button
            key={p}
            type="button"
            onClick={() => void sendText(p)}
            className="rounded-full border border-white/[0.08] bg-white/[0.03] px-3 py-1 text-xs text-ink-dim backdrop-blur-md transition-all duration-200 hover:border-accent/45 hover:bg-accent/10 hover:text-ink hover:shadow-[0_0_14px_rgba(255,100,164,0.20)] active:scale-95"
          >
            {p}
          </button>
        ))}
      </div>

      {/* Парящая стеклянная капсула ввода */}
      <form
        onSubmit={submit}
        className="liquid-input m-4 flex items-center gap-2 rounded-2xl p-1.5 shadow-[0_10px_28px_rgba(0,0,0,0.40)]"
      >
        <button
          type="button"
          onClick={() => void (mic ? listenNow() : toggleMic())}
          aria-label={mic ? "Говорить" : "Включить микрофон"}
          title={mic ? "Говорить сейчас" : "Микрофон выключен — включить"}
          className={
            "grid h-9 w-9 shrink-0 place-items-center rounded-xl transition-all duration-200 active:scale-95 " +
            (coreState === "listening"
              ? "bg-accent-grad text-white shadow-[0_0_18px_rgba(255,100,164,0.65)]"
              : "text-ink-dim hover:bg-white/[0.07] hover:text-ink")
          }
        >
          {mic ? <Mic size={17} /> : <MicOff size={17} className="text-coral-alert" />}
        </button>
        <input
          value={text}
          onChange={(e) => setText(e.target.value)}
          placeholder="Написать сообщение…"
          aria-label="Сообщение"
          className="min-w-0 flex-1 bg-transparent text-sm text-ink outline-none placeholder:text-ink-dim/75 focus-visible:shadow-none"
        />
        <button
          type="submit"
          aria-label="Отправить"
          disabled={!text.trim()}
          className="grid h-9 w-9 shrink-0 place-items-center rounded-xl bg-accent-grad text-white shadow-[0_0_18px_rgba(255,100,164,0.48)] transition-all duration-200 hover:brightness-110 active:scale-95 disabled:opacity-35 disabled:shadow-none"
        >
          <Send size={15} />
        </button>
      </form>
    </section>
  );
}

/** Свёрнутый чат — узкая стеклянная полоса с кнопкой «развернуть». */
export function ChatStrip({ onExpand }: { onExpand(): void }) {
  const unread = useApp((s) => s.coreState !== "idle");
  return (
    <section aria-label="Чат свёрнут" className="liquid-glass flex h-full flex-col items-center rounded-card py-4">
      <button type="button" onClick={onExpand} aria-label="Развернуть чат" title="Развернуть чат"
              className="grid h-9 w-9 place-items-center rounded-xl text-ink-dim transition-colors hover:bg-white/[0.08] hover:text-ink">
        <PanelRightOpen size={18} />
      </button>
      {unread && <span className="mt-3 h-2 w-2 rounded-full bg-accent shadow-[0_0_10px_#FF64A4]" aria-hidden="true" />}
    </section>
  );
}
