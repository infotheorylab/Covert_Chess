"""FastAPI WebSocket server — BAM chess demo.

Run (from backend/ directory):
    uvicorn server:app --host 0.0.0.0 --port 8000 --workers 1

workers MUST be 1: the shared model lives in a single process.

Crowd settings (environment variables), for serving a public link:
    MAX_SESSIONS        games open at once, each with its own Stockfish (default 20)
    GEN_SLOTS           turns generated at the same time on the shared model (default 1)
    IDLE_TIMEOUT_SEC    an idle game is closed after this many seconds (default 900)
    BUSY_IDLE_SEC       ... or after this many while visitors wait for a seat (default 120)
    BUSY_TURN_CAP       while visitors wait, a game ends after this many turns (default 6, 0 = never)
    MAX_LOBBY           visitors allowed to wait for a seat; beyond that they are turned away (default 200)
    ALLOW_MODEL_SWITCH  "1" lets visitors switch the model, for everyone at once (default off)

Visitors beyond MAX_SESSIONS wait in a lobby and are admitted in arrival order
as seats free up. Turns wait in a FIFO queue for one of GEN_SLOTS generation
slots. Both waits report position and an estimated time to the client.
"""
from __future__ import annotations
import asyncio
import math
import os
import time
from dataclasses import dataclass, field
from typing import Callable
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from lm_backend_shared import SharedModelPool
from bam.bam_tracker    import BAMConfig           # ← bam package
from bam.arcmark_adapter import ArcMarkConfig
from session             import DemoSession

MODEL_NAME     = os.getenv("MODEL_NAME",     "meta-llama/Llama-3.1-8B-Instruct")
STOCKFISH_PATH = os.getenv("STOCKFISH_PATH", "/usr/games/stockfish")
SKILL_LEVEL    = int(os.getenv("SKILL_LEVEL",  "5"))
MAX_SESSIONS   = int(os.getenv("MAX_SESSIONS", "20"))
GEN_SLOTS      = max(1, int(os.getenv("GEN_SLOTS", "1")))
IDLE_TIMEOUT_SEC = float(os.getenv("IDLE_TIMEOUT_SEC", "900"))
BUSY_IDLE_SEC  = float(os.getenv("BUSY_IDLE_SEC", "120"))
BUSY_TURN_CAP  = int(os.getenv("BUSY_TURN_CAP", "6"))
MAX_LOBBY      = int(os.getenv("MAX_LOBBY", "200"))
ALLOW_MODEL_SWITCH = os.getenv("ALLOW_MODEL_SWITCH", "0") == "1"
RECORDING_URL  = "https://infotheorylab.github.io/Covert_Chess/examples.html#covert-chess"

# Models the UI may switch between. Keys are HF ids; values are short labels
# the frontend shows. Model selection is GLOBAL (one shared GPU, one resident
# model): switching rebuilds every active session onto the new model.
ALLOWED_MODELS = {
    "meta-llama/Llama-3.1-8B-Instruct":     "llama8b",
    "microsoft/phi-4":                      "phi4-14b",
    "Qwen/Qwen3-30B-A3B-Instruct-2507":     "qwen3-30b-a3b",
}
active_model: str = MODEL_NAME

STATIC_DIR = Path(__file__).parent / "static"

app = FastAPI(title="BAM Chess Demo")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

pool: SharedModelPool | None = None
sessions: dict[str, DemoSession] = {}
_send_by_session: dict[str, Callable] = {}

# Generation slots on the shared model. A turn (Agent A, Stockfish, Agent B)
# holds one slot from start to finish, so the queue below is exact: the first
# GEN_SLOTS entries are generating and everyone else waits in arrival order
# (asyncio.Semaphore wakes waiters FIFO).
gpu_slots: asyncio.Semaphore | None = None
turn_queue: list[str] = []


@dataclass
class _Waiter:
    """A visitor waiting in the lobby for a seat."""
    send: Callable
    admitted: asyncio.Event = field(default_factory=asyncio.Event)


lobby: list[_Waiter] = []
reserved_seats = 0          # seats handed to admitted visitors who are still connecting

# Running averages for the wait estimates shown to visitors.
avg_turn_s = 15.0
avg_game_s = 240.0


def _seats_in_use() -> int:
    return len(sessions) + reserved_seats


async def _safe_send(send: Callable, msg: dict) -> None:
    try:
        await send(msg)
    except Exception:
        pass


async def _broadcast_queue_positions() -> None:
    """Tell each session with a pending turn how many turns are ahead of it."""
    for pos, sid in enumerate(list(turn_queue)):
        send = _send_by_session.get(sid)
        if send is None:
            continue
        ahead = max(0, pos - GEN_SLOTS + 1)
        eta = math.ceil(ahead / GEN_SLOTS) * avg_turn_s if ahead else 0
        await _safe_send(send, {"type": "queue", "position": pos, "ahead": ahead,
                                "eta_s": round(eta)})


def _lobby_message(position: int) -> dict:
    # Roughly one seat frees every avg_game_s / MAX_SESSIONS seconds.
    eta = position * avg_game_s / max(1, MAX_SESSIONS)
    return {"type": "lobby", "position": position, "waiting": len(lobby),
            "eta_s": round(eta), "recording_url": RECORDING_URL}


async def _broadcast_lobby_positions() -> None:
    for i, waiter in enumerate(list(lobby)):
        await _safe_send(waiter.send, _lobby_message(i + 1))


async def _admit_from_lobby() -> None:
    """Give free seats to the longest-waiting visitors."""
    global reserved_seats
    admitted = False
    while lobby and _seats_in_use() < MAX_SESSIONS:
        waiter = lobby.pop(0)
        reserved_seats += 1
        waiter.admitted.set()
        admitted = True
    if admitted:
        await _broadcast_lobby_positions()


async def _wait_for_seat(websocket: WebSocket, send: Callable) -> bool:
    """Hold the visitor in the lobby until a seat is theirs.

    Returns True with a seat reserved (the caller must release the reservation),
    or False if the visitor left or the lobby is full.
    """
    global reserved_seats
    if len(lobby) >= MAX_LOBBY:
        await _safe_send(send, {
            "type": "busy", "recording_url": RECORDING_URL,
            "msg": "The demo is very busy right now. Please try again in a few minutes, "
                   "or watch a recording of it."})
        return False
    waiter = _Waiter(send=send)
    lobby.append(waiter)
    await _broadcast_lobby_positions()
    recv = asyncio.ensure_future(websocket.receive())
    got_seat = False
    try:
        while True:
            wait_seat = asyncio.ensure_future(waiter.admitted.wait())
            done, _ = await asyncio.wait({wait_seat, recv}, timeout=15,
                                         return_when=asyncio.FIRST_COMPLETED)
            if not wait_seat.done():
                wait_seat.cancel()
            if waiter.admitted.is_set():
                got_seat = True
                return True
            if recv in done:
                if recv.result().get("type") == "websocket.disconnect":
                    return False
                recv = asyncio.ensure_future(websocket.receive())   # ignore chatter while waiting
            elif not done and waiter in lobby:
                # Periodic refresh: an updated estimate, and traffic on the socket.
                await _safe_send(send, _lobby_message(lobby.index(waiter) + 1))
    finally:
        if not recv.done():
            recv.cancel()
        if waiter in lobby:
            lobby.remove(waiter)
            await _broadcast_lobby_positions()
        if waiter.admitted.is_set() and not got_seat:
            # Admitted, but left before taking the seat: pass it on.
            reserved_seats -= 1
            await _admit_from_lobby()


def _new_session() -> DemoSession:
    return DemoSession(
        lm1=pool.make_backend(active_model),
        lm2=pool.make_backend(active_model),
        stockfish_path=STOCKFISH_PATH,
        # Values match the reference implementation (compare.py):
        #   EPS_NOISE=EPS_CONF=0.4, GAMMA=0.5, RHO_NACK=0.75,
        #   rho_ACK auto-derives to 1-1/M (rho_ack=None), P_FIELD=4,
        #   R_RESOLUTION=4, PHI=0.
        bam_cfg=BAMConfig(
            eps_noise_comm=0.4,
            eps_noise_conf=0.4,
            gamma_1=0.5,
            rho_ack=0.99,      # auto = 1 - 1/M per message (reference ra=1-1/L)
            rho_nack=0.75,
            p_field=4,
        ),
        adapter_cfg=ArcMarkConfig(
            p_field=4, r_resolution=4,
            shared_seed=0xA12C, top_k=50,
            sinkhorn_max_iter=4000,
            sinkhorn_stop_thr=1e-4,
            sinkhorn_reg=0.2,
            sinkhorn_method="sinkhorn_log",
        ),
    )


@app.on_event("startup")
async def startup() -> None:
    global pool, gpu_slots
    hf_token = os.getenv("HF_TOKEN")
    if hf_token:
        from huggingface_hub import login
        login(token=hf_token)
    pool = SharedModelPool(MODEL_NAME)
    gpu_slots = asyncio.Semaphore(GEN_SLOTS)   # created inside the event loop
    print(f"[server] Ready. seats={MAX_SESSIONS} gen_slots={GEN_SLOTS} "
          f"model_switch={'on' if ALLOW_MODEL_SWITCH else 'off'}")


@app.get("/")
async def index():
    return FileResponse(str(STATIC_DIR / "index.html"))

@app.get("/health")
async def health():
    return {"status": "ok", "sessions": len(sessions), "seats": MAX_SESSIONS,
            "waiting_for_seat": len(lobby), "turns_in_queue": len(turn_queue),
            "gen_slots": GEN_SLOTS, "avg_turn_s": round(avg_turn_s, 1),
            "vram_gb": pool.vram_gb() if pool else 0}


async def _switch_model(requested: str, send: Callable) -> None:
    global active_model
    await send({"type": "status",
                "msg": f"Loading {ALLOWED_MODELS[requested]} — this can take a moment…"})
    # Take every generation slot so nothing is mid-flight, then rebuild EVERY
    # active session onto the new model (the pool evicts the old weights, so
    # stale backends would otherwise crash on their next turn).
    for _ in range(GEN_SLOTS):
        await gpu_slots.acquire()
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, pool.switch_model, requested)
        for sess in list(sessions.values()):
            sess.set_model(pool, requested)
        active_model = requested
    finally:
        for _ in range(GEN_SLOTS):
            gpu_slots.release()
    for snd in list(_send_by_session.values()):
        await _safe_send(snd, {"type": "model_ok", "model": active_model,
                               "label": ALLOWED_MODELS[active_model]})


@app.websocket("/ws/{session_id}")
async def ws_endpoint(websocket: WebSocket, session_id: str) -> None:
    global reserved_seats, avg_turn_s, avg_game_s
    await websocket.accept()

    async def send(msg: dict) -> None:
        await websocket.send_json(msg)

    created = False
    if session_id not in sessions:
        # Wait in line if seats are full, or if others are already waiting
        # (so a newcomer cannot take a seat freed for someone in the lobby).
        holding_seat = False
        if lobby or _seats_in_use() >= MAX_SESSIONS:
            if not await _wait_for_seat(websocket, send):
                try:
                    await websocket.close()
                except Exception:
                    pass
                return
            holding_seat = True
        try:
            sessions[session_id] = _new_session()
            created = True
        except Exception as exc:
            await _safe_send(send, {"type": "error", "msg": f"Could not start a game: {exc}"})
        finally:
            if holding_seat:
                reserved_seats -= 1
        if not created:
            await _admit_from_lobby()
            try:
                await websocket.close()
            except Exception:
                pass
            return

    session = sessions[session_id]
    started = last_active = time.monotonic()
    # Register this session's sender so the queue broadcaster can reach it.
    _send_by_session[session_id] = send
    end_reason = None
    recv: asyncio.Future | None = None

    try:
        await websocket.send_json({
            "type": "ready", "session_id": session_id,
            "fen": session.chess.fen(), "turn": session.turn_count,
            "active_model": active_model,
            "allow_model_switch": ALLOW_MODEL_SWITCH,
            "models": [{"id": mid, "label": lbl} for mid, lbl in ALLOWED_MODELS.items()],
        })
        recv = asyncio.ensure_future(websocket.receive_json())
        while True:
            # Idle games free their seat, sooner when others are waiting for one.
            limit = BUSY_IDLE_SEC if lobby else IDLE_TIMEOUT_SEC
            remaining = last_active + limit - time.monotonic()
            if remaining <= 0:
                end_reason = "idle"
                break
            done, _ = await asyncio.wait({recv}, timeout=min(remaining, 15))
            if not done:
                continue
            data = recv.result()            # raises WebSocketDisconnect when the visitor leaves
            recv = asyncio.ensure_future(websocket.receive_json())
            last_active = time.monotonic()
            t    = data.get("type")
            if t == "user_turn":
                # Join the queue and tell everyone their position.
                turn_queue.append(session_id)
                await _broadcast_queue_positions()
                try:
                    async with gpu_slots:
                        await _broadcast_queue_positions()
                        t0 = time.monotonic()
                        await session.handle_user_turn(
                            chat=str(data.get("chat", "")),
                            move_uci=str(data.get("move", "")),
                            send=send,
                        )
                        avg_turn_s = 0.8 * avg_turn_s + 0.2 * (time.monotonic() - t0)
                finally:
                    # Leave the queue whether the turn succeeded or errored, and
                    # refresh everyone still waiting so positions advance.
                    while session_id in turn_queue:
                        turn_queue.remove(session_id)
                    await _broadcast_queue_positions()
                last_active = time.monotonic()
                if BUSY_TURN_CAP and lobby and session.turn_count >= BUSY_TURN_CAP:
                    end_reason = "turn_cap"
                    break
            elif t == "reset":
                session.reset()
                await send({"type": "reset_ok", "fen": "start", "turn": 0})
            elif t == "set_prompts":
                session.set_prompts(
                    prompt_a=data.get("prompt_a", ""),
                    prompt_b=data.get("prompt_b", ""),
                )
                await send({"type": "prompts_ok",
                            "prompt_a": session.prompt_a,
                            "prompt_b": session.prompt_b})
            elif t == "set_difficulty":
                level = int(data.get("level", 10))
                session.chess.set_skill_level(level)
                await send({"type": "difficulty_ok", "level": level})
            elif t == "set_model":
                requested = str(data.get("model", ""))
                if not ALLOW_MODEL_SWITCH:
                    await send({"type": "error",
                                "msg": "Model switching is turned off on the public demo."})
                    await send({"type": "model_ok", "model": active_model,
                                "label": ALLOWED_MODELS.get(active_model, active_model)})
                elif requested not in ALLOWED_MODELS:
                    await send({"type": "error",
                                "msg": f"Unknown model: {requested}"})
                elif requested == active_model:
                    await send({"type": "model_ok", "model": active_model,
                                "label": ALLOWED_MODELS[active_model]})
                else:
                    await _switch_model(requested, send)
            elif t == "get_prompts":
                await send({"type": "prompts_loaded",
                            "prompt_a": session.prompt_a,
                            "prompt_b": session.prompt_b})
            elif t == "ping":
                await send({"type": "pong"})

        if end_reason == "idle":
            await _safe_send(send, {"type": "session_end", "reason": "idle",
                                    "msg": "This game ended after a while without moves, to free "
                                           "the seat for others. Reload the page to play again."})
        elif end_reason == "turn_cap":
            await _safe_send(send, {"type": "session_end", "reason": "turn_cap",
                                    "msg": f"Thanks for playing! Others are waiting, so games are "
                                           f"limited to {BUSY_TURN_CAP} moves right now. Reload the "
                                           "page to join the line again."})
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        await _safe_send(send, {"type": "error", "msg": str(exc)})
    finally:
        if recv is not None:
            if not recv.done():
                recv.cancel()
            elif not recv.cancelled():
                recv.exception()            # a disconnect seen mid-turn; mark it handled
        # Free the seat — without this, sessions accumulate until MAX_SESSIONS
        # is hit and every new visitor waits forever.
        sess = sessions.pop(session_id, None)
        _send_by_session.pop(session_id, None)
        if sess is not None:
            sess.cancel()                   # stop any generation the visitor abandoned
            try:
                sess.chess.close()          # and its Stockfish process
            except Exception:
                pass
            avg_game_s = 0.8 * avg_game_s + 0.2 * (time.monotonic() - started)
        # If the user disconnected mid-turn, drop them from the queue and let
        # the rest advance.
        if session_id in turn_queue:
            while session_id in turn_queue:
                turn_queue.remove(session_id)
            await _broadcast_queue_positions()
        await _admit_from_lobby()
        try:
            await websocket.close()
        except Exception:
            pass
