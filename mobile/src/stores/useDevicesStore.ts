/**
 * Devices Store — manages multi-device state and presence in the Sakura mesh.
 */

import { create } from 'zustand';
import { sakuraClient } from '../api/client';
import { Device } from '../api/types';

interface DevicesState {
  devices: Device[];
  isLoading: boolean;
  bound: boolean;

  bindEvents: () => void;
  fetchDevices: () => Promise<void>;
  updateDevice: (device: Device) => void;
}

// Only the latest list from the current socket may replace live device presence.
let revision = 0;
const duringFetch = new Map<string, Device>();
const withLocalWatch = (devices: Device[], previous: Device[]) => {
  const watch = previous.find(device => device.id === 'watch');
  return watch ? [...devices.filter(device => device.id !== 'watch'), watch] : devices;
};

export const useDevicesStore = create<DevicesState>((set, get) => ({
  devices: [],
  isLoading: false,
  bound: false,

  bindEvents: () => {
    if (get().bound) return;

    sakuraClient.on<any>('device_update', (payload) => {
      if (payload?.device && sakuraClient.getStatus() === 'connected') {
        if (get().isLoading) duringFetch.set(payload.device.id, payload.device);
        get().updateDevice(payload.device);
      }
    });

    sakuraClient.on<any>('devices', (payload) => {
      if (Array.isArray(payload?.devices) && sakuraClient.getStatus() === 'connected') {
        revision++;
        duringFetch.clear();
        set(state => ({ devices: withLocalWatch(payload.devices, state.devices), isLoading: false }));
      }
    });

    let online = false;
    sakuraClient.onLinkState((state) => {
      if (online === (state === 'connected')) return;
      online = state === 'connected';
      if (state === 'connected') {
        void get().fetchDevices();
      } else {
        revision++;
        duringFetch.clear();
        set(state => ({ devices: withLocalWatch([], state.devices), isLoading: false }));
      }
    });

    set({ bound: true });
  },

  fetchDevices: async () => {
    const seq = ++revision;
    duringFetch.clear();
    set({ isLoading: true });
    try {
      const list = await sakuraClient.getDevices();
      if (seq === revision && sakuraClient.getStatus() === 'connected') {
        const merged = new Map(list.map(device => [device.id, device]));
        for (const [id, device] of duringFetch) merged.set(id, { ...merged.get(id), ...device });
        duringFetch.clear();
        set(state => ({ devices: withLocalWatch([...merged.values()], state.devices), isLoading: false }));
      }
    } catch {
      if (seq === revision) set({ isLoading: false });
    }
  },

  updateDevice: (updated: Device) => {
    set((state) => {
      const idx = state.devices.findIndex((d) => d.id === updated.id);
      if (idx >= 0) {
        const next = [...state.devices];
        next[idx] = { ...next[idx], ...updated };
        return { devices: next };
      }
      return { devices: [...state.devices, updated] };
    });
  },
}));
