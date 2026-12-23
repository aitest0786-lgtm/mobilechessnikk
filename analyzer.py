import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
import chess
import chess.engine
import random
import chess.polyglot
import warnings
from dotenv import load_dotenv

# Suppress unclosed transport warnings on Windows asyncio pipe cleanup
warnings.filterwarnings("ignore", category=ResourceWarning)

for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def get_app_dir():
    """Return writable directory containing the frozen EXE or script CWD."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.getcwd()


def get_bundle_dir():
    """Return read-only PyInstaller _MEIPASS bundle directory when frozen."""
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
    return os.getcwd()


def get_writable_data_dir():
    """Return writable directory for Playwright profiles (uses LocalAppData when installed)."""
    override = os.environ.get("NIKK_DATA_DIR")
    if override:
        return override
    if not getattr(sys, "frozen", False):
        return os.getcwd()
    app_dir = get_app_dir()
    app_norm = os.path.normcase(os.path.abspath(app_dir))
    pf_roots = [
        os.environ.get("ProgramFiles", ""),
        os.environ.get("ProgramFiles(x86)", ""),
        os.environ.get("ProgramW6432", ""),
    ]
    in_program_files = any(
        root and app_norm.startswith(os.path.normcase(os.path.abspath(root)))
        for root in pf_roots
    )
    is_installed = os.path.exists(os.path.join(app_dir, ".installed"))
    if not in_program_files and not is_installed:
        probe = os.path.join(app_dir, ".nikk_write_probe")
        try:
            os.makedirs(app_dir, exist_ok=True)
            with open(probe, "wb"):
                pass
            os.remove(probe)
            return app_dir
        except Exception:
            pass
    return os.path.join(
        os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
        "NikkChessEngine",
    )


def trace_log(msg):
    """Append lightweight diagnostic milestone to a capped trace log inside the writable data dir."""
    try:
        data_dir = get_writable_data_dir()
        os.makedirs(data_dir, exist_ok=True)
        log_path = os.path.join(data_dir, "nikk_trace.log")
        if os.path.exists(log_path) and os.path.getsize(log_path) > 262144:
            with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                tail = f.read()[-65536:]
            with open(log_path, "w", encoding="utf-8") as f:
                f.write(tail)
        ts = time.strftime("%H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def ensure_playwright_browsers_path():
    """Ensure frozen EXEs reuse installed Playwright browsers instead of forcing PLAYWRIGHT_BROWSERS_PATH=0."""
    if not getattr(sys, "frozen", False):
        return
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        return
    for candidate in (
        os.path.join(get_app_dir(), "browsers"),
        os.path.join(get_bundle_dir(), "browsers"),
    ):
        if os.path.isdir(candidate):
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = candidate
            return
    local_ms_pw = os.path.join(
        os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
        "ms-playwright",
    )
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = local_ms_pw


ensure_playwright_browsers_path()


class RandomMoveScheduler:
    """Centralized timing controller randomizing move & micro-action delays when enabled."""

    def __init__(self, enabled=False, min_move_s=1.0, max_move_s=10.0):
        self.enabled = bool(enabled)
        self.min_move_s = max(0.05, float(min_move_s))
        self.max_move_s = max(self.min_move_s, float(max_move_s))
        self._seq = 0

    def set_enabled(self, enabled):
        self.enabled = bool(enabled)
        self._seq += 1
        return self.enabled

    def sample_move_delay(self, calc_time_s=0.0):
        """Return random pre-move wait (1-10s target minus search time) when ON, else 0.0."""
        if not self.enabled:
            return 0.0
        target_s = random.uniform(self.min_move_s, self.max_move_s)
        return max(0.05, target_s - max(0.0, float(calc_time_s)))

    def sample_action_delay(self, base_s, min_extra_s=0.04, max_extra_s=0.28):
        """Return randomized internal action pause when ON, or exact base_s when OFF."""
        base = max(0.0, float(base_s))
        if not self.enabled:
            return base
        return base + random.uniform(min_extra_s, max_extra_s)

    def sample_loop_delay(self, base_s=0.04, min_s=0.10, max_s=0.38):
        """Return randomized continuous loop pause when ON, or exact base_s when OFF."""
        if not self.enabled:
            return max(0.0, float(base_s))
        return random.uniform(min_s, max_s)

    async def wait_before_move(self, calc_time_s=0.0, status_cb=None, abort_cb=None):
        """Cancellable countdown. Breaks out immediately if toggled OFF; returns False if aborted."""
        if not self.enabled:
            return True
        wait_s = self.sample_move_delay(calc_time_s=calc_time_s)
        token = self._seq
        deadline = time.time() + wait_s
        last_shown = -1.0
        while True:
            if not self.enabled:
                return True
            if token != self._seq:
                return False
            if abort_cb is not None:
                try:
                    if await abort_cb():
                        return False
                except Exception:
                    pass
            remaining = deadline - time.time()
            if remaining <= 0:
                return True
            if status_cb is not None and abs(remaining - last_shown) >= 0.25:
                last_shown = remaining
                try:
                    await status_cb(remaining)
                except Exception:
                    pass
            await asyncio.sleep(min(0.08, remaining))


def load_runtime_config():
    """Load Telegram Web QR login and engine settings from CLI args, .env, and configs/config.json."""
    parser = argparse.ArgumentParser(description="Nikk Chess Engine - Telegram Web QR Edition")
    parser.add_argument("env_file", nargs="?", default=None, help="Optional .env file path")
    parser.add_argument("--env", dest="env_flag", default=None, help="Path to .env file")
    parser.add_argument("--fresh", action="store_true", help="Clear Telegram Web login session to show fresh QR code")
    parser.add_argument("--profile", default=None, help="Browser profile name (allows multiple accounts)")
    parser.add_argument("--bot", default=None, help="Target Telegram bot username (without @)")
    parser.add_argument("--url", default=None, help="Telegram Web URL (default: https://web.telegram.org/a/)")
    parser.add_argument("--no-autoplay", action="store_true", help="Start with arrow hints only (autoplay paused)")
    parser.add_argument("--no-arrows", action="store_true", help="Start with board arrows hidden")
    parser.add_argument("--random-move", action="store_true", help="Enable randomized internal & move delays (1-10s)")
    parser.add_argument("--speed", type=float, default=None, help="Think time in seconds (default: 0.05)")
    args, _ = parser.parse_known_args()

    env_candidate = args.env_flag or args.env_file or ".env"
    if not os.path.exists(env_candidate):
        app_env = os.path.join(get_app_dir(), env_candidate)
        if os.path.exists(app_env):
            env_candidate = app_env
    if os.path.exists(env_candidate):
        load_dotenv(env_candidate)

    file_cfg = {}
    config_candidates = [
        os.path.join(os.getcwd(), "configs", "config.json"),
        os.path.join(get_app_dir(), "configs", "config.json"),
        os.path.join(get_bundle_dir(), "configs", "config.json"),
    ]
    config_path = next((p for p in config_candidates if os.path.exists(p)), config_candidates[0])
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                file_cfg = json.load(f)
        except Exception as e:
            print(f"[!] Warning reading config.json: {e}")

    tg_cfg = file_cfg.get("telegram", {})
    eng_cfg = file_cfg.get("engine_settings", {})
    auto_cfg = file_cfg.get("automove", {})
    vis_cfg = file_cfg.get("visualization", {})

    web_url = args.url or os.getenv("TELEGRAM_WEB_URL") or tg_cfg.get("web_url") or "https://web.telegram.org/a/"
    bot_username = args.bot or os.getenv("BOT_USERNAME") or tg_cfg.get("bot_username") or "gamefactorybot"
    raw_profile = args.profile or os.getenv("DEFAULT_PROFILE") or tg_cfg.get("default_profile") or "default"

    bot_username = bot_username.strip().lstrip("@") or "gamefactorybot"
    profile = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_profile.strip()) or "default"

    cpu_count = os.cpu_count() or 8
    default_threads = min(12, max(4, cpu_count - 2)) if cpu_count > 6 else max(1, cpu_count)
    raw_threads = int(os.getenv("MAX_THREADS") or eng_cfg.get("threads") or default_threads)
    threads = max(1, min(16, raw_threads, cpu_count))
    raw_hash = int(os.getenv("HASH_MB") or eng_cfg.get("hash") or 512)
    hash_mb = max(32, min(1024, raw_hash))

    return {
        "web_url": web_url.strip(),
        "bot_username": bot_username,
        "profile": profile,
        "fresh": bool(args.fresh),
        "threads": threads,
        "hash_mb": hash_mb,
        "multipv": max(1, min(5, int(eng_cfg.get("multipv", 1)))),
        "autoplay": False if args.no_autoplay else bool(auto_cfg.get("enabled", True)),
        "show_arrows": False if args.no_arrows else bool(vis_cfg.get("show_arrows", True)),
        "random_move": True if args.random_move else bool(auto_cfg.get("random_move_enabled", False)),
        "pre_click_delay_ms": max(0, int(auto_cfg.get("pre_click_delay", 20))),
        "post_click_delay_ms": max(0, int(auto_cfg.get("post_click_delay", 20))),
        "think_time": max(0.02, float(args.speed)) if args.speed is not None else float(eng_cfg.get("think_time", 0.90)),
    }


RUNTIME_CONFIG = load_runtime_config()


def find_stockfish():
    app_dir = get_app_dir()
    bundle_dir = get_bundle_dir()
    possible_paths = [
        os.path.join(os.getcwd(), "JAR", "engines", "stockfish.exe"),
        os.path.join(os.getcwd(), "engines", "stockfish.exe"),
        os.path.join(os.getcwd(), "stockfish.exe"),
        os.path.join(app_dir, "JAR", "engines", "stockfish.exe"),
        os.path.join(app_dir, "engines", "stockfish.exe"),
        os.path.join(app_dir, "stockfish.exe"),
        os.path.join(bundle_dir, "JAR", "engines", "stockfish.exe"),
        os.path.join(bundle_dir, "engines", "stockfish.exe"),
        os.path.join(bundle_dir, "stockfish.exe"),
        os.getenv('STOCKFISH_PATH', 'stockfish.exe')
    ]
    for p in possible_paths:
        if os.path.exists(p):
            return p
    return possible_paths[0]


STOCKFISH_PATH = find_stockfish()

try:
    from playwright.async_api import async_playwright
except ImportError:
    print("[!] Playwright is missing.")

# Full Opening Book Database (From JAR Engine)
OPENINGS_DB = {
    "e2e4 c7c5": "Sicilian Defense",
    "e2e4 e7e5 g1f3 b8c6 f1b5": "Ruy Lopez (Spanish Opening)",
    "e2e4 e7e5 g1f3 b8c6 f1c4": "Italian Game",
    "d2d4 d7d5 c2c4": "Queen's Gambit",
    "e2e4 e7e6": "French Defense",
    "e2e4 c7c6": "Caro-Kann Defense",
    "e2e4 d7d5": "Scandinavian Defense",
    "d2d4 g8f6 c2c4 e7e6 g1f3 d7d5": "Queen's Gambit Declined",
    "d2d4 g8f6 c2c4 g7g6": "King's Indian Defense",
    "e2e4 e7e5 g1f3 g8f6": "Petrov's Defense",
    "e2e4 e7e5 g1f3 b8c6 d2d4": "Scotch Game",
    "e2e4 e7e5 b1c3": "Vienna Game",
    "e2e4 e7e5 f2f4": "King's Gambit",
    "d2d4 f7f5": "Dutch Defense",
    "c2c4": "English Opening",
    "g1f3": "Reti Opening",
    "f2f4": "Bird's Opening",
    "g2g3": "Benko Opening",
    "b2b3": "Larsen's Opening"
}

def get_opening_from_moves(board):
    if not board:
        return ""
    moves_uci = [m.uci() for m in board.move_stack]
    move_str = " ".join(moves_uci)
    best_match = ""
    for k, v in OPENINGS_DB.items():
        if move_str.startswith(k):
            if len(k) > len(best_match):
                best_match = k
    if best_match:
        return OPENINGS_DB[best_match]
    return ""

def score_to_cp(score):
    if not score:
        return 0
    white_score = score.white()
    if white_score.is_mate():
        m = white_score.mate()
        if m > 0:
            return 10000 - m * 100
        else:
            return -10000 - m * 100
    else:
        val = white_score.score()
        return val if val is not None else 0

def get_mate_status(score, is_my_turn, my_color):
    if not score:
        return None
    relative = score.relative
    if relative.is_mate():
        mate_moves = relative.mate()
        if is_my_turn:
            if mate_moves > 0:
                return f"MATE IN {mate_moves} (YOU WIN!)"
            else:
                return f"MATE IN {abs(mate_moves)} (YOU LOSE!)"
        else:
            if mate_moves > 0:
                return f"MATE IN {mate_moves} (YOU LOSE!)"
            else:
                return f"MATE IN {abs(mate_moves)} (YOU WIN!)"
    return None

def check_blunder(delta, played_by_white, my_color):
    is_we = (my_color == 'w') if played_by_white else (my_color == 'b')
    if played_by_white:
        if delta < -150:
            return ("blunder", is_we, -delta)
        elif delta < -80:
            return ("mistake", is_we, -delta)
        elif delta < -30:
            return ("inaccuracy", is_we, -delta)
    else:
        if delta > 150:
            return ("blunder", is_we, delta)
        elif delta > 80:
            return ("mistake", is_we, delta)
        elif delta > 30:
            return ("inaccuracy", is_we, delta)
    return (None, is_we, 0)

def format_blunder_message(b_type, is_we, diff):
    if not b_type:
        return "STABLE SOULS", "#00ff55"
    
    diff_p = diff / 100.0
    if is_we:
        if b_type == "blunder":
            return f"💖 BLUNDER! (-{diff_p:.1f} pawns)", "#ff1493"
        elif b_type == "mistake":
            return f"🌸 Mistake (-{diff_p:.1f} pawns)", "#da70d6"
        else:
            return f"✨ Inaccuracy (-{diff_p:.1f} pawns)", "#ff69b4"
    else:
        if b_type == "blunder":
            return f"🪓 Opponent Blunder (+{diff_p:.1f} pawns)", "#00ff55"
        elif b_type == "mistake":
            return f"🩸 Opponent Mistake (+{diff_p:.1f} pawns)", "#88ff00"
        else:
            return f"🦴 Opponent slipped (Inaccuracy)", "#ccff00"


class NikkChessEngine:
    """
    ⚡ NIKK CHESS ENGINE v5.5 - CALIBRATED ELO & DEEPMIND POWER ⚡
    Uses UCI play() for true ELO/Skill calibration and unrestricted MultiPV=1 full-strength search.
    """
    def __init__(self, path, threads=12, hash_mb=512, multipv=1, think_time=0.90):
        self.path = path
        self.engine = None
        self.skill_level = 4050
        self.think_time = float(think_time)
        self.max_depth = 0
        self.threads = int(threads)
        self.hash_mb = int(hash_mb)
        self.multipv = int(multipv)
        self.accuracy_lock = False
        self.target_accuracy = 99.9
        self.lock = asyncio.Lock()
        self.ponder_cache = {}

    async def start(self):
        async with self.lock:
            await self.start_internal()

    async def _apply_skill_config_locked(self):
        if not self.engine:
            return
        available = set(self.engine.options.keys()) if hasattr(self.engine, "options") else set()
        elo = int(self.skill_level)
        opts = {}
        if elo >= 3500:
            if "Skill Level" in available:
                opts["Skill Level"] = 20
            if "UCI_LimitStrength" in available:
                opts["UCI_LimitStrength"] = False
        elif elo >= 1320:
            if "Skill Level" in available:
                opts["Skill Level"] = 20
            if "UCI_LimitStrength" in available:
                opts["UCI_LimitStrength"] = True
            if "UCI_Elo" in available:
                opts["UCI_Elo"] = min(3190, elo)
        else:
            sf_level = max(0, min(4, int((elo - 1000) / 80)))
            if "UCI_LimitStrength" in available:
                opts["UCI_LimitStrength"] = False
            if "Skill Level" in available:
                opts["Skill Level"] = sf_level

        if opts:
            await asyncio.wait_for(self.engine.configure(opts), timeout=5.0)

    async def start_internal(self):
        try:
            print(f"[*] Starting Nikk Engine: {self.path}")
            if not os.path.exists(self.path):
                print(f"[!] ERROR: Engine file not found at {self.path}")
                return

            try:
                popen_kwargs = {}
                if os.name == "nt":
                    popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
                _, self.engine = await asyncio.wait_for(
                    chess.engine.popen_uci(self.path, **popen_kwargs),
                    timeout=10.0,
                )
            except asyncio.TimeoutError:
                print("[!] ERROR: Engine startup timed out!")
                return
            except Exception as e:
                print(f"[!] ERROR: popen_uci failed: {e}")
                return

            available = set(self.engine.options.keys()) if hasattr(self.engine, "options") else set()
            desired = {
                "Threads": self.threads,
                "Hash": self.hash_mb,
                "Move Overhead": 0,
            }
            config_opts = {k: v for k, v in desired.items() if k in available}
            if config_opts:
                try:
                    await asyncio.wait_for(self.engine.configure(config_opts), timeout=8.0)
                except Exception as e:
                    print(f"[!] Engine configure warning: {e}")
                    await self.engine.configure({"Threads": min(4, self.threads), "Hash": min(128, self.hash_mb)})

            await self._apply_skill_config_locked()
            print(f"[🔥] Nikk Engine Ready (Stockfish). Threads: {self.threads}, Hash: {self.hash_mb}MB, ELO: {self.skill_level}")
        except Exception as e:
            print(f"Engine Start Error: {e}")
            self.engine = None

    async def set_skill_level(self, level):
        async with self.lock:
            try:
                self.skill_level = max(1000, min(4050, int(level)))
                self.ponder_cache.clear()
                if self.engine:
                    await self._apply_skill_config_locked()
                print(f"Engine ELO Updated: {self.skill_level}")
                return True
            except Exception as e:
                print(f"Failed to set skill: {e}")
        return False

    async def set_think_time(self, seconds):
        try:
            self.think_time = max(0.02, float(seconds))
            self.ponder_cache.clear()
            print(f"Engine Think Time Updated: {self.think_time}s")
            return True
        except Exception:
            return False

    async def set_max_depth(self, depth):
        try:
            self.max_depth = max(0, int(depth))
            self.ponder_cache.clear()
            print(f"Engine Max Depth Updated: {self.max_depth}")
            return True
        except Exception:
            return False

    async def set_accuracy_lock(self, enabled):
        self.accuracy_lock = bool(enabled)
        print(f"Accuracy Lock Updated: {self.accuracy_lock}")
        return True

    async def set_target_accuracy(self, val):
        try:
            self.target_accuracy = float(val)
            print(f"Target Accuracy Updated: {self.target_accuracy}%")
            return True
        except Exception:
            return False

    async def _restart_engine_locked(self):
        if self.engine:
            try:
                await self.engine.quit()
            except Exception:
                pass
            self.engine = None
        await self.start_internal()

    def _build_limit(self, time_override=None, critical=False):
        time_limit = float(time_override) if time_override is not None else self.think_time
        elo = int(self.skill_level)

        if elo < 1320:
            cap_depth = max(2, min(6, int((elo - 950) / 60)))
            eff_depth = min(cap_depth, self.max_depth) if self.max_depth > 0 else cap_depth
            return chess.engine.Limit(time=min(0.10, time_limit), depth=eff_depth)

        if 3500 <= elo < 4050 and self.max_depth == 0:
            cap_depth = max(11, min(18, 11 + int((elo - 3500) / 75)))
            return chess.engine.Limit(time=max(0.15, time_limit), depth=cap_depth)

        if elo >= 4050 and time_override is None and critical and self.max_depth == 0:
            time_limit = min(max(time_limit * 1.4, time_limit + 0.35), 3.0)

        limit_args = {"time": time_limit}
        if self.max_depth > 0:
            limit_args["depth"] = self.max_depth
        return chess.engine.Limit(**limit_args)

    async def _play_locked(self, board, limit, root_moves=None):
        play_kwargs = {"info": chess.engine.INFO_ALL}
        if root_moves is not None:
            play_kwargs["root_moves"] = root_moves

        for attempt in range(2):
            if not self.engine:
                await self.start_internal()
            if not self.engine:
                return {"move": "ERROR: Engine failed to start", "score": None, "depth": 0}
            try:
                timeout_s = max(5.0, float(limit.time or 0.5) + 5.0)
                play_res = await asyncio.wait_for(
                    self.engine.play(board, limit, **play_kwargs),
                    timeout=timeout_s,
                )
                move = play_res.move.uci() if play_res and play_res.move else None
                info = play_res.info if play_res and play_res.info else {}
                return {
                    "move": move,
                    "score": info.get("score"),
                    "depth": info.get("depth", 0),
                }
            except (asyncio.TimeoutError, chess.engine.EngineTerminatedError, chess.engine.EngineError) as e:
                print(f"[!] Engine recovery ({type(e).__name__}) on attempt {attempt + 1}/2...")
                await self._restart_engine_locked()
            except Exception as e:
                print(f"Engine Play Error: {e}")
                await self._restart_engine_locked()

        return {"move": "ERROR: Engine Timeout", "score": None, "depth": 0}

    async def get_best_move(self, fen, exclude_moves=None, time_override=None, critical=False):
        try:
            board = chess.Board(fen)
        except ValueError as e:
            print(f"FEN Error: {e} -> FEN: {fen}")
            return {"move": "ERROR: Invalid Position", "score": None, "depth": 0}

        if board.is_game_over():
            return {"move": None, "score": None, "depth": 0}

        excluded = set(exclude_moves or [])
        legal_moves = [m for m in board.legal_moves if m.uci() not in excluded]
        if not legal_moves:
            legal_moves = list(board.legal_moves)
            excluded = set()
        if not legal_moves:
            return {"move": None, "score": None, "depth": 0}

        if len(legal_moves) == 1:
            return {"move": legal_moves[0].uci(), "score": None, "depth": 1}

        if self.skill_level >= 1600:
            for m in legal_moves:
                board.push(m)
                if board.is_checkmate():
                    board.pop()
                    return {"move": m.uci(), "score": chess.engine.PovScore(chess.engine.Mate(1), board.turn), "depth": 1}
                board.pop()

        if not excluded and time_override is None and fen in self.ponder_cache:
            return self.ponder_cache[fen]

        async with self.lock:
            limit = self._build_limit(time_override=time_override, critical=critical)
            res = await self._play_locked(board, limit, root_moves=legal_moves if excluded else None)
            if res.get("move") and not str(res["move"]).startswith("ERROR:") and not excluded:
                if len(self.ponder_cache) >= 2000:
                    self.ponder_cache.clear()
                self.ponder_cache[fen] = res
            return res

    async def ponder_opponent_turn(self, fen, check_board_changed=None):
        """Evaluate opponent position and pre-cache deep replies to top candidate opponent moves."""
        try:
            board = chess.Board(fen)
        except ValueError:
            return {"move": None, "score": None, "depth": 0}
        if board.is_game_over():
            return {"move": None, "score": None, "depth": 0}

        async with self.lock:
            if not self.engine:
                await self.start_internal()
            if not self.engine:
                return {"move": None, "score": None, "depth": 0}

            candidate_moves = []
            opp_res = {"move": None, "score": None, "depth": 0}
            try:
                infos = await asyncio.wait_for(
                    self.engine.analyse(board, chess.engine.Limit(time=0.08), multipv=2),
                    timeout=4.0,
                )
                if isinstance(infos, dict):
                    infos = [infos]
                if infos:
                    top_info = infos[0]
                    top_pv = top_info.get("pv") or []
                    opp_res = {
                        "move": top_pv[0].uci() if top_pv else None,
                        "score": top_info.get("score"),
                        "depth": top_info.get("depth", 0),
                    }
                    for info in infos:
                        pv = info.get("pv") or []
                        if pv:
                            uci = pv[0].uci()
                            if uci not in candidate_moves:
                                candidate_moves.append(uci)
            except Exception:
                opp_res = await self._play_locked(board, chess.engine.Limit(time=0.07))
                if opp_res.get("move") and not str(opp_res["move"]).startswith("ERROR:"):
                    candidate_moves.append(opp_res["move"])

            if self.skill_level >= 3200 and candidate_moves:
                ponder_time = max(1.00, self.think_time) if self.skill_level >= 4050 else max(0.50, self.think_time)
                for opp_move in candidate_moves:
                    if check_board_changed and await check_board_changed():
                        break
                    try:
                        pred_board = board.copy()
                        pred_board.push_uci(opp_move)
                        if not pred_board.is_game_over():
                            pred_fen = pred_board.fen()
                            if pred_fen not in self.ponder_cache:
                                pred_limit = self._build_limit(time_override=ponder_time)
                                pred_res = await self._play_locked(pred_board, pred_limit)
                                if pred_res.get("move") and not str(pred_res["move"]).startswith("ERROR:"):
                                    if len(self.ponder_cache) >= 2000:
                                        self.ponder_cache.clear()
                                    self.ponder_cache[pred_fen] = pred_res
                    except Exception:
                        pass
            return opp_res

    async def close(self):
        async with self.lock:
            if self.engine:
                try:
                    await self.engine.quit()
                except Exception:
                    pass
                self.engine = None


PARSER_JS = r'''
() => {
    const UNICODE_MAP = {
        '\u2654': 'K', '\u2655': 'Q', '\u2656': 'R', '\u2657': 'B', '\u2658': 'N', '\u2659': 'P',
        '\u265a': 'k', '\u265b': 'q', '\u265c': 'r', '\u265d': 'b', '\u265e': 'n', '\u265f': 'p'
    };

    const isVisibleEl = (el, minSize = 6) => {
        if (!el || el.closest('#nikk-ui')) return false;
        const st = window.getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden') return false;
        const op = parseFloat(st.opacity || '1');
        if (op < 0.25) return false;
        const r = el.getBoundingClientRect();
        return r.width > minSize && r.height > minSize;
    };

    const hasNikkUi = !!document.getElementById('nikk-ui');
    const isTelegramTopShell = (window === window.top && location.hostname.includes('telegram.org'));
    const setActiveNikkBoard = (el, boxArr) => {
        try {
            document.querySelectorAll('[data-nikk-board="1"]').forEach(prev => {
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
    };

    const cachedGfPieces = Array.from(document.getElementsByClassName('boardPiece'));

    // Dedicated GameFactory (.boardPiece) fast-path matching proven pre-regression behavior 1:1
    const tryParseGameFactoryBoard = () => {
        if (cachedGfPieces.length < 2) return null;
        const isVisiblePiece = (el) => {
            if (!el || (hasNikkUi && el.closest('#nikk-ui'))) return false;
            const st = window.getComputedStyle(el);
            if (st.display === 'none' || st.visibility === 'hidden') return false;
            const op = parseFloat(st.opacity || '1');
            if (op < 0.25) return false;
            const r = el.getBoundingClientRect();
            return r.width > 6 && r.height > 6;
        };

        const rawGf = cachedGfPieces
            .filter(el => isVisiblePiece(el) && !el.closest('.boardPromotionPopupOverlay, .boardPromotionPopupPanel'));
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
                for (let step = 0; step < depthSteps && cur; step++) cur = cur.parentElement;
                if (isValidGfBox(cur)) {
                    counts.set(cur, (counts.get(cur) || 0) + 1);
                }
            }
            let best = null, bestCount = 1, bestArea = Infinity;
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

        const allGfCells = Array.from(document.querySelectorAll('.boardCellWhite, .boardCellBlack')).filter(isVisiblePiece);
        let board = null;
        if (allGfCells.length === 64) {
            const cf = allGfCells[0].closest('.boardField');
            if (cf && isValidGfBox(cf) && rawGf.some(p => cf.contains(p))) {
                board = cf;
            }
        }
        if (!board) {
            board = pickGfParent(0) || pickGfParent(1) || rawGf[0].parentElement;
        }
        if (!board || !isValidGfBox(board)) return null;
        const outerRect = board.getBoundingClientRect();
        if (!outerRect || outerRect.width < 40 || outerRect.height < 40) return null;
        const pieces = rawGf.filter(p => board.contains(p));
        if (pieces.length < 2) return null;

        // Lock geometry to GameFactory's explicit 64 square cells whenever rendered
        let rect = {
            left: outerRect.left,
            top: outerRect.top,
            right: outerRect.right,
            bottom: outerRect.bottom,
            width: outerRect.width,
            height: outerRect.height,
        };
        const searchRoot = board.closest('.boardField, .board') || board.parentElement || board;
        const cellEls = (allGfCells.length === 64 && searchRoot.contains(allGfCells[0]))
            ? allGfCells
            : Array.from(searchRoot.querySelectorAll('.boardCellWhite, .boardCellBlack')).filter(isVisiblePiece);
        if (cellEls.length === 64) {
            let minL = Infinity, minT = Infinity, maxR = -Infinity, maxB = -Infinity;
            for (const c of cellEls) {
                const cr = c.getBoundingClientRect();
                minL = Math.min(minL, cr.left);
                minT = Math.min(minT, cr.top);
                maxR = Math.max(maxR, cr.right);
                maxB = Math.max(maxB, cr.bottom);
            }
            const cw = maxR - minL, ch = maxB - minT;
            if (cw >= 80 && ch >= 80 && Math.abs(cw - ch) <= cw * 0.25) {
                rect = { left: minL, top: minT, right: maxR, bottom: maxB, width: cw, height: ch };
            }
        }

        let gfBoxArr = null;
        if (
            Math.abs(rect.left - outerRect.left) > 1 ||
            Math.abs(rect.top - outerRect.top) > 1 ||
            Math.abs(rect.width - outerRect.width) > 1 ||
            Math.abs(rect.height - outerRect.height) > 1
        ) {
            gfBoxArr = [
                ((rect.left - outerRect.left) / outerRect.width).toFixed(5),
                ((rect.top - outerRect.top) / outerRect.height).toFixed(5),
                (rect.width / outerRect.width).toFixed(5),
                (rect.height / outerRect.height).toFixed(5),
            ];
        }
        const gfDebugRect = `${Math.round(rect.width)}x${Math.round(rect.height)}@${Math.round(rect.left)},${Math.round(rect.top)}/outer=${Math.round(outerRect.width)}x${Math.round(outerRect.height)}/cells=${cellEls.length}`;

        const sqSize = rect.width / 8;
        const sqHeight = rect.height / 8;
        let grid = Array(8).fill(null).map(() => Array(8).fill(null));
        let validPieces = 0, isAnimating = false, collisionDetected = false;

        const bgPositions = new Set();
        let hasNonDefaultBgPos = false;
        pieces.forEach(el => {
            const bp = (window.getComputedStyle(el).backgroundPosition || el.style.backgroundPosition || '').trim().toLowerCase();
            if (bp) bgPositions.add(bp);
            if (bp && bp !== '0% 0%' && bp !== '0px 0px' && bp !== '50% 50%' && bp !== 'center' && bp !== 'left top' && bp !== 'top left') {
                hasNonDefaultBgPos = true;
            }
        });
        const isSpriteSheet = hasNonDefaultBgPos && bgPositions.size >= 2;

        pieces.forEach(p => {
            const st = window.getComputedStyle(p);
            // GameFactory sets z-index: 99 on captured pieces fading out and 101 while sliding
            if (st.zIndex === '99') return;
            if (st.zIndex === '101') isAnimating = true;
            const bgPos = p.style.backgroundPosition || st.backgroundPosition || '';
            const className = typeof p.className === 'string' ? p.className : (p.getAttribute('class') || '');
            const pr = p.getBoundingClientRect();
            const pcx = pr.left + pr.width / 2;
            const pcy = pr.top + pr.height / 2;

            if (pcx < rect.left - 2 || pcx > rect.right + 2 || pcy < rect.top - 2 || pcy > rect.bottom + 2) return;

            const fxRel = (pcx - rect.left) / sqSize;
            const fyRel = (pcy - rect.top) / sqHeight;
            const x = Math.floor(fxRel);
            const y = Math.floor(fyRel);
            if (x < 0 || x >= 8 || y < 0 || y >= 8) return;
            if (Math.abs((fxRel - x) - 0.5) > 0.44 || Math.abs((fyRel - y) - 0.5) > 0.44) {
                isAnimating = true;
            }

            let char = '', isWhite = false;
            const classMatch = className.match(/(?:^|[\s_-]|piece-)([wb])([kqrbnp])(?=$|[\s_-]|\d)/i);
            if (classMatch) {
                isWhite = (classMatch[1].toLowerCase() === 'w');
                char = classMatch[2].toLowerCase();
            } else {
                const parseBgHint = (hintStr) => {
                    const attrCode = hintStr.match(/(?:^|[\/_-])([wb])([kqrbnp])(?:\.|[\/_-]|$)/i);
                    if (attrCode) {
                        isWhite = (attrCode[1].toLowerCase() === 'w');
                        char = attrCode[2].toLowerCase();
                        return true;
                    }
                    const wordColor = (className + ' ' + hintStr).toLowerCase();
                    const wordPiece = wordColor.match(/\b(king|queen|rook|bishop|knight|pawn)\b/);
                    if (wordPiece && (wordColor.includes('white') || wordColor.includes('black'))) {
                        isWhite = wordColor.includes('white');
                        const map = { king: 'k', queen: 'q', rook: 'r', bishop: 'b', knight: 'n', pawn: 'p' };
                        char = map[wordPiece[1]] || '';
                        return Boolean(char);
                    }
                    return false;
                };
                const parseBgPos = (posStr) => {
                    const posMatch = posStr.match(/(-?\d+(?:\.\d+)?)(?:%|px)?(?:\s+(-?\d+(?:\.\d+)?)(?:%|px)?)?/);
                    if (!posMatch) return false;
                    const px = Math.abs(parseFloat(posMatch[1]));
                    const py = posMatch[2] !== undefined ? Math.abs(parseFloat(posMatch[2])) : 0;
                    if (px < 10 || (px > 0 && px < 15)) char = 'k';
                    else if (px >= 15 && px < 30) char = 'q';
                    else if (px >= 30 && px < 50) char = 'r';
                    else if (px >= 50 && px < 70) char = 'b';
                    else if (px >= 70 && px < 88) char = 'n';
                    else char = 'p';
                    if (py < 20) isWhite = true;
                    return true;
                };
                const domAttrHint = (p.getAttribute('data-piece') || p.getAttribute('alt') || p.getAttribute('src') || '').toLowerCase();
                const bgImgHint = (st.backgroundImage || '').toLowerCase();
                if (!parseBgHint(domAttrHint)) {
                    if (isSpriteSheet) {
                        if (!parseBgPos(bgPos)) parseBgHint(bgImgHint);
                    } else if (!parseBgHint(bgImgHint)) {
                        if (bgPos && bgPos !== '0% 0%' && bgPos !== '0px 0px' && bgPos !== '50% 50%') {
                            parseBgPos(bgPos);
                        }
                    }
                }
            }

            if (char) {
                if (isWhite) char = char.toUpperCase();
                if (grid[y][x] !== null) collisionDetected = true;
                grid[y][x] = char;
                validPieces++;
            }
        });

        if (validPieces < 2) return null;

        let whiteYSum = 0, whiteCount = 0, blackYSum = 0, blackCount = 0;
        for (let y = 0; y < 8; y++) {
            for (let x = 0; x < 8; x++) {
                const p = grid[y][x];
                if (p) {
                    if (p === p.toUpperCase()) { whiteYSum += y; whiteCount++; }
                    else { blackYSum += y; blackCount++; }
                }
            }
        }
        if (window.nikkManualSide) {
            window.nikkLockedFlipped = window.nikkIsFlipped;
        } else if (window.nikkLockedFlipped !== undefined) {
            window.nikkIsFlipped = window.nikkLockedFlipped;
        } else if (whiteCount > 0 && blackCount > 0) {
            const whiteAvgY = whiteYSum / whiteCount;
            const blackAvgY = blackYSum / blackCount;
            const flipped = (whiteAvgY < blackAvgY);
            window.nikkIsFlipped = flipped;
            if (validPieces >= 12 || Math.abs(whiteAvgY - blackAvgY) >= 1.5) {
                window.nikkLockedFlipped = flipped;
            }
        }

        const isFlipped = window.nikkIsFlipped || false;
        const myColor = isFlipped ? 'b' : 'w';
        const boardCenterY = rect.top + rect.height / 2;
        let isMyTurn = false, turnDetected = false;

        const boardActive = document.querySelector('.board-active, .turn-white, .turn-black, [data-turn="w"], [data-turn="b"]');
        if (boardActive) {
            const dt = (boardActive.getAttribute('data-turn') || '').toLowerCase();
            const turnClass = (typeof boardActive.className === 'string' ? boardActive.className : '').toLowerCase();
            const currentTurn = dt === 'w' || dt === 'b' ? dt : (turnClass.includes('white') ? 'w' : (turnClass.includes('black') ? 'b' : ''));
            if (currentTurn) {
                isMyTurn = (currentTurn === myColor);
                turnDetected = true;
            }
        }
        let gfGameOver = false;
        if (!turnDetected) {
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
                    isMyTurn = ((pr.top + pr.height / 2) > boardCenterY);
                    turnDetected = true;
                } else {
                    const playerInfos = document.querySelectorAll('.player-info');
                    if (playerInfos.length >= 2) {
                        const resultRow = document.querySelector('.result-row td.result');
                        const hasVisibleResultText = Array.from(document.querySelectorAll('.result-row, [class*="result"], button, [role="button"]')).some(el => {
                            if (!isVisiblePiece(el)) return false;
                            const txt = (el.innerText || el.textContent || '').trim().toLowerCase();
                            return txt.includes('no result') || txt.includes('whites win') || txt.includes('blacks win') || txt.includes('canceled') || txt === 'rematch' || (txt === 'draw' && el.tagName !== 'BUTTON');
                        });
                        if ((resultRow && isVisiblePiece(resultRow)) || hasVisibleResultText) {
                            gfGameOver = true;
                            isMyTurn = false;
                            turnDetected = true;
                        }
                    }
                }
            }
        }
        if (!turnDetected) {
            const strictSelectors = ['.player-active', '.active-player', '.timer-active', '.turn-active', '.is-active'];
            const isNearBoard = (r) => (r.right >= rect.left - 80 && r.left <= rect.right + 360) && (r.bottom >= rect.top - 180 && r.top <= rect.bottom + 180);
            let activePlayer = null;
            for (const sel of strictSelectors) {
                for (const el of document.querySelectorAll(sel)) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 10 && r.width < 500 && r.height > 10 && r.height < 250 && isNearBoard(r)) {
                        const cls = (typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '')).toLowerCase();
                        if (sel !== '.is-active' || /player|timer|clock|turn|side/.test(cls)) {
                            if (!el.closest('#nikk-ui') && !board.contains(el)) {
                                activePlayer = el;
                                break;
                            }
                        }
                    }
                }
                if (activePlayer) break;
            }
            if (activePlayer) {
                const pr = activePlayer.getBoundingClientRect();
                isMyTurn = ((pr.top + pr.height / 2) > boardCenterY);
                turnDetected = true;
            } else {
                isMyTurn = window.nikkForceMyTurn !== undefined ? window.nikkForceMyTurn : true;
            }
        }

        const promoEl = document.querySelector('.boardPromotionPopupPanel, [class*="promotion"], [class*="Promotion"]');
        const hasPromoPopup = !!(promoEl && promoEl.offsetParent !== null && promoEl.getBoundingClientRect().width > 10);
        const turn = isMyTurn ? myColor : (myColor === 'w' ? 'b' : 'w');

        let fenRows = [], whiteKing = false, blackKing = false;
        for (let rank = 0; rank < 8; rank++) {
            let row = "", empty = 0;
            for (let file = 0; file < 8; file++) {
                const y = isFlipped ? 7 - rank : rank;
                const x = isFlipped ? 7 - file : file;
                const p = grid[y][x];
                if (p) {
                    if (empty) { row += empty; empty = 0; }
                    row += p;
                    if (p === 'K') whiteKing = true;
                    if (p === 'k') blackKing = true;
                } else { empty++; }
            }
            if (empty) row += empty;
            fenRows.push(row);
        }
        const fenPlacement = fenRows.join('/');
        if (fenPlacement === 'rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR' && !window.nikkManualSide) {
            window.nikkLockedFlipped = isFlipped;
        }
        if (!whiteKing || !blackKing) return { error: "Missing Kings", piecesCount: pieces.length, myColor, isAnimating };
        setActiveNikkBoard(board, gfBoxArr);
        return {
            fen: fenPlacement + ` ${turn} - - 0 1`,
            isFlipped,
            isMyTurn,
            turnDetected,
            myColor,
            piecesCount: validPieces,
            isAnimating: isAnimating || collisionDetected,
            hasPromoPopup,
            gameOver: gfGameOver,
            boardType: 'gamefactory',
            debugRect: gfDebugRect,
        };
    };

    const gfResult = tryParseGameFactoryBoard();
    if (gfResult) return gfResult;

    const collectElements = (selector) => {
        const out = [];
        try {
            const list = document.querySelectorAll(selector);
            for (let i = 0; i < list.length; i++) {
                const el = list[i];
                if (!hasNikkUi || !el.closest('#nikk-ui')) out.push(el);
            }
        } catch (_) {}
        if (out.length < 2 && !isTelegramTopShell) {
            try {
                // Only inspect shadow roots when standard query found nothing and page defines custom elements
                const customHosts = document.querySelectorAll('chess-board, wc-chess-board, cg-board, [data-chess-board]');
                for (const host of customHosts) {
                    if (host.shadowRoot) {
                        for (const el of host.shadowRoot.querySelectorAll(selector)) {
                            out.push(el);
                        }
                    }
                }
            } catch (_) {}
        }
        return out;
    };

    // 1. Check for Telegram Inline Keyboard 8x8 chess grid (message button chess bots)
    const tryParseInlineBotBoard = () => {
        const containers = Array.from(document.getElementsByClassName('reply-markup'))
            .concat(Array.from(document.getElementsByClassName('inline-buttons')))
            .reverse();
        for (const cont of containers) {
            if (!isVisibleEl(cont, 40)) continue;
            const rowCands = Array.from(cont.querySelectorAll('.reply-markup-row, .inline-buttons-row, [class*="row"]'));
            const rowSource = rowCands.length >= 8 ? rowCands : Array.from(cont.children);
            const rows = rowSource.filter(row => {
                const btns = Array.from(row.querySelectorAll('button, a, [role="button"]')).filter(b => isVisibleEl(b, 8));
                return btns.length === 8;
            });
            if (rows.length < 8) continue;

            // Evaluate sliding window of 8 consecutive 8-button rows
            for (let start = 0; start <= rows.length - 8; start++) {
                const slice = rows.slice(start, start + 8);
                let grid = Array(8).fill(null).map(() => Array(8).fill(null));
                let whiteKing = false, blackKing = false, count = 0;
                let minL = Infinity, minT = Infinity, maxR = -Infinity, maxB = -Infinity;

                for (let y = 0; y < 8; y++) {
                    const btns = Array.from(slice[y].querySelectorAll('button, a, [role="button"]')).filter(b => isVisibleEl(b, 8));
                    for (let x = 0; x < 8; x++) {
                        const br = btns[x].getBoundingClientRect();
                        minL = Math.min(minL, br.left); minT = Math.min(minT, br.top);
                        maxR = Math.max(maxR, br.right); maxB = Math.max(maxB, br.bottom);
                        const txt = (btns[x].innerText || btns[x].textContent || '').trim();
                        for (const ch of txt) {
                            if (UNICODE_MAP[ch]) {
                                const p = UNICODE_MAP[ch];
                                grid[y][x] = p;
                                if (p === 'K') whiteKing = true;
                                if (p === 'k') blackKing = true;
                                count++;
                                break;
                            }
                        }
                    }
                }
                if (count >= 4 && whiteKing && blackKing && (maxR - minL) >= 80 && (maxB - minT) >= 80) {
                    let inlineBoxArr = null;
                    const cr = cont.getBoundingClientRect();
                    if (cr.width > 0 && cr.height > 0) {
                        inlineBoxArr = [
                            ((minL - cr.left) / cr.width).toFixed(5),
                            ((minT - cr.top) / cr.height).toFixed(5),
                            ((maxR - minL) / cr.width).toFixed(5),
                            ((maxB - minT) / cr.height).toFixed(5)
                        ];
                    }
                    setActiveNikkBoard(cont, inlineBoxArr);
                    let wY = 0, wC = 0, bY = 0, bC = 0;
                    for (let y = 0; y < 8; y++) {
                        for (let x = 0; x < 8; x++) {
                            const p = grid[y][x];
                            if (p) {
                                if (p === p.toUpperCase()) { wY += y; wC++; } else { bY += y; bC++; }
                            }
                        }
                    }
                    let flipped = false;
                    if (window.nikkManualSide) {
                        flipped = Boolean(window.nikkIsFlipped);
                    } else if (window.nikkLockedFlipped !== undefined) {
                        flipped = window.nikkLockedFlipped;
                    } else if (wC > 0 && bC > 0) {
                        flipped = (wY / wC) < (bY / bC);
                        window.nikkLockedFlipped = flipped;
                    }
                    window.nikkIsFlipped = flipped;
                    const myColor = flipped ? 'b' : 'w';
                    const msgEl = cont.closest('.message, .bubble, .Message, [data-message-id]') || cont.parentElement;
                    const msgTxt = ((msgEl && msgEl.innerText) || '').toLowerCase();
                    let turn = myColor, turnDetected = false, isMyTurn = true;
                    if (/\bwhite('s|s)?\s+turn|\bwhite\s+to\s+move/.test(msgTxt)) { turn = 'w'; isMyTurn = (myColor === 'w'); turnDetected = true; }
                    else if (/\bblack('s|s)?\s+turn|\bblack\s+to\s+move/.test(msgTxt)) { turn = 'b'; isMyTurn = (myColor === 'b'); turnDetected = true; }
                    else if (/\byour\s+turn\b/.test(msgTxt)) { turn = myColor; isMyTurn = true; turnDetected = true; }
                    else if (/\bopponent('s|s)?\s+turn\b/.test(msgTxt)) { turn = myColor === 'w' ? 'b' : 'w'; isMyTurn = false; turnDetected = true; }

                    let fenRows = [];
                    for (let rank = 0; rank < 8; rank++) {
                        let row = '', empty = 0;
                        for (let file = 0; file < 8; file++) {
                            const y = flipped ? 7 - rank : rank;
                            const x = flipped ? 7 - file : file;
                            const p = grid[y][x];
                            if (p) { if (empty) { row += empty; empty = 0; } row += p; } else { empty++; }
                        }
                        if (empty) row += empty;
                        fenRows.push(row);
                    }
                    return {
                        fen: fenRows.join('/') + ` ${turn} - - 0 1`,
                        isFlipped: flipped,
                        isMyTurn,
                        turnDetected,
                        myColor,
                        piecesCount: count,
                        isAnimating: false,
                        hasPromoPopup: false,
                        boardType: 'inline'
                    };
                }
            }
        }
        return null;
    };

    let rawPieces = cachedGfPieces.filter(el => isVisibleEl(el));
    if (rawPieces.length < 2) {
        let cands = Array.from(document.getElementsByTagName('piece'));
        if (cands.length < 2) {
            const pieceSel = isTelegramTopShell
                ? '[data-piece], [data-role][data-color]'
                : 'piece, [data-piece], [data-role][data-color], [class*="piece"]';
            cands = collectElements(pieceSel);
        }
        cands = cands.filter(el => isVisibleEl(el) && !el.closest('svg'));
        rawPieces = cands.filter(el => {
            if (el.querySelector && el.querySelector('.boardPiece, piece, [data-piece], img')) return false;
            return true;
        });
    }
    if (!isTelegramTopShell) {
        if (rawPieces.length < 2) {
            rawPieces = collectElements('img').filter(el => {
                const hint = ((el.getAttribute('src') || '') + ' ' + (el.getAttribute('alt') || '') + ' ' + (el.getAttribute('data-piece') || '') + ' ' + (el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '')).toLowerCase();
                if (!/piece|chess|king|queen|rook|bishop|knight|pawn|(?:^|[\s\/_-])[wb][kqrbnp](?=$|\.|\s|[\/_-])/.test(hint)) return false;
                return isVisibleEl(el);
            });
        }
        if (rawPieces.length < 2) {
            rawPieces = collectElements('svg').filter(el => {
                const cls = (el.getAttribute('class') || '').toLowerCase();
                const dp = (el.getAttribute('data-piece') || el.getAttribute('aria-label') || '').toLowerCase();
                const sqParent = el.parentElement && (el.parentElement.hasAttribute('data-square') || /square/.test((el.parentElement.getAttribute('class') || '').toLowerCase()));
                if (!(cls.includes('piece') || Boolean(dp) || Boolean(sqParent) || Boolean(el.querySelector('use')))) return false;
                return isVisibleEl(el);
            });
        }
        if (rawPieces.length < 2) {
            rawPieces = collectElements('div, span, td, button').filter(el => {
                if (el.children.length > 0) return false;
                const txt = (el.textContent || '').trim();
                if (txt.length === 1 && UNICODE_MAP[txt]) return isVisibleEl(el);
                if (txt.length > 0) return false;
                const st = window.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') < 0.25) return false;
                const img = (st.backgroundImage || st.maskImage || st.webkitMaskImage || '').toLowerCase();
                if (!img || img === 'none') return false;
                if (!(img.includes('piece') || img.includes('chess') || /(?:^|[\/_-])[wb][kqrbnp]\./.test(img))) return false;
                const r = el.getBoundingClientRect();
                return r.width > 6 && r.height > 6;
            });
        }
    }

    if (!isTelegramTopShell && document.querySelector('.boardField') && document.querySelectorAll('.boardCellWhite, .boardCellBlack').length === 64) {
        return null;
    }

    if (rawPieces.length < 2) {
        return tryParseInlineBotBoard();
    }

    // Locate the true 8x8 board container: check 0..4 ancestor wrappers (covers grid/table/square-wrapped React/Vue boards)
    const isValidBoardBox = (el) => {
        if (!el || el === document.body || el === document.documentElement) return false;
        if (el.classList && (el.classList.contains('chess') || el.classList.contains('central-panel') || el.classList.contains('board-container'))) return false;
        const r = el.getBoundingClientRect();
        if (r.width >= window.innerWidth * 0.94 && r.height >= window.innerHeight * 0.92 && !(el.className && /board/i.test(String(el.className)))) return false;
        return r.width >= 80 && r.height >= 80 && Math.abs(r.width - r.height) <= r.width * 0.42;
    };
    const pickBestParent = (depthSteps) => {
        const counts = new Map();
        for (const p of rawPieces) {
            let cur = p.parentElement;
            for (let step = 0; step < depthSteps && cur; step++) cur = cur.parentElement;
            if (isValidBoardBox(cur)) {
                counts.set(cur, (counts.get(cur) || 0) + 1);
            }
        }
        let best = null, bestCount = 1, bestArea = Infinity;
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

    let board = pickBestParent(0) || pickBestParent(1) || pickBestParent(2) || pickBestParent(3) || pickBestParent(4) || rawPieces[0].parentElement;
    if (!board) return tryParseInlineBotBoard();

    const outerRect = board.getBoundingClientRect();
    if (!outerRect || outerRect.width < 40 || outerRect.height < 40) return tryParseInlineBotBoard();

    // Only snap to inner 64 square tiles when board wrapper has visible padding/border asymmetry (e.g. rank/file coordinate frame)
    let rect = { left: outerRect.left, top: outerRect.top, right: outerRect.right, bottom: outerRect.bottom, width: outerRect.width, height: outerRect.height };
    const squareCands = Array.from(board.querySelectorAll('[data-square], [data-coord], [data-pos], [class*="square-"], .square, td'))
        .filter(sq => {
            const sr = sq.getBoundingClientRect();
            return sr.width >= 10 && sr.height >= 10 && Math.abs(sr.width - sr.height) <= sr.width * 0.35 && sr.width <= outerRect.width * 0.25;
        });
    if (squareCands.length === 64) {
        let minL = Infinity, minT = Infinity, maxR = -Infinity, maxB = -Infinity;
        for (const sq of squareCands) {
            const sr = sq.getBoundingClientRect();
            minL = Math.min(minL, sr.left); minT = Math.min(minT, sr.top);
            maxR = Math.max(maxR, sr.right); maxB = Math.max(maxB, sr.bottom);
        }
        const sw = maxR - minL, sh = maxB - minT;
        if (sw >= 80 && sh >= 80 && Math.abs(sw - sh) <= sw * 0.25 && (outerRect.width - sw > 6 || outerRect.height - sh > 6)) {
            rect = { left: minL, top: minT, right: maxR, bottom: maxB, width: sw, height: sh };
        }
    }

    const pieces = rawPieces.filter(p => board.contains(p));
    if (pieces.length < 2) return tryParseInlineBotBoard();

    let domBoxArr = null;
    if (rect.left !== outerRect.left || rect.top !== outerRect.top || rect.width !== outerRect.width || rect.height !== outerRect.height) {
        domBoxArr = [
            ((rect.left - outerRect.left) / outerRect.width).toFixed(5),
            ((rect.top - outerRect.top) / outerRect.height).toFixed(5),
            (rect.width / outerRect.width).toFixed(5),
            (rect.height / outerRect.height).toFixed(5)
        ];
    }

    const sqSize = rect.width / 8;
    const sqHeight = rect.height / 8;
    let grid = Array(8).fill(null).map(() => Array(8).fill(null));
    let validPieces = 0;
    let isAnimating = false;
    let collisionDetected = false;

    const bgPositions = new Set();
    let hasNonDefaultBgPos = false;
    pieces.forEach(el => {
        const bp = (window.getComputedStyle(el).backgroundPosition || el.style.backgroundPosition || '').trim().toLowerCase();
        if (bp) bgPositions.add(bp);
        if (bp && bp !== '0% 0%' && bp !== '0px 0px' && bp !== '50% 50%' && bp !== 'center' && bp !== 'left top' && bp !== 'top left') {
            hasNonDefaultBgPos = true;
        }
    });
    const isSpriteSheet = hasNonDefaultBgPos && bgPositions.size >= 2;

    pieces.forEach(p => {
        const st = window.getComputedStyle(p);
        const bgPos = p.style.backgroundPosition || st.backgroundPosition || '';
        const className = typeof p.className === 'string' ? p.className : (p.getAttribute('class') || '');
        const pr = p.getBoundingClientRect();
        const pcx = pr.left + pr.width / 2;
        const pcy = pr.top + pr.height / 2;

        // Exclude elements rendered outside the 8x8 board (e.g. captured trays)
        if (pcx < rect.left - 3 || pcx > rect.right + 3 || pcy < rect.top - 3 || pcy > rect.bottom + 3) {
            return;
        }

        const fxRel = (pcx - rect.left) / sqSize;
        const fyRel = (pcy - rect.top) / sqHeight;
        const x = Math.floor(Math.max(0, Math.min(7.999, fxRel)));
        const y = Math.floor(Math.max(0, Math.min(7.999, fyRel)));

        if (x < 0 || x >= 8 || y < 0 || y >= 8) return;
        if (Math.abs((fxRel - x) - 0.5) > 0.44 || Math.abs((fyRel - y) - 0.5) > 0.44) {
            isAnimating = true;
        }

        let char = '';
        let isWhite = false;

        // 0. Direct Unicode chess character inside square/element
        const ownTxt = (p.textContent || '').trim();
        if (ownTxt.length === 1 && UNICODE_MAP[ownTxt]) {
            const sym = UNICODE_MAP[ownTxt];
            isWhite = sym === sym.toUpperCase();
            char = sym.toLowerCase();
        }

        const useEl = !char && p.querySelector ? p.querySelector('use') : null;
        const useHref = useEl ? (useEl.getAttribute('href') || useEl.getAttribute('xlink:href') || '') : '';
        const dataRole = (p.getAttribute('data-role') || p.getAttribute('data-type') || '').toLowerCase();
        const dataColor = (p.getAttribute('data-color') || p.getAttribute('data-side') || '').toLowerCase();
        const combinedHint = [
            className,
            p.getAttribute('data-piece') || '',
            dataRole && dataColor ? `${dataColor}-${dataRole}` : `${dataColor} ${dataRole}`,
            p.getAttribute('alt') || '',
            p.getAttribute('aria-label') || '',
            p.getAttribute('title') || '',
            p.getAttribute('src') || '',
            useHref,
        ].join(' ');

        const classMatch = !char ? combinedHint.match(/(?:^|[\s_-]|piece-|#)([wb])([kqrbnp])(?=$|[\s_-]|\d|\.)/i) : null;
        if (classMatch) {
            isWhite = (classMatch[1].toLowerCase() === 'w');
            char = classMatch[2].toLowerCase();
        } else if (!char) {
            const parseBgHint = (hintStr) => {
                const full = (combinedHint + ' ' + hintStr).trim();
                const attrCode = full.match(/(?:^|[\s\/_#-])([wb])([kqrbnp])(?:\.|[\s\/_-]|$)/i);
                if (attrCode) {
                    isWhite = (attrCode[1].toLowerCase() === 'w');
                    char = attrCode[2].toLowerCase();
                    return true;
                }
                const lower = full.toLowerCase();
                const wordPiece = lower.match(/(king|queen|rook|bishop|knight|pawn)/);
                const hasWhite = lower.includes('white') || lower.includes('light');
                const hasBlack = lower.includes('black') || lower.includes('dark');
                if (wordPiece && (hasWhite || hasBlack) && !(hasWhite && hasBlack)) {
                    isWhite = hasWhite;
                    const map = { king: 'k', queen: 'q', rook: 'r', bishop: 'b', knight: 'n', pawn: 'p' };
                    char = map[wordPiece[1]] || '';
                    return Boolean(char);
                }
                return false;
            };

            const parseBgPos = (posStr) => {
                const hasPct = posStr.includes('%');
                const hasPx = !hasPct && posStr.includes('px');
                const posMatch = posStr.match(/(-?\d+(?:\.\d+)?)(?:%|px)?(?:\s+(-?\d+(?:\.\d+)?)(?:%|px)?)?/);
                if (!posMatch) return false;
                const px = Math.abs(parseFloat(posMatch[1]));
                const py = posMatch[2] !== undefined ? Math.abs(parseFloat(posMatch[2])) : 0;

                if (hasPx && px > 105 && pr.width > 12 && pr.height > 12) {
                    const col = Math.round(px / pr.width);
                    const row = Math.round(py / pr.height);
                    const order = ['k', 'q', 'r', 'b', 'n', 'p'];
                    if (col >= 0 && col < order.length) {
                        char = order[col];
                        isWhite = (row === 0);
                        return true;
                    }
                }

                if (px < 10 || (px > 0 && px < 15)) char = 'k';
                else if (px >= 15 && px < 30) char = 'q';
                else if (px >= 30 && px < 50) char = 'r';
                else if (px >= 50 && px < 70) char = 'b';
                else if (px >= 70 && px < 88) char = 'n';
                else char = 'p';

                if (py < 20) isWhite = true;
                return true;
            };

            const bgImgHint = (st.backgroundImage || st.maskImage || st.webkitMaskImage || '').toLowerCase();
            if (!parseBgHint('')) {
                if (isSpriteSheet) {
                    if (!parseBgPos(bgPos)) {
                        parseBgHint(bgImgHint);
                    }
                } else if (!parseBgHint(bgImgHint)) {
                    if (bgPos && bgPos !== '0% 0%' && bgPos !== '0px 0px' && bgPos !== '50% 50%') {
                        parseBgPos(bgPos);
                    }
                }
            }
        }

        if (char) {
            if (isWhite) char = char.toUpperCase();
            if (grid[y][x] !== null) collisionDetected = true;
            grid[y][x] = char;
            validPieces++;
        }
    });

    if (validPieces < 2) return tryParseInlineBotBoard();

    let whiteYSum = 0, whiteCount = 0;
    let blackYSum = 0, blackCount = 0;
    for (let y = 0; y < 8; y++) {
        for (let x = 0; x < 8; x++) {
            const p = grid[y][x];
            if (p) {
                if (p === p.toUpperCase()) { whiteYSum += y; whiteCount++; }
                else { blackYSum += y; blackCount++; }
            }
        }
    }

    // Lock board orientation per game so advancing pieces mid-game NEVER flips White/Black!
    if (window.nikkManualSide) {
        window.nikkLockedFlipped = window.nikkIsFlipped;
    } else if (window.nikkLockedFlipped !== undefined) {
        window.nikkIsFlipped = window.nikkLockedFlipped;
    } else if (whiteCount > 0 && blackCount > 0) {
        const whiteAvgY = whiteYSum / whiteCount;
        const blackAvgY = blackYSum / blackCount;
        const flipped = (whiteAvgY < blackAvgY);
        window.nikkIsFlipped = flipped;
        if (validPieces >= 12 || Math.abs(whiteAvgY - blackAvgY) >= 1.5) {
            window.nikkLockedFlipped = flipped;
        }
    }

    const isFlipped = window.nikkIsFlipped || false;
    const myColor = isFlipped ? 'b' : 'w';

    // Real-time Turn Detection relative to board geometry
    const boardCenterY = rect.top + rect.height / 2;
    let isMyTurn = false;
    let turnDetected = false;

    const boardActive = document.querySelector('.board-active, .turn-white, .turn-black, [data-turn], [data-current-turn], [data-active-color]');
    if (boardActive) {
        const dt = (boardActive.getAttribute('data-turn') || boardActive.getAttribute('data-current-turn') || boardActive.getAttribute('data-active-color') || '').toLowerCase();
        const turnClass = (typeof boardActive.className === 'string' ? boardActive.className : '').toLowerCase();
        const currentTurn = (dt === 'w' || dt === 'white') ? 'w' : ((dt === 'b' || dt === 'black') ? 'b' : (turnClass.includes('white') ? 'w' : (turnClass.includes('black') ? 'b' : '')));
        if (currentTurn) {
            isMyTurn = (currentTurn === myColor);
            turnDetected = true;
        }
    }

    if (!turnDetected) {
        const strictSelectors = ['.player-active', '.active-player', '.timer-active', '.turn-active', '.is-active', '.clock-active', '.active-clock', '.active-turn'];
        const isNearBoard = (r) => {
            const overlapsX = r.right >= rect.left - 100 && r.left <= rect.right + 100;
            const nearY = r.bottom >= rect.top - 180 && r.top <= rect.bottom + 180;
            return overlapsX && nearY;
        };

        let activePlayer = null;
        for (const sel of strictSelectors) {
            const els = document.querySelectorAll(sel);
            for (const el of els) {
                const st = window.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') < 0.1) continue;
                const r = el.getBoundingClientRect();
                if (r.width > 10 && r.width < 520 && r.height > 10 && r.height < 250 && isNearBoard(r)) {
                    const cls = (typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '')).toLowerCase();
                    if (sel !== '.is-active' || /player|timer|clock|turn|side/.test(cls)) {
                        if (!el.closest('#nikk-ui') && !el.closest('[data-nikk-board="1"]')) {
                            activePlayer = el;
                            break;
                        }
                    }
                }
            }
            if (activePlayer) break;
        }

        if (activePlayer) {
            const pr = activePlayer.getBoundingClientRect();
            isMyTurn = ((pr.top + pr.height / 2) > boardCenterY);
            turnDetected = true;
        } else {
            isMyTurn = window.nikkForceMyTurn !== undefined ? window.nikkForceMyTurn : true;
        }
    }

    const promoEl = document.querySelector('.boardPromotionPopupPanel, [class*="promotion"], [class*="Promotion"], [data-promotion], [class*="promote"], [class*="Promote"]');
    const hasPromoPopup = !!(promoEl && promoEl.offsetParent !== null && promoEl.getBoundingClientRect().width > 10);

    const turn = isMyTurn ? myColor : (myColor === 'w' ? 'b' : 'w');

    let fenRows = [];
    let whiteKing = false, blackKing = false;
    for (let rank = 0; rank < 8; rank++) {
        let row = "", empty = 0;
        for (let file = 0; file < 8; file++) {
            const y = isFlipped ? 7 - rank : rank;
            const x = isFlipped ? 7 - file : file;
            const p = grid[y][x];
            if (p) {
                if (empty) { row += empty; empty = 0; }
                row += p;
                if (p === 'K') whiteKing = true;
                if (p === 'k') blackKing = true;
            } else { empty++; }
        }
        if (empty) row += empty;
        fenRows.push(row);
    }

    const fenPlacement = fenRows.join('/');
    if (fenPlacement === 'rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR' && !window.nikkManualSide) {
        // Fresh starting board re-confirms orientation
        window.nikkLockedFlipped = isFlipped;
    }

    if (!whiteKing || !blackKing) return { error: "Missing Kings", piecesCount: pieces.length, myColor, isAnimating };
    setActiveNikkBoard(board, domBoxArr);
    return {
        fen: fenPlacement + ` ${turn} - - 0 1`,
        isFlipped,
        isMyTurn,
        turnDetected,
        myColor,
        piecesCount: validPieces,
        isAnimating: isAnimating || collisionDetected,
        hasPromoPopup,
    };
}
'''


UI_JS = r'''
() => {
    if (document.getElementById('nikk-ui')) return;

    const styleEl = document.createElement('style');
    styleEl.innerHTML = `
        @import url('https://fonts.googleapis.com/css2?family=Inter:wght@500;600;700;800&family=JetBrains+Mono:wght@600;700&display=swap');

        #nikk-ui {
            font-family: 'Inter', 'Segoe UI', Roboto, sans-serif;
            position: fixed;
            top: 18px;
            right: 18px;
            z-index: 2147483647;
            user-select: none;
            transition: transform 0.16s cubic-bezier(0.22, 1, 0.36, 1);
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
            position: relative;
        }

        .nikk-header-section {
            display: flex;
            justify-content: space-between;
            align-items: center;
        }
        .nikk-brand {
            display: flex;
            align-items: center;
            gap: 7px;
        }
        .nikk-brand-badge {
            width: 22px;
            height: 22px;
            border-radius: 7px;
            background: linear-gradient(135deg, #00f3ff 0%, #ff2a85 100%);
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 13px;
            color: #060913;
            font-weight: 800;
            box-shadow: 0 0 12px rgba(0, 243, 255, 0.4);
        }
        .nikk-version-pill {
            font-size: 8px;
            font-weight: 800;
            color: #00f3ff;
            background: rgba(0, 243, 255, 0.12);
            border: 1px solid rgba(0, 243, 255, 0.35);
            padding: 2px 6px;
            border-radius: 999px;
            letter-spacing: 0.5px;
        }

        #nikk-minimize-btn {
            background: rgba(255, 255, 255, 0.06);
            border: 1px solid rgba(255, 255, 255, 0.14);
            color: #cbd5e1;
            width: 24px;
            height: 24px;
            border-radius: 7px;
            font-size: 12px;
            cursor: pointer;
            display: flex;
            align-items: center;
            justify-content: center;
            transition: all 0.2s;
        }
        #nikk-minimize-btn:hover {
            color: #060913;
            background: #00f3ff;
            border-color: #00f3ff;
        }

        #nikk-panel-minimized {
            pointer-events: auto;
            display: none;
            width: 52px;
            height: 52px;
            border-radius: 50%;
            background: radial-gradient(circle, rgba(16, 24, 44, 0.96) 45%, rgba(0, 243, 255, 0.32) 100%);
            border: 2px solid #00f3ff;
            box-shadow: 0 10px 28px rgba(0, 0, 0, 0.8), 0 0 22px rgba(0, 243, 255, 0.45);
            align-items: center;
            justify-content: center;
            cursor: pointer;
            position: relative;
        }
        .nikk-orbit-pink1, .nikk-orbit-pink2 {
            position: absolute;
            border-radius: 50%;
            pointer-events: none;
        }
        .nikk-orbit-pink1 {
            width: 62px; height: 62px;
            border: 1px dashed rgba(0, 243, 255, 0.7);
            animation: nikk-spin-cw 8s linear infinite;
            top: -7px; left: -7px;
        }
        .nikk-orbit-pink2 {
            width: 68px; height: 68px;
            border: 1px dotted rgba(255, 42, 133, 0.7);
            animation: nikk-spin-ccw 11s linear infinite;
            top: -10px; left: -10px;
        }
        @keyframes nikk-spin-cw { 0% { transform: rotate(0deg); } 100% { transform: rotate(360deg); } }
        @keyframes nikk-spin-ccw { 0% { transform: rotate(0deg); } 100% { transform: rotate(-360deg); } }

        .nikk-crown-core {
            font-size: 22px;
            color: #00f3ff;
            text-shadow: 0 0 10px rgba(0, 243, 255, 0.8);
            z-index: 5;
        }

        .nikk-dashboard-card {
            background: rgba(255, 255, 255, 0.03);
            border: 1px solid rgba(148, 163, 184, 0.16);
            border-radius: 13px;
            padding: 10px;
            display: flex;
            flex-direction: column;
            gap: 7px;
        }
        .nikk-card-header {
            display: flex;
            align-items: center;
            justify-content: space-between;
            font-size: 10px;
            font-weight: 700;
            letter-spacing: 0.4px;
            color: #f8fafc;
        }
        .nikk-status-wrap {
            display: flex;
            align-items: center;
            gap: 7px;
        }
        .nikk-card-dot {
            width: 8px;
            height: 8px;
            border-radius: 50%;
            background-color: #00f3ff;
            box-shadow: 0 0 10px #00f3ff;
            transition: all 0.25s ease;
        }
        .nikk-eval-pill {
            font-family: 'JetBrains Mono', monospace;
            font-size: 10px;
            font-weight: 700;
            color: #00e676;
            background: rgba(0, 230, 118, 0.12);
            border: 1px solid rgba(0, 230, 118, 0.3);
            padding: 2px 6px;
            border-radius: 6px;
        }
        .nikk-eval-track {
            width: 100%;
            height: 6px;
            border-radius: 999px;
            background: #1e293b;
            overflow: hidden;
            border: 1px solid rgba(255, 255, 255, 0.08);
        }
        #nikk-eval-white {
            height: 100%;
            width: 50%;
            background: linear-gradient(90deg, #e2e8f0, #ffffff);
            transition: width 0.25s ease;
        }

        .nikk-telemetry-grid {
            display: grid;
            grid-template-columns: repeat(2, 1fr);
            gap: 7px;
            border-top: 1px solid rgba(148, 163, 184, 0.14);
            padding-top: 7px;
        }
        .nikk-telemetry-item {
            display: flex;
            flex-direction: column;
            gap: 2px;
        }
        .nikk-tel-label {
            font-size: 8px;
            font-weight: 700;
            color: #94a3b8;
            letter-spacing: 0.4px;
            text-transform: uppercase;
        }
        .nikk-tel-val {
            font-family: 'JetBrains Mono', monospace;
            font-size: 10px;
            color: #e2e8f0;
            font-weight: 700;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }

        .nikk-control-card {
            background: rgba(255, 255, 255, 0.025);
            border: 1px solid rgba(148, 163, 184, 0.14);
            border-radius: 13px;
            padding: 10px;
            display: flex;
            flex-direction: column;
            gap: 8px;
        }
        .nikk-control-group {
            display: flex;
            flex-direction: column;
            gap: 3px;
        }
        .nikk-control-header {
            display: flex;
            justify-content: space-between;
            font-size: 9px;
            font-weight: 700;
            color: #94a3b8;
            letter-spacing: 0.4px;
            text-transform: uppercase;
        }
        .nikk-control-value {
            color: #00f3ff;
            font-family: 'JetBrains Mono', monospace;
            font-weight: 700;
        }

        .nikk-slider {
            -webkit-appearance: none;
            width: 100%;
            height: 4px;
            border-radius: 2px;
            background: rgba(148, 163, 184, 0.25);
            outline: none;
            cursor: pointer;
        }
        .nikk-slider::-webkit-slider-thumb {
            -webkit-appearance: none;
            width: 12px;
            height: 12px;
            border-radius: 50%;
            background: #00f3ff;
            border: 2px solid #0b0f19;
            box-shadow: 0 0 8px rgba(0, 243, 255, 0.7);
            cursor: pointer;
        }

        .nikk-btn-row {
            display: flex;
            gap: 6px;
        }
        .nikk-toggle-btn, .nikk-side-btn, .nikk-action-btn {
            flex: 1;
            padding: 7px 5px;
            border-radius: 9px;
            font-size: 9px;
            font-weight: 800;
            letter-spacing: 0.4px;
            cursor: pointer;
            text-transform: uppercase;
            text-align: center;
            transition: all 0.18s ease;
        }
        .nikk-toggle-on {
            background: rgba(0, 230, 118, 0.15);
            border: 1px solid rgba(0, 230, 118, 0.45);
            color: #00e676;
        }
        .nikk-toggle-off {
            background: rgba(148, 163, 184, 0.08);
            border: 1px solid rgba(148, 163, 184, 0.25);
            color: #94a3b8;
        }
        .nikk-side-btn {
            border: 1px solid rgba(148, 163, 184, 0.25);
            background: rgba(255, 255, 255, 0.04);
            color: #cbd5e1;
        }
        #nikk-open-bot-btn {
            background: rgba(0, 243, 255, 0.14);
            border: 1px solid rgba(0, 243, 255, 0.45);
            color: #00f3ff;
        }
        #nikk-open-bot-btn:hover {
            background: rgba(0, 243, 255, 0.28);
            color: #ffffff;
        }
        #nikk-switch-qr-btn {
            background: rgba(255, 42, 133, 0.14);
            border: 1px solid rgba(255, 42, 133, 0.45);
            color: #ff69b4;
        }
        #nikk-switch-qr-btn:hover {
            background: rgba(255, 42, 133, 0.32);
            color: #ffffff;
        }
        .nikk-bot-chip {
            flex: 1;
            padding: 5px 4px;
            border-radius: 7px;
            border: 1px solid rgba(148, 163, 184, 0.25);
            background: rgba(255, 255, 255, 0.04);
            color: #cbd5e1;
            font-size: 9px;
            font-weight: 700;
            cursor: pointer;
            text-align: center;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
            transition: all 0.16s ease;
        }
        .nikk-bot-chip.is-active {
            background: rgba(0, 243, 255, 0.18);
            border-color: rgba(0, 243, 255, 0.55);
            color: #00f3ff;
        }
        #nikk-bot-input {
            flex: 1;
            min-width: 0;
            background: rgba(7, 11, 20, 0.85);
            border: 1px solid rgba(148, 163, 184, 0.28);
            border-radius: 8px;
            padding: 5px 7px;
            color: #fbbf24;
            font-family: 'JetBrains Mono', monospace;
            font-size: 10px;
            font-weight: 700;
            outline: none;
        }
        #nikk-bot-input:focus {
            border-color: #00f3ff;
        }

        .flicker-spooky {
            animation: spooky-flicker 1.4s infinite alternate;
        }
        @keyframes spooky-flicker {
            0%, 100% { opacity: 1; }
            50% { opacity: 0.45; }
        }
    `;
    document.head.appendChild(styleEl);

    const ui = document.createElement('div');
    ui.id = 'nikk-ui';

    ui.innerHTML = `
        <div id="nikk-panel-expanded">
            <div class="nikk-header-section">
                <div class="nikk-brand">
                    <div class="nikk-brand-badge">♔</div>
                    <span style="font-weight:800; font-size:13px; color:#ffffff; letter-spacing:0.6px;">NIKK ENGINE</span>
                    <span class="nikk-version-pill">PRO v5.5</span>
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
                    <div class="nikk-telemetry-item">
                        <span class="nikk-tel-label">📖 OPENING</span>
                        <span id="nikk-opening" class="nikk-tel-val" style="color:#38bdf8;">STANDARD</span>
                    </div>
                    <div class="nikk-telemetry-item">
                        <span class="nikk-tel-label">⚔️ BLUNDER</span>
                        <span id="nikk-blunder" class="nikk-tel-val" style="color:#00e676;">STABLE</span>
                    </div>
                    <div class="nikk-telemetry-item">
                        <span class="nikk-tel-label">👑 MATE</span>
                        <span id="nikk-mate" class="nikk-tel-val" style="color:#fbbf24;">NONE</span>
                    </div>
                    <div class="nikk-telemetry-item">
                        <span class="nikk-tel-label">📊 DEPTH</span>
                        <span id="nikk-depth" class="nikk-tel-val" style="color:#00e676;">AUTO</span>
                    </div>
                    <div class="nikk-telemetry-item">
                        <span class="nikk-tel-label">♞ MOVES</span>
                        <span id="nikk-moves" class="nikk-tel-val" style="color:#a78bfa;">0</span>
                    </div>
                    <div class="nikk-telemetry-item">
                        <span class="nikk-tel-label">🛰 STATE</span>
                        <span id="nikk-side-info" class="nikk-tel-val" style="color:#00f3ff;">AUTO MONITORING...</span>
                    </div>
                </div>
            </div>

            <div class="nikk-btn-row">
                <button id="nikk-autoplay-btn" class="nikk-toggle-btn nikk-toggle-on">⚡ AUTO: ON</button>
                <button id="nikk-arrow-btn" class="nikk-toggle-btn nikk-toggle-on">🏹 ARROW: ON</button>
            </div>
            <div class="nikk-btn-row">
                <button id="nikk-random-btn" class="nikk-toggle-btn nikk-toggle-off" title="Randomize action & move delays (1–10s)">🎲 RANDOM MOVE: OFF</button>
            </div>

            <div class="nikk-control-card">
                <div class="nikk-control-group">
                    <div class="nikk-control-header">
                        <span>THINK SPEED</span>
                        <span id="nikk-speed-val" class="nikk-control-value">0.90s</span>
                    </div>
                    <input type="range" id="nikk-speed-slider" class="nikk-slider" min="0.05" max="5.0" step="0.05" value="0.90">
                </div>

                <div class="nikk-control-group">
                    <div class="nikk-control-header">
                        <span>ENGINE ELO</span>
                        <span id="nikk-elo-val" class="nikk-control-value">4050 [GOD]</span>
                    </div>
                    <input type="range" id="nikk-elo-slider" class="nikk-slider" min="1000" max="4050" value="4050">
                </div>

                <div class="nikk-control-group">
                    <div class="nikk-control-header">
                        <span>MAX DEPTH</span>
                        <span id="nikk-depth-val" class="nikk-control-value">Max</span>
                    </div>
                    <input type="range" id="nikk-depth-slider" class="nikk-slider" min="1" max="31" value="31">
                </div>
            </div>

            <div class="nikk-btn-row">
                <button id="nikk-white-btn" class="nikk-side-btn">♔ WHITE</button>
                <button id="nikk-auto-side-btn" class="nikk-side-btn">AUTO</button>
                <button id="nikk-black-btn" class="nikk-side-btn">♚ BLACK</button>
            </div>

            <div class="nikk-btn-row">
                <button class="nikk-bot-chip" data-bot="gamefactorybot">@gamefactorybot</button>
                <button class="nikk-bot-chip" data-bot="chesskhellobot">@chesskhellobot</button>
            </div>

            <div class="nikk-btn-row" style="align-items:center;">
                <input id="nikk-bot-input" type="text" placeholder="@anychessbot" value="gamefactorybot" />
                <button id="nikk-open-bot-btn" class="nikk-action-btn" style="flex:0 0 auto; padding:6px 8px;" title="Open chess bot in Telegram Web">🤖 OPEN</button>
                <button id="nikk-switch-qr-btn" class="nikk-action-btn" style="flex:0 0 auto; padding:6px 8px;" title="Logout & show fresh QR code for any account">🔄 QR</button>
            </div>
        </div>

        <div id="nikk-panel-minimized" title="Expand Nikk HUD">
            <div class="nikk-orbit-pink1"></div>
            <div class="nikk-orbit-pink2"></div>
            <div class="nikk-crown-core">♔</div>
        </div>
    `;

    const panel = ui.querySelector('#nikk-panel-expanded');
    const bubble = ui.querySelector('#nikk-panel-minimized');
    const minBtn = ui.querySelector('#nikk-minimize-btn');

    minBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        panel.style.display = 'none';
        bubble.style.display = 'flex';
    });
    bubble.addEventListener('click', (e) => {
        e.stopPropagation();
        bubble.style.display = 'none';
        panel.style.display = 'flex';
    });

    let isDragging = false, currentX = 0, currentY = 0, initialX = 0, initialY = 0, xOffset = 0, yOffset = 0;
    ui.addEventListener("mousedown", (e) => {
        if (e.target.closest('input') || e.target.closest('button')) return;
        initialX = e.clientX - xOffset;
        initialY = e.clientY - yOffset;
        if (e.target === ui || ui.contains(e.target)) {
            isDragging = true;
            ui.style.cursor = 'grabbing';
        }
    });
    document.addEventListener("mouseup", () => { isDragging = false; ui.style.cursor = 'default'; });
    document.addEventListener("mousemove", (e) => {
        if (isDragging) {
            e.preventDefault();
            currentX = e.clientX - initialX;
            currentY = e.clientY - initialY;
            xOffset = currentX; yOffset = currentY;
            ui.style.transform = `translate3d(${currentX}px, ${currentY}px, 0)`;
        }
    });

    const eloSlider = ui.querySelector('#nikk-elo-slider');
    const eloVal = ui.querySelector('#nikk-elo-val');
    const updateEloText = (val) => {
        const v = parseInt(val, 10);
        let tag = "TACTICIAN", color = "#00f3ff";
        if (v >= 4000) { tag = "GOD"; color = "#fbbf24"; }
        else if (v >= 3000) tag = "SUPER GM";
        else if (v >= 2200) tag = "GM";
        eloVal.innerHTML = `${val} <span style="color:${color}; font-size:8px;">[${tag}]</span>`;
    };
    eloSlider.addEventListener('input', (e) => {
        updateEloText(e.target.value);
        if (window.updateElo) window.updateElo(e.target.value);
    });
    updateEloText(eloSlider.value);

    const speedSlider = ui.querySelector('#nikk-speed-slider');
    const speedVal = ui.querySelector('#nikk-speed-val');
    speedSlider.addEventListener('input', (e) => {
        if (!window._nikkRandomMove) speedVal.innerText = e.target.value + 's';
        if (window.updateThinkTime) window.updateThinkTime(e.target.value);
    });

    const depthSlider = ui.querySelector('#nikk-depth-slider');
    const depthVal = ui.querySelector('#nikk-depth-val');
    depthSlider.addEventListener('input', (e) => {
        const v = parseInt(e.target.value, 10);
        depthVal.innerText = v === 31 ? 'Max' : v;
        if (window.updateMaxDepth) window.updateMaxDepth(v === 31 ? 0 : v);
    });

    window.setAutoplayUI = (enabled) => {
        const btn = document.getElementById('nikk-autoplay-btn');
        if (!btn) return;
        window._nikkAutoplay = !!enabled;
        btn.className = 'nikk-toggle-btn ' + (enabled ? 'nikk-toggle-on' : 'nikk-toggle-off');
        btn.innerText = enabled ? '⚡ AUTO: ON' : '⏸ AUTO: OFF';
    };
    window.setArrowsUI = (enabled) => {
        const btn = document.getElementById('nikk-arrow-btn');
        if (!btn) return;
        window._nikkArrows = !!enabled;
        btn.className = 'nikk-toggle-btn ' + (enabled ? 'nikk-toggle-on' : 'nikk-toggle-off');
        btn.innerText = enabled ? '🏹 ARROW: ON' : '🏹 ARROW: OFF';
    };
    window.setRandomMoveUI = (enabled) => {
        const btn = document.getElementById('nikk-random-btn');
        window._nikkRandomMove = !!enabled;
        if (btn) {
            btn.className = 'nikk-toggle-btn ' + (enabled ? 'nikk-toggle-on' : 'nikk-toggle-off');
            btn.innerText = enabled ? '🎲 RANDOM MOVE: ON (1–10s)' : '🎲 RANDOM MOVE: OFF';
        }
        if (speedVal && speedSlider) {
            speedVal.innerText = enabled ? 'RANDOM (1–10s)' : (Number(speedSlider.value).toFixed(2) + 's');
        }
    };
    window.setEvalUI = (scoreLabel, whitePct) => {
        const sEl = document.getElementById('nikk-eval-score');
        const wEl = document.getElementById('nikk-eval-white');
        if (sEl && scoreLabel !== undefined) sEl.innerText = scoreLabel;
        if (wEl && whitePct !== undefined) wEl.style.width = `${Math.max(4, Math.min(96, whitePct))}%`;
    };
    window.setBotUI = (botName) => {
        const clean = String(botName || 'gamefactorybot').trim().replace(/^@+/, '') || 'gamefactorybot';
        const inp = document.getElementById('nikk-bot-input');
        if (inp && document.activeElement !== inp) inp.value = clean;
        ui.querySelectorAll('.nikk-bot-chip').forEach(btn => {
            btn.classList.toggle('is-active', (btn.dataset.bot || '').toLowerCase() === clean.toLowerCase());
        });
    };
    window.setEngineConfigUI = (elo, speed, depth, botName) => {
        if (botName) window.setBotUI(botName);
        if (window._nikkCfgSynced) return;
        window._nikkCfgSynced = true;
        if (elo !== undefined && elo !== null) {
            eloSlider.value = String(elo);
            updateEloText(elo);
        }
        if (speed !== undefined && speed !== null) {
            speedSlider.value = String(speed);
            if (!window._nikkRandomMove) speedVal.innerText = Number(speed).toFixed(2) + 's';
        }
        if (depth !== undefined && depth !== null) {
            const dv = parseInt(depth, 10) === 0 ? 31 : parseInt(depth, 10);
            depthSlider.value = String(dv);
            depthVal.innerText = dv === 31 ? 'Max' : dv;
        }
    };
    window.setSideUI = (side) => {
        const wBtn = document.getElementById('nikk-white-btn');
        const bBtn = document.getElementById('nikk-black-btn');
        const aBtn = document.getElementById('nikk-auto-side-btn');
        if (!wBtn || !bBtn || !aBtn) return;
        [wBtn, bBtn, aBtn].forEach(b => {
            b.style.background = 'rgba(255,255,255,0.04)';
            b.style.color = '#cbd5e1';
            b.style.borderColor = 'rgba(148,163,184,0.25)';
        });
        if (side === 'w') {
            wBtn.style.background = '#f8fafc'; wBtn.style.color = '#0f172a';
        } else if (side === 'b') {
            bBtn.style.background = '#ff2a85'; bBtn.style.color = '#ffffff';
        } else {
            aBtn.style.background = 'rgba(0, 243, 255, 0.2)'; aBtn.style.color = '#00f3ff';
            aBtn.style.borderColor = 'rgba(0, 243, 255, 0.5)';
        }
    };
    document.body.appendChild(ui);
    window.setSideUI(null);
    window.setAutoplayUI(true);
    window.setArrowsUI(true);
    window.setRandomMoveUI(false);

    ui.querySelector('#nikk-autoplay-btn').addEventListener('click', async () => {
        const next = !window._nikkAutoplay;
        window.setAutoplayUI(next);
        if (window.setAutoplay) await window.setAutoplay(next);
    });
    ui.querySelector('#nikk-arrow-btn').addEventListener('click', async () => {
        const next = !window._nikkArrows;
        window.setArrowsUI(next);
        if (window.setShowArrows) await window.setShowArrows(next);
    });
    ui.querySelector('#nikk-random-btn').addEventListener('click', async () => {
        const next = !window._nikkRandomMove;
        window.setRandomMoveUI(next);
        if (window.setRandomMove) await window.setRandomMove(next);
    });
    ui.querySelector('#nikk-white-btn').addEventListener('click', async () => {
        window.setSideUI('w');
        if (window.setSide) await window.setSide('w');
    });
    ui.querySelector('#nikk-auto-side-btn').addEventListener('click', async () => {
        window.setSideUI(null);
        if (window.setSide) await window.setSide('');
    });
    ui.querySelector('#nikk-black-btn').addEventListener('click', async () => {
        window.setSideUI('b');
        if (window.setSide) await window.setSide('b');
    });
    ui.querySelectorAll('.nikk-bot-chip').forEach(btn => {
        btn.addEventListener('click', async () => {
            const bot = btn.dataset.bot || 'gamefactorybot';
            window.setBotUI(bot);
            if (window.openGameBot) await window.openGameBot(bot);
        });
    });
    const botInput = ui.querySelector('#nikk-bot-input');
    if (botInput) {
        botInput.addEventListener('keydown', async (e) => {
            if (e.key === 'Enter') {
                e.preventDefault();
                const val = botInput.value.trim().replace(/^@+/, '') || 'gamefactorybot';
                window.setBotUI(val);
                if (window.openGameBot) await window.openGameBot(val);
            }
        });
    }
    ui.querySelector('#nikk-open-bot-btn').addEventListener('click', async () => {
        const val = botInput ? (botInput.value.trim().replace(/^@+/, '') || 'gamefactorybot') : 'gamefactorybot';
        window.setBotUI(val);
        if (window.openGameBot) await window.openGameBot(val);
    });
    ui.querySelector('#nikk-switch-qr-btn').addEventListener('click', async () => {
        const st = document.getElementById('nikk-status');
        if (st) st.innerText = 'LOADING FRESH QR...';
        if (window.switchAccountQR) await window.switchAccountQR();
    });
}
'''

DRAW_ARROW_JS = r'''
(args) => {
    const { x1, y1, x2, y2, color } = args;
    const pickNikkBoard = () => {
        const list = Array.from(document.querySelectorAll('[data-nikk-board="1"]'));
        if (list.length) return list[list.length - 1];
        const cell0 = document.querySelector('.boardCellWhite, .boardCellBlack');
        const gfField = cell0 && cell0.closest('.boardField');
        return gfField || document.getElementById('nikk-target-board') || document.querySelector('.boardPiece')?.parentElement || document.querySelector('piece')?.parentElement;
    };
    const board = pickNikkBoard();
    if (!board) return false;

    const cs = window.getComputedStyle(board);
    if (cs.position === 'static') {
        board.style.position = 'relative';
    }

    let boxLeft = '0', boxTop = '0', boxW = '100%', boxH = '100%';
    const cells = Array.from(document.querySelectorAll('.boardCellWhite, .boardCellBlack'));
    if (cells.length === 64 && board.contains(cells[0])) {
        const br = board.getBoundingClientRect();
        let minL = Infinity, minT = Infinity, maxR = -Infinity, maxB = -Infinity;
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
        arrow = document.createElementNS("http://www.w3.org/2000/svg", "svg");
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

    const startInset = 14;
    const tipInset = 10;
    const headLen = Math.min(36, len * 0.42);
    const sw = 9;
    const hw = 23;

    const bx = cx1 + ux * startInset;
    const by = cy1 + uy * startInset;
    const tx = cx2 - ux * tipInset;
    const ty = cy2 - uy * tipInset;
    const nx = tx - ux * headLen;
    const ny = ty - uy * headLen;

    const pts = [
        [bx + px * sw, by + py * sw],
        [nx + px * sw, ny + py * sw],
        [nx + px * hw, ny + py * hw],
        [tx, ty],
        [nx - px * hw, ny - py * hw],
        [nx - px * sw, ny - py * sw],
        [bx - px * sw, by - py * sw],
    ].map(([vx, vy]) => `${vx.toFixed(1)},${vy.toFixed(1)}`).join(' ');

    const poly = document.createElementNS("http://www.w3.org/2000/svg", "polygon");
    poly.setAttribute("points", pts);
    poly.setAttribute("fill", color || "rgba(0, 243, 255, 0.88)");
    poly.setAttribute("stroke", "rgba(8, 12, 24, 0.85)");
    poly.setAttribute("stroke-width", "3");
    poly.setAttribute("stroke-linejoin", "round");
    poly.style.filter = "drop-shadow(0 0 8px rgba(0, 243, 255, 0.65))";
    arrow.appendChild(poly);
    return true;
}
'''

CLEAR_ARROW_JS = r'''
() => {
    const arrow = document.getElementById('nikk-arrow');
    if (arrow) arrow.remove();
}
'''


def build_bot_chat_url(web_url, bot_username):
    """Build a Telegram Web URL pointing directly to the configured chess bot."""
    base = (web_url or "https://web.telegram.org/a/").split("#")[0]
    if not base.endswith("/"):
        base += "/"
    clean_bot = (bot_username or "gamefactorybot").strip().lstrip("@")
    return f"{base}#@{clean_bot}"


async def clear_telegram_web_session(ctx, page, web_url):
    """Clear Telegram Web cookies and origin storage so any user gets a fresh QR login."""
    try:
        await ctx.clear_cookies()
    except Exception:
        pass

    origin = "https://web.telegram.org"
    if page and not page.is_closed():
        try:
            cdp = await ctx.new_cdp_session(page)
            try:
                await cdp.send(
                    "Storage.clearDataForOrigin",
                    {"origin": origin, "storageTypes": "all"},
                )
            finally:
                await cdp.detach()
        except Exception:
            pass

        if "web.telegram.org" in (page.url or ""):
            try:
                await page.evaluate("""async () => {
                    try { localStorage.clear(); } catch (e) {}
                    try { sessionStorage.clear(); } catch (e) {}
                    if (window.indexedDB && indexedDB.databases) {
                        const dbs = await indexedDB.databases();
                        for (const db of dbs) {
                            if (db.name) indexedDB.deleteDatabase(db.name);
                        }
                    }
                }""")
            except Exception:
                pass


async def detect_telegram_login_state(page):
    """Detect whether Telegram Web is showing the QR/phone auth screen or is logged in."""
    if not page or page.is_closed():
        return "other"
    if "web.telegram.org" not in (page.url or ""):
        return "other"
    try:
        return await asyncio.wait_for(
            page.evaluate("""() => {
                const authEl = document.querySelector('#auth-qr-form, #auth-phone-number-form, .is-auth, #auth-pages, .auth-form');
                const bodyText = (document.body && document.body.innerText) || '';
                if (authEl || bodyText.includes('Log in to Telegram by QR Code') || bodyText.includes('Sign in to Telegram')) {
                    return 'auth';
                }
                const shellEl = document.querySelector('#LeftColumn, #MiddleColumn, .MessageList, .chat-list, #column-left, #column-center, .chats-container, #Main, .chat, .bubbles, .im_page_wrap');
                if (shellEl) {
                    return 'logged_in';
                }
                return 'loading';
            }"""),
            timeout=1.0,
        )
    except Exception:
        return "other"


async def update_ui_status(page, status_text, dot_color, side_info=None):
    """Update status text, indicator dot, and optional side info in the floating Nikk overlay."""
    if not page or page.is_closed():
        return
    try:
        await page.evaluate(
            """({ statusText, dotColor, sideInfo }) => {
                const st = document.getElementById('nikk-status');
                if (st) st.innerText = statusText;
                const dot = document.getElementById('nikk-status-dot');
                if (dot) {
                    dot.style.backgroundColor = dotColor;
                    dot.style.boxShadow = `0 0 12px ${dotColor}`;
                }
                if (sideInfo !== null && sideInfo !== undefined) {
                    const si = document.getElementById('nikk-side-info');
                    if (si) si.innerText = sideInfo;
                }
            }""",
            {"statusText": status_text, "dotColor": dot_color, "sideInfo": side_info},
        )
    except Exception:
        pass


async def get_frame_offset(frame, main_frame):
    """Compute cumulative (x, y) viewport offset of a nested iframe relative to its main page."""
    offset_x = 0.0
    offset_y = 0.0
    curr = frame
    while curr and curr != main_frame:
        try:
            frame_el = await curr.frame_element()
            if frame_el:
                box = await frame_el.bounding_box()
                if box:
                    offset_x += box["x"]
                    offset_y += box["y"]
            curr = curr.parent_frame
        except Exception:
            break
    return offset_x, offset_y


def infer_turn_from_diff(prev_placement, curr_placement):
    """Infer whose turn is next by inspecting which color vacated a square between two placements."""
    if not prev_placement or not curr_placement or prev_placement == curr_placement:
        return None
    try:
        prev_map = chess.Board(prev_placement + " w - - 0 1").piece_map()
        curr_map = chess.Board(curr_placement + " w - - 0 1").piece_map()
    except Exception:
        return None

    vacated_white = any(
        prev_map.get(sq) is not None and prev_map[sq].color == chess.WHITE and curr_map.get(sq) is None
        for sq in range(64)
    )
    vacated_black = any(
        prev_map.get(sq) is not None and prev_map[sq].color == chess.BLACK and curr_map.get(sq) is None
        for sq in range(64)
    )
    if vacated_white and not vacated_black:
        return chess.BLACK
    if vacated_black and not vacated_white:
        return chess.WHITE
    return None


def compute_eval_ui(score):
    """Convert a chess.engine score into (label, white_bar_percent) for the HUD eval bar."""
    if not score:
        return "0.00", 50.0
    white_score = score.white()
    if white_score.is_mate():
        m = white_score.mate()
        if m > 0:
            return f"+M{m}", 96.0
        return f"-M{abs(m)}", 4.0
    cp = white_score.score()
    if cp is None:
        return "0.00", 50.0
    pawns = cp / 100.0
    label = f"+{pawns:.2f}" if pawns > 0 else f"{pawns:.2f}"
    # Smooth sigmoid-like clamp across +-6 pawns
    pct = 50.0 + max(-46.0, min(46.0, pawns * 7.6))
    return label, pct


async def set_hud_passthrough(page, enabled):
    """Temporarily disable pointer events on the Nikk HUD so automated clicks never hit HUD toggles."""
    if not page or page.is_closed():
        return
    try:
        await page.evaluate(
            """(passThrough) => {
                const exp = document.getElementById('nikk-panel-expanded');
                const min = document.getElementById('nikk-panel-minimized');
                const val = passThrough ? 'none' : 'auto';
                if (exp) exp.style.pointerEvents = val;
                if (min) min.style.pointerEvents = val;
            }""",
            bool(enabled),
        )
    except Exception:
        pass


async def resolve_open_promotion(active_page, target_frame, promo_char="q", board_type="dom"):
    """Click Queen (or chosen promotion piece) if a chess promotion popup is open."""
    if not active_page or not target_frame:
        return False
    try:
        off_x, off_y = await get_frame_offset(target_frame, active_page.main_frame)
        promo_pt = await target_frame.evaluate("""({ promoChar, boardType }) => {
            const sel = boardType === 'gamefactory'
                ? '.boardPromotionPopupPanel, [class*="promotion"], [class*="Promotion"]'
                : '.boardPromotionPopupPanel, [class*="promotion"], [class*="Promotion"], [data-promotion], [class*="promote"], [class*="Promote"]';
            const promoPanel = document.querySelector(sel);
            if (!promoPanel || promoPanel.offsetParent === null) return null;
            const rPanel = promoPanel.getBoundingClientRect();
            if (rPanel.width < 16 || rPanel.height < 16) return null;
            const options = promoPanel.querySelectorAll('div, button, a, img, span, [class*="piece"], [class*="Piece"], [data-piece]');
            if (!options || options.length === 0) return null;
            const target = (promoChar || 'q').toLowerCase();
            const names = { q: 'queen', r: 'rook', b: 'bishop', n: 'knight' };
            const uni = { q: ['\u2655', '\u265b'], r: ['\u2656', '\u265c'], b: ['\u2657', '\u265d'], n: ['\u2658', '\u265e'] };
            const fullName = names[target] || 'queen';
            const glyphs = uni[target] || uni.q;
            const tokenRe = new RegExp(`(?:^|[\\\\s\\\\/_#-])[wb]?${target}(?:\\\\.|[\\\\s\\\\/_-]|$)`, 'i');
            let opt = Array.from(options).find(el => {
                const bg = (window.getComputedStyle(el).backgroundImage || '').toLowerCase();
                const cl = (typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '')).toLowerCase();
                const dp = (el.getAttribute('data-piece') || el.getAttribute('alt') || el.getAttribute('src') || el.getAttribute('aria-label') || '').toLowerCase();
                const tx = (el.textContent || '').trim();
                return bg.includes(fullName) || cl.includes(fullName) || dp.includes(fullName) || tokenRe.test(cl) || tokenRe.test(dp) || glyphs.some(g => tx.includes(g));
            });
            if (!opt && boardType === 'gamefactory') {
                opt = Array.from(options).find(el => {
                    const cl = (typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '')).toLowerCase();
                    return cl.includes(target);
                });
            }
            if (!opt) return null;
            const r = opt.getBoundingClientRect();
            if (r.width < 4 || r.height < 4) return null;
            return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
        }""", {"promoChar": promo_char, "boardType": board_type})
        if promo_pt:
            await set_hud_passthrough(active_page, True)
            try:
                await active_page.mouse.click(off_x + promo_pt["x"], off_y + promo_pt["y"], delay=20)
            finally:
                await set_hud_passthrough(active_page, False)
            return True
    except Exception:
        pass
    return False


async def execute_chess_move(active_page, target_frame, fx, fy, tx, ty, prev_placement, promo_char=None, pre_delay_s=0.02, post_delay_s=0.02, preferred_method="click", board_type="dom", random_scheduler=None):
    """Execute a chess move using preferred method first, with HUD click-through protection and animation polling."""
    if not active_page or not target_frame:
        return False, None

    try:
        board_rect = await target_frame.evaluate("""(boardType) => {
            if (boardType === 'gamefactory') {
                const cells = Array.from(document.querySelectorAll('.boardCellWhite, .boardCellBlack')).filter(el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 4 && r.height > 4;
                });
                if (cells.length === 64) {
                    let minL = Infinity, minT = Infinity, maxR = -Infinity, maxB = -Infinity;
                    for (const c of cells) {
                        const cr = c.getBoundingClientRect();
                        minL = Math.min(minL, cr.left); minT = Math.min(minT, cr.top);
                        maxR = Math.max(maxR, cr.right); maxB = Math.max(maxB, cr.bottom);
                    }
                    if ((maxR - minL) > 20 && (maxB - minT) > 20) {
                        return { left: minL, top: minT, width: maxR - minL, height: maxB - minT };
                    }
                }
            }
            const nikkBoards = Array.from(document.querySelectorAll('[data-nikk-board="1"]'));
            const board = (nikkBoards.length ? nikkBoards[nikkBoards.length - 1] : null) || document.getElementById('nikk-target-board') || document.querySelector('.boardPiece')?.parentElement || document.querySelector('piece')?.parentElement;
            if (!board) return null;
            if (boardType !== 'gamefactory') {
                const preR = board.getBoundingClientRect();
                if (preR.bottom < 30 || preR.top > window.innerHeight - 30) {
                    try { board.scrollIntoView({ behavior: 'instant', block: 'nearest', inline: 'nearest' }); } catch (_) {}
                }
            }
            const r = board.getBoundingClientRect();
            if (r.width <= 20) return null;
            if (board.dataset && board.dataset.nikkBox) {
                const parts = board.dataset.nikkBox.split(',').map(Number);
                if (parts.length === 4 && parts.every(Number.isFinite) && parts[2] > 0.2 && parts[3] > 0.2) {
                    return {
                        left: r.left + parts[0] * r.width,
                        top: r.top + parts[1] * r.height,
                        width: parts[2] * r.width,
                        height: parts[3] * r.height
                    };
                }
            }
            return { left: r.left, top: r.top, width: r.width, height: r.height };
        }""", board_type)
    except Exception:
        board_rect = None

    if not board_rect:
        return False, None

    off_x, off_y = await get_frame_offset(target_frame, active_page.main_frame)
    vp_rect = {
        "left": off_x + board_rect["left"],
        "top": off_y + board_rect["top"],
        "width": board_rect["width"],
        "height": board_rect["height"],
    }
    try:
        loc_box = await target_frame.locator('[data-nikk-board="1"]').last.bounding_box(timeout=400)
        if loc_box and loc_box.get("width", 0) > 20 and loc_box.get("height", 0) > 20:
            nikk_box_parts = await target_frame.evaluate("""(boardType) => {
                const nikkBoards = Array.from(document.querySelectorAll('[data-nikk-board="1"]'));
                const b = nikkBoards.length ? nikkBoards[nikkBoards.length - 1] : null;
                if (!b) return null;
                if (boardType === 'gamefactory') {
                    const cells = Array.from(document.querySelectorAll('.boardCellWhite, .boardCellBlack'));
                    if (cells.length === 64 && b.contains(cells[0])) {
                        const br = b.getBoundingClientRect();
                        let minL = Infinity, minT = Infinity, maxR = -Infinity, maxB = -Infinity;
                        for (const c of cells) {
                            const cr = c.getBoundingClientRect();
                            minL = Math.min(minL, cr.left); minT = Math.min(minT, cr.top);
                            maxR = Math.max(maxR, cr.right); maxB = Math.max(maxB, cr.bottom);
                        }
                        if (br.width > 20 && br.height > 20 && (maxR - minL) > 20 && (maxB - minT) > 20) {
                            return [(minL - br.left) / br.width, (minT - br.top) / br.height, (maxR - minL) / br.width, (maxB - minT) / br.height];
                        }
                    }
                }
                if (!b.dataset || !b.dataset.nikkBox) return null;
                const p = b.dataset.nikkBox.split(',').map(Number);
                return (p.length === 4 && p.every(Number.isFinite) && p[2] > 0.2 && p[3] > 0.2) ? p : null;
            }""", board_type)
            if nikk_box_parts:
                vp_rect = {
                    "left": loc_box["x"] + nikk_box_parts[0] * loc_box["width"],
                    "top": loc_box["y"] + nikk_box_parts[1] * loc_box["height"],
                    "width": nikk_box_parts[2] * loc_box["width"],
                    "height": nikk_box_parts[3] * loc_box["height"],
                }
            else:
                vp_rect = {
                    "left": loc_box["x"],
                    "top": loc_box["y"],
                    "width": loc_box["width"],
                    "height": loc_box["height"],
                }
    except Exception:
        pass

    sq_w = board_rect["width"] / 8.0
    sq_h = board_rect["height"] / 8.0
    lx1 = board_rect["left"] + (fx + 0.5) * sq_w
    ly1 = board_rect["top"] + (fy + 0.5) * sq_h
    lx2 = board_rect["left"] + (tx + 0.5) * sq_w
    ly2 = board_rect["top"] + (ty + 0.5) * sq_h
    vp_sq_w = vp_rect["width"] / 8.0
    vp_sq_h = vp_rect["height"] / 8.0
    mcx1 = vp_rect["left"] + (fx + 0.5) * vp_sq_w
    mcy1 = vp_rect["top"] + (fy + 0.5) * vp_sq_h
    mcx2 = vp_rect["left"] + (tx + 0.5) * vp_sq_w
    mcy2 = vp_rect["top"] + (ty + 0.5) * vp_sq_h
    last_mouse_hit = None

    async def _has_board_changed(allow_animating=True):
        try:
            check = await asyncio.wait_for(target_frame.evaluate(f"({PARSER_JS})()"), timeout=0.5)
            if not check or not check.get("fen"):
                return False
            if check["fen"].split(" ")[0] == prev_placement:
                return False
            if not allow_animating and check.get("isAnimating"):
                return False
            return True
        except Exception:
            return False

    async def _wait_board_changed(max_wait_s=0.45):
        deadline = time.time() + max_wait_s
        while True:
            allow_anim = (time.time() >= deadline - 0.06)
            if await _has_board_changed(allow_animating=allow_anim):
                return True
            if time.time() >= deadline:
                return False
            await asyncio.sleep(0.04)

    def _action_pause(base_s, min_ex=0.04, max_ex=0.22):
        if random_scheduler is not None:
            return random_scheduler.sample_action_delay(base_s, min_ex, max_ex)
        return base_s

    async def _try_click():
        nonlocal last_mouse_hit
        try:
            await target_frame.evaluate("""() => {
                window._nikkLastHit = null;
                window.addEventListener('mousedown', (e) => {
                    window._nikkLastHit = [Math.round(e.clientX), Math.round(e.clientY)];
                }, { capture: true, once: true });
            }""")
        except Exception:
            pass
        click_hold_ms = int(round(_action_pause(0.022, 0.018, 0.065) * 1000))
        await active_page.mouse.click(mcx1, mcy1, delay=click_hold_ms)
        try:
            last_mouse_hit = await target_frame.evaluate("() => window._nikkLastHit || null")
        except Exception:
            pass
        await asyncio.sleep(_action_pause(max(0.055 if board_type == "gamefactory" else 0.025, pre_delay_s), 0.05, 0.35))
        await active_page.mouse.click(mcx2, mcy2, delay=click_hold_ms)
        await asyncio.sleep(_action_pause(0.04, 0.03, 0.16))
        await resolve_open_promotion(active_page, target_frame, promo_char or "q", board_type=board_type)
        wait_s = max(0.75, post_delay_s + 0.30) if board_type == "gamefactory" else max(0.55, post_delay_s + 0.20)
        return await _wait_board_changed(wait_s)

    async def _try_drag():
        await active_page.mouse.move(mcx1, mcy1)
        if random_scheduler is not None and random_scheduler.enabled:
            await asyncio.sleep(_action_pause(0.02, 0.03, 0.14))
        await active_page.mouse.down()
        await asyncio.sleep(_action_pause(0.03, 0.03, 0.16))
        await active_page.mouse.move(mcx2, mcy2, steps=random.randint(12, 22) if (random_scheduler and random_scheduler.enabled) else 10)
        await asyncio.sleep(_action_pause(0.03, 0.03, 0.16))
        await active_page.mouse.up()
        await asyncio.sleep(_action_pause(0.04, 0.03, 0.16))
        await resolve_open_promotion(active_page, target_frame, promo_char or "q", board_type=board_type)
        return await _wait_board_changed(0.55 if board_type == "gamefactory" else 0.55)

    async def _try_dom():
        drag_js = """
        async (args) => {
            const {x1, y1, x2, y2, promoChar, boardType} = args;
            const nikkBoards = Array.from(document.querySelectorAll('[data-nikk-board="1"]'));
            const board = (nikkBoards.length ? nikkBoards[nikkBoards.length - 1] : null) || document.getElementById('nikk-target-board') || document.querySelector('.boardPiece')?.parentElement || document.querySelector('piece')?.parentElement || document.querySelector('[class*="board"]');
            if (!board) return;

            const outer = board.getBoundingClientRect();
            let rect = { left: outer.left, top: outer.top, width: outer.width, height: outer.height };
            if (board.dataset && board.dataset.nikkBox) {
                const parts = board.dataset.nikkBox.split(',').map(Number);
                if (parts.length === 4 && parts.every(Number.isFinite) && parts[2] > 0.2 && parts[3] > 0.2) {
                    rect = {
                        left: outer.left + parts[0] * outer.width,
                        top: outer.top + parts[1] * outer.height,
                        width: parts[2] * outer.width,
                        height: parts[3] * outer.height
                    };
                }
            }
            const sqW = rect.width / 8;
            const sqH = rect.height / 8;
            const cx1 = rect.left + (x1 + 0.5) * sqW;
            const cy1 = rect.top + (y1 + 0.5) * sqH;
            const cx2 = rect.left + (x2 + 0.5) * sqW;
            const cy2 = rect.top + (y2 + 0.5) * sqH;

            const dispatch = (type, x, y) => {
                const el = document.elementFromPoint(x, y) || board;
                const eventOpts = { bubbles: true, cancelable: true, clientX: x, clientY: y, view: window, button: 0, buttons: type === 'pointerup' ? 0 : 1 };
                try { el.dispatchEvent(new PointerEvent(type, { ...eventOpts, pointerId: 1 })); } catch (_) {}
                try { el.dispatchEvent(new MouseEvent(type.replace('pointer', 'mouse'), eventOpts)); } catch (_) {}
                if (type === 'pointerup') {
                    try { el.dispatchEvent(new MouseEvent('click', eventOpts)); } catch (_) {}
                }
            };

            const snap = () => Array.from(board.querySelectorAll('.boardPiece, piece, [data-piece], [class*="piece"], img, button'))
                .map(p => (p.textContent || '').trim() + '@' + p.getBoundingClientRect().left.toFixed(0) + ',' + p.getBoundingClientRect().top.toFixed(0)).join('|');
            const beforeSnap = snap();

            dispatch('pointerdown', cx1, cy1);
            dispatch('pointerup', cx1, cy1);
            await new Promise(r => setTimeout(r, 35));
            dispatch('pointerdown', cx2, cy2);
            dispatch('pointerup', cx2, cy2);
            await new Promise(r => setTimeout(r, boardType === 'gamefactory' ? 180 : 75));

            if (snap() === beforeSnap) {
                dispatch('pointerdown', cx1, cy1);
                dispatch('pointermove', (cx1 + cx2) / 2, (cy1 + cy2) / 2);
                dispatch('pointermove', cx2, cy2);
                dispatch('pointerup', cx2, cy2);
                if (boardType !== 'gamefactory') await new Promise(r => setTimeout(r, 55));
            }

            if (boardType !== 'gamefactory' && snap() === beforeSnap && typeof DragEvent === 'function') {
                const srcEl = document.elementFromPoint(cx1, cy1) || board;
                const dstEl = document.elementFromPoint(cx2, cy2) || board;
                try {
                    const dt = new DataTransfer();
                    srcEl.dispatchEvent(new DragEvent('dragstart', { bubbles: true, cancelable: true, clientX: cx1, clientY: cy1, dataTransfer: dt }));
                    dstEl.dispatchEvent(new DragEvent('dragover', { bubbles: true, cancelable: true, clientX: cx2, clientY: cy2, dataTransfer: dt }));
                    dstEl.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, clientX: cx2, clientY: cy2, dataTransfer: dt }));
                    srcEl.dispatchEvent(new DragEvent('dragend', { bubbles: true, cancelable: true, clientX: cx2, clientY: cy2, dataTransfer: dt }));
                } catch (_) {}
            }

            await new Promise(r => setTimeout(r, 55));
            const promoSel = boardType === 'gamefactory'
                ? '.boardPromotionPopupPanel, [class*="promotion"], [class*="Promotion"]'
                : '.boardPromotionPopupPanel, [class*="promotion"], [class*="Promotion"], [data-promotion], [class*="promote"], [class*="Promote"]';
            const promoPanel = document.querySelector(promoSel);
            if (promoPanel) {
                const options = promoPanel.querySelectorAll('div, button, a, img, span, [class*="piece"], [class*="Piece"], [data-piece]');
                if (options.length > 0) {
                    const target = (promoChar || 'q').toLowerCase();
                    const names = { q: 'queen', r: 'rook', b: 'bishop', n: 'knight' };
                    const uni = { q: ['\u2655', '\u265b'], r: ['\u2656', '\u265c'], b: ['\u2657', '\u265d'], n: ['\u2658', '\u265e'] };
                    const fullName = names[target] || 'queen';
                    const glyphs = uni[target] || uni.q;
                    const tokenRe = new RegExp(`(?:^|[\\\\s\\\\/_#-])[wb]?${target}(?:\\\\.|[\\\\s\\\\/_-]|$)`, 'i');
                    let opt = Array.from(options).find(el => {
                        const bg = (window.getComputedStyle(el).backgroundImage || '').toLowerCase();
                        const cl = (typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '')).toLowerCase();
                        const dp = (el.getAttribute('data-piece') || el.getAttribute('alt') || el.getAttribute('src') || el.getAttribute('aria-label') || '').toLowerCase();
                        const tx = (el.textContent || '').trim();
                        return bg.includes(fullName) || cl.includes(fullName) || dp.includes(fullName) || tokenRe.test(cl) || tokenRe.test(dp) || glyphs.some(g => tx.includes(g));
                    });
                    if (!opt && boardType === 'gamefactory') {
                        opt = Array.from(options).find(el => {
                            const cl = (typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '')).toLowerCase();
                            return cl.includes(target);
                        });
                    }
                    if (opt) {
                        const r2 = opt.getBoundingClientRect();
                        const cx = r2.left + r2.width / 2;
                        const cy = r2.top + r2.height / 2;
                        dispatch('pointerdown', cx, cy);
                        await new Promise(r => setTimeout(r, 15));
                        dispatch('pointerup', cx, cy);
                    }
                }
            }
        }
        """
        await target_frame.evaluate(drag_js, {'x1': fx, 'y1': fy, 'x2': tx, 'y2': ty, 'promoChar': promo_char or 'q', 'boardType': board_type})
        return await _wait_board_changed(0.35 if board_type == "gamefactory" else 0.50)

    methods = {
        "click": _try_click,
        "drag": _try_drag,
        "dom": _try_dom,
    }
    if board_type == "gamefactory":
        order = ["click", "drag", "dom"]
    else:
        order = [preferred_method] + [m for m in ("click", "drag", "dom") if m != preferred_method]

    await set_hud_passthrough(active_page, True)
    try:
        prev_method = None
        for name in order:
            if prev_method is not None and await _has_board_changed():
                return True, prev_method
            try:
                if await methods[name]():
                    return True, name
            except Exception:
                pass
            prev_method = name
    finally:
        await set_hud_passthrough(active_page, False)

    if await _has_board_changed():
        return True, order[-1]
    try:
        hit_info = await target_frame.evaluate(
            """({ x1, y1, x2, y2 }) => {
                const e1 = document.elementFromPoint(x1, y1);
                const e2 = document.elementFromPoint(x2, y2);
                const desc = el => el ? (el.tagName + '.' + (typeof el.className === 'string' ? el.className : '')) : 'null';
                return desc(e1) + ' -> ' + desc(e2);
            }""",
            {"x1": lx1, "y1": ly1, "x2": lx2, "y2": ly2},
        )
        trace_log(
            f"ExecMiss[{board_type}] fx={fx},{fy}->{tx},{ty} rect={board_rect['width']:.0f}x{board_rect['height']:.0f}@{board_rect['left']:.0f},{board_rect['top']:.0f} vp={vp_rect['left']:.0f},{vp_rect['top']:.0f} off={off_x:.0f},{off_y:.0f} l1={lx1:.0f},{ly1:.0f} mouseHit={last_mouse_hit} hit={hit_info}"
        )
    except Exception:
        pass
    return False, None


def match_legal_transition(board, screen_placement):
    """Try matching screen_placement via 1-ply or 2-ply legal moves from board."""
    for mv1 in board.legal_moves:
        board.push(mv1)
        if board.fen().split(" ")[0] == screen_placement:
            return 1
        board.pop()

    for mv1 in list(board.legal_moves):
        board.push(mv1)
        for mv2 in board.legal_moves:
            board.push(mv2)
            if board.fen().split(" ")[0] == screen_placement:
                return 2
            board.pop()
        board.pop()
    return 0


async def safe_page_eval(page, script, arg=None):
    """Evaluate UI JavaScript safely so transient HUD DOM issues never halt gameplay."""
    if not page or page.is_closed():
        return None
    try:
        if arg is None:
            return await page.evaluate(script)
        return await page.evaluate(script, arg)
    except Exception:
        return None


def get_castling_rights_from_placement(placement):
    try:
        temp_board = chess.Board(placement + " w - - 0 1")
        rights = ""
        if temp_board.piece_at(chess.E1) == chess.Piece(chess.KING, chess.WHITE):
            if temp_board.piece_at(chess.H1) == chess.Piece(chess.ROOK, chess.WHITE):
                rights += "K"
            if temp_board.piece_at(chess.A1) == chess.Piece(chess.ROOK, chess.WHITE):
                rights += "Q"
        if temp_board.piece_at(chess.E8) == chess.Piece(chess.KING, chess.BLACK):
            if temp_board.piece_at(chess.H8) == chess.Piece(chess.ROOK, chess.BLACK):
                rights += "k"
            if temp_board.piece_at(chess.A8) == chess.Piece(chess.ROOK, chess.BLACK):
                rights += "q"
        return rights if rights else "-"
    except Exception as e:
        print(f"Error guessing castling rights: {e}")
        return "-"

def reconstruct_fen_with_castling(screen_fen):
    try:
        parts = screen_fen.split(' ')
        placement = parts[0]
        turn = parts[1]
        castling = get_castling_rights_from_placement(placement)
        return f"{placement} {turn} {castling} - 0 1"
    except Exception as e:
        print(f"Error reconstructing FEN: {e}")
        return screen_fen

async def main():
    cfg = RUNTIME_CONFIG
    web_url = cfg["web_url"]
    bot_username = cfg["bot_username"]
    profile = cfg["profile"]
    fresh_login = cfg["fresh"]
    pre_delay_s = cfg["pre_click_delay_ms"] / 1000.0
    post_delay_s = cfg["post_click_delay_ms"] / 1000.0

    print("=========================================================")
    print("   ⚡ NIKK CHESS ENGINE v5.5 - TELEGRAM WEB QR EDITION ⚡ ")
    print("=========================================================")
    print("[*] LOGIN MODE   : Telegram Web QR / Phone (No API ID / Hash Needed)")
    print(f"[*] TELEGRAM URL : {web_url}")
    print(f"[*] TARGET BOT   : @{bot_username}")
    print(f"[*] PROFILE      : {profile}" + (" (FRESH QR RESET)" if fresh_login else ""))
    print(f"[*] STOCKFISH    : {STOCKFISH_PATH} (Threads={cfg['threads']}, Hash={cfg['hash_mb']}MB)")
    print(f"[*] AUTOPLAY     : {'ON' if cfg['autoplay'] else 'OFF'} | ARROWS: {'ON' if cfg['show_arrows'] else 'OFF'} | RANDOM: {'ON (1-10s)' if cfg['random_move'] else 'OFF'}")
    print("---------------------------------------------------------")

    trace_log(f"Startup: build=v5.5-gf5 bot=@{bot_username} profile={profile} random={cfg['random_move']} url={web_url}")
    engine = NikkChessEngine(
        STOCKFISH_PATH,
        threads=cfg["threads"],
        hash_mb=cfg["hash_mb"],
        multipv=cfg["multipv"],
        think_time=cfg["think_time"],
    )
    await engine.start()

    print("[*] Launching Nikk Chromium Playwright Engine...")
    async with async_playwright() as p:
        user_data_dir = os.path.join(get_writable_data_dir(), "browser_data_profiles", profile)
        os.makedirs(user_data_dir, exist_ok=True)
        launch_opts = {
            "headless": False,
            "args": [f"--app={web_url}", "--start-maximized", "--no-sandbox"],
            "no_viewport": True,
        }
        ctx = None
        last_err = None
        for channel in (None, "chrome", "msedge"):
            try:
                opts = dict(launch_opts)
                if channel:
                    opts["channel"] = channel
                ctx = await p.chromium.launch_persistent_context(user_data_dir, **opts)
                if channel:
                    print(f"[*] Using system browser channel: {channel}")
                break
            except Exception as exc:
                last_err = exc

        if ctx is None:
            print("[*] Installing Playwright Chromium browser (first-time setup)...")
            try:
                from playwright._impl._driver import compute_driver_executable, get_driver_env
                driver_exe, driver_cli = compute_driver_executable()
                install_env = get_driver_env()
                if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
                    install_env["PLAYWRIGHT_BROWSERS_PATH"] = os.environ["PLAYWRIGHT_BROWSERS_PATH"]
                proc_kwargs = {
                    "env": install_env,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.STDOUT,
                    "stdin": subprocess.DEVNULL,
                }
                if os.name == "nt":
                    proc_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
                subprocess.run([driver_exe, driver_cli, "install", "chromium"], check=True, **proc_kwargs)
                ctx = await p.chromium.launch_persistent_context(user_data_dir, **launch_opts)
            except Exception as install_err:
                raise RuntimeError(f"Could not start browser ({last_err}; auto-install: {install_err})")
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()

        manual_side = None
        autoplay_enabled = cfg["autoplay"]
        show_arrows = cfg["show_arrows"]
        random_scheduler = RandomMoveScheduler(enabled=cfg["random_move"], min_move_s=1.0, max_move_s=10.0)
        pending_action = None

        def handle_side_selection(side):
            nonlocal manual_side, last_fen, pending_retry, pending_action
            manual_side = side if side in ("w", "b") else None
            last_fen = ""
            pending_retry = None
            if manual_side is None:
                pending_action = "unlock_side"
            print(f"User selected side mode: {manual_side or 'AUTO'}")

        def handle_set_autoplay(enabled):
            nonlocal autoplay_enabled, pending_retry
            autoplay_enabled = bool(enabled)
            if autoplay_enabled:
                last_fen_reset()
            else:
                pending_retry = None
            print(f"[*] Autoplay: {'ON' if autoplay_enabled else 'OFF'}")

        def handle_set_arrows(enabled):
            nonlocal show_arrows, pending_action
            show_arrows = bool(enabled)
            if not show_arrows:
                pending_action = "clear_arrow"
            print(f"[*] Board Arrows: {'ON' if show_arrows else 'OFF'}")

        def handle_set_random_move(enabled):
            state_on = random_scheduler.set_enabled(bool(enabled))
            print(f"[*] Random Move: {'ON (1-10s)' if state_on else 'OFF (Fixed Timing)'}")
            trace_log(f"RandomMove toggled: {'ON' if state_on else 'OFF'}")

        def handle_open_bot(custom_bot=None):
            nonlocal pending_action, bot_username
            if custom_bot:
                cleaned = str(custom_bot).strip().lstrip("@")
                if cleaned:
                    bot_username = cleaned
            pending_action = "open_bot"
            print(f"[*] Opening @{bot_username} in Telegram Web...")

        def handle_set_target_bot(custom_bot):
            nonlocal bot_username
            cleaned = str(custom_bot or "").strip().lstrip("@")
            if cleaned:
                bot_username = cleaned

        def handle_switch_qr():
            nonlocal pending_action
            pending_action = "switch_qr"
            print("[*] Resetting Telegram Web session for fresh QR login...")

        await ctx.expose_function("updateElo", lambda level: asyncio.create_task(engine.set_skill_level(level)))
        await ctx.expose_function("updateThinkTime", lambda sec: asyncio.create_task(engine.set_think_time(sec)))
        await ctx.expose_function("updateMaxDepth", lambda val: asyncio.create_task(engine.set_max_depth(val)))
        await ctx.expose_function("updateAccuracyLock", lambda enabled: asyncio.create_task(engine.set_accuracy_lock(enabled)))
        await ctx.expose_function("updateTargetAccuracy", lambda val: asyncio.create_task(engine.set_target_accuracy(val)))
        await ctx.expose_function("setSide", handle_side_selection)
        await ctx.expose_function("setAutoplay", handle_set_autoplay)
        await ctx.expose_function("setShowArrows", handle_set_arrows)
        await ctx.expose_function("setRandomMove", handle_set_random_move)
        await ctx.expose_function("openGameBot", handle_open_bot)
        await ctx.expose_function("setTargetBot", handle_set_target_bot)
        await ctx.expose_function("switchAccountQR", handle_switch_qr)

        if fresh_login:
            print("[*] Clearing saved Telegram Web session for fresh QR login...")
            await clear_telegram_web_session(ctx, page, web_url)

        print(f"[*] Navigating to: {web_url}")
        base_target = web_url.split("#")[0].rstrip("/")
        current_url = (page.url or "").split("#")[0].rstrip("/")
        if fresh_login or current_url != base_target:
            await page.goto(web_url)
        print("[+] Telegram Web opened! Scan the QR code with your phone (Settings -> Devices -> Link Desktop Device) to log in.")
        print(f"[+] After login, click 'OPEN BOT' in the overlay or open @{bot_username} / any chess game.")

        last_fen = ""
        last_eval_cp = None
        move_count = 0
        tracking_board = None
        trusted_turn_history = False
        last_stable_placement = None
        pending_placement = None
        pending_placement_count = 0
        pending_transition_placement = None
        anim_wait_count = 0
        no_data_count = 0
        pending_retry = None
        preferred_move_method = "click"
        rejected_moves_for_fen = {}
        last_drawn_arrow = None
        last_arrow_sync_ts = 0.0
        last_login_state = None
        last_board_frame_key = None

        def reset_session_tracking(reset_side=True):
            nonlocal move_count, last_fen, tracking_board, trusted_turn_history, last_stable_placement
            nonlocal pending_placement, pending_placement_count, pending_transition_placement, anim_wait_count
            nonlocal pending_retry, last_eval_cp, last_drawn_arrow, manual_side, preferred_move_method
            move_count = 0
            last_fen = ""
            tracking_board = None
            trusted_turn_history = False
            last_stable_placement = None
            pending_placement = None
            pending_placement_count = 0
            pending_transition_placement = None
            anim_wait_count = 0
            pending_retry = None
            rejected_moves_for_fen.clear()
            last_eval_cp = None
            last_drawn_arrow = None
            preferred_move_method = "click"
            if reset_side:
                manual_side = None

        def last_fen_reset():
            nonlocal last_fen, pending_retry
            last_fen = ""
            pending_retry = None

        def sq_to_coords(sq, flipped):
            f, r = ord(sq[0]) - 97, 8 - int(sq[1])
            return (7 - f, 7 - r) if flipped else (f, r)

        try:
            while True:
                try:
                    live_pages = [pg for pg in ctx.pages if not pg.is_closed()]
                    if not live_pages:
                        print("[*] Browser window closed. Shutting down Nikk Engine...")
                        break

                    if pending_action:
                        action = pending_action
                        pending_action = None
                        target_pg = live_pages[0]
                        if action == "clear_arrow":
                            for frm in target_pg.frames:
                                try:
                                    await frm.evaluate(CLEAR_ARROW_JS)
                                except Exception:
                                    pass
                            last_drawn_arrow = None
                        elif action == "unlock_side":
                            for frm in target_pg.frames:
                                try:
                                    await frm.evaluate("() => { window.nikkLockedFlipped = undefined; window.nikkManualSide = false; }")
                                except Exception:
                                    pass
                            last_fen = ""
                            pending_retry = None
                        else:
                            reset_session_tracking(reset_side=True)
                            if action == "open_bot":
                                try:
                                    await target_pg.bring_to_front()
                                except Exception:
                                    pass
                                if "web.telegram.org" in (target_pg.url or ""):
                                    await target_pg.evaluate(
                                        """bot => {
                                            const h = '@' + bot;
                                            if (window.location.hash === '#' + h) {
                                                window.location.hash = '';
                                                setTimeout(() => { window.location.hash = h; }, 45);
                                            } else {
                                                window.location.hash = h;
                                            }
                                        }""",
                                        bot_username,
                                    )
                                else:
                                    await target_pg.goto(build_bot_chat_url(web_url, bot_username))
                            elif action == "switch_qr":
                                await clear_telegram_web_session(ctx, target_pg, web_url)
                                await target_pg.goto(web_url)
                                last_login_state = None
                        await asyncio.sleep(0.08)
                        continue

                    data = None
                    target_frame = None
                    active_page = None
                    fallback_err_data = None
                    fallback_err_frame = None
                    fallback_err_page = None

                    for current_page in live_pages:
                        try:
                            await current_page.evaluate(UI_JS)
                            await current_page.evaluate(
                                """({ side, auto, arrows, rand, elo, speed, depth, bot }) => {
                                    if (window.setEngineConfigUI) window.setEngineConfigUI(elo, speed, depth, bot);
                                    if (window.setSideUI) window.setSideUI(side || null);
                                    if (window.setAutoplayUI && window._nikkAutoplay !== auto) window.setAutoplayUI(auto);
                                    if (window.setArrowsUI && window._nikkArrows !== arrows) window.setArrowsUI(arrows);
                                    if (window.setRandomMoveUI && window._nikkRandomMove !== rand) window.setRandomMoveUI(rand);
                                }""",
                                {
                                    "side": manual_side,
                                    "auto": autoplay_enabled,
                                    "arrows": show_arrows,
                                    "rand": random_scheduler.enabled,
                                    "elo": engine.skill_level,
                                    "speed": engine.think_time,
                                    "depth": engine.max_depth,
                                    "bot": bot_username,
                                },
                            )
                        except Exception:
                            pass

                        # Scan child iframes (GameFactory / ChessKhello Mini Apps) BEFORE main Telegram shell so heavy chat DOM never slows down active game frames
                        ordered_frames = [f for f in current_page.frames if f != current_page.main_frame] + [current_page.main_frame]
                        for frame in ordered_frames:
                            try:
                                if frame != current_page.main_frame and (frame.url or "") == "about:blank":
                                    continue
                                if manual_side:
                                    parser_call = f"(() => {{ window.nikkIsFlipped = {'true' if manual_side == 'b' else 'false'}; window.nikkManualSide = true; return ({PARSER_JS})(); }})()"
                                else:
                                    parser_call = f"(() => {{ window.nikkManualSide = false; return ({PARSER_JS})(); }})()"

                                frame_data = await asyncio.wait_for(frame.evaluate(parser_call), timeout=1.0)
                                if frame_data and frame_data.get('fen'):
                                    data = frame_data
                                    target_frame = frame
                                    active_page = current_page
                                    break
                                if frame_data and frame_data.get('error') and not fallback_err_data:
                                    fallback_err_data = frame_data
                                    fallback_err_frame = frame
                                    fallback_err_page = current_page
                            except asyncio.TimeoutError:
                                continue
                            except Exception:
                                continue
                        if target_frame:
                            break

                    if not data and fallback_err_data:
                        data = fallback_err_data
                        target_frame = fallback_err_frame
                        active_page = fallback_err_page

                    if data and data.get('fen') and target_frame and active_page:
                        base_frame_url = (target_frame.url or "").split("#")[0].split("?")[0]
                        frame_key = f"{id(active_page)}|{base_frame_url}|{data.get('boardType', 'dom')}"
                        if last_board_frame_key and frame_key != last_board_frame_key:
                            print("[*] Switched chess board/bot frame -> resetting engine tracking cleanly.")
                            trace_log(f"Board frame switched: {last_board_frame_key} -> {frame_key}")
                            reset_session_tracking(reset_side=False)
                            try:
                                await target_frame.evaluate("() => { window.nikkIsFlipped = undefined; window.nikkLockedFlipped = undefined; window.nikkManualSide = false; }")
                                refreshed = await asyncio.wait_for(target_frame.evaluate(f"({PARSER_JS})()"), timeout=1.0)
                                if refreshed and refreshed.get('fen'):
                                    data = refreshed
                            except Exception:
                                pass
                        elif not last_board_frame_key:
                            trace_log(
                                f"Board attached: type={data.get('boardType','dom')} side={data.get('myColor')} flip={data.get('isFlipped')} turnDet={data.get('turnDetected')} myTurn={data.get('isMyTurn')} rect={data.get('debugRect','')} fen={data.get('fen')} url={base_frame_url}"
                            )
                        last_board_frame_key = frame_key

                    if not data:
                        no_data_count += 1
                        ui_page = active_page or live_pages[0]
                        if no_data_count == 5:
                            for frm in ui_page.frames:
                                try:
                                    await frm.evaluate("() => { document.querySelectorAll('[data-nikk-board=\"1\"]').forEach(el => { el.removeAttribute('data-nikk-board'); if (el.dataset && el.dataset.nikkBox) delete el.dataset.nikkBox; }); const a = document.getElementById('nikk-arrow'); if (a) a.remove(); }")
                                except Exception:
                                    pass
                        if no_data_count >= 20 and (last_fen != "" or last_stable_placement is not None):
                            print("[*] Board cleared. Ready for next game.")
                            reset_session_tracking(reset_side=True)
                            last_board_frame_key = None
                            for frm in ui_page.frames:
                                try:
                                    await frm.evaluate("() => { window.nikkIsFlipped = undefined; window.nikkLockedFlipped = undefined; window.nikkManualSide = false; }")
                                except Exception:
                                    pass

                        login_state = await detect_telegram_login_state(ui_page)
                        if login_state != last_login_state:
                            if login_state == "auth":
                                print("[*] Telegram Web QR Login active. Scan QR code with your Telegram mobile app.")
                            elif login_state == "logged_in":
                                print(f"[+] Telegram Web logged in! Click 'OPEN BOT' or launch @{bot_username} / any chess game.")
                            last_login_state = login_state

                        if tracking_board is None or no_data_count >= 20 or login_state == "auth":
                            if login_state == "auth":
                                await update_ui_status(ui_page, "SCAN QR CODE TO LOGIN", "#00f3ff", "TELEGRAM WEB • NO API ID NEEDED")
                            elif login_state == "logged_in":
                                await update_ui_status(ui_page, "READY • OPEN GAME", "#00e676", f"LOGGED IN • CLICK 'OPEN BOT' (@{bot_username})")
                            else:
                                await update_ui_status(ui_page, "WAITING FOR BOARD...", "#a78bfa")

                        await asyncio.sleep(0.07)
                        continue

                    no_data_count = 0
                    try:
                        p_count = data.get('piecesCount', 0)
                        if data.get('error'):
                            err_msg = f"{data['error']} (P: {p_count})"
                            await update_ui_status(active_page, err_msg, "#ff3b30")
                            await asyncio.sleep(0.06)
                            continue

                        # Resolve open promotion popup before parsing/analyzing next move
                        board_type = data.get('boardType', 'dom')
                        if data.get('gameOver'):
                            pending_retry = None
                            last_drawn_arrow = None
                            await update_ui_status(active_page, "GAME OVER", "#fbbf24")
                            if target_frame:
                                try:
                                    await target_frame.evaluate(CLEAR_ARROW_JS)
                                except Exception:
                                    pass
                            await asyncio.sleep(0.12)
                            continue
                        if data.get('hasPromoPopup') and target_frame and autoplay_enabled:
                            if await resolve_open_promotion(active_page, target_frame, "q", board_type=board_type):
                                trace_log(f"Promo popup auto-resolved ({board_type})")
                                await asyncio.sleep(0.08)
                                continue

                        # Skip transient mid-animation snapshots (longer window for GameFactory 500ms slide transitions)
                        max_anim_polls = 16 if board_type == "gamefactory" else 10
                        if data.get('isAnimating') and anim_wait_count < max_anim_polls:
                            anim_wait_count += 1
                            await asyncio.sleep(random_scheduler.sample_loop_delay(0.04))
                            continue
                        anim_wait_count = 0

                        fen = data['fen']
                        screen_placement = fen.split(' ')[0]
                        my_color = data.get('myColor', 'w')
                        my_chess_color = chess.WHITE if my_color == 'w' else chess.BLACK
                        myColorText = "WHITE" if my_color == 'w' else "BLACK"

                        if tracking_board is None:
                            if screen_placement == "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR":
                                tracking_board = chess.Board()
                                trusted_turn_history = True
                            else:
                                tracking_board = chess.Board(reconstruct_fen_with_castling(fen))
                                trusted_turn_history = bool(data.get("turnDetected"))
                            last_stable_placement = screen_placement
                            pending_placement = None
                            pending_placement_count = 0
                            pending_transition_placement = None
                            rejected_moves_for_fen.clear()
                        elif screen_placement == "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR" and tracking_board.fen().split(' ')[0] != "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR":
                            move_count = 0
                            last_fen = ""
                            last_eval_cp = None
                            pending_retry = None
                            rejected_moves_for_fen.clear()
                            last_drawn_arrow = None
                            tracking_board = chess.Board()
                            trusted_turn_history = True
                            last_stable_placement = screen_placement
                            pending_placement = None
                            pending_placement_count = 0
                            pending_transition_placement = None
                        elif screen_placement != tracking_board.fen().split(' ')[0]:
                            if screen_placement != pending_transition_placement:
                                pending_transition_placement = screen_placement
                                pending_placement = None
                                pending_placement_count = 0
                                await asyncio.sleep(0.025)
                                continue

                            ply = match_legal_transition(tracking_board, screen_placement)
                            if ply > 0:
                                trusted_turn_history = True
                                last_stable_placement = screen_placement
                                pending_placement = None
                                pending_placement_count = 0
                                pending_transition_placement = None
                                pending_retry = None
                                rejected_moves_for_fen.clear()
                            else:
                                if screen_placement == pending_placement:
                                    pending_placement_count += 1
                                else:
                                    pending_placement = screen_placement
                                    pending_placement_count = 1

                                if pending_placement_count < 2:
                                    await asyncio.sleep(random_scheduler.sample_loop_delay(0.04))
                                    continue

                                inferred_turn = infer_turn_from_diff(last_stable_placement, screen_placement)
                                castling = get_castling_rights_from_placement(screen_placement)
                                if inferred_turn is not None:
                                    turn_char = 'w' if inferred_turn == chess.WHITE else 'b'
                                    trusted_turn_history = True
                                else:
                                    turn_char = fen.split(' ')[1]
                                    trusted_turn_history = bool(data.get("turnDetected"))
                                print(f"[*] Board resynced mid-game (turn={'WHITE' if turn_char == 'w' else 'BLACK'})")
                                trace_log(f"Resync [{board_type}]: turn={turn_char} inferred={inferred_turn is not None} fen={screen_placement}")
                                tracking_board = chess.Board(f"{screen_placement} {turn_char} {castling} - 0 1")
                                last_stable_placement = screen_placement
                                pending_placement = None
                                pending_placement_count = 0
                                pending_transition_placement = None
                                pending_retry = None
                                rejected_moves_for_fen.clear()
                        else:
                            pending_transition_placement = None

                        # Authoritative turn check
                        if trusted_turn_history:
                            isMyTurn = (tracking_board.turn == my_chess_color)
                        else:
                            isMyTurn = bool(data.get('isMyTurn', False))
                            expected_turn = my_chess_color if isMyTurn else (chess.BLACK if my_chess_color == chess.WHITE else chess.WHITE)
                            if tracking_board.turn != expected_turn:
                                tracking_board.turn = expected_turn

                        await safe_page_eval(
                            active_page,
                            """({ sideTxt, movesTxt }) => {
                                const el = document.getElementById('nikk-side-info');
                                if (el) el.innerText = sideTxt;
                                const mv = document.getElementById('nikk-moves');
                                if (mv) mv.innerText = movesTxt;
                            }""",
                            {
                                "sideTxt": f"YOU: {myColorText} | P: {p_count}",
                                "movesTxt": str(len(tracking_board.move_stack)),
                            },
                        )

                        current_tracking_fen = tracking_board.fen()
                        if tracking_board.is_game_over():
                            if current_tracking_fen != last_fen:
                                last_fen = current_tracking_fen
                                pending_retry = None
                                await update_ui_status(active_page, "GAME OVER", "#fbbf24")
                                try:
                                    await target_frame.evaluate(CLEAR_ARROW_JS)
                                except Exception:
                                    pass
                            await asyncio.sleep(0.1)
                            continue

                        if current_tracking_fen != last_fen:
                            start_time = time.time()
                            move = None
                            score = None
                            depth = 0
                            excluded = rejected_moves_for_fen.get(screen_placement, set())

                            if isMyTurn:
                                await update_ui_status(active_page, "THINKING...", "#00f3ff")
                                is_critical = (
                                    tracking_board.is_check()
                                    or len(tracking_board.piece_map()) <= 12
                                    or (last_eval_cp is not None and abs(last_eval_cp) <= 250)
                                )
                                res = await engine.get_best_move(current_tracking_fen, exclude_moves=excluded, critical=is_critical)
                                move = res["move"]
                                score = res["score"]
                                depth = res["depth"]
                                if not move or move.startswith("ERROR:"):
                                    await update_ui_status(active_page, move or "RETRYING ENGINE...", "#ff3b30")
                                    await asyncio.sleep(0.2)
                                    continue
                            else:
                                try:
                                    async def _opp_board_moved():
                                        try:
                                            chk = await asyncio.wait_for(
                                                target_frame.evaluate(
                                                    f"(() => {{ const r = ({PARSER_JS})(); return !!(r && r.fen && r.fen.split(' ')[0] !== {json.dumps(screen_placement)}); }})()"
                                                ),
                                                timeout=0.35,
                                            )
                                            return bool(chk)
                                        except Exception:
                                            return False
                                    res = await engine.ponder_opponent_turn(current_tracking_fen, check_board_changed=_opp_board_moved)
                                    score = res["score"]
                                    depth = res["depth"]
                                except Exception:
                                    pass

                            calc_time = time.time() - start_time

                            # Non-fatal HUD updates
                            eval_label, white_pct = compute_eval_ui(score)
                            await safe_page_eval(
                                active_page,
                                "({ label, pct }) => { if (window.setEvalUI) window.setEvalUI(label, pct); }",
                                {"label": eval_label, "pct": white_pct},
                            )

                            mate_status = get_mate_status(score, isMyTurn, my_color)
                            if mate_status:
                                await safe_page_eval(
                                    active_page,
                                    """({ txt, flicker }) => {
                                        const mEl = document.getElementById('nikk-mate');
                                        if (mEl) {
                                            mEl.innerText = txt;
                                            mEl.style.color = '#ff3b30';
                                            if (flicker) mEl.classList.add('flicker-spooky');
                                            else mEl.classList.remove('flicker-spooky');
                                        }
                                    }""",
                                    {"txt": mate_status, "flicker": "LOSE" in mate_status},
                                )
                            else:
                                await safe_page_eval(
                                    active_page,
                                    """() => {
                                        const mEl = document.getElementById('nikk-mate');
                                        if (mEl) {
                                            mEl.innerText = 'NONE';
                                            mEl.style.color = '#fbbf24';
                                            mEl.classList.remove('flicker-spooky');
                                        }
                                    }""",
                                )

                            curr_eval_cp = score_to_cp(score)
                            blunder_msg = "STABLE"
                            blunder_color = "#00e676"
                            if last_eval_cp is not None:
                                delta = curr_eval_cp - last_eval_cp
                                played_by_white = (tracking_board.turn == chess.BLACK)
                                b_type, is_we, diff = check_blunder(delta, played_by_white, my_color)
                                blunder_msg, blunder_color = format_blunder_message(b_type, is_we, diff)
                            last_eval_cp = curr_eval_cp

                            await safe_page_eval(
                                active_page,
                                """({ txt, color, flicker }) => {
                                    const bEl = document.getElementById('nikk-blunder');
                                    if (bEl) {
                                        bEl.innerText = txt;
                                        bEl.style.color = color;
                                        if (flicker) bEl.classList.add('flicker-spooky');
                                        else bEl.classList.remove('flicker-spooky');
                                    }
                                }""",
                                {"txt": blunder_msg, "color": blunder_color, "flicker": ("BLUNDER" in blunder_msg or "Mistake" in blunder_msg)},
                            )

                            opening_name = get_opening_from_moves(tracking_board)
                            if opening_name:
                                await safe_page_eval(
                                    active_page,
                                    "({ txt }) => { const oEl = document.getElementById('nikk-opening'); if (oEl) oEl.innerText = txt; }",
                                    {"txt": opening_name},
                                )

                            if isMyTurn and move:
                                print(f"[🔥] Best Move: {move} (D{depth}, {calc_time:.2f}s)")
                                trace_log(f"BestMove [{board_type}]: {move} side={my_color} flip={data.get('isFlipped')} fen={current_tracking_fen}")
                                depth_status = "LOCKED" if engine.max_depth > 0 else "MAX"
                                await safe_page_eval(
                                    active_page,
                                    """({ moveStr, depthText }) => {
                                        const st = document.getElementById('nikk-status');
                                        if (st) st.innerText = 'MOVE: ' + moveStr.toUpperCase();
                                        const dp = document.getElementById('nikk-depth');
                                        if (dp) dp.innerText = depthText;
                                        const dot = document.getElementById('nikk-status-dot');
                                        if (dot) {
                                            dot.style.backgroundColor = '#00f3ff';
                                            dot.style.boxShadow = '0 0 12px #00f3ff';
                                        }
                                    }""",
                                    {"moveStr": move, "depthText": f"D{depth} ({calc_time:.2f}s)"},
                                )

                                move_count += 1
                                fx, fy = sq_to_coords(move[:2], data['isFlipped'])
                                tx, ty = sq_to_coords(move[2:4], data['isFlipped'])
                                promo_char = move[4].lower() if len(move) >= 5 else None
                                arrow_color = "rgba(0, 243, 255, 0.88)"
                                last_drawn_arrow = {"x1": fx, "y1": fy, "x2": tx, "y2": ty, "color": arrow_color}

                                if target_frame and show_arrows:
                                    try:
                                        await target_frame.evaluate(DRAW_ARROW_JS, last_drawn_arrow)
                                        last_arrow_sync_ts = time.time()
                                    except Exception:
                                        pass

                                last_fen = current_tracking_fen
                                if autoplay_enabled and target_frame:
                                    should_execute = True
                                    if random_scheduler.enabled:
                                        async def _wait_status(rem_s):
                                            await update_ui_status(active_page, f"WAIT {rem_s:.1f}s • {move.upper()}", "#fbbf24")
                                        async def _wait_abort():
                                            if not autoplay_enabled or active_page.is_closed():
                                                return True
                                            try:
                                                chk = await asyncio.wait_for(
                                                    target_frame.evaluate(f"(() => {{ const r = ({PARSER_JS})(); return !!(r && r.fen && r.fen.split(' ')[0] !== {json.dumps(screen_placement)}); }})()"),
                                                    timeout=0.35,
                                                )
                                                return bool(chk)
                                            except Exception:
                                                return False
                                        should_execute = await random_scheduler.wait_before_move(
                                            calc_time_s=calc_time,
                                            status_cb=_wait_status,
                                            abort_cb=_wait_abort,
                                        )
                                        if should_execute and autoplay_enabled:
                                            await update_ui_status(active_page, f"MOVE: {move.upper()}", "#00f3ff")
                                    if should_execute and autoplay_enabled:
                                        executed, used_method = await execute_chess_move(
                                            active_page, target_frame, fx, fy, tx, ty,
                                            screen_placement, promo_char=promo_char,
                                            pre_delay_s=pre_delay_s, post_delay_s=post_delay_s,
                                            preferred_method=preferred_move_method,
                                            board_type=board_type,
                                            random_scheduler=random_scheduler,
                                        )
                                    else:
                                        executed, used_method = False, None
                                    if executed:
                                        if used_method and board_type != "gamefactory":
                                            preferred_move_method = used_method
                                        print(f"[✓] Move Executed ({used_method}): {move}")
                                        trace_log(f"Move executed [{board_type}/{used_method}]: {move}")
                                        pending_retry = None
                                    elif should_execute and autoplay_enabled:
                                        print(f"[!] Move {move} not confirmed yet, scheduling auto-retry...")
                                        trace_log(f"Move unconfirmed [{board_type}]: {move} fen={screen_placement} myTurn={isMyTurn} turnDet={data.get('turnDetected')}")
                                        pending_retry = {
                                            "fen": current_tracking_fen,
                                            "move": move,
                                            "fx": fx, "fy": fy, "tx": tx, "ty": ty,
                                            "promo": promo_char,
                                            "ts": time.time(),
                                            "attempts": 1,
                                        }
                            else:
                                last_fen = current_tracking_fen
                                pending_retry = None
                                last_drawn_arrow = None
                                await update_ui_status(active_page, "OPPONENT TURN", "#ff2a85")
                                if target_frame:
                                    try:
                                        await target_frame.evaluate(CLEAR_ARROW_JS)
                                    except Exception:
                                        pass
                        else:
                            now = time.time()
                            if isMyTurn and show_arrows and last_drawn_arrow and target_frame and (now - last_arrow_sync_ts >= 0.45):
                                try:
                                    has_arrow = await target_frame.evaluate("() => !!document.getElementById('nikk-arrow')")
                                    if not has_arrow:
                                        await target_frame.evaluate(DRAW_ARROW_JS, last_drawn_arrow)
                                    last_arrow_sync_ts = now
                                except Exception:
                                    pass

                            if isMyTurn and autoplay_enabled and pending_retry and pending_retry["fen"] == current_tracking_fen:
                                wait_interval = random_scheduler.sample_action_delay(
                                    0.65 if pending_retry["attempts"] < 3 else 1.25,
                                    min_extra_s=0.15,
                                    max_extra_s=0.85,
                                )
                                if (now - pending_retry["ts"]) >= wait_interval:
                                    # After 2 failed attempts, only exclude castling moves if invalid castling rights; never ban normal best moves
                                    if pending_retry["attempts"] == 2:
                                        if not trusted_turn_history and data.get("turnDetected") and not data.get("isMyTurn"):
                                            print("[*] Self-healing turn sync -> switching to OPPONENT TURN.")
                                            trace_log(f"SelfHealTurn [{board_type}]: opp fen={screen_placement}")
                                            tracking_board.turn = chess.BLACK if my_chess_color == chess.WHITE else chess.WHITE
                                            pending_retry = None
                                            last_fen = ""
                                            continue

                                        rej_move = pending_retry["move"]
                                        if rej_move in ("e1g1", "e1c1", "e8g8", "e8c8"):
                                            print(f"[!] Castling {rej_move} rejected by board; stripping castling rights & picking alternative...")
                                            rej_set = rejected_moves_for_fen.setdefault(screen_placement, set())
                                            rej_set.add(rej_move)
                                            if rej_move in ("e1g1", "e1c1"):
                                                tracking_board.castling_rights &= ~(chess.BB_H1 | chess.BB_A1)
                                            else:
                                                tracking_board.castling_rights &= ~(chess.BB_H8 | chess.BB_A8)
                                            pending_retry = None
                                            last_fen = ""
                                            continue

                                    pending_retry["attempts"] += 1
                                    pending_retry["ts"] = now
                                    print(f"[↻] Retrying move execution (attempt {pending_retry['attempts']}): {pending_retry['move']}")
                                    executed, used_method = await execute_chess_move(
                                        active_page,
                                        target_frame,
                                        pending_retry["fx"],
                                        pending_retry["fy"],
                                        pending_retry["tx"],
                                        pending_retry["ty"],
                                        screen_placement,
                                        promo_char=pending_retry["promo"],
                                        pre_delay_s=pre_delay_s,
                                        post_delay_s=post_delay_s,
                                        preferred_method=preferred_move_method,
                                        board_type=board_type,
                                        random_scheduler=random_scheduler,
                                    )
                                    if executed:
                                        if used_method and board_type != "gamefactory":
                                            preferred_move_method = used_method
                                        print(f"[✓] Retry Move Executed ({used_method}): {pending_retry['move']}")
                                        trace_log(f"Retry executed [{board_type}/{used_method}]: {pending_retry['move']}")
                                        pending_retry = None

                    except Exception as play_err:
                        print(f"[!] Playback loop warning: {type(play_err).__name__}: {play_err}")
                        trace_log(f"Playback warning: {type(play_err).__name__}: {play_err}")

                    await asyncio.sleep(random_scheduler.sample_loop_delay(0.04))
                except Exception as loop_err:
                    if "TargetClosedError" in type(loop_err).__name__ or not ctx.pages:
                        print("[*] Browser closed. Exiting...")
                        break
                    await asyncio.sleep(0.05)
        finally:
            await engine.close()

if __name__ == '__main__':
    import multiprocessing
    multiprocessing.freeze_support()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Nikk Engine stopped by user.")
    except Exception as fatal_err:
        print(f"[!] Fatal error: {fatal_err}")
        if getattr(sys, "frozen", False) and os.name == "nt":
            try:
                import ctypes
                ctypes.windll.user32.MessageBoxW(
                    0,
                    f"Nikk Chess Engine failed to launch:\n\n{fatal_err}",
                    "Nikk Chess Engine",
                    0x10,
                )
            except Exception:
                pass
