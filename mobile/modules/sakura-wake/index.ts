import { requireOptionalNativeModule } from 'expo-modules-core';
import { Platform } from 'react-native';

export interface WakeWordEvent {
  phrase: string;
  text: string;
}

export interface WakeStateEvent {
  state: 'idle' | 'listening' | 'triggered' | 'permission_denied' | 'model_missing' | 'mic_error' | 'error';
}

export type MediaActionType = 'play' | 'pause' | 'next' | 'previous' | 'toggle_like' | 'seek';

export interface MediaActionEvent {
  action: MediaActionType;
  positionMs?: number;
}

export interface WatchRequestEvent {
  json: string;
}

export interface WatchTelemetryEvent {
  json: string;
}

export interface NfcTapEvent {
  aid: string;
  payload: string;
}

export interface TtsStateEvent {
  speaking: boolean;
}

export interface TtsAudioLevelEvent {
  level: number;
}

export interface NativeVpsMessageEvent {
  json: string;
}

export interface NativeConnectionStateEvent {
  state: 'disconnected' | 'connecting' | 'connected' | 'pairing_required' | 'error';
  connected: boolean;
  secure: boolean;
  transport: 'noise' | 'ws' | null;
  latencyMs: number | null;
  master: boolean | null;
  reason: string | null;
  url?: string;
  deviceId?: string;
}

export interface NativeServerKeyRotatedEvent {
  pub: string;
}

export interface NativeDeviceIdAssignedEvent {
  deviceId: string;
}

export interface NativeTransportConfigPayload {
  url?: string;
  token?: string;
  deviceId?: string;
  devicePrivB64?: string | null;
  serverPubB64?: string | null;
  voiceRepliesEnabled?: boolean;
  ttsSpeed?: number;
  notificationsEnabled?: boolean;
  directCallsEnabled?: boolean;
  watchGestureEnabled?: boolean;
  micRoutingMode?: string;
  telemetryEnabled?: boolean;
  autoConnect?: boolean;
}

export interface NativeMediaStatePayload {
  trackId: string;
  title: string;
  artist: string;
  album: string;
  artworkUrl: string | null;
  durationMs: number;
  positionMs: number;
  isPlaying: boolean;
  isLiked: boolean;
  hasPrev: boolean;
  hasNext: boolean;
}

interface SakuraWakeNative {
  isSupported(): boolean;
  start(phrases?: string[]): Promise<boolean>;
  stop(): Promise<boolean>;
  sendWatchTelemetry(json: string): Promise<boolean>;
  sendWatchReply(text: string): Promise<boolean>;
  sendWatchAlert?(text: string): Promise<boolean>;
  sendWatchListening?(reqId: string): Promise<boolean>;
  sendWatchError(reqId: string | null, message: string): Promise<boolean>;
  ackWatchRequest(reqId: string): boolean;
  syncTransportConfig(config: NativeTransportConfigPayload): boolean;
  setJsForegroundActive(active: boolean): boolean;
  isNativeTransportSupported(): boolean;
  nativeSendJson(json: string): boolean;
  getNativeConnectionState(): NativeConnectionStateEvent;
  nativeReconnect(): boolean;
  nativeDisconnect(): boolean;
  isIgnoringBatteryOptimizations(): boolean;
  requestIgnoreBatteryOptimizations(): boolean;
  configurePhoneActions(): boolean;
  configurePhoneFolder(): boolean;
  configurePhoneSteps(): boolean;
  configureTrustedCalls(): boolean;
  isBackgroundServiceRunning(): boolean;
  setKeepScreenAwake(keepAwake: boolean): boolean;
  ttsFeedChunk(audioBase64: string, sampleRate: number, turnId: string | null, speed: number): boolean;
  ttsFinishTurn(turnId: string | null): boolean;
  ttsStop(): boolean;
  isWatchBluetoothConnected(): boolean;
  isHeadphonesConnected(): boolean;
  startBackgroundService(): boolean;
  stopBackgroundService(): boolean;
  enableNfcReader(): boolean;
  disableNfcReader(): boolean;
  showNotification(title: string, body: string, route?: string | null, tag?: string | null): boolean;
  updateMediaState(payload: NativeMediaStatePayload): boolean;
  clearMediaState(): boolean;
  addListener(eventName: 'onWakeWord', listener: (ev: WakeWordEvent) => void): { remove: () => void };
  addListener(eventName: 'onWakeState', listener: (ev: WakeStateEvent) => void): { remove: () => void };
  addListener(eventName: 'onMediaAction', listener: (ev: MediaActionEvent) => void): { remove: () => void };
  addListener(eventName: 'onWatchRequest', listener: (ev: WatchRequestEvent) => void): { remove: () => void };
  addListener(eventName: 'onWatchTelemetry', listener: (ev: WatchTelemetryEvent) => void): { remove: () => void };
  addListener(eventName: 'onNfcTap', listener: (ev: NfcTapEvent) => void): { remove: () => void };
  addListener(eventName: 'onTtsState', listener: (ev: TtsStateEvent) => void): { remove: () => void };
  addListener(eventName: 'onTtsAudioLevel', listener: (ev: TtsAudioLevelEvent) => void): { remove: () => void };
  addListener(eventName: 'onNativeVpsMessage', listener: (ev: NativeVpsMessageEvent) => void): { remove: () => void };
  addListener(eventName: 'onNativeConnectionState', listener: (ev: NativeConnectionStateEvent) => void): { remove: () => void };
  addListener(eventName: 'onNativeServerKeyRotated', listener: (ev: NativeServerKeyRotatedEvent) => void): { remove: () => void };
  addListener(eventName: 'onNativeDeviceIdAssigned', listener: (ev: NativeDeviceIdAssignedEvent) => void): { remove: () => void };
}

const nativeWake =
  Platform.OS === 'android' ? requireOptionalNativeModule<SakuraWakeNative>('SakuraWake') : null;

export function isWakeWordSupported(): boolean {
  if (!nativeWake) return false;
  try {
    return Boolean(nativeWake.isSupported());
  } catch {
    return false;
  }
}

export async function startWakeWord(phrases?: string[]): Promise<boolean> {
  if (!nativeWake) return false;
  try {
    return await nativeWake.start(phrases);
  } catch {
    return false;
  }
}

export async function stopWakeWord(): Promise<void> {
  if (!nativeWake) return;
  try {
    await nativeWake.stop();
  } catch {}
}

export function addWakeWordListener(listener: (ev: WakeWordEvent) => void): { remove: () => void } {
  if (!nativeWake) return { remove: () => {} };
  return nativeWake.addListener('onWakeWord', listener);
}

export function addWakeStateListener(listener: (ev: WakeStateEvent) => void): { remove: () => void } {
  if (!nativeWake) return { remove: () => {} };
  return nativeWake.addListener('onWakeState', listener);
}

export function showPopupNotification(
  title: string,
  body: string,
  route?: string | null,
  tag?: string | null
): boolean {
  if (!nativeWake || typeof nativeWake.showNotification !== 'function') return false;
  try {
    return Boolean(nativeWake.showNotification(title, body, route ?? null, tag ?? null));
  } catch {
    return false;
  }
}

export function updateNativeMediaState(payload: NativeMediaStatePayload): boolean {
  if (!nativeWake || typeof nativeWake.updateMediaState !== 'function') return false;
  try {
    return Boolean(nativeWake.updateMediaState(payload));
  } catch {
    return false;
  }
}

export function clearNativeMediaState(): void {
  if (!nativeWake || typeof nativeWake.clearMediaState !== 'function') return;
  try {
    nativeWake.clearMediaState();
  } catch {}
}

export function addMediaActionListener(listener: (ev: MediaActionEvent) => void): { remove: () => void } {
  if (!nativeWake) return { remove: () => {} };
  return nativeWake.addListener('onMediaAction', listener);
}

export async function sendWatchTelemetry(payload: Record<string, unknown>): Promise<boolean> {
  if (!nativeWake) return false;
  return nativeWake.sendWatchTelemetry(JSON.stringify(payload));
}

export async function sendWatchReply(text: string): Promise<boolean> {
  if (!nativeWake) return false;
  return nativeWake.sendWatchReply(text);
}

export async function sendWatchAlert(text: string): Promise<boolean> {
  if (!nativeWake?.sendWatchAlert || !text.trim()) return false;
  return nativeWake.sendWatchAlert(text.trim().slice(0, 600));
}

export async function sendWatchListening(reqId: string): Promise<boolean> {
  return nativeWake?.sendWatchListening?.(reqId) ?? false;
}

export async function sendWatchError(reqId: string | null, message: string): Promise<boolean> {
  if (!nativeWake || typeof nativeWake.sendWatchError !== 'function') return false;
  try {
    return await nativeWake.sendWatchError(reqId, message);
  } catch {
    return false;
  }
}

export function ackWatchRequest(reqId: string): boolean {
  if (!nativeWake || typeof nativeWake.ackWatchRequest !== 'function') return false;
  try {
    return Boolean(nativeWake.ackWatchRequest(reqId));
  } catch {
    return false;
  }
}

export function syncNativeTransportConfig(config: NativeTransportConfigPayload): boolean {
  if (!nativeWake || typeof nativeWake.syncTransportConfig !== 'function') return false;
  try {
    return Boolean(nativeWake.syncTransportConfig(config));
  } catch {
    return false;
  }
}

export function setJsForegroundActive(active: boolean): boolean {
  if (!nativeWake || typeof nativeWake.setJsForegroundActive !== 'function') return false;
  try {
    return Boolean(nativeWake.setJsForegroundActive(active));
  } catch {
    return false;
  }
}

export function isNativeTransportSupported(): boolean {
  if (Platform.OS !== 'android' || !nativeWake || typeof nativeWake.isNativeTransportSupported !== 'function') {
    return false;
  }
  try {
    return Boolean(nativeWake.isNativeTransportSupported());
  } catch {
    return false;
  }
}

export function nativeSendJson(json: string): boolean {
  if (!nativeWake || typeof nativeWake.nativeSendJson !== 'function') return false;
  try {
    return Boolean(nativeWake.nativeSendJson(json));
  } catch {
    return false;
  }
}

export function getNativeConnectionState(): NativeConnectionStateEvent | null {
  if (!nativeWake || typeof nativeWake.getNativeConnectionState !== 'function') return null;
  try {
    return nativeWake.getNativeConnectionState();
  } catch {
    return null;
  }
}

export function nativeReconnect(): boolean {
  if (!nativeWake || typeof nativeWake.nativeReconnect !== 'function') return false;
  try {
    return Boolean(nativeWake.nativeReconnect());
  } catch {
    return false;
  }
}

export function nativeDisconnect(): boolean {
  if (!nativeWake || typeof nativeWake.nativeDisconnect !== 'function') return false;
  try {
    return Boolean(nativeWake.nativeDisconnect());
  } catch {
    return false;
  }
}

export function addNativeVpsMessageListener(
  listener: (ev: NativeVpsMessageEvent) => void
): { remove: () => void } {
  if (!nativeWake) return { remove: () => {} };
  return nativeWake.addListener('onNativeVpsMessage', listener);
}

export function addNativeConnectionStateListener(
  listener: (ev: NativeConnectionStateEvent) => void
): { remove: () => void } {
  if (!nativeWake) return { remove: () => {} };
  return nativeWake.addListener('onNativeConnectionState', listener);
}

export function addNativeServerKeyRotatedListener(
  listener: (ev: NativeServerKeyRotatedEvent) => void
): { remove: () => void } {
  if (!nativeWake) return { remove: () => {} };
  return nativeWake.addListener('onNativeServerKeyRotated', listener);
}

export function addNativeDeviceIdAssignedListener(
  listener: (ev: NativeDeviceIdAssignedEvent) => void
): { remove: () => void } {
  if (!nativeWake) return { remove: () => {} };
  return nativeWake.addListener('onNativeDeviceIdAssigned', listener);
}

export function isIgnoringBatteryOptimizations(): boolean {
  if (!nativeWake || typeof nativeWake.isIgnoringBatteryOptimizations !== 'function') return true;
  try {
    return Boolean(nativeWake.isIgnoringBatteryOptimizations());
  } catch {
    return false;
  }
}

export function configureTrustedCalls(): boolean {
  try {
    return Boolean(nativeWake?.configureTrustedCalls?.());
  } catch {
    return false;
  }
}

export function configurePhoneSteps(): boolean {
  try {
    return Boolean(nativeWake?.configurePhoneSteps?.());
  } catch {
    return false;
  }
}

export function configurePhoneFolder(): boolean {
  try {
    return Boolean(nativeWake?.configurePhoneFolder?.());
  } catch {
    return false;
  }
}

export function configurePhoneActions(): boolean {
  try {
    return Boolean(nativeWake?.configurePhoneActions?.());
  } catch {
    return false;
  }
}

export function requestIgnoreBatteryOptimizations(): boolean {
  if (!nativeWake || typeof nativeWake.requestIgnoreBatteryOptimizations !== 'function') return false;
  try {
    return Boolean(nativeWake.requestIgnoreBatteryOptimizations());
  } catch {
    return false;
  }
}

export function isBackgroundServiceRunning(): boolean {
  if (!nativeWake || typeof nativeWake.isBackgroundServiceRunning !== 'function') return false;
  try {
    return Boolean(nativeWake.isBackgroundServiceRunning());
  } catch {
    return false;
  }
}

export function setKeepScreenAwake(keepAwake: boolean): boolean {
  if (!nativeWake || typeof nativeWake.setKeepScreenAwake !== 'function') return false;
  try {
    return Boolean(nativeWake.setKeepScreenAwake(keepAwake));
  } catch {
    return false;
  }
}

export function isNativeTtsAvailable(): boolean {
  return Boolean(nativeWake && typeof nativeWake.ttsFeedChunk === 'function');
}

export function nativeTtsFeedChunk(
  audioBase64: string,
  sampleRate = 24000,
  turnId: string | null = null,
  speed = 1.0
): boolean {
  if (!nativeWake || typeof nativeWake.ttsFeedChunk !== 'function') return false;
  try {
    return Boolean(nativeWake.ttsFeedChunk(audioBase64, sampleRate, turnId, speed));
  } catch {
    return false;
  }
}

export function nativeTtsFinishTurn(turnId: string | null = null): boolean {
  if (!nativeWake || typeof nativeWake.ttsFinishTurn !== 'function') return false;
  try {
    return Boolean(nativeWake.ttsFinishTurn(turnId));
  } catch {
    return false;
  }
}

export function nativeTtsStop(): boolean {
  if (!nativeWake || typeof nativeWake.ttsStop !== 'function') return false;
  try {
    return Boolean(nativeWake.ttsStop());
  } catch {
    return false;
  }
}

export function addTtsStateListener(listener: (ev: TtsStateEvent) => void): { remove: () => void } {
  if (!nativeWake) return { remove: () => {} };
  return nativeWake.addListener('onTtsState', listener);
}

export function addTtsAudioLevelListener(listener: (ev: TtsAudioLevelEvent) => void): { remove: () => void } {
  if (!nativeWake) return { remove: () => {} };
  return nativeWake.addListener('onTtsAudioLevel', listener);
}

export function addWatchRequestListener(listener: (ev: WatchRequestEvent) => void): { remove: () => void } {
  if (!nativeWake) return { remove: () => {} };
  return nativeWake.addListener('onWatchRequest', listener);
}

export function addWatchTelemetryListener(listener: (ev: WatchTelemetryEvent) => void): { remove: () => void } {
  if (!nativeWake) return { remove: () => {} };
  return nativeWake.addListener('onWatchTelemetry', listener);
}

export function startWatchBackgroundService(): boolean {
  if (!nativeWake || typeof nativeWake.startBackgroundService !== 'function') return false;
  try {
    return Boolean(nativeWake.startBackgroundService());
  } catch {
    return false;
  }
}

export function isWatchBluetoothConnected(): boolean {
  if (!nativeWake || typeof nativeWake.isWatchBluetoothConnected !== 'function') return false;
  try {
    return Boolean(nativeWake.isWatchBluetoothConnected());
  } catch {
    return false;
  }
}

export function isHeadphonesConnected(): boolean {
  if (!nativeWake || typeof nativeWake.isHeadphonesConnected !== 'function') return false;
  try {
    return Boolean(nativeWake.isHeadphonesConnected());
  } catch {
    return false;
  }
}

export function stopWatchBackgroundService(): boolean {
  if (!nativeWake || typeof nativeWake.stopBackgroundService !== 'function') return false;
  try {
    return Boolean(nativeWake.stopBackgroundService());
  } catch {
    return false;
  }
}

export function enableSakuraNfcReader(): boolean {
  if (!nativeWake || typeof nativeWake.enableNfcReader !== 'function') return false;
  try {
    return Boolean(nativeWake.enableNfcReader());
  } catch {
    return false;
  }
}

export function disableSakuraNfcReader(): boolean {
  if (!nativeWake || typeof nativeWake.disableNfcReader !== 'function') return false;
  try {
    return Boolean(nativeWake.disableNfcReader());
  } catch {
    return false;
  }
}

export function addNfcTapListener(listener: (ev: NfcTapEvent) => void): { remove: () => void } {
  if (!nativeWake) return { remove: () => {} };
  return nativeWake.addListener('onNfcTap', listener);
}
