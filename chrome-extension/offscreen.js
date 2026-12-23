(() => {
  'use strict';

  const ChessCtor = globalThis.NikkChessLib && globalThis.NikkChessLib.Chess;

  class FallbackJsSearcher {
    static PIECE_CP = { p: 100, n: 320, b: 330, r: 500, q: 900, k: 20000 };

    static evaluateBoard(chess) {
      if (chess.isCheckmate()) return chess.turn() === 'w' ? -99000 : 99000;
      if (chess.isDraw() || chess.isStalemate() || chess.isThreefoldRepetition()) return 0;
      let score = 0;
      const grid = chess.board();
      for (let r = 0; r < 8; r += 1) {
        for (let c = 0; c < 8; c += 1) {
          const sq = grid[r][c];
          if (!sq) continue;
          const base = FallbackJsSearcher.PIECE_CP[sq.type] || 0;
          const centerBonus = (3.5 - Math.abs(3.5 - r)) + (3.5 - Math.abs(3.5 - c));
          const val = base + Math.round(centerBonus * (sq.type === 'p' ? 5 : 4));
          score += sq.color === 'w' ? val : -val;
        }
      }
      return chess.turn() === 'w' ? score : -score;
    }

    static search(fen, maxDepth = 2) {
      if (!ChessCtor) return { bestMove: null, score: { type: 'cp', value: 0 }, depth: 0, pv: [] };
      const chess = new ChessCtor(fen);
      const moves = chess.moves({ verbose: true });
      if (!moves.length) return { bestMove: null, score: { type: 'cp', value: 0 }, depth: 0, pv: [] };
      const ordered = [...moves].sort((a, b) => (b.captured ? 1 : 0) - (a.captured ? 1 : 0));

      function alphabeta(depth, alpha, beta) {
        if (depth <= 0 || chess.isGameOver()) return FallbackJsSearcher.evaluateBoard(chess);
        const legal = chess.moves({ verbose: true });
        let best = -Infinity;
        for (let i = 0; i < legal.length; i += 1) {
          chess.move(legal[i]);
          const sc = -alphabeta(depth - 1, -beta, -alpha);
          chess.undo();
          if (sc > best) best = sc;
          if (sc > alpha) alpha = sc;
          if (alpha >= beta) break;
        }
        return best;
      }

      let bestMoveObj = ordered[0];
      let bestScore = -Infinity;
      const depth = Math.max(1, Math.min(3, maxDepth || 2));
      for (let i = 0; i < ordered.length; i += 1) {
        chess.move(ordered[i]);
        const sc = -alphabeta(depth - 1, -100000, 100000);
        chess.undo();
        if (sc > bestScore) {
          bestScore = sc;
          bestMoveObj = ordered[i];
        }
      }
      const uci = bestMoveObj.from + bestMoveObj.to + (bestMoveObj.promotion || '');
      return {
        bestMove: uci,
        score: { type: 'cp', value: bestScore },
        depth,
        pv: [uci],
      };
    }
  }

  class OffscreenStockfishController {
    constructor() {
      this.worker = null;
      this.mode = 'booting';
      this.label = 'Booting Stockfish WASM...';
      this.ready = false;
      this.busy = false;
      this.currentReq = null;
      this.queuedReq = null;
      this.searchSeq = 0;
      this.appliedSignature = '';
      this.port = null;
      this.initPromise = null;
    }

    connectPort() {
      try {
        const p = chrome.runtime.connect({ name: 'nikk-offscreen-engine' });
        this.port = p;
        p.onMessage.addListener((msg) => this.handleCommand(msg));
        p.onDisconnect.addListener(() => {
          if (this.port === p) this.port = null;
          setTimeout(() => this.connectPort(), 400);
        });
        this.postToBackground({
          type: 'ENGINE_STATUS',
          ready: this.ready,
          mode: this.mode,
          label: this.label,
        });
      } catch (_) {
        setTimeout(() => this.connectPort(), 800);
      }
    }

    postToBackground(payload) {
      if (this.port) {
        try {
          this.port.postMessage(payload);
          return;
        } catch (_) {
          this.port = null;
        }
      }
      try {
        chrome.runtime.sendMessage({ target: 'background', ...payload }).catch(() => {});
      } catch (_) {}
    }

    async ensureReady() {
      if (this.ready) return;
      if (!this.initPromise) {
        this.initPromise = this._initWorker();
      }
      await this.initPromise;
    }

    async _initWorker() {
      this._setStatus(false, 'booting', 'Booting Stockfish WASM...');
      if (typeof Worker === 'function') {
        if (typeof WebAssembly === 'object') {
          const okWasm = await this._tryBootWorker(chrome.runtime.getURL('vendor/stockfish.wasm.js'), 6000);
          if (okWasm) {
            this._setStatus(true, 'wasm', 'Stockfish WASM Ready');
            return;
          }
        }
        this._setStatus(false, 'booting', 'Loading Stockfish JS...');
        const okJs = await this._tryBootWorker(chrome.runtime.getURL('vendor/stockfish.js'), 6000);
        if (okJs) {
          this._setStatus(true, 'js', 'Stockfish JS Ready');
          return;
        }
      }
      this._setStatus(true, 'fallback', 'JS Fallback Engine Ready');
    }

    _setStatus(ready, mode, label) {
      this.ready = ready;
      this.mode = mode;
      this.label = label;
      this.postToBackground({
        type: 'ENGINE_STATUS',
        ready,
        mode,
        label,
      });
    }

    _tryBootWorker(scriptUrl, timeoutMs) {
      return new Promise((resolve) => {
        let settled = false;
        let worker = null;
        let timer = null;

        const finish = (ok) => {
          if (settled) return;
          settled = true;
          if (timer) clearTimeout(timer);
          if (!ok && worker) {
            try { worker.terminate(); } catch (_) {}
          }
          resolve(ok);
        };

        try {
          worker = new Worker(scriptUrl);
        } catch (_) {
          finish(false);
          return;
        }

        let sawUciOk = false;
        timer = setTimeout(() => finish(false), timeoutMs);

        worker.onerror = () => {
          if (!settled) {
            finish(false);
          } else if (this.worker === worker) {
            this._handleRuntimeCrash();
          }
        };

        worker.onmessage = (e) => {
          const line = typeof e.data === 'string' ? e.data.trim() : '';
          if (!line) return;
          if (!settled) {
            if (line === 'uciok') {
              sawUciOk = true;
              worker.postMessage('isready');
              return;
            }
            if (line === 'readyok' && sawUciOk) {
              this.worker = worker;
              worker.onmessage = (ev) => this._onWorkerMessage(ev);
              finish(true);
            }
          }
        };

        try {
          worker.postMessage('uci');
        } catch (_) {
          finish(false);
        }
      });
    }

    async _handleRuntimeCrash() {
      try { if (this.worker) this.worker.terminate(); } catch (_) {}
      this.worker = null;
      this.busy = false;
      if (this.currentReq) {
        this.postToBackground({
          type: 'ENGINE_CANCELLED',
          clientId: this.currentReq.clientId,
          requestId: this.currentReq.requestId,
        });
        this.currentReq = null;
      }
      if (this.mode === 'wasm') {
        const okJs = await this._tryBootWorker(chrome.runtime.getURL('vendor/stockfish.js'), 5000);
        if (okJs) {
          this._setStatus(true, 'js', 'Stockfish JS Ready');
          return;
        }
      }
      this._setStatus(true, 'fallback', 'JS Fallback Engine Ready');
    }

    _parseInfoLine(line) {
      const tokens = line.split(/\s+/);
      const info = {};
      let hasUseful = false;
      for (let i = 1; i < tokens.length; i += 1) {
        const tok = tokens[i];
        if (tok === 'depth' && i + 1 < tokens.length) {
          const d = parseInt(tokens[i + 1], 10);
          if (!Number.isNaN(d)) { info.depth = d; hasUseful = true; }
          i += 1;
        } else if (tok === 'nps' && i + 1 < tokens.length) {
          const nps = parseInt(tokens[i + 1], 10);
          if (!Number.isNaN(nps)) info.nps = nps;
          i += 1;
        } else if (tok === 'score' && i + 2 < tokens.length) {
          const kind = tokens[i + 1];
          const val = parseInt(tokens[i + 2], 10);
          if ((kind === 'cp' || kind === 'mate') && !Number.isNaN(val)) {
            info.score = { type: kind, value: val };
            hasUseful = true;
          }
          i += 2;
        } else if (tok === 'pv') {
          const pvMoves = tokens.slice(i + 1).filter((m) => /^[a-h][1-8][a-h][1-8][qrbn]?$/.test(m));
          if (pvMoves.length) {
            info.pv = pvMoves;
            hasUseful = true;
          }
          break;
        }
      }
      return hasUseful ? info : null;
    }

    _buildCalibration(elo, thinkSeconds, maxDepthVal) {
      const clampedElo = Math.max(1000, Math.min(4050, Math.round(Number(elo) || 4050)));
      const thinkMs = Math.round(Math.max(0.05, Math.min(5.0, Number(thinkSeconds) || 0.9)) * 1000);
      const rawDepth = parseInt(maxDepthVal, 10);
      const maxDepth = (!rawDepth || rawDepth >= 31 || rawDepth <= 0) ? 0 : Math.max(1, Math.min(30, rawDepth));

      let skillLevel = 20;
      let limitStrength = false;
      let uciElo = 3190;
      let effectiveDepth = maxDepth;
      let effectiveMoveTime = thinkMs;

      if (clampedElo >= 3500) {
        skillLevel = 20;
        limitStrength = false;
        if (clampedElo < 4050 && maxDepth === 0) {
          effectiveDepth = Math.max(11, Math.min(18, 11 + Math.floor((clampedElo - 3500) / 75)));
          effectiveMoveTime = Math.max(150, thinkMs);
        }
      } else if (clampedElo >= 1320) {
        skillLevel = 20;
        limitStrength = true;
        uciElo = Math.min(3190, clampedElo);
      } else {
        skillLevel = Math.max(0, Math.min(4, Math.floor((clampedElo - 1000) / 80)));
        limitStrength = false;
        const capDepth = Math.max(2, Math.min(6, Math.floor((clampedElo - 950) / 60)));
        effectiveDepth = maxDepth > 0 ? Math.min(capDepth, maxDepth) : capDepth;
        effectiveMoveTime = Math.min(120, thinkMs);
      }

      return {
        skillLevel,
        limitStrength,
        uciElo,
        effectiveDepth,
        effectiveMoveTime,
        signature: `${skillLevel}|${limitStrength}|${uciElo}`,
      };
    }

    _cancelCurrent(onlyClientId = null) {
      if (this.queuedReq && (!onlyClientId || this.queuedReq.clientId === onlyClientId)) {
        this.queuedReq = null;
      }
      if (this.currentReq && !this.currentReq.aborted && (!onlyClientId || this.currentReq.clientId === onlyClientId)) {
        this.currentReq.aborted = true;
        if (this.worker && this.busy) {
          try { this.worker.postMessage('stop'); } catch (_) {}
        }
      }
    }

    async handleCommand(msg) {
      if (!msg || typeof msg !== 'object') return;
      if (msg.type === 'STATUS_QUERY') {
        await this.ensureReady();
        this.postToBackground({
          type: 'ENGINE_STATUS',
          ready: this.ready,
          mode: this.mode,
          label: this.label,
        });
        return;
      }
      if (msg.type === 'CANCEL') {
        this._cancelCurrent(msg.clientId || null);
        return;
      }
      if (msg.type === 'ANALYZE') {
        await this.ensureReady();
        this.searchSeq += 1;
        const token = this.searchSeq;
        this._cancelCurrent(null);

        const cal = this._buildCalibration(msg.elo, msg.thinkTime, msg.maxDepth);
        if (this.mode === 'fallback' || !this.worker) {
          const started = performance.now();
          const res = FallbackJsSearcher.search(msg.fen, cal.effectiveDepth || 2);
          this.postToBackground({
            type: 'ENGINE_BESTMOVE',
            clientId: msg.clientId,
            requestId: msg.requestId,
            fen: msg.fen,
            bestMove: res.bestMove,
            info: { depth: res.depth, score: res.score, pv: res.pv },
            elapsedMs: Math.round(performance.now() - started),
            engineMode: this.mode,
          });
          return;
        }

        const req = {
          token,
          clientId: msg.clientId,
          requestId: msg.requestId,
          fen: msg.fen,
          cal,
          startedAt: performance.now(),
          aborted: false,
          lastInfo: { depth: 0, score: null, pv: [], nps: 0 },
          watchdog: null,
        };
        if (this.busy) {
          this.queuedReq = req;
        } else {
          this._dispatch(req);
        }
      }
    }

    _dispatch(req) {
      if (req.aborted || req.token !== this.searchSeq || !this.worker) return;
      this.busy = true;
      this.currentReq = req;

      const { cal, fen } = req;
      try {
        if (this.appliedSignature !== cal.signature) {
          this.worker.postMessage(`setoption name Skill Level value ${cal.skillLevel}`);
          this.worker.postMessage(`setoption name UCI_LimitStrength value ${cal.limitStrength ? 'true' : 'false'}`);
          if (cal.limitStrength) {
            this.worker.postMessage(`setoption name UCI_Elo value ${cal.uciElo}`);
          }
          this.appliedSignature = cal.signature;
        }
        this.worker.postMessage(`position fen ${fen}`);
        const goCmd = cal.effectiveDepth > 0
          ? `go movetime ${cal.effectiveMoveTime} depth ${cal.effectiveDepth}`
          : `go movetime ${cal.effectiveMoveTime}`;
        this.worker.postMessage(goCmd);

        req.watchdog = setTimeout(() => {
          if (this.currentReq === req && this.busy && this.worker) {
            try { this.worker.postMessage('stop'); } catch (_) {}
          }
        }, cal.effectiveMoveTime + 1800);
      } catch (_) {
        this.busy = false;
        this.currentReq = null;
      }
    }

    _onWorkerMessage(e) {
      const line = typeof e.data === 'string' ? e.data.trim() : '';
      if (!line) return;

      if (line.startsWith('info ')) {
        const req = this.currentReq;
        if (!req || req.aborted) return;
        const parsed = this._parseInfoLine(line);
        if (parsed) {
          req.lastInfo = { ...req.lastInfo, ...parsed };
          this.postToBackground({
            type: 'ENGINE_INFO',
            clientId: req.clientId,
            requestId: req.requestId,
            fen: req.fen,
            info: req.lastInfo,
            engineMode: this.mode,
          });
        }
        return;
      }

      if (line.startsWith('bestmove ')) {
        const req = this.currentReq;
        this.currentReq = null;
        this.busy = false;
        if (req && req.watchdog) clearTimeout(req.watchdog);

        if (req && !req.aborted) {
          const parts = line.split(/\s+/);
          const rawBest = parts[1];
          const bestMove = rawBest && rawBest !== '(none)' ? rawBest : null;
          this.postToBackground({
            type: 'ENGINE_BESTMOVE',
            clientId: req.clientId,
            requestId: req.requestId,
            fen: req.fen,
            bestMove,
            info: req.lastInfo,
            elapsedMs: Math.round(performance.now() - req.startedAt),
            engineMode: this.mode,
          });
        }

        if (this.queuedReq) {
          const next = this.queuedReq;
          this.queuedReq = null;
          this._dispatch(next);
        }
      }
    }
  }

  const controller = new OffscreenStockfishController();
  controller.connectPort();
  controller.ensureReady();

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg && msg.target === 'offscreen') {
      controller.handleCommand(msg);
      sendResponse({ ok: true });
    }
  });
})();
