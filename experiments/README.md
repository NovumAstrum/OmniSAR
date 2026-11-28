# Experiments behind the settings in config.py and the document's figures

Each script reads the real data (cube, forest mask, Hansen, Sentinel-2 scenes, FIRMS) and writes
one CSV in `outputs/`. Run from the repo root, passing the `src` folder:

```bash
.venv/bin/python experiments/baseline_experiment.py "$PWD/src"   # -> outputs/baseline_experiment.csv
.venv/bin/python experiments/averaging_experiment.py "$PWD/src"  # -> outputs/averaging_experiment.csv
.venv/bin/python experiments/s2_vs_radar.py "$PWD/src"           # -> outputs/s2_vs_radar.csv
.venv/bin/python experiments/s2_alerts.py "$PWD/src"             # -> outputs/s2_alert_rules.csv
.venv/bin/python experiments/firms_match.py "$PWD/src"           # -> outputs/firms_match.csv
.venv/bin/python experiments/hansen_park_loss.py "$PWD/src"      # -> outputs/hansen_park_loss_by_year.csv
```

`src/run_pipeline.py` runs the ones whose figures the document quotes (step `experiments`).

Inputs: `src/stack.py` cube, `src/fetch_landcover_mask.py`, Hansen (cached by `src/validate.py`),
`src/fetch_s2_dry.py`, `src/fetch_firms.py`.

Urban (after `src/urban_detect.py` and `src/urban_ict.py`):

```bash
.venv/bin/python experiments/urban_ict_vs_test_area.py "$PWD/src"  # -> outputs/urban_ict_vs_test_area.json
.venv/bin/python experiments/urban_ict_plausibility.py "$PWD/src"  # -> outputs/urban_ict_plausibility.json + urban_alerts_ict_map.png
.venv/bin/python experiments/urban_s2_signal.py "$PWD/src"         # -> outputs/urban_s2_signal.json (why urban_checks.py only refutes)
```
