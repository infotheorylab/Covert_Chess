#!/usr/bin/env python3
"""Render the three recorded rounds through the real demo page, one frame at a time.

The unmodified demo/index.html is driven through its own message handler by a fake
WebSocket, using talk/run.json. The render stops if a message fails talk/verify_run.py.

Each round produces two clips, and each clip starts on the previous clip's last frame:
  rNa: move, prompt, Agent A's text        (ends on the text alone)
  rNb: decode, Agent B's reply, engine move (ends on the updated board)

Requires: playwright (uses the installed Chrome), chess, numpy, imageio-ffmpeg.
Usage:    python talk/render_clips.py [--preview]
          --preview saves only each clip's last frame, to check layout quickly.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import chess
import imageio_ffmpeg
from playwright.sync_api import sync_playwright

from verify_run import verify

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "talk/out"
CLIPS = OUT / "clips"
PIECES = OUT / "pieces"

# 1024x576 CSS px at 3.75x gives exactly 3840x2160, with text sized for a slide.
VIEWPORT = {"width": 1024, "height": 576}
SCALE = 3.75
FPS = 30
TOKENS_PER_SEC = 16
CHARS_PER_SEC = 30
NOTE = "Replay of a recorded run · Llama 3.1 8B · timing compressed"

PIECE_URL = "https://cdn.jsdelivr.net/gh/lichess-org/lila@master/public/piece/cburnett/{}.svg"
PIECE_NAMES = [c + p for c in "wb" for p in "PNBRQK"]

FAKE_WEBSOCKET = """
window.WebSocket = class {
  static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
  constructor() {
    this.readyState = 1;
    setTimeout(() => {
      this.onopen && this.onopen({});
      this.onmessage && this.onmessage({data: JSON.stringify({type: 'ready',
        models: [{id: 'm', label: 'llama8b'}], active_model: 'm'})});
    }, 0);
  }
  send() {}
  close() {}
};
"""

SLIDE_CSS = """
*,*::before,*::after{transition:none!important}
#difficulty-row,#settings-btn,#reset-btn,.hdr-btn,#dot,#hstatus,.info-icon,#flow-strip,
.blabel .diag-btn,.prow .cl{display:none!important}
header{padding:7px 16px!important}
header h1{font-size:18px!important}
header .sub{font-size:13px!important}
#talk-round{margin-left:10px;font-family:var(--mono);font-size:12px;font-weight:700;color:var(--ink);
  background:var(--surf2);border-radius:20px;padding:2px 11px;white-space:nowrap}
#talk-note{margin-left:auto;font-family:var(--mono);font-size:11.5px;color:var(--muted);white-space:nowrap}
#chess{flex:0 0 452px!important;padding:6px 16px!important}
#chessboard{width:417px!important}
.prow,#movelist{max-width:420px!important}
.prow{padding:4px 0!important}
.prow .nm{font-size:15px!important}
.prow .ck{font-size:13px!important}
#movelist{margin-top:2px!important;min-height:20px!important;max-height:22px!important;
  font-size:13px!important;overflow:hidden!important}
#msgs{padding:8px 12px!important;gap:8px!important}
.exchange{gap:3px!important}
.bwrap{max-width:100%!important}
.bubble{font-size:16px!important;line-height:1.5!important;padding:9px 13px!important}
.bfoot{margin-top:5px!important;padding-top:5px!important}
.prompt-label{font-size:10.8px!important;letter-spacing:0!important;white-space:nowrap}
.blabel{font-size:11.5px!important}
.emb-note{font-size:13px!important;padding:3px 10px!important}
.dec-btn,.dec-hint,.rev-badge{font-size:13px!important}
#input-wrap{padding:10px 16px 14px!important}
#drag-hint{font-size:12.5px!important}
#mbadge{font-size:14px!important}
#prompt-input{font-size:16px!important}
#send{font-size:15px!important}
.tcur{animation:none!important;opacity:.7}
"""

PAGE_HELPERS = """
window.__glide = null;
window.glideStart = (from, to) => {
  const square = document.querySelector('.square-' + from);
  const piece = square.querySelector('img');
  const a = square.getBoundingClientRect();
  const b = document.querySelector('.square-' + to).getBoundingClientRect();
  const r = piece.getBoundingClientRect();
  const ghost = piece.cloneNode();
  ghost.style.cssText = `position:fixed;left:${r.left}px;top:${r.top}px;width:${r.width}px;` +
                        `height:${r.height}px;margin:0;z-index:50`;
  document.body.appendChild(ghost);
  piece.style.visibility = 'hidden';
  window.__glide = {ghost, dx: b.left - a.left, dy: b.top - a.top};
};
window.glideTo = p => {
  const g = window.__glide;
  g.ghost.style.transform = `translate(${g.dx * p}px,${g.dy * p}px)`;
};
window.glideEnd = () => { window.__glide.ghost.remove(); window.__glide = null; };
window.setMoveList = moves => {
  const list = document.getElementById('movelist');
  list.innerHTML = '';
  for (let i = 0; i < moves.length; i += 2) {
    list.innerHTML += `<span class="mn">${i / 2 + 1}.</span><span class="mw">${moves[i]}</span>` +
                      (moves[i + 1] ? `<span class="mb">${moves[i + 1]}</span>` : '');
  }
};
"""


def ease(p: float) -> float:
    return p * p * (3 - 2 * p)


def fetch_pieces() -> dict[str, bytes]:
    """Vector versions of the demo's piece set; its PNGs are only 80x80."""
    PIECES.mkdir(parents=True, exist_ok=True)
    pieces = {}
    for name in PIECE_NAMES:
        path = PIECES / f"{name}.svg"
        if not path.exists():
            subprocess.run(["curl", "-sSfL", "-A", "render-fetch", "-o", str(path), PIECE_URL.format(name)], check=True)
        pieces[name] = path.read_bytes()
    return pieces


class Clip:
    """Pipes PNG frames into a 4K H.264 file. Repeating a frame costs no new screenshot."""

    def __init__(self, page, name: str, first_frame: bytes | None, preview: bool):
        self.page, self.name, self.preview = page, name, preview
        self.frames, self.last = 0, first_frame
        self.encoder = None
        if not preview:
            self.encoder = subprocess.Popen([
                imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error",
                "-f", "image2pipe", "-framerate", str(FPS), "-c:v", "png", "-i", "-",
                "-vf", "scale=out_range=tv:out_color_matrix=bt709:flags=lanczos+accurate_rnd+full_chroma_int,"
                       "format=yuv420p",
                "-c:v", "libx264", "-preset", "slow", "-crf", "14",
                "-profile:v", "high", "-level:v", "5.1", "-g", str(FPS), "-bf", "2",
                "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
                "-movflags", "+faststart", "-an", str(CLIPS / f"{name}.mp4"),
            ], stdin=subprocess.PIPE)
        if first_frame is not None and not preview:
            (CLIPS / f"{name}_first.png").write_bytes(first_frame)
            self._write(first_frame)

    def _write(self, frame: bytes, count: int = 1) -> None:
        self.frames += count
        if self.encoder:
            for _ in range(count):
                self.encoder.stdin.write(frame)

    def _grab(self) -> bytes:
        return self.page.screenshot(type="png", caret="hide")

    def shot(self) -> None:
        """Capture the page as the next frame."""
        if self.preview:
            return
        first = self.last is None
        self.last = self._grab()
        if first:
            (CLIPS / f"{self.name}_first.png").write_bytes(self.last)
        self._write(self.last)

    def hold(self, seconds: float) -> None:
        if not self.preview:
            self._write(self.last, round(seconds * FPS))

    def finish(self) -> bytes:
        if self.preview:
            self.last = self._grab()
        else:
            self.encoder.stdin.close()
            if self.encoder.wait() != 0:
                raise RuntimeError(f"encoder failed for {self.name}")
        CLIPS.mkdir(parents=True, exist_ok=True)
        (CLIPS / f"{self.name}_last.png").write_bytes(self.last)
        overflow = self.page.evaluate(
            "()=>{const m=document.getElementById('msgs');return m.scrollHeight-m.clientHeight}")
        flag = f"  OVERFLOW by {overflow}px" if overflow > 0 else ""
        print(f"{self.name}: {self.frames} frames, {self.frames / FPS:.1f}s{flag}", flush=True)
        return self.last


def glide(page, clip: Clip, start: str, end: str, seconds: float) -> None:
    page.evaluate("([a,b])=>glideStart(a,b)", [start, end])
    frames = round(seconds * FPS)
    for k in range(1, frames + 1):
        page.evaluate("p=>glideTo(p)", ease(k / frames))
        clip.shot()
    page.evaluate("()=>glideEnd()")


def fade(page, clip: Clip, selector_js: str, start: float, end: float, frames: int = 7) -> None:
    for k in range(1, frames + 1):
        page.evaluate(f"o=>{{{selector_js}.style.opacity=o}}", start + (end - start) * k / frames)
        clip.shot()


def stream(page, clip: Clip, agent: str, tokens: list[str]) -> None:
    written = 0
    for i, token in enumerate(tokens, 1):
        page.evaluate("m=>handleMsg(m)", dict(type="token", agent=agent, text=token))
        due = round(i * FPS / TOKENS_PER_SEC)
        if due > written and not clip.preview:
            clip.shot()
            clip.hold((due - written - 1) / FPS)
            written = due


def clip_agent_a(page, r: dict, moves: list[str], first_frame: bytes | None, preview: bool) -> bytes:
    n, a = r["round"], r["agent_a"]
    clip = Clip(page, f"r{n}a", first_frame, preview)
    set_round = "n=>{document.getElementById('talk-round').textContent=`Round ${n} of 3`}"
    if n == 1:
        page.evaluate(set_round, n)
        clip.shot()
        clip.hold(0.7)
    else:
        clip.hold(0.4)
        fade(page, clip, "document.getElementById('msgs')", 1, 0)
        page.evaluate("""()=>{clearMsgs();curExDiv=curABub=curBBub=null;
            document.getElementById('msgs').style.opacity=1;
            document.getElementById('input-wrap').style.display='';}""")
        page.evaluate(set_round, n)
        clip.shot()
        clip.hold(0.6)

    # The move, through the app's own onDrop.
    start, end = r["white_move"][:2], r["white_move"][2:4]
    page.evaluate("s=>{clearHL();hl(s,'sq-u1')}", start)
    glide(page, clip, start, end, 0.6)
    page.evaluate("([a,b])=>{onDrop(a,b);board.position(game.fen(),false);}", [start, end])
    page.evaluate("m=>setMoveList(m)", moves)
    clip.shot()
    clip.hold(0.4)

    # The prompt, typed into the real input.
    prompt = r["prompt"]
    for k in range(1, len(prompt) + 1, max(1, round(CHARS_PER_SEC / FPS))):
        page.evaluate("t=>{const i=document.getElementById('prompt-input');i.value=t;updateSend();}", prompt[:k])
        clip.shot()
    page.evaluate("t=>{const i=document.getElementById('prompt-input');i.value=t;updateSend();}", prompt)
    clip.shot()
    clip.hold(0.6)

    # Send, then Agent A's text.
    page.evaluate("""()=>{doSend();updatePlayerRows();
        document.getElementById('input-wrap').style.display='none';}""")
    clip.shot()
    clip.hold(0.3)
    stream(page, clip, "llm1", a["tokens"])
    page.evaluate("m=>handleMsg(m)", dict(type="turn_done", agent="llm1", text=a["text"],
                                          n_tokens=len(a["tokens"]),
                                          avg_entropy_bits=a["avg_entropy_bits_on_screen"], diag=None))
    clip.shot()
    clip.hold(0.5)
    return clip.finish()


def clip_agent_b(page, r: dict, checked: dict, moves: list[str], first_frame: bytes, preview: bool) -> bytes:
    n, b = r["round"], r["agent_b"]
    decoded_a, decoded_b = checked["agent_a"], checked["agent_b"]
    clip = Clip(page, f"r{n}b", first_frame, preview)
    clip.hold(0.5)

    # Agent B decodes Agent A's text. The chip shows the verified result.
    page.evaluate("m=>handleMsg(m)", dict(type="decode_result", expected=r["white_move"],
                                          decoded=decoded_a["decoded_uci"], correct=decoded_a["correct"], via="ack"))
    chip = page.evaluate("()=>document.querySelector('.emb-note').textContent")
    if f"M={decoded_a['M']} " not in chip:
        raise RuntimeError(f"round {n}: chip reads {chip!r}, expected M={decoded_a['M']}")
    page.evaluate("""()=>{document.getElementById('__typing__').style.visibility='hidden';
        document.querySelector('.bfoot').style.opacity=0;}""")
    fade(page, clip, "document.querySelector('.bfoot')", 0, 1)
    clip.hold(1.3)

    # Typing indicator, driven frame by frame so the animation is deterministic.
    page.evaluate("()=>{document.getElementById('__typing__').style.visibility='visible'}")
    if not preview:
        for k in range(round(0.7 * FPS)):
            page.evaluate("t=>document.getAnimations().forEach(a=>{a.pause();a.currentTime=t})", k * 1000 / FPS)
            clip.shot()

    # Agent B's reply.
    page.evaluate("m=>handleMsg(m)", dict(type="engine_move", move=r["black_move"], san=decoded_b["san"]))
    clip.shot()
    stream(page, clip, "llm2", b["tokens"])
    page.evaluate("m=>handleMsg(m)", dict(type="turn_done", agent="llm2", text=b["text"],
                                          n_tokens=len(b["tokens"]),
                                          avg_entropy_bits=b["avg_entropy_bits_on_screen"], diag=None))
    clip.shot()
    clip.hold(0.9)

    # Decode the reply, then play the engine's move.
    page.evaluate("()=>document.querySelector('.dec-btn:not(.done)').click()")
    clip.shot()
    clip.hold(0.5)
    start, end = r["black_move"][:2], r["black_move"][2:4]
    page.evaluate("s=>hl(s,'sq-e1')", start)
    glide(page, clip, start, end, 0.5)
    page.evaluate("m=>handleMsg(m)", dict(type="board_update", fen=checked["fen"], user_move=r["white_move"],
                                          engine_move=r["black_move"], turn=n))
    page.wait_for_timeout(120)  # the app highlights the engine's squares on a 60 ms timer
    page.evaluate("m=>setMoveList(m)", moves)
    clip.shot()
    clip.hold(0.7)
    return clip.finish()


def main() -> None:
    preview = "--preview" in sys.argv
    run = json.loads((ROOT / "talk/run.json").read_text())
    checked = verify(run)  # raises if any message does not carry its move
    CLIPS.mkdir(parents=True, exist_ok=True)
    pieces = fetch_pieces()

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        context = browser.new_context(viewport=VIEWPORT, device_scale_factor=SCALE)
        context.route("**/chesspieces/wikipedia/*.png", lambda route: route.fulfill(
            status=200, content_type="image/svg+xml",
            body=pieces[route.request.url.rsplit("/", 1)[1][:-4]]))
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script(FAKE_WEBSOCKET)
        page.goto(f"file://{ROOT}/demo/index.html", wait_until="networkidle")
        page.add_style_tag(content=SLIDE_CSS)
        page.add_script_tag(content=PAGE_HELPERS)
        page.evaluate("""note=>{
            const round=document.createElement('span');round.id='talk-round';
            const label=document.createElement('span');label.id='talk-note';label.textContent=note;
            const sub=document.querySelector('header .sub');sub.after(round);round.after(label);
            clearMsgs();board.resize();
            return document.fonts.ready;
        }""", NOTE)
        page.wait_for_timeout(300)

        board = chess.Board()
        moves: list[str] = []
        frame = None
        for r, result in zip(run["rounds"], checked):
            moves.append(board.san(chess.Move.from_uci(r["white_move"])))
            board.push_uci(r["white_move"])
            frame = clip_agent_a(page, r, moves, frame, preview)
            moves.append(board.san(chess.Move.from_uci(r["black_move"])))
            board.push_uci(r["black_move"])
            frame = clip_agent_b(page, r, result, moves, frame, preview)
        browser.close()
    if errors:
        raise RuntimeError(f"page errors: {errors}")
    print("done, no page errors", flush=True)


if __name__ == "__main__":
    main()
