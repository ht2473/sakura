// Run from mobile with node scripts/test-watch-bridge.cjs. No emulator, sockets or microphone.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const ts = require('typescript');

function load(file, imports) {
  const name = require.resolve('../' + file);
  const compiled = ts.transpileModule(fs.readFileSync(name, 'utf8'), {
    fileName: name, reportDiagnostics: true,
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  assert.deepEqual(compiled.diagnostics, []);
  const exports = {};
  const resolve = id => {
    assert.ok(Object.hasOwn(imports, id), 'Unexpected dependency ' + id);
    return imports[id];
  };
  new Function('require', 'exports', compiled.outputText)(resolve, exports);
  return exports;
}

test('phone envelope ignores stale computers and unrelated accessories', async () => {
  const devices = [
    { id: 'pc', kind: 'pc', online: false, stats: { presence: 'AT_DESK', active_window: 'old' } },
    { id: 'speaker', kind: 'other', online: true, stats: { battery: 95 } },
    { id: 'watch', kind: 'watch', online: false, stats: { steps: 99 } },
    { id: 'laptop', kind: 'pc', online: true, stats: { active_window: 'editor' } },
  ];
  const { buildPhoneContextEnvelope } = load('src/utils/contextEnvelope.ts', {
    '../../modules/sakura-wake': { isHeadphonesConnected: () => false },
    '../services/telemetry': { getDeviceTelemetry: async () => ({}) },
    '../stores/useDevicesStore': { useDevicesStore: { getState: () => ({ devices }) } },
  });
  const first = await buildPhoneContextEnvelope({});
  assert.equal(first.environment.pc_active_window, 'editor');
  assert.equal(first.environment.pc_presence, 'UNKNOWN');
  assert.equal(first.environment.watch_battery, null);
  assert.equal(first.user_state.steps_today, null);
  devices.pop();
  devices.push({ id: 'wear-4', kind: 'watch', online: true, stats: { battery: 34 } });
  const next = await buildPhoneContextEnvelope({});
  assert.equal(next.environment.pc_online, false);
  assert.equal(next.environment.pc_active_window, null);
  assert.equal(next.environment.watch_battery, 34);
});

function setup(t) {
  const events = {};
  const sent = [];
  const devices = [{ id: 'pc', online: true, stats: { presence: 'AT_DESK' } }];
  const mic = { micBusy: false };
  const recorder = {
    recordWithAutoSilence: async () => { sent.push(['phone']); recorder.isRecording = true; },
  };
  const snapshots = [];
  const settings = { notificationsEnabled: true, watch_gesture_enabled: true, load: async () => {} };
  const flags = { claim: true, native: false };
  const on = (name, cb) => {
    events[name] = cb;
    return () => { delete events[name]; };
  };
  const native = {
    isWatchBluetoothConnected: () => Boolean(flags.bt),
    addListener: (name, cb) => ({ remove: on(name, cb) }),
    sendWatchTelemetry: async json => { snapshots.push(JSON.parse(json)); return true; },
    sendWatchListening: async id => { sent.push(['listening', id]); return true; },
    sendWatchError: async (id, message) => { sent.push(['error', id, message]); return true; },
    ackWatchRequest: () => flags.claim,
    sendWatchAlert: async text => sent.push(['alert', text]),
    sendWatchReply: async text => sent.push(['reply', text]),
  };
  const react = {
    Platform: { OS: 'android', Version: 30 },
    AppState: { currentState: 'active', addEventListener: () => ({ remove() {} }) },
  };
  const wake = load('modules/sakura-wake/index.ts', {
    'react-native': react, 'expo-modules-core': { requireOptionalNativeModule: () => native },
  });
  const store = state => ({ getState: () => state, subscribe: () => () => {} });
  const battery = () => ({ remove() {} });
  const client = {
    on, isUsingNativeTransport: () => flags.native,
    getStatus: () => 'connected', getLatencyMs: () => 1,
    call: async (type, data) => {
      sent.push(['pc', data.target, type, data.await_result, data.action]);
      return { type: 'remote_command_ok', target: data.target, action: data.action, status: 'done', ok: true };
    },
  };
  const bridge = load('src/services/watchBridge.ts', {
    'react-native': react, 'expo-battery': { addBatteryLevelListener: battery, addBatteryStateListener: battery },
    '../../modules/sakura-wake': wake, '../api/client': { sakuraClient: client },
    'expo-haptics': {},
    '../hooks/useVoiceRecorder': { useVoiceRecorderStore: store(recorder) },
    './telemetry': { getDeviceTelemetry: async () => flags.blockTelemetry ? new Promise(() => {}) : { battery: 44 } },
    './ttsPlayer': { ttsPlayer: {} },
    '../stores/usePhoneSettingsStore': { usePhoneSettingsStore: store(settings) },
    '../stores/useConnectionStore': { useConnectionStore: store({ linkInfo: { state: 'connected' }, init: async () => {} }) },
    '../stores/useDevicesStore': { useDevicesStore: store({ devices, bindEvents() {}, updateDevice(d) {
      const current = devices.find(item => item.id === d.id);
      if (current) Object.assign(current, d);
      else devices.push(d);
    } }) },
    '../hooks/useWakeControlStore': { useWakeControlStore: store(mic) },
  });
  t.after(() => bridge.stopWatchBridge());
  bridge.startWatchBridge();
  const gesture = (targetMic, routeMode = 'auto') => events.onWatchRequest({
    json: JSON.stringify({ type: 'gesture_wake', req_id: 'p', targetMic, routeMode }),
  });
  return { flags, sent, settings, events, gesture, bridge, devices, recorder, mic, client, react, snapshots };
}

test('expired JS claim must leave the microphone to native fallback', t => {
  const { flags, gesture, sent } = setup(t);
  flags.claim = false;
  gesture('pc');
  gesture('phone');
  assert.deepEqual(sent, []);
});

const settle = () => new Promise(resolve => setImmediate(resolve));

test('gesture respects target and disabled setting', async t => {
  const { gesture, sent, settings } = setup(t);
  gesture('pc');
  await settle();
  gesture('phone');
  await settle();
  settings.watch_gesture_enabled = false;
  gesture('phone');
  assert.deepEqual(sent, [
    ['pc', 'pc', 'remote_command', true, 'voice.listen_now'], ['listening', 'p'],
    ['phone'], ['listening', 'p'], ['error', 'p', 'Жест отключён на телефоне'],
  ]);
});

test('proactive events are cards, regular answers keep the speech route', t => {
  const { events, sent } = setup(t);
  events.reply({ kind: 'proactive', text: 'таймер' });
  events.chat_message({ message: { role: 'assistant', channel: 'proactive', text: 'встреча' } });
  events.notification({ body: 'событие' });
  events.reply({ text: 'ответ' });
  assert.deepEqual(sent, [['alert','таймер'], ['alert','встреча'], ['alert','событие'], ['reply','ответ']]);
});

test('muting, native ownership and cleanup prevent duplicates', t => {
  const { flags, events, sent, settings, bridge } = setup(t);
  settings.notificationsEnabled = false;
  events.notification({ text: 'не показывать' });
  flags.native = true;
  settings.notificationsEnabled = true;
  events.reply({ kind: 'proactive', text: 'уже доставлено' });
  assert.deepEqual(sent, []);
  bridge.stopWatchBridge();
  assert.equal(events.notification, undefined);
});

test('old server, wrong target, noop and timeout never trigger another mic', async t => {
  const { client, gesture, sent } = setup(t);
  for (const result of [{ type: 'remote_command_ok', target: 'pc' },
    { type: 'remote_command_ok', target: 'laptop', action: 'voice.listen_now', ok: true, status: 'done' },
    { type: 'remote_command_ok', target: 'pc', action: 'music.play', ok: true, status: 'done' },
    { type: 'remote_command_ok', target: 'pc', action: 'voice.listen_now', ok: true, status: 'noop' }, null]) {
    client.call = async () => {
      if (!result) throw new Error('timeout');
      return result;
    };
    gesture('pc');
    await settle();
  }
  assert.deepEqual(sent.map(row => row.slice(0, 2)), Array(5).fill(['error', 'p']));
});

test('one pending PC request owns the gesture until response', async t => {
  const { client, gesture, sent } = setup(t);
  let resolve;
  client.call = () => new Promise(r => { resolve = r; });
  gesture('pc');
  gesture('phone');
  assert.deepEqual(sent, [['error', 'p', 'Микрофон занят']]);
  resolve({ type: 'remote_command_ok', action: 'voice.listen_now', status: 'done', ok: true, target: 'pc' });
  await settle();
  assert.deepEqual(sent[1], ['listening', 'p']);
});

test('a late mic acknowledgement after bridge shutdown does not signal listening', async t => {
  const { bridge, client, gesture, sent } = setup(t);
  let resolve;
  client.call = () => new Promise(r => { resolve = r; });
  gesture('pc');
  bridge.stopWatchBridge();
  bridge.startWatchBridge();
  resolve({ type: 'remote_command_ok', action: 'voice.listen_now', status: 'done', ok: true, target: 'pc' });
  await settle();
  assert.deepEqual(sent, []);
});

test('away, missing presence and offline desktops are distinct from explicit selection', async t => {
  const { devices, gesture, sent } = setup(t);
  devices[0].stats.presence = 'AWAY';
  gesture('pc');
  devices[0].stats = {};
  gesture('pc');
  devices[0].online = false;
  gesture('pc', 'pc');
  devices[0].online = true;
  gesture('pc', 'pc');
  await settle();
  assert.deepEqual(sent.map(row => row[0]), ['error', 'error', 'error', 'pc', 'listening']);
});

test('background, busy, invalid target and recorder denial give errors without PC fallback', async t => {
  const { mic, react, gesture, sent, recorder } = setup(t);
  react.AppState.currentState = 'background';
  gesture('phone');
  react.AppState.currentState = 'active';
  mic.micBusy = true;
  gesture('phone');
  mic.micBusy = false;
  gesture('watch');
  gesture('other');
  recorder.recordWithAutoSilence = async () => { recorder.micError = 'Нет доступа'; };
  gesture('phone');
  await settle();
  assert.deepEqual(sent.map(row => row[0]), Array(5).fill('error'));
  assert.equal(sent.at(-1)[2], 'Нет доступа');
});

test('device list from an old session cannot restore a PC after reconnect', async () => {
  const events = {};
  const requests = [];
  let status = 'connected';
  const client = {
    on: (name, fn) => { events[name] = fn; },
    onLinkState: fn => { events.link = fn; fn(status); },
    getStatus: () => status,
    getDevices: () => new Promise(resolve => requests.push(resolve)),
  };
  const { useDevicesStore: store } = load('src/stores/useDevicesStore.ts', {
    zustand: { create: require('zustand/vanilla').createStore },
    '../api/client': { sakuraClient: client },
  });
  store.getState().bindEvents();
  store.getState().updateDevice({ id: 'watch', online: true });
  events.device_update({ device: { id: 'pc', online: true } });
  events.link(status = 'disconnected');
  events.link(status = 'connected');
  requests[1]([{ id: 'pc', online: false }]);
  requests[0]([{ id: 'pc', online: true }]);
  await settle();
  assert.deepEqual(store.getState().devices, [{ id: 'pc', online: false }, { id: 'watch', online: true }]);
});

test('manual recording and a wake cannot both acquire the mic during permission check', async () => {
  const create = require('zustand/vanilla').createStore;
  const { useWakeControlStore: mic } = load('src/hooks/useWakeControlStore.ts', { zustand: { create } });
  let check;
  const { useVoiceRecorderStore: recorder } = load('src/hooks/useVoiceRecorder.ts', {
    zustand: { create }, 'react-native': { Platform: { OS: 'android' } },
    'expo-audio': {
      getRecordingPermissionsAsync: () => new Promise(resolve => { check = resolve; }),
      requestRecordingPermissionsAsync: async () => ({ granted: false }),
    },
    'expo-file-system': {}, '../../modules/sakura-wake': {},
    '../stores/useChatStore': {}, '../stores/useMusicStore': {},
    './useWakeControlStore': { useWakeControlStore: mic },
  });
  const first = recorder.getState().startRecording();
  assert.equal(mic.getState().micBusy, true);
  assert.equal(await recorder.getState().startRecording(), false);
  check({ granted: false });
  assert.equal(await first, false);
  assert.equal(mic.getState().micBusy, false);
});

test('Bluetooth loss clears health and ignores late readings', t => {
  const { flags, devices, events } = setup(t);
  const event = data => events.onWatchTelemetry({ json: JSON.stringify(data) });
  flags.bt = true;
  event({ type: 'watch_link' });
  event({ type: 'watch_health', steps: 700 });
  const watch = devices.find(d => d.id === 'watch');
  assert.equal(watch.online, true);
  assert.equal(watch.stats.steps, 700);
  flags.bt = false;
  event({ type: 'watch_link' });
  event({ type: 'watch_health', steps: 701 });
  assert.equal(watch.online, false);
  assert.deepEqual(watch.stats, {});
});

test('voice bypasses a stalled battery read and drops stale desktop context', async t => {
  const { devices, events, client, settings, flags } = setup(t);
  await settle();
  flags.blockTelemetry = true;
  devices[0].online = false;
  devices[0].stats.active_window = 'previous session';
  const envs = [];
  client.sendContextEnvelope = async value => envs.push(value.environment);
  for (const enabled of [true, false]) {
    settings.telemetryEnabled = enabled;
    events.onWatchRequest({ json: JSON.stringify({
      type: 'context_envelope', req_id: 'env', context_envelope: {
        input: { is_audio: true, text_or_audio: 'mock' },
        environment: { pc_online: true, pc_active_window: 'stale', pc_media_playing: true },
      },
    }) });
  }
  assert.equal(envs.length, 2);
  assert.equal(envs[0].phone_battery, 44);
  assert.equal(envs[1].phone_battery, null);
  assert.equal(envs[0].pc_presence, 'AWAY');
  assert.equal(envs[0].pc_online, false);
  assert.equal(envs[0].pc_active_window, null);
  assert.equal(envs[0].pc_media_playing, false);
});

for (const scenario of ['background', 'recorder failed', 'recording']) {
  test('phone recording handshake: ' + scenario, async () => {
    const create = require('zustand/vanilla').createStore;
    const { useWakeControlStore: mic } = load('src/hooks/useWakeControlStore.ts', { zustand: { create } });
    let active = true;
    const actions = [];
    class Recorder {
      async prepareToRecordAsync() { active = scenario !== 'background'; }
      record() { actions.push('record'); this.isRecording = scenario === 'recording'; }
      async stop() { actions.push('stop'); }
    }
    const { useVoiceRecorderStore: recorder } = load('src/hooks/useVoiceRecorder.ts', {
      zustand: { create }, 'react-native': { Platform: { OS: 'android' } },
      'expo-audio': {
        getRecordingPermissionsAsync: async () => ({ granted: true }),
        setAudioModeAsync: async () => {}, RecordingPresets: {}, AudioModule: { AudioRecorder: Recorder },
      },
      'expo-file-system': {}, '../../modules/sakura-wake': { stopWakeWord: async () => {} },
      '../stores/useChatStore': { useChatStore: create(() => ({ setSakuraState() {} })) },
      '../stores/useMusicStore': { useMusicStore: create(() => ({ duckVolume: async () => {} })) },
      './useWakeControlStore': { useWakeControlStore: mic },
    });
    const started = scenario === 'recording';
    assert.equal(await recorder.getState().startRecording(() => active), started);
    assert.equal(recorder.getState().isRecording, started);
    assert.deepEqual(actions, started ? ['record'] : active ? ['record', 'stop'] : ['stop']);
    assert.equal(mic.getState().micBusy, started);
  });
}
