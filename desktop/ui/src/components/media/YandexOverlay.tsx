// Экран Яндекс.Музыки поверх приложения: открывается по команде Сакуры
// («открой плейлисты», «найди…», «покажи текст песни») и закрывается крестиком или Esc.
// Для LRC-текстов работает живое караоке с подсветкой строки и перемоткой по клику.
import { X } from "lucide-react";
import { useEffect, useMemo, useRef } from "react";

import { useMusic } from "../../media/MediaContext";
import { fmtTime, type LyricLine } from "../../media/types";
import { MusicView } from "./MusicView";

function SyncedLyrics({ lines }: { lines: LyricLine[] }) {
  const position = useMusic((s) => s.position);
  const seek = useMusic((s) => s.seek);
  const activeRef = useRef<HTMLButtonElement | null>(null);

  const activeIdx = useMemo(() => {
    let idx = -1;
    for (let i = 0; i < lines.length; i++) {
      if (lines[i]!.time <= position + 0.15) idx = i;
      else break;
    }
    return idx;
  }, [lines, position]);

  useEffect(() => {
    if (activeIdx >= 0 && activeRef.current && typeof activeRef.current.scrollIntoView === "function") {
      activeRef.current.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }, [activeIdx]);

  return (
    <div className="min-h-0 flex-1 space-y-1.5 overflow-y-auto px-2 py-4">
      {lines.map((line, i) => {
        const active = i === activeIdx;
        const past = activeIdx >= 0 && i < activeIdx;
        return (
          <button
            key={`${line.time}-${i}`}
            ref={active ? activeRef : null}
            type="button"
            onClick={() => seek(line.time)}
            className={
              "group flex w-full items-baseline gap-3 rounded-xl px-3 py-1.5 text-left transition-all " +
              (active
                ? "border border-accent/35 bg-accent/[0.14] text-lg font-semibold text-accent-light shadow-[0_0_20px_rgba(255,100,164,0.20)]"
                : past
                  ? "border border-transparent text-sm text-ink-dim/70 hover:bg-white/[0.04] hover:text-ink"
                  : "border border-transparent text-sm text-ink/85 hover:bg-white/[0.04] hover:text-ink")
            }
          >
            <span className="shrink-0 font-mono text-[11px] tabular-nums text-ink-dim/60 group-hover:text-ink-dim">
              {fmtTime(line.time)}
            </span>
            <span className="leading-snug">{line.text || "♪"}</span>
          </button>
        );
      })}
    </div>
  );
}

export function YandexOverlay() {
  const show = useMusic((s) => s.yandexShow);
  const close = useMusic((s) => s.setYandexShow);

  useEffect(() => {
    if (!show) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") close(null); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [show, close]);

  if (!show) return null;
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
          <span className="rounded-full border border-accent/35 bg-accent/[0.12] px-2 py-0.5 text-[10px] font-medium uppercase tracking-wider text-accent-light">
            караоке
          </span>
        )}
        <button type="button" aria-label="Закрыть" onClick={() => close(null)} className="text-ink-dim hover:text-ink"><X size={18} /></button>
      </header>
      {synced ? (
        <SyncedLyrics lines={show.lines!} />
      ) : lyrics ? (
        <pre className="min-h-0 flex-1 overflow-y-auto whitespace-pre-wrap font-sans text-sm leading-relaxed text-ink">{show.text}</pre>
      ) : (
        // key: новая команда открывает экран заново с новым запросом
        <div className="flex min-h-0 flex-1"><MusicView key={`${show.view}|${show.q ?? ""}`} initialView="yandex" initialQuery={show.q ?? ""} initialYandex={show.view === "playlists" ? "playlists" : undefined} /></div>
      )}
    </div>
  );
}
