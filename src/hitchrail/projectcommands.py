"""What a project's own start command IS, and every refusal it can earn (#530).

A `[projects."<root>~<folder>"]` table in the config file says what Start runs
for that one project in place of the argv its agent package builds. Beside
`agentconfig.py` for that module's reason: `Config` calls the check and
re-raises, so an entry built anywhere is refused in the same words.

**The command is run as written, with nothing appended.** A default flag added
here would put the permission bypass back into a launcher that leaves it out
on purpose. An unusable entry therefore stops the start of
Hitchrail: falling back to the default argv would do the same thing silently.

Pure: whether the launcher is on this machine and whether the project is
listed are `cli.preflight`'s questions, since both read the filesystem.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from pathlib import Path

from hitchrail.projectnames import display_name, explain_name
from hitchrail.roots import RootError, split_identifier


class ProjectCommandError(ValueError):
    """A `[projects]` entry that cannot be used."""


def entry_name(identifier: str) -> str:
    """The entry as the operator wrote it, for every message about it."""
    return f'[projects."{display_name(identifier)}"]'


def check_project_commands(
    commands: Mapping[str, tuple[str, ...]], labels: Collection[str]
) -> None:
    """Refuse an entry no project could use. `labels` are the roots' own."""
    for identifier, command in commands.items():
        entry = entry_name(identifier)
        try:
            label, folder = split_identifier(identifier)
        except RootError as exc:
            raise ProjectCommandError(f"{entry}: {exc}") from exc
        reason = explain_name(folder)
        if reason is not None:
            raise ProjectCommandError(f"{entry} is not a project name: {reason}")
        if label not in labels:
            raise ProjectCommandError(
                f"{entry} names root {label!r}, which is not configured; "
                f"the roots are {sorted(labels)}. A `--root` on the command line "
                "replaces the file's roots"
            )
        _check_command(entry, command)


def _check_command(entry: str, command: tuple[str, ...]) -> None:
    if not command:
        raise ProjectCommandError(f"{entry}: command is empty; its first item is the launcher")
    if any("\0" in item for item in command):
        # The kernel ends an argument at a NUL, so what ran would not be what
        # was written.
        raise ProjectCommandError(f"{entry}: command holds a NUL character")
    launcher = command[0]
    if not Path(launcher).is_absolute():
        # tmux's server would look a bare name up on ITS path, which is not
        # the one preflight checked, and nothing here expands a `~`.
        raise ProjectCommandError(
            f"{entry}: the launcher must be an absolute path, not {launcher!r}; "
            "`~` is not expanded"
        )
    if "=" in launcher:
        # The command runs behind `env -u HITCHRAIL_TOKEN`, and `env` reads a
        # word holding `=` as a variable to set, then runs the next one.
        raise ProjectCommandError(
            f"{entry}: the launcher's path {launcher!r} contains '=', which `env` "
            "would read as a variable"
        )
