from pathlib import Path

import pandas as pd
import statsmodels.api as sm
from stargazer.stargazer import Stargazer


example_dir = Path(__file__).parent
data = pd.read_csv(example_dir / "training_runs.csv")

response = data["validation_accuracy"]
baseline = sm.OLS(
    response,
    sm.add_constant(data[["training_examples_k", "augmentation"]]),
).fit()
expanded = sm.OLS(
    response,
    sm.add_constant(
        data[["training_examples_k", "augmentation", "epochs", "wide_model"]]
    ),
).fit()

table = Stargazer([baseline, expanded])
table.title("Validation accuracy across training runs")
table.custom_columns(["Baseline", "Expanded"], [1, 1])
table.dependent_variable_name("Validation accuracy (percentage points)")
table.rename_covariates(
    {
        "training_examples_k": "Training examples (thousands)",
        "augmentation": "Augmentation enabled",
        "epochs": "Training epochs",
        "wide_model": "Wide model",
        "const": "Intercept",
    }
)
table.covariate_order(
    ["training_examples_k", "augmentation", "epochs", "wide_model", "const"]
)
table.significant_digits(2)
table.show_degrees_of_freedom(False)
table.add_custom_notes(["Illustrative synthetic data."])

(example_dir / "regression_table.tex").write_text(table.render_latex() + "\n")
