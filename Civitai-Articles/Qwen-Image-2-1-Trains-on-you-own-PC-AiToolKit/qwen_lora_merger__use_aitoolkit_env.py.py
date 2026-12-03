import importlib
import json
import os
import re
import subprocess
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))


def ensure(mod, pip_name=None, confirm=False):
    try:
        importlib.import_module(mod)
        return
    except ImportError:
        pass
    pip_name = pip_name or mod
    if confirm and input(f"'{pip_name}' is missing (big download). Install it now? (Y/n): ").strip().lower() == "n":
        sys.exit(f"Cannot continue without {pip_name}.")
    print(f"Installing {pip_name} ...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", pip_name])
    importlib.invalidate_caches()


ensure("torch", confirm=True)
ensure("safetensors")

import torch
from safetensors import safe_open
from safetensors.torch import load_file, save_file

PREFIXES = ("diffusion_model.", "transformer.", "base_model.model.", "model.", "unet.",
            "lora_unet_", "lora_transformer_")
ROLES = [
    (".lora_A.default.weight", "A"), (".lora_B.default.weight", "B"),
    (".lora_A.weight", "A"), (".lora_B.weight", "B"),
    (".lora_down.weight", "A"), (".lora_up.weight", "B"),
    (".alpha", "alpha"),
]


def die(msg):
    print("\nSTOPPED:", msg)
    sys.exit(1)


def ask(q, default=None):
    d = f" [{default}]" if default not in (None, "") else ""
    a = input(f"{q}{d}: ").strip().strip('"').strip("'")
    return a if a else default


def ask_num(q, default):
    while True:
        try:
            return float(ask(q, default))
        except ValueError:
            print("  Please type a number.")


def pick_one(q, n):
    while True:
        a = ask(q, "")
        if a.isdigit() and 1 <= int(a) <= n:
            return int(a)
        print("  Type one number from the list.")


def parse_sel(text, n):
    text = (text or "").strip().lower()
    if text in ("all", "a", "*"):
        return list(range(1, n + 1))
    out = []
    for part in re.split(r"[,\s]+", text):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out += list(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    seen = []
    for i in out:
        if 1 <= i <= n and i not in seen:
            seen.append(i)
    return seen


def size_text(path):
    b = os.path.getsize(path)
    return f"{b / 1e9:.2f} GB" if b >= 1e9 else f"{b / 1e6:.0f} MB"


def norm(k):
    changed = True
    while changed:
        changed = False
        for p in PREFIXES:
            if k.startswith(p):
                k = k[len(p):]
                changed = True
    return k


def canon(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def is_lora_file(path):
    try:
        with safe_open(path, "pt") as f:
            return any(("lora_A" in k or "lora_B" in k or "lora_down" in k or "lora_up" in k
                        or k.startswith("lora_")) for k in f.keys())
    except Exception:
        return None


def read_lora(path):
    sd = load_file(path)
    parts = {}
    for k, v in sd.items():
        for suf, role in ROLES:
            if k.endswith(suf):
                parts.setdefault(k[:-len(suf)], {})[role] = v
                break
    return {n: (p["A"], p["B"], p.get("alpha")) for n, p in parts.items() if "A" in p and "B" in p}


def plan(layers, exact, loose, shapes):
    ok, bad = [], 0
    for name, (A, B, alpha) in layers.items():
        n = norm(name)
        key = exact.get(n) or loose.get(canon(n))
        if key is None or A.dim() != 2 or B.dim() != 2 or B.shape[1] != A.shape[0] \
                or (B.shape[0], A.shape[1]) != shapes[key]:
            bad += 1
            continue
        scale = float(alpha) / A.shape[0] if alpha is not None else 1.0
        ok.append((key, A, B, scale))
    return ok, bad


def pick_device():
    if torch.cuda.is_available():
        try:
            x = torch.ones(8, 8, device="cuda")
            (x @ x).sum().item()
            return "cuda"
        except Exception:
            pass
    return "cpu"


def main():
    print("=== LoRA Merger ===")
    folder = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else HERE
    print("Folder:", folder, "\n")

    names = sorted((f for f in os.listdir(folder) if f.lower().endswith(".safetensors")), key=str.lower)
    models, loras = [], []
    for f in names:
        kind = is_lora_file(os.path.join(folder, f))
        if kind is None:
            print("Could not read:", f)
        elif kind:
            loras.append(f)
        else:
            models.append(f)
    if not models:
        die("No base model found in this folder (a .safetensors file that is not a LoRA).")
    if not loras:
        die("No LoRA files found in this folder.")

    # base model
    if len(models) == 1:
        base_name = models[0]
        print(f"Base model: {base_name}  ({size_text(os.path.join(folder, base_name))})")
    else:
        print("Models found:")
        for i, f in enumerate(models, 1):
            print(f"  {i}) {f}  ({size_text(os.path.join(folder, f))})")
        base_name = models[pick_one("Number of the BASE model", len(models)) - 1]
    base_path = os.path.join(folder, base_name)

    # LoRAs
    print("\nLoRAs found:")
    for i, f in enumerate(loras, 1):
        print(f"  {i:2d}) {f}")
    while True:
        try:
            sel = parse_sel(ask("Numbers of the LoRAs to merge (e.g. 1,3,5-8 or all)", "all"), len(loras))
            if sel:
                break
        except ValueError:
            pass
        print("  Could not read that, try again.")
    chosen = [loras[i - 1] for i in sel]

    # strengths
    default = ask_num("\nStrength for the LoRAs (1.0 = full, lower = weaker)", 1.0 if len(chosen) == 1 else 0.5)
    strengths = [default] * len(chosen)
    while True:
        print(f"\n{'#':>3s} {'strength':>8s}  LoRA")
        for i, (f, s) in enumerate(zip(chosen, strengths), 1):
            print(f"{i:3d} {s:8.2f}  {f}")
        e = ask("Change any? e.g. 2=1.0, 5=0.3 (press Enter to continue)", "")
        if not e:
            break
        for part in re.split(r"[,;]+", e):
            if "=" in part:
                i, v = part.split("=", 1)
                try:
                    strengths[int(i) - 1] = float(v)
                except (ValueError, IndexError):
                    print("  Could not use:", part.strip())

    # output name
    stem = os.path.splitext(base_name)[0]
    out_name = ask("\nName for the new file", stem + "_merged.safetensors")
    if not out_name.lower().endswith(".safetensors"):
        out_name += ".safetensors"
    out_path = out_name if os.path.isabs(out_name) else os.path.join(folder, out_name)
    if os.path.abspath(out_path) == os.path.abspath(base_path):
        die("The new file must have a different name from the base model.")
    if os.path.exists(out_path) and ask("That file exists. Overwrite it? (y/N)", "n").lower() != "y":
        die("Stopped by you.")

    # check base
    print("\nReading base model...")
    shapes, dtypes = {}, {}
    with safe_open(base_path, "pt") as f:
        meta = f.metadata() or {}
        for k in f.keys():
            if k.endswith(".weight"):
                sl = f.get_slice(k)
                shapes[k] = tuple(sl.get_shape())
                dtypes[k] = sl.get_dtype()
    bad_types = {d for k, d in dtypes.items() if len(shapes[k]) == 2} - {"BF16", "F16", "F32"}
    if bad_types:
        die(f"This base uses {sorted(bad_types)} weights (quantized). LoRAs can only be merged into bf16, fp16 or fp32 models.")
    if meta.get("loras"):
        print("NOTE: this base is already a merge. It contains:")
        for x in json.loads(meta["loras"]):
            print("   ", x[0])
        print("Merging the same LoRA again would apply it twice.\n")

    exact, loose = {}, {}
    for k in shapes:
        n = norm(k[:-7])
        exact[n] = k
        c = canon(n)
        loose[c] = None if c in loose else k

    # match report
    print(f"{'LoRA':50s} {'matched':>13s} {'pct':>5s}  status")
    results = []
    for f, s in zip(chosen, strengths):
        ok, bad = plan(read_lora(os.path.join(folder, f)), exact, loose, shapes)
        total = len(ok) + bad
        pct = len(ok) / total if total else 0.0
        status = "ok" if pct >= 0.9 else "PARTIAL" if pct >= 0.5 else "DOES NOT FIT"
        print(f"{(f if len(f) <= 49 else f[:46] + '...'):50s} {len(ok):>6d}/{total:<6d} {pct * 100:4.0f}%  {status}")
        results.append((f, s, ok, pct))

    partial = [r[0] for r in results if 0.5 <= r[3] < 0.9]
    use_partial = False
    if partial:
        print("\nThese only partly fit this base:", ", ".join(partial))
        use_partial = ask("Merge only their matching layers? (y/N)", "n").lower() == "y"

    final = [(f, s, ok) for f, s, ok, pct in results
             if ok and (pct >= 0.9 or (pct >= 0.5 and use_partial))]
    skipped = [r[0] for r in results if r[0] not in [x[0] for x in final]]
    if not final:
        die("Nothing to merge: none of the LoRAs fit this base model.")
    if skipped:
        print("\nSkipped:", ", ".join(skipped))
    print(f"\nWill merge {len(final)} LoRAs into {base_name}")
    print(f"Total strength: {sum(s for f, s, ok in final):.2f}  (if the result looks burnt, run again with lower strengths)")
    print("New file:", out_path)
    if ask("Start? (Y/n)", "y").lower() == "n":
        die("Stopped by you.")

    # merge
    by_key = {}
    for f, s, ok in final:
        for key, A, B, scale in ok:
            by_key.setdefault(key, []).append((A, B, scale * s))

    dev = pick_device()
    print(f"\nLoading base model into RAM... (merge runs on {dev})")
    base = load_file(base_path)
    n, t0, bad_layers = len(by_key), time.time(), 0
    for i, (key, items) in enumerate(by_key.items(), 1):
        def go(d):
            Bc = torch.cat([B.to(d, torch.float32) * s for A, B, s in items], dim=1)
            Ac = torch.cat([A.to(d, torch.float32) for A, B, s in items], dim=0)
            w = base[key]
            return (w.to(d, torch.float32) + Bc @ Ac).to(w.dtype).cpu()
        try:
            out = go(dev)
        except RuntimeError as e:
            if dev != "cpu" and "out of memory" in str(e).lower():
                torch.cuda.empty_cache()
                out = go("cpu")
            else:
                raise
        if not torch.isfinite(out).all():
            bad_layers += 1
        base[key] = out
        if i % 50 == 0 or i == n:
            print(f"  merged {i}/{n} layers  ({time.time() - t0:.0f}s)")
    if bad_layers:
        print(f"WARNING: {bad_layers} layers contain NaN/inf values. Run again with lower strengths.")

    print("Saving (this takes a minute)...")
    tmp = out_path + ".tmp"
    save_file(base, tmp, metadata={"format": "pt", "merge_tool": "lora_merger",
                                   "loras": json.dumps([[f, round(s, 3)] for f, s, ok in final])})
    os.replace(tmp, out_path)

    with open(out_path + ".txt", "w", encoding="utf-8") as f:
        f.write(f"Base: {base_path}\n")
        for name, s, ok in final:
            f.write(f"  {s:.2f}  {os.path.join(folder, name)}  ({len(ok)} layers)\n")

    print(f"\nDONE: {out_path}  ({os.path.getsize(out_path) / 1e9:.1f} GB)")
    print(f"The list of models used is saved next to it: {os.path.basename(out_path)}.txt")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        pass
    except Exception:
        traceback.print_exc()
    input("\nPress Enter to close...")
