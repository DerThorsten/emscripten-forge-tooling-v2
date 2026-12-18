import os
import subprocess
from pathlib import Path

from emforge.cli import app

project = "emforge"
extensions = ["myst_parser", "sphinx.ext.autodoc"]
html_theme = "furo"
html_title = "emforge"
exclude_patterns = ["_build"]

# monokai, for the page and the code; the same colours in furo's light and
# dark mode, so the switch changes nothing
pygments_style = pygments_dark_style = "monokai"
monokai = {
    "color-background-primary": "#272822",
    "color-background-secondary": "#1e1f1c",
    "color-background-hover": "#3e3d32",
    "color-background-border": "#49483e",
    "color-background-item": "#49483e",
    "color-foreground-primary": "#f8f8f2",
    "color-foreground-secondary": "#cfcfc2",
    "color-foreground-muted": "#75715e",
    "color-foreground-border": "#75715e",
    "color-brand-primary": "#a6e22e",
    "color-brand-content": "#66d9ef",
    "color-brand-visited": "#ae81ff",
    "color-highlight-on-target": "#49483e",
    "color-inline-code-background": "#3e3d32",
    "color-admonition-background": "#1e1f1c",
    "color-card-background": "#1e1f1c",
    "color-api-name": "#f92672",
    "color-api-pre-name": "#fd971f",
}
html_theme_options = {"light_css_variables": monokai, "dark_css_variables": monokai}


def commands(app, prefix=("emforge",)):
    """Every command and subcommand, as the words to type."""
    yield prefix
    for name in app:
        if not name.startswith("-"):
            yield from commands(app[name], (*prefix, name))


# The command reference is the output of `--help`, written on every build
# (never by hand, see AGENTS.md).
page = ["# Commands", "", "The output of `--help` of every command.", ""]
for words in commands(app):
    help_text = subprocess.run(
        [*words, "--help"], capture_output=True, text=True, check=True, env={**os.environ, "COLUMNS": "88", "NO_COLOR": "1"}
    ).stdout
    page += [f"## {' '.join(words)}", "", "```text", help_text.rstrip(), "```", ""]
Path(__file__).with_name("commands.md").write_text("\n".join(page))
