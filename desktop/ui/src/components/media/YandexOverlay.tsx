// Экран Яндекс.Музыки поверх приложения: открывается по команде Сакуры
// («открой плейлисты», «найди…», «покажи текст песни») и закрывается крестиком или Esc.
// Для LRC-текстов работает живое караоке с подсветкой строки, перемоткой по клику
// и режимом «Сакура, подпевай» (вокальный режим Gemini Live SING_SYSTEM).
import { Mic2, Music2, X } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { useMediaClient, useMusic } from "../../media/MediaContext";
import { fmtTime, type LyricLine, type YandexShow } from "../../media/types";
import { MusicView } from "./MusicView";

const SING_COOLDOWN_MS = 4500;

function SyncedLyrics({ lines, singAlong }: { lines: LyricLine[]; singAlong: boolean }) {
  const client = useMediaClient();
  const position = useMusic((s) => s.position);
  const status = useMusic((s) => s.status);
  const seek = useMusic((s) => s.seek);
  const activeRef = useRef<HTMLDivElement | null>(null);
  const lastSingAtRef = useRef(0);
  const lastLineIdxRef = useRef(-1);
  const [singingIdx, setSingingIdx] = useState<number | null>(null);

  const activeIdx = useMemo(() => {
    let idx = -1;
    for (let i = 0; i < lines.length; i++) {
      if (lines[i]!.time <= position + 0.15) idx = i;
      else break;
    }
    return idx;
  }, [lines, position]);

  const singLine = useCallback(async (idx: number) => {
    const text = lines[idx]?.text?.trim();
    if (!text) return;
    lastSingAtRef.current = Date.now();
    setSingingIdx(idx);
    try {
      await client.call("sing_line", { text });
    } catch {
      // Если сервер временно недоступен — не ломаем караоке.
    }
  }, [client, lines]);

  useEffect(() => {
    if (activeIdx >= 0 && activeRef.current && typeof activeRef.current.scrollIntoView === "function") {
      activeRef.current.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }, [activeIdx]);

  // Авто-подпевка: при смене строки с кулдауном, чтобы не наслаивать фразы друг на друга.
  useEffect(() => {
    if (!singAlong || status !== "playing" || activeIdx < 0) return;
    if (activeIdx === lastLineIdxRef.current) return;
    lastLineIdxRef.current = activeIdx;
    const now = Date.now();
    if (now - lastSingAtRef.current < SING_COOLDOWN_MS) return;
    void singLine(activeIdx);
  }, [activeIdx, singAlong, status, singLine]);

  useEffect(() => {
    if (!singAlong) lastLineIdxRef.current = -1;
  }, [singAlong]);

  return (
    <div className="min-h-0 flex-1 space-y-1.5 overflow-y-auto px-2 py-4">
      {lines.map((line, i) => {
        const active = i === activeIdx;
        const past = activeIdx >= 0 && i < activeIdx;
        const isSinging = singingIdx === i;
        return (
          <div
            key={`${line.time}-${i}`}
            ref={active ? activeRef : null}
            className={
              "group flex w-full items-center gap-2 rounded-xl px-2 py-1 transition-all " +
              (active
                ? "border border-accent/35 bg-accent/[0.14] shadow-[0_0_20px_rgba(255,100,164,0.20)]"
                : "border border-transparent hover:bg-white/[0.04]")
            }
          >
            <button
              type="button"
              onClick={() => seek(line.time)}
              className="flex min-w-0 flex-1 items-baseline gap-3 py-0.5 text-left"
            >
              <span className="shrink-0 font-mono text-[11px] tabular-nums text-ink-dim/60 group-hover:text-ink-dim">
                {fmtTime(line.time)}
              </span>
              <span
                className={
                  "leading-snug " +
                  (active
                    ? "text-lg font-semibold text-accent-light"
                    : past
                      ? "text-sm text-ink-dim/70 group-hover:text-ink"
                      : "text-sm text-ink/85 group-hover:text-ink")
                }
              >
                {line.text || "♪"}
              </span>
            </button>
            {line.text.trim() && (
              <button
                type="button"
                title="Пусть Сакура споёт эту строку"
                aria-label={`Спеть строку: ${line.text}`}
                onClick={() => void singLine(i)}
                className={
                  "grid h-7 w-7 shrink-0 place-items-center rounded-full transition-all " +
                  (isSinging
                    ? "bg-accent/25 text-accent-light opacity-100"
                    : "text-ink-dim opacity-0 hover:bg-white/[0.08] hover:text-accent-light focus:opacity-100 group-hover:opacity-100")
                }
              >
                <Music2 size={14} />
              </button>
            )}
          </div>
        );
      })}
    </div>
  );
}

export function YandexOverlay() {
  const show = useMusic((s) => s.yandexShow);
  if (!show) return null;
  // Подпевание действует только пока открыт экран текста песни.
  return <OverlayContent key={show.view} show={show} />;
}

function OverlayContent({ show }: { show: YandexShow }) {
  const close = useMusic((s) => s.setYandexShow);
  const [singAlong, setSingAlong] = useState(false);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") close(null); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [close]);

  const lyrics = show.view === "lyrics";
  const synced = lyrics && show.synced && show.lines && show.lines.length > 0;
  return (
    <div role="dialog" aria-modal="true" aria-label={lyrics ? "Текст песни" : "Яндекс Музыка"}
         className="fixed inset-6 z-50 flex min-h-0 flex-col rounded-panel border border-line bg-panel p-4 shadow-soft">
      <header className="mb-3 flex items-center gap-2 border-b border-white/[0.06] pb-2">
        <h2 className="min-w-0 flex-1 truncate text-sm font-semibold text-ink">
          {lyrics ? show.title : "Яндекс Музыка"}
        </h2>
        {synced && (
          <>
            <button
              type="button"
              onClick={() => setSingAlong((v) => !v)}
              title="Сакура подпевает своим голосом в такт смене строк (своя мелодия, без синхрона по BPM)"
              className={
                "flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] font-medium transition-all " +
                (singAlong
                  ? "border-accent/55 bg-accent/25 text-accent-light shadow-[0_0_14px_rgba(255,100,164,0.3)]"
                  : "border-white/[0.12] bg-white/[0.04] text-ink-dim hover:border-accent/40 hover:text-ink")
              }
            >
              <Mic2 size={12} /> {singAlong ? "Сакура подпевает" : "Подпевать"}
            </button>
            <span className="rounded-full border border-accent/35 bg-accent/[0.12] px-2 py-0.5 text-[10px] font-medium uppercase tracking-wider text-accent-light">
              караоке
            </span>
          </>
        )}
        <button type="button" aria-label="Закрыть" onClick={() => close(null)} className="text-ink-dim hover:text-ink"><X size={18} /></button>
      </header>
      {synced ? (
        <SyncedLyrics lines={show.lines!} singAlong={singAlong} />
      ) : lyrics ? (
        <pre className="min-h-0 flex-1 overflow-y-auto whitespace-pre-wrap font-sans text-sm leading-relaxed text-ink">{show.text}</pre>
      ) : (
        // key: новая команда открывает экран заново с новым запросом
        <div className="flex min-h-0 flex-1"><MusicView key={`${show.view}|${show.q ?? ""}`} initialView="yandex" initialQuery={show.q ?? ""} initialYandex={show.view === "playlists" ? "playlists" : undefined} /></div>
      )}
    </div>
  );
}
