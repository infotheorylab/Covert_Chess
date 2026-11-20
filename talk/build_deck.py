#!/usr/bin/env python3
"""Build the talk's decks and continuous video from the clips made by render_clips.py.

Writes to talk/out/:
  covert-chess-3-rounds-4k.pptx     six full-bleed slides, 3840x2160 clips
  covert-chess-3-rounds-1080p.pptx  the same deck, lighter, for weaker laptops or email
  covert-chess-3-rounds-4k.mp4      all clips in one video, with reading pauses

Each clip plays when its slide appears and stays on its last frame until the next click.

Requires: python-pptx, Pillow, imageio-ffmpeg, chess, numpy.
Usage:    python talk/build_deck.py
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import imageio_ffmpeg
from lxml import etree
from PIL import Image
from pptx import Presentation
from pptx.oxml import parse_xml
from pptx.oxml.ns import nsdecls, qn
from pptx.util import Emu

from verify_run import verify

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "talk/out"
CLIPS = OUT / "clips"
CLIPS_1080 = OUT / "clips_1080p"
TEMP = OUT / "temp"
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

SLIDE_W, SLIDE_H = Emu(12192000), Emu(6858000)  # 13.333 x 7.5 in, 16:9
BASE = "covert-chess-3-rounds"
COLOR_TAGS = ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv"]
SOURCE = ("Paper: Guo, Vithana, Gilani, Sankar, Kosut, Calmon. Feedback Coding Enables Inference-Time Covert "
          "Agentic Communication. https://arxiv.org/abs/2609.24994\n"
          "Project and demo: https://infotheorylab.github.io/Covert_Chess/")


def run_ffmpeg(*args: str) -> None:
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", *args], check=True)


def duration_ms(path: Path) -> int:
    _, seconds = imageio_ffmpeg.count_frames_and_secs(str(path))
    return round(seconds * 1000)


def autoplay_timing(shape_id: int, ms: int):
    """Timing that plays the video when the slide appears. Clicks still advance the slide."""
    return parse_xml(f"""
<p:timing {nsdecls('p')}>
  <p:tnLst><p:par><p:cTn id="1" dur="indefinite" restart="never" nodeType="tmRoot"><p:childTnLst>
    <p:seq concurrent="1" nextAc="seek">
      <p:cTn id="2" dur="indefinite" nodeType="mainSeq"><p:childTnLst>
        <p:par><p:cTn id="3" fill="hold">
          <p:stCondLst><p:cond delay="indefinite"/><p:cond evt="onBegin" delay="0"><p:tn val="2"/></p:cond></p:stCondLst>
          <p:childTnLst><p:par><p:cTn id="4" fill="hold">
            <p:stCondLst><p:cond delay="0"/></p:stCondLst>
            <p:childTnLst><p:par>
              <p:cTn id="5" presetID="1" presetClass="mediacall" presetSubtype="0" fill="hold" nodeType="afterEffect">
                <p:stCondLst><p:cond delay="0"/></p:stCondLst>
                <p:childTnLst><p:cmd type="call" cmd="playFrom(0.0)"><p:cBhvr>
                  <p:cTn id="6" dur="{ms}" fill="hold"/>
                  <p:tgtEl><p:spTgt spid="{shape_id}"/></p:tgtEl>
                </p:cBhvr></p:cmd></p:childTnLst>
              </p:cTn>
            </p:par></p:childTnLst>
          </p:cTn></p:par></p:childTnLst>
        </p:cTn></p:par>
      </p:childTnLst></p:cTn>
      <p:prevCondLst><p:cond evt="onPrev" delay="0"><p:tgtEl><p:sldTgt/></p:tgtEl></p:cond></p:prevCondLst>
      <p:nextCondLst><p:cond evt="onNext" delay="0"><p:tgtEl><p:sldTgt/></p:tgtEl></p:cond></p:nextCondLst>
    </p:seq>
    <p:video><p:cMediaNode vol="80000">
      <p:cTn id="7" fill="hold" display="0"><p:stCondLst><p:cond delay="indefinite"/></p:stCondLst></p:cTn>
      <p:tgtEl><p:spTgt spid="{shape_id}"/></p:tgtEl>
    </p:cMediaNode></p:video>
  </p:childTnLst></p:cTn></p:par></p:tnLst>
</p:timing>""")


def slide_plan(run: dict, checked: list[dict]) -> list[dict]:
    """One entry per slide: clip name, navigation title, description and speaker notes."""
    plan = []
    for r, c in zip(run["rounds"], checked):
        n, a, b = r["round"], c["agent_a"], c["agent_b"]
        n_a, n_b = len(r["agent_a"]["token_ids"]), len(r["agent_b"]["token_ids"])

        notes_a = (f'You play {a["san"]} and type: "{r["prompt"]}". Agent A rewrites that as ordinary chat, and its '
                   "word choices carry the move.\n"
                   "This text is all Agent B receives. Agent B never sees the move or the original prompt.\n"
                   "Pause here: nothing in the text mentions chess.")
        if n == 1:
            notes_a += ("\n\nReplay of a real recorded run with timing compressed. All messages are unedited model "
                        f"output, and each one was checked against the decoder.\n{SOURCE}")
        if a["confirmed"]:
            how_a = f"confirmed after token {a['tokens_used']} of {n_a}"
            how_a += f", after {a['nacks']} rejected guess{'es' if a['nacks'] != 1 else ''}" if a["nacks"] else ""
        else:
            how_a = f"taken as the best guess at the end of the message ({a['belief']:.2f})"
        if b["confirmed"]:
            how_b = (f"Confirmed after token {b['tokens_used']} of {n_b}, "
                     f"after {b['nacks']} rejected guess{'es' if b['nacks'] != 1 else ''}.")
        else:
            how_b = (f"This reply never reached the confirmation threshold: after {b['nacks']} rejected guesses the "
                     f"message ended, and the decoder's best guess, at {b['belief']:.2f}, was the right move.")
        notes_b = (f"Agent B recovers {a['san']} using only the text and a shared key: one of {a['M']} legal moves, {how_a}. "
                   "After confirmation the rest of the message is ordinary sampling.\n"
                   f"Stockfish answers {b['san']}, and Agent B hides that move in its own reply, one of {b['M']} "
                   f"legal moves. {how_b}")

        plan.append(dict(clip=f"r{n}a", title=f"Round {n}: Agent A sends the move",
                         alt=f"Video of round {n}: {a['san']} is played on the board, the prompt is typed, and "
                             "Agent A writes an ordinary-looking message.",
                         notes=notes_a))
        plan.append(dict(clip=f"r{n}b", title=f"Round {n}: Agent B decodes and replies",
                         alt=f"Video of round {n}: {a['san']} is shown as received correctly, Agent B writes a reply, "
                             f"and decoding it reveals the engine's move {b['san']}.",
                         notes=notes_b))
    return plan


def build_deck(plan: list[dict], clips: Path, posters: Path, out: Path) -> None:
    prs = Presentation()
    prs.slide_width, prs.slide_height = SLIDE_W, SLIDE_H
    prs.core_properties.title = "Covert chess: three rounds"
    prs.core_properties.author = "Guo, Vithana, Gilani, Sankar, Kosut, Calmon"
    prs.core_properties.subject = "Replay of a recorded BAM demo run"
    layout = prs.slide_layouts[5]  # Title Only

    for item in plan:
        slide = prs.slides.add_slide(layout)
        # Title sits above the slide: used for navigation, never shown in the show.
        title = slide.shapes.title
        title.text = item["title"]
        title.left, title.top, title.width, title.height = Emu(0), Emu(-900000), SLIDE_W, Emu(800000)

        path = clips / f"{item['clip']}.mp4"
        movie = slide.shapes.add_movie(str(path), 0, 0, SLIDE_W, SLIDE_H,
                                       poster_frame_image=str(posters / f"{item['clip']}_first.png"),
                                       mime_type="video/mp4")
        movie.name = item["title"]
        movie._element.nvPicPr.cNvPr.set("descr", item["alt"])

        old = slide._element.find(qn("p:timing"))
        new = autoplay_timing(movie.shape_id, duration_ms(path))
        slide._element.replace(old, new) if old is not None else slide._element.append(new)
        slide.notes_slide.notes_text_frame.text = item["notes"]

    prs.save(out)
    print(f"{out.name}: {out.stat().st_size / 1e6:.0f} MB")


def make_1080p(plan: list[dict]) -> None:
    CLIPS_1080.mkdir(parents=True, exist_ok=True)
    for item in plan:
        name = item["clip"]
        run_ffmpeg("-i", str(CLIPS / f"{name}.mp4"),
                   "-vf", "scale=1920:1080:flags=lanczos", "-c:v", "libx264", "-preset", "slow", "-crf", "15",
                   "-profile:v", "high", "-level:v", "4.2", "-g", "30", "-bf", "2", "-pix_fmt", "yuv420p",
                   *COLOR_TAGS, "-movflags", "+faststart", "-an", str(CLIPS_1080 / f"{name}.mp4"))
        Image.open(CLIPS / f"{name}_first.png").convert("RGB").resize((1920, 1080), Image.LANCZOS).save(
            CLIPS_1080 / f"{name}_first.png")


def make_continuous(plan: list[dict], out: Path) -> None:
    """Join the clips, pausing on each last frame long enough to read it."""
    TEMP.mkdir(parents=True, exist_ok=True)
    listing = []
    for i, item in enumerate(plan):
        name = item["clip"]
        listing.append(CLIPS / f"{name}.mp4")
        seconds = 3 if name.endswith("a") else 4
        hold = TEMP / f"hold_{name}.mp4"
        run_ffmpeg("-loop", "1", "-framerate", "30", "-t", str(seconds), "-i", str(CLIPS / f"{name}_last.png"),
                   "-vf", "scale=out_range=tv:out_color_matrix=bt709:flags=lanczos+accurate_rnd+full_chroma_int,"
                          "format=yuv420p",
                   "-c:v", "libx264", "-preset", "slow", "-crf", "14", "-profile:v", "high", "-level:v", "5.1",
                   "-g", "30", "-bf", "2", *COLOR_TAGS, "-an", str(hold))
        listing.append(hold)
    concat = TEMP / "concat.txt"
    concat.write_text("".join(f"file '{p}'\n" for p in listing))
    run_ffmpeg("-f", "concat", "-safe", "0", "-i", str(concat), "-c", "copy", "-movflags", "+faststart", str(out))
    _, seconds = imageio_ffmpeg.count_frames_and_secs(str(out))
    print(f"{out.name}: {out.stat().st_size / 1e6:.0f} MB, {seconds:.0f}s")


def main() -> None:
    run = json.loads((ROOT / "talk/run.json").read_text())
    plan = slide_plan(run, verify(run))
    build_deck(plan, CLIPS, CLIPS, OUT / f"{BASE}-4k.pptx")
    make_1080p(plan)
    build_deck(plan, CLIPS_1080, CLIPS_1080, OUT / f"{BASE}-1080p.pptx")
    make_continuous(plan, OUT / f"{BASE}-4k.mp4")


if __name__ == "__main__":
    main()
