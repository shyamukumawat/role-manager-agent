"""Shared rich consoles.

Both resolve ``sys.stdout`` / ``sys.stderr`` lazily, so they follow stream redirection
(including typer's CliRunner in tests).
"""

from rich.console import Console

out = Console(highlight=False, soft_wrap=False)
err = Console(stderr=True, highlight=False)
