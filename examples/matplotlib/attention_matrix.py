from pathlib import Path

import matplotlib

matplotlib.use("pgf")

import matplotlib.pyplot as plt
from matplotlib.colors import Normalize
from matplotlib.patches import Rectangle


plt.rcParams["pgf.texsystem"] = "pdflatex"

tokens = ["The", "model", "learns", "from", "context"]
weights = [
    [1.00],
    [0.30, 0.70],
    [0.15, 0.55, 0.30],
    [0.08, 0.13, 0.49, 0.30],
    [0.05, 0.10, 0.20, 0.45, 0.20],
]

fig, ax = plt.subplots(figsize=(5.2, 5.0))
color = plt.colormaps["Blues"]
scale = Normalize(vmin=0, vmax=1)

for query in range(len(tokens)):
    for key in range(len(tokens)):
        value = weights[query][key] if key <= query else None
        fill = color(0.18 + 0.72 * scale(value)) if value is not None else "#e9edf2"
        ax.add_patch(
            Rectangle(
                (key - 0.5, query - 0.5),
                1,
                1,
                facecolor=fill,
                edgecolor="white",
                linewidth=1.5,
            )
        )
        if value is not None:
            ax.text(
                key,
                query,
                f"{value:.2f}",
                ha="center",
                va="center",
                color="white" if value >= 0.65 else "#172554",
                fontsize=10,
            )

ax.set_xlim(-0.5, len(tokens) - 0.5)
ax.set_ylim(len(tokens) - 0.5, -0.5)
ax.set_aspect("equal")
ax.set_xticks(range(len(tokens)), tokens, rotation=30, ha="right")
ax.set_yticks(range(len(tokens)), tokens)
ax.tick_params(length=0, pad=8)
ax.set_xlabel("Key token", labelpad=9)
ax.set_ylabel("Query token", labelpad=9)
ax.set_title("Causal self-attention", fontsize=14, weight="bold", pad=18)
fig.tight_layout()
fig.savefig(Path(__file__).with_name("attention-map.pgf"), bbox_inches="tight", pad_inches=0.12)
