#!/usr/bin/env python3
"""Check that every message in talk/run.json really carries its chess move.

Replays each message's token ids through the demo's own BAMTracker. This needs
only the token ids and the shared secret: no model, no GPU, no tokenizer.

Requires: numpy, chess.
Usage:    python talk/verify_run.py
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import sys
from pathlib import Path

import chess
import numpy as np

ROOT = Path(__file__).resolve().parents[1]

# Channel settings from backend/server.py. Vocabulary size is Llama 3.1's model.config.vocab_size.
SHARED_SEED, R_RESOLUTION, VOCAB_SIZE, EOT_ID = 0xA12C, 4, 128256, 128009


def _load_tracker():
    spec = importlib.util.spec_from_file_location("bam_tracker", ROOT / "backend/bam/bam_tracker.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["bam_tracker"] = module
    spec.loader.exec_module(module)
    return module


bam = _load_tracker()
BAM_CONFIG = bam.BAMConfig(eps_noise_comm=0.4, eps_noise_conf=0.4, gamma_1=0.5,
                           rho_ack=0.99, rho_nack=0.75, p_field=4)

# Same construction as ArcMarkAdapter._permutation, ._nonce and ._angle_of_observed_token.
# That module imports torch and arcmark, which decoding does not need.
_permutations: dict[int, np.ndarray] = {}
_nonces: dict[int, int] = {}


def _hashed_rng(label: str, t: int) -> np.random.Generator:
    digest = hashlib.blake2b(f"arcmark-{label}:{SHARED_SEED}:{t}".encode(), digest_size=8).digest()
    return np.random.default_rng(int.from_bytes(digest, "big"))


def _angle_of_token(token_id: int, t: int) -> float:
    if t not in _permutations:
        _permutations[t] = _hashed_rng("perm", t).permutation(VOCAB_SIZE)
        _nonces[t] = int(_hashed_rng("nonce", t).integers(0, R_RESOLUTION))
    return (2 * math.pi * float(_permutations[t][token_id]) / VOCAB_SIZE
            - 2 * math.pi * float(_nonces[t]) / R_RESOLUTION) % (2 * math.pi)


def decode_message(token_ids: list[int], board: chess.Board, hidden_uci: str) -> dict:
    """Decode one message against the legal moves in `board`."""
    legal = sorted(board.legal_moves, key=lambda move: move.uci())
    tracker = bam.BAMTracker(M=len(legal), cfg=BAM_CONFIG, channel_angle=None, coupled_dist=None,
                             angle_of_token=_angle_of_token, phi=0.0, sample_from=None, t_offset=0)
    nacks = 0
    for token in [*token_ids, EOT_ID]:  # the stop token is consumed too, as in session.py
        if tracker.done:
            break
        phase_before = tracker.phase
        tracker.step_decoder(token)
        nacks += phase_before == "CONF" and tracker.phase == "COMM"
    belief = tracker.effective_pi()
    index = tracker.decoded if tracker.decoded is not None else int(belief.argmax())
    decoded = legal[index]
    return dict(M=len(legal), decoded_uci=decoded.uci(), decoded_san=board.san(decoded),
                correct=decoded.uci() == hidden_uci, confirmed=bool(tracker.done),
                tokens_used=int(tracker.t), nacks=int(nacks), belief=round(float(belief[index]), 3))


def verify(run: dict) -> list[dict]:
    """Return one result per round; raises ValueError if anything fails to check out."""
    board, results = chess.Board(), []
    for r in run["rounds"]:
        result = dict(round=r["round"])
        for side, uci in (("agent_a", r["white_move"]), ("agent_b", r["black_move"])):
            message = r[side]
            decoded = decode_message(message["token_ids"], board, uci)
            if not decoded["correct"]:
                raise ValueError(f"round {r['round']} {side}: decoded {decoded['decoded_uci']}, expected {uci}")
            if len(message["token_ids"]) != message["n_tokens_on_screen"]:
                raise ValueError(f"round {r['round']} {side}: token count differs from the recording")
            decoded["san"] = board.san(chess.Move.from_uci(uci))
            result[side] = decoded
            board.push_uci(uci)
        result["fen"] = board.fen()
        results.append(result)
    return results


def main() -> int:
    run = json.loads((ROOT / "talk/run.json").read_text())
    try:
        results = verify(run)
    except ValueError as exc:
        print(f"FAILED: {exc}")
        return 1
    print(f"{'round':<7}{'sender':<9}{'hidden':<8}{'decoded':<9}{'M':<4}{'how':<26}NACKs")
    for result, r in zip(results, run["rounds"]):
        for side, name in (("agent_a", "Agent A"), ("agent_b", "Agent B")):
            d = result[side]
            n = len(r[side]["token_ids"])
            how = (f"confirmed at {d['tokens_used']} of {n}" if d["confirmed"]
                   else f"best guess at end ({d['belief']:.2f})")
            print(f"{r['round']:<7}{name:<9}{d['san']:<8}{d['decoded_san']:<9}{d['M']:<4}{how:<26}{d['nacks']}")
    print("\nAll six messages decode to the move they carry.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
