// Run from mobile with node scripts/test-watch-bridge.cjs. No emulator, sockets or microphone.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');

function load(file, imports) {
  const name = path.resolve(__dirname, '..', file);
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

function setup(t) {
  const events = {};
  const sent = [];
  const settings = { notificationsEnabled: true, watch_gesture_enabled: true, load: async () => {} };
  const flags = { claim: true, native: false };
  const on = (name, cb) => {
    events[name] = cb;
    return () => { delete events[name]; };
  };
  const native = {
    addListener: (name, cb) => ({ remove: on(name, cb) }),
    sendWatchTelemetry: async () => true,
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
    sendRemoteCommand: async target => sent.push(['pc', target]),
  };
  const bridge = load('src/services/watchBridge.ts', {
    'react-native': react, 'expo-battery': { addBatteryLevelListener: battery, addBatteryStateListener: battery },
    '../../modules/sakura-wake': wake, '../api/client': { sakuraClient: client },
    './telemetry': { getDeviceTelemetry: async () => ({}) }, './ttsPlayer': { ttsPlayer: {} },
    '../stores/usePhoneSettingsStore': { usePhoneSettingsStore: store(settings) },
    '../stores/useConnectionStore': { useConnectionStore: store({ linkInfo: { state: 'connected' }, init: async () => {} }) },
    '../stores/useDevicesStore': { useDevicesStore: store({ devices: [{ id: 'pc', online: true }], bindEvents() {} }) },
    '../hooks/useWakeControlStore': { useWakeControlStore: store({ requestGestureWake: () => sent.push(['phone']) }) },
  });
  t.after(() => bridge.stopWatchBridge());
  bridge.startWatchBridge();
  const gesture = targetMic => events.onWatchRequest({
    json: JSON.stringify({ type: 'gesture_wake', req_id: 'p', targetMic }),
  });
  return { flags, sent, settings, events, gesture, bridge };
}

test('expired JS claim must leave the microphone to native fallback', t => {
  const { flags, gesture, sent } = setup(t);
  flags.claim = false;
  gesture('pc');
  gesture('phone');
  assert.deepEqual(sent, []);
});

test('gesture respects target and disabled setting', t => {
  const { gesture, sent, settings } = setup(t);
  gesture('pc');
  gesture('phone');
  settings.watch_gesture_enabled = false;
  gesture('phone');
  assert.deepEqual(sent, [['pc', 'pc'], ['phone']]);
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
