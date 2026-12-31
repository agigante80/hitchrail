"""State derivation: four states from two independent scans.

#40 was not split, so these tests carry the weight a second reviewer would
have. They are organised around the ways the algorithm can be WRONG rather than
around its happy path: every cell of the state matrix, both directions of
orphan attribution, and the assumptions the derivation makes about its
neighbours.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from conftest import (
    CLEAR_INPUT_BOX,
    DIRTY_INPUT_BOX,
    FakeClock,
    FakeTmux,
    ScriptedProcs,
    failing_procs,
    procs_from,
    ps_row,
)
from hitchrail import attention, derive, discovery, ram
from hitchrail.claude_ipc import GRACEFUL_STOP_KEYS, launch_argv
from hitchrail.config import TOKEN_ENV
from hitchrail.engine import (
    AlreadyRunning,
    Engine,
    Locked,
    MachineUnreadable,
    MemoryNeedsAck,
    MemoryRefused,
    NoAgent,
    NotRunning,
    Protected,
    StartFailed,
    State,
    StopMarker,
    StopRefused,
    UnknownProject,
)
from hitchrail.events import EventBus
from hitchrail.procs import ProcTable, parse_ps, snapshot
from hitchrail.tmux import Panes, Tmux, TmuxUnavailable
from support import DEFAULT_LABEL, make_config, names_outside_the_quarantine


def proj(folder: str) -> str:
    """The identifier for a folder in this file's single test root.

    #119 made a project `<root-label>~<folder>`, and `engine_for` labels its
    root `main` through `support.make_config`. A FOLDER is still created by its
    bare name; what gains the prefix is every place an IDENTIFIER is passed:
    the fake tmux server's keys, the agent argv `_find_detached` matches on,
    and every engine method.

    A function rather than an f-string at each site, so applying it twice is a
    visible `proj(proj(...))` rather than a silently wrong `main~main~vessel`.
    """
    return f"{DEFAULT_LABEL}~{folder}"


PANE = 500
AGENT = 501
HELPER = 502
ORPHAN = 900


# The four machines, named once and reused by the parametrised state tests, so
# a row reads as the SITUATION it describes rather than as a wall of columns.
Machine = tuple[dict[str, int], str]

RUNNING_MACHINE: Machine = (
    {proj("vessel"): PANE},
    ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("vessel")),
)
STALE_MACHINE: Machine = ({proj("vessel"): PANE}, ps_row(PANE, 1))
DETACHED_MACHINE: Machine = ({}, ps_row(ORPHAN, 1, project=proj("vessel")))
STOPPED_MACHINE: Machine = ({}, "")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    for name in ("vessel", "vessel-social", "a", "ab", "dotted.site"):
        (tmp_path / name).mkdir()
    return tmp_path


def engine_for(
    root: Path,
    *,
    sessions: dict[str, int] | None = None,
    foreign: dict[str, int] | None = None,
    table: str = "",
    procs_fn: Callable[[], ProcTable] | None = None,
    self_project: str | None = None,
    agent_config: Path | None = None,
    clock: FakeClock | None = None,
    # Hermetic by default (round 1 review of Phase 13): `None` here used to
    # mean the real reader, so every running-row test read the host's
    # `/proc/<pid>/cgroup` and its answer depended on the machine, the same
    # leak the `sessions_dir` note below is about. A test that wants a
    # ceiling passes one.
    ceiling_fn: Callable[[int], int | None] = lambda pid: None,
) -> tuple[Engine, FakeTmux]:
    tmux = FakeTmux(sessions=sessions, foreign=foreign)
    # Pinned INSIDE the temporary root. Without it `Config` defaults to
    # ~/.claude/sessions, and `bridge_url` reads the developer's real session
    # files: verified opening /home/<user>/.claude/sessions/501.json during a
    # running derivation. That breaks the hermetic rule outright, and it makes
    # the suite's result depend on whose home directory ran it and on pid
    # collisions with real sessions.
    sessions_dir = root / ".sessions"
    sessions_dir.mkdir(exist_ok=True)
    config = make_config(
        root,
        self_project=self_project,
        sessions_dir=sessions_dir,
        # Defaults to a path that does not exist, so no test reads the
        # developer's real `~/.claude.json`. That file decides whether a row
        # says "waiting to be trusted", and a suite whose answer depends on
        # which folders this machine happens to have opened is not hermetic.
        agent_config_path=agent_config or (root / "no-agent-config.json"),
    )
    # Built explicitly rather than through `**kwargs`, so the two clock
    # arguments keep their types. A dict of them widens to `object` and mypy
    # loses the seam this helper exists to inject.
    engine = (
        Engine(
            config,
            tmux=tmux,
            procs_fn=procs_fn or procs_from(table),
            meminfo_fn=lambda: "MemAvailable: 8388608 kB\n",
            ceiling_fn=ceiling_fn,
            clock=clock,
            sleep=clock.sleep,
        )
        if clock is not None
        else Engine(
            config,
            tmux=tmux,
            procs_fn=procs_fn or procs_from(table),
            meminfo_fn=lambda: "MemAvailable: 8388608 kB\n",
            ceiling_fn=ceiling_fn,
        )
    )
    return engine, tmux


def state_of(engine: Engine, name: str) -> State:
    return engine.get(name).state


# -- 1. the state matrix, exhaustively -------------------------------------


def test_running_when_the_pane_owns_an_agent(root: Path) -> None:
    table = ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("vessel"))
    engine, _ = engine_for(root, sessions={proj("vessel"): PANE}, table=table)
    session = engine.get(proj("vessel"))
    assert session.state is State.RUNNING
    assert session.pid == AGENT


def test_stale_when_the_pane_holds_nothing(root: Path) -> None:
    """A tmux session outlived its agent. Not stopped: the shell is still there."""
    engine, _ = engine_for(root, sessions={proj("vessel"): PANE}, table=ps_row(PANE, 1))
    assert state_of(engine, proj("vessel")) is State.STALE


def test_stale_when_the_only_agent_belongs_to_another_pane(root: Path) -> None:
    """The cell a diagonal test list misses.

    An agent exists, but in somebody else's pane. Reporting `running` here
    would attribute a live agent to a project that has none.
    """
    table = ps_row(PANE, 1) + ps_row(600, 1) + ps_row(AGENT, 600, project=proj("vessel-social"))
    engine, _ = engine_for(
        root, sessions={proj("vessel"): PANE, proj("vessel-social"): 600}, table=table
    )
    assert state_of(engine, proj("vessel")) is State.STALE
    assert state_of(engine, proj("vessel-social")) is State.RUNNING


# -- #88: a running agent that is actually waiting for a person -----------


def agent_config(root: Path, trusted: list[str] | None) -> Path:
    """Claude Code's own config, with the trust map this test wants.

    `None` writes a file whose shape we do not recognise, which is how the
    quarantine reports "cannot tell" rather than "nothing is trusted".
    """
    import json

    path = root / "agent.json"
    if trusted is None:
        path.write_text(json.dumps({"something": "else"}))
    else:
        path.write_text(
            json.dumps({"projects": {p: {"hasTrustDialogAccepted": True} for p in trusted}})
        )
    return path


def test_a_running_agent_in_an_untrusted_folder_says_it_is_waiting(root: Path) -> None:
    """#88, observed on a real machine: the row said `running`, `url` was null,
    and the agent was sitting on a trust prompt forever.

    `running` is true by the derivation's own definition, the tmux session is
    alive and owns a live agent, and it is also useless. The interface cannot
    answer that prompt and neither can the person holding the phone.

    Read from Claude Code's config rather than from the screen. That answers
    the question exactly, costs one file read per look rather than a
    `capture-pane` per running row, and does not depend on a wording that is
    Claude Code's to change.
    """
    engine, _ = engine_for(
        root,
        sessions={proj("vessel"): PANE},
        table=RUNNING_MACHINE[1],
        agent_config=agent_config(root, trusted=[]),
    )
    session = engine.get(proj("vessel"))
    assert session.state is State.RUNNING, "it IS running; that is what makes it a trap"
    assert session.awaiting_trust is True


def test_a_running_agent_in_a_trusted_folder_is_not_waiting(root: Path) -> None:
    """The positive case, without which flagging everything would pass."""
    engine, _ = engine_for(
        root,
        sessions={proj("vessel"): PANE},
        table=RUNNING_MACHINE[1],
        agent_config=agent_config(root, trusted=[str(discovery.project_path(root, "vessel"))]),
    )
    assert engine.get(proj("vessel")).awaiting_trust is False


def test_trust_is_matched_on_the_path_the_agent_was_actually_started_in(
    root: Path, tmp_path: Path
) -> None:
    """The comparison has to survive a root that is not already resolved.

    `--root` defaults to `"."`, and `Config` does not resolve it, so the naive
    `root / name` join produces the RELATIVE string `"vessel"` while the agent
    was launched by `tmux -c` with the absolute resolved path, which is the key
    Claude Code records. Under that mismatch nothing ever matches and EVERY
    running row carries the warning, permanently.

    A symlinked root is the same failure and is what this test uses, because a
    `tmp_path` root is already absolute and resolved: seeding the fixture with
    the same join the code makes is how the first version of these tests agreed
    with the bug instead of catching it.
    """
    link = tmp_path / "by-another-name"
    link.symlink_to(root, target_is_directory=True)
    assert str(link / "vessel") != str(discovery.project_path(link, "vessel"))

    engine, _ = engine_for(
        link,
        sessions={proj("vessel"): PANE},
        table=RUNNING_MACHINE[1],
        agent_config=agent_config(root, trusted=[str(discovery.project_path(link, "vessel"))]),
    )
    assert engine.get(proj("vessel")).awaiting_trust is False, (
        "the trust map is keyed on the resolved path the agent was started in"
    )


def test_a_running_folder_turned_into_a_symlink_loop_is_not_waiting(root: Path) -> None:
    """#502, the trust half: the folder became a loop after its agent started,
    and resolving it for the trust check raised `RuntimeError` on 3.11 and
    3.12, a 500 for the row. Unresolvable reads as gone, which warns nobody."""
    shutil.rmtree(root / "vessel")
    (root / "vessel").symlink_to(root / "vessel2", target_is_directory=True)
    (root / "vessel2").symlink_to(root / "vessel", target_is_directory=True)
    engine, _ = engine_for(
        root,
        sessions={proj("vessel"): PANE},
        table=RUNNING_MACHINE[1],
        agent_config=agent_config(root, trusted=[]),
    )
    assert engine.get(proj("vessel")).awaiting_trust is False


def test_a_folder_under_a_trusted_ancestor_is_not_waiting(root: Path, tmp_path: Path) -> None:
    """#456: trusting a whole projects root once is the natural way to trust
    it, and the row warned forever. Through a symlinked root, since resolution
    is where #88's first version went wrong: the ancestor in the map is the
    RESOLVED one."""
    link = tmp_path / "by-another-name"
    link.symlink_to(root, target_is_directory=True)
    engine, _ = engine_for(
        link,
        sessions={proj("vessel"): PANE},
        table=RUNNING_MACHINE[1],
        agent_config=agent_config(root, trusted=[str(root.resolve())]),
    )
    assert engine.get(proj("vessel")).awaiting_trust is False


def test_a_folder_with_no_trusted_ancestor_is_still_waiting(root: Path) -> None:
    """The other half: a trusted SIBLING lends nothing, and `vess` is the one a
    string prefix would wrongly count as an ancestor of `vessel`."""
    engine, _ = engine_for(
        root,
        sessions={proj("vessel"): PANE},
        table=RUNNING_MACHINE[1],
        agent_config=agent_config(root, trusted=[str(root.resolve() / "vess")]),
    )
    assert engine.get(proj("vessel")).awaiting_trust is True


def test_a_config_we_cannot_read_claims_nothing(root: Path) -> None:
    """Unknown is not untrusted. A shape change in that undocumented file must
    not put a warning on every running row at once."""
    engine, _ = engine_for(
        root,
        sessions={proj("vessel"): PANE},
        table=RUNNING_MACHINE[1],
        agent_config=agent_config(root, trusted=None),
    )
    assert engine.get(proj("vessel")).awaiting_trust is False


def test_only_a_running_session_can_be_awaiting_trust(root: Path) -> None:
    """A stopped project in an untrusted folder is not waiting for anything.
    It would be if somebody started it, and warning before the fact is a
    different feature from describing what is on screen now."""
    engine, _ = engine_for(root, agent_config=agent_config(root, trusted=[]))
    assert engine.get(proj("vessel")).state is State.STOPPED
    assert engine.get(proj("vessel")).awaiting_trust is False


def test_detached_is_not_stopped(root: Path) -> None:
    """The state a naive implementation gets wrong, and the reason derivation
    runs in two directions.

    A tool that only asks tmux reports an agent that outlived its terminal as
    stopped, and then invites you to start a second one in the same folder.
    """
    engine, _ = engine_for(root, table=ps_row(ORPHAN, 1, project=proj("vessel")))
    session = engine.get(proj("vessel"))
    assert session.state is State.DETACHED
    assert session.pid == ORPHAN, "detached must be surfaced WITH its pid"


def test_another_projects_orphan_does_not_make_us_detached(root: Path) -> None:
    engine, _ = engine_for(root, table=ps_row(ORPHAN, 1, project=proj("vessel-social")))
    assert state_of(engine, proj("vessel")) is State.STOPPED


def test_stopped_when_there_is_neither(root: Path) -> None:
    engine, _ = engine_for(root)
    assert state_of(engine, proj("vessel")) is State.STOPPED


# -- 2. attribution: the failure that looks like success -------------------


def test_an_orphan_for_a_is_not_attributed_to_ab(root: Path) -> None:
    """The tmux prefix footgun, one layer up.

    `--remote-control ab` must not satisfy a lookup for `a`. Getting this wrong
    shows a healthy project as detached and offers to kill somebody else's
    agent.
    """
    engine, _ = engine_for(root, table=ps_row(ORPHAN, 1, project=proj("ab")))
    assert state_of(engine, proj("a")) is State.STOPPED
    assert state_of(engine, proj("ab")) is State.DETACHED


def test_an_orphan_for_ab_is_not_attributed_to_a(root: Path) -> None:
    """The mirror, because asymmetric matching passes one way and fails the
    other, which is exactly how the FQDN root dot shipped."""
    engine, _ = engine_for(root, table=ps_row(ORPHAN, 1, project=proj("a")))
    assert state_of(engine, proj("ab")) is State.STOPPED
    assert state_of(engine, proj("a")) is State.DETACHED


def test_two_orphans_go_to_their_own_projects(root: Path) -> None:
    table = ps_row(900, 1, project=proj("a")) + ps_row(901, 1, project=proj("ab"))
    engine, _ = engine_for(root, table=table)
    assert engine.get(proj("a")).pid == 900
    assert engine.get(proj("ab")).pid == 901


def test_an_orphan_whose_project_no_longer_exists_is_ignored(root: Path) -> None:
    """The folder was deleted while an agent ran. It appears in no listing and
    nothing crashes."""
    engine, _ = engine_for(root, table=ps_row(ORPHAN, 1, project=proj("deleted-folder")))
    assert all(s.state is State.STOPPED for s in engine.list())


# -- 3. the coupling nobody would notice breaking --------------------------


def test_attribution_matches_what_launch_argv_actually_produces(root: Path) -> None:
    """`_find_detached` works only while the project name is the LAST element.

    Append a flag after it and every detached agent becomes invisible,
    silently, with no other test failing. This builds the row from
    `launch_argv` itself so a reorder breaks the test instead of the feature.
    """
    # The IDENTIFIER, not the folder. #120 made this the qualified form, and
    # that is a fix rather than a consequence: it is the agent's
    # `--remote-control` name and the argv tail `_find_detached` matches on, so
    # before it two roots' `vessel` were indistinguishable here too.
    argv = launch_argv("claude", proj("vessel"))
    assert argv[-1] == proj("vessel"), "attribution depends on the project name being last"
    engine, _ = engine_for(root, table=ps_row(ORPHAN, 1, args=" ".join(argv)))
    assert state_of(engine, proj("vessel")) is State.DETACHED


@pytest.mark.parametrize(
    "args",
    [
        "grep -r --remote-control vessel",
        "vim notes.txt --remote-control vessel",
        "less /var/log/thing --remote-control vessel",
        "echo --remote-control vessel",
    ],
)
def test_an_unrelated_process_is_not_a_detached_agent(root: Path, args: str) -> None:
    """Matching the marker and the name alone claimed any process mentioning both.

    `grep -r --remote-control vessel` derived as a detached agent. That is not
    a cosmetic mislabel: a detached row refuses to start, and a kill has no
    tmux session to kill, so **the project stays unstartable until that
    unrelated process exits**.

    The fix compares the whole argv tail from `launch_argv`, which also keeps
    the flags inside the quarantine rather than spelling them here.
    """
    engine, _ = engine_for(root, table=ps_row(ORPHAN, 1, args=args))
    assert state_of(engine, proj("vessel")) is State.STOPPED


def test_a_real_agent_is_still_detached_after_that_tightening(root: Path) -> None:
    """The positive case, without which refusing everything would pass."""
    engine, _ = engine_for(root, table=ps_row(ORPHAN, 1, project=proj("vessel")))
    assert state_of(engine, proj("vessel")) is State.DETACHED


# #84: the wrapper we spawn through carries the whole agent argv as its own.


# The shape seen on the development machine on 2026-09-02: a tmux server whose
# argv ends with the entire command line of the session it was started for, and
# the agent itself one pid later as its child. The server was 14041 and the
# agent 14042, and every row on that machine but one was correct, because only
# the first session's command line survives as the server's argv.
TMUX_SERVER = 800


def _server_args(project: str, socket: str | None = None) -> str:
    """A tmux server's argv, built from `launch_argv` like every other row.

    Pasting the agent half would let a reorder of `launch_argv` pass this test
    while the real server's argv changed shape underneath it.
    """
    flags = ["-S", socket] if socket else []
    return " ".join(
        [
            "tmux",
            *flags,
            "new-session",
            "-d",
            "-s",
            f"hr-{project}",
            "-c",
            f"/root/{project}",
            *launch_argv("claude", project),
        ]
    )


def test_the_tmux_server_is_not_a_detached_agent(root: Path) -> None:
    """#84, observed on a real machine with 52 projects.

    `tmux new-session ... claude --dangerously-skip-permissions --remote-control X`
    stays as the SERVER's own argv for as long as the server lives, so it ends
    with the exact suffix the orphan scan matches. The project whose session
    was started first then reports the server's pid, RSS and uptime as if they
    were the agent's, and `ram_mb` feeds the start guard's memory decision.
    """
    engine, _ = engine_for(root, table=ps_row(TMUX_SERVER, 1, args=_server_args("vessel")))
    assert state_of(engine, proj("vessel")) is State.STOPPED


def test_the_agent_is_reported_rather_than_the_server_that_spawned_it(root: Path) -> None:
    """The observed shape entire: both rows present, parent and child.

    Asserting only that the server is refused would pass against a scan that
    refused everything, and this is the half that says which pid a row shows.
    """
    table = ps_row(TMUX_SERVER, 1, args=_server_args("vessel")) + ps_row(
        ORPHAN, TMUX_SERVER, project=proj("vessel")
    )
    engine, _ = engine_for(root, table=table)
    session = engine.get(proj("vessel"))
    assert session.state is State.DETACHED
    assert session.pid == ORPHAN, "the row must show the agent, not the server above it"


def test_a_tmux_server_on_a_private_socket_is_refused_too(root: Path) -> None:
    """`-S` sits between the binary and the subcommand, which is where a check
    anchored on `tmux new-session` as one string stops working. The e2e and
    live_tmux tiers both run this shape, so it is the one our own suite makes."""
    engine, _ = engine_for(
        root,
        table=ps_row(TMUX_SERVER, 1, args=_server_args("vessel", socket="/run/user/1000/hr/s")),
    )
    assert state_of(engine, proj("vessel")) is State.STOPPED


def test_the_server_is_refused_even_with_no_agent_left_under_it(root: Path) -> None:
    """The case the parent/child relationship cannot rescue.

    Once the first session's agent exits, the server keeps that command line
    and there is no child to prefer over it. Anything that merely preferred the
    descendant would report the server here, which is the state a long lived
    server spends most of its life in.
    """
    engine, _ = engine_for(root, table=ps_row(TMUX_SERVER, 1, args=_server_args("vessel")))
    assert engine.get(proj("vessel")).pid is None


def test_the_binary_does_not_influence_the_match(root: Path) -> None:
    """A MISMATCH, because the same binary on both sides proves nothing.

    `[1:]` strips the binary from the suffix, so the match is deliberately
    binary independent: an operator who changes `--agent-binary` between
    starting an agent and restarting Hitchrail must not blind the orphan scan,
    and neither must an `env` wrapper putting something else at argv[0].

    An earlier version of this test passed the SAME binary on both sides and
    claimed the opposite, that the configured binary shapes the suffix.
    Mutating `self.config.agent_binary` to a literal, and `[1:]` to `[0:]`,
    both left it green.
    """
    tmux = FakeTmux()
    sessions_dir = root / ".sessions"
    sessions_dir.mkdir(exist_ok=True)
    # Configured with one binary; the running agent was started with another.
    config = make_config(root, agent_binary="/opt/new-claude", sessions_dir=sessions_dir)
    argv = launch_argv("/usr/bin/old-claude", proj("vessel"))
    engine = Engine(
        config,
        tmux=tmux,
        procs_fn=procs_from(ps_row(ORPHAN, 1, args=" ".join(argv))),
        meminfo_fn=lambda: "MemAvailable: 8388608 kB\n",
    )
    assert engine.get(proj("vessel")).state is State.DETACHED


# -- 4. tree walking, not child walking ------------------------------------


def test_a_grandchild_agent_is_found(root: Path) -> None:
    """A shell sits between the pane and the agent, which is the normal shape.

    `children()` would miss it and report `stale` for a running project.
    """
    table = (
        ps_row(PANE, 1)
        + ps_row(HELPER, PANE, args="bash")
        + ps_row(AGENT, HELPER, project=proj("vessel"))
    )
    engine, _ = engine_for(root, sessions={proj("vessel"): PANE}, table=table)
    assert state_of(engine, proj("vessel")) is State.RUNNING


def test_an_agent_inside_someone_elses_pane_is_not_detached(root: Path) -> None:
    """An exit criterion, and the case `owned` actually guards.

    Project `vessel` has NO tmux session, but an agent bearing its name runs as
    a grandchild of project `ab`'s pane: somebody started it by hand in the
    wrong window. It is owned by a pane of ours, so it is not an orphan, and
    reporting `vessel` as `detached` would offer to adopt a process that
    already has a home.

    A first version of this test gave `vessel` its own pane, which made
    derivation return `running` before the orphan scan ever ran, so it passed
    with `owned` reduced to bare pane pids and proved nothing about it.
    """
    table = (
        ps_row(PANE, 1)
        + ps_row(HELPER, PANE, args="bash")
        + ps_row(AGENT, HELPER, project=proj("vessel"))
    )
    engine, _ = engine_for(root, sessions={proj("ab"): PANE}, table=table)
    assert state_of(engine, proj("vessel")) is State.STOPPED
    assert not any(s.state is State.DETACHED for s in engine.list())


def test_an_agent_in_our_own_pane_is_never_also_detached(root: Path) -> None:
    """The straightforward half: it is running, and detached nowhere."""
    table = (
        ps_row(PANE, 1)
        + ps_row(HELPER, PANE, args="bash")
        + ps_row(AGENT, HELPER, project=proj("vessel"))
    )
    engine, _ = engine_for(root, sessions={proj("vessel"): PANE}, table=table)
    assert state_of(engine, proj("vessel")) is State.RUNNING
    assert not any(s.state is State.DETACHED for s in engine.list())


def test_a_cyclic_process_table_does_not_hang_derivation(root: Path) -> None:
    table = "2 3 10 10 a\n3 2 10 10 b\n" + ps_row(PANE, 1)
    engine, _ = engine_for(root, sessions={proj("vessel"): PANE}, table=table)
    assert state_of(engine, proj("vessel")) is State.STALE


# -- 5. names that are not what tmux stored --------------------------------


def test_a_project_needing_sanitizing_is_still_derived(root: Path) -> None:
    """A derivation that looks up the RAW name finds nothing and reports
    stopped while the agent runs."""
    table = ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("dotted.site"))
    engine, _ = engine_for(root, sessions={proj("dotted.site"): PANE}, table=table)
    assert state_of(engine, proj("dotted.site")) is State.RUNNING


# -- 6. the two empty results, which are not the same ----------------------


def test_a_failed_ps_raises_rather_than_reporting_everything_stopped(root: Path) -> None:
    """`ProcTable.ok` is False, so the machine could not be read.

    Reporting every project as stopped would tell the user something false
    about their machine, which is a guard failing open. The design answers it:
    if a state cannot be determined, say so rather than guessing. An error, not
    a fifth state.
    """
    from conftest import failing_procs

    engine, _ = engine_for(root, procs_fn=failing_procs)
    with pytest.raises(MachineUnreadable):
        engine.list()
    with pytest.raises(MachineUnreadable):
        engine.get(proj("vessel"))


def test_no_tmux_server_is_not_an_error(root: Path) -> None:
    """The other half, so the two cannot be conflated.

    An empty pane map is legitimately "no sessions": it is the ordinary state
    of a machine with nothing started.
    """
    engine, tmux = engine_for(root)
    tmux.fail_panes = True
    assert all(s.state is State.STOPPED for s in engine.list())


def test_a_failed_ps_raises_even_when_tmux_has_sessions(root: Path) -> None:
    """The combination that would otherwise look most convincingly like stale."""
    from conftest import failing_procs

    engine, _ = engine_for(root, sessions={proj("vessel"): PANE}, procs_fn=failing_procs)
    with pytest.raises(MachineUnreadable):
        engine.list()


# -- 7. the performance contract -------------------------------------------


@pytest.mark.parametrize("count", [1, 5, 50])
def test_list_issues_one_tmux_call_and_one_ps_call(tmp_path: Path, count: int) -> None:
    """Asserted at more than one project count, because a call per project is
    a subprocess spawn per row and the cost is invisible until the folder is
    big."""
    for n in range(count):
        (tmp_path / f"p{n}").mkdir()
    reads = {"n": 0}

    def counting_procs() -> ProcTable:
        reads["n"] += 1
        return procs_from("")()

    engine, tmux = engine_for(tmp_path, procs_fn=counting_procs)
    assert len(engine.list()) == count
    assert tmux.panes_calls == 1
    assert reads["n"] == 1


def test_list_captures_no_pane(root: Path) -> None:
    """Capturing is the expensive lookup and belongs in `session_url`.

    **Still true after #100, and that is the point of leaving it here.** That
    ticket gave `awaiting_input` a second source that costs a `capture-pane`,
    and put it on the sweep rather than on this route precisely so this
    assertion would not have to move. A change that makes the listing capture
    again fails here, which is the outcome the ticket chose the placement for.
    """
    table = ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("vessel"))
    engine, tmux = engine_for(root, sessions={proj("vessel"): PANE}, table=table)
    engine.list()
    assert tmux.capture_calls == 0


def test_get_derives_the_same_state_as_list(root: Path) -> None:
    """Or a detail view disagrees with the row that opened it."""
    table = ps_row(ORPHAN, 1, project=proj("vessel"))
    engine, _ = engine_for(root, table=table)
    from_list = {s.name: s.state for s in engine.list()}
    for name in from_list:
        assert engine.get(name).state is from_list[name]


# -- 8. determinism and ordering -------------------------------------------


def test_list_is_ordered_and_stable(root: Path) -> None:
    engine, _ = engine_for(root)
    assert [s.name for s in engine.list()] == [s.name for s in engine.list()]


def test_list_covers_every_project_exactly_once(root: Path) -> None:
    engine, _ = engine_for(root, table=ps_row(ORPHAN, 1, project=proj("vessel")))
    names = [s.name for s in engine.list()]
    assert sorted(names) == sorted(set(names))
    assert set(names) == {
        proj(n) for n in ("vessel", "vessel-social", "a", "ab", "dotted.site")
    }


# -- 9. the overlay applies to every state ---------------------------------


def test_a_fresh_engine_reports_nothing_as_stopping(root: Path) -> None:
    """The in flight stop is memory only. If Hitchrail restarts mid stop that
    knowledge is lost and the session reads as running again, which is the
    truth; a marker that outlived the process would be a lie."""
    engine, _ = engine_for(root, table=ps_row(ORPHAN, 1, project=proj("vessel")))
    assert all(not s.stopping for s in engine.list())
    assert engine.stopping_since(proj("vessel")) is None


# -- 10. the fields, not just the state ------------------------------------


def test_ram_is_the_whole_subtree(root: Path) -> None:
    """The agent plus its helpers. Charging only the agent under reports what
    stopping it would release."""
    table = (
        ps_row(PANE, 1, rss_kb=1024)
        + ps_row(AGENT, PANE, project=proj("vessel"), rss_kb=2048)
        + ps_row(HELPER, AGENT, args="node", rss_kb=1024)
    )
    engine, _ = engine_for(root, sessions={proj("vessel"): PANE}, table=table)
    assert engine.get(proj("vessel")).ram_mb == (2048 + 1024) // 1024


def test_uptime_comes_from_the_process(root: Path) -> None:
    table = ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("vessel"), etime_s=4242)
    engine, _ = engine_for(root, sessions={proj("vessel"): PANE}, table=table)
    assert engine.get(proj("vessel")).uptime_s == 4242


def test_pid_is_present_only_where_a_process_exists(root: Path) -> None:
    table = ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("vessel"))
    engine, _ = engine_for(root, sessions={proj("vessel"): PANE, "ab": 700}, table=table)
    assert engine.get(proj("vessel")).pid == AGENT  # running
    assert engine.get(proj("ab")).pid is None  # stale
    assert engine.get(proj("a")).pid is None  # stopped


def test_protected_is_true_only_for_the_self_project(root: Path) -> None:
    engine, _ = engine_for(root, self_project=proj("vessel"))
    assert engine.get(proj("vessel")).protected is True
    assert engine.get(proj("ab")).protected is False


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        (RUNNING_MACHINE, State.RUNNING),
        (STALE_MACHINE, State.STALE),
        (DETACHED_MACHINE, State.DETACHED),
        (STOPPED_MACHINE, State.STOPPED),
    ],
    ids=["running", "stale", "detached", "stopped"],
)
def test_protected_survives_in_every_state(
    root: Path, machine: Machine, expected: State
) -> None:
    """The safety flag, asserted where it MATTERS rather than where it is easy.

    The single earlier test used an empty machine, so it only ever reached the
    STOPPED branch: the one state where the lock is irrelevant. Mutating
    `protected` out of `_live` and out of the STALE branch left the whole suite
    green.

    This is the flag that turns the stop control into a lock for the session
    hosting Hitchrail, so it has to hold in the states where somebody might
    actually tap stop.
    """
    sessions, table = machine
    engine, _ = engine_for(root, sessions=sessions, table=table, self_project=proj("vessel"))
    session = engine.get(proj("vessel"))
    assert session.state is expected
    assert session.protected is True


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        (RUNNING_MACHINE, State.RUNNING),
        (STALE_MACHINE, State.STALE),
        (DETACHED_MACHINE, State.DETACHED),
    ],
    ids=["running", "stale", "detached"],
)
def test_the_stopping_overlay_applies_to_every_live_state(
    root: Path, machine: Machine, expected: State
) -> None:
    """An overlay, not a fifth state, and it must not change what is underneath.

    Nothing pinned this: removing `stopping=` from the STALE branch or `_live`
    each left the whole suite green, because `_stopping` is only populated by
    the stop path. A section headed "the overlay applies to every state"
    containing one test that asserts nothing IS stopping is not coverage.
    """
    sessions, table = machine
    engine, _ = engine_for(root, sessions=sessions, table=table)
    engine._stopping[proj("vessel")] = StopMarker(1234.0, "exiting", "ask", exit_at=1234.0)

    session = engine.get(proj("vessel"))
    assert session.stopping is True
    assert session.state is expected, "the marker must not change the derived state"
    assert engine.stopping_since(proj("vessel")) == 1234.0
    # And it is per session, not global.
    assert engine.get(proj("ab")).stopping is False


def test_the_overlay_does_not_apply_to_a_stopped_session(root: Path) -> None:
    """STOPPED is the exception, and this reverses an earlier decision.

    The parametrised test above used to cover STOPPED too, on the reasoning
    that an overlay applying everywhere is simpler to describe. Running a real
    agent showed what that meant: it obeyed the graceful request in about a
    second, and because the marker lives until the timeout, the session read
    `stopped` and `stopping` together for the next twenty nine. The interface
    shows a spinner on something that is already gone, and the expiry then
    announces a timeout for a stop that worked.

    An overlay needs something underneath it. Once nothing is running there is
    nothing to overlay, and the marker is dropped on read, which is the only
    moment the transition is visible.
    """
    sessions, table = STOPPED_MACHINE
    engine, _ = engine_for(root, sessions=sessions, table=table)
    engine._stopping[proj("vessel")] = StopMarker(1234.0, "exiting", "ask", exit_at=1234.0)

    session = engine.get(proj("vessel"))
    assert session.state is State.STOPPED
    assert session.stopping is False, "an overlay on a session that is not there"
    assert engine.stopping_since(proj("vessel")) is None, "the marker outlived the session"


def test_the_url_comes_from_the_bridge_file(root: Path, tmp_path: Path) -> None:
    """Listing uses `bridge_url`, never `session_url`: the latter captures a
    pane, which is a subprocess per running row on every list."""
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    (sessions_dir / f"{AGENT}.json").write_text(json.dumps({"bridgeSessionId": "session_abc"}))
    tmux = FakeTmux(sessions={proj("vessel"): PANE})
    engine = Engine(
        make_config(root, sessions_dir=sessions_dir),
        tmux=tmux,
        procs_fn=procs_from(ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("vessel"))),
        meminfo_fn=lambda: "MemAvailable: 8388608 kB\n",
    )
    assert engine.get(proj("vessel")).url == "https://claude.ai/code/session_abc"
    assert tmux.capture_calls == 0


def test_as_dict_is_json_serialisable(root: Path) -> None:
    """It becomes an HTTP response in Phase 5. A StrEnum or a Path surviving
    into it fails there instead of here."""
    table = ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("vessel"))
    engine, _ = engine_for(root, sessions={proj("vessel"): PANE}, table=table)
    for session in engine.list():
        payload = json.dumps(session.as_dict())
        assert json.loads(payload)["name"] == session.name
    assert json.loads(json.dumps(engine.get(proj("vessel")).as_dict()))["state"] == "running"


def test_available_mb_reads_through_the_injected_seam(root: Path) -> None:
    engine, _ = engine_for(root)
    assert engine.available_mb() == 8388608 // 1024


def test_a_session_is_frozen(root: Path) -> None:
    """State is derived on demand and never stored, so nothing should be
    holding a Session and mutating it."""
    engine, _ = engine_for(root)
    with pytest.raises(AttributeError):
        engine.get(proj("vessel")).state = State.RUNNING  # type: ignore[misc]


def test_a_tmux_that_cannot_be_run_is_an_unreadable_machine(root: Path) -> None:
    """The other half of #40's honesty, which the first fix for it broke.

    An empty pane map means no sessions. A tmux that could not be RUN means we
    do not know, and deriving from it reported a live agent as `detached`:
    refuses to start, kill has no session, project unstartable.
    """

    def missing(argv: list[str]) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(2, "No such file or directory", "tmux")

    sessions_dir = root / ".sessions"
    sessions_dir.mkdir(exist_ok=True)
    engine = Engine(
        make_config(root, sessions_dir=sessions_dir),
        tmux=Tmux(prefix="hr-", run=missing),
        procs_fn=procs_from(ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("vessel"))),
        meminfo_fn=lambda: "MemAvailable: 8388608 kB\n",
    )
    with pytest.raises(MachineUnreadable):
        engine.list()


# -- #41: starting ---------------------------------------------------------


def running_after(name: str = proj("vessel"), blank_reads: int = 2) -> ScriptedProcs:
    """A table where the agent appears only after a few reads.

    The real one behaves this way: a freshly spawned agent is not in the
    process table when tmux returns, so a start that reads once sees a session
    with nothing in it and calls that a failure.

    `blank_reads` is 2 by default because `start` reads the machine BEFORE
    spawning, to check the current state, and that read consumes a stage. One
    blank stage would therefore be spent on the pre check and the very first
    poll would already succeed, which is a grace window that never waits.
    """
    empty = ps_row(1001, 1)
    with_agent = ps_row(1001, 1) + ps_row(AGENT, 1001, project=name)
    return ScriptedProcs(*([empty] * blank_reads), with_agent)


def start_engine(
    root: Path,
    *,
    table: object = None,
    sessions: dict[str, int] | None = None,
    mem_mb: int = 8192,
    self_project: str | None = None,
) -> tuple[Engine, FakeTmux, FakeClock]:
    tmux = FakeTmux(sessions=sessions)
    clock = FakeClock()
    sessions_dir = root / ".sessions"
    sessions_dir.mkdir(exist_ok=True)
    engine = Engine(
        make_config(root, sessions_dir=sessions_dir, self_project=self_project),
        tmux=tmux,
        procs_fn=table or procs_from(""),  # type: ignore[arg-type]
        meminfo_fn=lambda: f"MemAvailable: {mem_mb * 1024} kB\n",
        clock=clock,
        sleep=clock.sleep,
    )
    return engine, tmux, clock


def test_starting_spawns_the_agent_in_the_projects_directory(root: Path) -> None:
    engine, tmux, _ = start_engine(root, table=running_after())
    session = engine.start(proj("vessel"))
    assert session.state is State.RUNNING
    name, cwd, argv = tmux.started[-1]
    assert name == proj("vessel")
    assert cwd == str((root / "vessel").resolve())
    assert argv == launch_argv("claude", proj("vessel")), "the argv must stay a list"


def test_a_start_survives_a_process_table_that_is_empty_at_first(root: Path) -> None:
    """The grace window, and the reason it exists."""
    engine, _, clock = start_engine(root, table=running_after())
    assert engine.start(proj("vessel")).state is State.RUNNING
    assert clock.slept, "it should have waited at least once"


def test_the_grace_window_is_bounded(root: Path) -> None:
    """A regression to an unbounded wait fails here rather than hanging CI."""
    engine, _, clock = start_engine(root, table=procs_from(ps_row(1001, 1)))
    with pytest.raises(StartFailed):
        engine.start(proj("vessel"))
    assert sum(clock.slept) <= engine.start_grace + engine.poll_interval


@pytest.mark.parametrize(
    "before",
    [
        "tmux new-session -d -s hr-other -- env -u HITCHRAIL_TOKEN {agent}",
        "env -u HITCHRAIL_TOKEN {agent}",
        "/usr/bin/env -u HITCHRAIL_TOKEN {agent}",
    ],
)
def test_a_pane_that_has_not_reached_its_agent_is_not_a_start(root: Path, before: str) -> None:
    """The pane's process is a copy of the tmux server, then `env`, and only
    then the agent, and all three lines carry the agent's own command line. A
    look that landed on the first two called an agent that died at once a
    successful start, on every CI leg once ubuntu-26.04 made `env` slower."""
    line = before.format(agent=" ".join(launch_argv("claude", proj("vessel"))))
    looks = iter([ps_row(1001, 1, args=line)])

    def table() -> ProcTable:
        # Nothing before the launch, the pane's first process on the first look
        # after it, and then an agent that has already died.
        return ProcTable(parse_ps(next(looks, "") if tmux.started else ""))

    engine, tmux, _ = start_engine(root, table=table)
    with pytest.raises(StartFailed):
        engine.start(proj("vessel"))
    assert next(looks, None) is None, "no look landed on the process under test"


def test_a_failed_start_carries_the_pane_output(root: Path) -> None:
    """ "It did not start" without the reason is a support request."""
    engine, tmux, _ = start_engine(root, table=procs_from(ps_row(1001, 1)))
    tmux.pane_text[proj("vessel")] = "claude: command not found"
    with pytest.raises(StartFailed) as caught:
        engine.start(proj("vessel"))
    assert "command not found" in caught.value.output


def test_a_second_start_of_the_same_folder_is_refused_immediately(root: Path) -> None:
    """`Locked`, not a queue. A queued start behind a slow one is a tap the
    user has forgotten about by the time it fires."""
    engine, tmux, _ = start_engine(root, table=running_after())
    # Keyed on the resolved DIRECTORY, not the name, because two names can be
    # one folder and starting both is the outcome the design exists to prevent.
    engine._starting.add(str((root / "vessel").resolve()))
    with pytest.raises(Locked):
        engine.start(proj("vessel"))
    assert tmux.started == [], "nothing may be spawned while one is in flight"


def test_a_start_of_a_different_folder_is_not_blocked(root: Path) -> None:
    """The lock is per FOLDER, not global."""
    engine, _, _ = start_engine(root, table=running_after("ab"))
    engine._starting.add(str((root / "vessel").resolve()))
    assert engine.start(proj("ab")).state is State.RUNNING


def test_the_lock_is_released_when_the_start_fails(root: Path) -> None:
    """A lock that outlives a failed start makes the folder permanently
    unstartable until Hitchrail restarts."""
    engine, _, _ = start_engine(root, table=procs_from(ps_row(1001, 1)))
    with pytest.raises(StartFailed):
        engine.start(proj("vessel"))
    assert engine._starting == set()


def test_the_lock_is_released_when_the_start_is_refused(root: Path) -> None:
    engine, _, _ = start_engine(root, mem_mb=100)
    with pytest.raises(MemoryRefused):
        engine.start(proj("vessel"))
    assert engine._starting == set()


def test_memory_below_the_hard_floor_refuses_and_spawns_nothing(root: Path) -> None:
    """Asserting the exception alone would pass for a refusal that already
    started something."""
    engine, tmux, _ = start_engine(root, mem_mb=100)
    with pytest.raises(MemoryRefused) as caught:
        engine.start(proj("vessel"))
    assert tmux.started == []
    assert caught.value.available_mb == 100
    assert caught.value.needed_mb == 1536


def test_memory_between_the_floors_asks_first(root: Path) -> None:
    """The third outcome. Collapsing SOFT into either neighbour removes the
    confirmation step the design asks for."""
    engine, tmux, _ = start_engine(root, table=running_after(), mem_mb=1536 + 2000)
    with pytest.raises(MemoryNeedsAck) as caught:
        engine.start(proj("vessel"))
    assert tmux.started == [], "nothing may be spawned while asking"
    assert caught.value.available_mb == 1536 + 2000


def test_an_acknowledged_soft_refusal_proceeds(root: Path) -> None:
    """A separate engine on purpose: reusing the one that refused would carry
    its scripted table's read counter forward, and the pre check would then see
    an agent that was never started."""
    engine, _, _ = start_engine(root, table=running_after(), mem_mb=1536 + 2000)
    assert engine.start(proj("vessel"), acknowledged=True).state is State.RUNNING


def test_starting_a_running_project_is_refused(root: Path) -> None:
    table = ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("vessel"))
    engine, _, _ = start_engine(root, table=procs_from(table), sessions={proj("vessel"): PANE})
    with pytest.raises(AlreadyRunning):
        engine.start(proj("vessel"))


def test_starting_a_detached_project_is_refused(root: Path) -> None:
    """Two agents in one folder is the outcome the whole design prevents."""
    engine, _, _ = start_engine(
        root, table=procs_from(ps_row(ORPHAN, 1, project=proj("vessel")))
    )
    with pytest.raises(AlreadyRunning):
        engine.start(proj("vessel"))


def test_a_stale_session_is_replaced_not_reused(root: Path) -> None:
    """Reusing it would start in a pane already holding somebody's scrollback."""
    engine, tmux, _ = start_engine(root, table=running_after(), sessions={proj("vessel"): 1001})
    engine.start(proj("vessel"))
    assert proj("vessel") in tmux.killed


def test_starting_the_self_project_is_refused(root: Path) -> None:
    engine, tmux, _ = start_engine(root, self_project=proj("vessel"))
    with pytest.raises(Protected):
        engine.start(proj("vessel"))
    assert tmux.started == []


@pytest.mark.parametrize("name", ["", "../../etc", "no-such-project"])
def test_starting_something_that_is_not_a_project_is_refused(root: Path, name: str) -> None:
    engine, tmux, _ = start_engine(root)
    with pytest.raises(UnknownProject):
        engine.start(name)
    assert tmux.started == []


# -- #42: the three step stop ----------------------------------------------


def live_engine(
    root: Path, *, self_project: str | None = None
) -> tuple[Engine, FakeTmux, FakeClock]:
    """An engine with `vessel` genuinely running."""
    table = ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("vessel"))
    engine, tmux, clock = start_engine(
        root,
        table=procs_from(table),
        sessions={proj("vessel"): PANE},
        self_project=self_project,
    )
    return engine, tmux, clock


def test_stopping_asks_and_kills_nothing(root: Path) -> None:
    engine, tmux, _ = live_engine(root)
    session = engine.stop(proj("vessel"))
    assert session.stopping is True
    assert session.state is State.RUNNING, "asking does not change what it is"
    assert tmux.killed == [], "a graceful stop kills nothing"
    assert tmux.sent, "it must actually ask"


def test_the_stop_sequence_comes_from_the_quarantine(root: Path) -> None:
    """The engine must not know what a stop physically is."""

    engine, tmux, _ = live_engine(root)
    engine.stop(proj("vessel"))
    assert [keys for _project, keys in tmux.sent] == list(GRACEFUL_STOP_KEYS)


def test_no_module_outside_the_quarantine_names_the_stop_sequence() -> None:
    """A syntax tree walk, because no import contract sees a `for` loop over a
    constant. It read only engine.py until #476: `request_stop` is also called
    from sweep.py and signals.py acts on agents, so every module is read."""
    seen = names_outside_the_quarantine()
    assert {"engine.py", "sweep.py", "signals.py"} <= set(seen)
    forbidden = {"GRACEFUL_STOP_KEYS", "send_keys"}
    assert {rel for rel, names in seen.items() if names & forbidden} == set()


def test_kill_is_reachable_during_a_stop(root: Path) -> None:
    """The kill control stays within reach for the whole wait."""
    engine, tmux, _ = live_engine(root)
    engine.stop(proj("vessel"))
    engine.kill(proj("vessel"))
    assert tmux.killed == [proj("vessel")]
    assert engine.stopping_since(proj("vessel")) is None, "killing ends the wait"


def _kill_lines(caplog: pytest.LogCaptureFixture, name: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("kill ") and name in r.getMessage()
    ]


def test_a_kill_writes_one_journal_line(root: Path, caplog: pytest.LogCaptureFixture) -> None:
    """#387. A Kill wrote nothing of its own, so a Stop then a Kill read as an
    exit requested and then silence."""
    engine, _tmux, _ = live_engine(root)
    with caplog.at_level(logging.INFO, logger="hitchrail.engine"):
        engine.kill(proj("vessel"))
    assert _kill_lines(caplog, proj("vessel")) == [f"kill {proj('vessel')}: session killed"]


def test_the_kill_line_is_written_before_the_read_that_can_fail(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#387. `_await_gone` reads the machine; a tmux gone by then raises, and
    a line written after it would never be written for a kill that happened."""
    engine, tmux, _ = live_engine(root)
    kill = tmux.kill_session

    def kill_then_lose_tmux(project: str) -> None:
        kill(project)

        def gone() -> Panes:
            raise TmuxUnavailable("no server")

        tmux.panes = gone  # type: ignore[method-assign]

    tmux.kill_session = kill_then_lose_tmux  # type: ignore[method-assign]
    with (
        caplog.at_level(logging.INFO, logger="hitchrail.engine"),
        pytest.raises(MachineUnreadable),
    ):
        engine.kill(proj("vessel"))
    assert _kill_lines(caplog, proj("vessel")) == [f"kill {proj('vessel')}: session killed"]


def test_a_failed_kill_writes_no_kill_line(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine, tmux, _ = live_engine(root)

    def refuse(project: str) -> None:
        raise TmuxUnavailable("no server")

    tmux.kill_session = refuse  # type: ignore[method-assign]
    with (
        caplog.at_level(logging.INFO, logger="hitchrail.engine"),
        pytest.raises(MachineUnreadable),
    ):
        engine.kill(proj("vessel"))
    assert _kill_lines(caplog, proj("vessel")) == []


def test_a_stop_a_kill_ended_is_never_logged_as_an_exit(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#387. A listing landing between `kill_session` and the marker's removal
    read the row `stopped` with the marker still there, and logged the kill as
    "the agent exited after 10.2s", a graceful exit that never happened."""
    engine, tmux, _ = live_engine(root)
    table = procs_from(ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("vessel")))
    # The agent leaves with its session, so the listing in the window reads
    # `stopped`, which is the read that logged the exit.
    engine._procs_fn = lambda: table() if proj("vessel") in tmux.sessions else procs_from("")()
    engine.stop(proj("vessel"))
    kill = tmux.kill_session
    listed: list[State] = []

    def kill_then_list(project: str) -> None:
        kill(project)
        listed.append(engine.get(project).state)

    tmux.kill_session = kill_then_list  # type: ignore[method-assign]
    with caplog.at_level(logging.INFO, logger="hitchrail.engine"):
        engine.kill(proj("vessel"))
    assert listed == [State.STOPPED], "the listing did land in the window"
    assert "exited after" not in caplog.text
    assert engine.stopping_since(proj("vessel")) is None


def test_a_listing_while_the_exit_is_typed_leaves_the_marker(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#453. `request_stop` looks for the exit menu after `/exit`, so an agent
    that simply exits is gone while the stop is still typing. A listing in that
    window logged "exited after" ahead of "exit requested", and the log is how
    a person reads what Stop did (#167)."""
    engine, tmux, _ = live_engine(root)
    table = procs_from(ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("vessel")))
    engine._procs_fn = lambda: table() if proj("vessel") in tmux.sessions else procs_from("")()
    send = tmux.send_keys
    listed: list[State] = []

    def exit_and_list(project: str, *keys: str) -> None:
        send(project, *keys)
        if "/exit" in keys:
            tmux.sessions.pop(project)
            listed.append(engine.get(project).state)

    tmux.send_keys = exit_and_list  # type: ignore[method-assign]
    with caplog.at_level(logging.INFO, logger="hitchrail.engine"):
        assert engine.stop(proj("vessel")).state is State.STOPPED
    assert listed == [State.STOPPED], "the listing did land in the window"
    lines = [r.getMessage() for r in caplog.records]
    requested = next(i for i, m in enumerate(lines) if "exit requested" in m)
    exited = next(i for i, m in enumerate(lines) if "exited after" in m)
    assert requested < exited, lines
    assert engine.stopping_since(proj("vessel")) is None, "reconciled once typing ended"


def test_expiry_drops_the_marker_and_does_not_escalate(root: Path) -> None:
    """The behaviour most likely to be "helpfully" changed later.

    After the timeout Hitchrail stops WAITING. It does not kill: an automatic
    kill is a destructive action taken while the user was not looking, and the
    session is still alive so the choice remains theirs.

    Asserting no exception would pass for an implementation that killed
    quietly, so this asserts the fake recorded no kill.
    """
    engine, tmux, clock = live_engine(root)
    engine.stop(proj("vessel"))
    clock.advance(engine.config.stop_timeout + 1)

    assert engine.expire_stops() == [proj("vessel")]
    assert tmux.killed == [], "expiry must never escalate"
    assert engine.stopping_since(proj("vessel")) is None
    assert engine.get(proj("vessel")).state is State.RUNNING, "still alive, still theirs"


def test_expiry_leaves_a_stop_that_is_still_within_its_timeout(root: Path) -> None:
    engine, _, clock = live_engine(root)
    began = clock.now
    engine.stop(proj("vessel"))
    # From the marker, not from the return: the stop's own settles, the exit
    # menu's look among them (#453), are spent inside its timeout.
    clock.advance(began + engine.config.stop_timeout - 1 - clock.now)
    assert engine.expire_stops() == []
    assert engine.stopping_since(proj("vessel")) is not None


def test_expiry_announces_so_the_interface_can_report_it(root: Path) -> None:
    """An expiry visible only on the next poll is one the interface cannot
    report, and somebody is watching that timer."""
    engine, _, clock = live_engine(root)
    published: list[dict[str, object]] = []

    class Recorder:
        def publish(self, event: dict[str, object]) -> None:
            published.append(event)

    engine.attach_bus(Recorder())  # type: ignore[arg-type]
    engine.stop(proj("vessel"))
    clock.advance(engine.config.stop_timeout + 1)
    engine.expire_stops()
    assert any(e["name"] == proj("vessel") for e in published)


def test_stopping_something_that_is_not_running_is_refused(root: Path) -> None:
    engine, tmux, _ = start_engine(root)
    with pytest.raises(NotRunning):
        engine.stop(proj("vessel"))
    assert tmux.sent == []


@pytest.mark.parametrize("action", ["stop", "kill"])
def test_the_self_project_cannot_be_stopped_or_killed(root: Path, action: str) -> None:
    """Taking the interface down has no undo."""
    engine, tmux, _ = live_engine(root, self_project=proj("vessel"))
    with pytest.raises(Protected):
        getattr(engine, action)(proj("vessel"))
    assert tmux.killed == []
    assert tmux.sent == []


def test_logs_return_the_pane_tail(root: Path) -> None:
    engine, tmux, _ = live_engine(root)
    tmux.pane_text[proj("vessel")] = "hello from the agent"
    assert engine.logs(proj("vessel")) == "hello from the agent"


def test_session_url_pays_for_the_scrape_and_says_so(root: Path) -> None:
    """The expensive lookup listing skips, and the only place a scraped source
    can appear."""
    engine, tmux, _ = live_engine(root)
    tmux.pane_text[proj("vessel")] = "open https://claude.ai/code/session_scraped"
    found = engine.session_url(proj("vessel"))
    assert found is not None
    assert found.source == "scraped"


def test_session_url_tells_three_answers_apart(root: Path) -> None:
    """Reverses an earlier decision, so the reason is here rather than in the log.

    This used to assert `None` for a stopped project, on the reasoning that a
    missing link is a missing link. Phase 5 showed what that costs: the route
    turns `None` into `url_pending`, which tells a client to "ask again
    shortly". For a typo that is a lie it will keep believing, and for a real
    project that is not running it is the wrong instruction, because the answer
    is start it.

    So there are three answers, not one. A name the root has never heard of is
    `UnknownProject`, a real project that is not running is `NotRunning`, and a
    RUNNING one that has not published a link yet is `None`, which is the only
    case where "ask again shortly" is true. See #47.
    """
    engine, _, _ = start_engine(root)
    with pytest.raises(NotRunning):
        engine.session_url(proj("vessel"))
    with pytest.raises(UnknownProject):
        engine.session_url(proj("no-such-project"))


def test_session_url_is_none_only_while_a_running_session_has_no_link(
    root: Path,
) -> None:
    """The `url_pending` case, which must stay `None` rather than raising."""
    engine, _, _ = live_engine(root)
    assert engine.get(proj("vessel")).state is State.RUNNING
    assert engine.session_url(proj("vessel")) is None


def test_sessions_does_not_import_engine() -> None:
    """The dependency runs one way, which is what makes #41's split a seam.

    Phase 5 imports the exceptions to map them to status codes; if `sessions`
    imported `engine` back, that would drag the whole engine into the API layer
    and the split would be a cut through a cycle.
    """
    source = (Path(__file__).parent.parent / "src" / "hitchrail" / "sessions.py").read_text()
    assert "import engine" not in source
    assert "from hitchrail.engine" not in source


def test_an_alias_cannot_start_a_second_agent_in_the_same_folder(
    tmp_path: Path,
) -> None:
    """The outcome the whole design exists to prevent, from the start path.

    `resolve_child` deliberately allows a symlink inside the root, so `alpha`
    and `zebra` are two names for one directory. #11 deduplicates them in
    `scan`, and `start` took a name directly and bypassed that: both spawned,
    into the same checkout, each invisible to the other's `AlreadyRunning`
    check because `get("alpha")` looks up `hr-alpha` and scans for a command
    line naming `alpha`.

    No race is needed. Sequential calls were enough.
    """
    (tmp_path / "zebra").mkdir()
    (tmp_path / "alpha").symlink_to(tmp_path / "zebra", target_is_directory=True)
    engine, tmux, _ = start_engine(tmp_path, table=running_after("zebra"))

    assert engine.start(proj("zebra")).state is State.RUNNING
    with pytest.raises(UnknownProject):
        engine.start(proj("alpha"))
    assert len(tmux.started) == 1
    assert len({cwd for _n, cwd, _a in tmux.started}) == 1


def test_the_start_lock_is_keyed_on_the_folder_not_the_name(tmp_path: Path) -> None:
    """Belt to the listing check's braces: the listing is recomputed per call."""
    (tmp_path / "zebra").mkdir()
    engine, _, _ = start_engine(tmp_path, table=running_after("zebra"))
    engine._starting.add(str((tmp_path / "zebra").resolve()))
    with pytest.raises(Locked):
        engine.start(proj("zebra"))


@pytest.mark.parametrize("action", ["start", "stop", "kill", "logs", "session_url"])
@pytest.mark.parametrize("name", ["../../etc", "", ".hidden", "a b"])
def test_every_entry_point_refuses_a_malformed_name(root: Path, action: str, name: str) -> None:
    """A name that could not be a project is `UnknownProject` everywhere.

    Phase 5 needs 404 rather than 409, and before this every one of these
    reported `NotRunning`, which an interface cannot tell from a real stopped
    project.
    """
    engine, _, _ = live_engine(root)
    with pytest.raises(UnknownProject):
        getattr(engine, action)(name)


@pytest.mark.parametrize("action", ["stop", "kill", "logs"])
def test_a_well_formed_name_with_nothing_behind_it_is_not_running(
    root: Path, action: str
) -> None:
    """Not `UnknownProject`: there is nothing to stop, which is a different
    thing from a name that could never be a project."""
    engine, _, _ = live_engine(root)
    with pytest.raises(NotRunning):
        getattr(engine, action)(proj("ab"))


@pytest.mark.parametrize("action", ["stop", "kill", "logs"])
def test_a_live_session_stays_actionable_when_its_name_is_not_listed(
    tmp_path: Path, action: str
) -> None:
    """The regression the first version of the gate introduced.

    A leftover `hr-alpha` is exactly what the alias bug produced, so gating
    the destructive path on the listing meant anybody who hit that bug could
    no longer clean it up through Hitchrail. A folder renamed under a running
    agent had the same shape.

    Creating and destroying are not the same question: identity must be unique
    where a NEW agent is created, and destroying must stay reachable, because
    the design keeps the kill backstop available throughout.
    """
    (tmp_path / "zebra").mkdir()
    (tmp_path / "alpha").symlink_to(tmp_path / "zebra", target_is_directory=True)
    sessions_dir = tmp_path / ".sessions"
    sessions_dir.mkdir()
    rows = ps_row(600, 1) + ps_row(601, 600, project=proj("alpha"))
    tmux = FakeTmux(sessions={proj("alpha"): 600})
    engine = Engine(
        make_config(tmp_path, sessions_dir=sessions_dir),
        tmux=tmux,
        procs_fn=procs_from(rows),
        meminfo_fn=lambda: "MemAvailable: 8388608 kB\n",
    )
    # `scan` deduplicates the alias away, so the name is not listed...
    assert "alpha" not in [s.name for s in engine.list()]
    # ...and the engine can still see the agent, so it must remain actionable.
    assert engine.get(proj("alpha")).state is State.RUNNING
    getattr(engine, action)(proj("alpha"))


def test_an_unlisted_name_still_cannot_start_a_second_agent(tmp_path: Path) -> None:
    """The other half: destroying stays open, creating stays closed."""
    (tmp_path / "zebra").mkdir()
    (tmp_path / "alpha").symlink_to(tmp_path / "zebra", target_is_directory=True)
    engine, _, _ = start_engine(tmp_path, table=running_after("zebra"))
    with pytest.raises(UnknownProject):
        engine.start(proj("alpha"))


def test_a_symlink_loop_is_an_engine_error_not_a_runtime_error(tmp_path: Path) -> None:
    """`scan` reports a loop as unsupported, so it appears in the listing.

    Without this it escaped `start` as a bare `RuntimeError` from
    `Path.resolve`, which is not an `EngineError`, so Phase 5 would answer 500
    for a row the interface had just drawn.
    """
    (tmp_path / "a").symlink_to(tmp_path / "b", target_is_directory=True)
    (tmp_path / "b").symlink_to(tmp_path / "a", target_is_directory=True)
    engine, _, _ = start_engine(tmp_path)
    with pytest.raises(UnknownProject):
        engine.start(proj("a"))


def test_a_symlink_loop_derives_like_a_missing_project(tmp_path: Path) -> None:
    """#502. Deriving one row resolves its folder for the argv match, and a
    loop raised a bare `RuntimeError` there on 3.11 and 3.12, a 500 at the
    route. On 3.13 `resolve` does not raise, so this passes there either way."""
    (tmp_path / "a").symlink_to(tmp_path / "b", target_is_directory=True)
    (tmp_path / "b").symlink_to(tmp_path / "a", target_is_directory=True)
    engine, _, _ = start_engine(tmp_path)
    assert engine.get(proj("a")).state is State.STOPPED
    with pytest.raises(UnknownProject):
        engine.stop(proj("a"))
    with pytest.raises(UnknownProject):
        engine.kill(proj("a"))


# -- tmux vanishing mid run ------------------------------------------------


class VanishingTmux(FakeTmux):
    """A tmux that disappears after a chosen number of calls.

    #28 refuses to start at all when tmux is missing. This is the other case:
    it was there and now is not, mid session, which is what an upgrade or a
    container restart looks like.
    """

    def __init__(self, fail_after: int = 0, **kw: object) -> None:
        super().__init__(**kw)  # type: ignore[arg-type]
        self.fail_after = fail_after
        self.calls = 0

    def _maybe_vanish(self) -> None:
        self.calls += 1
        if self.calls > self.fail_after:
            raise TmuxUnavailable("tmux is gone")

    def vanish_next(self) -> None:
        """Work until now, fail from the next call on.

        For a test that wants one operation to succeed and the next to fail
        without knowing how many tmux calls the first one makes. `fail_after`
        with a hand counted number encodes the mechanism into the test: the
        one below said "three, because the stop sequence is three key groups"
        and went red when #89 added the two captures that verify the box, for
        a reason that had nothing to do with what it was testing.
        """
        self.fail_after = self.calls

    def kill_session(self, project: str) -> None:
        self._maybe_vanish()
        super().kill_session(project)

    def new_session(self, project: str, cwd: str, argv: list[str]) -> None:
        self._maybe_vanish()
        super().new_session(project, cwd, argv)

    def capture_pane(self, project: str, lines: int = 40, escapes: bool = False) -> str:
        self._maybe_vanish()
        return super().capture_pane(project, lines, escapes)

    def send_keys(self, project: str, *keys: str) -> None:
        self._maybe_vanish()
        super().send_keys(project, *keys)


def vanishing_engine(root: Path, *, fail_after: int = 0, live: bool = True) -> Engine:
    sessions_dir = root / ".sessions"
    sessions_dir.mkdir(exist_ok=True)
    table = (
        ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("vessel"))
        if live
        else ps_row(PANE, 1)
    )
    clock = FakeClock()
    return Engine(
        make_config(root, sessions_dir=sessions_dir),
        tmux=VanishingTmux(fail_after=fail_after, sessions={proj("vessel"): PANE}),
        procs_fn=procs_from(table),
        meminfo_fn=lambda: "MemAvailable: 8388608 kB\n",
        clock=clock,
        sleep=clock.sleep,
    )


@pytest.mark.parametrize("action", ["stop", "kill", "logs"])
def test_a_tmux_that_vanishes_is_an_honest_refusal_not_a_500(root: Path, action: str) -> None:
    """Every path that touches tmux must map `TmuxUnavailable`.

    This is the invariant the module argues for hardest, and every one of these
    mappings was written with no test: coverage named exactly those five lines
    as the only misses in the file. An unmapped one escapes as a raw `OSError`,
    which is not an `EngineError`, so Phase 5 answers 500 instead of saying the
    machine could not be read.
    """
    engine = vanishing_engine(root)
    with pytest.raises(MachineUnreadable):
        getattr(engine, action)(proj("vessel"))


def test_a_tmux_that_vanishes_during_a_start_is_an_honest_refusal(root: Path) -> None:
    engine = vanishing_engine(root, live=False)
    with pytest.raises(MachineUnreadable):
        engine.start(proj("vessel"))


def test_a_failed_stop_does_not_leave_a_phantom_marker(root: Path) -> None:
    """The wait must not outlive the request that could not be sent."""
    engine = vanishing_engine(root)
    with pytest.raises(MachineUnreadable):
        engine.stop(proj("vessel"))
    assert engine.stopping_since(proj("vessel")) is None


def test_a_stop_the_adapter_will_not_send_is_an_honest_refusal(root: Path) -> None:
    """#89. The sequence verifies the input box before it types, and a box it
    cannot vouch for stops the whole thing.

    The engine's job is to turn that into a refusal rather than a 500, and to
    take the marker back with it: a wait must not outlive a request that was
    never sent, which is the same rule `test_a_failed_stop_does_not_leave_a_
    phantom_marker` states for a tmux that vanished.
    """
    engine, tmux = engine_for(root, sessions={proj("vessel"): PANE}, table=RUNNING_MACHINE[1])
    tmux.pane_text[proj("vessel")] = DIRTY_INPUT_BOX

    with pytest.raises(StopRefused):
        engine.stop(proj("vessel"))
    assert engine.stopping_since(proj("vessel")) is None


def test_a_refused_repeat_stop_leaves_the_first_exit_in_place(root: Path) -> None:
    """#513. A second Stop on `exiting` claims a fresh marker; refused, it was
    dropped, and with it the FIRST stop's, whose exit had gone out: the row
    showed no stop and lost its timeout while that exit was still landing."""
    clock = FakeClock()
    engine, tmux = engine_for(
        root, sessions={proj("vessel"): PANE}, table=RUNNING_MACHINE[1], clock=clock
    )
    engine.stop(proj("vessel"))
    first = engine._stopping[proj("vessel")]
    began, exit_at = first.began, first.exit_at

    clock.advance(5)
    tmux.pane_text[proj("vessel")] = DIRTY_INPUT_BOX
    with pytest.raises(StopRefused):
        engine.stop(proj("vessel"))

    assert engine._stopping.get(proj("vessel")) is first
    assert (first.began, first.exit_at, first.withdrawn) == (began, exit_at, False)
    assert engine.stopping_since(proj("vessel")) == began


def test_a_refused_stop_types_nothing(root: Path) -> None:
    """The half that matters. A refusal that had already sent `/exit` would be
    a refusal in name only, and the thing being refused is submitting text into
    somebody else's session with their authority (#91)."""
    engine, tmux = engine_for(root, sessions={proj("vessel"): PANE}, table=RUNNING_MACHINE[1])
    tmux.pane_text[proj("vessel")] = DIRTY_INPUT_BOX

    with pytest.raises(StopRefused):
        engine.stop(proj("vessel"))
    assert not any("/exit" in keys for _, keys in tmux.sent), (
        "typed into a box it could not read"
    )


def test_stopping_a_stale_session_is_refused_by_state_not_by_screen(
    root: Path,
) -> None:
    """#98. A stale session has a tmux session and no agent in it.

    **The old sequence never worked here**, which the ticket first got wrong
    and a real tmux settled: `/exit` is not `exit`, so a shell answers
    "No such file or directory" and the session survives. The person then
    waited out the whole thirty second timeout to be offered Kill.

    So this is not a lost capability. What it is is a refusal that should come
    from the STATE, which the engine already derived, rather than from failing
    to recognise the screen: the engine knows there is no agent here without
    looking, and a refusal that says so is one a person can act on. Typing at
    that shell with the operator's authority buys nothing and is the #91
    hazard for free.
    """
    tmux = FakeTmux(sessions={proj("vessel"): PANE})
    # A shell, which is what is actually in a stale pane. The fake paints a
    # Claude Code box for anything with a session, so a test about a pane that
    # is NOT an agent has to say so.
    tmux.pane_text[proj("vessel")] = "user@host:/tmp$ "
    engine, _ = engine_for(root, sessions={proj("vessel"): PANE}, table=ps_row(PANE, 1))
    engine.tmux = tmux
    assert state_of(engine, proj("vessel")) is State.STALE

    with pytest.raises(NoAgent) as refusal:
        engine.stop(proj("vessel"))

    assert "no agent" in str(refusal.value).lower()
    assert tmux.sent == [], "typed at a shell with the operator's authority"
    assert engine.stopping_since(proj("vessel")) is None
    assert tmux.killed == [], "a refused stop escalated"


def test_stopping_a_detached_agent_is_refused_by_state_too(root: Path) -> None:
    """The other half, and the same argument.

    A detached agent has no tmux session by definition, so there is no pane to
    type into. The old sequence sent keys at one that was not there, tmux did
    nothing, and the API answered 202: a stop that reported success and could
    not possibly have worked.

    Refused from the state rather than from an empty capture, because an empty
    capture has other causes and this one is knowable without guessing.
    """
    engine, tmux = engine_for(root, table=ps_row(ORPHAN, 1, project=proj("vessel")))
    assert state_of(engine, proj("vessel")) is State.DETACHED

    with pytest.raises(NoAgent) as refusal:
        engine.stop(proj("vessel"))

    # The WHOLE phrase, not the substring. "no tmux session" is inside the
    # honest sentence too, so asserting it alone stayed green through #85's
    # rewording and would stay green if somebody put the overclaim back.
    assert "no tmux session Hitchrail can address" in str(refusal.value)
    assert tmux.sent == []
    assert engine.stopping_since(proj("vessel")) is None


def test_killing_a_detached_agent_does_not_report_a_success_it_did_not_have(
    root: Path,
) -> None:
    """#83, the half that needs no decision about signalling pids.

    `kill` is the reliable path precisely because it kills the tmux SESSION,
    which works whatever is running in it. A detached agent has no session by
    definition, so there is nothing for it to target: `kill_session` addressed
    a name that does not exist, `Tmux._try` discarded the non zero return,
    `_await_gone` polled a process that never left, and the route answered 200
    with the agent alive.

    Reporting success for something that did not happen is worse than refusing,
    and it is the same defect #98 fixed on `stop`, on the other route. Whether
    Hitchrail should gain the power to signal a bare pid is a separate question
    and stays open on the ticket.
    """
    engine, tmux = engine_for(root, table=ps_row(ORPHAN, 1, project=proj("vessel")))
    assert state_of(engine, proj("vessel")) is State.DETACHED

    with pytest.raises(NoAgent) as refusal:
        engine.kill(proj("vessel"))

    assert "no tmux session" in str(refusal.value).lower()
    assert tmux.killed == [], "targeted a session that does not exist"
    assert state_of(engine, proj("vessel")) is State.DETACHED, "the agent should be untouched"


def test_killing_a_stale_session_still_works(root: Path) -> None:
    """The other half of the same guard, and the reason it is not a blanket ban.

    A stale session HAS a tmux session; only the agent is gone. Killing it is
    exactly what `Clear` on the row does, and it must keep working, or the one
    control a stale row offers stops doing anything.
    """
    engine, tmux = engine_for(root, sessions={proj("vessel"): PANE}, table=ps_row(PANE, 1))
    assert state_of(engine, proj("vessel")) is State.STALE

    engine.kill(proj("vessel"))
    assert tmux.killed == [proj("vessel")]


def test_a_process_table_that_never_answers_is_not_an_empty_machine(root: Path) -> None:
    """The other adapter, and the direction that matters: a wedged `ps` must
    not read as "nothing is running", which would report every live agent as
    stopped and offer to start a second one in the same folder."""
    import subprocess

    def wedged(argv: list[str]) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, 10.0)

    table = snapshot(wedged)
    assert table.ok is False
    assert table.procs == []


# -- #101: a stop that ends with the agent on a prompt ---------------------

# A pane whose input row is a bright modal entry rather than an empty box. This
# is what Claude Code shows when `/exit` cannot proceed, and it is the shape the
# stop sequence itself can produce: asked to quit with background work running,
# it opens a confirmation nobody outside that terminal can answer.
MODAL_PANE = "Background work is running\n\x1b[39m\u276f\x1b[38;5;153m1. Exit and stop tasks\n"


def test_a_stop_that_times_out_on_a_prompt_says_so(root: Path) -> None:
    """#101, found by running #89's sequence against a MID TASK agent.

    `C-u` cleared the box and `Escape` genuinely interrupted, then `/exit`
    opened a modal and the agent sat on it. The row went on reading `running`,
    the wait expired, and the person was told "it has not finished" and offered
    a kill, when the truth is that it is asking them a question they cannot
    see.

    Captured ONCE, here, when the wait ends. Reading the pane on every listing
    is the cost the design refused for the session link, and a stop that times
    out is rare: this is the one moment where the answer is worth a subprocess.
    """
    tmux = FakeTmux(sessions={proj("vessel"): PANE})
    # Clear WHEN THE STOP RUNS, which is why the sequence proceeds at all: it
    # verifies the box before it types. The modal appears afterwards, opened by
    # the exit command itself, which is the whole shape of this defect.
    tmux.pane_text[proj("vessel")] = CLEAR_INPUT_BOX
    clock = FakeClock()
    sessions_dir = root / ".sessions"
    sessions_dir.mkdir(exist_ok=True)
    engine = Engine(
        make_config(root, sessions_dir=sessions_dir, agent_config_path=root / "none.json"),
        tmux=tmux,
        procs_fn=procs_from(RUNNING_MACHINE[1]),
        meminfo_fn=lambda: "MemAvailable: 8388608 kB\n",
        clock=clock,
    )
    engine.stop(proj("vessel"))
    assert engine.get(proj("vessel")).awaiting_input is False, "nothing has timed out yet"

    tmux.pane_text[proj("vessel")] = MODAL_PANE
    clock.advance(engine.config.stop_timeout + 1)
    assert engine.expire_stops() == [proj("vessel")]
    assert engine.get(proj("vessel")).awaiting_input is True


def test_a_stop_that_times_out_on_an_ordinary_box_claims_nothing(root: Path) -> None:
    """The agent is simply slow or ignoring us, which is the ordinary timeout.

    Without this, flagging every expiry would pass and the screen would blame a
    prompt that is not there.
    """
    tmux = FakeTmux(sessions={proj("vessel"): PANE})
    clock = FakeClock()
    sessions_dir = root / ".sessions"
    sessions_dir.mkdir(exist_ok=True)
    engine = Engine(
        make_config(root, sessions_dir=sessions_dir, agent_config_path=root / "none.json"),
        tmux=tmux,
        procs_fn=procs_from(RUNNING_MACHINE[1]),
        meminfo_fn=lambda: "MemAvailable: 8388608 kB\n",
        clock=clock,
    )
    engine.stop(proj("vessel"))
    clock.advance(engine.config.stop_timeout + 1)
    engine.expire_stops()
    assert engine.get(proj("vessel")).awaiting_input is False


def test_asking_again_clears_what_the_last_timeout_found(root: Path) -> None:
    """The flag describes ONE stop, not the session. A second attempt starts
    from nothing, or a prompt the person has since answered would still be
    reported at them."""
    tmux = FakeTmux(sessions={proj("vessel"): PANE})
    tmux.pane_text[proj("vessel")] = CLEAR_INPUT_BOX
    clock = FakeClock()
    sessions_dir = root / ".sessions"
    sessions_dir.mkdir(exist_ok=True)
    engine = Engine(
        make_config(root, sessions_dir=sessions_dir, agent_config_path=root / "none.json"),
        tmux=tmux,
        procs_fn=procs_from(RUNNING_MACHINE[1]),
        meminfo_fn=lambda: "MemAvailable: 8388608 kB\n",
        clock=clock,
    )
    engine.stop(proj("vessel"))
    tmux.pane_text[proj("vessel")] = MODAL_PANE
    clock.advance(engine.config.stop_timeout + 1)
    engine.expire_stops()
    assert engine.get(proj("vessel")).awaiting_input is True

    # The person answered it, so a second attempt starts from nothing.
    tmux.pane_text[proj("vessel")] = CLEAR_INPUT_BOX
    engine.stop(proj("vessel"))
    assert engine.get(proj("vessel")).awaiting_input is False


def test_a_failed_kill_keeps_the_stop_indicator(root: Path) -> None:
    """The pop moved AFTER the kill. Popping first meant a kill that failed
    took the indicator with it, so a graceful stop still in flight looked as
    though nobody had asked."""
    # A working stop, and then tmux goes away. Armed after the fact rather than
    # counted in advance, so this test says what it means: the KILL is the call
    # that fails.
    engine = vanishing_engine(root, fail_after=99)
    engine.stop(proj("vessel"))
    assert engine.stopping_since(proj("vessel")) is not None

    tmux = engine.tmux
    assert isinstance(tmux, VanishingTmux)
    tmux.vanish_next()

    with pytest.raises(MachineUnreadable):
        engine.kill(proj("vessel"))
    assert engine.stopping_since(proj("vessel")) is not None


def test_a_start_that_fails_still_reports_why_when_tmux_is_gone(root: Path) -> None:
    """`_safe_capture` exists solely for this branch, and nothing entered it.

    A tmux that went away must not replace "your session did not start, here is
    why" with a different exception entirely.
    """
    engine = vanishing_engine(root, fail_after=1, live=False)
    engine.start_grace = 0.0
    with pytest.raises((StartFailed, MachineUnreadable)):
        engine.start(proj("vessel"))


def test_a_bus_that_raises_does_not_fail_the_stop(root: Path, caplog: object) -> None:
    """A successful stop must not be reported as a failed one.

    `EventBus.publish` guarantees it does not raise; this holds if a future bus
    does not. Silent would make "events stopped arriving" unfalsifiable, so it
    logs.
    """
    import logging

    engine, _, _ = live_engine(root)

    class Exploding:
        def publish(self, event: dict[str, object]) -> None:
            raise RuntimeError("the bus is on fire")

    engine.attach_bus(Exploding())  # type: ignore[arg-type]
    with caplog.at_level(logging.ERROR, logger="hitchrail.engine"):  # type: ignore[attr-defined]
        session = engine.stop(proj("vessel"))

    assert session.stopping is True, "the stop succeeded and must be reported so"
    assert any("could not announce" in r.message for r in caplog.records)  # type: ignore[attr-defined]


def test_a_failed_start_reports_why_even_when_the_pane_cannot_be_read(
    root: Path,
) -> None:
    """`_safe_capture`'s whole reason to exist, and nothing entered it.

    While raising `StartFailed`, a tmux that has gone away must not replace
    "your session did not start, here is why" with a different exception.
    """
    sessions_dir = root / ".sessions"
    sessions_dir.mkdir(exist_ok=True)

    class CaptureFails(FakeTmux):
        def capture_pane(self, project: str, lines: int = 40, escapes: bool = False) -> str:
            raise TmuxUnavailable("tmux is gone")

    clock = FakeClock()
    engine = Engine(
        make_config(root, sessions_dir=sessions_dir),
        tmux=CaptureFails(),
        procs_fn=procs_from(ps_row(1001, 1)),
        meminfo_fn=lambda: "MemAvailable: 8388608 kB\n",
        clock=clock,
        sleep=clock.sleep,
    )
    engine.start_grace = 0.0
    with pytest.raises(StartFailed) as caught:
        engine.start(proj("vessel"))
    assert caught.value.output == "", "an unreadable pane is empty output, not a crash"


def test_an_unreadable_machine_does_not_kill_the_expiry_ticker(tmp_path: Path) -> None:
    """Phase 5 drives `expire_stops` from a ticker, and a raise ends it.

    The announce loop runs outside the lock, so `get` can fail there, and by
    then the markers are already dropped. Uncaught, one tmux hiccup means no
    stop expires again for the life of the process. Losing an announcement is
    a stale timer on one page; losing the ticker is every timer, forever.
    """
    (tmp_path / "alpha").mkdir()
    sessions_dir = tmp_path / ".sessions"
    sessions_dir.mkdir()
    now = [0.0]
    tmux = FakeTmux(sessions={proj("alpha"): 600})
    engine = Engine(
        make_config(tmp_path, sessions_dir=sessions_dir, stop_timeout=1.0),
        tmux=tmux,
        procs_fn=procs_from(ps_row(600, 1) + ps_row(601, 600, project=proj("alpha"))),
        meminfo_fn=lambda: "MemAvailable: 8388608 kB\n",
        clock=lambda: now[0],
        sleep=lambda _s: None,
    )
    engine.stop(proj("alpha"))
    now[0] = 99.0

    def gone() -> Panes:
        raise TmuxUnavailable("tmux is gone")

    tmux.panes = gone  # type: ignore[method-assign]
    # Reports the expiry rather than raising it...
    assert engine.expire_stops() == [proj("alpha")]
    # ...and the marker is gone, so the next tick does not re-expire it.
    assert engine.stopping_since(proj("alpha")) is None
    # The ticker is still usable, which is the whole point.
    assert engine.expire_stops() == []


def test_a_project_that_vanishes_between_the_listing_and_the_path_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The race the `except` in `_require_startable` exists for.

    The gate asks the listing first and resolves the path second, so a folder
    deleted between those two calls reaches `project_path` after passing the
    listing. Without the guard that surfaces as a raw `NoSuchProject` from the
    discovery layer, which the API has no code for and would return as a 500.

    Worth a test because a guard nobody can reach is worse than no guard: a
    reader who finds one stops trusting the rest. This one is reachable, and
    this is the door.
    """
    (tmp_path / "alpha").mkdir()
    sessions_dir = tmp_path / ".sessions"
    sessions_dir.mkdir()
    engine = Engine(
        make_config(tmp_path, sessions_dir=sessions_dir),
        tmux=FakeTmux(sessions={}),
        procs_fn=procs_from(""),
        meminfo_fn=lambda: "MemAvailable: 8388608 kB\n",
        sleep=lambda _s: None,
    )
    real = discovery.project_path

    def vanishing(root: Path, name: str) -> Path:
        shutil.rmtree(tmp_path / "alpha", ignore_errors=True)
        return real(root, name)

    monkeypatch.setattr(discovery, "project_path", vanishing)
    with pytest.raises(UnknownProject):
        engine.start(proj("alpha"))


def test_a_stop_that_worked_is_not_reported_as_a_timeout(tmp_path: Path) -> None:
    """Found by running a real agent, which no fake had caught.

    The agent obeyed the graceful request in about a second. The marker lived
    for the full thirty, so the session read `stopped` and `stopping` at the
    same time, and the expiry then announced a timeout for a stop that had
    worked. The user is told their agent would not stop, after it already had.
    """
    (tmp_path / "alpha").mkdir()
    sessions_dir = tmp_path / ".sessions"
    sessions_dir.mkdir()
    now = [0.0]
    table = [ps_row(600, 1) + ps_row(601, 600, project=proj("alpha"))]
    tmux = FakeTmux(sessions={proj("alpha"): 600})
    engine = Engine(
        make_config(tmp_path, sessions_dir=sessions_dir, stop_timeout=30.0),
        tmux=tmux,
        procs_fn=lambda: procs_from(table[0])(),
        meminfo_fn=lambda: "MemAvailable: 8388608 kB\n",
        clock=lambda: now[0],
        sleep=lambda _s: None,
    )
    engine.stop(proj("alpha"))
    assert engine.get(proj("alpha")).stopping, "the overlay should show while it is alive"

    # The agent obeys and exits.
    now[0] = 1.0
    table[0] = ""
    tmux.sessions = {}

    session = engine.get(proj("alpha"))
    assert session.state is State.STOPPED
    assert not session.stopping, "an overlay on a session that is not there"
    assert engine.stopping_since(proj("alpha")) is None, "the marker outlived the stop"

    # ...so the expiry has nothing to report thirty seconds later.
    now[0] = 31.0
    assert engine.expire_stops() == []


def test_the_overlay_survives_while_the_agent_is_still_running(root: Path) -> None:
    """The other half: reconciling on read must not drop a stop in flight.

    Clearing the marker whenever it is convenient would make the spinner
    vanish the moment anybody refreshed, which is the failure the fix above
    could easily have introduced.
    """
    engine, _, _ = live_engine(root)
    engine.stop(proj("vessel"))
    for _ in range(3):
        assert engine.get(proj("vessel")).stopping, "a stop in flight was reconciled away"
    assert engine.stopping_since(proj("vessel")) is not None


def _killing_engine(tmp_path: Path, polls_until_reaped: int) -> tuple[Engine, list[float]]:
    """An engine whose agent keeps running for a while after the tmux session
    goes, which is what really happens: `kill-session` returns before the
    kernel has reaped anything."""
    (tmp_path / "alpha").mkdir()
    sessions_dir = tmp_path / ".sessions"
    sessions_dir.mkdir()
    table = [ps_row(600, 1) + ps_row(601, 600, project=proj("alpha"))]
    remaining = [polls_until_reaped]
    tmux = FakeTmux(sessions={proj("alpha"): 600})

    def killed(project: str) -> None:
        tmux.sessions.pop(project, None)
        # Orphaned but alive: no pane owns it, so derivation sees `detached`.
        table[0] = ps_row(601, 1, project=proj("alpha"))

    tmux.kill_session = killed  # type: ignore[method-assign]
    now = [0.0]

    def procs() -> ProcTable:
        if remaining[0] <= 0:
            table[0] = ""
        remaining[0] -= 1
        return procs_from(table[0])()

    engine = Engine(
        make_config(tmp_path, sessions_dir=sessions_dir),
        tmux=tmux,
        procs_fn=procs,
        meminfo_fn=lambda: "MemAvailable: 8388608 kB\n",
        clock=lambda: now[0],
        sleep=lambda s: now.__setitem__(0, now[0] + s),
    )
    return engine, now


def test_kill_does_not_report_a_dying_agent_as_detached(tmp_path: Path) -> None:
    """`kill` used to hand back `detached` with a pid.

    `tmux kill-session` returns before the process finishes dying, so the pane
    map is empty while the agent is still in the table. Derivation is right to
    call that detached; handing it back from `kill` is not, because the user
    asked to kill and is told they now have a detached agent, which reads as
    the kill having failed and orphaned something.

    Raised against the stop sequence on #49 and decided here.
    """
    engine, now = _killing_engine(tmp_path, polls_until_reaped=2)
    session = engine.kill(proj("alpha"))
    assert session.state is State.STOPPED, "a dying agent was reported detached"
    assert session.pid is None
    assert now[0] <= 2.0, "the wait must stay inside the grace window"


def test_kill_still_surfaces_an_agent_that_genuinely_will_not_die(
    tmp_path: Path,
) -> None:
    """The wait is a courtesy, not a cover up.

    Past the grace window `detached` with its pid is the correct answer and the
    user needs it: that is the state the design surfaces on purpose so a person
    can act on it. Returning `stopped` here would be the lie the whole
    derivation exists to avoid.
    """
    engine, now = _killing_engine(tmp_path, polls_until_reaped=10_000)
    session = engine.kill(proj("alpha"))
    assert session.state is State.DETACHED
    assert session.pid == 601
    assert now[0] == pytest.approx(engine.kill_grace), "the wait must be bounded"


def test_list_accepts_a_listing_and_does_not_scan_the_root_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The API walks the root once per response, not twice.

    `discovery.list_projects` is `scan(root).projects`, so a caller that also
    needs the unsupported folders used to walk the root a second time for its
    own `scan`. Passing the listing in collapses that.
    """
    for name in ("alpha", "beta"):
        (tmp_path / name).mkdir()
    sessions_dir = tmp_path / ".sessions"
    sessions_dir.mkdir()
    engine, _, _ = start_engine(tmp_path, table=procs_from(""))

    scans = []
    real = discovery.scan

    def counting(root: Path) -> discovery.Listing:
        scans.append(root)
        return real(root)

    monkeypatch.setattr(discovery, "scan", counting)

    # `scan_roots` is what the engine calls now, and it qualifies every name.
    # Building the handed-in listing any other way would hand the engine
    # identifiers it cannot match, which is a different test from this one.
    listing = discovery.scan_roots(engine.config.roots)
    scans.clear()
    sessions = engine.list(listing=listing)
    assert scans == [], "the root was walked again despite being handed a listing"
    assert sorted(s.name for s in sessions) == [proj("alpha"), proj("beta")]


def test_list_without_a_listing_still_scans_for_itself(tmp_path: Path) -> None:
    """The plain form is what every caller that only wants sessions uses."""
    (tmp_path / "alpha").mkdir()
    (tmp_path / ".sessions").mkdir()
    engine, _, _ = start_engine(tmp_path, table=procs_from(""))
    assert [s.name for s in engine.list()] == [proj("alpha")]


def test_a_listing_decides_the_names_so_one_answer_cannot_contradict_itself(
    tmp_path: Path,
) -> None:
    """The consistency half, which is the real reason for the seam.

    A folder created between the caller's scan and the engine's own would
    appear in one half of a single JSON body and not the other. Handed one
    listing, both halves describe the same instant.
    """
    (tmp_path / "alpha").mkdir()
    (tmp_path / ".sessions").mkdir()
    engine, _, _ = start_engine(tmp_path, table=procs_from(""))
    listing = discovery.scan_roots(engine.config.roots)

    # The root changes after the listing was taken.
    (tmp_path / "beta").mkdir()

    assert [s.name for s in engine.list(listing=listing)] == [proj("alpha")], (
        "the engine used the live root instead of the listing it was given"
    )
    assert sorted(s.name for s in engine.list()) == [proj("alpha"), proj("beta")]


def test_session_url_is_none_for_a_stale_session(root: Path) -> None:
    """A tmux session with no agent in it: there is a pane but no pid.

    Not `NotRunning`, because something IS there and the shell can still be
    attached to. Not an error either: there is simply no link, which is the
    `url_pending` case the route reports.
    """
    engine, _ = engine_for(root, sessions={proj("vessel"): PANE}, table=ps_row(PANE, 1))
    assert engine.get(proj("vessel")).state is State.STALE
    assert engine.session_url(proj("vessel")) is None


# -- #66: a start that dies keeps what it printed ---------------------------


def test_a_dead_start_carries_the_output_and_leaves_no_session(root: Path) -> None:
    """The pane is kept alive past its process precisely so this read finds
    something. Without it the pane, the window, the session and the tmux
    server are gone inside fifty milliseconds, and `start_died` arrives empty:
    the interface then says a session died and cannot say why, which is the
    failure "Started, then exited after 3 seconds" was written to avoid.
    """
    engine, tmux, _ = start_engine(root, table=procs_from(""))
    tmux.pane_text[proj("vessel")] = "agent: missing credential\nPane is dead (status 3)"
    tmux.dead_panes.add(proj("vessel"))

    with pytest.raises(StartFailed) as raised:
        engine.start(proj("vessel"))

    assert "missing credential" in raised.value.output
    assert "status 3" in raised.value.output, "the exit status is the diagnostic"
    assert tmux.killed == [proj("vessel")], "the kept pane was not cleaned up"


def test_a_start_that_is_merely_slow_is_not_killed(root: Path) -> None:
    """`StartFailed` fires on a timeout, and a timeout is not proof of death.

    A loaded machine, a cold cache, or a grace window that was generous
    yesterday all produce one while the agent is starting perfectly well.
    Killing on every timeout would end a healthy agent, which is strictly
    worse than the empty output this whole ticket is about. The pane is
    observably dead only when it really is.
    """
    engine, tmux, _ = start_engine(root, table=procs_from(""))
    tmux.pane_text[proj("vessel")] = "agent: still waking up"
    # The pane is NOT marked dead, so the agent may still be coming.

    with pytest.raises(StartFailed):
        engine.start(proj("vessel"))

    assert tmux.killed == [], "a slow start was killed as though it had died"


def test_an_undeterminable_pane_counts_as_alive(root: Path) -> None:
    """The caller acts destructively on True, so a guess is not a reason to
    kill something."""
    engine, tmux, _ = start_engine(root, table=procs_from(""))

    def cannot_tell(project: str) -> bool:
        raise TmuxUnavailable("tmux went away")

    tmux.pane_is_dead = cannot_tell  # type: ignore[method-assign]

    with pytest.raises(StartFailed):
        engine.start(proj("vessel"))

    assert tmux.killed == []


def test_a_dead_start_reads_the_whole_scrollback(root: Path) -> None:
    """tmux writes its own "Pane is dead" line into the VISIBLE pane, so a
    bounded read can return that and nothing else while what the agent printed
    has scrolled above it."""
    engine, tmux, _ = start_engine(root, table=procs_from(""))
    tmux.pane_text[proj("vessel")] = "anything"

    with pytest.raises(StartFailed):
        engine.start(proj("vessel"))

    assert tmux.capture_lines == [0], (
        f"the dead start read {tmux.capture_lines}, not the whole scrollback"
    )


def test_a_successful_start_stops_keeping_the_pane(root: Path) -> None:
    """Left on, a later graceful exit leaves a dead pane, the session lingers,
    and the engine derives `stale` where the truth is `stopped`. That would
    silently change the outcome of the stop flow."""
    engine, tmux, _ = start_engine(root, table=running_after())

    engine.start(proj("vessel"))

    assert (proj("vessel"), False) in tmux.pane_kept, "remain-on-exit was left on"


def test_a_start_is_not_failed_by_a_tmux_that_dies_while_tidying_up(
    root: Path,
) -> None:
    """The start WORKED. Reporting it as a failure because the tidy up
    afterwards did not is the wrong answer to a cosmetic problem."""
    engine, tmux, _ = start_engine(root, table=running_after())

    def gone(project: str, keep: bool) -> None:
        raise TmuxUnavailable("tmux went away")

    tmux.keep_pane_on_exit = gone  # type: ignore[method-assign]

    assert engine.start(proj("vessel")).state is State.RUNNING


def test_a_dead_start_still_reports_when_the_cleanup_fails(root: Path) -> None:
    """The message matters more than the tidying. A machine that has lost tmux
    will not be told about it by this path."""
    engine, tmux, _ = start_engine(root, table=procs_from(""))
    tmux.pane_text[proj("vessel")] = "agent: exploded"
    tmux.dead_panes.add(proj("vessel"))

    def gone(project: str) -> None:
        raise TmuxUnavailable("tmux went away")

    tmux.kill_session = gone  # type: ignore[method-assign]

    with pytest.raises(StartFailed) as raised:
        engine.start(proj("vessel"))
    assert "exploded" in raised.value.output


# -- #102: a timed out new_session can leave a session behind ----------------


def test_a_timed_out_start_kills_the_session_tmux_may_have_created(root: Path) -> None:
    """#102. `subprocess`'s timeout kills the tmux CLIENT, not the server, and
    undoes nothing the server already did.

    So `new_session` can report unavailable while the session exists with
    `remain-on-exit` on. That session never closes its pane when the process
    exits, so it lingers and derives `stale` forever: the person sees a project
    that will not start, and a row saying there is no agent in the session.

    **Asking is not guessing.** The ticket rejected assuming either way, and
    this assumes neither: it asks `has-session` and acts on the answer.
    """
    engine, tmux = engine_for(root)
    tmux.fail_new_session = TmuxUnavailable("tmux timed out after 10.0s")

    with pytest.raises(MachineUnreadable):
        engine.start(proj("vessel"))

    assert proj("vessel") in tmux.killed, (
        "the session tmux created was left behind, so it derives stale forever"
    )


def test_a_timed_out_start_that_created_nothing_kills_nothing(root: Path) -> None:
    """The other half, and the one that would make a guess destructive. If the
    session does not exist there is nothing to clean up, and issuing a kill
    anyway would be acting on an assumption rather than an answer."""
    engine, tmux = engine_for(root)
    tmux.fail_new_session = TmuxUnavailable("tmux timed out after 10.0s")
    # The session never came into being, so there is nothing to ask about.
    tmux.new_session_creates = False

    with pytest.raises(MachineUnreadable):
        engine.start(proj("vessel"))

    assert tmux.killed == []


def test_a_cleanup_that_also_fails_does_not_replace_the_real_error(root: Path) -> None:
    """The machine is unreadable; that is what the caller must be told.

    If the tidy up cannot reach tmux either, the original refusal still stands.
    Reporting the cleanup's failure instead would name the second symptom of
    one cause and hide the first.
    """
    engine, tmux = engine_for(root)
    tmux.fail_new_session = TmuxUnavailable("tmux timed out after 10.0s")
    tmux.fail_has_session = TmuxUnavailable("tmux still gone")

    with pytest.raises(MachineUnreadable) as raised:
        engine.start(proj("vessel"))
    assert "timed out" in str(raised.value)


# -- #46: the two directions match with different strictness, deliberately ---


def test_the_pane_direction_claims_any_agent_in_its_tree(root: Path) -> None:
    """#46, half one, and this asserts the LOOSER behaviour on purpose.

    A process inside our pane is ours whatever its command line says.
    `first_matching_in_tree` accepts any marked process anywhere in the tree,
    regardless of which project the argv names, and that is a decision rather
    than an oversight: ownership beats argv.

    Constructed exactly as the ticket did: alpha's pane owns a process whose
    command line names bravo.
    """
    (root / "alpha").mkdir(exist_ok=True)
    (root / "bravo").mkdir(exist_ok=True)
    pane, wrong_agent = 500, 501
    table = ps_row(pane, 1) + ps_row(wrong_agent, pane, project=proj("bravo"))
    engine, _ = engine_for(root, sessions={proj("alpha"): pane}, table=table)

    assert engine.get(proj("alpha")).state is State.RUNNING
    assert engine.get(proj("alpha")).pid == wrong_agent, (
        "the pane direction stopped claiming a process in its own tree"
    )


def test_the_orphan_direction_demands_the_exact_argv_tail(root: Path) -> None:
    """#46, half two, and this asserts the STRICTER behaviour on purpose.

    With no pane, argv is the only evidence there is, so it has to be exact. A
    bare marker match claimed any process mentioning it: a `grep -r` for the
    marker across a project directory derived as that project's detached agent.
    """
    (root / "alpha").mkdir(exist_ok=True)
    engine, _ = engine_for(root, table=ps_row(ORPHAN, 1, project=proj("bravo")))

    assert state_of(engine, proj("alpha")) is State.STOPPED, (
        "the orphan direction claimed a process whose argv names another project"
    )


def test_the_asymmetry_is_deliberate_and_documented(root: Path) -> None:
    """**The actual deliverable of #46**, which is not a behaviour change.

    The ticket argues the looser pane match is arguably right, and that the
    real risk is a later "let us make these consistent" tidy up resolving it in
    the wrong direction: tightening the pane direction to match the project
    name would turn every running session `stale` the day `launch_argv`
    changes, which is far worse than a mislabelled pid.

    That is the failure mode this project has already hit twice with removed
    workarounds, so the reasoning is pinned where a tidy up would meet it, and
    this test fails if it is deleted.
    """
    source = (Path(__file__).parent.parent / "src" / "hitchrail" / "derive.py").read_text()
    assert "#46" in source, (
        "the reason the two directions differ is no longer written in derive.py, "
        "so the next consistency tidy up has nothing to read"
    )


def test_the_process_table_is_read_before_the_pane_map(root: Path) -> None:
    """#49. The order decides which failure the product shows under load, and
    nothing was pinning it.

    `ps` first means the table is the older of the two, so a session killed
    between the reads leaves its agent in the table with no pane owning it and
    the row derives `detached` with a pid. Reading tmux first would move that
    skew to `stale` instead.

    **Neither is wrong; the trade was invisible.** The next person reordering
    two lines for readability changes which lie the product tells under load,
    and without this nothing fails.

    The order kept is `ps` first, on the reasoning `derive.look` now states: a
    false `detached` is loud and recoverable, because the row shows a pid and
    offers a kill, whereas a false `stale` offers Start and a start gives a
    second agent in the same folder. That is the same argument that rejected
    #85's narrow fix on the same day, and it is the design's oldest one.
    """
    calls: list[str] = []

    def recording_procs() -> ProcTable:
        calls.append("ps")
        return procs_from("")()

    tmux = FakeTmux()
    real_panes = tmux.panes

    def recording_panes() -> Panes:
        calls.append("tmux")
        return real_panes()

    tmux.panes = recording_panes  # type: ignore[method-assign]
    derive.look(recording_procs, tmux)

    assert calls == ["ps", "tmux"], (
        "the read order changed, which changes whether a session killed between "
        "the two reads shows as detached or stale. See derive.look's docstring."
    )


def test_a_graceful_stop_waits_through_the_engines_injected_sleep(root: Path) -> None:
    """#95. `request_stop` defaulted its settle to a real `time.sleep`, going
    round the clock seam the architecture says every external surface uses.

    `.claude/CLAUDE.md`: "Every external surface is injected: tmux, the process table,
    memory readings, the Claude state directory, the clock. That is what makes
    the engine testable without a real machine."

    The consequence was not tidiness. A test that wanted to prove the retry
    behaviour of `_require_clear` THROUGH the engine could not control the wait,
    so it either slept for real or did not exist. It did not exist.
    """
    slept: list[float] = []
    table = ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("vessel"))
    engine, tmux = engine_for(root, sessions={proj("vessel"): PANE}, table=table)
    engine._sleep = slept.append
    tmux.pane_text[proj("vessel")] = CLEAR_INPUT_BOX

    engine.stop(proj("vessel"))

    assert slept, (
        "the stop waited on a real clock instead of the engine's injected sleep, "
        "so no test above claude_ipc can control the retry loop"
    )


def test_the_settle_seam_has_no_default_to_fall_back_to(root: Path) -> None:
    """The half that keeps it wired. A default is what let the seam be bypassed
    silently for as long as it was: the parameter existed, the unit tests passed
    a fake, and the real path slept anyway."""
    import inspect

    from hitchrail import claude_ipc

    settle = inspect.signature(claude_ipc.request_stop).parameters["settle"]
    assert settle.default is inspect.Parameter.empty, (
        "request_stop can still default its settle, so a caller that forgets to "
        "pass one sleeps on a real clock and nothing says so"
    )


def test_the_default_tmux_adapter_strips_the_token_from_what_it_spawns(root: Path) -> None:
    """#113. The wiring, which the `tmux` unit tests cannot see.

    They build a `Tmux` with `scrub_env` themselves and prove the argv, so they
    stay green if this line loses its argument and every spawned agent inherits
    the token again. This asserts the construction the product actually uses,
    and it is the only place the two halves meet.

    Built with no `tmux=`, on purpose: an injected adapter is a test's own and
    must be left as the test built it.
    """
    engine = Engine(make_config(root))

    assert engine.tmux.scrub_env == (TOKEN_ENV,)


# -- #85: an agent inside another tool's tmux session ----------------------
#
# The machine this project is actually developed on runs another tool's tmux
# sessions beside ours, and eight live agents came up `detached` at once
# because of it. None of these is reachable from a fixture that describes a
# machine where Hitchrail is the only thing that has ever run, which is why
# the defect survived a full suite for a month.

FOREIGN_PANE = 700
FOREIGN_SHELL = 701
FOREIGN_AGENT = 702


def foreign_machine(project: str) -> tuple[dict[str, int], str]:
    """Another tool's session, with a shell between its pane and the agent.

    The shell is not decoration. `look` walks DESCENDANTS rather than children
    for our own panes precisely because one sits there, and a foreign walk that
    only looked at children would call this agent unowned while claiming to
    have fixed exactly that.
    """
    table = (
        ps_row(FOREIGN_PANE, 1)
        + ps_row(FOREIGN_SHELL, FOREIGN_PANE)
        + ps_row(FOREIGN_AGENT, FOREIGN_SHELL, project=project)
    )
    return {f"cc-{project}": FOREIGN_PANE}, table


def test_an_agent_in_a_foreign_pane_names_the_session_that_owns_it(root: Path) -> None:
    """The row stops saying an agent is orphaned when a terminal has it."""
    foreign, table = foreign_machine(proj("vessel"))
    engine, _ = engine_for(root, foreign=foreign, table=table)

    session = engine.get(proj("vessel"))

    assert session.state is State.DETACHED
    assert session.foreign_session == f"cc-{proj('vessel')}"


def test_a_foreign_pane_does_not_hide_the_agent_it_owns(root: Path) -> None:
    """The reverted fix, asserted so it cannot come back.

    Skipping foreign owned candidates in `find_detached` reads as the obvious
    fix and makes the row `stopped`, which offers Start, which is a second
    agent in a folder that already has one. The agent must still be FOUND and
    the row must still point at it; only what the row SAYS changes.
    """
    foreign, table = foreign_machine(proj("vessel"))
    engine, _ = engine_for(root, foreign=foreign, table=table)

    session = engine.get(proj("vessel"))

    assert session.state is State.DETACHED, "a foreign owner must not make this stopped"
    assert session.pid == FOREIGN_AGENT, "the row must still point at the agent"


def test_a_genuine_orphan_names_no_session(root: Path) -> None:
    """The other half, and the reason the field is a name rather than a flag.

    Null means no owner was SEEN. `list-panes -a` covers the server on our own
    socket, so an agent under another socket, under screen, or under a plain
    terminal lands here too and is not orphaned at all.
    """
    engine, _ = engine_for(root, table=ps_row(ORPHAN, 1, project=proj("vessel")))

    session = engine.get(proj("vessel"))

    assert session.state is State.DETACHED
    assert session.foreign_session is None


def test_a_running_session_of_ours_names_no_foreign_owner(root: Path) -> None:
    """The overlay belongs to one state. A `running` row is ours by definition,
    and carrying an owner name there would be two answers to one question."""
    table = ps_row(PANE, 1) + ps_row(AGENT, PANE, project=proj("vessel"))
    engine, _ = engine_for(root, sessions={proj("vessel"): PANE}, table=table)

    assert engine.get(proj("vessel")).foreign_session is None


def test_reading_a_foreign_session_costs_no_extra_call(root: Path) -> None:
    """The budget, at the point the temptation to ask again would appear.

    `test_list_issues_one_tmux_call_and_one_ps_call` asserts the count on an
    empty machine. This asserts it on the machine that has foreign sessions,
    which is where a second call would be introduced to go and look at them.
    """
    foreign, table = foreign_machine(proj("vessel"))
    engine, tmux = engine_for(root, foreign=foreign, table=table)

    engine.list()

    assert tmux.panes_calls == 1
    assert tmux.capture_calls == 0


def test_a_detached_row_refuses_before_it_reaches_tmux(root: Path) -> None:
    """Renamed at #176, because it never checked what its name claimed.

    It was called `test_a_foreign_session_is_never_created_signalled_or_killed`
    and read as #85's second Done when. It is not that. Every assertion below
    passes against the code as it was BEFORE #85: `stop` refuses on `DETACHED`
    before touching tmux at all, so these lists are empty because of the
    refusal, not because of anything about foreign sessions.

    That is still worth pinning, under the name it earns: a row whose agent
    Hitchrail cannot address must reach no write path, and the refusal is what
    guarantees it rather than any downstream scoping.

    **The invariant it used to claim is pinned in
    `tests/test_tmux.py::test_no_write_verb_can_name_a_session_outside_our_prefix`,**
    which drives the real adapter and reads the argv. Verified: with
    `kill_session` mutated to drop the prefix, that test fails and this one
    passes, which is exactly the gap #176 reported.

    A fourth assertion was deleted rather than kept:

        assert f"cc-{proj('vessel')}" not in tmux.sessions

    `FakeTmux.sessions` is keyed by project name and only `new_session` writes
    to it, so a `cc-` prefixed key cannot appear under any implementation. It
    could not fail, which is worse than absent: it read as coverage.
    """
    foreign, table = foreign_machine(proj("vessel"))
    engine, tmux = engine_for(root, foreign=foreign, table=table)

    engine.list()
    with pytest.raises(NoAgent):
        # A detached row has no session of ours to type into, whoever owns it.
        engine.stop(proj("vessel"))

    assert tmux.killed == []
    assert tmux.started == []
    assert tmux.sent == []


def test_a_stop_on_a_foreign_owned_agent_refuses_the_same_way(root: Path) -> None:
    """The state did not move, so neither did any refusal that reads it.

    This is what a fifth state would have cost: every branch that switches on
    `State` would need a new arm, for an agent that behaves exactly like the
    orphan beside it.
    """
    foreign, table = foreign_machine(proj("vessel"))
    engine, _ = engine_for(root, foreign=foreign, table=table)

    with pytest.raises(NoAgent):
        engine.stop(proj("vessel"))
    with pytest.raises(NoAgent):
        engine.kill(proj("vessel"))
    with pytest.raises(AlreadyRunning):
        engine.start(proj("vessel"))


def test_a_refusal_on_a_foreign_owned_agent_says_where_it_is(root: Path) -> None:
    """#85. The refusal is the other place the row's claim was made.

    Both `stop` and `kill` opened "has no tmux session", which is the sentence
    this ticket removed from the interface for being a claim the tool cannot
    make. Worse than wrong: the person is holding a phone, the agent IS
    somewhere, and the message is the only thing that could tell them where.
    """
    foreign, table = foreign_machine(proj("vessel"))
    engine, _ = engine_for(root, foreign=foreign, table=table)

    with pytest.raises(NoAgent) as stopped:
        engine.stop(proj("vessel"))
    with pytest.raises(NoAgent) as killed:
        engine.kill(proj("vessel"))

    for refusal in (str(stopped.value), str(killed.value)):
        assert f"cc-{proj('vessel')}" in refusal
        assert "has no tmux session" not in refusal


def test_a_refusal_on_a_real_orphan_does_not_claim_there_is_no_session(root: Path) -> None:
    """The other half. We did not find an owner, which is not the same as
    there being none, and the message says the weaker true thing."""
    engine, _ = engine_for(root, table=ps_row(ORPHAN, 1, project=proj("vessel")))

    with pytest.raises(NoAgent) as refused:
        engine.stop(proj("vessel"))

    message = str(refused.value)
    assert "no tmux session Hitchrail can address" in message
    assert str(ORPHAN) in message, "the pid is the only thing left to act on"


# -- #100: a running row that is waiting on somebody -----------------------
#
# #88 answered the trust prompt case from a file, for the whole listing, in one
# read. Every OTHER modal needs the screen, which is a subprocess per row, and
# this is where that is paid for: on the sweep, never on a request.


def running_table(pid: int = AGENT, etime_s: int = 60) -> str:
    return ps_row(PANE, 1) + ps_row(pid, PANE, project=proj("vessel"), etime_s=etime_s)


def sweeping_engine(root: Path, pane: str, etime_s: int = 60) -> tuple[Engine, FakeTmux]:
    engine, tmux = engine_for(
        root, sessions={proj("vessel"): PANE}, table=running_table(etime_s=etime_s)
    )
    tmux.pane_text[proj("vessel")] = pane
    return engine, tmux


def test_the_sweep_flags_a_running_row_showing_something_other_than_a_box(root: Path) -> None:
    """The case #88 left open: a modal that is not the trust prompt.

    The row is `running` and it is telling the truth. What it is not saying is
    that the agent is holding a question only somebody at that terminal can
    answer, and on a phone there is nobody at that terminal.
    """
    engine, tmux = sweeping_engine(root, MODAL_PANE)

    assert engine.get(proj("vessel")).awaiting_input is False
    assert engine.scan_for_stuck() == [proj("vessel")]
    assert engine.get(proj("vessel")).awaiting_input is True
    assert tmux.capture_calls == 1


def test_a_draft_in_the_box_is_not_somebody_being_needed(root: Path) -> None:
    """The predicate change, at the level that matters.

    `input_is_clear` returns False for a person's half typed sentence exactly
    as it does for a modal, because #89 shortened its anchor on purpose so that
    both would match. Reused here it would tell somebody typing that they are
    needed somewhere else.
    """
    engine, tmux = sweeping_engine(root, DIRTY_INPUT_BOX)

    assert engine.scan_for_stuck() == []
    assert engine.get(proj("vessel")).awaiting_input is False
    assert tmux.capture_calls == 1, "it still had to look to find that out"


def test_a_clear_box_is_not_flagged(root: Path) -> None:
    engine, _ = sweeping_engine(root, CLEAR_INPUT_BOX)
    assert engine.scan_for_stuck() == []


def test_a_pane_with_no_prompt_row_at_all_is_not_flagged(root: Path) -> None:
    """A busy agent mid turn has printed over its own input row. Unknown is not
    evidence, and flagging it would put a warning on every working session that
    happens to be producing output."""
    engine, _ = sweeping_engine(root, "building the thing\nstill building\n")
    assert engine.scan_for_stuck() == []


def test_a_raise_in_the_sweeps_row_derivation_reaches_its_caller(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#181. `scan_for_stuck` does not promise never to raise, and this pins
    that. Its `try` covers the look and the root scan only; a raise past them
    goes to the server, whose done callback logs it, and costs one tick of the
    sweep. Catching it here would answer "nobody is waiting" on no evidence."""
    engine, _ = sweeping_engine(root, MODAL_PANE)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("a derivation that broke")

    monkeypatch.setattr(engine, "_derive", boom)
    with pytest.raises(RuntimeError, match="a derivation that broke"):
        engine.scan_for_stuck()


def test_the_sweep_leaves_a_row_that_has_a_link_alone(root: Path) -> None:
    """A row with a session link is reachable: tap it and you are there.

    This clause is what keeps the sweep free on a healthy machine, and it is
    the reason a capture is affordable at all.
    """
    engine, tmux = sweeping_engine(root, MODAL_PANE)
    (root / ".sessions" / f"{AGENT}.json").write_text('{"bridgeSessionId": "session_abc"}')

    assert engine.scan_for_stuck() == []
    assert tmux.capture_calls == 0


def test_the_sweep_leaves_a_young_row_alone(root: Path) -> None:
    """A session still painting its first screen has no input box either."""
    engine, tmux = sweeping_engine(root, MODAL_PANE, etime_s=3)

    assert engine.scan_for_stuck() == []
    assert tmux.capture_calls == 0


def test_the_sweep_spends_no_more_than_its_cap(root: Path) -> None:
    """The ceiling, per sweep, machine wide. Without it a machine full of stuck
    agents is a spawn per stuck row every second, and the number of extra
    spawns is exactly the number of rows the person most needs rendered."""
    sessions = {}
    table = ""
    for n in range(attention.MAX_CAPTURES + 5):
        (root / f"stuck{n}").mkdir(exist_ok=True)
        pane, agent = 600 + n * 2, 601 + n * 2
        sessions[proj(f"stuck{n}")] = pane
        table += ps_row(pane, 1) + ps_row(agent, pane, project=proj(f"stuck{n}"))
    engine, tmux = engine_for(root, sessions=sessions, table=table)
    for name in sessions:
        tmux.pane_text[name] = MODAL_PANE

    found = engine.scan_for_stuck()

    assert tmux.capture_calls == attention.MAX_CAPTURES
    assert len(found) == attention.MAX_CAPTURES
    # Deterministic, not whichever ten iteration happened to reach first.
    assert found == sorted(sessions)[: attention.MAX_CAPTURES]


def test_the_sweep_abandons_its_budget_rather_than_paying_every_timeout(root: Path) -> None:
    """The cap bounds COUNT and the budget bounds TIME, and only the second one
    saves the sweep from a wedged tmux.

    Ten captures at the adapter's own ten second call timeout is a hundred
    seconds, which overlaps the next sweep and the one after it.
    """
    sessions = {}
    table = ""
    for n in range(5):
        (root / f"stuck{n}").mkdir(exist_ok=True)
        pane, agent = 600 + n * 2, 601 + n * 2
        sessions[proj(f"stuck{n}")] = pane
        table += ps_row(pane, 1) + ps_row(agent, pane, project=proj(f"stuck{n}"))
    clock = FakeClock()
    engine, tmux = engine_for(root, sessions=sessions, table=table, clock=clock)
    for name in sessions:
        tmux.pane_text[name] = MODAL_PANE
    real_capture = tmux.capture_pane

    def slow_capture(project: str, lines: int = 40, escapes: bool = False) -> str:
        clock.advance(attention.BUDGET_S)
        return real_capture(project, lines, escapes)

    tmux.capture_pane = slow_capture  # type: ignore[method-assign]

    engine.scan_for_stuck()

    assert tmux.capture_calls == 1, "the budget was spent and the rest kept going anyway"


def test_a_capture_that_cannot_run_leaves_the_row_unflagged(root: Path) -> None:
    """An unreadable pane is not evidence of a prompt, and it must not take the
    sweep down with it: if this loop dies, no stop expires again for the life of
    the process."""
    engine, tmux = sweeping_engine(root, MODAL_PANE)

    def gone(project: str, lines: int = 40, escapes: bool = False) -> str:
        raise TmuxUnavailable("tmux is gone")

    tmux.capture_pane = gone  # type: ignore[method-assign]

    assert engine.scan_for_stuck() == []
    assert engine.get(proj("vessel")).awaiting_input is False


def test_an_unreadable_machine_forgets_nothing_and_claims_nothing(root: Path) -> None:
    """We could not look. That is not evidence in either direction, so a row
    already known to be waiting keeps saying so."""
    engine, _ = sweeping_engine(root, MODAL_PANE)
    engine.scan_for_stuck()

    engine._procs_fn = failing_procs

    assert engine.scan_for_stuck() == []
    assert engine._needs_a_person() == frozenset({proj("vessel")})


def test_get_and_list_agree_about_a_flagged_row_and_neither_captures(root: Path) -> None:
    """The reason the union is built in one place.

    The interface replaces a row wholesale from an event payload, so a flag
    that existed only inside `list` would blink off every time anything
    happened on the machine.
    """
    engine, tmux = sweeping_engine(root, MODAL_PANE)
    engine.scan_for_stuck()
    before = tmux.capture_calls

    from_list = {s.name: s.awaiting_input for s in engine.list()}

    assert from_list[proj("vessel")] is True
    assert engine.get(proj("vessel")).awaiting_input is True
    assert tmux.capture_calls == before, "a request path captured a pane"


def test_an_answered_prompt_is_forgotten_on_the_next_sweep(root: Path) -> None:
    """Removed rather than left to expire. Somebody answered it, and the row
    should stop saying otherwise on the next listing rather than in half a
    minute."""
    engine, tmux = sweeping_engine(root, MODAL_PANE)
    engine.scan_for_stuck()
    assert engine.get(proj("vessel")).awaiting_input is True

    tmux.pane_text[proj("vessel")] = CLEAR_INPUT_BOX

    assert engine.scan_for_stuck() == []
    assert engine.get(proj("vessel")).awaiting_input is False


def test_an_observation_expires_if_the_sweep_stops_running(root: Path) -> None:
    """The TTL is what makes a remembered observation safe to keep at all.

    A claim about a screen that outlives the thing watching it is a claim
    nobody has checked since, which is the same argument this project already
    makes for not persisting the stop marker.
    """
    clock = FakeClock()
    engine, tmux = engine_for(
        root, sessions={proj("vessel"): PANE}, table=running_table(), clock=clock
    )
    tmux.pane_text[proj("vessel")] = MODAL_PANE
    engine.scan_for_stuck()
    assert engine.get(proj("vessel")).awaiting_input is True

    clock.advance(attention.TTL_S + 1)

    assert engine.get(proj("vessel")).awaiting_input is False


def test_asking_again_clears_what_the_last_observation_found(root: Path) -> None:
    """#101's rule, extended to the second source.

    The design says this overlay describes ONE attempt. A standing observation
    that survived a fresh stop would go on reporting a prompt the person has
    since answered, which is the thing that rule exists to prevent. The sweep
    re establishes it within a second if it is still true.
    """
    engine, tmux = sweeping_engine(root, MODAL_PANE)
    engine.scan_for_stuck()
    assert engine.get(proj("vessel")).awaiting_input is True

    tmux.pane_text[proj("vessel")] = CLEAR_INPUT_BOX
    engine.stop(proj("vessel"))

    assert engine.get(proj("vessel")).awaiting_input is False


def test_the_waiting_set_is_built_once_per_listing_not_once_per_row(root: Path) -> None:
    """The note on `_stopping_guard` says `_derive` deliberately reads
    `self._stopping` WITHOUT the lock, because taking it there would put a lock
    acquisition on the path of every derived row.

    #100 gave `awaiting_input` a second source that does need the lock, since
    it iterates a dict rather than testing membership. So the union is built
    once by the caller and handed down. Built inside `_derive` instead it would
    take the lock and walk that dict once per project per listing, which is
    exactly what the existing note forbids, and nothing else in the suite would
    have noticed.
    """
    for n in range(12):
        (root / f"p{n}").mkdir(exist_ok=True)
    engine, _ = engine_for(root)
    calls = {"n": 0}
    real = engine._needs_a_person

    def counting() -> frozenset[str]:
        calls["n"] += 1
        return real()

    engine._needs_a_person = counting  # type: ignore[method-assign]

    assert len(engine.list()) >= 12
    assert calls["n"] == 1, (
        f"the waiting set was built {calls['n']} times for one listing; it "
        "belongs once per listing, not once per row"
    )


def test_a_freshly_started_agent_does_not_inherit_the_last_ones_prompt(root: Path) -> None:
    """Found in review of #100, and the sweep cannot correct it.

    `stop` cleared the standing observation and `kill` and `start` did not, so
    killing a stuck agent and starting a new one rendered a brand new session
    as "waiting for an answer". `attention.MIN_UPTIME_S` is what makes it stick:
    the new row is not a candidate for its first fifteen seconds, so nothing
    would have taken the claim back.

    The rule is #101's, one site short: a fresh attempt starts from nothing.
    """
    engine, tmux = sweeping_engine(root, MODAL_PANE)
    engine.scan_for_stuck()
    assert engine.get(proj("vessel")).awaiting_input is True

    # The agent dies and its tmux session survives it: `stale`. Through THAT
    # state rather than through `stopped`, because a stopped row is reconciled
    # on read and the clear would then be somebody else's work. `start` kills
    # the stale session and spawns into a fresh one.
    #
    # Scripted, because the table has to be stale when `start` checks and
    # running once the agent is up, which is what the real one does.
    tmux.pane_text.pop(proj("vessel"), None)
    # 1001 is the pane pid `FakeTmux.new_session` hands out, so the agent has
    # to appear under THAT pane rather than under the stale one.
    stale = ps_row(PANE, 1)
    fresh = ps_row(1001, 1) + ps_row(AGENT, 1001, project=proj("vessel"), etime_s=2)
    engine._procs_fn = ScriptedProcs(stale, stale, stale, fresh)
    assert state_of(engine, proj("vessel")) is State.STALE

    engine.start(proj("vessel"))

    assert engine.get(proj("vessel")).awaiting_input is False, (
        "a brand new agent is carrying the last one's prompt"
    )


def test_only_a_running_row_can_carry_the_waiting_flag(root: Path) -> None:
    """Why the clear has two call sites rather than four.

    Review proposed clearing after a kill and when a row is reconciled to
    `stopped` as well. Neither is observable: `derive` sets `awaiting_input`
    only on the RUNNING branch, so a stopped, stale or detached row is built
    without it whatever the engine remembers. A clear nothing can observe is
    the same defect as a guard that cannot execute, which this project already
    refuses in `Tmux.kill_session`.

    This pins the premise, so the day a non running row starts carrying the
    overlay, the argument for two call sites fails here rather than silently
    becoming wrong.
    """
    engine, tmux = sweeping_engine(root, MODAL_PANE)
    engine.scan_for_stuck()
    assert engine.get(proj("vessel")).awaiting_input is True

    # The agent is gone and so is its session: the row derives `stopped`, and
    # the engine still remembers the observation.
    engine._procs_fn = procs_from("")
    tmux.sessions.clear()

    stopped = engine.get(proj("vessel"))
    assert stopped.state is State.STOPPED
    assert stopped.awaiting_input is False
    assert proj("vessel") in engine._needs_a_person(), (
        "the observation is still held; what makes it invisible is the state"
    )


async def test_the_sweep_announces_a_row_that_started_or_stopped_waiting(root: Path) -> None:
    """Found in review of #100. Recording it and telling nobody is half a fix.

    Outside a stop wait the page does not poll: `app.js` refreshes on an SSE
    message, on reconnect, and when the tab comes back. So a flag the sweep
    sets is invisible until something unrelated happens, to the person holding
    the phone that this feature exists for.

    `expire_stops` announces for exactly this reason and its docstring says so.
    The same argument, one method over.
    """
    bus = EventBus()
    engine, tmux = sweeping_engine(root, MODAL_PANE)
    engine._bus = bus
    seen: list[dict[str, object]] = []
    bus.publish = lambda payload: seen.append(payload)  # type: ignore[assignment]

    # A real subscription, because the sweep does nothing while nobody is
    # watching and that is deliberate. The patched `publish` is how the
    # payloads are read; the subscription is what opens the gate, exactly as a
    # connected browser does.
    with bus.subscribe():
        engine.scan_for_stuck()

        assert [p["name"] for p in seen] == [proj("vessel")]
        assert seen[0]["awaiting_input"] is True

        # And again when it stops being true, because a row that quietly stays
        # flagged after the person answered is the same defect mirrored.
        seen.clear()
        tmux.pane_text[proj("vessel")] = CLEAR_INPUT_BOX
        engine.scan_for_stuck()

    assert [p["name"] for p in seen] == [proj("vessel")]
    assert seen[0]["awaiting_input"] is False


async def test_the_sweep_announces_nothing_when_nothing_changed(root: Path) -> None:
    """A page that is already right must not redraw itself once a second."""
    bus = EventBus()
    engine, _ = sweeping_engine(root, MODAL_PANE)
    engine._bus = bus
    with bus.subscribe():
        engine.scan_for_stuck()
        seen: list[object] = []
        bus.publish = lambda payload: seen.append(payload)  # type: ignore[assignment]

        engine.scan_for_stuck()

    assert seen == []


def test_the_sweep_costs_nothing_while_nobody_is_watching(root: Path) -> None:
    """Found in review of #100, and it is a regression this ticket introduced.

    Before it, an idle tick was free: `expire_stops` with no markers runs no
    subprocess. A look is a `ps`, a `tmux list-panes -a` and a file read, and
    doing that every second for the life of a user unit with no browser open
    is a cost this feature has no claim on. It also looked more often than the
    polling browser whose cost was the argument for moving off the request
    path.
    """
    bus = EventBus()
    engine, tmux = sweeping_engine(root, MODAL_PANE)
    engine._bus = bus
    assert bus.subscriber_count == 0

    assert engine.scan_for_stuck() == []

    assert tmux.panes_calls == 0, "a full machine look happened with nobody watching"
    assert tmux.capture_calls == 0


async def test_the_sweep_looks_again_as_soon_as_somebody_is(root: Path) -> None:
    """The other half: the gate must not be a way to never run.

    Async because `EventBus.subscribe` needs a running loop, which is the real
    thing rather than a stub with the right attribute: what is under test is
    that a REAL subscription flips the gate.
    """
    bus = EventBus()
    engine, tmux = sweeping_engine(root, MODAL_PANE)
    engine._bus = bus
    with bus.subscribe():
        assert engine.scan_for_stuck() == [proj("vessel")]

    assert tmux.panes_calls == 1


def test_a_clear_during_a_sweep_is_not_undone_by_evidence_older_than_it(
    root: Path,
) -> None:
    """#182. The sweep decides what is stuck OUTSIDE the lock, on purpose.

    Capturing panes under the lock would hold it across a subprocess, so
    `attention.scan` runs unguarded and only the write is guarded. That leaves
    a window: a stop lands, `_forget_attention` clears the project, and then the
    sweep takes the lock and writes back an observation it made BEFORE the
    clear. The row goes on reporting a prompt the person has just acted on,
    until the next sweep corrects it.

    The design says the overlay describes ONE attempt, so a fresh action starts
    from nothing. That property held only in the absence of this race.

    Reproduced by clearing from inside the capture, which is exactly where the
    real window is: `capture_pane` is the subprocess the lock is not held
    across. Without the epoch check this test finds `vessel` flagged.
    """
    engine, tmux = sweeping_engine(root, MODAL_PANE)
    name = proj("vessel")

    cleared: list[str] = []
    original = tmux.capture_pane

    def clear_midway(project: str, lines: int = 40, escapes: bool = False) -> str:
        # Flag set BEFORE the clear, not after. `engine.stop` captures the pane
        # itself to check the input box, so clearing through the public route
        # re-enters this hook and recurses forever. Setting it first is what
        # makes the guard hold.
        if not cleared:
            cleared.append(project)
            # `_forget_attention` rather than `stop`, and the difference is
            # only speed: it is the seam `stop` and `start` both call, so this
            # is the same clear the race is about, without a graceful stop's
            # wait or its own pane reads inside a pane read.
            engine._forget_attention(name)
        return original(project, lines, escapes)

    tmux.capture_pane = clear_midway  # type: ignore[method-assign]

    engine.scan_for_stuck()

    assert cleared, "the capture never ran, so the race was never entered"
    assert not engine.get(name).awaiting_input, (
        "a stop cleared the standing claim and the sweep put it back from "
        "evidence gathered before the clear. See #182."
    )


def test_a_listing_takes_the_stop_lock_once_per_marker_not_once_per_row(
    root: Path,
) -> None:
    """#178. The note on `_stopping_guard` said this, and the code did not.

    That note explains why `_derive` reads `self._stopping` unguarded: taking
    the lock there would put it on the path of every derived row, once per
    project per listing. The reconciliation twenty lines below took it on every
    STOPPED row, which on an ordinary machine is most of them.

    Counted rather than reasoned about, and asserted against the number of
    MARKERS rather than a constant, so the property survives a root of any size.
    """
    engine, _ = engine_for(root, sessions={}, table="")
    rows = engine.list()
    stopped = [row for row in rows if row.state is State.STOPPED]
    assert len(stopped) > 1, "this root has too few stopped rows to show the difference"

    acquisitions = 0
    real_guard = engine._stopping_guard

    class Counting:
        def __enter__(self) -> None:
            nonlocal acquisitions
            acquisitions += 1
            real_guard.acquire()

        def __exit__(self, *exc: object) -> None:
            real_guard.release()

    engine._stopping_guard = Counting()  # type: ignore[assignment]
    engine.list()
    with_no_markers = acquisitions

    # ONE, not zero: `_needs_a_person` builds the waiting set once per listing
    # under the lock, which is #100's own decision and is pinned separately by
    # `test_the_waiting_set_is_built_once_per_listing_not_once_per_row`.
    #
    # The property here is that the count does not SCALE with the rows. Before
    # #178 this listing took it six times, one per stopped row plus that one.
    assert with_no_markers == 1, (
        f"a listing of {len(stopped)} stopped rows with NO stop markers took the "
        f"lock {acquisitions} times, where only `_needs_a_person`'s single "
        f"per-listing acquisition should appear. `_derive` is meant to read "
        f"`_stopping` unguarded and take the lock only when there is a marker to "
        f"remove. See #178 and the note on `_stopping_guard`."
    )

    # **And with markers present, which the first half cannot see.** Review
    # found that `and self._stopping` (dict truthiness) in place of
    # `and name in self._stopping` restores per-row locking the moment ANY stop
    # is in flight, and passed the whole suite: the fixture above has no markers
    # at all, so the true branch was never entered and the test's own name
    # promised a property it did not reach.
    # **The LAST stopped rows, not the first**, and that is the whole of
    # whether this test works. A marker is popped as its row is derived, so
    # marking the first rows empties `_stopping` before the others are reached,
    # and a truthiness test then reads falsy for them and takes no lock: the
    # mutation passes. Marking the last rows keeps the dict non-empty across
    # every earlier row, which is where the extra acquisitions appear.
    marked = [row.name for row in stopped[-2:]]
    for name in marked:
        engine._stopping[name] = StopMarker(0.0, "exiting", "ask", exit_at=0.0)
    acquisitions = 0
    engine.list()

    assert acquisitions == 1 + len(marked), (
        f"a listing with {len(marked)} stop markers over {len(stopped)} stopped "
        f"rows took the lock {acquisitions} times, where it should take it once "
        f"per marker plus `_needs_a_person`'s single acquisition. A membership "
        f"test that is really a truthiness test scales with ROWS again. See #178."
    )


def test_a_discarded_sweep_still_drops_a_claim_it_can_no_longer_support(
    root: Path,
) -> None:
    """#182 argues this explicitly, and nothing pinned it.

    When the epoch moves, `stuck` is discarded because that evidence predates a
    clear. `clear` is NOT discarded, and the asymmetry is the argument: dropping
    a claim on stale evidence leaves a person told nothing, while keeping one
    leaves them told they are needed by a prompt that is gone.

    **The epoch is bumped by a DIFFERENT name**, and the first version of this
    test got that wrong. Clearing the project under test pops its own entry
    directly, so the claim went away whatever `clear` did and the mutation
    `stuck, clear = [], []` survived. `vessel` is the row whose claim must be
    dropped by the sweep; `other` is the unrelated stop that moves the epoch.

    **`other` is a NAME, not a project, and that is deliberate (#217).** It used
    to be given a tmux session, two `ps_row` lines and a `pane_text`, none of
    which did anything: the `root` fixture creates `vessel`, `vessel-social`,
    `a`, `ab` and `dotted.site`, so `koala` was never yielded by
    `list_root_projects`, never derived, never a candidate, and its pane was
    never read. `_forget_attention` bumps the epoch for any name at all, which
    is the only property this test needs from it, so the decoration is gone
    rather than made real. A fixture that looks like it is under test and is not
    tells the next reader something false.
    """
    other = "an-unrelated-stop"
    engine, tmux = engine_for(
        root,
        sessions={proj("vessel"): PANE, proj("vessel-social"): PANE + 1},
        table=(
            ps_row(PANE, 1)
            + ps_row(AGENT, PANE, project=proj("vessel"), etime_s=60)
            + ps_row(PANE + 1, 1)
            + ps_row(AGENT + 1, PANE + 1, project=proj("vessel-social"), etime_s=60)
        ),
    )
    name = proj("vessel")
    # **A SECOND project that would be newly marked, and it is what proves the
    # discard path was entered (#235 L2).** Without it this test could not tell
    # a discarded sweep from an ordinary one: with the pane clear, `awaiting_input`
    # ends False either way, and deleting `discarded = self._attention_epoch !=
    # epoch` from `scan_for_stuck` left it green. Measured.
    #
    # `vessel-social` sits on a modal for the whole test, so an ORDINARY sweep
    # marks it and a DISCARDED one does not. The two paths now differ in the
    # result rather than only in the route.
    newly_stuck = proj("vessel-social")
    tmux.pane_text[name] = MODAL_PANE
    tmux.pane_text[newly_stuck] = CLEAR_INPUT_BOX

    assert name in engine.scan_for_stuck(), "the claim was never established"
    assert engine.get(name).awaiting_input is True

    # The prompt is answered, so this sweep sees a clear box. An unrelated stop
    # lands mid capture and moves the epoch, which discards `stuck` only.
    tmux.pane_text[name] = CLEAR_INPUT_BOX
    tmux.pane_text[newly_stuck] = MODAL_PANE
    bumped: list[str] = []
    original = tmux.capture_pane

    def bump_midway(project: str, lines: int = 40, escapes: bool = False) -> str:
        if not bumped:
            bumped.append(project)
            engine._forget_attention(other)
        return original(project, lines, escapes)

    tmux.capture_pane = bump_midway  # type: ignore[method-assign]
    epoch_before = engine._attention_epoch
    engine.scan_for_stuck()

    assert bumped, "the capture never ran, so the discard path was not entered"
    # **`bumped` proves the CAPTURE ran, not that the epoch moved (#217).**
    # Delete `self._attention_epoch += 1` from `_forget_attention` and this test
    # stayed green: with no bump the sweep is never discarded, `clear` is applied
    # on the ordinary path, and the assertion below passes for the wrong reason.
    #
    # The epoch moving is necessary and was not sufficient (#235 L2): it says the
    # sweep SHOULD be discarded, not that it WAS. The second project below is
    # what says it was.
    assert engine._attention_epoch != epoch_before, (
        "the epoch did not move, so this sweep was never discarded and the "
        "assertion below is testing the ordinary path instead of #182's"
    )
    assert engine.get(name).awaiting_input is False, (
        "a sweep that discarded its `stuck` batch also discarded `clear`, so a "
        "person is still being told they are needed by a prompt that is gone. "
        "See #182."
    )
    # **And the other half of #182's asymmetry: `stuck` really was dropped.**
    # This project sat on a modal for the whole sweep, so an ordinary sweep marks
    # it. A discarded one must not, because that evidence predates a clear the
    # person has already acted on.
    assert engine.get(newly_stuck).awaiting_input is False, (
        "the discarded sweep still wrote its `stuck` batch, so an observation "
        "older than the clear is being reported at somebody. See #182."
    )


def test_a_claim_reconfirmed_after_the_ttl_is_kept_not_expired(root: Path) -> None:
    """Round 2 of #182 found this as a regression in round 1's own fix.

    A standing claim is kept alive by being REWRITTEN each sweep. Round 1 hoisted
    `attention.expired` above the renewal loop so a discarded sweep would not age
    what it declined to renew, and in doing so made a name that is both past
    `TTL_S` and re-confirmed by THIS sweep get written with `now` and popped by
    the same block. `changed` cannot announce the loss either, because the name
    was already in `_stuck`.

    Reachable whenever scanning pauses for longer than the TTL and then resumes:
    `scan_for_stuck` returns early with no SSE subscriber, so closing the phone
    page for half a minute and reopening it is enough. The row then drops
    instead of being re-flagged, which is the harm #182 exists to remove.
    """
    clock = FakeClock()
    engine, tmux = engine_for(
        root,
        sessions={proj("vessel"): PANE},
        table=running_table(etime_s=60),
        clock=clock,
    )
    name = proj("vessel")
    tmux.pane_text[name] = MODAL_PANE

    assert engine.scan_for_stuck() == [name], "the claim was never established"

    # Longer than the TTL, which is what a closed page or a truncated budget
    # produces. The pane still shows the prompt, so this sweep re-confirms it.
    clock.now += attention.TTL_S + 1

    engine.scan_for_stuck()
    assert engine.get(name).awaiting_input is True, (
        "a claim past the TTL that this very sweep re-confirmed was expired by "
        "the same block that renewed it, and silently: `changed` is empty "
        "because the name was already there. See #182 round 2."
    )


async def test_a_claim_reconfirmed_after_the_ttl_is_announced(root: Path) -> None:
    """#218. The test above proves the claim is KEPT; this one proves it is TOLD.

    Two representations of one fact: `changed` asked the store (`in
    self._stuck`), the interface asks the view (`attention.standing`, filtered
    by the TTL), and inside the gap they disagreed. A name past `TTL_S` was
    still in the dict, so a sweep that re-confirmed it computed "nothing
    changed" and announced nothing, while the page, which had read `standing`
    on reconnect, showed the row as not waiting. The server knew; nobody was
    told. Closing a phone for thirty seconds reaches it, because the prune
    lived inside the sweep and an unwatched engine prunes nothing.

    **Asserted on the EVENT, not on `awaiting_input`.** Every existing test
    read the flag or the dict, and the flag reads True either way once the
    entry is renewed, which is exactly why this survived.
    """
    clock = FakeClock()
    bus = EventBus()
    engine, tmux = engine_for(
        root,
        sessions={proj("vessel"): PANE},
        table=running_table(etime_s=60),
        clock=clock,
    )
    engine._bus = bus
    name = proj("vessel")
    tmux.pane_text[name] = MODAL_PANE
    seen: list[dict[str, object]] = []
    bus.publish = lambda payload: seen.append(payload)  # type: ignore[assignment]

    with bus.subscribe():
        assert engine.scan_for_stuck() == [name]
        assert [p["name"] for p in seen] == [name], "the first claim was never announced"

        # Past the TTL with nobody sweeping: the page that reconnects now reads
        # `standing` and shows the row as NOT waiting.
        clock.now += attention.TTL_S + 1
        assert name not in engine._needs_a_person()

        seen.clear()
        engine.scan_for_stuck()

    assert [(p["name"], p["awaiting_input"]) for p in seen] == [(name, True)], (
        "a claim re-confirmed after its TTL was kept and announced to nobody: "
        "the store still held the name, so `changed` said nothing changed, "
        "while the interface had already read it as expired. See #218."
    )


def test_a_discarded_sweep_ages_nothing(root: Path) -> None:
    """The other half, which round 2 found had no test at all.

    A sweep whose epoch moved discards its evidence. It must not then age an
    entry it declined to renew, or a row is dropped on evidence the sweep does
    not trust. Replacing `aging = [] if discarded else ...` with an
    unconditional expiry passes 325 tests without this one.
    """
    clock = FakeClock()
    engine, tmux = engine_for(
        root,
        sessions={proj("vessel"): PANE},
        table=running_table(etime_s=60),
        clock=clock,
    )
    name = proj("vessel")
    tmux.pane_text[name] = MODAL_PANE
    assert engine.scan_for_stuck() == [name]

    clock.now += attention.TTL_S + 1
    bumped: list[str] = []
    original = tmux.capture_pane

    def bump_midway(project: str, lines: int = 40, escapes: bool = False) -> str:
        if not bumped:
            bumped.append(project)
            # An unrelated project, so the claim under test is not popped
            # directly: only the EPOCH moves.
            engine._forget_attention(proj("koala"))
        return original(project, lines, escapes)

    tmux.capture_pane = bump_midway  # type: ignore[method-assign]
    before = engine._attention_epoch
    engine.scan_for_stuck()

    assert engine._attention_epoch != before, "the epoch never moved"
    # **Asserted on `_stuck`, not on `awaiting_input`.** Past the TTL,
    # `attention.standing` already excludes the entry, so the row reads False
    # either way and the first version of this test failed for a reason that had
    # nothing to do with aging. What the fix protects is the ENTRY: a discarded
    # sweep must leave it there, so the next trusted scan can renew it rather
    # than having to rediscover it.
    assert name in engine._stuck, (
        "a sweep that discarded its evidence still aged a claim it declined to "
        "renew, so the next scan has to rediscover it instead of renewing it. "
        "See #182."
    )


# -- #243: the ceiling beside a row's figure ---------------------------------


def test_a_running_row_carries_what_bounds_it(root: Path) -> None:
    """Through the injected reader, never the real cgroup tree: the hermetic
    tier reads nothing under /sys. The reader is asked with the agent's pid
    and the answer rides on the row."""
    asked: list[int] = []

    def ceiling(pid: int) -> int | None:
        asked.append(pid)
        return 4096

    engine, _ = engine_for(
        root,
        sessions={proj("vessel"): PANE},
        table=running_table(etime_s=60),
        ceiling_fn=ceiling,
    )
    row = engine.get(proj("vessel"))
    assert row.ram_limit_mb == 4096
    assert asked == [row.pid]


def test_a_stopped_row_has_no_pid_to_bound(root: Path) -> None:
    engine, _ = engine_for(root, ceiling_fn=lambda pid: 4096)
    assert engine.get(proj("vessel")).ram_limit_mb is None


def test_the_ceiling_is_read_once_per_pid_per_ttl(root: Path) -> None:
    """The reader is ten sysfs reads, measured at 665 microseconds, and the
    listing route asks once per running row on every poll. Two listings
    inside the TTL read once; one past it reads again, so a limit changed on
    the machine shows up, bounded by the same window the attention overlay
    accepts."""
    clock = FakeClock()
    calls: list[int] = []

    def ceiling(pid: int) -> int | None:
        calls.append(pid)
        return 2048

    engine, _ = engine_for(
        root,
        sessions={proj("vessel"): PANE},
        table=running_table(etime_s=60),
        clock=clock,
        ceiling_fn=ceiling,
    )
    engine.get(proj("vessel"))
    engine.get(proj("vessel"))
    assert len(calls) == 1, "a second listing inside the TTL read the tree again"
    clock.now += ram.CEILING_TTL_S + 1
    engine.get(proj("vessel"))
    assert len(calls) == 2, "a listing past the TTL kept a stale ceiling"


def test_the_ceiling_cache_survives_two_threads_pruning_at_once(root: Path) -> None:
    """Round 1 review of Phase 13. The listing runs on the request executor and
    the attention sweep on its own, and both ask `_ceiling_mb`. The prune
    rebuilt the dict by iterating it, so two threads expiring the same pids
    could raise `dictionary changed size during iteration`, a 500 on the
    route the page polls hardest. Driven hard: many pids, a TTL that has
    always expired, two threads, and the exceptions collected rather than
    hoped against."""
    clock = FakeClock()
    engine, _ = engine_for(root, clock=clock, ceiling_fn=lambda pid: 1)
    clock.now = ram.CEILING_TTL_S * 1000  # far past every entry's expiry
    failures: list[BaseException] = []

    def hammer(offset: int) -> None:
        try:
            for i in range(8000):
                engine._ceiling_mb(offset + (i % 3000))
        except BaseException as exc:  # the point is to see it
            failures.append(exc)

    import threading

    threads = [threading.Thread(target=hammer, args=(n,)) for n in (0, 1500)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert failures == [], failures


@pytest.mark.parametrize("call", ["open_pidfd", "send_signal", "close_pidfd"])
def test_no_engine_built_with_defaults_reaches_a_real_pidfd_call(root: Path, call: str) -> None:
    """#418. The guard for `no_real_pidfd`: an engine built with no pidfd
    seam resolves each call through the refusal, never the syscall, so a
    fake pid from a hermetic test is never signalled on this machine."""
    engine = Engine(make_config(root))
    with pytest.raises(AssertionError, match="a real pidfd call was reached"):
        getattr(engine._pidfd, call)(4242, *([0] if call == "send_signal" else []))


def test_no_engine_built_with_defaults_reads_the_real_cgroup_tree(root: Path) -> None:
    """#250. The guard for the autouse stub in conftest: an engine built with
    no `ceiling_fn`, the way twenty-odd tests build one, resolves its
    default through the stub and never through the real reader. If the
    fixture is removed or renamed, this reaches `/proc` and fails on the
    call count."""
    import conftest

    engine = Engine(make_config(root))
    before = len(conftest.STUB_CEILING_CALLS)
    assert engine._ceiling_mb(4242) is None
    assert conftest.STUB_CEILING_CALLS[before:] == [4242], (
        "an engine built with defaults did not reach the stub, so it read the real tree"
    )


# -- #189: a tmux server on another socket, found by ancestry ----------------

OTHER_SERVER = 800
OTHER_SHELL = 801
OTHER_AGENT = 802


def other_socket_machine(project: str, server_args: str = "tmux -S /tmp/other/s") -> str:
    """An agent under a tmux server Hitchrail does not talk to: NOT in the
    pane map, since `list-panes -a` runs against our own socket, but a row
    in the same `ps`, and the agent's ancestor."""
    return (
        ps_row(OTHER_SERVER, 1, args=server_args)
        + ps_row(OTHER_SHELL, OTHER_SERVER, args="bash")
        + ps_row(OTHER_AGENT, OTHER_SHELL, project=project)
    )


def test_an_agent_under_a_tmux_on_another_socket_names_the_server(root: Path) -> None:
    """The row can say a tmux holds it, and cannot name the session: the
    name lives on a socket we never open. State and refusals are unchanged;
    what changes is the words, and where the End control is offered."""
    engine, _ = engine_for(root, table=other_socket_machine(proj("vessel")))
    session = engine.get(proj("vessel"))
    assert session.state is State.DETACHED
    assert session.pid == OTHER_AGENT
    assert session.foreign_session is None
    assert session.foreign_server_pid == OTHER_SERVER
    assert session.as_dict()["foreign_server_pid"] == OTHER_SERVER
    with pytest.raises(NoAgent, match="a tmux server Hitchrail is not configured for"):
        engine.kill(proj("vessel"))
    with pytest.raises(NoAgent):
        engine.stop(proj("vessel"))


def test_a_genuine_orphan_still_says_what_it_said(root: Path) -> None:
    engine, _ = engine_for(root, table=ps_row(ORPHAN, 1, project=proj("vessel")))
    session = engine.get(proj("vessel"))
    assert session.state is State.DETACHED
    assert session.foreign_session is None
    assert session.foreign_server_pid is None
    with pytest.raises(NoAgent, match="no tmux session Hitchrail can address"):
        engine.kill(proj("vessel"))


def test_an_agent_that_outlived_its_pane_under_our_own_server_is_detached(root: Path) -> None:
    """Our own server above an agent no pane of ours owns is not "elsewhere"
    (#189, found by the live pidfd test run from inside a tmux). The pane
    map on our socket saw nothing owning it, so it outlived its pane under
    our server: the detached case End exists for. The fake's `server_pid`
    is the tmux row in the table, as `#{pid}` would report it."""
    engine, tmux = engine_for(root, table=other_socket_machine(proj("vessel")))
    tmux.server_pid = OTHER_SERVER
    session = engine.get(proj("vessel"))
    assert session.state is State.DETACHED
    assert session.foreign_session is None
    assert session.foreign_server_pid is None, "our own server was reported as another tool's"
    with pytest.raises(NoAgent, match="no tmux session Hitchrail can address"):
        engine.kill(proj("vessel"))


def test_a_tmuxinator_ancestor_is_not_claimed_as_a_tmux(root: Path) -> None:
    """`is_tmux_argv`'s existing rule, not relaxed to make this easier:
    `tmuxinator`, `tmuxp` and `tmuxifier` spawn tmux and are not it."""
    table = other_socket_machine(proj("vessel"), server_args="tmuxinator start work")
    engine, _ = engine_for(root, table=table)
    assert engine.get(proj("vessel")).foreign_server_pid is None


def test_a_visible_owner_wins_over_the_ancestry(root: Path) -> None:
    """When the pane map saw the owner, the session is named and the server
    walk is not consulted: the name is the better answer."""
    foreign, table = foreign_machine(proj("vessel"))
    engine, _ = engine_for(root, foreign=foreign, table=table)
    session = engine.get(proj("vessel"))
    assert session.foreign_session == f"cc-{proj('vessel')}"
    assert session.foreign_server_pid is None


def test_a_stop_reads_end_to_end_in_the_log(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#167's reason to exist: "what did Stop do" answered from the journal.

    Captured on the `hitchrail` parent, so the quarantine's lines and the
    engine's arrive in one list, in the order they were written.
    """
    engine, tmux, clock = live_engine(root)
    with caplog.at_level(logging.INFO, logger="hitchrail"):
        engine.stop(proj("vessel"))
        engine._procs_fn = procs_from("")
        tmux.sessions.pop(proj("vessel"))
        clock.advance(4)
        engine.list()

    lines = [r.getMessage() for r in caplog.records]
    expected = [
        "requested, the row reads",
        "to clear the input box",
        "to interrupt",
        "box still clear, sent",
        "exit requested, waiting up to",
        "the agent exited after ",
    ]
    found = [next(i for i, line in enumerate(lines) if part in line) for part in expected]
    assert found == sorted(found), f"out of order: {lines}"
    assert all(proj("vessel") in lines[i] for i in found), "a line that does not say which"
    # The duration is the point of the last line: a one second wrap up that did
    # nothing is only visible as a number (Phase 19's premortem).
    assert re.search(r"exited after \d+\.\ds$", lines[found[-1]])


def test_a_stop_that_gives_up_says_so_in_the_log(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine, _, clock = live_engine(root)
    engine.stop(proj("vessel"))
    clock.advance(engine.config.stop_timeout + 1)
    with caplog.at_level(logging.INFO, logger="hitchrail.engine"):
        engine.expire_stops()
    assert "gave up waiting after" in caplog.text
    assert "still running" in caplog.text


def test_a_stop_that_worked_unwatched_is_not_logged_as_given_up(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#167 review, round 1: with no browser connected nothing reads the row,
    so the marker of a stop that WORKED survives to the timer. The line has
    to come from the row read after it, or the journal says the stop failed."""
    engine, tmux, clock = live_engine(root)
    engine.stop(proj("vessel"))
    engine._procs_fn = procs_from("")
    tmux.sessions.pop(proj("vessel"))
    clock.advance(engine.config.stop_timeout + 1)
    with caplog.at_level(logging.INFO, logger="hitchrail.engine"):
        assert engine.expire_stops() == [proj("vessel")]
    assert "still running" not in caplog.text
    assert "gave up" not in caplog.text
    assert "after the agent had already exited" in caplog.text


def test_a_start_that_fails_never_logs_running(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#389. The line before the attempt is intent; only the confirmation
    after it may say the agent is running."""
    engine, tmux, _ = start_engine(root)
    tmux.fail_new_session = TmuxUnavailable("tmux is gone")
    with caplog.at_level(logging.INFO, logger="hitchrail"), pytest.raises(MachineUnreadable):
        engine.start(proj("vessel"))
    assert f"start {proj('vessel')}: starting in" in caplog.text
    assert "running" not in caplog.text


def test_a_start_that_succeeds_logs_its_pid(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine, _, _ = start_engine(root, table=running_after())
    with caplog.at_level(logging.INFO, logger="hitchrail"):
        started = engine.start(proj("vessel"))
    assert f"running as pid {started.pid}" in caplog.text


def test_a_stale_row_at_expiry_is_not_logged_as_given_up(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#390. The agent exited and only its session outlived it, which is a
    stop that worked, not one that failed."""
    engine, _, clock = live_engine(root)
    engine.stop(proj("vessel"))
    engine._procs_fn = procs_from(ps_row(PANE, 1))
    clock.advance(engine.config.stop_timeout + 1)
    with caplog.at_level(logging.INFO, logger="hitchrail.engine"):
        engine.expire_stops()
    assert engine.get(proj("vessel")).state is State.STALE
    assert "gave up" not in caplog.text
    assert "the agent exited and its tmux session remains" in caplog.text


def test_an_unwatched_exit_says_how_long_it_took_at_most(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#390. The commonest unwatched case, and a one second wrap up is only
    visible as a number (Phase 19's premortem)."""
    engine, tmux, clock = live_engine(root)
    engine.stop(proj("vessel"))
    engine._procs_fn = procs_from("")
    tmux.sessions.pop(proj("vessel"))
    clock.advance(engine.config.stop_timeout + 1)
    with caplog.at_level(logging.INFO, logger="hitchrail.engine"):
        engine.expire_stops()
    assert re.search(r"already exited, within \d+", caplog.text)


def test_an_unreadable_expiry_still_says_a_person_is_needed(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#390. The look at the pane happened; the machine read after it failed,
    and the warning must not drop what the look found."""
    engine, tmux, clock = live_engine(root)
    engine.stop(proj("vessel"))
    tmux.pane_text[proj("vessel")] = MODAL_PANE
    engine._procs_fn = failing_procs
    clock.advance(engine.config.stop_timeout + 1)
    with caplog.at_level(logging.INFO, logger="hitchrail.engine"):
        engine.expire_stops()
    assert "machine could not be read" in caplog.text
    assert "its screen is waiting on a person" in caplog.text


def test_a_refused_stop_says_why_in_the_log(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine, tmux, _ = live_engine(root)
    tmux.pane_text[proj("vessel")] = "not a box anyone can read"
    with caplog.at_level(logging.INFO, logger="hitchrail.engine"), pytest.raises(StopRefused):
        engine.stop(proj("vessel"))
    assert f"stop {proj('vessel')}: refused" in caplog.text


def test_pane_output_never_reaches_a_log(root: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A pane is whatever the agent printed while reading private code, and a
    journal keeps it. The caller gets the output; no log line does, at any
    level."""
    engine, tmux, _ = start_engine(root, table=procs_from(ps_row(1001, 1)))
    tmux.pane_text[proj("vessel")] = "PANE-ONLY-7f3a private diff"
    with caplog.at_level(logging.DEBUG, logger="hitchrail"), pytest.raises(StartFailed):
        engine.start(proj("vessel"))
    assert "no agent appeared" in caplog.text, "the failure itself must be logged"
    assert "PANE-ONLY-7f3a" not in caplog.text
