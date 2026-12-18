import { isHeadphonesConnected } from '../../modules/sakura-wake';
import type { UserContextEnvelope } from '../api/types';
import { getDeviceTelemetry } from '../services/telemetry';
import { useDevicesStore } from '../stores/useDevicesStore';

export interface BuildEnvelopeParams {
  textOrAudio: string;
  isAudio?: boolean;
  audioMime?: string;
  originDevice: 'watch' | 'pc' | 'phone';
  triggerType: 'pinch_gesture' | 'voice_wake' | 'button';
  preferredReplyDevice: 'watch' | 'pc' | 'phone';
}

export async function buildPhoneContextEnvelope(
  params: BuildEnvelopeParams
): Promise<UserContextEnvelope> {
  const devices = useDevicesStore.getState().devices;
  const pc =
    devices.find((d) => d.id === 'pc' && d.kind === 'pc' && d.online) ||
    devices.find((d) => d.kind === 'pc' && d.online);
  const watch = devices.find((d) => d.online && (d.id === 'watch' || d.kind === 'watch'));
  const phoneTelemetry = await getDeviceTelemetry();

  const localNow = new Date();
  const pad = (n: number) => String(n).padStart(2, '0');
  const localTime =
    `${localNow.getFullYear()}-${pad(localNow.getMonth() + 1)}-${pad(localNow.getDate())}` +
    `T${pad(localNow.getHours())}:${pad(localNow.getMinutes())}:${pad(localNow.getSeconds())}`;

  return {
    input: {
      text_or_audio: params.textOrAudio,
      is_audio: Boolean(params.isAudio),
      audio_mime: params.audioMime || 'audio/mp4',
      origin_device: params.originDevice,
      trigger_type: params.triggerType,
      preferred_reply_device: params.preferredReplyDevice,
    },
    user_state: {
      heart_rate_bpm: watch?.stats?.heart_rate ?? null,
      activity_state: 'still',
      steps_today: watch?.stats?.steps ?? null,
      local_time: localTime,
    },
    environment: {
      pc_online: Boolean(pc?.online),
      pc_presence: pc?.stats?.presence || (pc ? 'UNKNOWN' : 'AWAY'),
      pc_idle_seconds: pc?.stats?.idle_seconds ?? null,
      pc_active_window: pc?.stats?.active_window ?? null,
      pc_media_playing: Boolean(pc?.stats?.media_playing),
      phone_battery: phoneTelemetry.battery ?? null,
      watch_battery: watch?.stats?.battery ?? null,
      headphones_connected: isHeadphonesConnected(),
    },
  };
}
