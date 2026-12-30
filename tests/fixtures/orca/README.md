# ORCA output fixtures

The calculation logs come from ORCA 6.1.1. The server tests upload and parse them as stdout. The test executable `fake_orca.py` replays them and writes deterministic companion files. `expected.json` records representative values.