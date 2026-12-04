# Additional analysis for the Greenberg--Hastings manuscript

Version 1.1.2

This directory contains the post-processing and statistical-analysis
scripts used for the Greenberg--Hastings manuscript, together with the
derived run-level summary required by the survival and
conditional-activity analysis.

The original simulation software is located elsewhere in the main
repository. The complete raw numerical outputs are not included because
of their size, but are available from the corresponding author upon
reasonable request.

## Contents

- `gh_simulation_summary.csv`  
  Run-level summary derived from the simulation outputs. It provides the
  input required by `refractory_period_analysis.py` and supports several
  consistency checks reported in the manuscript.

- `gh_summarize_csv.py`  
  Constructs the run-level summary from the original simulation CSV
  files.

- `manuscript_figures.py`  
  Generates the quantitative manuscript figures and fitted-parameter
  table:
  
  - Figure 2: ensemble-averaged activity and reduced phenomenological fit;
  - Figure 4: dependence of the operational extinction threshold on
    lattice size;
  - Figure 5: dependence of the operational extinction threshold on
    initial excited-site probability;
  - Figure 6: rescaled activity curves;
  - Table I: independently fitted reduced-model parameters for each
    initial density.

- `refractory_period_analysis.py`  
  Generates Figure 3, containing the survival probability and
  conditional-activity diagnostics.

- `bootstrap_analysis.py`  
  Performs the 200-replicate bootstrap comparison between the reduced
  and extended phenomenological activity models using AICc.

- `reconstruct_activity_curve.py`  
  Reconstructs and checks the ensemble activity curve from the run-level
  summary.

## Requirements

The scripts require Python 3 and the scientific Python packages used by
the main project, including:

- NumPy
- pandas
- SciPy
- Matplotlib
- PyQt5

The project environment defined in the main repository may be used.

Figure 1 is an illustrative simulation screenshot generated with the
main Greenberg--Hastings application and is therefore not produced by
the post-processing scripts in this directory.

## Generating Figures 2, 4, 5, and 6

In `manuscript_figures.py`, enable the required function in `main()` and
leave the others commented:

```python
plot_individual_data(fit_bool=True)  # Figure 2
compare_critical_periods()           # Figure 4
plot_density_dependence()            # Figure 5
plot_data_collapse()                 # Figure 6 and Table I