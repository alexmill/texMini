# Using Matplotlib with texMini

The [checked-in examples](../examples/matplotlib) show two ways to use Matplotlib output in a LaTeX PDF compiled by texMini: include a saved PDF or let LaTeX render a PGF file.

Run the commands below from the repository root.

## Include a Matplotlib PDF

The [PDF example script](../examples/matplotlib/loss_surface.py) saves `loss-surface.pdf`. The [LaTeX document](../examples/matplotlib/embedded.tex) includes it with `\includegraphics`:

```sh
uv run --with matplotlib python examples/matplotlib/loss_surface.py
uvx texmini examples/matplotlib/embedded.tex
```

The result is `examples/matplotlib/embedded.pdf`. Matplotlib renders this figure without invoking TeX; texMini supplies TeX when it compiles the document.

## Render a Matplotlib figure with LaTeX

Matplotlib's [PGF backend](https://matplotlib.org/stable/users/explain/text/pgf.html) writes TeX drawing commands to `attention-map.pgf`. The [PGF example script](../examples/matplotlib/attention_matrix.py) generates it, and the [LaTeX document](../examples/matplotlib/pgf.tex) inputs the PGF file. Matplotlib invokes LaTeX while preparing the graphic, before texMini compiles the final document.

First, compile the [setup document](../examples/matplotlib/matplotlib-setup.tex) to install the `underscore` package required by Matplotlib's PGF preamble:

```sh
uvx texmini examples/matplotlib/matplotlib-setup.tex
```

Add the managed TeX binary directory to `PATH` for the shell that runs Matplotlib. On macOS or Linux:

```sh
TEXMINI_BIN="$(find "${TEXMINI_TINYTEX_ROOT:-$HOME/.texmini/TinyTeX}/bin" -mindepth 1 -maxdepth 1 -type d -print -quit)"
export PATH="$TEXMINI_BIN:$PATH"
```

On Windows PowerShell:

```powershell
$texRoot = if ($env:TEXMINI_TINYTEX_ROOT) { $env:TEXMINI_TINYTEX_ROOT } else { Join-Path $HOME ".texmini\TinyTeX" }
$texBin = (Get-ChildItem (Join-Path $texRoot "bin") -Directory | Select-Object -First 1).FullName
$env:PATH = "$texBin;$env:PATH"
```

Generate the PGF file and compile the document:

```sh
uv run --with matplotlib python examples/matplotlib/attention_matrix.py
uvx texmini examples/matplotlib/pgf.tex
```

The result is `examples/matplotlib/pgf.pdf`. texMini can install packages required by `pgf.tex`, including PGF, but Matplotlib's earlier LaTeX run is outside texMini. If Matplotlib reports another missing TeX package, add its `\usepackage{...}` line to the setup document and compile that document again with texMini.
