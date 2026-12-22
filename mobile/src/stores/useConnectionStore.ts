/**
 * Connection Store — управляет подключением WSS, ключами защищённого канала Noise (securechannel/1)
 * и сохранением состояния в AsyncStorage.
 */

import * as Network from 'expo-network';
import { AppState, Platform } from 'react-native';
import { create } from 'zustand';
import {
  setJsForegroundActive,
  syncNativeTransportConfig,
} from '../../modules/sakura-wake';
import { sakuraClient } from '../api/client';
import { LinkInfo, LinkState } from '../api/types';
import { safeStorage } from '../services/storage';
import { getDeviceTelemetry } from '../services/telemetry';

const KEY_URL = 'sakura_server_url';
const KEY_TOKEN = 'sakura_ws_token';
const KEY_DEVICE_ID = 'sakura_device_id';
const KEY_DEVICE_PRIV = 'sakura_device_priv_b64';
const KEY_DEVICE_FP = 'sakura_device_fp';
const KEY_SERVER_PUB = 'sakura_server_pub_b64';
const KEY_SERVER_FP = 'sakura_server_fp';

export const DEFAULT_SERVER_URL = '';
export const DEFAULT_WS_TOKEN = '';

async function setMany(entries: [string, string][]): Promise<void> {
  await Promise.all(entries.map(([k, v]) => safeStorage.setItem(k, v)));
}

async function removeMany(keys: string[]): Promise<void> {
  await Promise.all(keys.map((k) => safeStorage.removeItem(k)));
}

interface ConnectionState {
  linkState: LinkState;
  linkInfo: LinkInfo;
  serverUrl: string;
  token: string;
  deviceId: string;
  devicePrivB64: string | null;
  deviceFp: string | null;
  serverPubB64: string | null;
  serverFp: string | null;
  isPaired: boolean;
  isPairing: boolean;
  isInitialized: boolean;
  error: string | null;

  init: () => Promise<void>;
  connect: (url: string, token: string) => Promise<void>;
  pairDevice: (uriOrWords: string, urlOverride?: string, deviceName?: string) => Promise<void>;
  disconnect: () => void;
  resetPairing: () => Promise<void>;
  reset: () => Promise<void>;
}

sakuraClient.setTelemetryProvider(getDeviceTelemetry);

let initInFlight: Promise<void> | null = null;
let lifecycleBound = false;
let lastNetworkSig = '';

function syncToNative(state: {
  serverUrl: string;
  token: string;
  deviceId: string;
  devicePrivB64: string | null;
  serverPubB64: string | null;
  autoConnect?: boolean;
}) {
  if (Platform.OS !== 'android') return;
  syncNativeTransportConfig({
    url: state.serverUrl,
    token: state.token,
    deviceId: state.deviceId,
    devicePrivB64: state.devicePrivB64,
    serverPubB64: state.serverPubB64,
    ...(typeof state.autoConnect === 'boolean' ? { autoConnect: state.autoConnect } : {}),
  });
}

function bindConnectionLifecycle() {
  if (lifecycleBound) return;
  lifecycleBound = true;

  if (Platform.OS === 'android') {
    setJsForegroundActive(AppState.currentState === 'active');
  }

  AppState.addEventListener('change', (nextState) => {
    const isActive = nextState === 'active';
    if (Platform.OS === 'android') {
      setJsForegroundActive(isActive);
    }
    if (isActive) {
      // Returning from background: native just yielded "phone", verify or reconnect JS WS
      sakuraClient.ensureAlive('app_active', false);
    }
  });

  if (Platform.OS !== 'web' && typeof Network.addNetworkStateListener === 'function') {
    Network.addNetworkStateListener((ev) => {
      const sig = `${ev.type ?? 'unknown'}:${Boolean(ev.isConnected)}:${Boolean(ev.isInternetReachable)}`;
      if (sig === lastNetworkSig) return;
      const hadPrev = lastNetworkSig !== '';
      lastNetworkSig = sig;
      if (hadPrev && ev.isConnected && AppState.currentState === 'active' && !sakuraClient.isUsingNativeTransport()) {
        // Wi-Fi <-> 4G/5G switch while foreground (non-Android / JS WS fallback only;
        // on Android, SakuraNativeTransport already handles ConnectivityManager.NetworkCallback natively)
        sakuraClient.ensureAlive(`net_switch:${ev.type}`, true);
      }
    });
  }
}

export const useConnectionStore = create<ConnectionState>((set, get) => {
  sakuraClient.onLinkState((linkState, linkInfo) => {
    set({ linkState, linkInfo });
  });

  sakuraClient.onServerKeyRotated(async (newPubB64, newFp) => {
    set({ serverPubB64: newPubB64, serverFp: newFp });
    syncToNative({ ...get(), serverPubB64: newPubB64 });
    await setMany([
      [KEY_SERVER_PUB, newPubB64],
      [KEY_SERVER_FP, newFp],
    ]);
  });

  sakuraClient.onDeviceIdAssigned(async (assignedId) => {
    if (assignedId && assignedId !== get().deviceId) {
      set({ deviceId: assignedId });
      syncToNative({ ...get(), deviceId: assignedId });
      await safeStorage.setItem(KEY_DEVICE_ID, assignedId);
    }
  });

  return {
    linkState: 'disconnected',
    linkInfo: sakuraClient.getLinkInfo(),
    serverUrl: DEFAULT_SERVER_URL,
    token: DEFAULT_WS_TOKEN,
    deviceId: 'phone',
    devicePrivB64: null,
    deviceFp: null,
    serverPubB64: null,
    serverFp: null,
    isPaired: false,
    isPairing: false,
    isInitialized: false,
    error: null,

    init: async () => {
      if (get().isInitialized) return;
      if (initInFlight) return initInFlight;
      initInFlight = (async () => {
        try {
          const [savedUrl, savedToken, savedId, savedPriv, savedDevFp, savedSrvPub, savedSrvFp] =
            await Promise.all([
              safeStorage.getItem(KEY_URL),
              safeStorage.getItem(KEY_TOKEN),
              safeStorage.getItem(KEY_DEVICE_ID),
              safeStorage.getItem(KEY_DEVICE_PRIV),
              safeStorage.getItem(KEY_DEVICE_FP),
              safeStorage.getItem(KEY_SERVER_PUB),
              safeStorage.getItem(KEY_SERVER_FP),
            ]);

          const serverUrl = savedUrl || DEFAULT_SERVER_URL;
          const token = savedToken || DEFAULT_WS_TOKEN;
          const deviceId = savedId || 'phone';
          const devicePrivB64 = savedPriv || null;
          const deviceFp = savedDevFp || null;
          const serverPubB64 = savedSrvPub || null;
          const serverFp = savedSrvFp || null;
          const isPaired = Boolean(devicePrivB64 && serverPubB64);

          set({
            serverUrl,
            token,
            deviceId,
            devicePrivB64,
            deviceFp,
            serverPubB64,
            serverFp,
            isPaired,
            isInitialized: true,
          });

          syncToNative({ serverUrl, token, deviceId, devicePrivB64, serverPubB64, autoConnect: Boolean(serverUrl && (token || (devicePrivB64 && serverPubB64))) });
          bindConnectionLifecycle();

          if (serverUrl && (token || (devicePrivB64 && serverPubB64))) {
            sakuraClient.connect({
              url: serverUrl,
              token,
              deviceId,
              devicePrivB64,
              serverPubB64,
            });
          }
        } catch (e: any) {
          set({ isInitialized: true, error: e?.message || 'Ошибка чтения хранилища' });
        } finally {
          initInFlight = null;
        }
      })();
      return initInFlight;
    },

    connect: async (url: string, token: string) => {
      const cleanUrl = url.trim();
      const cleanToken = token.trim();
      set({ serverUrl: cleanUrl, token: cleanToken, error: null });

      await setMany([
        [KEY_URL, cleanUrl],
        [KEY_TOKEN, cleanToken],
      ]);

      const { deviceId, devicePrivB64, serverPubB64 } = get();
      syncToNative({
        serverUrl: cleanUrl,
        token: cleanToken,
        deviceId,
        devicePrivB64,
        serverPubB64,
        autoConnect: true,
      });
      sakuraClient.connect({
        url: cleanUrl,
        token: cleanToken,
        deviceId,
        devicePrivB64,
        serverPubB64,
      });
    },

    pairDevice: async (uriOrWords: string, urlOverride?: string, deviceName?: string) => {
      set({ isPairing: true, error: null });
      try {
        const currentUrl = (urlOverride || get().serverUrl || DEFAULT_SERVER_URL).trim();
        const res = await sakuraClient.pair({
          fallbackUrl: currentUrl,
          uriOrWords,
          existingDevicePrivB64: get().linkState === 'connected' ? get().devicePrivB64 : null,
          deviceIdHint: 'phone',
          deviceName: deviceName || 'Телефон',
        });

        await setMany([
          [KEY_URL, res.url],
          [KEY_DEVICE_ID, res.deviceId],
          [KEY_DEVICE_PRIV, res.devicePrivB64],
          [KEY_DEVICE_FP, res.deviceFp],
          [KEY_SERVER_PUB, res.serverPubB64],
          [KEY_SERVER_FP, res.serverFp],
        ]);

        set({
          serverUrl: res.url,
          deviceId: res.deviceId,
          devicePrivB64: res.devicePrivB64,
          deviceFp: res.deviceFp,
          serverPubB64: res.serverPubB64,
          serverFp: res.serverFp,
          isPaired: true,
          isPairing: false,
          error: null,
        });

        syncToNative({
          serverUrl: res.url,
          token: get().token,
          deviceId: res.deviceId,
          devicePrivB64: res.devicePrivB64,
          serverPubB64: res.serverPubB64,
          autoConnect: true,
        });

        sakuraClient.connect({
          url: res.url,
          token: get().token,
          deviceId: res.deviceId,
          devicePrivB64: res.devicePrivB64,
          serverPubB64: res.serverPubB64,
        });
      } catch (e: any) {
        set({ isPairing: false, error: e?.message || 'Не удалось выполнить спаривание' });
        throw e;
      }
    },

    disconnect: () => {
      sakuraClient.disconnect();
    },

    resetPairing: async () => {
      sakuraClient.disconnect();
      await removeMany([
        KEY_DEVICE_ID,
        KEY_DEVICE_PRIV,
        KEY_DEVICE_FP,
        KEY_SERVER_PUB,
        KEY_SERVER_FP,
      ]);
      set({
        deviceId: 'phone',
        devicePrivB64: null,
        deviceFp: null,
        serverPubB64: null,
        serverFp: null,
        isPaired: false,
        error: null,
      });
      syncToNative({
        serverUrl: get().serverUrl,
        token: get().token,
        deviceId: 'phone',
        devicePrivB64: null,
        serverPubB64: null,
        autoConnect: false,
      });
    },

    reset: async () => {
      sakuraClient.disconnect();
      syncToNative({
        serverUrl: '',
        token: '',
        deviceId: 'phone',
        devicePrivB64: null,
        serverPubB64: null,
        autoConnect: false,
      });
      await removeMany([
        KEY_URL,
        KEY_TOKEN,
        KEY_DEVICE_ID,
        KEY_DEVICE_PRIV,
        KEY_DEVICE_FP,
        KEY_SERVER_PUB,
        KEY_SERVER_FP,
      ]);
      set({
        serverUrl: DEFAULT_SERVER_URL,
        token: DEFAULT_WS_TOKEN,
        deviceId: 'phone',
        devicePrivB64: null,
        deviceFp: null,
        serverPubB64: null,
        serverFp: null,
        isPaired: false,
        linkState: 'disconnected',
        error: null,
      });
    },
  };
});
