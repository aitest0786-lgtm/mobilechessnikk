(() => {
  'use strict';

  const DEFAULT_SETTINGS = {
    enabled: true,
    autoplay: true,
    showArrows: true,
    randomMove: false,
    thinkTime: 0.9,
    elo: 4050,
    maxDepth: 31, // 31 == Max
    sideOverride: 'auto', // 'auto' | 'w' | 'b'
  };

  let engineStatus = {
    ready: false,
    mode: 'booting',
    label: 'Booting Stockfish WASM...',
  };

  const clientPorts = new Map(); // clientId -> { port, tabId, frameId }
  let offscreenPort = null;
  let offscreenCreating = null;

  const attachedDebuggerTabs = new Set();
  const attachingDebugger = new Map();

  async function ensureSettingsInitialized() {
    const cur = await chrome.storage.local.get(Object.keys(DEFAULT_SETTINGS));
    const updates = {};
    for (const [k, v] of Object.entries(DEFAULT_SETTINGS)) {
      if (cur[k] === undefined) updates[k] = v;
    }
    if (Object.keys(updates).length) {
      await chrome.storage.local.set(updates);
    }
  }

  async function ensureOffscreenDocument() {
    if (offscreenPort) return true;
    try {
      const contexts = await chrome.runtime.getContexts({
        contextTypes: ['OFFSCREEN_DOCUMENT'],
        documentUrls: [chrome.runtime.getURL('offscreen.html')],
      });
      if (contexts && contexts.length > 0) return true;
    } catch (_) {}

    if (offscreenCreating) {
      await offscreenCreating;
      return true;
    }

    offscreenCreating = chrome.offscreen.createDocument({
      url: 'offscreen.html',
      reasons: ['WORKERS'],
      justification: 'Run local Stockfish WebAssembly chess engine off-thread without page CSP restrictions.',
    });

    try {
      await offscreenCreating;
    } catch (_) {
      // Ignore if already created concurrently
    } finally {
      offscreenCreating = null;
    }
    return true;
  }

  async function sendToOffscreen(payload) {
    await ensureOffscreenDocument();
    if (offscreenPort) {
      try {
        offscreenPort.postMessage(payload);
        return;
      } catch (_) {
        offscreenPort = null;
      }
    }
    try {
      await chrome.runtime.sendMessage({ target: 'offscreen', ...payload });
    } catch (_) {}
  }

  function broadcastStatus() {
    for (const entry of clientPorts.values()) {
      try {
        entry.port.postMessage({ type: 'ENGINE_STATUS', ...engineStatus });
      } catch (_) {}
    }
    try {
      chrome.runtime.sendMessage({ type: 'ENGINE_STATUS', ...engineStatus }).catch(() => {});
    } catch (_) {}
  }

  function relayToTopFrame(tabId, msg) {
    const topKey = `${tabId}:0`;
    const entry = clientPorts.get(topKey);
    if (entry) {
      try {
        entry.port.postMessage(msg);
      } catch (_) {}
    }
  }

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  async function ensureDebuggerAttached(tabId) {
    if (!tabId || tabId < 0) return false;
    if (attachedDebuggerTabs.has(tabId)) return true;
    if (attachingDebugger.has(tabId)) return attachingDebugger.get(tabId);

    const p = (async () => {
      try {
        await chrome.debugger.attach({ tabId }, '1.3');
        attachedDebuggerTabs.add(tabId);
        return true;
      } catch (err) {
        const msg = String(err && err.message ? err.message : err);
        if (msg.toLowerCase().includes('another debugger is already attached')) {
          // Cannot attach alongside another debugger; fall back cleanly
          return false;
        }
        return false;
      } finally {
        attachingDebugger.delete(tabId);
      }
    })();
    attachingDebugger.set(tabId, p);
    return p;
  }

  async function detachDebugger(tabId) {
    if (!attachedDebuggerTabs.has(tabId)) return;
    attachedDebuggerTabs.delete(tabId);
    try {
      await chrome.debugger.detach({ tabId });
    } catch (_) {}
  }

  async function dispatchMouseEvent(tabId, params) {
    await chrome.debugger.sendCommand({ tabId }, 'Input.dispatchMouseEvent', params);
  }

  async function clickPoint(tabId, x, y) {
    const px = Math.round(x);
    const py = Math.round(y);
    await dispatchMouseEvent(tabId, { type: 'mouseMoved', x: px, y: py, button: 'none', buttons: 0 });
    await sleep(10);
    await dispatchMouseEvent(tabId, { type: 'mousePressed', x: px, y: py, button: 'left', buttons: 1, clickCount: 1 });
    await sleep(22);
    await dispatchMouseEvent(tabId, { type: 'mouseReleased', x: px, y: py, button: 'left', buttons: 0, clickCount: 1 });
  }

  async function dragPoints(tabId, x1, y1, x2, y2) {
    const sx = Math.round(x1);
    const sy = Math.round(y1);
    const ex = Math.round(x2);
    const ey = Math.round(y2);
    await dispatchMouseEvent(tabId, { type: 'mouseMoved', x: sx, y: sy, button: 'none', buttons: 0 });
    await sleep(12);
    await dispatchMouseEvent(tabId, { type: 'mousePressed', x: sx, y: sy, button: 'left', buttons: 1, clickCount: 1 });
    const steps = 8;
    for (let i = 1; i <= steps; i += 1) {
      const ix = Math.round(sx + ((ex - sx) * i) / steps);
      const iy = Math.round(sy + ((ey - sy) * i) / steps);
      await sleep(10);
      await dispatchMouseEvent(tabId, { type: 'mouseMoved', x: ix, y: iy, button: 'left', buttons: 1 });
    }
    await sleep(20);
    await dispatchMouseEvent(tabId, { type: 'mouseReleased', x: ex, y: ey, button: 'left', buttons: 0, clickCount: 1 });
  }

  async function executeTrustedMove(tabId, msg) {
    const ok = await ensureDebuggerAttached(tabId);
    if (!ok) return { ok: false, reason: 'debugger_unavailable' };

    try {
      const delayMs = Math.max(25, Math.min(180, Number(msg.preDelayMs) || 40));
      if (msg.mode === 'drag') {
        await dragPoints(tabId, msg.x1, msg.y1, msg.x2, msg.y2);
      } else {
        await clickPoint(tabId, msg.x1, msg.y1);
        await sleep(delayMs);
        await clickPoint(tabId, msg.x2, msg.y2);
      }
      if (msg.promoPt && Number.isFinite(msg.promoPt.x) && Number.isFinite(msg.promoPt.y)) {
        await sleep(90);
        await clickPoint(tabId, msg.promoPt.x, msg.promoPt.y);
      }
      return { ok: true, method: msg.mode || 'click' };
    } catch (err) {
      attachedDebuggerTabs.delete(tabId);
      return { ok: false, reason: String(err && err.message ? err.message : err) };
    }
  }

  chrome.debugger.onDetach.addListener((source) => {
    if (source && typeof source.tabId === 'number') {
      attachedDebuggerTabs.delete(source.tabId);
    }
  });

  chrome.tabs.onRemoved.addListener((tabId) => {
    attachedDebuggerTabs.delete(tabId);
    for (const [key, entry] of clientPorts.entries()) {
      if (entry.tabId === tabId) clientPorts.delete(key);
    }
  });

  chrome.runtime.onInstalled.addListener(() => {
    ensureSettingsInitialized();
    ensureOffscreenDocument();
  });

  chrome.runtime.onStartup.addListener(() => {
    ensureSettingsInitialized();
    ensureOffscreenDocument();
  });

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== 'local') return;
    if ((changes.autoplay && changes.autoplay.newValue === false) || (changes.enabled && changes.enabled.newValue === false)) {
      for (const tabId of Array.from(attachedDebuggerTabs)) {
        detachDebugger(tabId);
      }
    }
  });

  chrome.runtime.onConnect.addListener((port) => {
    if (port.name === 'nikk-offscreen-engine') {
      offscreenPort = port;
      port.onMessage.addListener((msg) => {
        if (!msg || typeof msg !== 'object') return;
        if (msg.type === 'ENGINE_STATUS') {
          engineStatus = { ready: !!msg.ready, mode: msg.mode || 'wasm', label: msg.label || 'Ready' };
          broadcastStatus();
          return;
        }
        if ((msg.type === 'ENGINE_INFO' || msg.type === 'ENGINE_BESTMOVE' || msg.type === 'ENGINE_CANCELLED') && msg.clientId) {
          const target = clientPorts.get(msg.clientId);
          if (target) {
            try { target.port.postMessage(msg); } catch (_) {}
          }
        }
      });
      port.onDisconnect.addListener(() => {
        if (offscreenPort === port) offscreenPort = null;
      });
      return;
    }

    if (port.name === 'nikk-client') {
      const tabId = port.sender && port.sender.tab ? port.sender.tab.id : -1;
      const frameId = port.sender && typeof port.sender.frameId === 'number' ? port.sender.frameId : 0;
      const clientId = `${tabId}:${frameId}`;
      clientPorts.set(clientId, { port, tabId, frameId });

      ensureOffscreenDocument().then(() => {
        sendToOffscreen({ type: 'STATUS_QUERY' });
      });

      try {
        port.postMessage({ type: 'ENGINE_STATUS', ...engineStatus });
      } catch (_) {}

      port.onMessage.addListener(async (msg) => {
        if (!msg || typeof msg !== 'object') return;
        if (msg.type === 'ANALYZE') {
          await sendToOffscreen({ ...msg, clientId });
        } else if (msg.type === 'CANCEL') {
          await sendToOffscreen({ type: 'CANCEL', clientId });
        } else if (msg.type === 'TELEMETRY_RELAY' && tabId >= 0) {
          relayToTopFrame(tabId, { ...msg, sourceFrameId: frameId });
        }
      });

      port.onDisconnect.addListener(() => {
        if (clientPorts.get(clientId)?.port === port) {
          clientPorts.delete(clientId);
        }
        sendToOffscreen({ type: 'CANCEL', clientId });
      });
    }
  });

  chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
    if (!msg || typeof msg !== 'object') return;

    if (msg.target === 'background') {
      if (msg.type === 'ENGINE_STATUS') {
        engineStatus = { ready: !!msg.ready, mode: msg.mode || 'wasm', label: msg.label || 'Ready' };
        broadcastStatus();
      } else if ((msg.type === 'ENGINE_INFO' || msg.type === 'ENGINE_BESTMOVE' || msg.type === 'ENGINE_CANCELLED') && msg.clientId) {
        const target = clientPorts.get(msg.clientId);
        if (target) {
          try { target.port.postMessage(msg); } catch (_) {}
        }
      }
      sendResponse({ ok: true });
      return;
    }

    if (msg.type === 'GET_STATUS') {
      ensureOffscreenDocument().then(() => {
        sendResponse({ ...engineStatus });
      });
      return true;
    }

    if (msg.type === 'EXECUTE_TRUSTED_MOVE') {
      const tabId = sender && sender.tab ? sender.tab.id : -1;
      const frameId = sender && typeof sender.frameId === 'number' ? sender.frameId : 0;
      (async () => {
        let payload = msg;
        if (frameId > 0 && msg.needsTopOffset && tabId >= 0) {
          try {
            const topOff = await chrome.tabs.sendMessage(tabId, { type: 'FIND_GAME_IFRAME_RECT' }, { frameId: 0 });
            if (topOff && Number.isFinite(topOff.x)) {
              payload = {
                ...msg,
                x1: msg.x1 + topOff.x,
                y1: msg.y1 + topOff.y,
                x2: msg.x2 + topOff.x,
                y2: msg.y2 + topOff.y,
                promoPt: msg.promoPt ? { x: msg.promoPt.x + topOff.x, y: msg.promoPt.y + topOff.y } : null,
              };
            }
          } catch (_) {}
        }
        return executeTrustedMove(tabId, payload);
      })().then(sendResponse);
      return true;
    }

    if (msg.type === 'CLICK_POINT') {
      const tabId = sender && sender.tab ? sender.tab.id : -1;
      const frameId = sender && typeof sender.frameId === 'number' ? sender.frameId : 0;
      ensureDebuggerAttached(tabId).then(async (ok) => {
        if (!ok) {
          sendResponse({ ok: false });
          return;
        }
        try {
          let px = msg.x;
          let py = msg.y;
          if (frameId > 0 && msg.needsTopOffset && tabId >= 0) {
            try {
              const topOff = await chrome.tabs.sendMessage(tabId, { type: 'FIND_GAME_IFRAME_RECT' }, { frameId: 0 });
              if (topOff && Number.isFinite(topOff.x)) {
                px += topOff.x;
                py += topOff.y;
              }
            } catch (_) {}
          }
          await clickPoint(tabId, px, py);
          sendResponse({ ok: true });
        } catch (err) {
          sendResponse({ ok: false, reason: String(err && err.message ? err.message : err) });
        }
      });
      return true;
    }
  });

  ensureSettingsInitialized();
})();
