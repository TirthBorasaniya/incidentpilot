"""Training batch validation: schema, finiteness, value ranges, and label domain."""

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

from sandbox.common.keys import MODEL_FEATURES_LIST

# ============= Constants =============

MAX_ABS_FEATURE_VALUE = 10.0
MIN_ROWS = 50
LABEL_VALUES = frozenset({0, 1})
MAX_VIOLATION_EXAMPLES = 5


@dataclass
class ValidationReport:
    """Outcome of validating one batch; `violation_counts` maps a rule to its row count."""

    rows: int = 0
    violation_counts: dict[str, int] = field(default_factory=dict)
    examples_list: list[str] = field(default_factory=list)

    @property
    def valid(self) -> bool:
        """True when the batch has enough rows and no violations."""
        return self.rows >= MIN_ROWS and not self.violation_counts

    def add(self, rule: str, example: str) -> None:
        """Count one violation, keeping a few examples."""
        self.violation_counts[rule] = self.violation_counts.get(rule, 0) + 1
        if len(self.examples_list) < MAX_VIOLATION_EXAMPLES:
            self.examples_list.append(example)


def validate_row(row: object, line_number: int, report: ValidationReport) -> list[float] | None:
    """
    Validate one row and return its feature vector, or None after recording violations.

    Parameters
    ----------
    row : object
        Parsed JSON value of one line.
    line_number : int
        One-based line number, used in examples.
    report : ValidationReport
        Accumulator.

    Returns
    -------
    values : list[float] | None
        Feature values followed by the label, or None when invalid.
    """
    if not isinstance(row, dict):
        report.add("not_an_object", f"line {line_number}")
        return None
    missing_list = [name for name in [*MODEL_FEATURES_LIST, "label"] if name not in row]
    if missing_list:
        report.add("missing_fields", f"line {line_number}: missing {missing_list}")
        return None
    values_list: list[float] = []
    for name in MODEL_FEATURES_LIST:
        value = row[name]
        if not isinstance(value, int | float) or isinstance(value, bool):
            report.add("non_numeric", f"line {line_number}: {name}={value!r}")
            return None
        if not math.isfinite(value):
            report.add("non_finite", f"line {line_number}: {name}={value}")
            return None
        if abs(value) > MAX_ABS_FEATURE_VALUE:
            report.add("out_of_range", f"line {line_number}: {name}={value}")
            return None
        values_list.append(float(value))
    if row["label"] not in LABEL_VALUES:
        report.add("bad_label", f"line {line_number}: label={row['label']!r}")
        return None
    return [*values_list, float(row["label"])]


def validate_batch(path: Path) -> tuple[ValidationReport, list[list[float]]]:
    """
    Validate every line of a JSON-lines training batch.

    Parameters
    ----------
    path : Path
        Batch file.

    Returns
    -------
    report : ValidationReport
        Violations and row count.
    rows_list : list[list[float]]
        Valid rows, each the 8 features followed by the label.
    """
    report = ValidationReport()
    rows_list: list[list[float]] = []
    for line_number, raw_line in enumerate(path.read_text().splitlines(), start=1):
        if not raw_line.strip():
            continue
        report.rows += 1
        try:
            row = json.loads(raw_line)
        except json.JSONDecodeError:
            report.add("unparseable", f"line {line_number}")
            continue
        values = validate_row(row, line_number, report)
        if values is not None:
            rows_list.append(values)
    return report, rows_list
