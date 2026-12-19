import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '..', '..');
const refHtml = path.join(repoRoot, 'design', 'sakura_orb_reference.html');
const framesDir = path.join(__dirname, 'frames');
const userDataDir = path.join(__dirname, '.edge_profile');

fs.mkdirSync(framesDir, { recursive: true });
fs.mkdirSync(userDataDir, { recursive: true });

const edgeCandidates = [
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
];
const browserExe = edgeCandidates.find((p) => fs.existsSync(p));
if (!browserExe) {
  throw new Error('Edge/Chrome executable not found');
}

const TOTAL_FRAMES = 90;
const DT_SEC = 0.07; // ~70ms per frame -> ~6.3s smooth hypnotic loop
const PORT = 9229;

const targetUrl = `${pathToFileURL(refHtml).href}?embed=1&manual=1&state=idle`;
const proc = spawn(
  browserExe,
  [
    '--headless=new',
    '--disable-gpu',
    '--no-sandbox',
    `--remote-debugging-port=${PORT}`,
    `--user-data-dir=${userDataDir}`,
    '--window-size=450,450',
    '--force-device-scale-factor=1',
    targetUrl,
  ],
  { stdio: 'ignore' }
);

async function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

async function getWsUrl() {
  for (let i = 0; i < 40; i++) {
    try {
      const res = await fetch(`http://127.0.0.1:${PORT}/json/list`);
      const list = await res.json();
      const page = list.find((t) => t.type === 'page' && t.webSocketDebuggerUrl);
      if (page) return page.webSocketDebuggerUrl;
    } catch {}
    await sleep(200);
  }
  throw new Error('Timed out waiting for CDP WebSocket URL');
}

class CdpClient {
  constructor(wsUrl) {
    this.ws = new WebSocket(wsUrl);
    this.id = 0;
    this.pending = new Map();
    this.ready = new Promise((resolve, reject) => {
      this.ws.addEventListener('open', resolve);
      this.ws.addEventListener('error', reject);
    });
    this.ws.addEventListener('message', (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error(msg.error.message));
        else resolve(msg.result);
      }
    });
  }
  async send(method, params = {}) {
    await this.ready;
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  close() {
    this.ws.close();
  }
}

try {
  const wsUrl = await getWsUrl();
  const cdp = new CdpClient(wsUrl);
  await cdp.send('Page.enable');
  await cdp.send('Emulation.setDeviceMetricsOverride', {
    width: 450,
    height: 450,
    deviceScaleFactor: 1,
    mobile: false,
  });

  // Wait for initial canvas render
  for (let i = 0; i < 30; i++) {
    const check = await cdp.send('Runtime.evaluate', {
      expression: 'typeof window.__sakuraStep === "function"',
      returnByValue: true,
    });
    if (check?.result?.value === true) break;
    await sleep(150);
  }

  // Warm up 10 frames so lerp settles
  await cdp.send('Runtime.evaluate', {
    expression: 'for (let i = 0; i < 10; i++) window.__sakuraStep(0.07); true;',
    returnByValue: true,
  });

  for (let i = 0; i < TOTAL_FRAMES; i++) {
    await cdp.send('Runtime.evaluate', {
      expression: `window.__sakuraStep(${DT_SEC}); true;`,
      returnByValue: true,
    });
    const shot = await cdp.send('Page.captureScreenshot', {
      format: 'png',
      clip: { x: 0, y: 0, width: 450, height: 450, scale: 1 },
    });
    const outPath = path.join(framesDir, `frame_${String(i).padStart(3, '0')}.png`);
    fs.writeFileSync(outPath, Buffer.from(shot.data, 'base64'));
  }

  // Capture AoD frame
  await cdp.send('Runtime.evaluate', {
    expression: 'window.__sakuraSetState("aod"); for (let i = 0; i < 20; i++) window.__sakuraStep(0.07); true;',
    returnByValue: true,
  });
  const aodShot = await cdp.send('Page.captureScreenshot', {
    format: 'png',
    clip: { x: 0, y: 0, width: 450, height: 450, scale: 1 },
  });
  fs.writeFileSync(path.join(framesDir, 'aod.png'), Buffer.from(aodShot.data, 'base64'));

  console.log(`Captured ${TOTAL_FRAMES} frames + aod.png to ${framesDir}`);
  cdp.close();
} finally {
  proc.kill();
}
