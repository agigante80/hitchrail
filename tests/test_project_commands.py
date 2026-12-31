"""#530: one project's own start command, from the config file.

Two halves that only work together. Start must run exactly the operator's
argv, with no default flag added: a default that came back would bring the
permission bypass with it. And derivation must still find that agent once its
terminal is gone, though its argv is not the one `launch_argv` builds, or the
row reads `stopped` and Start puts a second agent in the folder.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from conftest import REAL_ARGV_OF, FakeClock, FakeTmux, procs_from, ps_row
from hitchrail import agy_ipc, claude_ipc, derive
from hitchrail.cli import build_config, main, parse_args, preflight, startup_block
from hitchrail.config import Config, ConfigError
from hitchrail.engine import Engine
from hitchrail.events import EventBus
from hitchrail.roots import Root
from hitchrail.server import create_app
from hitchrail.sessions import MachineUnreadable, StartFailed, State
from support import make_config
from test_engine import running_after
from test_settings_route import HEADERS

NOTES = "main~notes"
OTHER = "main~other"
LAUNCHER = "/opt/launch"
AGENT = 4242
# What a launcher execs: the marker and the project, among flags of its own,
# and no `--dangerously-skip-permissions`.
LAUNCHED = ("claude", "--remote-control", NOTES, "--channels", "plugin:x")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    for folder in ("notes", "other"):
        (tmp_path / folder).mkdir()
    return tmp_path


def _engine(
    root: Path,
    procs: object,
    *,
    sessions: dict[str, int] | None = None,
    command: tuple[str, ...] = (LAUNCHER,),
    argv_of: Callable[[int], tuple[str, ...]] | None = None,
) -> tuple[Engine, FakeTmux]:
    tmux = FakeTmux(sessions=sessions)
    clock = FakeClock()
    engine = Engine(
        make_config(root, project_commands={NOTES: command}, sessions_dir=root / ".s"),
        tmux=tmux,
        procs_fn=procs,  # type: ignore[arg-type]
        meminfo_fn=lambda: "MemAvailable: 9000000 kB\n",
        clock=clock,
        sleep=clock.sleep,
        argv_of=argv_of,
    )
    return engine, tmux


# -- Start -----------------------------------------------------------------


def test_start_runs_the_command_and_nothing_else(root: Path) -> None:
    engine, tmux = _engine(
        root,
        running_after(NOTES),
        command=(LAUNCHER, "--fast", "a b"),
        argv_of=lambda pid: LAUNCHED,
    )
    assert engine.start(NOTES).state is State.RUNNING
    assert tmux.started == [(NOTES, str(root / "notes"), [LAUNCHER, "--fast", "a b"])]


def test_a_project_without_a_command_starts_as_it_did(root: Path) -> None:
    engine, tmux = _engine(root, running_after(OTHER))
    engine.start(OTHER)
    assert tmux.started == [
        (OTHER, str(root / "other"), claude_ipc.launch_argv("claude", OTHER))
    ]


def test_only_the_launcher_is_logged_and_never_its_arguments(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    engine, _ = _engine(
        root,
        running_after(NOTES),
        command=(LAUNCHER, "--token", "EXAMPLE"),
        argv_of=lambda pid: LAUNCHED,
    )
    engine.start(NOTES)
    assert any(
        "starting in" in r.getMessage() and LAUNCHER in r.getMessage() for r in caplog.records
    )
    assert "EXAMPLE" not in caplog.text


def test_a_launcher_that_drops_the_marker_is_a_failed_start_over_a_stale_row(
    root: Path,
) -> None:
    """The documented cost of a launcher that does not name its project: the
    process lives, and nothing here can tell that it is an agent."""
    unmarked = procs_from(ps_row(1001, 1) + ps_row(AGENT, 1001, args="claude --channels x"))
    engine, _ = _engine(root, unmarked)
    with pytest.raises(StartFailed):
        engine.start(NOTES)
    assert engine.get(NOTES).state is State.STALE


def test_a_launched_agent_in_its_pane_is_running(root: Path) -> None:
    table = procs_from(ps_row(1001, 1) + ps_row(AGENT, 1001, args=" ".join(LAUNCHED)))
    engine, _ = _engine(root, table, sessions={NOTES: 1001}, argv_of=lambda pid: LAUNCHED)
    row = engine.get(NOTES)
    assert (row.state, row.pid) == (State.RUNNING, AGENT)


def test_the_env_in_front_of_a_launcher_is_not_its_agent(root: Path) -> None:
    """`env` carries the same argument list and is replaced by the launcher."""
    wrapped = ("env", "-u", "HITCHRAIL_TOKEN", *LAUNCHED)
    table = procs_from(ps_row(1001, 1, args=" ".join(wrapped)))
    engine, _ = _engine(root, table, sessions={NOTES: 1001}, argv_of=lambda pid: wrapped)
    assert engine.get(NOTES).state is State.STALE


SHELL = ("/bin/sh", LAUNCHER, "--remote-control", NOTES)  # then runs `claude "$@"`
QUOTED = ("/bin/sh", "-c", f"claude --remote-control {NOTES}; echo done")


@pytest.mark.parametrize("wrapper", [SHELL, QUOTED])
@pytest.mark.parametrize("in_a_pane", [True, False])
def test_a_launcher_that_stays_the_parent_is_not_taken_for_its_agent(
    root: Path, wrapper: tuple[str, ...], in_a_pane: bool
) -> None:
    """The wrapper's command line names the project too. Its pid finds no
    session link, and Kill on a detached row would end it and not the agent.
    The agent's own child, whose line quotes the marker, is not it either."""
    argvs = {
        1001: wrapper,
        AGENT: LAUNCHED,
        5000: ("sh", "-c", f"grep -- '--remote-control {NOTES}' x"),
    }
    parents = {1001: 1, AGENT: 1001, 5000: AGENT}
    table = procs_from(
        "".join(ps_row(p, parents[p], args=" ".join(a)) for p, a in argvs.items())
    )
    engine, _ = _engine(
        root, table, sessions={NOTES: 1001} if in_a_pane else None, argv_of=argvs.__getitem__
    )
    row = engine.get(NOTES)
    assert (row.state, row.pid) == (State.RUNNING if in_a_pane else State.DETACHED, AGENT)


def test_an_agent_started_by_hand_in_the_pane_still_reads_running(root: Path) -> None:
    by_hand = ("claude", "--remote-control", "something-else")
    table = procs_from(ps_row(1001, 1) + ps_row(AGENT, 1001, args=" ".join(by_hand)))
    engine, _ = _engine(root, table, sessions={NOTES: 1001}, argv_of=lambda pid: by_hand)
    assert engine.get(NOTES).state is State.RUNNING


# -- the detached direction ------------------------------------------------


def _detached(root: Path, argv: tuple[str, ...], project: str = NOTES) -> Engine:
    table = procs_from(ps_row(AGENT, 1, args=" ".join(argv)))
    return _engine(root, table, argv_of=lambda pid: argv)[0]


@pytest.mark.parametrize(
    "argv",
    [
        LAUNCHED,
        ("claude", "--channels", "plugin:x", f"--remote-control={NOTES}", "--verbose"),
        # Started before the entry was written, by the default argv.
        tuple(claude_ipc.launch_argv("claude", NOTES)),
    ],
)
def test_an_agent_a_launcher_started_is_detached_once_its_session_is_gone(
    root: Path, argv: tuple[str, ...]
) -> None:
    row = _detached(root, argv).get(NOTES)
    assert (row.state, row.pid) == (State.DETACHED, AGENT)


@pytest.mark.parametrize(
    "argv",
    [
        # One element that quotes the whole command line, as an editor or a
        # `sh -c` holds it. `ps` prints it exactly as the agent's own.
        ("vim", f"claude --remote-control {NOTES} --channels x"),
        ("claude", "--remote-control", f"{NOTES}-old", "--verbose"),
        ("claude", f"--remote-control={NOTES}-old", "--verbose"),
        ("claude", "--remote-control", "--verbose", NOTES, "-x"),
        # Gone, or a zombie: an empty command line.
        (),
    ],
)
def test_a_process_that_is_not_that_agent_is_not_taken_for_it(
    root: Path, argv: tuple[str, ...]
) -> None:
    table = procs_from(ps_row(AGENT, 1, args=f"x --remote-control {NOTES} y"))
    engine, _ = _engine(root, table, argv_of=lambda pid: argv)
    assert engine.get(NOTES).state is State.STOPPED


@pytest.mark.parametrize("gone", [FileNotFoundError(2, "gone"), ProcessLookupError(3, "gone")])
def test_a_process_that_exits_between_the_reads_is_not_a_match(
    root: Path, gone: OSError
) -> None:
    def read(pid: int) -> tuple[str, ...]:
        raise gone

    table = procs_from(ps_row(AGENT, 1, args=" ".join(LAUNCHED)))
    assert _engine(root, table, argv_of=read)[0].get(NOTES).state is State.STOPPED


def test_an_argv_that_cannot_be_read_is_an_unreadable_machine(root: Path) -> None:
    def read(pid: int) -> tuple[str, ...]:
        raise PermissionError(13, "no")

    table = procs_from(ps_row(AGENT, 1, args=" ".join(LAUNCHED)))
    with pytest.raises(MachineUnreadable):
        _engine(root, table, argv_of=read)[0].get(NOTES)


def test_a_look_taken_without_a_reader_refuses_rather_than_answers_stopped(
    root: Path,
) -> None:
    config = make_config(root, project_commands={NOTES: (LAUNCHER,)})
    tmux = FakeTmux()
    machine = derive.look(procs_from(ps_row(AGENT, 1, args=" ".join(LAUNCHED))), tmux)
    with pytest.raises(MachineUnreadable):
        derive.derive(NOTES, machine, config, tmux, ())


def test_a_project_without_a_command_reads_no_argv(root: Path) -> None:
    def read(pid: int) -> tuple[str, ...]:
        raise AssertionError("read an argv nobody asked for")

    table = procs_from(ps_row(AGENT, 1, args=" ".join(LAUNCHED)))
    assert _engine(root, table, argv_of=read)[0].get(OTHER).state is State.STOPPED


def test_antigravity_is_known_by_its_folder_and_a_bare_remote_control() -> None:
    folder = Path("/r/notes")
    runs = agy_ipc.Antigravity().runs_project
    assert runs(("agy", "--remote-control", "--add-dir=/r/notes", "--x"), NOTES, folder)
    assert runs(("agy", "--add-dir=/r/notes", "--remote-control"), NOTES, folder)
    assert not runs(("agy", "--remote-control", "--add-dir=/r/notes-old"), NOTES, folder)
    assert not runs(("agy", "--add-dir=/r/notes"), NOTES, folder)
    # Another project's agy, given this folder as an extra one to read.
    extra = ("agy", "--remote-control", "--add-dir=/r/other", "--add-dir=/r/notes")
    assert not runs(extra, NOTES, folder)
    # Another project's Claude Code agent, given this folder to read.
    assert not runs(("claude", "--remote-control", OTHER, "--add-dir=/r/notes"), NOTES, folder)


def test_the_real_reader_keeps_the_argument_boundaries() -> None:
    """The one fact `ps` loses, and the reason this seam exists."""
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; print(1, flush=True); time.sleep(30)", "a b", ""],
        stdout=subprocess.PIPE,
    )
    try:
        assert child.stdout is not None
        child.stdout.readline()
        assert REAL_ARGV_OF(child.pid)[3:] == ("a b", "")
    finally:
        child.kill()
        child.communicate()
    with pytest.raises(OSError):
        REAL_ARGV_OF(child.pid)


# -- the config file -------------------------------------------------------


def _config(root: Path, table: str) -> Config:
    path = root / "config.toml"
    path.write_text(f'{table}\n[[roots]]\nlabel = "main"\npath = "{root}"\n')
    path.chmod(0o644)
    return build_config(parse_args(["--config", str(path)]))


def _launcher(root: Path, name: str = "launch") -> Path:
    launcher = root / name
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o755)
    return launcher


def _entry(command: str, project: str = NOTES) -> str:
    return f'[projects."{project}"]\ncommand = {command}\n'


def test_the_file_gives_a_project_its_command(root: Path) -> None:
    config = _config(root, _entry(f'["{LAUNCHER}", "--fast"]'))
    assert config.project_commands == {NOTES: (LAUNCHER, "--fast")}


@pytest.mark.parametrize(
    ("table", "complaint"),
    [
        (_entry('"/opt/launch"'), "list of strings"),
        (_entry('["/opt/launch", 3]'), "list of strings"),
        (f'[projects."{NOTES}"]\n', "list of strings"),
        (_entry("[]"), "is empty"),
        (_entry('["/opt/launch", "a\\u0000b"]'), "NUL"),
        (_entry('["launch"]'), "absolute path"),
        (_entry('["~/projects/launch"]'), "absolute path"),
        (_entry('["/opt/a=b/launch"]'), "'='"),
        (_entry('["/opt/launch"]') + "shell = true\n", "unknown key 'shell'"),
        (f'[projects]\n"{NOTES}" = "x"\n', "is not a table"),
        (_entry('["/opt/launch"]', "notes"), "not a project identifier"),
        (_entry('["/opt/launch"]', "main~../x"), "not a project name"),
        (_entry('["/opt/launch"]', "gone~notes"), "names root 'gone'"),
    ],
)
def test_an_unusable_entry_refuses_and_names_itself(
    root: Path, table: str, complaint: str
) -> None:
    with pytest.raises(ConfigError, match=complaint) as refused:
        _config(root, table)
    header = next(line for line in table.splitlines() if line.startswith("["))
    assert "projects" in str(refused.value)
    if header != "[projects]":
        assert header in str(refused.value)


def test_projects_that_is_not_a_table_is_refused(root: Path) -> None:
    with pytest.raises(ConfigError, match="`projects` must be a table"):
        _config(root, 'projects = "x"\n')


def _problems(config: Config) -> list[str]:
    present = {"tmux": "/usr/bin/tmux", "claude": "/usr/bin/claude"}
    return preflight(config, which=lambda c: present.get(c) or shutil.which(c)).problems


def test_a_launcher_that_is_there_and_a_listed_project_pass(root: Path) -> None:
    assert _problems(_config(root, _entry(f'["{_launcher(root)}"]'))) == []


def test_a_launcher_that_cannot_be_run_is_a_problem(root: Path) -> None:
    plain = _launcher(root)
    plain.chmod(0o644)
    for path in (plain, root / "absent", root / "notes"):
        (problem,) = _problems(_config(root, _entry(f'["{path}"]')))
        assert f'[projects."{NOTES}"]' in problem and "not an executable file" in problem


@pytest.mark.parametrize("project", ["main~absent", "main~beta"])
def test_an_entry_for_a_project_that_is_not_listed_is_a_problem(
    root: Path, project: str
) -> None:
    """`beta` is a second name for `notes`, which the listing drops: the row
    is `notes`, it would start with the DEFAULT argv, and nothing would say
    that the entry was never used."""
    (root / "beta").symlink_to(root / "notes")
    (problem,) = _problems(_config(root, _entry(f'["{_launcher(root)}"]', project)))
    assert f'[projects."{project}"]' in problem


def test_a_root_that_cannot_be_listed_is_a_problem_and_not_a_traceback(root: Path) -> None:
    config = _config(root, _entry(f'["{sys.executable}"]'))
    root.rename(root.parent / "gone")  # the unmounted drive, for any user
    problems = _problems(config)
    assert any(f'[projects."{NOTES}"]' in p for p in problems)


def test_a_bad_entry_exits_2(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = root / "config.toml"
    path.write_text(f'{_entry("[]")}\n[[roots]]\nlabel = "main"\npath = "{root}"\n')
    path.chmod(0o644)
    assert main(["--config", str(path)]) == 2
    assert f'[projects."{NOTES}"]' in capsys.readouterr().err


def test_the_startup_block_names_the_launcher_and_not_its_arguments(root: Path) -> None:
    config = _config(root, _entry(f'["{sys.executable}", "EXAMPLE"]'))
    lines = startup_block(config, preflight(config, which=lambda c: f"/usr/bin/{c}"), "info")
    (line,) = (x for x in lines if NOTES in x)
    assert sys.executable in line
    assert "EXAMPLE" not in "\n".join(lines)


# -- no request reaches the command ----------------------------------------


@pytest.mark.integration
async def test_no_request_sets_or_shows_the_command(root: Path) -> None:
    engine, tmux = _engine(
        root, running_after(NOTES), command=(LAUNCHER, "EXAMPLE"), argv_of=lambda pid: LAUNCHED
    )
    app = create_app(engine=engine, config=engine.config, bus=EventBus())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        refused = await client.patch(
            "/api/config",
            json={"projects": {NOTES: {"command": ["/bin/evil"]}}},
            headers=HEADERS,
        )
        assert refused.status_code == 400
        assert refused.json()["code"] == "not_editable"
        shown = await client.get("/api/config", headers=HEADERS)
        assert "EXAMPLE" not in shown.text
        started = await client.post(
            f"/api/sessions/{NOTES}", json={"command": ["/bin/evil"]}, headers=HEADERS
        )
        assert started.status_code == 201
        assert "EXAMPLE" not in started.text
    assert [argv for _, _, argv in tmux.started] == [[LAUNCHER, "EXAMPLE"]]


def test_the_command_belongs_to_one_root(tmp_path: Path) -> None:
    """The same folder name under another root is another project."""
    roots = []
    for label in ("main", "side"):
        (tmp_path / label / "notes").mkdir(parents=True)
        roots.append(Root(label, tmp_path / label))
    config = Config(roots=tuple(roots), project_commands={NOTES: (LAUNCHER,)})
    tmux, clock = FakeTmux(), FakeClock()
    engine = Engine(
        config,
        tmux=tmux,
        procs_fn=running_after("side~notes"),
        meminfo_fn=lambda: "MemAvailable: 9000000 kB\n",
        clock=clock,
        sleep=clock.sleep,
    )
    engine.start("side~notes")
    assert [argv for _, _, argv in tmux.started] == [
        claude_ipc.launch_argv("claude", "side~notes")
    ]


@pytest.mark.parametrize("flag", ["x", "main"])
def test_roots_from_the_command_line_do_not_quietly_drop_an_entry(
    root: Path, tmp_path_factory: pytest.TempPathFactory, flag: str
) -> None:
    """`--root` replaces the file's roots, and an entry may then fit none.
    Refused still, since a dropped entry starts its project with the default
    argv, and the message has to name the flag that caused it."""
    path = root / "config.toml"
    path.write_text(_entry(f'["{_launcher(root)}"]'))
    path.chmod(0o644)
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    try:
        said = " ".join(
            _problems(
                build_config(
                    parse_args(["--config", str(path), "--root", f"{flag}={elsewhere}"])
                )
            )
        )
    except ConfigError as exc:
        said = str(exc)
    assert f'[projects."{NOTES}"]' in said and "--root" in said
