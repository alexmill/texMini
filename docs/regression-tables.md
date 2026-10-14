# Regression tables with texMini

The [example project](../examples/regression-table) keeps the data, Python model code, generated LaTeX table, document source, and final PDF in one directory. It uses [Stargazer's Python port](https://github.com/StatsReporting/stargazer) to format two regression results and texMini to compile the document. The data are synthetic and included only to demonstrate the workflow.

| File | Role |
| --- | --- |
| [`build_table.py`](../examples/regression-table/build_table.py) | Reads the data, fits the models, and writes the table. |
| [`training_runs.csv`](../examples/regression-table/training_runs.csv) | Checked-in example data. |
| [`regression_table.tex`](../examples/regression-table/regression_table.tex) | Checked-in generated table that the document inputs. |
| [`report.tex`](../examples/regression-table/report.tex) | LaTeX document that includes the table with `\input`. |
| [`report.pdf`](../examples/regression-table/report.pdf) | PDF compiled by texMini. |

From the repository root, regenerate the table from the checked-in CSV, then compile the report:

```sh
uv run --no-project --with stargazer==0.0.7 --with statsmodels==0.15.0 python examples/regression-table/build_table.py
uv run texmini examples/regression-table/report.tex
```

The Python dependencies are used only while generating the table. texMini reads `report.tex` and the generated `regression_table.tex` as an ordinary LaTeX project, and writes `report.pdf` beside them. Edit the data or model code, rerun the two commands, and the table and PDF update together.
