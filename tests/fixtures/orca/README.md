# ORCA parser fixtures

These are synthetic excerpts authored for deterministic regression tests, with artificial energies, force values, coordinates and frequencies. They exercise the supported ORCA 6.1-style headings and convergence markers; they are not scientific results or complete logs. `expected.json` gives numeric anchors. Actual ORCA 6.1.1 SCF smoke validation is recorded separately in the feature quickstart.

`opt/two_cycles.out` is an excerpt of [orca-parse's Opt+Freq fixture](https://github.com/qqpayne/orca-parse/blob/d94911e5c6a5f72b1a3566e896b59a6d4f153837/tests/fixtures/orca/opt-freq.out) that keeps the first two optimization cycles and two SCF rows from each.
