// 3D Neural Swarm Орб Сакуры (1-в-1 математика design/sakura_orb_reference.html & Galaxy Watch 4 SakuraGlRenderer.kt):
// 160-узловая 3D Fibonacci нейросфера, 3D-синапсы с бегущими импульсами, мягкое HDR-ядро,
// 2 наклонных 3D-кольца, 14 3D-лепестков сакуры, прозрачный фон, devicePixelRatio, адаптивный FPS 30→60
// и spring-физика реакции на уровень голоса/микрофона.
import { useEffect, useLayoutEffect, useRef, useState } from "react";

import type { CoreVisualState, MergePreset, Mobility } from "./coreFrame";
import { MOBILITY } from "./coreFrame";

export interface SakuraNeuralOrbProps {
  state: CoreVisualState;
  /** Уровень звука / RMS 0..1; читается каждый кадр без перерисовки React. */
  level: () => number;
  preset?: MergePreset;
  mobility?: Mobility;
  /** Частота кадров; по умолчанию адаптивная: 30 в idle, 60 в активных, 12 в offline. */
  fps?: number;
  /** Логический размер холста (квадрат size×size px). */
  size?: number;
  /** Выключить 3D-лепестки (например, для компактного мини-ядра на сцене). */
  showPetals?: boolean;
  className?: string;
}

export const DEFAULT_ORB_FPS: Record<CoreVisualState, number> = {
  idle: 30,
  offline: 12,
  listening: 60,
  thinking: 60,
  speaking: 60,
};

interface StateConfig {
  rotSpeed: number;
  driftSpeed: number;
  pulseSpeed: number;
  synapseBoost: number;
  waveAmp: number;
  audioSim: number;
  petalSpeed: number;
  dim: number;
  bloom: number;
  // RGB палитра состояния (Liquid Obsidian & Neural Sakura tokens)
  coreInner: [number, number, number];
  coreMid: [number, number, number];
  coreOuter: [number, number, number];
  synapseMain: [number, number, number];
  synapseAlt: [number, number, number];
  nodeMain: [number, number, number];
  nodeAlt: [number, number, number];
  ringA: [number, number, number];
  ringB: [number, number, number];
}

const STATE_CONFIGS: Record<CoreVisualState, StateConfig> = {
  idle: {
    rotSpeed: 0.12,
    driftSpeed: 0.16,
    pulseSpeed: 1.2,
    synapseBoost: 0.44,
    waveAmp: 0.025,
    audioSim: 0.06,
    petalSpeed: 0.15,
    dim: 0.0,
    bloom: 0.48,
    coreInner: [255, 184, 224],
    coreMid: [255, 100, 164],
    coreOuter: [197, 132, 255],
    synapseMain: [255, 133, 184],
    synapseAlt: [114, 239, 255],
    nodeMain: [255, 206, 234],
    nodeAlt: [164, 245, 255],
    ringA: [255, 162, 214],
    ringB: [114, 239, 255],
  },
  listening: {
    rotSpeed: 0.16,
    driftSpeed: 0.22,
    pulseSpeed: 2.0,
    synapseBoost: 0.80,
    waveAmp: 0.052,
    audioSim: 0.46,
    petalSpeed: 0.19,
    dim: 0.0,
    bloom: 0.58,
    coreInner: [255, 170, 235],
    coreMid: [255, 76, 175],
    coreOuter: [114, 239, 255],
    synapseMain: [255, 110, 208],
    synapseAlt: [114, 239, 255],
    nodeMain: [255, 212, 244],
    nodeAlt: [152, 246, 255],
    ringA: [255, 120, 212],
    ringB: [114, 239, 255],
  },
  thinking: {
    rotSpeed: 0.18,
    driftSpeed: 0.26,
    pulseSpeed: 2.8,
    synapseBoost: 0.96,
    waveAmp: 0.048,
    audioSim: 0.18,
    petalSpeed: 0.21,
    dim: 0.0,
    bloom: 0.56,
    coreInner: [218, 242, 255],
    coreMid: [114, 239, 255],
    coreOuter: [197, 132, 255],
    synapseMain: [197, 132, 255],
    synapseAlt: [114, 239, 255],
    nodeMain: [215, 180, 255],
    nodeAlt: [172, 248, 255],
    ringA: [197, 132, 255],
    ringB: [114, 239, 255],
  },
  speaking: {
    rotSpeed: 0.17,
    driftSpeed: 0.24,
    pulseSpeed: 2.45,
    synapseBoost: 0.88,
    waveAmp: 0.072,
    audioSim: 0.62,
    petalSpeed: 0.21,
    dim: 0.0,
    bloom: 0.62,
    coreInner: [255, 244, 250],
    coreMid: [255, 118, 184],
    coreOuter: [197, 132, 255],
    synapseMain: [255, 148, 212],
    synapseAlt: [197, 145, 255],
    nodeMain: [255, 224, 242],
    nodeAlt: [224, 186, 255],
    ringA: [255, 182, 224],
    ringB: [197, 132, 255],
  },
  offline: {
    rotSpeed: 0.045,
    driftSpeed: 0.055,
    pulseSpeed: 0.55,
    synapseBoost: 0.16,
    waveAmp: 0.008,
    audioSim: 0.0,
    petalSpeed: 0.045,
    dim: 0.78,
    bloom: 0.14,
    coreInner: [152, 128, 160],
    coreMid: [108, 86, 122],
    coreOuter: [72, 62, 88],
    synapseMain: [135, 112, 148],
    synapseAlt: [110, 128, 145],
    nodeMain: [168, 152, 180],
    nodeAlt: [138, 154, 170],
    ringA: [136, 112, 146],
    ringB: [112, 122, 142],
  },
};

const SWARM_COUNT = 160;
const PETAL_COUNT = 14;
const REDUCED_MQ = "(prefers-reduced-motion: reduce)";

interface SwarmNode {
  phi: number;
  theta: number;
  shell: number;
  size: number;
  cyan: boolean;
  phase: number;
}

interface ProjectedNode {
  x: number;
  y: number;
  rx: number;
  ry: number;
  rz: number;
  s: number;
  cyan: boolean;
  size: number;
  phase: number;
}

interface Petal {
  nx: number;
  ny: number;
  x: number;
  y: number;
  size: number;
  alpha: number;
  rx: number;
  ry: number;
  rz: number;
  vrx: number;
  vry: number;
  vrz: number;
  vx: number;
  vy: number;
  phase: number;
}

function createSwarmNodes(): SwarmNode[] {
  const nodes: SwarmNode[] = [];
  const golden = Math.PI * (1 + Math.sqrt(5));
  for (let i = 0; i < SWARM_COUNT; i++) {
    const phi = Math.acos(1 - (2 * (i + 0.5)) / SWARM_COUNT);
    const theta = golden * i;
    const shell = i % 4 === 0 ? 0.66 : 0.90 + (i % 3) * 0.06;
    nodes.push({
      phi,
      theta,
      shell,
      size: 1.05 + (i % 4) * 0.36,
      cyan: i % 3 === 0,
      phase: (i * 0.73) % (Math.PI * 2),
    });
  }
  return nodes;
}

function createSeededRandom(seed = 2202) {
  let s = seed;
  return () => {
    s = (s * 48271) % 2147483647;
    return (s - 1) / 2147483646;
  };
}

function createPetals(rng: () => number): Petal[] {
  const out: Petal[] = [];
  for (let i = 0; i < PETAL_COUNT; i++) {
    out.push({
      nx: 0.12 + rng() * 0.76,
      ny: 0.10 + rng() * 0.80,
      x: 0,
      y: 0,
      size: 6.8 + rng() * 6.8,
      alpha: 0.52 + rng() * 0.28,
      rx: rng() * Math.PI * 2,
      ry: rng() * Math.PI * 2,
      rz: rng() * Math.PI * 2,
      vrx: (rng() - 0.5) * 0.016,
      vry: (rng() - 0.5) * 0.018,
      vrz: (rng() - 0.5) * 0.012,
      vx: (rng() - 0.35) * 0.0007,
      vy: 0.0007 + rng() * 0.001,
      phase: rng() * Math.PI * 2,
    });
  }
  return out;
}

const SWARM_NODES = createSwarmNodes();

function rot3D(x: number, y: number, z: number, rx: number, ry: number, rz: number) {
  const cz = Math.cos(rz), sz = Math.sin(rz);
  const x1 = x * cz - y * sz;
  const y1 = x * sz + y * cz;
  const z1 = z;

  const cx = Math.cos(rx), sx = Math.sin(rx);
  const y2 = y1 * cx - z1 * sx;
  const z2 = y1 * sx + z1 * cx;
  const x2 = x1;

  const cy = Math.cos(ry), sy = Math.sin(ry);
  const x3 = x2 * cy + z2 * sy;
  const z3 = -x2 * sy + z2 * cy;
  const y3 = y2;
  return { x: x3, y: y3, z: z3 };
}

const lerp = (a: number, b: number, k: number) => a + (b - a) * k;

function lerpRgb(
  cur: [number, number, number],
  tgt: [number, number, number],
  k: number,
) {
  cur[0] = lerp(cur[0], tgt[0], k);
  cur[1] = lerp(cur[1], tgt[1], k);
  cur[2] = lerp(cur[2], tgt[2], k);
}

function rgba(rgb: [number, number, number], a: number): string {
  return `rgba(${Math.round(rgb[0])}, ${Math.round(rgb[1])}, ${Math.round(rgb[2])}, ${Math.max(0, Math.min(1, a)).toFixed(3)})`;
}

class BloomPipeline {
  private b1: HTMLCanvasElement;
  private b2: HTMLCanvasElement;
  private c1: CanvasRenderingContext2D | null;
  private c2: CanvasRenderingContext2D | null;

  constructor() {
    this.b1 = document.createElement("canvas");
    this.b2 = document.createElement("canvas");
    this.c1 = this.b1.getContext("2d");
    this.c2 = this.b2.getContext("2d");
  }

  apply(mainCanvas: HTMLCanvasElement, mainCtx: CanvasRenderingContext2D, intensity: number) {
    if (!this.c1 || !this.c2 || intensity <= 0.01) return;
    const w = mainCanvas.width;
    const h = mainCanvas.height;
    if (w < 12 || h < 12) return;

    const w1 = Math.max(4, Math.floor(w / 4));
    const h1 = Math.max(4, Math.floor(h / 4));
    const w2 = Math.max(4, Math.floor(w / 10));
    const h2 = Math.max(4, Math.floor(h / 10));

    if (this.b1.width !== w1 || this.b1.height !== h1) {
      this.b1.width = w1;
      this.b1.height = h1;
    }
    if (this.b2.width !== w2 || this.b2.height !== h2) {
      this.b2.width = w2;
      this.b2.height = h2;
    }

    this.c1.imageSmoothingEnabled = true;
    this.c1.imageSmoothingQuality = "high";
    this.c1.clearRect(0, 0, w1, h1);
    this.c1.drawImage(mainCanvas, 0, 0, w1, h1);

    this.c2.imageSmoothingEnabled = true;
    this.c2.imageSmoothingQuality = "high";
    this.c2.clearRect(0, 0, w2, h2);
    this.c2.drawImage(this.b1, 0, 0, w2, h2);

    mainCtx.save();
    mainCtx.setTransform(1, 0, 0, 1, 0, 0);
    mainCtx.globalCompositeOperation = "lighter";
    mainCtx.imageSmoothingEnabled = true;
    mainCtx.imageSmoothingQuality = "high";

    mainCtx.globalAlpha = 0.28 * intensity;
    mainCtx.drawImage(this.b1, 0, 0, w, h);
    mainCtx.globalAlpha = 0.36 * intensity;
    mainCtx.drawImage(this.b2, 0, 0, w, h);
    mainCtx.restore();
  }
}

function drawSakuraPetal(
  ctx: CanvasRenderingContext2D,
  p: Petal,
  minDim: number,
  dim: number,
  state: CoreVisualState,
) {
  const L = p.size * (minDim / 340);
  const W = L * 0.8;

  const pt = (lx: number, ly: number) => {
    const r = rot3D(lx, ly, 0, p.rx, p.ry, p.rz);
    const s = 340 / (340 - r.z);
    return { x: p.x + r.x * s, y: p.y + r.y * s };
  };

  const base = pt(0, L * 0.54);
  const tipNotch = pt(0, -L * 0.32);
  const tipR = pt(W * 0.25, -L * 0.50);
  const tipL = pt(-W * 0.25, -L * 0.50);

  const c1R = pt(W * 0.58, L * 0.20), c2R = pt(W * 0.62, -L * 0.36);
  const cNR1 = pt(W * 0.11, -L * 0.50), cNR2 = pt(W * 0.04, -L * 0.40);
  const cNL1 = pt(-W * 0.04, -L * 0.40), cNL2 = pt(-W * 0.11, -L * 0.50);
  const c1L = pt(-W * 0.62, -L * 0.36), c2L = pt(-W * 0.58, L * 0.20);

  const nz = Math.cos(p.rx) * Math.cos(p.ry);
  const facing = Math.abs(nz);
  const alpha = p.alpha * (1 - dim * 0.85) * (0.65 + 0.35 * facing);
  if (alpha < 0.02) return;

  const grad = ctx.createLinearGradient(
    base.x,
    base.y,
    (tipL.x + tipR.x) * 0.5,
    (tipL.y + tipR.y) * 0.5,
  );
  if (state === "thinking") {
    grad.addColorStop(0.0, `rgba(197, 132, 255, ${alpha * 0.86})`);
    grad.addColorStop(0.55, `rgba(140, 225, 255, ${alpha * 0.90})`);
    grad.addColorStop(1.0, `rgba(240, 252, 255, ${alpha})`);
  } else if (state === "listening") {
    grad.addColorStop(0.0, `rgba(114, 239, 255, ${alpha * 0.86})`);
    grad.addColorStop(0.5, `rgba(255, 133, 210, ${alpha * 0.92})`);
    grad.addColorStop(1.0, `rgba(255, 244, 250, ${alpha})`);
  } else {
    grad.addColorStop(0.0, `rgba(255, 100, 164, ${alpha * 0.88})`);
    grad.addColorStop(0.5, `rgba(255, 180, 215, ${alpha * 0.92})`);
    grad.addColorStop(1.0, `rgba(255, 244, 250, ${alpha})`);
  }

  ctx.save();
  ctx.beginPath();
  ctx.moveTo(base.x, base.y);
  ctx.bezierCurveTo(c1R.x, c1R.y, c2R.x, c2R.y, tipR.x, tipR.y);
  ctx.bezierCurveTo(cNR1.x, cNR1.y, cNR2.x, cNR2.y, tipNotch.x, tipNotch.y);
  ctx.bezierCurveTo(cNL1.x, cNL1.y, cNL2.x, cNL2.y, tipL.x, tipL.y);
  ctx.bezierCurveTo(c1L.x, c1L.y, c2L.x, c2L.y, base.x, base.y);
  ctx.closePath();

  ctx.fillStyle = grad;
  ctx.fill();

  ctx.lineWidth = Math.max(0.55, L * 0.04);
  ctx.strokeStyle = `rgba(255, 240, 250, ${alpha * 0.55})`;
  ctx.stroke();
  ctx.restore();
}

function usePrefersReducedMotion(): boolean {
  const [reduced, setReduced] = useState(
    () => window.matchMedia?.(REDUCED_MQ).matches ?? false,
  );
  useEffect(() => {
    const mq = window.matchMedia?.(REDUCED_MQ);
    if (!mq) return;
    const on = () => setReduced(mq.matches);
    mq.addEventListener("change", on);
    return () => mq.removeEventListener("change", on);
  }, []);
  return reduced;
}

const PRESET_BLOOM_MULT: Record<MergePreset, number> = {
  soft: 1.0,
  tight: 0.78,
  liquid: 1.25,
};

export function SakuraNeuralOrb({
  state,
  level,
  preset = "soft",
  mobility = "normal",
  fps,
  size = 260,
  showPetals = true,
  className,
}: SakuraNeuralOrbProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const reduced = usePrefersReducedMotion();

  const stateRef = useRef<CoreVisualState>(state);
  const levelRef = useRef(level);
  const mobilityRef = useRef(mobility);
  const presetRef = useRef(preset);
  const showPetalsRef = useRef(showPetals);

  useLayoutEffect(() => {
    stateRef.current = state;
    levelRef.current = level;
    mobilityRef.current = mobility;
    presetRef.current = preset;
    showPetalsRef.current = showPetals;
  }, [state, level, mobility, preset, showPetals]);

  // Постоянное состояние симуляции: переживает смену state/fps без скачков вращения!
  const simRef = useRef<{
    init: boolean;
    live: {
      rotSpeed: number;
      driftSpeed: number;
      pulseSpeed: number;
      synapseBoost: number;
      waveAmp: number;
      petalSpeed: number;
      dim: number;
      bloom: number;
      audio: number;
      audioVel: number;
      coreInner: [number, number, number];
      coreMid: [number, number, number];
      coreOuter: [number, number, number];
      synapseMain: [number, number, number];
      synapseAlt: [number, number, number];
      nodeMain: [number, number, number];
      nodeAlt: [number, number, number];
      ringA: [number, number, number];
      ringB: [number, number, number];
    };
    orbRotY: number;
    orbRotX: number;
    driftPhase: number;
    pulsePhase: number;
    ringPhase: number;
    tiltPhase: number;
    nodePhase: number;
    audioPhaseA: number;
    audioPhaseB: number;
    audioPhaseC: number;
    rng: () => number;
    petals: Petal[];
    proj: ProjectedNode[];
    bloom: BloomPipeline | null;
  } | null>(null);

  const targetFps = fps ?? DEFAULT_ORB_FPS[state];

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!simRef.current) {
      const cfg = STATE_CONFIGS[stateRef.current];
      const rng = createSeededRandom(2202);
      simRef.current = {
        init: true,
        live: {
          rotSpeed: cfg.rotSpeed,
          driftSpeed: cfg.driftSpeed,
          pulseSpeed: cfg.pulseSpeed,
          synapseBoost: cfg.synapseBoost,
          waveAmp: cfg.waveAmp,
          petalSpeed: cfg.petalSpeed,
          dim: cfg.dim,
          bloom: cfg.bloom,
          audio: 0,
          audioVel: 0,
          coreInner: [...cfg.coreInner],
          coreMid: [...cfg.coreMid],
          coreOuter: [...cfg.coreOuter],
          synapseMain: [...cfg.synapseMain],
          synapseAlt: [...cfg.synapseAlt],
          nodeMain: [...cfg.nodeMain],
          nodeAlt: [...cfg.nodeAlt],
          ringA: [...cfg.ringA],
          ringB: [...cfg.ringB],
        },
        orbRotY: 0,
        orbRotX: 0,
        driftPhase: 0,
        pulsePhase: 0,
        ringPhase: 0,
        tiltPhase: 0,
        nodePhase: 0,
        audioPhaseA: 0,
        audioPhaseB: 0,
        audioPhaseC: 0,
        rng,
        petals: createPetals(rng),
        proj: Array.from({ length: SWARM_COUNT }, () => ({
          x: 0, y: 0, rx: 0, ry: 0, rz: 0, s: 1, cyan: false, size: 1, phase: 0,
        })),
        bloom: null,
      };
    }

    const sim = simRef.current;
    if (!sim.bloom && ctx) {
      sim.bloom = new BloomPipeline();
    }

    const syncSize = () => {
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const pw = Math.max(1, Math.round(size * dpr));
      const ph = Math.max(1, Math.round(size * dpr));
      if (canvas.width !== pw || canvas.height !== ph) {
        canvas.width = pw;
        canvas.height = ph;
      }
      return dpr;
    };

    const drawFrame = (dt: number) => {
      if (!ctx) return;
      const dpr = syncSize();
      const curState = stateRef.current;
      const cfg = STATE_CONFIGS[curState];
      const mob = MOBILITY[mobilityRef.current] ?? 1;
      const bloomMult = PRESET_BLOOM_MULT[presetRef.current] ?? 1;
      const live = sim.live;

      const k = dt > 0 ? 1 - Math.exp(-dt * 4.2) : 1;
      live.rotSpeed = lerp(live.rotSpeed, cfg.rotSpeed * (0.7 + 0.3 * mob), k);
      live.driftSpeed = lerp(live.driftSpeed, cfg.driftSpeed * (0.7 + 0.3 * mob), k);
      live.pulseSpeed = lerp(live.pulseSpeed, cfg.pulseSpeed, k);
      live.synapseBoost = lerp(live.synapseBoost, cfg.synapseBoost, k);
      live.waveAmp = lerp(live.waveAmp, cfg.waveAmp * mob, k);
      live.petalSpeed = lerp(live.petalSpeed, cfg.petalSpeed * (0.75 + 0.25 * mob), k);
      live.dim = lerp(live.dim, cfg.dim, k);
      live.bloom = lerp(live.bloom, cfg.bloom * bloomMult, k);

      lerpRgb(live.coreInner, cfg.coreInner, k);
      lerpRgb(live.coreMid, cfg.coreMid, k);
      lerpRgb(live.coreOuter, cfg.coreOuter, k);
      lerpRgb(live.synapseMain, cfg.synapseMain, k);
      lerpRgb(live.synapseAlt, cfg.synapseAlt, k);
      lerpRgb(live.nodeMain, cfg.nodeMain, k);
      lerpRgb(live.nodeAlt, cfg.nodeAlt, k);
      lerpRgb(live.ringA, cfg.ringA, k);
      lerpRgb(live.ringB, cfg.ringB, k);

      // Spring-физика для уровня голоса / микрофона (живой отклик без резких скачков).
      const extRaw = levelRef.current();
      const extLevel = Number.isFinite(extRaw) ? Math.max(0, Math.min(1, extRaw)) : 0;
      sim.audioPhaseA += dt * 7.1;
      sim.audioPhaseB += dt * 13.6;
      sim.audioPhaseC += dt * 3.2;
      const simWave =
        0.5 +
        0.5 *
          (Math.sin(sim.audioPhaseA) * 0.45 +
            Math.sin(sim.audioPhaseB) * 0.35 +
            Math.cos(sim.audioPhaseC) * 0.2);
      const targetAudio = extLevel > 0.01 ? extLevel : simWave * cfg.audioSim;
      if (dt > 0) {
        const stiffness = 140;
        const damping = 18;
        const accel = (targetAudio - live.audio) * stiffness - live.audioVel * damping;
        live.audioVel += accel * dt;
        live.audio = Math.max(0, Math.min(1.2, live.audio + live.audioVel * dt));
      } else {
        live.audio = targetAudio;
        live.audioVel = 0;
      }

      // Накопление фаз: гарантированно ноль скачков при смене состояний.
      sim.orbRotY += dt * live.rotSpeed;
      sim.tiltPhase += dt * 0.22;
      sim.orbRotX = Math.sin(sim.tiltPhase) * 0.24;
      sim.driftPhase += dt * live.driftSpeed;
      sim.pulsePhase += dt * live.pulseSpeed;
      sim.ringPhase += dt * 0.24;
      sim.nodePhase += dt * 0.55;

      // Прозрачный холст (работает и в карточке, и в плавающем окне ?view=orb, и на сцене).
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, canvas.width, canvas.height);

      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      const viewW = size;
      const viewH = size;
      const cx = viewW * 0.5;
      const cy = viewH * 0.5;
      const minDim = Math.min(viewW, viewH);
      const baseR = minDim * (0.24 + Math.sin(sim.pulsePhase) * 0.008 + live.audio * 0.032);
      const dimFade = 1 - live.dim * 0.72;
      const proj = sim.proj;

      ctx.save();
      ctx.globalCompositeOperation = "lighter";

      // 1. Мягкое HDR-ядро внутри сферы
      const coreG = ctx.createRadialGradient(cx, cy, 0, cx, cy, baseR * 1.18);
      coreG.addColorStop(0.0, rgba(live.coreInner, (0.26 + live.audio * 0.20) * dimFade));
      coreG.addColorStop(0.32, rgba(live.coreMid, (0.19 + live.audio * 0.16) * dimFade));
      coreG.addColorStop(0.70, rgba(live.coreOuter, 0.08 * dimFade));
      coreG.addColorStop(1.0, "rgba(0, 0, 0, 0)");
      ctx.fillStyle = coreG;
      ctx.beginPath();
      ctx.arc(cx, cy, baseR * 1.18, 0, Math.PI * 2);
      ctx.fill();

      // 2. Проекция всех 160 3D-узлов Fibonacci-сферы (внешняя + внутренняя оболочки)
      const fov = minDim * 1.12;
      for (let i = 0; i < SWARM_COUNT; i++) {
        const n = SWARM_NODES[i]!;
        const wave = Math.sin(n.phi * 4.0 - sim.pulsePhase + n.phase) * (live.waveAmp + live.audio * 0.11);
        const r = baseR * (n.shell + wave);
        const dir = n.shell > 0.85 ? 1 : -1;
        const th = n.theta + sim.driftPhase * dir * (n.shell > 0.85 ? 0.6 : 0.45);
        const ph = n.phi + Math.sin(sim.nodePhase + n.phase) * 0.05;

        const sinPh = Math.sin(ph);
        const x0 = r * sinPh * Math.cos(th);
        const y0 = r * Math.cos(ph);
        const z0 = r * sinPh * Math.sin(th);

        const p = rot3D(x0, y0, z0, sim.orbRotX, sim.orbRotY, 0);
        const s = fov / (fov - p.z);
        const dst = proj[i]!;
        dst.x = cx + p.x * s;
        dst.y = cy + p.y * s;
        dst.rx = p.x;
        dst.ry = p.y;
        dst.rz = p.z;
        dst.s = s;
        dst.cyan = n.cyan;
        dst.size = n.size;
        dst.phase = n.phase;
      }

      // 3. 3D-синапсы с бегущими импульсами по всей сфере
      const linkDist3D = baseR * 0.455;
      const linkDistSq = linkDist3D * linkDist3D;
      ctx.lineWidth = Math.max(0.65, minDim / 340);

      for (let i = 0; i < SWARM_COUNT; i++) {
        const a = proj[i]!;
        for (let j = i + 1; j < SWARM_COUNT; j++) {
          const b = proj[j]!;
          const dx = a.rx - b.rx;
          const dy = a.ry - b.ry;
          const dz = a.rz - b.rz;
          const d2 = dx * dx + dy * dy + dz * dz;
          if (d2 >= linkDistSq) continue;

          const strength = 1 - Math.sqrt(d2) / linkDist3D;
          const avgZ = (a.rz + b.rz) * 0.5;
          const depth = Math.max(0.18, (avgZ + baseR) / (2 * baseR));
          const neuralWave = 0.5 + 0.5 * Math.sin(((a.ry + b.ry) / baseR) * 3.2 - sim.pulsePhase * 2);
          const waveBoost = curState === "idle" ? 0.85 : 0.55 + neuralWave * 0.78;
          const alpha = strength * (0.20 + live.synapseBoost * 0.46) * depth * waveBoost * dimFade;
          if (alpha <= 0.025) continue;

          if (curState === "thinking" && neuralWave > 0.70) {
            ctx.strokeStyle = rgba(live.synapseAlt, alpha * 1.18);
          } else {
            const useAlt = (a.cyan && b.cyan) || (curState === "listening" && (a.cyan || b.cyan));
            ctx.strokeStyle = rgba(useAlt ? live.synapseAlt : live.synapseMain, alpha);
          }
          ctx.beginPath();
          ctx.moveTo(a.x, a.y);
          ctx.lineTo(b.x, b.y);
          ctx.stroke();
        }
      }

      // 4. Светящиеся узлы-частицы нейросферы
      const nodeScale = minDim / 320;
      for (let i = 0; i < SWARM_COUNT; i++) {
        const p = proj[i]!;
        const depth = Math.max(0.18, (p.rz + baseR * 1.1) / (2.2 * baseR));
        const twinkle = 0.72 + 0.28 * Math.sin(sim.pulsePhase * 2 + p.phase);
        const rad = Math.max(0.7, p.size * p.s * nodeScale * (0.82 + live.audio * 0.42));
        const alpha = depth * twinkle * (0.94 - live.dim * 0.56);
        const useAlt = p.cyan || (curState === "thinking" && twinkle > 0.88);
        ctx.fillStyle = rgba(useAlt ? live.nodeAlt : live.nodeMain, alpha);
        ctx.beginPath();
        ctx.arc(p.x, p.y, rad, 0, Math.PI * 2);
        ctx.fill();
      }

      // 5. Две наклонных 3D-орбиты вокруг сферы
      ctx.lineWidth = Math.max(0.75, minDim / 300);
      ctx.strokeStyle = rgba(live.ringA, 0.36 * (1 - live.dim * 0.45));
      ctx.beginPath();
      for (let i = 0; i <= 72; i++) {
        const ang = (i / 72) * Math.PI * 2;
        const rp = rot3D(
          Math.cos(ang) * baseR * 1.24,
          Math.sin(ang) * baseR * 1.24,
          0,
          1.05,
          sim.ringPhase,
          0.25,
        );
        const s = fov / (fov - rp.z);
        if (i === 0) ctx.moveTo(cx + rp.x * s, cy + rp.y * s);
        else ctx.lineTo(cx + rp.x * s, cy + rp.y * s);
      }
      ctx.stroke();

      ctx.strokeStyle = rgba(live.ringB, 0.28 * (1 - live.dim * 0.55));
      ctx.beginPath();
      for (let i = 0; i <= 72; i++) {
        const ang = (i / 72) * Math.PI * 2;
        const rp = rot3D(
          Math.cos(ang) * baseR * 1.33,
          Math.sin(ang) * baseR * 1.33,
          0,
          -0.88,
          -sim.ringPhase,
          -0.35,
        );
        const s = fov / (fov - rp.z);
        if (i === 0) ctx.moveTo(cx + rp.x * s, cy + rp.y * s);
        else ctx.lineTo(cx + rp.x * s, cy + rp.y * s);
      }
      ctx.stroke();
      ctx.restore();

      // 6. 14 3D-лепестков сакуры с плавным дрейфом
      if (showPetalsRef.current) {
        const spd = live.petalSpeed * dt * 60;
        for (const p of sim.petals) {
          if (dt > 0) {
            const px = p.nx * viewW;
            const py = p.ny * viewH;
            const dx = px - cx;
            const dy = py - cy;
            const dist = Math.hypot(dx, dy) + 1;
            const tx = -dy / dist;
            const ty = dx / dist;
            const gentleOrbit = 0.00045;

            p.nx += (p.vx + Math.sin(sim.driftPhase + p.phase) * 0.00045 + tx * gentleOrbit) * spd;
            p.ny += (p.vy + ty * gentleOrbit) * spd;
            p.rx += p.vrx * spd;
            p.ry += p.vry * spd;
            p.rz += p.vrz * spd;

            if (p.ny > 1.08 || p.nx < -0.08 || p.nx > 1.08) {
              p.nx = sim.rng();
              p.ny = -0.05;
            }
          }
          p.x = p.nx * viewW;
          p.y = p.ny * viewH;
          drawSakuraPetal(ctx, p, minDim, live.dim, curState);
        }
      }

      // 7. Деликатный HDR Bloom (работает и на прозрачном фоне!)
      sim.bloom?.apply(canvas, ctx, live.bloom);
    };

    // reducedMotion: один статичный кадр, цикл rAF не запускается.
    if (reduced) {
      drawFrame(0);
      return;
    }

    const interval = 1000 / Math.max(1, targetFps);
    let raf = 0;
    let lastDraw = -Infinity;
    let prevNow = performance.now();

    const tick = (now: number) => {
      raf = requestAnimationFrame(tick);
      if (now - lastDraw < interval - 2) return;
      const dt = Math.max(0, Math.min((now - prevNow) / 1000, 0.05));
      lastDraw = now;
      prevNow = now;
      drawFrame(dt);
    };

    const run = () => {
      if (!raf && !document.hidden) {
        prevNow = performance.now();
        raf = requestAnimationFrame(tick);
      }
    };
    const stop = () => {
      cancelAnimationFrame(raf);
      raf = 0;
    };
    const onVisibility = () => (document.hidden ? stop() : run());

    drawFrame(0);
    run();
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      stop();
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [size, targetFps, reduced]);

  return (
    <canvas
      ref={canvasRef}
      width={size}
      height={size}
      style={{ width: size, height: size }}
      className={className}
      role="img"
      aria-label={`Ядро: ${state}`}
      data-orb-state={state}
    />
  );
}
