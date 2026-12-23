# Self-evolution coverage headline and data-quality sentinel

[Self-evolution evidence block and coverage grading](evidence-block-and-grading.md)

A scan that cannot judge its window must not report it as healthy. The headline
states the share it could judge on every run, and a window below the floor alerts
as a data-quality problem instead of pretending either health or a regression.

## Where the floor comes from

`scan_report.py` takes the floor as a value, so the verdict and the alert line are
functions of the floor they are given.

## Report layer

`aggregate.py` compares only real measurements. A gather output whose `n` is 0
scored nothing, so its `mean` is the 0.0 that `_mean([])` invents — a placeholder
that reads as a terrible batch — and such a stamp yields no dimensions and never
serves as a baseline; `render_report` prints `n/a` for the overall delta. When a
gather output carries no `n` at all, a `None` mean is the fallback signal. An
earlier stamp of the same skill in that directory is otherwise the baseline.
`--total-runs` is required, so a report cannot claim a run count it was never
told.
