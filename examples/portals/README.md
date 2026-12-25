# Example portals

Two portals for sites that do not exist. Copy the one closest to what you need.

| File | What it shows |
| --- | --- |
| `ronin_example_portals/board.py` | Search only: configuration, HTTP and parsing. |
| `ronin_example_portals/bids.py` | Search and sending: secret, preview, and which error to raise. |

`pyproject.toml` registers both through the `ronin.portals` entry point. The step by step
is in [docs/portals.md](../../docs/portals.md), and their tests in
[tests/test_example_portals.py](../../tests/test_example_portals.py).
