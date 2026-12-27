/**
 * Phone Settings Store — все локальные настройки телефона, режима ответа (Голос/Текст),
 * Яндекс.Музыки, тактильности, жестов с часов, пульта и оформления.
 */

import { create } from 'zustand';
import { safeStorage } from '../services/storage';

const SETTINGS_STORAGE_KEY = 'sakura_phone_settings_v1';

// Токен Яндекс.Музыки задаётся пользователем в настройках телефона (не хранится в исходниках)
export const DEFAULT_YANDEX_TOKEN = '';

export type AccentThemeId = 'sakura' | 'cyan' | 'violet' | 'crimson';
export type MicRoutingMode = 'auto' | 'watch' | 'pc' | 'phone';
export type WatchGestureTarget = MicRoutingMode | 'mostech';

export const ACCENT_THEMES: Record<
  AccentThemeId,
  { name: string; accent: string; deep: string; soft: string }
> = {
  sakura: { name: 'Сакура', accent: '#FF64A4', deep: '#6E1A9E', soft: 'rgba(255,100,164,0.18)' },
  cyan: { name: 'Кибер', accent: '#72EFFF', deep: '#0E2E5C', soft: 'rgba(114,239,255,0.16)' },
  violet: { name: 'Мысль', accent: '#C584FF', deep: '#3E0074', soft: 'rgba(197,132,255,0.18)' },
  crimson: { name: 'Коралл', accent: '#FF5C7A', deep: '#590D22', soft: 'rgba(255,92,122,0.16)' },
};

export interface PhoneSettings {
  // Голос и ответы
  voiceRepliesEnabled: boolean; // false = только текстовые ответы (speak: false)
  ttsSpeed: number;
  duckMusicOnVoice: boolean;
  autoResumeMusic: boolean;
  handsFreeMode: boolean;
  wake_word_enabled: boolean;
  watch_gesture_enabled: boolean;
  watch_gesture_target: WatchGestureTarget;
  mic_routing_mode: MicRoutingMode;
  watchNfcReaderEnabled: boolean;

  // Телефон и система
  hapticsEnabled: boolean;
  telemetryEnabled: boolean;
  notificationsEnabled: boolean;
  directCallsEnabled: boolean;
  keepScreenAwake: boolean;

  // Пульт ПК
  confirmPowerActions: boolean; // false = выключать/перезагружать ПК сразу в 1 тап

  // Яндекс.Музыка
  yandexToken: string;
  yandexHighQuality: boolean;
  autoCacheLikedOnly: boolean;

  // Внешний вид
  accentTheme: AccentThemeId;
  showQuickPrompts: boolean;
}

export const DEFAULT_PHONE_SETTINGS: PhoneSettings = {
  voiceRepliesEnabled: true,
  ttsSpeed: 1.0,
  duckMusicOnVoice: true,
  autoResumeMusic: true,
  handsFreeMode: false,
  wake_word_enabled: false,
  watch_gesture_enabled: true,
  watch_gesture_target: 'auto',
  mic_routing_mode: 'auto',
  watchNfcReaderEnabled: true,

  hapticsEnabled: true,
  telemetryEnabled: true,
  notificationsEnabled: true,
  directCallsEnabled: false,
  keepScreenAwake: false,

  confirmPowerActions: false,

  yandexToken: DEFAULT_YANDEX_TOKEN,
  yandexHighQuality: true,
  autoCacheLikedOnly: false,

  accentTheme: 'sakura',
  showQuickPrompts: true,
};

interface PhoneSettingsState extends PhoneSettings {
  loaded: boolean;
  load: () => Promise<void>;
  update: (patch: Partial<PhoneSettings>) => Promise<void>;
  resetDefaults: () => Promise<void>;
}

export const usePhoneSettingsStore = create<PhoneSettingsState>((set, get) => ({
  ...DEFAULT_PHONE_SETTINGS,
  loaded: false,

  load: async () => {
    if (get().loaded) return;
    try {
      const raw = await safeStorage.getItem(SETTINGS_STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        const wakeEnabled =
          typeof parsed.wake_word_enabled === 'boolean'
            ? parsed.wake_word_enabled
            : Boolean(parsed.handsFreeMode);
        const rawRoute = parsed.mic_routing_mode || parsed.watch_gesture_target || 'auto';
        const micRouting: MicRoutingMode =
          rawRoute === 'watch' || rawRoute === 'pc' || rawRoute === 'phone' ? rawRoute : 'auto';
        set({
          ...DEFAULT_PHONE_SETTINGS,
          ...parsed,
          directCallsEnabled: parsed.directCallsEnabled === true,
          handsFreeMode: wakeEnabled,
          wake_word_enabled: wakeEnabled,
          mic_routing_mode: micRouting,
          yandexToken: typeof parsed.yandexToken === 'string' ? parsed.yandexToken : DEFAULT_YANDEX_TOKEN,
          loaded: true,
        });
        return;
      }
    } catch {}
    set({ loaded: true });
  },

  update: async (patch: Partial<PhoneSettings>) => {
    const normalizedPatch: Partial<PhoneSettings> = { ...patch };
    if (typeof patch.wake_word_enabled === 'boolean' && typeof patch.handsFreeMode !== 'boolean') {
      normalizedPatch.handsFreeMode = patch.wake_word_enabled;
    } else if (typeof patch.handsFreeMode === 'boolean' && typeof patch.wake_word_enabled !== 'boolean') {
      normalizedPatch.wake_word_enabled = patch.handsFreeMode;
    }
    if (patch.mic_routing_mode && !patch.watch_gesture_target) {
      normalizedPatch.watch_gesture_target = patch.mic_routing_mode;
    } else if (
      patch.watch_gesture_target &&
      !patch.mic_routing_mode &&
      patch.watch_gesture_target !== 'mostech'
    ) {
      normalizedPatch.mic_routing_mode = patch.watch_gesture_target;
    }
    set(normalizedPatch);
    const cur = get();
    const toSave: PhoneSettings = {
      voiceRepliesEnabled: cur.voiceRepliesEnabled,
      ttsSpeed: cur.ttsSpeed,
      duckMusicOnVoice: cur.duckMusicOnVoice,
      autoResumeMusic: cur.autoResumeMusic,
      handsFreeMode: cur.handsFreeMode,
      wake_word_enabled: cur.wake_word_enabled,
      watch_gesture_enabled: cur.watch_gesture_enabled,
      watch_gesture_target: cur.watch_gesture_target,
      mic_routing_mode: cur.mic_routing_mode,
      watchNfcReaderEnabled: cur.watchNfcReaderEnabled,
      hapticsEnabled: cur.hapticsEnabled,
      telemetryEnabled: cur.telemetryEnabled,
      notificationsEnabled: cur.notificationsEnabled,
      directCallsEnabled: cur.directCallsEnabled,
      keepScreenAwake: cur.keepScreenAwake,
      confirmPowerActions: cur.confirmPowerActions,
      yandexToken: cur.yandexToken,
      yandexHighQuality: cur.yandexHighQuality,
      autoCacheLikedOnly: cur.autoCacheLikedOnly,
      accentTheme: cur.accentTheme,
      showQuickPrompts: cur.showQuickPrompts,
    };
    await safeStorage.setItem(SETTINGS_STORAGE_KEY, JSON.stringify(toSave));
  },

  resetDefaults: async () => {
    set({ ...DEFAULT_PHONE_SETTINGS });
    await safeStorage.setItem(SETTINGS_STORAGE_KEY, JSON.stringify(DEFAULT_PHONE_SETTINGS));
  },
}));
