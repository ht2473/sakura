// Плавающий прозрачный 3D ПК-Орб (?view=orb):
// - Нативный 3D Neural Swarm Орб, синхронизированный с Zustand-стором (state, level, chat)
// - Перетаскивание мышью с мягким прилипанием к краям экрана и сохранением позиции/размера
// - Короткий клик ЛКМ (<5px): в speaking → стоп речи (barge-in); в idle → Tap-to-Talk
// - Двойной клик: развернуть главное окно Sakura v1.0.0
// - ПКМ: стеклянная мини-карточка (Открыть дашборд, Говорить, Размер S/M/L, Скрыть)
// - Выезжающая с внутренней стороны экрана стеклянная HUD-капсула (исчезает через 4.5с в idle)
import { EyeOff, LayoutDashboard, Mic, Square, X } from "lucide-react";
import { type PointerEvent as ReactPointerEvent, useEffect, useRef, useState } from "react";

import { Providers } from "../App";
import { bridge } from "../bridge";
import type { CoreVisualState } from "../core-gfx/coreFrame";
import { SakuraNeuralOrb } from "../core-gfx/SakuraNeuralOrb";
import { STATE_STYLE } from "../core-gfx/stateStyle";
import { useApp } from "../store";

type OrbSize = "S" | "M" | "L";
const ORB_PX: Record<OrbSize, number> = { S: 136, M: 176, L: 224 };
const DRAG_THRESHOLD_PX = 5;
const HUD_IDLE_HIDE_MS = 4500;
const HUD_EXTRA_W = 292;
const MENU_EXTRA_W = 228;

function FloatingOrbInner() {
  const link = useApp((s) => s.link);
  const serverOnline = useApp((s) => s.server.online);
  const coreState = useApp((s) => s.coreState);
  const getLevel = useApp((s) => s.getLevel);
  const listenNow = useApp((s) => s.listenNow);
  const stopSpeaking = useApp((s) => s.stopSpeaking);
  const chat = useApp((s) => s.chat.data);

  const visual: CoreVisualState = link === "open" && serverOnline ? coreState : "offline";
  const st = STATE_STYLE[visual];

  const [size, setSize] = useState<OrbSize>("M");
  const [side, setSide] = useState<"left" | "right">("left");
  const [menuOpen, setMenuOpen] = useState(false);
  const [hudVisible, setHudVisible] = useState(visual !== "idle" && visual !== "offline");
  const [hudFading, setHudFading] = useState(false);
  const [hudReply, setHudReply] = useState<string>("");

  const [mountTs] = useState(() => Date.now() / 1000);
  const [lastReply, setLastReply] = useState<{ id: string; text: string } | null>(null);
  const [previousVisual, setPreviousVisual] = useState(visual);
  const hideTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const fadeTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const clickTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const dragRef = useRef<{
    active: boolean;
    moved: boolean;
    startX: number;
    startY: number;
    pointerId: number;
  }>({ active: false, moved: false, startX: 0, startY: 0, pointerId: -1 });

  // Прозрачный фон окна (?view=orb использует тот же класс stage).
  useEffect(() => {
    document.documentElement.classList.add("stage");
    void bridge().orb.getState().then((s) => {
      setSize(s.size);
      setSide(s.side);
    });
    return bridge().orb.onState((s) => {
      setSize(s.size);
      setSide(s.side);
    });
  }, []);

  // Отслеживаем свежие ответы Сакуры для HUD-капсулы.
  const latestAssistant = [...chat].reverse().find(
    (m) => m.role === "assistant" && m.kind !== "command" && m.kind !== "voice_only" && Boolean(m.text.trim()),
  );

  // Remember the observed message independently of the visible caption.
  // Clearing the HUD must never replay a previous turn while listening.
  if (latestAssistant && (latestAssistant.id !== lastReply?.id || latestAssistant.text !== lastReply.text)) {
    setLastReply({ id: latestAssistant.id, text: latestAssistant.text });
    if ((lastReply || latestAssistant.ts >= mountTs - 2) && visual !== "offline" && visual !== "listening") {
      setHudReply(latestAssistant.text);
      setHudVisible(true);
      setHudFading(false);
    }
  }

  if (previousVisual !== visual) {
    setPreviousVisual(visual);
    if (visual === "offline" || visual === "listening") setHudReply("");
    if (visual !== "idle") {
      setHudVisible(visual !== "offline");
      setHudFading(false);
    }
  }

  useEffect(() => {
    if (visual === "idle" && hudVisible) {
      fadeTimerRef.current = setTimeout(() => setHudFading(true), HUD_IDLE_HIDE_MS - 450);
      hideTimerRef.current = setTimeout(() => {
        setHudVisible(false);
        setHudFading(false);
      }, HUD_IDLE_HIDE_MS);
    }

    return () => {
      if (hideTimerRef.current) clearTimeout(hideTimerRef.current);
      if (fadeTimerRef.current) clearTimeout(fadeTimerRef.current);
    };
  }, [visual, hudVisible, hudReply]);

  // Синхронизируем размер прозрачного окна Electron под выезжающую HUD-капсулу или меню.
  useEffect(() => {
    const orbPx = ORB_PX[size];
    const expanded = menuOpen || hudVisible;
    const extraW = menuOpen ? Math.max(MENU_EXTRA_W, hudVisible ? HUD_EXTRA_W : 0) : hudVisible ? HUD_EXTRA_W : 0;
    const extraH = menuOpen ? Math.max(0, 210 - orbPx) : 0;
    void bridge().orb.setExpanded(expanded, extraW, extraH).then(setSide);
  }, [menuOpen, hudVisible, size]);

  useEffect(() => () => {
    if (clickTimerRef.current) clearTimeout(clickTimerRef.current);
  }, []);

  const orbPx = ORB_PX[size];

  const onPointerDown = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    dragRef.current = {
      active: true,
      moved: false,
      startX: e.screenX,
      startY: e.screenY,
      pointerId: e.pointerId,
    };
    bridge().orb.dragStart();
  };

  const onPointerMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    const d = dragRef.current;
    if (!d.active) return;
    const dx = e.screenX - d.startX;
    const dy = e.screenY - d.startY;
    if (!d.moved && Math.hypot(dx, dy) >= DRAG_THRESHOLD_PX) {
      d.moved = true;
      setMenuOpen(false);
    }
    if (d.moved) {
      bridge().orb.dragMove(dx, dy);
    }
  };

  const onPointerUp = (e: ReactPointerEvent<HTMLDivElement>) => {
    const d = dragRef.current;
    if (!d.active) return;
    d.active = false;
    try { e.currentTarget.releasePointerCapture(d.pointerId); } catch { /* ignore */ }

    if (d.moved) {
      void bridge().orb.dragEnd().then(setSide);
      return;
    }

    // Короткий клик ЛКМ (<5px): в speaking — мгновенный barge-in; в idle — Tap-to-Talk (с учётом dblclick).
    setMenuOpen(false);
    if (visual === "speaking") {
      void stopSpeaking();
      return;
    }
    if (visual === "idle") {
      if (clickTimerRef.current) clearTimeout(clickTimerRef.current);
      clickTimerRef.current = setTimeout(() => {
        clickTimerRef.current = null;
        void listenNow();
      }, 210);
    }
  };

  const onDoubleClick = () => {
    if (clickTimerRef.current) {
      clearTimeout(clickTimerRef.current);
      clickTimerRef.current = null;
    }
    setMenuOpen(false);
    void bridge().orb.focusMain();
  };

  const hudTitle =
    visual === "listening" ? "Слушаю…"
    : visual === "thinking" ? "Думаю / ищу…"
    : visual === "speaking" ? "Сакура говорит"
    : "Сакура";

  const hudText = hudReply || st.hudStatus;
  const isLeft = side === "left";

  const panelNode = menuOpen ? (
    <div
      role="menu"
      aria-label="Меню плавающего Орба"
      className="stage-in w-[212px] shrink-0 rounded-2xl border p-2 text-xs text-ink backdrop-blur-2xl"
      style={{
        background: "linear-gradient(155deg, rgba(16, 11, 26, 0.92), rgba(7, 5, 12, 0.94))",
        borderColor: `${st.color}44`,
        boxShadow: `0 16px 40px rgba(0, 0, 0, 0.65), 0 0 24px ${st.glow}, inset 0 1px 0 rgba(255, 255, 255, 0.12)`,
      }}
    >
      <div className="mb-1.5 flex items-center justify-between px-2 py-1">
        <span className="flex items-center gap-1.5 font-display text-[10px] tracking-[0.26em] text-ink/90">
          <span className="h-1.5 w-1.5 rounded-full" style={{ background: st.color, boxShadow: `0 0 8px ${st.color}` }} />
          SAKURA
        </span>
        <button
          type="button"
          aria-label="Закрыть меню"
          onClick={() => setMenuOpen(false)}
          className="rounded-lg p-0.5 text-ink-dim hover:bg-white/10 hover:text-ink"
        >
          <X size={12} />
        </button>
      </div>
      <div className="flex flex-col gap-1">
        <button
          type="button"
          role="menuitem"
          onClick={() => { setMenuOpen(false); void bridge().orb.focusMain(); }}
          className="flex items-center gap-2 rounded-xl px-2.5 py-2 text-left text-ink transition-colors hover:bg-white/[0.08]"
        >
          <LayoutDashboard size={14} style={{ color: st.color }} />
          Открыть дашборд
        </button>
        <button
          type="button"
          role="menuitem"
          onClick={() => {
            setMenuOpen(false);
            if (visual === "speaking") void stopSpeaking();
            else void listenNow();
          }}
          className="flex items-center gap-2 rounded-xl px-2.5 py-2 text-left text-ink transition-colors hover:bg-white/[0.08]"
        >
          {visual === "speaking"
            ? <Square size={13} style={{ color: st.color }} />
            : <Mic size={14} style={{ color: st.color }} />}
          {visual === "speaking" ? "Остановить речь" : "Говорить"}
        </button>
        <div className="my-0.5 h-px bg-white/[0.07]" />
        <div className="flex items-center justify-between px-2 py-1">
          <span className="text-[11px] text-ink-dim">Размер</span>
          <div className="flex items-center gap-1 rounded-xl border border-white/[0.08] bg-black/40 p-0.5">
            {(["S", "M", "L"] as const).map((sz) => (
              <button
                key={sz}
                type="button"
                aria-pressed={size === sz}
                onClick={() => void bridge().orb.setSize(sz).then((r) => { setSize(r.size); setSide(r.side); })}
                className={
                  "rounded-lg px-2 py-0.5 text-[11px] font-medium transition-all " +
                  (size === sz
                    ? "bg-white/15 text-white shadow-[0_0_10px_rgba(255,100,164,0.35)]"
                    : "text-ink-dim hover:text-ink")
                }
              >
                {sz}
              </button>
            ))}
          </div>
        </div>
        <button
          type="button"
          role="menuitem"
          onClick={() => { setMenuOpen(false); void bridge().orb.hide(); }}
          className="flex items-center gap-2 rounded-xl px-2.5 py-2 text-left text-ink-dim transition-colors hover:bg-white/[0.08] hover:text-accent"
        >
          <EyeOff size={14} />
          Скрыть Орб
        </button>
      </div>
    </div>
  ) : hudVisible ? (
    <div
      role="status"
      aria-live="polite"
      className={
        "w-[276px] shrink-0 rounded-2xl border px-3.5 py-2.5 backdrop-blur-2xl transition-all duration-500 " +
        (hudFading ? "scale-95 opacity-0" : "scale-100 opacity-100 stage-in")
      }
      style={{
        background: "linear-gradient(145deg, rgba(16, 11, 26, 0.86), rgba(7, 5, 12, 0.90))",
        borderColor: `${st.color}55`,
        boxShadow: `0 12px 34px rgba(0, 0, 0, 0.6), 0 0 22px ${st.glow}, inset 0 1px 0 rgba(255, 255, 255, 0.11)`,
      }}
    >
      <div className="mb-1 flex items-center gap-2">
        <span
          className="h-2 w-2 rounded-full transition-colors duration-300"
          style={{ background: st.color, boxShadow: `0 0 10px ${st.color}` }}
        />
        <span className="text-[11px] font-semibold tracking-wide" style={{ color: st.color }}>
          {hudTitle}
        </span>
        <span className="ml-auto font-display text-[9px] tracking-[0.22em] text-ink-dim/75">
          {st.kana}
        </span>
      </div>
      <p className="line-clamp-4 whitespace-pre-wrap break-words text-xs leading-relaxed text-ink/95">
        {hudText}
      </p>
    </div>
  ) : null;

  return (
    <div
      className={
        "flex h-full w-full items-center bg-transparent select-none " +
        (isLeft ? "justify-end gap-2.5 pr-0" : "flex-row-reverse justify-end gap-2.5 pl-0")
      }
      onContextMenu={(e) => {
        e.preventDefault();
        setMenuOpen((v) => !v);
      }}
    >
      {panelNode}
      <div
        role="button"
        tabIndex={0}
        aria-label="Плавающий Орб Сакуры. Клик — говорить или стоп, двойной клик — дашборд, ПКМ — меню"
        title="Клик — говорить / стоп · Двойной клик — открыть Sakura · ПКМ — меню"
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={onPointerUp}
        onDoubleClick={onDoubleClick}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            if (visual === "speaking") void stopSpeaking();
            else void listenNow();
          }
        }}
        style={{ width: orbPx, height: orbPx }}
        className="group relative shrink-0 cursor-grab rounded-full outline-none active:cursor-grabbing"
      >
        <div
          className="pointer-events-none absolute inset-4 rounded-full transition-opacity duration-500 group-hover:opacity-100"
          style={{
            background: `radial-gradient(circle, ${st.glow}, transparent 70%)`,
            opacity: visual === "idle" ? 0.55 : 0.9,
          }}
        />
        <SakuraNeuralOrb
          state={visual}
          level={getLevel}
          size={orbPx}
          showPetals
          className="pointer-events-none block"
        />
      </div>
    </div>
  );
}

export function FloatingOrb() {
  return (
    <Providers>
      <FloatingOrbInner />
    </Providers>
  );
}
