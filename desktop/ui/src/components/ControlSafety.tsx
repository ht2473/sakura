// Безопасность управления ПК: баннер «Сакура управляет компьютером» со «Стоп», «Управление приостановлено»
// с «Возобновить», окно «Разрешить?» для опасных действий и центр действий (колокол в верхней панели).
import { Bell, Globe, OctagonX, Play, ShieldAlert } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { bridge } from "../bridge";
import { useMediaClient } from "../media/MediaContext";
import { type ConfirmRequest, errorText, useApp } from "../store";

export function ControlBanner() {
  const busy = useApp((s) => s.pcAction);
  const paused = useApp((s) => s.controlPaused);
  const panic = useApp((s) => s.panic);
  useEffect(() => bridge().core.onPanic(() => void panic(true)), [panic]);
  if (paused) {
    return (
      <div role="alert" className="flex items-center gap-2 border-b border-warn/40 bg-warn/10 px-4 py-1.5 text-xs text-warn">
        <OctagonX size={14} /> Управление компьютером остановлено аварийной кнопкой.
        <button type="button" onClick={() => void panic(false)} className="ml-auto flex items-center gap-1 rounded-full border border-warn/50 px-3 py-0.5">
          <Play size={12} /> Возобновить</button>
      </div>
    );
  }
  if (!busy) return null;
  return (
    <div aria-live="polite" aria-label="Сакура управляет компьютером"
         className="flex items-center gap-2 border-b border-accent/40 bg-accent/10 px-4 py-1.5 text-xs text-ink">
      <ShieldAlert size={14} className="text-accent" /> Сакура управляет компьютером…
      <button type="button" onClick={() => void panic(true)} title="Аварийная остановка (Ctrl+Alt+End)"
              className="ml-auto flex items-center gap-1 rounded-full bg-warn/20 px-3 py-0.5 text-warn">
        <OctagonX size={12} /> Стоп</button>
    </div>
  );
}

/** Задача агента браузера: «работает в окне агента» или пауза (капча, вход) с кнопкой «Готово». */
export function BrowserTaskBanner() {
  const task = useApp((s) => s.browserTask);
  const resume = useApp((s) => s.resumeBrowser);
  if (!task) return null;
  if (task.state === "paused") {
    return (
      <div role="alert" aria-label="Задача в браузере ждёт"
           className="flex items-center gap-2 border-b border-warn/40 bg-warn/10 px-4 py-1.5 text-xs text-warn">
        <Globe size={14} /> Задача в браузере ждёт вас{task.text ? `: ${task.text}` : ""}. Сделайте нужное в окне агента.
        <button type="button" onClick={() => void resume(task.task_id)}
                className="ml-auto flex items-center gap-1 rounded-full border border-warn/50 px-3 py-0.5">
          <Play size={12} /> Готово</button>
      </div>
    );
  }
  return (
    <div aria-live="polite" aria-label="Сакура работает в браузере"
         className="flex items-center gap-2 border-b border-accent/40 bg-accent/10 px-4 py-1.5 text-xs text-ink">
      <Globe size={14} className="text-accent" /> Сакура выполняет задачу в отдельном окне браузера…
    </div>
  );
}

function TabChoice({ request }: { request: ConfirmRequest }) {
  const [picked, setPicked] = useState<number>();
  const answer = useApp((s) => s.answerConfirm);
  return (
    <div role="dialog" aria-modal="true" aria-label="Выбор вкладки" className="fixed inset-0 z-50 grid place-items-center bg-black/60 backdrop-blur-sm">
      <div className="stage-in liquid-glass flex max-h-[90vh] w-[min(94vw,480px)] flex-col rounded-card p-5 shadow-soft">
        <h2 className="mb-2 text-base font-semibold text-ink">В какую вкладку перейти?</h2>
        <p className="mb-3 text-sm text-ink-dim">{request.label}</p>
        <div role="radiogroup" aria-label="Открытые вкладки" className="min-h-0 space-y-2 overflow-y-auto">
          {request.options?.map((option, index) => (
            <label key={index} className={`flex cursor-pointer items-start gap-3 rounded-xl border p-3 ${picked === index ? "border-accent bg-accent/10" : "border-line"}`}>
              <input type="radio" name="tab-choice" className="mt-1 accent-accent" checked={picked === index} onChange={() => setPicked(index)} />
              <span className="min-w-0 break-words">
                <bdi className="block text-sm font-medium text-ink">{option.name}</bdi>
                <bdi className="mt-1 block text-xs text-ink-dim">{option.context}</bdi>
              </span>
            </label>
          ))}
        </div>
        <div className="mt-4 flex justify-end gap-2">
          <button type="button" onClick={() => void answer(request.id, false)} className="liquid-pill rounded-xl px-4 py-2 text-sm text-ink-dim hover:text-ink">Отмена</button>
          <button type="button" disabled={picked === undefined} onClick={() => void answer(request.id, true, picked)}
                  className="rounded-xl bg-accent px-4 py-2 text-sm font-medium text-white disabled:opacity-40">Перейти к вкладке</button>
        </div>
      </div>
    </div>
  );
}

export function ConfirmDialog() {
  const confirms = useApp((s) => s.confirms);
  const answer = useApp((s) => s.answerConfirm);
  const c = confirms[0];
  if (!c) return null;
  if (c.options) return <TabChoice key={c.id} request={c} />;
  return (
    <div role="dialog" aria-label="Разрешить действие?" className="fixed inset-0 z-50 grid place-items-center bg-black/60 backdrop-blur-sm">
      <div className="stage-in liquid-glass w-[420px] rounded-card p-5 shadow-soft">
        <div className="mb-2 flex items-center gap-2 text-sm font-semibold text-ink"><ShieldAlert size={16} className="text-warn" /> Разрешить?</div>
        <div className="mb-4 break-words text-sm text-ink/95">{c.label}</div>
        <div className="mb-4 text-xs text-ink-dim">Без ответа за минуту действие будет отменено.</div>
        <div className="flex justify-end gap-2">
          <button type="button" onClick={() => void answer(c.id, false)} className="liquid-pill rounded-xl px-4 py-1.5 text-sm text-ink-dim hover:text-ink">Нет</button>
          <button type="button" onClick={() => void answer(c.id, true)} className="rounded-xl bg-warn/90 px-4 py-1.5 text-sm font-semibold text-black shadow-[0_0_16px_rgba(255,184,77,0.4)]">Да, выполнить</button>
        </div>
      </div>
    </div>
  );
}

interface Recent { action: string; status: string; ts: number }

const STATUS: Record<string, string> = { done: "выполнено", noop: "без изменений", failed: "ошибка", unsupported: "отказ" };

/** Центр действий: что Сакура сделала (20 последних, без содержимого), что ждёт подтверждения, связь, обновления. */
export function ActionCenter() {
  const client = useMediaClient();
  const confirms = useApp((s) => s.confirms);
  const link = useApp((s) => s.link);
  const online = useApp((s) => s.server.online);
  const offlineMode = useApp((s) => Boolean(s.settings?.offline));
  const answer = useApp((s) => s.answerConfirm);
  const [open, setOpen] = useState(false);
  const [recent, setRecent] = useState<Recent[]>([]);
  const [update, setUpdate] = useState<{ behind: number } | null>(null);
  const [err, setErr] = useState("");
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    let alive = true;
    client.call<{ actions: Recent[] }>("actions_recent").then(
      (r) => { if (alive) setRecent(r.actions); }, (e: unknown) => { if (alive) setErr(errorText(e)); });
    client.call<{ behind: number }>("update_status").then((r) => { if (alive) setUpdate(r); }, () => {});
    const close = (e: MouseEvent) => { if (!ref.current?.contains(e.target as Node)) setOpen(false); };
    window.addEventListener("mousedown", close);
    return () => { alive = false; window.removeEventListener("mousedown", close); };
  }, [client, open]);

  const connectionProblem = link !== "open" ? "Нет связи с ядром" : !online && !offlineMode ? "Нет связи с сервером" : null;
  const badge = confirms.length + (connectionProblem ? 1 : 0);
  return (
    <div ref={ref} className="no-drag relative">
      <button type="button" aria-label="Центр действий" title="Центр действий" onClick={() => setOpen(!open)}
              className="liquid-pill relative grid h-[42px] w-[42px] place-items-center rounded-2xl text-ink-dim transition-all duration-200 hover:border-white/[0.16] hover:bg-white/[0.08] hover:text-ink active:scale-95">
        <Bell size={17} />
        {badge > 0 && <span className="absolute right-1.5 top-1.5 grid h-4 min-w-4 place-items-center rounded-full bg-accent px-1 font-mono text-[10px] font-semibold tabular-nums text-white shadow-[0_0_8px_#FF64A4]">{badge}</span>}
      </button>
      {open && (
        <div role="dialog" aria-label="Центр действий" className="stage-in liquid-glass absolute right-0 top-[50px] z-40 w-[360px] rounded-card p-4 text-xs shadow-soft">
          {confirms.length > 0 && (
            <section className="mb-3">
              <div className="mb-1 font-medium text-warn">Ждёт подтверждения</div>
              {confirms.map((c) => (
                <div key={c.id} className="flex items-center gap-2 py-1 text-ink">
                  <span className="flex-1 break-words">{c.label}</span>
                  {!c.options && <button type="button" onClick={() => void answer(c.id, true)} className="underline">Да</button>}
                  <button type="button" onClick={() => void answer(c.id, false)} className="text-ink-dim underline">Нет</button>
                </div>
              ))}
            </section>
          )}
          {connectionProblem && <div className="mb-3 text-warn">{connectionProblem}</div>}
          {update && update.behind > 0 && <div className="mb-3 text-ink">Доступно обновление: {update.behind} коммит(ов) — Настройки → Обновление</div>}
          <div className="mb-1 font-medium text-ink">Последние действия</div>
          {err && <div className="text-warn">{err}</div>}
          {recent.length === 0 && !err && <div className="text-ink-dim">Сакура ещё ничего не делала с компьютером</div>}
          <ul aria-label="Последние действия" className="max-h-64 overflow-y-auto">
            {recent.map((r) => (
              <li key={`${r.ts}-${r.action}`} className="flex justify-between gap-2 border-b border-line py-1 last:border-0">
                <span className="text-ink">{r.action}</span>
                <span className={r.status === "done" ? "text-online" : r.status === "noop" ? "text-ink-dim" : "text-warn"}>
                  {STATUS[r.status] ?? r.status} · {new Date(r.ts * 1000).toLocaleTimeString().slice(0, 5)}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
