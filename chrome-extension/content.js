(() => {
  'use strict';

  if (globalThis.__NIKK_EXT_LOADED__) return;
  globalThis.__NIKK_EXT_LOADED__ = true;

  const ChessCtor = globalThis.NikkChessLib && globalThis.NikkChessLib.Chess;
  const START_PLACEMENT = 'rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR';
  const START_FEN = `${START_PLACEMENT} w KQkq - 0 1`;
  const IS_TOP = window === window.top;
  const IS_TELEGRAM_TOP = IS_TOP && location.hostname.includes('telegram.org');
  const IS_LICHESS = location.hostname === 'lichess.org' || location.hostname.endsWith('.lichess.org');

  const OPENINGS_DB = {
    'e2e4 c7c5 g1f3 d7d6 d2d4 c5d4 f3d4 g8f6 b1c3 a7a6': 'Sicilian: Najdorf',
    'e2e4 c7c5 g1f3 d7d6': 'Sicilian (Open)',
    'e2e4 c7c5 g1f3 b8c6': 'Old Sicilian',
    'e2e4 c7c5': 'Sicilian Defense',
    'e2e4 e7e5 g1f3 b8c6 f1b5': 'Ruy Lopez',
    'e2e4 e7e5 g1f3 b8c6 f1c4': 'Italian Game',
    'd2d4 d7d5 c2c4': "Queen's Gambit",
    'd2d4 d7d5': "Queen's Pawn",
    'd2d4 g8f6': 'Indian Defense',
    'e2e4 e7e6': 'French Defense',
    'e2e4 c7c6': 'Caro-Kann Defense',
    'e2e4 d7d5': 'Scandinavian',
    'd2d4 g8f6 c2c4 e7e6 g1f3 d7d5': "Queen's Gambit Declined",
    'd2d4 g8f6 c2c4 g7g6': "King's Indian",
    'e2e4 e7e5 g1f3 g8f6': "Petrov's Defense",
    'e2e4 e7e5 g1f3 b8c6 d2d4': 'Scotch Game',
    'e2e4 e7e5 b1c3': 'Vienna Game',
    'e2e4 e7e5 f2f4': "King's Gambit",
    'e2e4 e7e5': "King's Pawn",
    'd2d4 f7f5': 'Dutch Defense',
    'c2c4': 'English Opening',
    'g1f3': 'Reti Opening',
    'f2f4': "Bird's Opening",
    'g2g3': 'Benko Opening',
    'b2b3': "Larsen's Opening",
  };

  const UNICODE_MAP = {
    '\u2654': 'K', '\u2655': 'Q', '\u2656': 'R', '\u2657': 'B', '\u2658': 'N', '\u2659': 'P',
    '\u265a': 'k', '\u265b': 'q', '\u265c': 'r', '\u265d': 'b', '\u265e': 'n', '\u265f': 'p',
  };

  const settings = {
    enabled: true,
    autoplay: true,
    showArrows: true,
    randomMove: false,
    randomMinMs: 1000,
    randomMaxMs: 10000,
    thinkTime: 0.9,
    elo: 4050,
    maxDepth: 31,
    sideOverride: 'auto', // 'auto' | 'w' | 'b'
  };

  class RandomMoveTiming {
    constructor({ isEnabled, minMs = 1000, maxMs = 10000 } = {}) {
      this._isEnabled = isEnabled;
      this.minMs = minMs;
      this.maxMs = maxMs;
      this._timer = null;
      this._deferred = null;
      this._gen = 0;
    }

    isActive() {
      return this._timer !== null;
    }

    sampleDelayMs(elapsedMs = 0) {
      if (!this._isEnabled()) return 0;
      const targetMs = this.minMs + Math.random() * (this.maxMs - this.minMs);
      return Math.max(50, Math.round(targetMs - Math.max(0, Number(elapsedMs) || 0)));
    }

    cancel({ runImmediateIfDeferred = false } = {}) {
      this._gen += 1;
      if (this._timer !== null) {
        clearTimeout(this._timer);
        this._timer = null;
      }
      const fn = this._deferred;
      this._deferred = null;
      if (runImmediateIfDeferred && typeof fn === 'function') {
        fn();
      }
    }

    schedule(callback, elapsedMs = 0) {
      this.cancel({ runImmediateIfDeferred: false });
      const delayMs = this.sampleDelayMs(elapsedMs);
      if (delayMs <= 0) {
        callback(0);
        return 0;
      }
      const token = this._gen;
      this._deferred = () => callback(0);
      this._timer = setTimeout(() => {
        this._timer = null;
        this._deferred = null;
        if (token !== this._gen) return;
        callback(delayMs);
      }, delayMs);
      return delayMs;
    }
  }

  const randomTiming = new RandomMoveTiming({
    isEnabled: () => Boolean(settings.randomMove),
    minMs: settings.randomMinMs,
    maxMs: settings.randomMaxMs,
  });

  let enginePort = null;
  let engineReadyState = { ready: false, mode: 'booting', label: 'Booting Stockfish...' };
  let requestSeq = 0;
  let activeSearch = null; // { requestId, fen, trackingFen, boardState }
  let pendingRetry = null;
  let lastAnalyzedFen = '';
  let lastEvalCp = null;
  let lastStablePlacement = null;
  let pendingTransitionPlacement = null;
  let pendingPlacement = null;
  let pendingPlacementCount = 0;
  let trackingChess = null;
  let trustedTurnHistory = false;
  let lastDrawnArrow = null;
  let animWaitCount = 0;
  let noDataCount = 0;
  let lastBoardUrl = '';
  let executionInFlight = false;
  let preferredMoveMethod = 'click';
  let lockedFlipped = undefined;
  let manualFlipped = undefined;

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function getEloBadge(eloVal) {
    const e = Math.round(Number(eloVal) || 4050);
    if (e >= 4000) return `${e} [GOD]`;
    if (e >= 3500) return `${e} [MAX]`;
    if (e >= 2500) return `${e} [GM]`;
    if (e >= 2000) return `${e} [MASTER]`;
    if (e >= 1500) return `${e} [TACTICIAN]`;
    return `${e} [HUMAN]`;
  }

  function isVisibleEl(el, minSize = 6) {
    if (!el || el.closest('#nikk-ui')) return false;
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    const op = parseFloat(st.opacity || '1');
    if (op < 0.25) return false;
    const r = el.getBoundingClientRect();
    return r.width > minSize && r.height > minSize;
  }

  function setActiveNikkBoard(el, boxArr) {
    try {
      document.querySelectorAll('[data-nikk-board="1"]').forEach((prev) => {
        if (prev !== el) {
          prev.removeAttribute('data-nikk-board');
          if (prev.dataset && prev.dataset.nikkBox) delete prev.dataset.nikkBox;
          if (prev.id === 'nikk-target-board') prev.removeAttribute('id');
        }
      });
    } catch (_) {}
    if (!el) return;
    el.setAttribute('data-nikk-board', '1');
    if (!el.id) el.id = 'nikk-target-board';
    if (boxArr) {
      el.dataset.nikkBox = boxArr.join(',');
    } else if (el.dataset && el.dataset.nikkBox) {
      delete el.dataset.nikkBox;
    }
  }

  function clearStaleBoardMarkers() {
    try {
      document.querySelectorAll('[data-nikk-board="1"]').forEach((el) => {
        el.removeAttribute('data-nikk-board');
        if (el.dataset && el.dataset.nikkBox) delete el.dataset.nikkBox;
        if (el.id === 'nikk-target-board') el.removeAttribute('id');
      });
    } catch (_) {}
    clearArrow();
  }

  function pickActiveBoardEl() {
    const list = Array.from(document.querySelectorAll('[data-nikk-board="1"]')).filter((el) => {
      const r = el.getBoundingClientRect();
      return r.width > 20 && r.height > 20;
    });
    if (list.length) return list[list.length - 1];
    const cg = document.querySelector('cg-board');
    if (cg) return cg.closest('.cg-wrap') || cg;
    const cell0 = document.querySelector('.boardCellWhite, .boardCellBlack');
    if (cell0 && cell0.closest('.boardField')) return cell0.closest('.boardField');
    return document.getElementById('nikk-target-board') || document.querySelector('.boardPiece')?.parentElement || null;
  }

  function getRectFromNikkBox(board) {
    if (!board) return null;
    const r = board.getBoundingClientRect();
    if (r.width <= 20 || r.height <= 20) return null;
    if (board.dataset && board.dataset.nikkBox) {
      const parts = board.dataset.nikkBox.split(',').map(Number);
      if (parts.length === 4 && parts.every(Number.isFinite) && parts[2] > 0.2 && parts[3] > 0.2) {
        return {
          left: r.left + parts[0] * r.width,
          top: r.top + parts[1] * r.height,
          width: parts[2] * r.width,
          height: parts[3] * r.height,
        };
      }
    }
    return { left: r.left, top: r.top, width: r.width, height: r.height };
  }

  function computeGridOrientation(grid) {
    let whiteYSum = 0;
    let whiteCount = 0;
    let blackYSum = 0;
    let blackCount = 0;
    for (let y = 0; y < 8; y += 1) {
      for (let x = 0; x < 8; x += 1) {
        const p = grid[y][x];
        if (!p) continue;
        if (p === p.toUpperCase()) { whiteYSum += y; whiteCount += 1; }
        else { blackYSum += y; blackCount += 1; }
      }
    }
    if (settings.sideOverride === 'w') {
      manualFlipped = false;
      lockedFlipped = false;
    } else if (settings.sideOverride === 'b') {
      manualFlipped = true;
      lockedFlipped = true;
    } else if (manualFlipped !== undefined) {
      lockedFlipped = manualFlipped;
    } else if (lockedFlipped !== undefined) {
      // keep locked orientation
    } else if (whiteCount > 0 && blackCount > 0) {
      const wAvg = whiteYSum / whiteCount;
      const bAvg = blackYSum / blackCount;
      const flipped = wAvg < bAvg;
      if (whiteCount + blackCount >= 12 || Math.abs(wAvg - bAvg) >= 1.5) {
        lockedFlipped = flipped;
      }
      return flipped;
    }
    return lockedFlipped || false;
  }

  function gridToPlacement(grid, isFlipped) {
    const rows = [];
    let whiteKing = false;
    let blackKing = false;
    for (let rank = 0; rank < 8; rank += 1) {
      let row = '';
      let empty = 0;
      for (let file = 0; file < 8; file += 1) {
        const y = isFlipped ? 7 - rank : rank;
        const x = isFlipped ? 7 - file : file;
        const p = grid[y][x];
        if (p) {
          if (empty) { row += empty; empty = 0; }
          row += p;
          if (p === 'K') whiteKing = true;
          if (p === 'k') blackKing = true;
        } else {
          empty += 1;
        }
      }
      if (empty) row += empty;
      rows.push(row);
    }
    return { fenPlacement: rows.join('/'), whiteKing, blackKing };
  }

  function parseLichessChessground() {
    if (!IS_LICHESS && !document.querySelector('cg-board')) return null;

    const cgBoards = Array.from(document.querySelectorAll('cg-board')).filter((b) => isVisibleEl(b, 80));
    if (!cgBoards.length) return null;

    // Choose largest visible cg-board (ignores mini boards in lobby/preview when main board exists)
    let cgBoard = cgBoards[0];
    let bestArea = 0;
    for (const cand of cgBoards) {
      const r = cand.getBoundingClientRect();
      const area = r.width * r.height;
      if (area > bestArea) {
        bestArea = area;
        cgBoard = cand;
      }
    }

    const rect = cgBoard.getBoundingClientRect();
    if (rect.width < 80 || rect.height < 80) return null;

    const wrap = cgBoard.closest('.cg-wrap') || cgBoard.parentElement || cgBoard;
    const pieces = Array.from(cgBoard.querySelectorAll('piece')).filter((el) => {
      if (el.classList.contains('ghost') || el.classList.contains('fading')) return false;
      if (el.closest('#promotion-choice, .promotion')) return false;
      return isVisibleEl(el, 6);
    });
    if (pieces.length < 2) return null;

    const grid = Array.from({ length: 8 }, () => Array(8).fill(null));
    const sqW = rect.width / 8;
    const sqH = rect.height / 8;
    let validPieces = 0;
    let isAnimating = false;
    let collisionDetected = false;

    const roleMap = { king: 'k', queen: 'q', rook: 'r', bishop: 'b', knight: 'n', pawn: 'p' };

    for (const p of pieces) {
      if (p.classList.contains('anim')) isAnimating = true;
      const pr = p.getBoundingClientRect();
      const pcx = pr.left + pr.width / 2;
      const pcy = pr.top + pr.height / 2;
      if (pcx < rect.left - 2 || pcx > rect.right + 2 || pcy < rect.top - 2 || pcy > rect.bottom + 2) continue;

      const fxRel = (pcx - rect.left) / sqW;
      const fyRel = (pcy - rect.top) / sqH;
      const x = Math.floor(fxRel);
      const y = Math.floor(fyRel);
      if (x < 0 || x >= 8 || y < 0 || y >= 8) continue;

      if (Math.abs((fxRel - x) - 0.5) > 0.42 || Math.abs((fyRel - y) - 0.5) > 0.42) {
        isAnimating = true;
      }

      const clsList = Array.from(p.classList);
      let isWhite = null;
      let roleChar = '';
      for (const c of clsList) {
        if (c === 'white') isWhite = true;
        else if (c === 'black') isWhite = false;
        else if (roleMap[c]) roleChar = roleMap[c];
      }
      if (!roleChar || isWhite === null) continue;
      const ch = isWhite ? roleChar.toUpperCase() : roleChar;
      if (grid[y][x] !== null) collisionDetected = true;
      grid[y][x] = ch;
      validPieces += 1;
    }

    if (validPieces < 2) return null;

    let explicitFlipped = null;
    if (wrap && wrap.classList) {
      if (wrap.classList.contains('orientation-black')) explicitFlipped = true;
      else if (wrap.classList.contains('orientation-white')) explicitFlipped = false;
    }

    let isFlipped;
    if (settings.sideOverride === 'w') isFlipped = false;
    else if (settings.sideOverride === 'b') isFlipped = true;
    else if (explicitFlipped !== null) isFlipped = explicitFlipped;
    else isFlipped = computeGridOrientation(grid);

    const { fenPlacement, whiteKing, blackKing } = gridToPlacement(grid, isFlipped);
    if (!whiteKing || !blackKing) {
      return { error: 'Missing Kings', piecesCount: validPieces, myColor: isFlipped ? 'b' : 'w', isAnimating };
    }

    const myColor = isFlipped ? 'b' : 'w';
    let isMyTurn = false;
    let turnDetected = false;
    let activeSideColor = null;

    // 1. Live Lichess running clocks
    const bottomClockRun = document.querySelector('.rclock-bottom.running');
    const topClockRun = document.querySelector('.rclock-top.running');
    if (bottomClockRun && !topClockRun) {
      isMyTurn = true;
      activeSideColor = myColor;
      turnDetected = true;
    } else if (topClockRun && !bottomClockRun) {
      isMyTurn = false;
      activeSideColor = myColor === 'w' ? 'b' : 'w';
      turnDetected = true;
    }

    // 2. Active .rclock-turn or highlighted last-move piece color (handles Move 1, puzzles, analysis, correspondence)
    if (!turnDetected) {
      const turnClock = document.querySelector('.rclock-turn');
      if (turnClock) {
        if (turnClock.classList.contains('rclock-bottom')) {
          isMyTurn = true;
          activeSideColor = myColor;
          turnDetected = true;
        } else if (turnClock.classList.contains('rclock-top')) {
          isMyTurn = false;
          activeSideColor = myColor === 'w' ? 'b' : 'w';
          turnDetected = true;
        }
      }
    }

    if (!turnDetected) {
      const lastMoveSquares = Array.from(cgBoard.querySelectorAll('square.last-move'));
      if (lastMoveSquares.length > 0) {
        for (const sqEl of lastMoveSquares) {
          const sr = sqEl.getBoundingClientRect();
          const sx = Math.floor(((sr.left + sr.width / 2) - rect.left) / sqW);
          const sy = Math.floor(((sr.top + sr.height / 2) - rect.top) / sqH);
          if (sx >= 0 && sx < 8 && sy >= 0 && sy < 8 && grid[sy][sx]) {
            const movedColor = grid[sy][sx] === grid[sy][sx].toUpperCase() ? 'w' : 'b';
            activeSideColor = movedColor === 'w' ? 'b' : 'w';
            isMyTurn = activeSideColor === myColor;
            turnDetected = true;
            break;
          }
        }
      } else if (fenPlacement === START_PLACEMENT) {
        activeSideColor = 'w';
        isMyTurn = myColor === 'w';
        turnDetected = true;
      }
    }

    // 3. Game over detection on Lichess
    let gameOver = false;
    const resultEl = document.querySelector('.result-wrap .result, .follow-up .rematch, a.rematch');
    const statusTextEl = document.querySelector('.game__meta .status, .result-wrap .status');
    const statusTxt = ((statusTextEl && statusTextEl.innerText) || (resultEl && resultEl.innerText) || '').trim().toLowerCase();
    if (
      statusTxt.includes('victorious') ||
      statusTxt.includes('checkmate') ||
      statusTxt.includes('resign') ||
      statusTxt.includes('time out') ||
      statusTxt.includes('stalemate') ||
      statusTxt.includes('draw') ||
      statusTxt.includes('aborted') ||
      document.querySelector('.follow-up .rematch')
    ) {
      gameOver = true;
      isMyTurn = false;
      turnDetected = true;
    }

    // 4. Sandbox / analysis / spectator pages show arrows & eval cleanly without clicking moves
    const path = location.pathname.toLowerCase();
    const isSandboxOrSpectate = IS_LICHESS && (
      path.startsWith('/analysis') ||
      path.startsWith('/editor') ||
      path.startsWith('/study') ||
      path.startsWith('/tv') ||
      Boolean(document.querySelector('main.analyse, div.analyse'))
    );

    const promoEl = document.querySelector('#promotion-choice, div.promotion');
    const hasPromoPopup = Boolean(promoEl && isVisibleEl(promoEl, 10));

    let boxArr = null;
    const wrapRect = wrap.getBoundingClientRect();
    if (
      wrap !== cgBoard &&
      wrapRect.width > 20 &&
      wrapRect.height > 20 &&
      (Math.abs(rect.left - wrapRect.left) > 1 ||
        Math.abs(rect.top - wrapRect.top) > 1 ||
        Math.abs(rect.width - wrapRect.width) > 1 ||
        Math.abs(rect.height - wrapRect.height) > 1)
    ) {
      boxArr = [
        ((rect.left - wrapRect.left) / wrapRect.width).toFixed(5),
        ((rect.top - wrapRect.top) / wrapRect.height).toFixed(5),
        (rect.width / wrapRect.width).toFixed(5),
        (rect.height / wrapRect.height).toFixed(5),
      ];
    }

    setActiveNikkBoard(wrap, boxArr);

    const turnChar = activeSideColor || (isMyTurn ? myColor : (myColor === 'w' ? 'b' : 'w'));
    return {
      fen: `${fenPlacement} ${turnChar} - - 0 1`,
      isFlipped,
      isMyTurn,
      turnDetected,
      myColor,
      piecesCount: validPieces,
      isAnimating: isAnimating || collisionDetected,
      hasPromoPopup,
      gameOver,
      isSandbox: isSandboxOrSpectate,
      boardType: 'lichess',
    };
  }

  function tryParseGameFactoryBoard() {
    const cachedGfPieces = Array.from(document.getElementsByClassName('boardPiece'));
    if (cachedGfPieces.length < 2) return null;

    const rawGf = cachedGfPieces.filter(
      (el) => isVisibleEl(el) && !el.closest('.boardPromotionPopupOverlay, .boardPromotionPopupPanel')
    );
    if (rawGf.length < 2) return null;

    const isValidGfBox = (el) => {
      if (!el || el === document.body || el === document.documentElement) return false;
      if (el.classList && (el.classList.contains('chess') || el.classList.contains('central-panel') || el.classList.contains('board-container'))) return false;
      const r = el.getBoundingClientRect();
      if (r.width >= window.innerWidth * 0.94 && r.height >= window.innerHeight * 0.92 && !(el.classList && (el.classList.contains('boardField') || el.classList.contains('board')))) return false;
      return r.width >= 80 && r.height >= 80 && Math.abs(r.width - r.height) <= r.width * 0.35;
    };

    const pickGfParent = (depthSteps) => {
      const counts = new Map();
      for (const p of rawGf) {
        let cur = p.parentElement;
        for (let step = 0; step < depthSteps && cur; step += 1) cur = cur.parentElement;
        if (isValidGfBox(cur)) counts.set(cur, (counts.get(cur) || 0) + 1);
      }
      let best = null;
      let bestCount = 1;
      let bestArea = Infinity;
      for (const [cand, cnt] of counts.entries()) {
        const r = cand.getBoundingClientRect();
        const area = r.width * r.height;
        if (cnt > bestCount || (cnt === bestCount && area < bestArea)) {
          bestCount = cnt;
          best = cand;
          bestArea = area;
        }
      }
      return best;
    };

    const allGfCells = Array.from(document.querySelectorAll('.boardCellWhite, .boardCellBlack')).filter((el) => isVisibleEl(el, 4));
    let board = null;
    if (allGfCells.length === 64) {
      const cf = allGfCells[0].closest('.boardField');
      if (cf && isValidGfBox(cf) && rawGf.some((p) => cf.contains(p))) board = cf;
    }
    if (!board) board = pickGfParent(0) || pickGfParent(1) || rawGf[0].parentElement;
    if (!board || !isValidGfBox(board)) return null;

    const outerRect = board.getBoundingClientRect();
    const pieces = rawGf.filter((p) => board.contains(p));
    if (pieces.length < 2) return null;

    let rect = { left: outerRect.left, top: outerRect.top, right: outerRect.right, bottom: outerRect.bottom, width: outerRect.width, height: outerRect.height };
    const searchRoot = board.closest('.boardField, .board') || board.parentElement || board;
    const cellEls = (allGfCells.length === 64 && searchRoot.contains(allGfCells[0]))
      ? allGfCells
      : Array.from(searchRoot.querySelectorAll('.boardCellWhite, .boardCellBlack')).filter((el) => isVisibleEl(el, 4));
    if (cellEls.length === 64) {
      let minL = Infinity;
      let minT = Infinity;
      let maxR = -Infinity;
      let maxB = -Infinity;
      for (const c of cellEls) {
        const cr = c.getBoundingClientRect();
        minL = Math.min(minL, cr.left); minT = Math.min(minT, cr.top);
        maxR = Math.max(maxR, cr.right); maxB = Math.max(maxB, cr.bottom);
      }
      const cw = maxR - minL;
      const ch = maxB - minT;
      if (cw >= 80 && ch >= 80 && Math.abs(cw - ch) <= cw * 0.25) {
        rect = { left: minL, top: minT, right: maxR, bottom: maxB, width: cw, height: ch };
      }
    }

    let gfBoxArr = null;
    if (Math.abs(rect.left - outerRect.left) > 1 || Math.abs(rect.top - outerRect.top) > 1 || Math.abs(rect.width - outerRect.width) > 1 || Math.abs(rect.height - outerRect.height) > 1) {
      gfBoxArr = [
        ((rect.left - outerRect.left) / outerRect.width).toFixed(5),
        ((rect.top - outerRect.top) / outerRect.height).toFixed(5),
        (rect.width / outerRect.width).toFixed(5),
        (rect.height / outerRect.height).toFixed(5),
      ];
    }

    const sqW = rect.width / 8;
    const sqH = rect.height / 8;
    const grid = Array.from({ length: 8 }, () => Array(8).fill(null));
    let validPieces = 0;
    let isAnimating = false;
    let collisionDetected = false;

    const bgPositions = new Set();
    let hasNonDefaultBgPos = false;
    for (const el of pieces) {
      const bp = (window.getComputedStyle(el).backgroundPosition || el.style.backgroundPosition || '').trim().toLowerCase();
      if (bp) bgPositions.add(bp);
      if (bp && bp !== '0% 0%' && bp !== '0px 0px' && bp !== '50% 50%' && bp !== 'center' && bp !== 'left top' && bp !== 'top left') {
        hasNonDefaultBgPos = true;
      }
    }
    const isSpriteSheet = hasNonDefaultBgPos && bgPositions.size >= 2;

    for (const p of pieces) {
      const st = window.getComputedStyle(p);
      if (st.zIndex === '99') continue;
      if (st.zIndex === '101') isAnimating = true;
      const bgPos = p.style.backgroundPosition || st.backgroundPosition || '';
      const className = typeof p.className === 'string' ? p.className : (p.getAttribute('class') || '');
      const pr = p.getBoundingClientRect();
      const pcx = pr.left + pr.width / 2;
      const pcy = pr.top + pr.height / 2;
      if (pcx < rect.left - 2 || pcx > rect.right + 2 || pcy < rect.top - 2 || pcy > rect.bottom + 2) continue;

      const fxRel = (pcx - rect.left) / sqW;
      const fyRel = (pcy - rect.top) / sqH;
      const x = Math.floor(fxRel);
      const y = Math.floor(fyRel);
      if (x < 0 || x >= 8 || y < 0 || y >= 8) continue;
      if (Math.abs((fxRel - x) - 0.5) > 0.44 || Math.abs((fyRel - y) - 0.5) > 0.44) isAnimating = true;

      let ch = '';
      let isWhite = false;
      const classMatch = className.match(/(?:^|[\s_-]|piece-)([wb])([kqrbnp])(?=$|[\s_-]|\d)/i);
      if (classMatch) {
        isWhite = classMatch[1].toLowerCase() === 'w';
        ch = classMatch[2].toLowerCase();
      } else {
        const parseBgPos = (posStr) => {
          const m = posStr.match(/(-?\d+(?:\.\d+)?)(?:%|px)?(?:\s+(-?\d+(?:\.\d+)?)(?:%|px)?)?/);
          if (!m) return false;
          const px = Math.abs(parseFloat(m[1]));
          const py = m[2] !== undefined ? Math.abs(parseFloat(m[2])) : 0;
          if (px < 10 || (px > 0 && px < 15)) ch = 'k';
          else if (px >= 15 && px < 30) ch = 'q';
          else if (px >= 30 && px < 50) ch = 'r';
          else if (px >= 50 && px < 70) ch = 'b';
          else if (px >= 70 && px < 88) ch = 'n';
          else ch = 'p';
          if (py < 20) isWhite = true;
          return true;
        };
        if (isSpriteSheet || (bgPos && bgPos !== '0% 0%' && bgPos !== '0px 0px' && bgPos !== '50% 50%')) {
          parseBgPos(bgPos);
        }
      }
      if (ch) {
        if (isWhite) ch = ch.toUpperCase();
        if (grid[y][x] !== null) collisionDetected = true;
        grid[y][x] = ch;
        validPieces += 1;
      }
    }

    if (validPieces < 2) return null;
    const isFlipped = computeGridOrientation(grid);
    const { fenPlacement, whiteKing, blackKing } = gridToPlacement(grid, isFlipped);
    if (!whiteKing || !blackKing) return { error: 'Missing Kings', piecesCount: validPieces, myColor: isFlipped ? 'b' : 'w', isAnimating };

    const myColor = isFlipped ? 'b' : 'w';
    const boardCenterY = rect.top + rect.height / 2;
    let isMyTurn = true;
    let turnDetected = false;
    let gfGameOver = false;

    const p0Active = document.querySelector('.player-info.player0.player-active');
    const p1Active = document.querySelector('.player-info.player1.player-active');
    if (p0Active && !p1Active && window.getComputedStyle(p0Active).display !== 'none') {
      isMyTurn = true;
      turnDetected = true;
    } else if (p1Active && !p0Active && window.getComputedStyle(p1Active).display !== 'none') {
      isMyTurn = false;
      turnDetected = true;
    } else {
      const anyActiveInfo = document.querySelector('.player-info.player-active');
      if (anyActiveInfo && window.getComputedStyle(anyActiveInfo).display !== 'none') {
        const pr = anyActiveInfo.getBoundingClientRect();
        isMyTurn = (pr.top + pr.height / 2) > boardCenterY;
        turnDetected = true;
      } else if (document.querySelectorAll('.player-info').length >= 2) {
        const hasRes = Array.from(document.querySelectorAll('.result-row, [class*="result"], button, [role="button"]')).some((el) => {
          if (!isVisibleEl(el, 6)) return false;
          const t = (el.innerText || el.textContent || '').trim().toLowerCase();
          return t.includes('no result') || t.includes('whites win') || t.includes('blacks win') || t.includes('canceled') || t === 'rematch' || (t === 'draw' && el.tagName !== 'BUTTON');
        });
        if (hasRes) {
          gfGameOver = true;
          isMyTurn = false;
          turnDetected = true;
        }
      }
    }

    const promoEl = document.querySelector('.boardPromotionPopupPanel');
    const hasPromoPopup = Boolean(promoEl && isVisibleEl(promoEl, 10));
    const turnChar = isMyTurn ? myColor : (myColor === 'w' ? 'b' : 'w');

    setActiveNikkBoard(board, gfBoxArr);
    return {
      fen: `${fenPlacement} ${turnChar} - - 0 1`,
      isFlipped,
      isMyTurn,
      turnDetected,
      myColor,
      piecesCount: validPieces,
      isAnimating: isAnimating || collisionDetected,
      hasPromoPopup,
      gameOver: gfGameOver,
      isSandbox: false,
      boardType: 'gamefactory',
    };
  }

  function parseInlineTelegramBoard() {
    const containers = Array.from(document.getElementsByClassName('reply-markup'))
      .concat(Array.from(document.getElementsByClassName('inline-buttons')))
      .reverse();
    for (const cont of containers) {
      if (!isVisibleEl(cont, 40)) continue;
      const rowCands = Array.from(cont.querySelectorAll('.reply-markup-row, .inline-buttons-row, [class*="row"]'));
      const rowSource = rowCands.length >= 8 ? rowCands : Array.from(cont.children);
      const rows = rowSource.filter((row) => {
        const btns = Array.from(row.querySelectorAll('button, a, [role="button"]')).filter((b) => isVisibleEl(b, 8));
        return btns.length === 8;
      });
      if (rows.length < 8) continue;

      for (let start = 0; start <= rows.length - 8; start += 1) {
        const slice = rows.slice(start, start + 8);
        const grid = Array.from({ length: 8 }, () => Array(8).fill(null));
        let count = 0;
        let minL = Infinity;
        let minT = Infinity;
        let maxR = -Infinity;
        let maxB = -Infinity;
        for (let y = 0; y < 8; y += 1) {
          const btns = Array.from(slice[y].querySelectorAll('button, a, [role="button"]')).filter((b) => isVisibleEl(b, 8));
          for (let x = 0; x < 8; x += 1) {
            const br = btns[x].getBoundingClientRect();
            minL = Math.min(minL, br.left); minT = Math.min(minT, br.top);
            maxR = Math.max(maxR, br.right); maxB = Math.max(maxB, br.bottom);
            const txt = (btns[x].innerText || btns[x].textContent || '').trim();
            for (const c of txt) {
              if (UNICODE_MAP[c]) {
                grid[y][x] = UNICODE_MAP[c];
                count += 1;
                break;
              }
            }
          }
        }
        if (count >= 4 && (maxR - minL) >= 80 && (maxB - minT) >= 80) {
          const cr = cont.getBoundingClientRect();
          const boxArr = cr.width > 0 && cr.height > 0 ? [
            ((minL - cr.left) / cr.width).toFixed(5),
            ((minT - cr.top) / cr.height).toFixed(5),
            ((maxR - minL) / cr.width).toFixed(5),
            ((maxB - minT) / cr.height).toFixed(5),
          ] : null;
          const isFlipped = computeGridOrientation(grid);
          const { fenPlacement, whiteKing, blackKing } = gridToPlacement(grid, isFlipped);
          if (!whiteKing || !blackKing) continue;
          const myColor = isFlipped ? 'b' : 'w';
          setActiveNikkBoard(cont, boxArr);
          return {
            fen: `${fenPlacement} ${myColor} - - 0 1`,
            isFlipped,
            isMyTurn: true,
            turnDetected: false,
            myColor,
            piecesCount: count,
            isAnimating: false,
            hasPromoPopup: false,
            gameOver: false,
            isSandbox: false,
            boardType: 'inline',
          };
        }
      }
    }
    return null;
  }

  function parseBoardState() {
    if (IS_TELEGRAM_TOP) {
      return parseInlineTelegramBoard();
    }

    const cg = parseLichessChessground();
    if (cg) return cg;

    const gf = tryParseGameFactoryBoard();
    if (gf) return gf;

    if (document.querySelector('.boardField') && document.querySelectorAll('.boardCellWhite, .boardCellBlack').length === 64) {
      return null;
    }

    return parseInlineTelegramBoard();
  }

  function drawArrow(x1, y1, x2, y2, color = 'rgba(0, 243, 255, 0.88)') {
    const board = pickActiveBoardEl();
    if (!board) return false;
    const cs = window.getComputedStyle(board);
    if (cs.position === 'static') board.style.position = 'relative';

    let boxLeft = '0';
    let boxTop = '0';
    let boxW = '100%';
    let boxH = '100%';
    const cells = document.querySelectorAll('.boardCellWhite, .boardCellBlack');
    if (cells.length === 64 && board.contains(cells[0])) {
      const br = board.getBoundingClientRect();
      let minL = Infinity;
      let minT = Infinity;
      let maxR = -Infinity;
      let maxB = -Infinity;
      for (const c of cells) {
        const cr = c.getBoundingClientRect();
        minL = Math.min(minL, cr.left); minT = Math.min(minT, cr.top);
        maxR = Math.max(maxR, cr.right); maxB = Math.max(maxB, cr.bottom);
      }
      if (br.width > 20 && br.height > 20 && (maxR - minL) > 20 && (maxB - minT) > 20) {
        boxLeft = (((minL - br.left) / br.width) * 100).toFixed(3) + '%';
        boxTop = (((minT - br.top) / br.height) * 100).toFixed(3) + '%';
        boxW = (((maxR - minL) / br.width) * 100).toFixed(3) + '%';
        boxH = (((maxB - minT) / br.height) * 100).toFixed(3) + '%';
      }
    } else if (board.dataset && board.dataset.nikkBox) {
      const parts = board.dataset.nikkBox.split(',').map(Number);
      if (parts.length === 4 && parts.every(Number.isFinite) && parts[2] > 0.2 && parts[3] > 0.2) {
        boxLeft = (parts[0] * 100).toFixed(3) + '%';
        boxTop = (parts[1] * 100).toFixed(3) + '%';
        boxW = (parts[2] * 100).toFixed(3) + '%';
        boxH = (parts[3] * 100).toFixed(3) + '%';
      }
    }

    let arrow = document.getElementById('nikk-arrow');
    if (!arrow) {
      arrow = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      arrow.id = 'nikk-arrow';
      arrow.setAttribute('viewBox', '0 0 800 800');
      arrow.setAttribute('preserveAspectRatio', 'none');
      board.appendChild(arrow);
    } else if (arrow.parentElement !== board) {
      board.appendChild(arrow);
    }

    arrow.style.cssText = `position:absolute; top:${boxTop}; left:${boxLeft}; width:${boxW}; height:${boxH}; pointer-events:none; z-index:9999; overflow:visible;`;
    arrow.innerHTML = '';

    const cx1 = (x1 + 0.5) * 100;
    const cy1 = (y1 + 0.5) * 100;
    const cx2 = (x2 + 0.5) * 100;
    const cy2 = (y2 + 0.5) * 100;
    const dx = cx2 - cx1;
    const dy = cy2 - cy1;
    const len = Math.hypot(dx, dy);
    if (len < 1) return false;

    const ux = dx / len;
    const uy = dy / len;
    const px = -uy;
    const py = ux;
    const bx = cx1 + ux * 14;
    const by = cy1 + uy * 14;
    const tx = cx2 - ux * 10;
    const ty = cy2 - uy * 10;
    const headLen = Math.min(36, len * 0.42);
    const nx = tx - ux * headLen;
    const ny = ty - uy * headLen;
    const sw = 9;
    const hw = 23;

    const pts = [
      [bx + px * sw, by + py * sw],
      [nx + px * sw, ny + py * sw],
      [nx + px * hw, ny + py * hw],
      [tx, ty],
      [nx - px * hw, ny - py * hw],
      [nx - px * sw, ny - py * sw],
      [bx - px * sw, by - py * sw],
    ].map(([vx, vy]) => `${vx.toFixed(1)},${vy.toFixed(1)}`).join(' ');

    const poly = document.createElementNS('http://www.w3.org/2000/svg', 'polygon');
    poly.setAttribute('points', pts);
    poly.setAttribute('fill', color);
    poly.setAttribute('stroke', 'rgba(8, 12, 24, 0.85)');
    poly.setAttribute('stroke-width', '3');
    poly.setAttribute('stroke-linejoin', 'round');
    poly.style.filter = 'drop-shadow(0 0 8px rgba(0, 243, 255, 0.65))';
    arrow.appendChild(poly);
    return true;
  }

  function clearArrow() {
    const arrow = document.getElementById('nikk-arrow');
    if (arrow) arrow.remove();
  }

  function sqToCoords(sqName, isFlipped) {
    const f = 'abcdefgh'.indexOf(sqName[0]);
    const r = parseInt(sqName[1], 10) - 1;
    if (isFlipped) return [7 - f, r];
    return [f, 7 - r];
  }

  function findPromoButtonPoint(promoChar, boardType) {
    const roleMap = { q: 'queen', r: 'rook', b: 'bishop', n: 'knight' };
    const fullName = roleMap[promoChar] || 'queen';
    if (boardType === 'lichess') {
      const box = document.querySelector('#promotion-choice, div.promotion');
      if (!box || !isVisibleEl(box, 10)) return null;
      const opt = Array.from(box.querySelectorAll('square, piece')).find((el) => {
        if (el.tagName === 'SQUARE') {
          return Boolean(el.querySelector(`piece.${fullName}`));
        }
        return el.classList.contains(fullName);
      });
      if (!opt) return null;
      const r = opt.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2, el: opt };
    }
    const gfPanel = document.querySelector('.boardPromotionPopupPanel');
    if (gfPanel && isVisibleEl(gfPanel, 10)) {
      const order = ['q', 'r', 'b', 'n'];
      const idx = Math.max(0, order.indexOf(promoChar || 'q'));
      const pieces = gfPanel.querySelectorAll('.boardPiece');
      const opt = pieces[idx] || pieces[0];
      if (opt) {
        const r = opt.getBoundingClientRect();
        return { x: r.left + r.width / 2, y: r.top + r.height / 2, el: opt };
      }
    }
    return null;
  }

  function dispatchSyntheticMove(x1, y1, x2, y2, mode) {
    const fire = (type, x, y, btns = 1) => {
      const el = document.elementFromPoint(x, y) || document.body;
      const opts = { bubbles: true, cancelable: true, clientX: x, clientY: y, view: window, button: 0, buttons: type === 'pointerup' || type === 'mouseup' ? 0 : btns };
      try { el.dispatchEvent(new PointerEvent(type, { ...opts, pointerId: 1 })); } catch (_) {}
      try { el.dispatchEvent(new MouseEvent(type.replace('pointer', 'mouse'), opts)); } catch (_) {}
      if (type === 'pointerup') {
        try { el.dispatchEvent(new MouseEvent('click', opts)); } catch (_) {}
      }
    };
    if (mode === 'drag') {
      fire('pointerdown', x1, y1, 1);
      for (let i = 1; i <= 5; i += 1) {
        fire('pointermove', x1 + ((x2 - x1) * i) / 5, y1 + ((y2 - y1) * i) / 5, 1);
      }
      fire('pointerup', x2, y2, 0);
    } else {
      fire('pointerdown', x1, y1, 1);
      fire('pointerup', x1, y1, 0);
      setTimeout(() => {
        fire('pointerdown', x2, y2, 1);
        fire('pointerup', x2, y2, 0);
      }, 35);
    }
  }

  async function resolveFrameOffset() {
    if (IS_TOP) return { x: 0, y: 0, crossOrigin: false };
    try {
      let curWin = window;
      let ox = 0;
      let oy = 0;
      while (curWin && curWin !== curWin.parent) {
        const fe = curWin.frameElement;
        if (!fe) return { x: 0, y: 0, crossOrigin: true };
        const r = fe.getBoundingClientRect();
        ox += r.left;
        oy += r.top;
        curWin = curWin.parent;
      }
      return { x: ox, y: oy, crossOrigin: false };
    } catch (_) {
      return { x: 0, y: 0, crossOrigin: true };
    }
  }

  function expandFenRow(row) {
    let out = '';
    for (const ch of row) {
      if (ch >= '1' && ch <= '8') out += '.'.repeat(parseInt(ch, 10));
      else out += ch;
    }
    return out.padEnd(8, '.');
  }

  function getCastlingFromPlacement(placement) {
    const rows = (placement || '').split('/');
    if (rows.length !== 8) return '-';
    const r8 = expandFenRow(rows[0]);
    const r1 = expandFenRow(rows[7]);
    let rights = '';
    if (r1[4] === 'K') {
      if (r1[7] === 'R') rights += 'K';
      if (r1[0] === 'R') rights += 'Q';
    }
    if (r8[4] === 'k') {
      if (r8[7] === 'r') rights += 'k';
      if (r8[0] === 'r') rights += 'q';
    }
    return rights || '-';
  }

  async function executeMove(fx, fy, tx, ty, prevPlacement, promoChar, boardType) {
    if (executionInFlight) return { ok: false, method: null };
    executionInFlight = true;
    try {
      const board = pickActiveBoardEl();
      const rect = getRectFromNikkBox(board);
      if (!rect) return { ok: false, method: null };

      const sqW = rect.width / 8;
      const sqH = rect.height / 8;
      const lx1 = rect.left + (fx + 0.5) * sqW;
      const ly1 = rect.top + (fy + 0.5) * sqH;
      const lx2 = rect.left + (tx + 0.5) * sqW;
      const ly2 = rect.top + (ty + 0.5) * sqH;

      const off = await resolveFrameOffset();
      const vx1 = off.x + lx1;
      const vy1 = off.y + ly1;
      const vx2 = off.x + lx2;
      const vy2 = off.y + ly2;

      const order = IS_LICHESS
        ? [preferredMoveMethod === 'drag' ? 'drag' : 'click', preferredMoveMethod === 'drag' ? 'click' : 'drag']
        : ['click', 'drag', 'synthetic'];

      for (const method of order) {
        if (method === 'synthetic') {
          dispatchSyntheticMove(lx1, ly1, lx2, ly2, 'click');
        } else {
          const resp = await chrome.runtime.sendMessage({
            type: 'EXECUTE_TRUSTED_MOVE',
            x1: vx1,
            y1: vy1,
            x2: vx2,
            y2: vy2,
            needsTopOffset: Boolean(off.crossOrigin),
            mode: method,
            preDelayMs: boardType === 'gamefactory' ? 60 : 40,
          }).catch(() => ({ ok: false }));

          if (!resp || !resp.ok) {
            if (!IS_LICHESS) dispatchSyntheticMove(lx1, ly1, lx2, ly2, method);
          }
        }

        // Wait up to 650ms for board transition and auto-resolve promotion popup if opened
        const deadline = performance.now() + (boardType === 'gamefactory' ? 700 : 520);
        while (performance.now() < deadline) {
          const promoPt = findPromoButtonPoint(promoChar || 'q', boardType);
          if (promoPt) {
            const pResp = await chrome.runtime.sendMessage({
              type: 'CLICK_POINT',
              x: off.x + promoPt.x,
              y: off.y + promoPt.y,
              needsTopOffset: Boolean(off.crossOrigin),
            }).catch(() => ({ ok: false }));
            if (!pResp || !pResp.ok) {
              dispatchSyntheticMove(promoPt.x, promoPt.y, promoPt.x, promoPt.y, 'click');
            }
          }
          const st = parseBoardState();
          if (st && st.fen) {
            const curP = st.fen.split(' ')[0];
            if (curP !== prevPlacement && !st.isAnimating) {
              return { ok: true, method };
            }
          }
          await sleep(45);
        }
      }
      return { ok: false, method: null };
    } finally {
      executionInFlight = false;
    }
  }

  function matchLegalTransition(chess, screenPlacement) {
    const moves1 = chess.moves({ verbose: true });
    for (const m1 of moves1) {
      chess.move(m1);
      if (chess.fen().split(' ')[0] === screenPlacement) return 1;
      chess.undo();
    }
    for (const m1 of moves1) {
      chess.move(m1);
      const moves2 = chess.moves({ verbose: true });
      for (const m2 of moves2) {
        chess.move(m2);
        if (chess.fen().split(' ')[0] === screenPlacement) return 2;
        chess.undo();
      }
      chess.undo();
    }
    return 0;
  }

  function inferTurnFromDiff(prevPlacement, currPlacement) {
    if (!ChessCtor || !prevPlacement || !currPlacement || prevPlacement === currPlacement) return null;
    for (const c of ['w', 'b']) {
      try {
        const b = new ChessCtor(`${prevPlacement} ${c} - - 0 1`);
        for (const mv of b.moves({ verbose: true })) {
          b.move(mv);
          if (b.fen().split(' ')[0] === currPlacement) return c === 'w' ? 'b' : 'w';
          b.undo();
        }
      } catch (_) {}
    }
    return null;
  }

  function getOpeningName(chess) {
    if (!chess) return 'STANDARD';
    const hist = chess.history({ verbose: true });
    const uciLine = hist.map((m) => m.from + m.to + (m.promotion || '')).join(' ');
    for (const [prefix, name] of Object.entries(OPENINGS_DB)) {
      if (uciLine.startsWith(prefix)) return name;
    }
    return 'STANDARD';
  }

  function normalizeWhiteScore(score, sideToMove) {
    if (!score) return { evalText: '0.00', barPct: 50, mateText: 'NONE', cpWhite: 0 };
    const mult = sideToMove === 'w' ? 1 : -1;
    if (score.type === 'mate') {
      const m = score.value * mult;
      const pct = m > 0 ? 96 : 4;
      const txt = m > 0 ? `+M${m}` : `-M${Math.abs(m)}`;
      return { evalText: txt, barPct: pct, mateText: `M${Math.abs(m)}`, cpWhite: m > 0 ? 10000 : -10000 };
    }
    const cpWhite = score.value * mult;
    const clamped = Math.max(-1000, Math.min(1000, cpWhite));
    const pct = 50 + (clamped / 1000) * 50;
    return {
      evalText: (cpWhite / 100 >= 0 ? '+' : '') + (cpWhite / 100).toFixed(2),
      barPct: Math.max(4, Math.min(96, pct)),
      mateText: 'NONE',
      cpWhite,
    };
  }

  // =========================================================================
  // FLOATING GLASSMORPHISM HUD (Mounted cleanly on window.top)
  // =========================================================================
  const hudRefs = {};

  function mountHud() {
    if (!IS_TOP || !settings.enabled || document.getElementById('nikk-ui')) return;

    const styleEl = document.createElement('style');
    styleEl.id = 'nikk-ui-style';
    styleEl.textContent = `
      #nikk-ui {
        font-family: 'Inter', 'Segoe UI', Roboto, sans-serif;
        position: fixed;
        top: 18px;
        right: 18px;
        z-index: 2147483647;
        user-select: none;
        display: flex;
        align-items: flex-start;
        justify-content: flex-start;
        pointer-events: none;
      }
      #nikk-panel-expanded {
        pointer-events: auto;
        background: linear-gradient(160deg, rgba(13, 18, 34, 0.94) 0%, rgba(8, 11, 22, 0.98) 100%);
        backdrop-filter: blur(22px);
        -webkit-backdrop-filter: blur(22px);
        border: 1px solid rgba(0, 243, 255, 0.28);
        border-top: 2px solid #00f3ff;
        border-radius: 18px;
        width: 274px;
        padding: 14px;
        box-shadow: 0 20px 50px rgba(0, 0, 0, 0.72), 0 0 28px rgba(0, 243, 255, 0.14), inset 0 1px 0 rgba(255, 255, 255, 0.08);
        display: flex;
        flex-direction: column;
        gap: 10px;
        color: #f8fafc;
        box-sizing: border-box;
      }
      #nikk-panel-expanded * { box-sizing: border-box; }
      .nikk-header-section { display: flex; justify-content: space-between; align-items: center; }
      .nikk-brand { display: flex; align-items: center; gap: 7px; }
      .nikk-brand-badge {
        width: 22px; height: 22px; border-radius: 7px;
        background: linear-gradient(135deg, #00f3ff 0%, #ff2a85 100%);
        display: flex; align-items: center; justify-content: center;
        font-size: 13px; color: #060913; font-weight: 800;
        box-shadow: 0 0 12px rgba(0, 243, 255, 0.4);
      }
      .nikk-version-pill {
        font-size: 8px; font-weight: 800; color: #00f3ff;
        background: rgba(0, 243, 255, 0.12);
        border: 1px solid rgba(0, 243, 255, 0.35);
        padding: 2px 6px; border-radius: 999px; letter-spacing: 0.5px;
      }
      #nikk-minimize-btn {
        background: rgba(255, 255, 255, 0.06);
        border: 1px solid rgba(255, 255, 255, 0.14);
        color: #cbd5e1; width: 24px; height: 24px; border-radius: 7px;
        font-size: 12px; cursor: pointer; display: flex; align-items: center; justify-content: center;
      }
      #nikk-minimize-btn:hover { color: #060913; background: #00f3ff; border-color: #00f3ff; }
      #nikk-panel-minimized {
        pointer-events: auto; display: none; width: 52px; height: 52px; border-radius: 50%;
        background: radial-gradient(circle, rgba(16, 24, 44, 0.96) 45%, rgba(0, 243, 255, 0.32) 100%);
        border: 2px solid #00f3ff;
        box-shadow: 0 10px 28px rgba(0, 0, 0, 0.8), 0 0 22px rgba(0, 243, 255, 0.45);
        align-items: center; justify-content: center; cursor: pointer; position: relative;
      }
      .nikk-orbit-1 {
        position: absolute; width: 62px; height: 62px; border-radius: 50%;
        border: 1px dashed rgba(0, 243, 255, 0.7); animation: nikk-spin-cw 8s linear infinite; top: -7px; left: -7px; pointer-events: none;
      }
      .nikk-orbit-2 {
        position: absolute; width: 68px; height: 68px; border-radius: 50%;
        border: 1px dotted rgba(255, 42, 133, 0.7); animation: nikk-spin-ccw 11s linear infinite; top: -10px; left: -10px; pointer-events: none;
      }
      @keyframes nikk-spin-cw { 0% { transform: rotate(0deg); } 100% { transform: rotate(360deg); } }
      @keyframes nikk-spin-ccw { 0% { transform: rotate(0deg); } 100% { transform: rotate(-360deg); } }
      .nikk-crown-core { font-size: 22px; color: #00f3ff; text-shadow: 0 0 10px rgba(0, 243, 255, 0.8); z-index: 5; }
      .nikk-dashboard-card {
        background: rgba(255, 255, 255, 0.03);
        border: 1px solid rgba(148, 163, 184, 0.16);
        border-radius: 13px; padding: 10px; display: flex; flex-direction: column; gap: 7px;
      }
      .nikk-card-header { display: flex; align-items: center; justify-content: space-between; font-size: 10px; font-weight: 700; letter-spacing: 0.4px; color: #f8fafc; }
      .nikk-status-wrap { display: flex; align-items: center; gap: 7px; min-width: 0; }
      #nikk-status { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 158px; }
      .nikk-card-dot { width: 8px; height: 8px; flex-shrink: 0; border-radius: 50%; background-color: #00f3ff; box-shadow: 0 0 10px #00f3ff; }
      .nikk-eval-pill {
        font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 10px; font-weight: 700;
        color: #00e676; background: rgba(0, 230, 118, 0.12);
        border: 1px solid rgba(0, 230, 118, 0.3); padding: 2px 6px; border-radius: 6px;
      }
      .nikk-eval-track { width: 100%; height: 6px; border-radius: 999px; background: #1e293b; overflow: hidden; border: 1px solid rgba(255, 255, 255, 0.08); }
      #nikk-eval-white { height: 100%; width: 50%; background: linear-gradient(90deg, #e2e8f0, #ffffff); transition: width 0.22s ease; }
      .nikk-telemetry-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 7px; border-top: 1px solid rgba(148, 163, 184, 0.14); padding-top: 7px; }
      .nikk-telemetry-item { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
      .nikk-tel-label { font-size: 8px; font-weight: 700; color: #94a3b8; letter-spacing: 0.4px; text-transform: uppercase; }
      .nikk-tel-val { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 10px; color: #e2e8f0; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .nikk-control-card { background: rgba(255, 255, 255, 0.025); border: 1px solid rgba(148, 163, 184, 0.14); border-radius: 13px; padding: 10px; display: flex; flex-direction: column; gap: 8px; }
      .nikk-control-group { display: flex; flex-direction: column; gap: 3px; }
      .nikk-control-header { display: flex; justify-content: space-between; font-size: 9px; font-weight: 700; color: #94a3b8; letter-spacing: 0.4px; text-transform: uppercase; }
      .nikk-control-value { color: #00f3ff; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-weight: 700; }
      .nikk-slider { -webkit-appearance: none; appearance: none; width: 100%; height: 4px; border-radius: 2px; background: rgba(148, 163, 184, 0.25); outline: none; cursor: pointer; }
      .nikk-slider::-webkit-slider-thumb { -webkit-appearance: none; width: 12px; height: 12px; border-radius: 50%; background: #00f3ff; border: 2px solid #0b0f19; box-shadow: 0 0 8px rgba(0, 243, 255, 0.7); cursor: pointer; }
      .nikk-btn-row { display: flex; gap: 6px; }
      .nikk-toggle-btn, .nikk-side-btn {
        flex: 1; padding: 7px 5px; border-radius: 9px; font-size: 9px; font-weight: 800; letter-spacing: 0.4px; cursor: pointer; text-transform: uppercase; text-align: center;
      }
      .nikk-toggle-on { background: rgba(0, 230, 118, 0.15); border: 1px solid rgba(0, 230, 118, 0.45); color: #00e676; }
      .nikk-toggle-off { background: rgba(148, 163, 184, 0.08); border: 1px solid rgba(148, 163, 184, 0.25); color: #94a3b8; }
      .nikk-side-btn { border: 1px solid rgba(148, 163, 184, 0.25); background: rgba(255, 255, 255, 0.04); color: #cbd5e1; }
      .nikk-side-btn.is-active { background: rgba(0, 243, 255, 0.22); border-color: #00f3ff; color: #ffffff; }
      .nikk-footer-bar { display: flex; justify-content: space-between; align-items: center; font-size: 9px; color: #94a3b8; padding-top: 2px; }
      #nikk-engine-badge { color: #00f3ff; font-weight: 700; }
      #nikk-resync-btn { background: rgba(255, 255, 255, 0.06); border: 1px solid rgba(148, 163, 184, 0.25); color: #cbd5e1; border-radius: 7px; padding: 3px 7px; font-size: 9px; font-weight: 700; cursor: pointer; }
      #nikk-resync-btn:hover { border-color: #00f3ff; color: #00f3ff; }
    `;
    (document.head || document.documentElement).appendChild(styleEl);

    const ui = document.createElement('div');
    ui.id = 'nikk-ui';
    ui.innerHTML = `
      <div id="nikk-panel-expanded">
        <div class="nikk-header-section">
          <div class="nikk-brand">
            <div class="nikk-brand-badge">♔</div>
            <span style="font-weight:800;font-size:13px;color:#fff;letter-spacing:0.6px;">NIKK ENGINE</span>
            <span class="nikk-version-pill">CHROME v5.5</span>
          </div>
          <button id="nikk-minimize-btn" title="Minimize HUD">─</button>
        </div>
        <div class="nikk-dashboard-card">
          <div class="nikk-card-header">
            <div class="nikk-status-wrap">
              <span class="nikk-card-dot" id="nikk-status-dot"></span>
              <span id="nikk-status">MONITORING...</span>
            </div>
            <span id="nikk-eval-score" class="nikk-eval-pill">0.00</span>
          </div>
          <div class="nikk-eval-track"><div id="nikk-eval-white"></div></div>
          <div class="nikk-telemetry-grid">
            <div class="nikk-telemetry-item"><span class="nikk-tel-label">OPENING</span><span id="nikk-opening" class="nikk-tel-val" style="color:#38bdf8;">STANDARD</span></div>
            <div class="nikk-telemetry-item"><span class="nikk-tel-label">BLUNDER</span><span id="nikk-blunder" class="nikk-tel-val" style="color:#00e676;">STABLE</span></div>
            <div class="nikk-telemetry-item"><span class="nikk-tel-label">MATE</span><span id="nikk-mate" class="nikk-tel-val" style="color:#fbbf24;">NONE</span></div>
            <div class="nikk-telemetry-item"><span class="nikk-tel-label">DEPTH</span><span id="nikk-depth" class="nikk-tel-val" style="color:#00e676;">AUTO</span></div>
            <div class="nikk-telemetry-item"><span class="nikk-tel-label">MOVES</span><span id="nikk-moves" class="nikk-tel-val" style="color:#a78bfa;">0</span></div>
            <div class="nikk-telemetry-item"><span class="nikk-tel-label">STATE</span><span id="nikk-side-info" class="nikk-tel-val" style="color:#00f3ff;">READY</span></div>
          </div>
        </div>
        <div class="nikk-btn-row">
          <button id="nikk-autoplay-btn" class="nikk-toggle-btn nikk-toggle-on">⚡ AUTO: ON</button>
          <button id="nikk-arrow-btn" class="nikk-toggle-btn nikk-toggle-on">🏹 ARROW: ON</button>
        </div>
        <div class="nikk-btn-row">
          <button id="nikk-random-btn" class="nikk-toggle-btn nikk-toggle-off" title="Randomize delay (1–10s) before each move">🎲 RANDOM MOVE: OFF</button>
        </div>
        <div class="nikk-control-card">
          <div class="nikk-control-group">
            <div class="nikk-control-header"><span>THINK SPEED</span><span id="nikk-speed-val" class="nikk-control-value">0.90s</span></div>
            <input type="range" id="nikk-speed-slider" class="nikk-slider" min="0.05" max="5.0" step="0.05" value="0.90">
          </div>
          <div class="nikk-control-group">
            <div class="nikk-control-header"><span>ENGINE ELO</span><span id="nikk-elo-val" class="nikk-control-value">4050 [GOD]</span></div>
            <input type="range" id="nikk-elo-slider" class="nikk-slider" min="1000" max="4050" value="4050">
          </div>
          <div class="nikk-control-group">
            <div class="nikk-control-header"><span>MAX DEPTH</span><span id="nikk-depth-val" class="nikk-control-value">Max</span></div>
            <input type="range" id="nikk-depth-slider" class="nikk-slider" min="1" max="31" value="31">
          </div>
        </div>
        <div class="nikk-btn-row">
          <button id="nikk-white-btn" class="nikk-side-btn">♔ WHITE</button>
          <button id="nikk-auto-side-btn" class="nikk-side-btn is-active">AUTO</button>
          <button id="nikk-black-btn" class="nikk-side-btn">♚ BLACK</button>
        </div>
        <div class="nikk-footer-bar">
          <span id="nikk-engine-badge">Stockfish WASM</span>
          <button id="nikk-resync-btn" title="Reset tracking & force fresh scan">↻ RESYNC</button>
        </div>
      </div>
      <div id="nikk-panel-minimized" title="Expand Nikk HUD">
        <div class="nikk-orbit-1"></div>
        <div class="nikk-orbit-2"></div>
        <div class="nikk-crown-core">♔</div>
      </div>
    `;
    (document.body || document.documentElement).appendChild(ui);

    hudRefs.ui = ui;
    hudRefs.expanded = ui.querySelector('#nikk-panel-expanded');
    hudRefs.bubble = ui.querySelector('#nikk-panel-minimized');
    hudRefs.status = ui.querySelector('#nikk-status');
    hudRefs.dot = ui.querySelector('#nikk-status-dot');
    hudRefs.evalScore = ui.querySelector('#nikk-eval-score');
    hudRefs.evalWhite = ui.querySelector('#nikk-eval-white');
    hudRefs.opening = ui.querySelector('#nikk-opening');
    hudRefs.blunder = ui.querySelector('#nikk-blunder');
    hudRefs.mate = ui.querySelector('#nikk-mate');
    hudRefs.depth = ui.querySelector('#nikk-depth');
    hudRefs.moves = ui.querySelector('#nikk-moves');
    hudRefs.sideInfo = ui.querySelector('#nikk-side-info');
    hudRefs.autoBtn = ui.querySelector('#nikk-autoplay-btn');
    hudRefs.arrowBtn = ui.querySelector('#nikk-arrow-btn');
    hudRefs.randomBtn = ui.querySelector('#nikk-random-btn');
    hudRefs.speedVal = ui.querySelector('#nikk-speed-val');
    hudRefs.speedSlider = ui.querySelector('#nikk-speed-slider');
    hudRefs.eloVal = ui.querySelector('#nikk-elo-val');
    hudRefs.eloSlider = ui.querySelector('#nikk-elo-slider');
    hudRefs.depthVal = ui.querySelector('#nikk-depth-val');
    hudRefs.depthSlider = ui.querySelector('#nikk-depth-slider');
    hudRefs.whiteBtn = ui.querySelector('#nikk-white-btn');
    hudRefs.autoSideBtn = ui.querySelector('#nikk-auto-side-btn');
    hudRefs.blackBtn = ui.querySelector('#nikk-black-btn');
    hudRefs.engineBadge = ui.querySelector('#nikk-engine-badge');
    hudRefs.resyncBtn = ui.querySelector('#nikk-resync-btn');

    ui.querySelector('#nikk-minimize-btn').addEventListener('click', (e) => {
      e.stopPropagation();
      hudRefs.expanded.style.display = 'none';
      hudRefs.bubble.style.display = 'flex';
    });
    hudRefs.bubble.addEventListener('click', (e) => {
      e.stopPropagation();
      hudRefs.bubble.style.display = 'none';
      hudRefs.expanded.style.display = 'flex';
    });

    // Smooth dragging
    let dragging = false;
    let initX = 0;
    let initY = 0;
    let xOff = 0;
    let yOff = 0;
    ui.addEventListener('mousedown', (e) => {
      if (e.target.closest('input, button')) return;
      initX = e.clientX - xOff;
      initY = e.clientY - yOff;
      dragging = true;
    });
    window.addEventListener('mousemove', (e) => {
      if (!dragging) return;
      xOff = e.clientX - initX;
      yOff = e.clientY - initY;
      ui.style.transform = `translate3d(${xOff}px, ${yOff}px, 0)`;
    });
    window.addEventListener('mouseup', () => { dragging = false; });

    hudRefs.autoBtn.addEventListener('click', () => {
      saveSettings({ autoplay: !settings.autoplay });
    });
    hudRefs.arrowBtn.addEventListener('click', () => {
      const next = !settings.showArrows;
      if (!next) clearArrow();
      saveSettings({ showArrows: next });
    });
    hudRefs.randomBtn.addEventListener('click', () => {
      saveSettings({ randomMove: !settings.randomMove });
    });
    hudRefs.speedSlider.addEventListener('input', (e) => {
      const val = parseFloat(e.target.value);
      hudRefs.speedVal.innerText = `${val.toFixed(2)}s`;
      saveSettings({ thinkTime: val });
    });
    hudRefs.eloSlider.addEventListener('input', (e) => {
      const val = parseInt(e.target.value, 10);
      hudRefs.eloVal.innerText = getEloBadge(val);
      saveSettings({ elo: val });
    });
    hudRefs.depthSlider.addEventListener('input', (e) => {
      const val = parseInt(e.target.value, 10);
      hudRefs.depthVal.innerText = val >= 31 ? 'Max' : `D${val}`;
      saveSettings({ maxDepth: val });
    });
    hudRefs.whiteBtn.addEventListener('click', () => {
      saveSettings({ sideOverride: 'w' });
      forceResetTracking();
    });
    hudRefs.blackBtn.addEventListener('click', () => {
      saveSettings({ sideOverride: 'b' });
      forceResetTracking();
    });
    hudRefs.autoSideBtn.addEventListener('click', () => {
      saveSettings({ sideOverride: 'auto' });
      forceResetTracking();
    });
    hudRefs.resyncBtn.addEventListener('click', () => {
      forceResetTracking();
    });

    syncHudControls();
  }

  function unmountHud() {
    const ui = document.getElementById('nikk-ui');
    if (ui) ui.remove();
    const st = document.getElementById('nikk-ui-style');
    if (st) st.remove();
  }

  function syncHudControls() {
    if (!hudRefs.ui || !document.getElementById('nikk-ui')) return;
    hudRefs.autoBtn.textContent = settings.autoplay ? '⚡ AUTO: ON' : '⚡ AUTO: OFF';
    hudRefs.autoBtn.className = `nikk-toggle-btn ${settings.autoplay ? 'nikk-toggle-on' : 'nikk-toggle-off'}`;
    hudRefs.arrowBtn.textContent = settings.showArrows ? '🏹 ARROW: ON' : '🏹 ARROW: OFF';
    hudRefs.arrowBtn.className = `nikk-toggle-btn ${settings.showArrows ? 'nikk-toggle-on' : 'nikk-toggle-off'}`;
    if (hudRefs.randomBtn) {
      hudRefs.randomBtn.textContent = settings.randomMove ? '🎲 RANDOM MOVE: ON (1–10s)' : '🎲 RANDOM MOVE: OFF';
      hudRefs.randomBtn.className = `nikk-toggle-btn ${settings.randomMove ? 'nikk-toggle-on' : 'nikk-toggle-off'}`;
    }

    hudRefs.speedSlider.value = String(settings.thinkTime);
    hudRefs.speedVal.textContent = settings.randomMove ? 'RANDOM (1–10s)' : `${Number(settings.thinkTime).toFixed(2)}s`;
    hudRefs.eloSlider.value = String(settings.elo);
    hudRefs.eloVal.textContent = getEloBadge(settings.elo);
    hudRefs.depthSlider.value = String(settings.maxDepth);
    hudRefs.depthVal.textContent = settings.maxDepth >= 31 ? 'Max' : `D${settings.maxDepth}`;

    hudRefs.whiteBtn.classList.toggle('is-active', settings.sideOverride === 'w');
    hudRefs.blackBtn.classList.toggle('is-active', settings.sideOverride === 'b');
    hudRefs.autoSideBtn.classList.toggle('is-active', settings.sideOverride === 'auto');

    if (hudRefs.engineBadge) {
      hudRefs.engineBadge.textContent = engineReadyState.label || 'Stockfish WASM';
    }
  }

  function applyHudTelemetry(patch) {
    if (!IS_TOP) {
      if (enginePort) {
        try { enginePort.postMessage({ type: 'TELEMETRY_RELAY', ...patch }); } catch (_) {}
      }
      return;
    }
    if (!hudRefs.ui || !document.getElementById('nikk-ui')) return;
    if (patch.status !== undefined && hudRefs.status) hudRefs.status.textContent = patch.status;
    if (patch.dotColor && hudRefs.dot) {
      hudRefs.dot.style.backgroundColor = patch.dotColor;
      hudRefs.dot.style.boxShadow = `0 0 12px ${patch.dotColor}`;
    }
    if (patch.evalText !== undefined && hudRefs.evalScore) hudRefs.evalScore.textContent = patch.evalText;
    if (patch.barPct !== undefined && hudRefs.evalWhite) hudRefs.evalWhite.style.width = `${patch.barPct}%`;
    if (patch.opening !== undefined && hudRefs.opening) hudRefs.opening.textContent = patch.opening;
    if (patch.blunderText !== undefined && hudRefs.blunder) {
      hudRefs.blunder.textContent = patch.blunderText;
      if (patch.blunderColor) hudRefs.blunder.style.color = patch.blunderColor;
    }
    if (patch.mateText !== undefined && hudRefs.mate) hudRefs.mate.textContent = patch.mateText;
    if (patch.depthText !== undefined && hudRefs.depth) hudRefs.depth.textContent = patch.depthText;
    if (patch.movesText !== undefined && hudRefs.moves) hudRefs.moves.textContent = patch.movesText;
    if (patch.sideInfo !== undefined && hudRefs.sideInfo) hudRefs.sideInfo.textContent = patch.sideInfo;
  }

  function saveSettings(partial) {
    Object.assign(settings, partial);
    if ('randomMove' in partial && !settings.randomMove) {
      // Revert immediately to fixed timescale if Random Move is disabled mid-wait
      randomTiming.cancel({ runImmediateIfDeferred: Boolean(settings.autoplay) });
    }
    if ('autoplay' in partial && !settings.autoplay) {
      randomTiming.cancel({ runImmediateIfDeferred: false });
    }
    syncHudControls();
    chrome.storage.local.set(partial).catch(() => {});
  }

  function forceResetTracking(resetSide = false) {
    randomTiming.cancel({ runImmediateIfDeferred: false });
    trackingChess = null;
    trustedTurnHistory = false;
    lastAnalyzedFen = '';
    lastEvalCp = null;
    lastStablePlacement = null;
    pendingTransitionPlacement = null;
    pendingPlacement = null;
    pendingPlacementCount = 0;
    pendingRetry = null;
    lastDrawnArrow = null;
    animWaitCount = 0;
    activeSearch = null;
    if (resetSide) {
      lockedFlipped = undefined;
      manualFlipped = undefined;
    }
    if (enginePort) {
      try { enginePort.postMessage({ type: 'CANCEL' }); } catch (_) {}
    }
    clearArrow();
  }

  function ensurePortConnected() {
    if (enginePort) return;
    try {
      const p = chrome.runtime.connect({ name: 'nikk-client' });
      enginePort = p;
      p.onMessage.addListener(onBackgroundMessage);
      p.onDisconnect.addListener(() => {
        if (enginePort === p) enginePort = null;
        if (settings.enabled) setTimeout(ensurePortConnected, 600);
      });
    } catch (_) {}
  }

  async function onBackgroundMessage(msg) {
    if (!msg || typeof msg !== 'object') return;
    if (msg.type === 'ENGINE_STATUS') {
      engineReadyState = { ready: !!msg.ready, mode: msg.mode, label: msg.label };
      syncHudControls();
      return;
    }
    if (msg.type === 'TELEMETRY_RELAY') {
      applyHudTelemetry(msg);
      return;
    }
    if (!activeSearch || msg.requestId !== activeSearch.requestId) return;

    if (msg.type === 'ENGINE_INFO' && msg.info) {
      const sideToMove = activeSearch.fen.split(' ')[1] || 'w';
      const norm = normalizeWhiteScore(msg.info.score, sideToMove);
      const bestSoFar = msg.info.pv && msg.info.pv[0] ? msg.info.pv[0].toUpperCase() : null;
      const elapsed = msg.elapsedMs ? ` (${(msg.elapsedMs / 1000).toFixed(2)}s)` : '';
      applyHudTelemetry({
        status: bestSoFar ? `MOVE: ${bestSoFar}` : undefined,
        evalText: norm.evalText,
        barPct: norm.barPct,
        mateText: norm.mateText,
        depthText: msg.info.depth ? `D${msg.info.depth}${elapsed}` : undefined,
      });
      return;
    }

    if (msg.type === 'ENGINE_BESTMOVE') {
      const searchCtx = activeSearch;
      activeSearch = null;
      const sideToMove = searchCtx.fen.split(' ')[1] || 'w';
      const norm = normalizeWhiteScore(msg.info && msg.info.score, sideToMove);

      let blunderText = 'STABLE';
      let blunderColor = '#00e676';
      if (lastEvalCp !== null && Math.abs(norm.cpWhite) < 5000 && Math.abs(lastEvalCp) < 5000) {
        const isWhiteCtx = sideToMove === 'w';
        const diff = isWhiteCtx ? (lastEvalCp - norm.cpWhite) : (norm.cpWhite - lastEvalCp);
        if (diff >= 180) { blunderText = `BLUNDER (-${(diff / 100).toFixed(1)})`; blunderColor = '#ff3b30'; }
        else if (diff >= 80) { blunderText = `INACC (-${(diff / 100).toFixed(1)})`; blunderColor = '#fbbf24'; }
        else if (diff <= -80) { blunderText = `BRILLIANT (+${(-diff / 100).toFixed(1)})`; blunderColor = '#00f3ff'; }
      }
      lastEvalCp = norm.cpWhite;

      const move = msg.bestMove;
      const elapsedS = ((msg.elapsedMs || 0) / 1000).toFixed(2);
      const d = msg.info && msg.info.depth ? `D${msg.info.depth}` : 'MAX';

      if (!move) {
        applyHudTelemetry({
          status: 'NO LEGAL MOVE',
          dotColor: '#fbbf24',
          evalText: norm.evalText,
          barPct: norm.barPct,
          mateText: norm.mateText,
          blunderText,
          blunderColor,
          depthText: `${d} (${elapsedS}s)`,
        });
        return;
      }

      const [fx, fy] = sqToCoords(move.slice(0, 2), searchCtx.boardState.isFlipped);
      const [tx, ty] = sqToCoords(move.slice(2, 4), searchCtx.boardState.isFlipped);
      const promoChar = move.length >= 5 ? move[4].toLowerCase() : null;
      lastDrawnArrow = { x1: fx, y1: fy, x2: tx, y2: ty, color: 'rgba(0, 243, 255, 0.88)' };

      if (settings.showArrows) {
        drawArrow(fx, fy, tx, ty, lastDrawnArrow.color);
      }

      applyHudTelemetry({
        status: `MOVE: ${move.toUpperCase()}`,
        dotColor: '#00f3ff',
        evalText: norm.evalText,
        barPct: norm.barPct,
        mateText: norm.mateText,
        blunderText,
        blunderColor,
        depthText: `${d} (${elapsedS}s)`,
      });

      const canAutoPlay = settings.autoplay && !searchCtx.boardState.isSandbox && searchCtx.boardState.isMyTurn;
      if (canAutoPlay) {
        const prevPlacement = searchCtx.fen.split(' ')[0];
        const dispatchMoveNow = async () => {
          if (!settings.enabled || !settings.autoplay || executionInFlight) return;
          if (searchCtx.trackingFen !== lastAnalyzedFen) return;
          applyHudTelemetry({ status: `MOVE: ${move.toUpperCase()}`, dotColor: '#00f3ff' });
          const res = await executeMove(fx, fy, tx, ty, prevPlacement, promoChar, searchCtx.boardState.boardType);
          if (res.ok) {
            if (res.method && searchCtx.boardState.boardType !== 'gamefactory') {
              preferredMoveMethod = res.method;
            }
            pendingRetry = null;
          } else {
            pendingRetry = {
              trackingFen: searchCtx.trackingFen,
              move,
              fx, fy, tx, ty,
              promoChar,
              ts: performance.now(),
              attempts: 1,
              boardType: searchCtx.boardState.boardType,
            };
          }
        };

        const scheduledMs = randomTiming.schedule(dispatchMoveNow, msg.elapsedMs || 0);
        if (scheduledMs > 0) {
          applyHudTelemetry({
            status: `WAIT ${(scheduledMs / 1000).toFixed(1)}s • ${move.toUpperCase()}`,
            dotColor: '#fbbf24',
          });
        }
      }
    }
  }

  async function tick() {
    if (!settings.enabled) return;
    mountHud();
    ensurePortConnected();

    if (location.href !== lastBoardUrl) {
      if (lastBoardUrl) {
        const oldPath = lastBoardUrl.split('#')[0];
        const newPath = location.href.split('#')[0];
        if (oldPath !== newPath) {
          forceResetTracking(true);
          clearStaleBoardMarkers();
        }
      }
      lastBoardUrl = location.href;
    }

    const data = parseBoardState();
    if (!data) {
      noDataCount += 1;
      if (noDataCount === 4) {
        clearStaleBoardMarkers();
      }
      if (noDataCount >= 14 && (lastAnalyzedFen || lastStablePlacement)) {
        forceResetTracking(true);
      }
      if (IS_LICHESS || !IS_TELEGRAM_TOP) {
        applyHudTelemetry({
          status: IS_LICHESS ? 'OPEN A GAME / ANALYSIS' : 'WAITING FOR BOARD...',
          dotColor: '#a78bfa',
          sideInfo: IS_LICHESS ? 'LICHESS READY' : 'MONITORING...',
        });
      }
      return;
    }

    noDataCount = 0;

    if (data.error) {
      applyHudTelemetry({ status: `${data.error} (P: ${data.piecesCount})`, dotColor: '#ff3b30' });
      return;
    }

    if (data.gameOver) {
      randomTiming.cancel({ runImmediateIfDeferred: false });
      pendingRetry = null;
      lastDrawnArrow = null;
      clearArrow();
      applyHudTelemetry({ status: 'GAME OVER', dotColor: '#fbbf24', sideInfo: `${data.boardType.toUpperCase()} ENDED` });
      return;
    }

    if (data.hasPromoPopup && settings.autoplay && !data.isSandbox) {
      const promoPt = findPromoButtonPoint('q', data.boardType);
      if (promoPt) {
        const off = await resolveFrameOffset();
        const pResp = await chrome.runtime.sendMessage({
          type: 'CLICK_POINT',
          x: off.x + promoPt.x,
          y: off.y + promoPt.y,
          needsTopOffset: Boolean(off.crossOrigin),
        }).catch(() => ({ ok: false }));
        if (!pResp || !pResp.ok) {
          dispatchSyntheticMove(promoPt.x, promoPt.y, promoPt.x, promoPt.y, 'click');
        }
        return;
      }
    }

    const maxAnimPolls = data.boardType === 'gamefactory' ? 14 : 8;
    if (data.isAnimating && animWaitCount < maxAnimPolls) {
      animWaitCount += 1;
      return;
    }
    animWaitCount = 0;

    const screenPlacement = data.fen.split(' ')[0];
    const myColor = data.myColor || 'w';
    const sideLabel = myColor === 'w' ? 'WHITE' : 'BLACK';

    if (!ChessCtor) {
      applyHudTelemetry({ status: 'CHESS LIB ERROR', dotColor: '#ff3b30' });
      return;
    }

    if (!trackingChess) {
      if (screenPlacement === START_PLACEMENT) {
        trackingChess = new ChessCtor(START_FEN);
        trustedTurnHistory = true;
      } else {
        const castling = getCastlingFromPlacement(screenPlacement);
        const turnChar = data.fen.split(' ')[1] || 'w';
        try {
          trackingChess = new ChessCtor(`${screenPlacement} ${turnChar} ${castling} - 0 1`);
        } catch (_) {
          trackingChess = new ChessCtor(`${screenPlacement} ${turnChar} - - 0 1`);
        }
        trustedTurnHistory = Boolean(data.turnDetected);
      }
      lastStablePlacement = screenPlacement;
      pendingTransitionPlacement = null;
      pendingPlacement = null;
      pendingPlacementCount = 0;
    } else if (screenPlacement === START_PLACEMENT && trackingChess.fen().split(' ')[0] !== START_PLACEMENT) {
      forceResetTracking(false);
      trackingChess = new ChessCtor(START_FEN);
      trustedTurnHistory = true;
      lastStablePlacement = screenPlacement;
    } else if (screenPlacement !== trackingChess.fen().split(' ')[0]) {
      if (screenPlacement !== pendingTransitionPlacement) {
        pendingTransitionPlacement = screenPlacement;
        pendingPlacement = null;
        pendingPlacementCount = 0;
        return;
      }

      const ply = matchLegalTransition(trackingChess, screenPlacement);
      if (ply > 0) {
        trustedTurnHistory = true;
        lastStablePlacement = screenPlacement;
        pendingTransitionPlacement = null;
        pendingPlacement = null;
        pendingPlacementCount = 0;
        pendingRetry = null;
      } else {
        if (screenPlacement === pendingPlacement) pendingPlacementCount += 1;
        else { pendingPlacement = screenPlacement; pendingPlacementCount = 1; }
        if (pendingPlacementCount < 2) return;

        const inferred = inferTurnFromDiff(lastStablePlacement, screenPlacement);
        const turnChar = inferred || data.fen.split(' ')[1] || 'w';
        const castling = getCastlingFromPlacement(screenPlacement);
        trustedTurnHistory = Boolean(inferred || data.turnDetected);
        try {
          trackingChess = new ChessCtor(`${screenPlacement} ${turnChar} ${castling} - 0 1`);
        } catch (_) {
          return;
        }
        lastStablePlacement = screenPlacement;
        pendingTransitionPlacement = null;
        pendingPlacement = null;
        pendingPlacementCount = 0;
        pendingRetry = null;
      }
    } else {
      pendingTransitionPlacement = null;
    }

    // Authoritative turn check
    let isMyTurn;
    if (data.isSandbox) {
      // On Lichess /analysis, keep tracking board turn synchronized with detected active turn
      const detTurn = data.turnDetected ? data.fen.split(' ')[1] : trackingChess.turn();
      if (trackingChess.turn() !== detTurn) {
        try {
          trackingChess = new ChessCtor(`${screenPlacement} ${detTurn} - - 0 1`);
        } catch (_) {}
      }
      isMyTurn = true;
    } else if (trustedTurnHistory) {
      isMyTurn = trackingChess.turn() === myColor;
    } else {
      isMyTurn = Boolean(data.isMyTurn);
      const expected = isMyTurn ? myColor : (myColor === 'w' ? 'b' : 'w');
      if (trackingChess.turn() !== expected) {
        try {
          trackingChess = new ChessCtor(`${screenPlacement} ${expected} - - 0 1`);
        } catch (_) {}
      }
    }

    const trackingFen = trackingChess.fen();
    const opening = getOpeningName(trackingChess);
    const modeTag = data.isSandbox ? 'ANALYSIS' : `YOU: ${sideLabel}`;
    applyHudTelemetry({
      opening,
      movesText: String(trackingChess.history().length),
      sideInfo: `${modeTag} | P: ${data.piecesCount}`,
    });

    if (trackingChess.isGameOver()) {
      if (trackingFen !== lastAnalyzedFen) {
        randomTiming.cancel({ runImmediateIfDeferred: false });
        lastAnalyzedFen = trackingFen;
        pendingRetry = null;
        clearArrow();
        applyHudTelemetry({ status: 'GAME OVER', dotColor: '#fbbf24' });
      }
      return;
    }

    if (trackingFen !== lastAnalyzedFen) {
      randomTiming.cancel({ runImmediateIfDeferred: false });
      lastAnalyzedFen = trackingFen;
      pendingRetry = null;

      if (isMyTurn || data.isSandbox) {
        applyHudTelemetry({
          status: 'THINKING...',
          dotColor: '#a78bfa',
          depthText: 'CALC...',
        });
        requestSeq += 1;
        const reqId = `${Date.now()}-${requestSeq}`;
        activeSearch = {
          requestId: reqId,
          fen: trackingFen,
          trackingFen,
          boardState: data,
        };
        if (enginePort) {
          try {
            enginePort.postMessage({
              type: 'ANALYZE',
              requestId: reqId,
              fen: trackingFen,
              elo: settings.elo,
              thinkTime: settings.thinkTime,
              maxDepth: settings.maxDepth,
            });
          } catch (_) {}
        }
      } else {
        lastDrawnArrow = null;
        clearArrow();
        applyHudTelemetry({ status: 'OPPONENT TURN', dotColor: '#ff2a85' });
      }
    } else {
      // Keep arrow visible if DOM board re-patched
      if ((isMyTurn || data.isSandbox) && settings.showArrows && lastDrawnArrow && !document.getElementById('nikk-arrow')) {
        drawArrow(lastDrawnArrow.x1, lastDrawnArrow.y1, lastDrawnArrow.x2, lastDrawnArrow.y2, lastDrawnArrow.color);
      }

      // Auto-retry unconfirmed move on live games
      if (
        settings.autoplay &&
        !data.isSandbox &&
        isMyTurn &&
        pendingRetry &&
        pendingRetry.trackingFen === trackingFen &&
        !executionInFlight
      ) {
        const waitMs = pendingRetry.attempts < 3 ? 650 : 1250;
        if (performance.now() - pendingRetry.ts >= waitMs) {
          if (pendingRetry.attempts >= 5) {
            pendingRetry = null;
          } else {
            pendingRetry.attempts += 1;
            pendingRetry.ts = performance.now();
            const res = await executeMove(
              pendingRetry.fx,
              pendingRetry.fy,
              pendingRetry.tx,
              pendingRetry.ty,
              screenPlacement,
              pendingRetry.promoChar,
              pendingRetry.boardType
            );
            if (res.ok) pendingRetry = null;
          }
        }
      }
    }
  }

  if (IS_TOP) {
    chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
      if (msg && msg.type === 'FIND_GAME_IFRAME_RECT') {
        const frames = Array.from(document.querySelectorAll('iframe')).filter((f) => {
          const r = f.getBoundingClientRect();
          if (r.width < 120 || r.height < 120) return false;
          const src = (f.getAttribute('src') || '').toLowerCase();
          return src.includes('gamefactory') || src.includes('chesskhelo') || src.includes('chess');
        });
        if (frames.length) {
          const r = frames[0].getBoundingClientRect();
          sendResponse({ x: r.left, y: r.top });
          return;
        }
        sendResponse(null);
      }
    });
  }

  chrome.storage.local.get(Object.keys(settings), (stored) => {
    if (stored && typeof stored === 'object') {
      for (const k of Object.keys(settings)) {
        if (stored[k] !== undefined) settings[k] = stored[k];
      }
    }
    if (settings.enabled) {
      mountHud();
      ensurePortConnected();
    }
    setInterval(() => {
      tick().catch(() => {});
    }, 90);
  });

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== 'local') return;
    let changed = false;
    for (const [k, { newValue }] of Object.entries(changes)) {
      if (k in settings && newValue !== undefined) {
        settings[k] = newValue;
        changed = true;
      }
    }
    if (!changed) return;
    if (changes.enabled) {
      if (settings.enabled) {
        mountHud();
        ensurePortConnected();
      } else {
        forceResetTracking(false);
        clearStaleBoardMarkers();
        unmountHud();
        return;
      }
    }
    if (changes.showArrows && !settings.showArrows) {
      clearArrow();
    } else if (changes.showArrows && settings.showArrows && lastDrawnArrow) {
      drawArrow(lastDrawnArrow.x1, lastDrawnArrow.y1, lastDrawnArrow.x2, lastDrawnArrow.y2, lastDrawnArrow.color);
    }
    if (changes.randomMove && !settings.randomMove) {
      randomTiming.cancel({ runImmediateIfDeferred: Boolean(settings.autoplay) });
    }
    if (changes.autoplay && !settings.autoplay) {
      randomTiming.cancel({ runImmediateIfDeferred: false });
    }
    if (changes.elo || changes.maxDepth) {
      lastAnalyzedFen = '';
    }
    syncHudControls();
  });
})();
