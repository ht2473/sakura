/**
 * Sakura Protocol v2 TypeScript Types & Interfaces.
 * Based on desktop/docs/PROTOCOL.md and sakura_core/proto_v2.py.
 */

export type Role = 'user' | 'assistant' | 'system';
export type Channel = 'voice' | 'text' | 'telegram';
export type DeviceKind = 'pc' | 'phone' | 'watch' | 'tablet' | 'headphones' | 'other';
export type LinkState = 'disconnected' | 'connecting' | 'connected' | 'pairing_required' | 'error';
export type SakuraState = 'idle' | 'listening' | 'thinking' | 'speaking';

export interface LinkInfo {
  state: LinkState;
  secure: boolean;
  transport: 'noise' | 'ws' | null;
  reason: string | null;
  master: boolean | null;
}

export interface Message {
  id: string;
  ts: number;
  role: Role;
  text: string;
  channel?: Channel | 'proactive';
  device?: string;
  source?: 'mic' | 'ui' | 'e2e' | 'api' | 'server' | 'system';
  kind?: 'ack' | 'template' | 'error' | 'proactive' | 'command' | 'voice_only';
  client_msg_id?: string;
  reply_to?: string;
  turn_id?: string | null;
  pending?: boolean;
  streaming?: boolean;
  transcription?: string;
}

export interface DeviceStats {
  cpu?: number | null;
  ram?: number | null;
  gpu?: number | null;
  gpu_temp?: number | null;
  vram?: number | null;
  gpu_name?: string | null;
  battery?: number | null;
  charging?: boolean | null;
  wifi?: string | null;
  signal?: number | null;
  temperature?: number | null;
  network_rx?: number | null;
  network_tx?: number | null;
  heart_rate?: number | null;
  steps?: number | null;
  sleep_minutes?: number | null;
  presence?: 'AT_DESK' | 'AWAY' | string | null;
  idle_seconds?: number | null;
  active_window?: string | null;
  media_playing?: boolean | null;
}

export interface UserContextEnvelope {
  input: {
    text_or_audio: string;
    is_audio?: boolean;
    audio_mime?: string;
    origin_device: 'watch' | 'pc' | 'phone';
    trigger_type: 'pinch_gesture' | 'voice_wake' | 'button';
    preferred_reply_device: 'watch' | 'pc' | 'phone';
  };
  user_state: {
    heart_rate_bpm?: number | null;
    activity_state?: 'still' | 'walking' | 'resting' | string;
    steps_today?: number | null;
    local_time: string;
  };
  environment: {
    pc_online: boolean;
    pc_presence: 'AT_DESK' | 'AWAY' | string;
    pc_idle_seconds?: number | null;
    pc_active_window?: string | null;
    pc_media_playing?: boolean;
    phone_battery?: number | null;
    watch_battery?: number | null;
    headphones_connected?: boolean;
  };
}

export interface Device {
  id: string;
  name: string;
  kind: DeviceKind;
  online: boolean;
  last_seen: number;
  focus: boolean;
  stats?: DeviceStats;
}

export interface ScenarioCondition {
  type: 'phrase' | 'time' | 'device_connected' | 'device_disconnected' | 'app_started' | string;
  value: string;
}

export interface ScenarioAction {
  type: 'action' | 'pause' | 'telegram' | 'notify' | string;
  value: string;
}

export interface Scenario {
  id: string;
  name: string;
  enabled: boolean;
  builtin?: boolean;
  conditions: ScenarioCondition[];
  actions: ScenarioAction[];
}

export interface MemoryItem {
  id: string;
  category: 'preferences' | 'facts' | 'bookmarks' | string;
  text: string;
  ts: number;
}

export interface Profile {
  name: string;
  address_as: string;
  quiet_hours: string;
  voice: string;
  tone: string;
  notifications: {
    telegram?: boolean;
    sound?: boolean;
  };
}

export interface SakuraStatus {
  tone?: string;
  mode?: string;
  context?: string;
  quote?: string;
}

export interface SystemTelemetry {
  battery?: number | null;
  charging?: boolean | null;
  wifi?: string | null;
  os?: string;
  network_rx?: number | null;
  network_tx?: number | null;
}

export interface ScheduleLesson {
  date: string;
  start: string;
  end: string;
  subject: string;
  room?: string;
  teacher?: string;
  kind?: string;
}

export interface WidgetsData {
  schedule: {
    has_data: boolean;
    stale: boolean;
    today_label: string;
    tomorrow_label: string;
    today: ScheduleLesson[];
    tomorrow: ScheduleLesson[];
    current: ScheduleLesson | null;
    next: ScheduleLesson | null;
  };
  memory: {
    total: number;
    counts: Record<string, number>;
  };
  pc: Device | null;
  status: SakuraStatus;
}

export class SakuraApiError extends Error {
  code: string;
  requestId?: string;

  constructor(code: string, message: string, requestId?: string) {
    super(message);
    this.name = 'SakuraApiError';
    this.code = code;
    this.requestId = requestId;
  }
}
