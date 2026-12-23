(() => {
  'use strict';

  const KEYS = ['enabled', 'autoplay', 'showArrows', 'randomMove', 'thinkTime', 'elo', 'maxDepth', 'sideOverride'];
  const state = {
    enabled: true,
    autoplay: true,
    showArrows: true,
    randomMove: false,
    thinkTime: 0.9,
    elo: 4050,
    maxDepth: 31,
    sideOverride: 'auto',
  };

  const elEnabled = document.getElementById('opt-enabled');
  const elAuto = document.getElementById('btn-autoplay');
  const elArrows = document.getElementById('btn-arrows');
  const elRandom = document.getElementById('btn-random');
  const elSpeed = document.getElementById('opt-speed');
  const valSpeed = document.getElementById('val-speed');
  const elElo = document.getElementById('opt-elo');
  const valElo = document.getElementById('val-elo');
  const elDepth = document.getElementById('opt-depth');
  const valDepth = document.getElementById('val-depth');
  const sideBtns = Array.from(document.querySelectorAll('.side'));
  const elStatus = document.getElementById('engine-status');

  function formatElo(v) {
    const e = Math.round(Number(v) || 4050);
    if (e >= 4000) return `${e} [GOD]`;
    if (e >= 3500) return `${e} [MAX]`;
    if (e >= 2500) return `${e} [GM]`;
    if (e >= 2000) return `${e} [MASTER]`;
    if (e >= 1500) return `${e} [TACTICIAN]`;
    return `${e} [HUMAN]`;
  }

  function render() {
    elEnabled.checked = Boolean(state.enabled);
    elAuto.textContent = state.autoplay ? '⚡ AUTO: ON' : '⚡ AUTO: OFF';
    elAuto.className = `btn ${state.autoplay ? 'on' : 'off'}`;
    elArrows.textContent = state.showArrows ? '🏹 ARROW: ON' : '🏹 ARROW: OFF';
    elArrows.className = `btn ${state.showArrows ? 'on' : 'off'}`;
    elRandom.textContent = state.randomMove ? '🎲 RANDOM MOVE: ON (1–10s)' : '🎲 RANDOM MOVE: OFF';
    elRandom.className = `btn ${state.randomMove ? 'on' : 'off'}`;
    elSpeed.value = String(state.thinkTime);
    valSpeed.textContent = state.randomMove ? 'RANDOM (1–10s)' : `${Number(state.thinkTime).toFixed(2)}s`;
    elElo.value = String(state.elo);
    valElo.textContent = formatElo(state.elo);
    elDepth.value = String(state.maxDepth);
    valDepth.textContent = state.maxDepth >= 31 ? 'Max' : `D${state.maxDepth}`;
    sideBtns.forEach((b) => b.classList.toggle('active', b.dataset.side === state.sideOverride));
  }

  function update(patch) {
    Object.assign(state, patch);
    render();
    chrome.storage.local.set(patch).catch(() => {});
  }

  chrome.storage.local.get(KEYS, (res) => {
    if (res && typeof res === 'object') {
      for (const k of KEYS) {
        if (res[k] !== undefined) state[k] = res[k];
      }
    }
    render();
  });

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== 'local') return;
    let changed = false;
    for (const k of KEYS) {
      if (changes[k] && changes[k].newValue !== undefined) {
        state[k] = changes[k].newValue;
        changed = true;
      }
    }
    if (changed) render();
  });

  function setStatus(resp) {
    if (resp && resp.label) {
      elStatus.textContent = resp.label + (resp.mode ? ` (${resp.mode.toUpperCase()})` : '');
      elStatus.classList.toggle('ok', Boolean(resp.ready));
    }
  }

  chrome.runtime.sendMessage({ type: 'GET_STATUS' }).then(setStatus).catch(() => {});
  chrome.runtime.onMessage.addListener((msg) => {
    if (msg && msg.type === 'ENGINE_STATUS') setStatus(msg);
  });

  elEnabled.addEventListener('change', () => update({ enabled: elEnabled.checked }));
  elAuto.addEventListener('click', () => update({ autoplay: !state.autoplay }));
  elArrows.addEventListener('click', () => update({ showArrows: !state.showArrows }));
  elRandom.addEventListener('click', () => update({ randomMove: !state.randomMove }));
  elSpeed.addEventListener('input', () => update({ thinkTime: parseFloat(elSpeed.value) }));
  elElo.addEventListener('input', () => update({ elo: parseInt(elElo.value, 10) }));
  elDepth.addEventListener('input', () => update({ maxDepth: parseInt(elDepth.value, 10) }));
  sideBtns.forEach((b) => b.addEventListener('click', () => update({ sideOverride: b.dataset.side })));

  document.getElementById('open-lichess').addEventListener('click', () => {
    chrome.tabs.create({ url: 'https://lichess.org/' });
  });
  document.getElementById('open-analysis').addEventListener('click', () => {
    chrome.tabs.create({ url: 'https://lichess.org/analysis' });
  });
})();
