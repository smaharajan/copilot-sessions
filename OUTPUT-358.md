# #358 — CI lint fix

Cause: E501 (line > 100 chars) in the `_is_hidden` docstring, `cs/cli/_common.py`. Fixed by rewrapping the docstring (commit 60487a3); no check was changed.

Verified offline: `python -m unittest discover -s tests` passes (801 tests). A character-length scan of all tracked `cs`/`tests` `.py` files finds no line over 100. Merge conflict with origin/main in the same docstring resolved (kept the wrapped text; commit 4042aa1). `ruff check cs tests` (0.15.22) now passes.

Remaining outside steps:

1. `git push origin HEAD`
2. `gh run watch -R smaharajan/copilot-sessions` (confirm the Lint step passes on 3.10 and 3.13)
