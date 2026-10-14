from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import numpy as np


rng = np.random.default_rng(16)
angles = np.linspace(0, 2 * np.pi, 120, endpoint=False)
inner = (0.65 + rng.normal(0, 0.05, 120))[:, None] * np.column_stack(
    (np.cos(angles), np.sin(angles))
)
outer = (1.45 + rng.normal(0, 0.05, 120))[:, None] * np.column_stack(
    (np.cos(angles), np.sin(angles))
)
features = np.concatenate((inner, outer))
targets = np.concatenate((np.zeros(120), np.ones(120)))

input_weights = rng.normal(0, 0.7, (2, 12))
hidden_bias = np.zeros(12)
output_weights = rng.normal(0, 0.7, 12)
output_bias = 0.0

for _ in range(1600):
    hidden = np.tanh(features @ input_weights + hidden_bias)
    logits = hidden @ output_weights + output_bias
    probabilities = 1 / (1 + np.exp(-np.clip(logits, -40, 40)))
    error = (probabilities - targets) / len(targets)
    output_gradient = hidden.T @ error
    output_bias_gradient = error.sum()
    hidden_error = error[:, None] * output_weights * (1 - hidden**2)
    input_gradient = features.T @ hidden_error
    hidden_bias_gradient = hidden_error.sum(axis=0)
    input_weights -= 0.55 * input_gradient
    hidden_bias -= 0.55 * hidden_bias_gradient
    output_weights -= 0.55 * output_gradient
    output_bias -= 0.55 * output_bias_gradient

parameters = np.concatenate(
    (input_weights.ravel(), hidden_bias, output_weights, [output_bias])
)
first_direction = rng.normal(size=parameters.size)
first_direction /= np.linalg.norm(first_direction)
second_direction = rng.normal(size=parameters.size)
second_direction -= second_direction.dot(first_direction) * first_direction
second_direction /= np.linalg.norm(second_direction)


def cross_entropy(offset):
    values = parameters + offset
    weights_1 = values[:24].reshape(2, 12)
    bias_1 = values[24:36]
    weights_2 = values[36:48]
    bias_2 = values[48]
    logits = np.tanh(features @ weights_1 + bias_1) @ weights_2 + bias_2
    return np.mean(np.logaddexp(0, logits) - targets * logits)


coordinates = np.linspace(-6, 6, 51)
horizontal, vertical = np.meshgrid(coordinates, coordinates)
losses = np.empty_like(horizontal)
for row in range(len(coordinates)):
    for column in range(len(coordinates)):
        offset = (
            horizontal[row, column] * first_direction
            + vertical[row, column] * second_direction
        )
        losses[row, column] = cross_entropy(offset)

trained_loss = cross_entropy(np.zeros_like(parameters))

fig = plt.figure(figsize=(8.6, 5.5))
ax = fig.add_subplot(projection="3d")
ax.plot_surface(
    horizontal, vertical, losses, cmap="viridis", linewidth=0, antialiased=True
)
floor = losses.min() - 0.12 * (losses.max() - losses.min())
ax.contourf(
    horizontal,
    vertical,
    losses,
    zdir="z",
    offset=floor,
    levels=18,
    cmap="viridis",
    alpha=0.75,
)
ax.set_zlim(floor, losses.max())
ax.set_xlabel("Parameter direction 1", labelpad=10)
ax.set_ylabel("Parameter direction 2", labelpad=10)
ax.set_zlabel("Cross-entropy", labelpad=8)
ax.set_title("Neural network loss surface", pad=18, weight="bold", fontsize=15)
ax.view_init(elev=28, azim=-55)
fig.text(
    0.5,
    0.025,
    f"2-12-1 MLP on 240 noisy circles; trained loss = {trained_loss:.3f}",
    ha="center",
    fontsize=9,
)
fig.savefig(
    Path(__file__).with_name("loss-surface.pdf"), bbox_inches="tight", pad_inches=0.12
)
