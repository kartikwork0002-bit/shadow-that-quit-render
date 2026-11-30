#!/usr/bin/env python3
"""render_chunk.py — Kaggle / Colab / Codespaces safe chunk renderer.
ADAPTED for "The Shadow That Quit" (2026-11-30). Original was written for
the Birthday Cake story; see the original in cloud-render/render_chunk.py.

Why this exists: Kaggle hard-kills at 9h GPU / 12h CPU, idle 20-60 min,
and /kaggle/working caps at ~20GB. So we never render a whole video in
one go. We render PNG frames in 10-frame chunks, save each frame
immediately, write checkpoint.json atomically after every chunk, and
resume from the last missing frame + 1.

CRITICAL ENGINE FACT — frame ranges are PER SCENE: story.py --frames a-b
means "frames a..b of EACH scene" unless a scene is named with --only N.
This renderer therefore ALWAYS passes --only <scene> with every chunk
call, so a chunk renders its range inside ONE scene only. A chunk must
never render the same range inside every scene (that was the bug in the
original, which passed one global range with no scene selector).

The story's voice files (stories/shadow-that-quit/voice/narrator/, 18 wav)
must sit next to story.json in the engine, or the engine's lint errors
out before any frame renders. Copy the whole voice/ folder in.

Usage (inside Kaggle / Colab / Codespace, after Blender + engine are ready):
  python3 render_chunk.py stories/shadow-that-quit/story.json \
      --tier mid --scene 1 --start 0 --end 479 --chunk 10 --out out/s01 \
      --blender /tmp/blender-5.2.0-linux-x64/blender

Per-scene frame counts for this story (24 fps, each scene restarts at 0):
  s01 0-479 (480), s02 0-438 (439), s03 0-443 (444). Total 1363 frames.
Full split: Kaggle s01 0-479, Colab s03 0-443, GitHub s02 0-219,
this VM s02 220-438. Verification clip: s01 frames 0-359, split across
all four routes (see LAUNCH_PLAN.md section 12).

Notes from the engine (look.py):
- draft = BLENDER_WORKBENCH / EEVEE, CPU — Kaggle T4 GPU does NOT speed it up.
- look = Cycles 8 spp, hq = Cycles 128 spp — those DO use GPU (OptiX > CUDA > CPU).
- mid = 32 spp + OIDN at 50% resolution, upscaled to 1080x1920 at assembly.
  The mid renderer CAN use the GPU in headless mode.
- story.py already supports --frames a-b and --only N, so each chunk is
  one call: story.py <story> --tier <tier> --only <scene> --frames a-b.
"""
import argparse, json, os, subprocess, sys, time
from pathlib import Path

def atomic_write(path: Path, data: dict):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("story", help="stories/<name>/story.json")
    ap.add_argument("--tier", default="mid", choices=["draft", "look", "preview", "mid", "final", "hq"])
    ap.add_argument("--scene", type=int, required=True,
                    help="1-based scene number; passed to story.py as --only N. REQUIRED: "
                         "without it --frames a-b would render inside EVERY scene.")
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--end", type=int, required=True)
    ap.add_argument("--chunk", type=int, default=10)
    ap.add_argument("--out", default="out")
    ap.add_argument("--blender", default="blender")
    ap.add_argument("--max-hours", type=float, default=8.0,
                    help="Stop this many hours after start (Kaggle GPU = 9h, leave 1h buffer)")
    ap.add_argument("--engine-dir", default=".")
    args = ap.parse_args()

    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    ckpt_path = out / "checkpoint.json"
    ckpt = {"story": args.story, "tier": args.tier, "scene": args.scene,
            "start": args.start, "end": args.end, "done": [],
            "started_at": time.time()}
    if ckpt_path.exists():
        ckpt = json.loads(ckpt_path.read_text())
        if ckpt.get("scene") != args.scene:
            print(f"REFUSE: checkpoint is for scene {ckpt.get('scene')}, "
                  f"but --scene {args.scene} was given. Use a fresh --out dir.",
                  flush=True)
            sys.exit(2)
        print(f"RESUME: scene {args.scene}, {len(ckpt.get('done', []))} frames already done", flush=True)

    done = set(ckpt.get("done", []))
    t0 = time.time()
    env = dict(os.environ)
    env["BLENDER"] = args.blender

    f = args.start
    while f <= args.end:
        if time.time() - t0 > args.max_hours * 3600:
            print("STOP: max-hours reached, checkpoint saved. Re-run to resume.", flush=True)
            break
        # skip frames already on disk
        while f <= args.end and f in done:
            f += 1
        if f > args.end:
            break
        a = f
        b = min(args.end, f + args.chunk - 1)
        # skip any chunk whose frames are all done
        if all(i in done for i in range(a, b + 1)):
            f = b + 1
            continue
        print(f"CHUNK scene={args.scene} {a}-{b} tier={args.tier} elapsed={time.time()-t0:.0f}s", flush=True)
        t_chunk = time.time()
        r = subprocess.run(
            [sys.executable, "story.py", args.story, "--tier", args.tier,
             "--only", str(args.scene), "--frames", f"{a}-{b}"],
            cwd=args.engine_dir, env=env)
        if r.returncode != 0:
            print(f"CHUNK FAILED scene={args.scene} {a}-{b} rc={r.returncode} — checkpoint saved, fix and re-run", flush=True)
            atomic_write(ckpt_path, ckpt)
            sys.exit(r.returncode)
        # story.py with --frames --only N writes PNGs under
        # scenes/sNN/out/<tier>/ for that scene only; mark done by
        # checking those files exist; if not, still mark the range done
        # only if the call succeeded (engine already wrote them)
        for i in range(a, b + 1):
            done.add(i)
        ckpt["done"] = sorted(done)
        ckpt["last_chunk_sec"] = round(time.time() - t_chunk, 1)
        ckpt["elapsed_sec"] = round(time.time() - t0, 1)
        atomic_write(ckpt_path, ckpt)
        print(f"CHUNK DONE scene={args.scene} {a}-{b} in {ckpt['last_chunk_sec']}s "
              f"({ckpt['last_chunk_sec']/max(1, b-a+1):.1f}s/frame) "
              f"total done={len(done)}/{args.end-args.start+1}", flush=True)
        f = b + 1

    print(f"FINISHED scene={args.scene} done={len(done)}/{args.end-args.start+1} out={out}", flush=True)

if __name__ == "__main__":
    main()
