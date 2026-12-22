// Настройки → «Голос»: режим наушников/колонок, чувствительность слова «Сакура», клавиша «говорить» (push-to-talk), таблица замен.
import { Headphones, Plus, Volume2, X } from "lucide-react";
import { useEffect, useState } from "react";

import { bridge } from "../bridge";
import { useMediaClient } from "../media/MediaContext";
import { errorText, useApp } from "../store";

const input = "rounded-lg border border-line bg-panel2 px-2.5 py-1.5 text-sm text-ink outline-none focus:border-accent";
export const DEFAULT_TALK = "Control+Alt+Space";
const SENS: Record<string, string> = { auto: "Авто — по шуму в комнате", low: "Низкая — только чёткое «Сакура» (шумно)",
                                       normal: "Обычная", high: "Высокая — быстрее, но чаще ложные срабатывания" };

/** Подключение клавиши «говорить» к окну: глобальная клавиша → listen_now. */
export function useTalkHotkey() {
  const listen = useApp((s) => s.listenNow);
  const combo = useApp((s) => (s.settings?.hotkey_talk as string | undefined) || DEFAULT_TALK);
  useEffect(() => bridge().core.onTalk(() => void listen()), [listen]);
  useEffect(() => { void bridge().core.setTalkHotkey(combo); }, [combo]);
}

type SttStatus = {
  active: string; reason?: string; recovering?: boolean; last_ms?: number | null;
  mic_enabled: boolean; stream_ready: boolean;
};

function SpeechStatus() {
  const client = useMediaClient();
  const [status, setStatus] = useState<SttStatus | null>(null);
  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    async function update() {
      try {
        const info = await client.call<SttStatus>("stt_status");
        if (active) setStatus(info?.active ? info : null);
      } catch {
        if (active) setStatus(null);
      }
      if (active) timer = setTimeout(update, 3000);
    }
    void update();
    return () => { active = false; clearTimeout(timer); };
  }, [client]);
  if (!status) return <div className="text-xs text-ink-dim">Диагностика недоступна</div>;
  return <div className="mt-1 text-xs text-ink-dim" role="status">
    {status.active === "none" ? "Нет модели" : `Загружена ${status.active}`}
    {status.last_ms != null && ` · Последняя фраза — ${status.last_ms} мс`}
    {!status.mic_enabled ? " · Микрофон выключен" : !status.stream_ready && " · Микрофон не готов"}
    {status.reason && ` · ${status.reason}`}
    {status.recovering && " · Восстановление…"}
  </div>;
}

export function VoiceSection() {
  const client = useMediaClient();
  const s = useApp((x) => x.settings);
  const [rows, setRows] = useState<[string, string][]>([]);
  const [msg, setMsg] = useState("");
  const [loaded, setLoaded] = useState(false);
  if (!loaded && s) {
    setRows(((s.stt_replacements as [string, string][] | undefined) ?? []).map((r) => [r[0], r[1]]));
    setLoaded(true);
  }
  const set = async (key: string, value: unknown, done = "Сохранено") => {
    try { await client.call("settings_set", { key, value }); setMsg(done); } catch (e) { setMsg(errorText(e)); }
  };
  const setHotkey = async (combo: string) => {
    const ok = await bridge().core.setTalkHotkey(combo);
    if (!ok && combo) { setMsg(`Сочетание ${combo} занято или неверно`); return; }
    await set("hotkey_talk", combo);
  };
  const headphones = Boolean(s?.headphones_mode ?? true);
  return (
    <div className="px-4 pb-3 text-sm">
      <div className="grid grid-cols-[220px_1fr] items-center gap-4 border-b border-line py-3">
        <div>
          <div className="text-ink">Режим вывода звука</div>
          <div className="text-xs text-ink-dim">
            {headphones
              ? "Наушники: естественное перебивание голосом (VAD) и короткий хвост 0.1 с"
              : "Колонки: защита от эха и заиканий (хвост 0.7 с, стоп-слова работают)"}
          </div>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            aria-pressed={!headphones}
            onClick={() => void set("headphones_mode", false, "Включён режим колонок")}
            className={
              "flex items-center gap-1.5 rounded-xl border px-3 py-1.5 text-xs font-medium transition-colors " +
              (!headphones
                ? "border-accent/50 bg-accent/15 text-ink"
                : "border-line bg-panel2 text-ink-dim hover:text-ink")
            }
          >
            <Volume2 size={14} /> Колонки
          </button>
          <button
            type="button"
            aria-pressed={headphones}
            onClick={() => void set("headphones_mode", true, "Включён режим наушников")}
            className={
              "flex items-center gap-1.5 rounded-xl border px-3 py-1.5 text-xs font-medium transition-colors " +
              (headphones
                ? "border-accent/50 bg-accent/15 text-ink"
                : "border-line bg-panel2 text-ink-dim hover:text-ink")
            }
          >
            <Headphones size={14} /> Наушники
          </button>
        </div>
      </div>
      <div className="grid grid-cols-[220px_1fr] items-center gap-4 border-b border-line py-3">
        <div>
          <div className="text-ink">Вейк-ворд «Сакура»</div>
          <div className="text-xs text-ink-dim">Реагировать на голосовое слово «Сакура» с микрофона ПК</div>
        </div>
        <label className="flex cursor-pointer items-center gap-2 text-ink">
          <input
            type="checkbox"
            aria-label="Вейк-ворд Сакура"
            checked={Boolean(s?.wake_word_enabled ?? true)}
            onChange={(e) => void set("wake_word_enabled", e.target.checked)}
          />
          <span className="text-xs text-ink-dim">
            {(s?.wake_word_enabled ?? true) ? "Включено" : "Выключено (только хоткей / жест)"}
          </span>
        </label>
      </div>
      <div className="grid grid-cols-[220px_1fr] items-center gap-4 border-b border-line py-3">
        <div>
          <div className="text-ink">Активация жестом с часов</div>
          <div className="text-xs text-ink-dim">Тихо включать микрофон по двойному щипку с Galaxy Watch 4</div>
        </div>
        <label className="flex cursor-pointer items-center gap-2 text-ink">
          <input
            type="checkbox"
            aria-label="Активация жестом с часов"
            checked={Boolean(s?.watch_gesture_enabled ?? true)}
            onChange={(e) => void set("watch_gesture_enabled", e.target.checked)}
          />
          <span className="text-xs text-ink-dim">
            {(s?.watch_gesture_enabled ?? true) ? "Разрешено" : "Отключено"}
          </span>
        </label>
      </div>
      <div className="grid grid-cols-[220px_1fr] items-start gap-4 border-b border-line py-3">
        <div>
          <div className="text-ink">Роутинг микрофона</div>
          <div className="text-xs text-ink-dim">Откуда слушать голос при жесте (Авто учитывает AT_DESK / AWAY)</div>
        </div>
        <select
          aria-label="Роутинг микрофона"
          className={input}
          value={String(s?.mic_routing_mode ?? "auto")}
          onChange={(e) => void set("mic_routing_mode", e.target.value)}
        >
          <option value="auto">Авто (ПК за столом / Часы вдали)</option>
          <option value="watch">Всегда микрофон часов</option>
          <option value="pc">Всегда микрофон ПК</option>
          <option value="phone">Всегда микрофон телефона</option>
        </select>
      </div>
      <div className="grid grid-cols-[220px_1fr] items-start gap-4 border-b border-line py-3">
        <div><div className="text-ink">Чувствительность «Сакура»</div><div className="text-xs text-ink-dim">Авто подстраивается под шум</div></div>
        <select aria-label="Чувствительность слова Сакура" className={input} value={String(s?.wake_sensitivity ?? "auto")}
                onChange={(e) => void set("wake_sensitivity", e.target.value)}>
          {Object.entries(SENS).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
        </select>
      </div>
      <div className="grid grid-cols-[220px_1fr] items-start gap-4 border-b border-line py-3">
        <div><div className="text-ink">Клавиша «говорить»</div><div className="text-xs text-ink-dim">Слушать без слова «Сакура», из любого окна</div></div>
        <input aria-label="Клавиша говорить" className={input} defaultValue={String(s?.hotkey_talk ?? DEFAULT_TALK)}
               placeholder={DEFAULT_TALK} onBlur={(e) => void setHotkey(e.target.value.trim())} />
      </div>
      <div className="grid grid-cols-[220px_1fr] items-start gap-4 border-b border-line py-3">
        <div><div className="text-ink">Модель распознавания (STT)</div><SpeechStatus /></div>
        <select aria-label="Модель распознавания STT" className={input} value={String(s?.stt_model ?? "v4_ctc")}
                onChange={(e) => void set("stt_model", e.target.value)}>
          <option value="v4_rnnt">GigaAM v4 RNN-T (RU+EN)</option>
          <option value="v4_ctc">GigaAM v4 CTC (RU+EN, по умолчанию)</option>
          <option value="multilingual_ctc">GigaAM Multilingual CTC (RU+EN)</option>
          <option value="v3_e2e_ctc">GigaAM v3 E2E (RU, с пунктуацией)</option>
          <option value="v3_ctc">GigaAM v3 CTC (RU)</option>
          <option value="v2_ctc">GigaAM v2 CTC (RU, старая)</option>
          <option value="vosk">Vosk (легковесный фолбэк)</option>
        </select>
      </div>
      <div className="grid grid-cols-[220px_1fr] items-start gap-4 py-3">
        <div><div className="text-ink">Замены распознанного</div><div className="text-xs text-ink-dim">Например «вал хейм» → «Valheim»</div></div>
        <div className="space-y-1.5">
          {rows.map((r, i) => (
            <div key={i} className="flex gap-2">
              <input aria-label={`Распознано ${i + 1}`} value={r[0]} className={input + " flex-1"}
                     onChange={(e) => setRows(rows.map((x, j) => (j === i ? [e.target.value, x[1]] : x)))} />
              <input aria-label={`Заменить на ${i + 1}`} value={r[1]} className={input + " flex-1"}
                     onChange={(e) => setRows(rows.map((x, j) => (j === i ? [x[0], e.target.value] : x)))} />
              <button type="button" aria-label="Убрать замену" onClick={() => setRows(rows.filter((_, j) => j !== i))}
                      className="text-ink-dim hover:text-warn"><X size={14} /></button>
            </div>
          ))}
          <div className="flex gap-2">
            <button type="button" onClick={() => setRows([...rows, ["", ""]])}
                    className="flex items-center gap-1 rounded-full border border-line px-3 py-1 text-xs text-ink-dim hover:text-ink"><Plus size={13} /> Добавить</button>
            <button type="button" onClick={() => void set("stt_replacements", rows.filter((r) => r[0].trim()), "Замены сохранены")}
                    className="rounded-full border border-line px-3 py-1 text-xs text-ink-dim hover:text-ink">Сохранить замены</button>
          </div>
        </div>
      </div>
      {msg && <div role="status" className="text-xs text-ink-dim">{msg}</div>}
    </div>
  );
}
