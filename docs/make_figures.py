"""Draws the architecture figure used in the technical report (matplotlib only)."""
from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch

OUT = Path(__file__).parent / "img"
OUT.mkdir(exist_ok=True)


def box(ax, x, y, w, h, text, fc="#eef2f7", ec="#44546a", fs=7.2, bold=False):
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.02,rounding_size=0.08", fc=fc, ec=ec, lw=0.9))
    ax.text(x + w / 2, y + h / 2, text, ha="center", va="center", fontsize=fs, fontweight="bold" if bold else "normal", linespacing=1.25)


def arrow(ax, p, q, text=None, both=False, off=(0, 0.1), fs=6.2):
    ax.annotate("", xy=q, xytext=p, arrowprops=dict(arrowstyle="<|-|>" if both else "-|>", lw=0.9, color="#44546a", shrinkA=0, shrinkB=0))
    if text:
        ax.text((p[0] + q[0]) / 2 + off[0], (p[1] + q[1]) / 2 + off[1], text, ha="center", va="bottom", fontsize=fs, color="#222")


fig, ax = plt.subplots(figsize=(6.9, 3.0))
ax.set_xlim(0, 15); ax.set_ylim(0, 6.6); ax.axis("off")
FS = 6.0
box(ax, 0.1, 4.9, 2.6, 1.4, "User", "#fff4d6", "#9a7b1a", fs=7, bold=True)
box(ax, 4.2, 4.7, 6.6, 1.8, "Coordinator (one agent, checkpointed phase loop)\nPython decides what is allowed; the model chooses among it;\nthe user approves every change", "#dcebf7", "#1f4e79", fs=6.4, bold=True)
arrow(ax, (2.7, 5.9), (4.2, 5.9), "new log only", fs=5.6, off=(0, 0.1))
arrow(ax, (4.2, 5.2), (2.7, 5.2), "proposal +\nevidence", fs=5.6, off=(0, -0.75))
xs = [0.1, 3.1, 6.1, 9.1, 12.1]
W = 2.8
items = [("log_reader", "validate, hash,\nscreen notes", "#eef2f7", "#44546a"),
         ("calculator", "e1RM, volume,\nALLOWED ACTIONS", "#eef2f7", "#44546a"),
         ("memory store", "SQLite, versioned,\nuser-scoped\n(authoritative)", "#e3f1e3", "#2f6b2f"),
         ("plan_writer", "Markdown + Excel\nmanual notes kept", "#eef2f7", "#44546a"),
         ("Decision engine", "LLM picks ONE allowed\naction per exercise,\nvalidated (Pydantic,\nenvelope), 1 repair,\nthen fallback", "#fde9e7", "#a33a2f")]
for x, (n, sub, fc, ec) in zip(xs, items):
    h = 2.6 if n == "Decision engine" else 2.2
    box(ax, x, 0.5, W, h, f"{n}\n{sub}", fc, ec, fs=FS)
    arrow(ax, (7.5, 4.7) if False else (min(max(x + W / 2, 4.6), 10.4), 4.7), (x + W / 2, 0.5 + h), both=n in ("memory store", "Decision engine"))
fig.savefig(OUT / "architecture.png", dpi=300, bbox_inches="tight", facecolor="white")
print("ok")
