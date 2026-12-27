import * as Battery from 'expo-battery';
import { AppState, PermissionsAndroid, Platform } from 'react-native';
import { sakuraClient } from '../api/client';
import type { UserContextEnvelope } from '../api/types';
import * as Haptics from 'expo-haptics';
import { useVoiceRecorderStore } from '../hooks/useVoiceRecorder';
import { useWakeControlStore } from '../hooks/useWakeControlStore';
import { useConnectionStore } from '../stores/useConnectionStore';
import { useDevicesStore } from '../stores/useDevicesStore';
import { usePhoneSettingsStore } from '../stores/usePhoneSettingsStore';
import {
  ackWatchRequest,
  addNfcTapListener,
  addWatchRequestListener,
  addWatchTelemetryListener,
  disableSakuraNfcReader,
  enableSakuraNfcReader,
  isHeadphonesConnected,
  isWatchBluetoothConnected,
  sendWatchError,
  sendWatchListening,
  sendWatchAlert,
  sendWatchReply,
  sendWatchTelemetry,
  setJsForegroundActive,
  startWatchBackgroundService,
  syncNativeTransportConfig,
} from '../../modules/sakura-wake';
import { getDeviceTelemetry } from './telemetry';
import { ttsPlayer } from './ttsPlayer';

let started = false;
let interval: ReturnType<typeof setInterval> | null = null;
let unsubscribeRequest: { remove: () => void } | null = null;
let unsubscribeChat: (() => void) | null = null;
let unsubscribeNotification: (() => void) | null = null;
let unsubscribeReply: (() => void) | null = null;
let unsubscribeTelemetry: { remove: () => void } | null = null;
let unsubscribeNfc: { remove: () => void } | null = null;
let unsubscribeAppState: { remove: () => void } | null = null;
let unsubscribeStatus: (() => void) | null = null;
let unsubscribeConnection: (() => void) | null = null;
let unsubscribeDevices: (() => void) | null = null;
let unsubscribeSettings: (() => void) | null = null;
let unsubscribeBatteryLevel: { remove: () => void } | null = null;
let unsubscribeBatteryState: { remove: () => void } | null = null;
let coreState = 'idle';
let lastJson = '';
let snapshotSeq = 0;
let unsubscribeMic: (() => void) | null = null;
let gesturePending = false;
let bridgeGeneration = 0;
let lastBattery: { level: number; at: number } | null = null;

async function ensureBluetoothConnectPermission(): Promise<void> {
  if (Platform.OS !== 'android' || Number(Platform.Version) < 31) return;
  try {
    const perm = PermissionsAndroid.PERMISSIONS.BLUETOOTH_CONNECT;
    if (!perm) return;
    const has = await PermissionsAndroid.check(perm);
    if (!has) {
      await PermissionsAndroid.request(perm);
    }
  } catch {}
}

function statusText(state: string, vpsOnline: boolean) {
  switch (state) {
    case 'listening': return 'SAKURA · LISTENING';
    case 'thinking': return 'SAKURA · THINKING';
    case 'speaking': return 'SAKURA · SPEAKING';
    case 'alert': return 'SAKURA · ALERT';
    default: return vpsOnline ? 'SAKURA · ONLINE' : 'SAKURA · STANDBY';
  }
}

function pickPrimaryPc(devices: ReturnType<typeof useDevicesStore.getState>['devices']) {
  return devices.find(item => item.id === 'pc');
}

async function snapshot() {
  const phoneTelemetry = await getDeviceTelemetry();
  if (typeof phoneTelemetry.battery === 'number') lastBattery = { level: phoneTelemetry.battery, at: Date.now() };
  const link = useConnectionStore.getState().linkInfo;
  const vpsOnline = link.state === 'connected';
  const devices = useDevicesStore.getState().devices;
  const settings = usePhoneSettingsStore.getState();
  const pc = vpsOnline ? pickPrimaryPc(devices) : undefined;
  const mostech = vpsOnline ? devices.find((item) => item.id === 'mostech') : undefined;
  const laptop = vpsOnline ? devices.find((item) => item.id === 'laptop') : undefined;
  const phone = settings.telemetryEnabled ? devices.find(item => item.kind === 'phone') : undefined;
  const watch = devices.find(item => item.online && (item.id === 'watch' || item.kind === 'watch'));

  const vpsPing = vpsOnline ? sakuraClient.getLatencyMs() : null;
  const headphones = isHeadphonesConnected();
  const pcPresence = (pc?.online && pc.stats?.presence) || 'AWAY';

  return {
    a34: 'ON',
    a34Battery: phoneTelemetry.battery ?? phone?.stats?.battery ?? null,
    phoneMicReady: vpsOnline && AppState.currentState === 'active' && !useWakeControlStore.getState().micBusy,
    headphonesConnected: headphones,
    watchBtConnected: isWatchBluetoothConnected(),
    watchGestureEnabled: settings.watch_gesture_enabled,
    wakeWordEnabled: settings.wake_word_enabled,
    micRoutingMode: settings.mic_routing_mode,
    state: coreState,
    statusText: statusText(coreState, vpsOnline),
    link: link.state,
    vps: vpsOnline ? 'ON' : 'OFF',
    vpsPing,
    vpsInfo: {
      online: vpsOnline,
      ping: vpsPing,
      gemini: vpsOnline ? 'ready' : 'offline',
    },
    pc: pc
      ? {
          id: pc.id,
          online: pc.online,
          cpu: pc.stats?.cpu ?? null,
          ram: pc.stats?.ram ?? null,
          gpu: pc.stats?.gpu ?? null,
          gpuTemp: pc.stats?.gpu_temp ?? null,
          temp: pc.stats?.temperature ?? null,
          networkRx: pc.stats?.network_rx ?? null,
          networkTx: pc.stats?.network_tx ?? null,
          presence: pcPresence,
          idleSeconds: pc.stats?.idle_seconds ?? null,
          activeWindow: pc.stats?.active_window ?? '',
          mediaPlaying: Boolean(pc.stats?.media_playing),
        }
      : {
          id: 'pc',
          online: false,
          cpu: null,
          ram: null,
          gpu: null,
          gpuTemp: null,
          temp: null,
          presence: 'AWAY',
          idleSeconds: null,
          activeWindow: '',
          mediaPlaying: false,
        },
    pcCpu: pc?.stats?.cpu ?? null,
    pcTemp: pc?.stats?.temperature ?? null,
    pcPresence,
    pcIdleSeconds: pc?.stats?.idle_seconds ?? null,
    pcActiveWindow: pc?.stats?.active_window ?? '',
    pcMediaPlaying: Boolean(pc?.stats?.media_playing),
    mostech: mostech
      ? {
          online: mostech.online,
          cpu: mostech.stats?.cpu ?? null,
          ram: mostech.stats?.ram ?? null,
          gpu: mostech.stats?.gpu ?? null,
          gpuTemp: mostech.stats?.gpu_temp ?? null,
          temp: mostech.stats?.temperature ?? null,
          battery: mostech.stats?.battery ?? null,
        }
      : { online: false, cpu: null, ram: null, gpu: null, gpuTemp: null, temp: null, battery: null },
    mostechOnline: Boolean(mostech?.online),
    mostechCpu: mostech?.stats?.cpu ?? null,
    mostechTemp: mostech?.stats?.temperature ?? null,
    laptop: laptop
      ? {
          online: laptop.online,
          cpu: laptop.stats?.cpu ?? null,
          temp: laptop.stats?.temperature ?? null,
          battery: laptop.stats?.battery ?? null,
        }
      : { online: false, cpu: null, temp: null, battery: null },
    phone: phone
      ? {
          battery: phoneTelemetry.battery ?? phone.stats?.battery ?? null,
          charging: phoneTelemetry.charging ?? phone.stats?.charging ?? null,
          headphonesConnected: headphones,
          link: 'online',
        }
      : {
          battery: phoneTelemetry.battery ?? null,
          charging: phoneTelemetry.charging ?? null,
          headphonesConnected: headphones,
          link: 'online',
        },
    watch: watch
      ? {
          battery: watch.stats?.battery ?? null,
          heartRate: watch.stats?.heart_rate ?? null,
          steps: watch.stats?.steps ?? null,
        }
      : { battery: null, heartRate: null, steps: null },
  };
}

async function push(force = false) {
  const seq = ++snapshotSeq;
  try {
    const data = await snapshot();
    if (!started || seq !== snapshotSeq) return;
    const json = JSON.stringify(data);
    if (!force && json === lastJson) return;
    if (await sendWatchTelemetry(data) && seq === snapshotSeq) lastJson = json;
  } catch (error: unknown) {
    console.error('[SakuraWatch] Failed to publish telemetry', error);
  }
}

async function handleGestureWake(request: Record<string, unknown>) {
  const generation = bridgeGeneration;
  const active = () => started && generation === bridgeGeneration;
  const settings = usePhoneSettingsStore.getState();
  const reqId = typeof request.req_id === 'string' ? request.req_id : null;
  const fail = (message: string) => {
    if (!active()) return;
    console.warn('[SakuraWatch] gesture_wake fail:', reqId, message);
    return sendWatchError(reqId, message);
  };
  if (!settings.watch_gesture_enabled) return fail('Жест отключён на телефоне');
  if (gesturePending || useWakeControlStore.getState().micBusy) return fail('Микрофон занят');
  if (sakuraClient.getStatus() !== 'connected') return fail('Нет связи с VPS');
  const mode = settings.mic_routing_mode || settings.watch_gesture_target || 'auto';
  const pc = pickPrimaryPc(useDevicesStore.getState().devices);
  const atDesk = pc?.online && pc.stats?.presence?.toUpperCase() === 'AT_DESK';
  const target = request.targetMic || (mode === 'auto' ? (atDesk ? 'pc' : 'phone') : mode);
  const explicit = request.routeMode === target;
  if (!explicit && mode !== 'auto' && mode !== target) return fail('Изменился выбор микрофона');
  gesturePending = true;
  try {
    if (target === 'pc' || target === 'mostech') {
      const device = useDevicesStore.getState().devices.find(d => d.id === target);
      if (!device?.online) return fail('Компьютер не в сети');
      if (!explicit && mode === 'auto' && (target !== 'pc' || !atDesk)) return fail('Присутствие за ПК не подтверждено');
      // Bypass the generic remote's text/LLM fallback. A missing ACK is ambiguous.
      const res = await sakuraClient.call('remote_command', {
        target, action: 'voice.listen_now', arg: 'watch_gesture', confirmed: true, await_result: true,
      }, 6000);
      if (!active()) return;
      if (res.type !== 'remote_command_ok' || res.action !== 'voice.listen_now' ||
          res.target !== target || res.status !== 'done' || res.ok !== true) {
        return fail('ПК не подтвердил включение микрофона');
      }
    } else if (target === 'phone') {
      if (AppState.currentState !== 'active') return fail('Откройте Сакуру на телефоне');
      const recorder = useVoiceRecorderStore.getState();
      await recorder.recordWithAutoSilence(undefined, undefined, () =>
        active() && AppState.currentState === 'active' && sakuraClient.getStatus() === 'connected' &&
        usePhoneSettingsStore.getState().watch_gesture_enabled
      );
      const state = useVoiceRecorderStore.getState();
      if (!state.isRecording) return fail(state.micError || 'Микрофон телефона недоступен');
      if (settings.hapticsEnabled) void Haptics.notificationAsync(Haptics.NotificationFeedbackType.Success).catch(() => {});
    } else {
      return fail('Выберите микрофон на часах');
    }
    // Listening is a one-shot event. It must not be replayed as periodic telemetry after reconnect.
    if (reqId && active()) await sendWatchListening(reqId);
  } catch (error: unknown) {
    const err = error as { code?: string; message?: string } | null;
    const known = ['offline', 'mic_rejected', 'mic_unconfirmed', 'busy'].includes(err?.code ?? '');
    return fail(known && err?.message ? err.message.slice(0, 96) : 'Нет подтверждения от устройства');
  } finally {
    gesturePending = false;
  }
}

async function handleContextEnvelopeFromWatch(
  rawEnvelope: Record<string, unknown>,
  reqId: string | null = null
) {
  const devices = useDevicesStore.getState().devices;
  const pc = pickPrimaryPc(devices);
  const stats = pc?.online ? pc.stats : null;
  // A voice request must not wait for Android battery or network reads.
  const battery = lastBattery && Date.now() - lastBattery.at < 60_000 ? lastBattery.level : null;
  const speak = usePhoneSettingsStore.getState().voiceRepliesEnabled;

  const input = (rawEnvelope.input as Record<string, unknown>) || {};
  const userState = (rawEnvelope.user_state as Record<string, unknown>) || {};
  const env = (rawEnvelope.environment as Record<string, unknown>) || {};

  const enriched: UserContextEnvelope = {
    input: {
      text_or_audio: String(input.text_or_audio ?? ''),
      is_audio: Boolean(input.is_audio),
      audio_mime: String(input.audio_mime || 'audio/mp4'),
      origin_device: 'watch',
      trigger_type: (input.trigger_type as UserContextEnvelope['input']['trigger_type']) || 'pinch_gesture',
      preferred_reply_device:
        (input.preferred_reply_device as UserContextEnvelope['input']['preferred_reply_device']) || 'watch',
    },
    user_state: {
      heart_rate_bpm: (userState.heart_rate_bpm as number | null) ?? null,
      activity_state: String(userState.activity_state || 'still'),
      steps_today: (userState.steps_today as number | null) ?? null,
      local_time: String(userState.local_time || new Date().toISOString()),
    },
    environment: {
      pc_online: Boolean(pc?.online),
      pc_presence: String(stats?.presence || (pc?.online ? 'UNKNOWN' : 'AWAY')),
      pc_idle_seconds: stats?.idle_seconds ?? null,
      pc_active_window: stats?.active_window ?? null,
      pc_media_playing: Boolean(stats?.media_playing),
      phone_battery: usePhoneSettingsStore.getState().telemetryEnabled ? battery : null,
      watch_battery: (env.watch_battery as number | null) ?? null,
      headphones_connected: isHeadphonesConnected(),
    },
  };

  coreState = 'thinking';
  void push(true);

  try {
    const res = await sakuraClient.sendContextEnvelope(enriched, speak);
    if (res?.reply) {
      await sendWatchReply(String(res.reply).slice(0, 600)).catch(() => {});
    }
  } catch (err: any) {
    if (err?.code === 'unsupported') {
      try {
        if (enriched.input.is_audio) {
          const slimEnv = { ...enriched, input: { ...enriched.input, text_or_audio: '' } };
          await sakuraClient.sendVoiceAudio(
            enriched.input.text_or_audio,
            enriched.input.audio_mime || 'audio/mp4',
            speak,
            slimEnv
          );
        } else {
          await sakuraClient.sendVoiceCommand(enriched.input.text_or_audio, 'voice', speak, enriched);
        }
      } catch (fbErr: any) {
        console.error('[SakuraWatch] Fallback dispatch failed', fbErr);
        const msg =
          fbErr?.code === 'offline'
            ? 'Нет связи с VPS'
            : fbErr?.code === 'timeout'
            ? 'VPS не ответил'
            : 'Ошибка связи с VPS';
        void sendWatchError(reqId, msg);
        coreState = 'idle';
        void push(true);
      }
    } else {
      console.error('[SakuraWatch] Failed to dispatch UserContextEnvelope', err);
      const errMsg =
        err?.code === 'offline'
          ? 'Нет связи с VPS'
          : err?.code === 'timeout'
          ? 'VPS не ответил'
          : 'Ошибка связи с VPS';
      void sendWatchError(reqId, errMsg);
      coreState = 'idle';
      void push(true);
    }
  }
}

function syncNfcReaderState() {
  if (Platform.OS !== 'android') return;
  const enabled = usePhoneSettingsStore.getState().watchNfcReaderEnabled;
  if (enabled && AppState.currentState === 'active') {
    enableSakuraNfcReader();
  } else {
    disableSakuraNfcReader();
  }
}

function syncSettingsToNative() {
  if (Platform.OS !== 'android') return;
  const s = usePhoneSettingsStore.getState();
  syncNativeTransportConfig({
    voiceRepliesEnabled: s.voiceRepliesEnabled,
    ttsSpeed: s.ttsSpeed,
    notificationsEnabled: s.notificationsEnabled,
    directCallsEnabled: s.directCallsEnabled,
    watchGestureEnabled: s.watch_gesture_enabled,
    micRoutingMode: s.mic_routing_mode,
    telemetryEnabled: s.telemetryEnabled,
  });
}

export function startWatchBridge() {
  if (started) {
    void push(true);
    return;
  }
  started = true;

  if (Platform.OS === 'android') {
    setJsForegroundActive(AppState.currentState === 'active');
    void ensureBluetoothConnectPermission().finally(() => {
      startWatchBackgroundService();
    });
  }

  useDevicesStore.getState().bindEvents();
  void usePhoneSettingsStore.getState().load().then(() => {
    syncSettingsToNative();
  });
  void useConnectionStore.getState().init().catch((error: unknown) => {
    console.error('[SakuraWatch] Failed to initialize VPS connection', error);
  });

  unsubscribeRequest = addWatchRequestListener((event) => {
    try {
      const request = JSON.parse(event.json);
      const reqId = typeof request.req_id === 'string' ? request.req_id : null;
      if (request.type === 'sync' || request.kind === 'sync') {
        void push(true);
        return;
      }
      if (request.type === 'tts_stop') {
        void ttsPlayer.stop();
        coreState = 'idle';
        void push(true);
        return;
      }
      // Claim command from native 500ms fallback watchdog only if JS WS is actually connected
      if (reqId && sakuraClient.getStatus() === 'connected') {
        if (!ackWatchRequest(reqId)) return;
      } else if (reqId) {
        // Let SakuraNativeTransport handle this command directly when JS WS is offline
        console.info('[SakuraWatch] JS WS offline — yielding watch command to SakuraNativeTransport');
        return;
      }
      if (request.type === 'gesture_wake') {
        void handleGestureWake(request);
        return;
      }
      if (request.type === 'context_envelope' && request.context_envelope) {
        void handleContextEnvelopeFromWatch(request.context_envelope, reqId);
        return;
      }
      coreState = 'thinking';
      void push();
      if (request.kind === 'text' && typeof request.text === 'string') {
        void sakuraClient.sendVoiceCommand(request.text, 'text', true).catch((error: unknown) => {
          console.error('[SakuraWatch] Failed to send text request', error);
          void sendWatchError(reqId, 'Нет связи с VPS');
        });
      }
      if (request.kind === 'audio' && typeof request.audio === 'string') {
        void sakuraClient.sendVoiceAudio(request.audio, request.mime || 'audio/mp4', true).catch((error: unknown) => {
          console.error('[SakuraWatch] Failed to send audio request', error);
          void sendWatchError(reqId, 'Нет связи с VPS');
        });
      }
    } catch (error) {
      console.error('[SakuraWatch] Invalid request from watch', error);
    }
  });

  const syncWatchLink = () => {
    const store = useDevicesStore.getState();
    const watch = store.devices.find(d => d.id === 'watch');
    const online = isWatchBluetoothConnected();
    if (watch?.online === online || (!online && !watch)) return;
    store.updateDevice({
      id: 'watch', name: 'Galaxy Watch 4', kind: 'other', online, focus: false,
      last_seen: online ? Date.now() : watch?.last_seen ?? Date.now(), stats: {},
    });
  };
  syncWatchLink();
  unsubscribeTelemetry = addWatchTelemetryListener((event) => {
    try {
      const data = JSON.parse(event.json);
      if (data.type === 'watch_link' || !isWatchBluetoothConnected()) {
        syncWatchLink();
        return;
      }
      useDevicesStore.getState().updateDevice({
        id: 'watch',
        name: 'Galaxy Watch 4',
        kind: 'other',
        online: true,
        last_seen: Date.now(),
        focus: false,
        stats: {
          battery: data.battery ?? null,
          heart_rate: data.heartRate ?? null,
          steps: data.steps ?? null,
        },
      });
    } catch (error) {
      console.error('[SakuraWatch] Invalid telemetry from watch', error);
    }
  });

  unsubscribeNfc = addNfcTapListener((event) => {
    console.info('[SakuraNFC] Watch HCE tap received', event);
    void push(true);
    if (usePhoneSettingsStore.getState().watch_gesture_enabled) {
      void handleGestureWake({ type: 'gesture_wake', source: 'watch_nfc' });
    }
  });

  unsubscribeMic = useWakeControlStore.subscribe((state, previous) => {
    if (state.micBusy === previous.micBusy) return;
    if (!state.micBusy && coreState === 'listening') coreState = 'idle';
    void push(true);
  });
  unsubscribeAppState = AppState.addEventListener('change', () => {
    syncWatchLink();
    void push(true);
    syncNfcReaderState();
  });

  unsubscribeSettings = usePhoneSettingsStore.subscribe((state, previous) => {
    if (state.watchNfcReaderEnabled !== previous.watchNfcReaderEnabled) {
      syncNfcReaderState();
    }
    if (
      state.voiceRepliesEnabled !== previous.voiceRepliesEnabled ||
      state.ttsSpeed !== previous.ttsSpeed ||
      state.notificationsEnabled !== previous.notificationsEnabled ||
      state.directCallsEnabled !== previous.directCallsEnabled ||
      state.telemetryEnabled !== previous.telemetryEnabled ||
      state.watch_gesture_enabled !== previous.watch_gesture_enabled ||
      state.mic_routing_mode !== previous.mic_routing_mode
    ) {
      syncSettingsToNative();
    }
    if (
      state.telemetryEnabled !== previous.telemetryEnabled ||
      state.watch_gesture_enabled !== previous.watch_gesture_enabled ||
      state.wake_word_enabled !== previous.wake_word_enabled ||
      state.mic_routing_mode !== previous.mic_routing_mode
    ) {
      void push(true);
    }
  });
  syncNfcReaderState();

  function alertWatch(text: string) {
    if (!sakuraClient.isUsingNativeTransport() && usePhoneSettingsStore.getState().notificationsEnabled) {
      void sendWatchAlert(text).catch(() => {});
    }
  }

  unsubscribeNotification = sakuraClient.on('notification', (payload) => {
    const body = payload?.body || payload?.text || payload?.message;
    if (typeof body === 'string') alertWatch(body);
  });

  unsubscribeChat = sakuraClient.on('chat_message', (payload) => {
    const message = payload?.message;
    if (message?.role === 'assistant' && typeof message.text === 'string') {
      if (message.kind === 'proactive' || message.channel === 'proactive') {
        alertWatch(message.text);
        return;
      }
      coreState = 'speaking';
      void push();
      if (!sakuraClient.isUsingNativeTransport()) {
        void sendWatchReply(message.text.slice(0, 600)).catch((error: unknown) => {
          console.error('[SakuraWatch] Failed to send reply', error);
        });
      }
    }
  });

  unsubscribeReply = sakuraClient.on('reply', (payload) => {
    if (typeof payload?.text === 'string' && payload.text.trim()) {
      if (payload.kind === 'proactive') {
        alertWatch(payload.text);
        return;
      }
      coreState = 'speaking';
      void push();
      if (!sakuraClient.isUsingNativeTransport()) {
        void sendWatchReply(payload.text.slice(0, 600)).catch(() => {});
      }
    }
  });

  unsubscribeStatus = sakuraClient.on('status', (payload) => {
    const mode = String(payload?.mode || payload?.tone || '').toLowerCase();
    coreState = mode.includes('think') ? 'thinking'
      : mode.includes('listen') ? 'listening'
      : mode.includes('speak') ? 'speaking'
      : mode.includes('alert') ? 'alert'
      : 'idle';
    void push();
  });

  unsubscribeConnection = useConnectionStore.subscribe((state, previous) => {
    if (
      state.linkInfo.state !== previous.linkInfo.state ||
      state.linkInfo.secure !== previous.linkInfo.secure
    ) {
      if (state.linkInfo.state !== 'connected') coreState = 'idle';
      void push(true);
    }
  });
  unsubscribeDevices = useDevicesStore.subscribe((state, previous) => {
    if (state.devices !== previous.devices) void push();
  });
  unsubscribeBatteryLevel = Battery.addBatteryLevelListener(() => void push());
  unsubscribeBatteryState = Battery.addBatteryStateListener(() => void push());

  interval = setInterval(() => void push(), 20_000);
  void push(true);
}

export function stopWatchBridge() {
  if (interval) clearInterval(interval);
  interval = null;
  unsubscribeRequest?.remove();
  unsubscribeRequest = null;
  unsubscribeTelemetry?.remove();
  unsubscribeTelemetry = null;
  unsubscribeNfc?.remove();
  unsubscribeNfc = null;
  unsubscribeMic?.();
  unsubscribeMic = null;
  unsubscribeAppState?.remove();
  unsubscribeAppState = null;
  unsubscribeSettings?.();
  unsubscribeSettings = null;
  unsubscribeChat?.();
  unsubscribeChat = null;
  unsubscribeNotification?.();
  unsubscribeNotification = null;
  unsubscribeReply?.();
  unsubscribeReply = null;
  unsubscribeStatus?.();
  unsubscribeStatus = null;
  unsubscribeConnection?.();
  unsubscribeConnection = null;
  unsubscribeDevices?.();
  unsubscribeDevices = null;
  unsubscribeBatteryLevel?.remove();
  unsubscribeBatteryLevel = null;
  unsubscribeBatteryState?.remove();
  unsubscribeBatteryState = null;
  if (Platform.OS === 'android') {
    disableSakuraNfcReader();
    // Do NOT call stopWatchBackgroundService() here!
    // Swiping the UI from Recents or remounting RootLayout must keep SakuraClanService alive 24/7.
    setJsForegroundActive(false);
  }
  started = false;
  bridgeGeneration++;
  lastBattery = null;
  lastJson = '';
  snapshotSeq++;
}
