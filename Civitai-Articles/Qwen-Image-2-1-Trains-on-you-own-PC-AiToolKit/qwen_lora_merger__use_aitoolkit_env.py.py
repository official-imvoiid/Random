import os
import torch
from safetensors import safe_open
from safetensors.torch import load_file, save_file

PREFIXES = ("diffusion_model.", "transformer.", "base_model.model.", "model.")


def ask(q, default=None):
    a = input(q + (f" [{default}]" if default else "") + ": ").strip().strip('"').strip("'")
    return a or default


def norm(k):
    changed = True
    while changed:
        changed = False
        for p in PREFIXES:
            if k.startswith(p):
                k = k[len(p):]
                changed = True
    return k


def read_lora(path):
    """Returns {layer_name: (A, B, alpha)}"""
    sd = load_file(path)
    parts = {}
    for k, v in sd.items():
        k2 = k.replace(".default", "")
        if k2.endswith(".lora_A.weight"):   name, role = k2[:-14], "A"
        elif k2.endswith(".lora_down.weight"): name, role = k2[:-17], "A"
        elif k2.endswith(".lora_B.weight"): name, role = k2[:-14], "B"
        elif k2.endswith(".lora_up.weight"):   name, role = k2[:-15], "B"
        elif k2.endswith(".alpha"):         name, role = k2[:-6], "alpha"
        else:
            continue
        parts.setdefault(norm(name), {})[role] = v
    return {n: (p["A"], p["B"], p.get("alpha")) for n, p in parts.items() if "A" in p and "B" in p}


def delta_of(A, B, alpha):
    rank = A.shape[0]
    scale = float(alpha) / rank if alpha is not None else 1.0
    return (B.float() @ A.float()) * scale


# ---------- ask everything ----------
base_path = ask("Path to your BF16 model .safetensors")
density = float(ask("DARE density (1.0 = no random drop, 0.5 = keep half)", "0.5"))
out = ask("Output file", "output/V01D_qwen21_bf16.safetensors")

loras = []
while True:
    p = ask(f"LoRA #{len(loras)+1} path (press Enter when done)", "")
    if not p:
        break
    w = float(ask("  strength for this LoRA", "0.80"))
    loras.append((p, w))
if not loras:
    raise SystemExit("No LoRAs given.")

# ---------- read LoRAs and build deltas per layer ----------
print("Reading LoRAs...")
lora_data = [(read_lora(p), w, p) for p, w in loras]

print("Loading base model (needs RAM about the size of the file)...")
base = load_file(base_path)
base_index = {norm(k[:-7]): k for k in base if k.endswith(".weight")}

all_layers = set()
for data, w, p in lora_data:
    all_layers |= set(data.keys())

matched, missing = 0, []
print("Merging...")
for layer in sorted(all_layers):
    if layer not in base_index:
        missing.append(layer)
        continue
    key = base_index[layer]
    deltas = []
    for data, w, p in lora_data:
        if layer in data:
            A, B, alpha = data[layer]
            d = delta_of(A, B, alpha) * w
            if d.shape == base[key].shape:
                deltas.append(d)
    if not deltas:
        continue

    if len(deltas) == 1:
        merged = deltas[0]            # only one LoRA touches this layer: just add it
    else:                             # DARE-TIES
        if density < 1.0:
            deltas = [d * (torch.rand_like(d) < density) / density for d in deltas]  # DARE
        stack = torch.stack(deltas)
        sign = torch.sign(stack.sum(0))                                   # TIES: elect sign
        keep = (torch.sign(stack) == sign) & (stack != 0)
        merged = (stack * keep).sum(0) / keep.sum(0).clamp(min=1)         # average agreeing values

    base[key] = (base[key].float() + merged).to(torch.bfloat16)
    matched += 1

print(f"Layers merged: {matched}")
if missing:
    print(f"LoRA layers NOT found in base model: {len(missing)} (example: {missing[0]})")
if matched == 0:
    raise SystemExit("Nothing matched. Key names differ, send me a few key names from both files.")

os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
print(f"Saving to {out}...")
save_file(base, out, metadata={"format": "pt"})
print("Done!")