let activeWs = null;
let activeDecoder = null;
let activeDevice = null;
let activeToken = '';
let activeMode = 'mjpeg';
let activeOnComplete = null;
let activeOnClose = null;
let frameTimes = [];
let fpsTimer = null;
let lastWheelAt = 0;
let streamStatus = 'idle'; // 'idle' | 'connecting' | 'streaming' | 'error' | 'closed'
let lastErrorMsg = '';
let closingIntentionally = false;

const modalEl = () => document.getElementById('liveTouchModal');
const canvasEl = () => document.getElementById('liveTouchCanvas');
const statusPillEl = () => document.getElementById('liveTouchStatusPill');
const titleEl = () => document.getElementById('liveTouchTitle');
const textInputEl = () => document.getElementById('liveTouchTextInput');

function updateFpsBadge(codecLabel) {
  const pill = statusPillEl();
  if (!pill) return;
  pill.classList.toggle('is-error', streamStatus === 'error' || streamStatus === 'closed');
  if (streamStatus === 'error' || streamStatus === 'closed') {
    pill.textContent = lastErrorMsg || 'Stream disconnected';
    return;
  }
  const now = performance.now();
  frameTimes = frameTimes.filter((t) => now - t <= 1000);
  const fps = frameTimes.length;
  const modeLabel = activeMode === 'h264' ? 'WebCodecs H.264' : 'MJPEG WS';
  const suffix = codecLabel ? ` (${codecLabel})` : '';
  if (streamStatus === 'connecting' && fps === 0) {
    pill.textContent = `${modeLabel}${suffix} · connecting...`;
    return;
  }
  pill.textContent = `${modeLabel}${suffix} · ${fps} fps`;
}

async function postDeviceAction(serial, path, body) {
  const res = await fetch(`/api/devices/${encodeURIComponent(serial)}/${path}`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${activeToken}`,
    },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    throw new Error(err.detail || `${res.status}`);
  }
  if (typeof activeOnComplete === 'function') {
    activeOnComplete();
  }
  return res.json();
}

function drawBitmapToCanvas(bmp) {
  const canvas = canvasEl();
  if (!canvas) return;
  if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
    canvas.width = bmp.width;
    canvas.height = bmp.height;
  }
  const ctx = canvas.getContext('2d');
  ctx.drawImage(bmp, 0, 0, canvas.width, canvas.height);
}

function teardownStream() {
  closingIntentionally = true;
  if (fpsTimer !== null) {
    clearInterval(fpsTimer);
    fpsTimer = null;
  }
  if (activeWs) {
    try {
      activeWs.close();
    } catch {
      // ignore
    }
    activeWs = null;
  }
  if (activeDecoder) {
    try {
      if (activeDecoder.state !== 'closed') {
        activeDecoder.close();
      }
    } catch {
      // ignore
    }
    activeDecoder = null;
  }
  frameTimes = [];
}

async function paintInitialFrame(serial, initialPreviewUrl) {
  try {
    const src =
      initialPreviewUrl ||
      `/api/devices/${encodeURIComponent(serial)}/screenshot?max_edge=720&format=webp&t=${Date.now()}`;
    const res = await fetch(src);
    if (!res.ok) return;
    const blob = await res.blob();
    const bmp = await createImageBitmap(blob);
    drawBitmapToCanvas(bmp);
    bmp.close();
  } catch {
    // ignore initial preview paint error
  }
}

function parseAnnexBCodecProfile(nalBytes) {
  // Scan for SPS NAL unit (nal_type === 7) to extract profile_idc, compat, level_idc
  for (let i = 0; i + 5 < nalBytes.length; i += 1) {
    const isStart4 =
      nalBytes[i] === 0 &&
      nalBytes[i + 1] === 0 &&
      nalBytes[i + 2] === 0 &&
      nalBytes[i + 3] === 1;
    const isStart3 = nalBytes[i] === 0 && nalBytes[i + 1] === 0 && nalBytes[i + 2] === 1;
    const offset = isStart4 ? i + 4 : isStart3 ? i + 3 : -1;
    if (offset >= 0 && offset + 3 < nalBytes.length) {
      const nalType = nalBytes[offset] & 0x1f;
      if (nalType === 7) {
        const hex = (n) => n.toString(16).padStart(2, '0').toUpperCase();
        return `avc1.${hex(nalBytes[offset + 1])}${hex(nalBytes[offset + 2])}${hex(nalBytes[offset + 3])}`;
      }
    }
  }
  return 'avc1.42001E';
}

function connectStream(serial, preferredMode) {
  teardownStream();
  closingIntentionally = false;
  activeMode = preferredMode;
  streamStatus = 'connecting';
  lastErrorMsg = '';
  let codecMeta = '';
  let configSent = false;
  let pendingConfig = null;

  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const wsUrl = `${proto}//${location.host}/ws/stream/${encodeURIComponent(serial)}?mode=${encodeURIComponent(preferredMode)}&token=${encodeURIComponent(activeToken)}`;
  const ws = new WebSocket(wsUrl);
  ws.binaryType = 'arraybuffer';
  activeWs = ws;

  updateFpsBadge(codecMeta);
  fpsTimer = setInterval(() => updateFpsBadge(codecMeta), 400);

  const fallbackToMjpeg = (reason = '') => {
    if (activeMode !== 'mjpeg' && modalEl()?.open) {
      connectStream(serial, 'mjpeg');
      return true;
    }
    if (reason) {
      streamStatus = 'error';
      lastErrorMsg = reason;
      updateFpsBadge(codecMeta);
    }
    return false;
  };

  ws.addEventListener('message', async (evt) => {
    if (typeof evt.data === 'string') {
      try {
        const meta = JSON.parse(evt.data);
        if (meta.type === 'meta') {
          codecMeta = `${meta.width}x${meta.height}`;
          const canvas = canvasEl();
          if (canvas && meta.width && meta.height && canvas.width === 0) {
            canvas.width = meta.width;
            canvas.height = meta.height;
          }
          if (meta.codec === 'mock' && activeMode === 'h264') {
            fallbackToMjpeg();
            return;
          }
          updateFpsBadge(codecMeta);
        } else if (meta.type === 'error') {
          fallbackToMjpeg(`Stream error: ${meta.detail || 'unknown'}`);
        }
      } catch {
        // ignore malformed metadata
      }
      return;
    }

    const buf = evt.data;
    if (activeMode === 'mjpeg') {
      try {
        const blob = new Blob([buf], { type: 'image/jpeg' });
        const bmp = await createImageBitmap(blob);
        drawBitmapToCanvas(bmp);
        bmp.close();
        streamStatus = 'streaming';
        frameTimes.push(performance.now());
      } catch {
        // ignore dropped frame
      }
      return;
    }

    // WebCodecs H.264 mode
    if (typeof VideoDecoder === 'undefined') {
      fallbackToMjpeg('VideoDecoder unavailable');
      return;
    }
    try {
      const view = new DataView(buf);
      const flags = view.getUint8(0);
      const ptsUs = Number(view.getBigUint64(1));
      const nalBytes = new Uint8Array(buf, 9);
      const isConfig = (flags & 1) !== 0;
      const isKey = (flags & 2) !== 0;

      if (isConfig) {
        pendingConfig = nalBytes;
        const codec = parseAnnexBCodecProfile(nalBytes);
        if (!activeDecoder) {
          activeDecoder = new VideoDecoder({
            output: (frame) => {
              drawBitmapToCanvas(frame);
              frame.close();
              streamStatus = 'streaming';
              frameTimes.push(performance.now());
            },
            error: (err) => fallbackToMjpeg(`Decoder error: ${err?.message || 'H264'}`),
          });
        }
        const support = await VideoDecoder.isConfigSupported({
          codec,
          optimizeForLatency: true,
        });
        if (!support.supported) {
          fallbackToMjpeg(`Unsupported codec ${codec}`);
          return;
        }
        activeDecoder.configure({ codec, optimizeForLatency: true });
        configSent = true;
        return;
      }

      if (!activeDecoder || !configSent) return;
      let chunkBytes = nalBytes;
      if (isKey && pendingConfig) {
        const merged = new Uint8Array(pendingConfig.length + nalBytes.length);
        merged.set(pendingConfig, 0);
        merged.set(nalBytes, pendingConfig.length);
        chunkBytes = merged;
        pendingConfig = null;
      }
      activeDecoder.decode(
        new EncodedVideoChunk({
          type: isKey ? 'key' : 'delta',
          timestamp: ptsUs,
          data: chunkBytes,
        })
      );
    } catch (err) {
      fallbackToMjpeg(`Decode failed: ${err?.message || 'error'}`);
    }
  });

  ws.addEventListener('error', () => {
    fallbackToMjpeg('WebSocket connection error');
  });

  ws.addEventListener('close', (evt) => {
    if (closingIntentionally || activeWs !== ws) return;
    if (activeMode !== 'mjpeg' && modalEl()?.open) {
      connectStream(serial, 'mjpeg');
      return;
    }
    streamStatus = 'closed';
    const detail = evt.reason ? `: ${evt.reason}` : '';
    lastErrorMsg = `WS closed (${evt.code}${detail})`;
    updateFpsBadge(codecMeta);
  });
}

function toPercentCoords(canvas, clientX, clientY) {
  const r = canvas.getBoundingClientRect();
  const x = Math.max(0, Math.min(100, ((clientX - r.left) / r.width) * 100));
  const y = Math.max(0, Math.min(100, ((clientY - r.top) / r.height) * 100));
  return { xPct: Number(x.toFixed(1)), yPct: Number(y.toFixed(1)) };
}

function bindModalEvents() {
  const modal = modalEl();
  const canvas = canvasEl();
  if (!modal || !canvas || modal.dataset.bound === '1') return;
  modal.dataset.bound = '1';

  let dragStart = null;
  canvas.addEventListener('pointerdown', (e) => {
    dragStart = { clientX: e.clientX, clientY: e.clientY };
    canvas.setPointerCapture?.(e.pointerId);
  });

  canvas.addEventListener('pointerup', async (e) => {
    if (!dragStart || !activeDevice) return;
    const dx = e.clientX - dragStart.clientX;
    const dy = e.clientY - dragStart.clientY;
    const dist = Math.hypot(dx, dy);
    const start = toPercentCoords(canvas, dragStart.clientX, dragStart.clientY);
    const end = toPercentCoords(canvas, e.clientX, e.clientY);
    dragStart = null;

    if (dist < 12) {
      await postDeviceAction(activeDevice.serial, 'touch', {
        x_pct: end.xPct,
        y_pct: end.yPct,
      });
    } else {
      await postDeviceAction(activeDevice.serial, 'swipe', {
        x1_pct: start.xPct,
        y1_pct: start.yPct,
        x2_pct: end.xPct,
        y2_pct: end.yPct,
        duration_ms: 250,
      });
    }
  });

  canvas.addEventListener(
    'wheel',
    async (e) => {
      e.preventDefault();
      if (!activeDevice) return;
      const now = performance.now();
      if (now - lastWheelAt < 180) return;
      lastWheelAt = now;
      const scrollDown = e.deltaY > 0;
      await postDeviceAction(activeDevice.serial, 'swipe', {
        x1_pct: 50,
        y1_pct: scrollDown ? 70 : 30,
        x2_pct: 50,
        y2_pct: scrollDown ? 30 : 70,
        duration_ms: 220,
      });
    },
    { passive: false }
  );

  for (const btn of modal.querySelectorAll('[data-keycode]')) {
    btn.addEventListener('click', async () => {
      if (!activeDevice) return;
      const keycode = btn.getAttribute('data-keycode');
      await postDeviceAction(activeDevice.serial, 'keyevent', { keycode });
    });
  }

  const textInput = textInputEl();
  textInput?.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && (event.isComposing || event.keyCode === 229)) {
      event.preventDefault();
    }
  });

  document.getElementById('liveTouchTextForm')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!activeDevice || !textInput) return;
    const text = textInput.value;
    if (!text) return;
    await postDeviceAction(activeDevice.serial, 'input-text', { text, clear_first: false });
    textInput.value = '';
  });

  document.getElementById('btnCloseLiveTouch')?.addEventListener('click', () => {
    modal.close();
  });

  modal.addEventListener('close', () => {
    teardownStream();
    if (typeof activeOnClose === 'function') {
      activeOnClose();
    }
  });

  if (!('closedBy' in HTMLDialogElement.prototype)) {
    let pressedOutside = false;
    const outside = (e) => {
      const r = modal.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    modal.addEventListener('pointerdown', (e) => {
      pressedOutside = outside(e);
    });
    modal.addEventListener('pointerup', (e) => {
      if (pressedOutside && outside(e)) modal.close();
    });
  }
}

export function openLiveTouchModal(
  device,
  { apiToken, initialPreviewUrl = '', onActionComplete, onClose } = {}
) {
  bindModalEvents();
  activeDevice = device;
  activeToken = apiToken || '';
  activeOnComplete = onActionComplete || null;
  activeOnClose = onClose || null;

  const title = titleEl();
  if (title) {
    title.textContent = `${device.name} (${device.viewport}) — Live Touch`;
  }
  const modal = modalEl();
  if (modal && !modal.open) {
    modal.showModal();
  }
  paintInitialFrame(device.serial, initialPreviewUrl);
  const preferredMode = typeof VideoDecoder !== 'undefined' ? 'h264' : 'mjpeg';
  connectStream(device.serial, preferredMode);
}

export function closeLiveTouchModal() {
  teardownStream();
  const modal = modalEl();
  if (modal?.open) {
    modal.close();
  }
}
