"""One output style for every command: steps, results, warnings and errors.

Each line starts with a fixed marker (→ step, ✓ done, ! warning, ✗ error) so the
output reads the same in a terminal, a CI log or a pipe. Rich drops colour when
output is not a terminal or NO_COLOR is set; the markers and words stay.

Text between backticks in steps, results and hints is shown as a command,
highlighted in a terminal, with the backticks removed. Errors, warnings and
details print exactly as written, because they often carry database messages
that use backticks for identifiers. Nothing is parsed as Rich markup.

Raise `Failure` rather than `click.ClickException`, so click prints the error in
this style too.
"""

from __future__ import annotations

import sys
from typing import IO, Any, NoReturn, Sequence

import click
from rich.console import Console
from rich.text import Text

# soft_wrap: never hard-wrap at the terminal width, so paths and SQL stay greppable.
out = Console(highlight=False, soft_wrap=True)
err = Console(stderr=True, highlight=False, soft_wrap=True)

_COMMAND_STYLE = "bold cyan"


class Failure(click.ClickException):
    """A command error that click shows as `✗ message` and then the hints.

    `format_message()` keeps the message and hints joined as one plain string.
    """

    def __init__(self, message: str, *hints: str) -> None:
        super().__init__(" ".join((message, *hints)))
        self.headline = message
        self.hints = hints

    def show(self, file: IO[Any] | None = None) -> None:
        error(self.headline)
        for line in self.hints:
            hint(line, stderr=True)


def step(message: str, *, stderr: bool = False) -> None:
    """Something is starting or in progress."""
    (err if stderr else out).print(_marked("→ ", "cyan", message))


def success(message: str, *, stderr: bool = False) -> None:
    """Something finished as intended."""
    (err if stderr else out).print(_marked("✓ ", "green", message))


def detail(message: str, *, stderr: bool = False) -> None:
    """An indented line under the step, result or error above it."""
    (err if stderr else out).print(Text("  " + message, style="dim"))


def hint(message: str, *, stderr: bool = False) -> None:
    """What to do next; commands in backticks are highlighted."""
    (err if stderr else out).print(_inline(message))


def warn(message: str) -> None:
    """Worth reading, but the command carries on."""
    err.print(Text.assemble(("! ", "yellow"), (message, "yellow")))


def error(message: str) -> None:
    """The command could not do what was asked."""
    err.print(Text.assemble(("✗ ", "bold red"), message))


def fail(message: str, *hints: str) -> NoReturn:
    """Print an error, then any hints, and exit with status 1."""
    error(message)
    for line in hints:
        hint(line, stderr=True)
    sys.exit(1)


def counted(count: int, noun: str) -> str:
    """`1 table`, `2 tables`, `2 dictionaries`."""
    if count == 1:
        return f"{count} {noun}"
    return f"{count} {noun[:-1]}ies" if noun.endswith("y") else f"{count} {noun}s"


def joined(names: Sequence[str]) -> str:
    """`a`, `a and b`, or `a, b and c`."""
    return " and ".join(names) if len(names) < 3 else ", ".join(names[:-1]) + f" and {names[-1]}"


def _marked(marker: str, marker_style: str, message: str) -> Text:
    # Text(marker, style=...) would make the style the base for the whole line.
    text = Text()
    text.append(marker, style=marker_style)
    text.append_text(_inline(message))
    return text


def _inline(message: str) -> Text:
    """Render `command` spans highlighted, everything else as plain text."""
    text = Text()
    for index, part in enumerate(message.split("`")):
        text.append(part, style=_COMMAND_STYLE if index % 2 else "")
    return text
