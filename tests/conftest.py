"""Fixtures shared by the whole suite.

Phase 4 adds the engine fakes here (FakeTmux, FakeClock, ScriptedProcs). For
now it holds the one guard that keeps the hermetic tier honest.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TypedDict

import pytest

from hitchrail import gateway, procs
from hitchrail.claude_ipc import launch_argv
from hitchrail.cli import JOURNAL_ENV
from hitchrail.config import TOKEN_ENV
from hitchrail.procs import ProcTable, parse_ps
from hitchrail.settings import CONFIG_HOME_ENV
from hitchrail.tmux import Panes, Tmux

# pytester is not a default plugin: `tests/test_plugin_route.py` needs it
# (#310 round 1 review) to run a "forgetful" test inside its OWN pytest
# invocation and check that invocation's outcome, which cannot be done from
# inside the same run without failing this suite on purpose.
pytest_plugins = ["pytester"]

# What the stubbed resolver answers with. `.invalid` is reserved by RFC 2606
# precisely so it can never resolve, and 203.0.113.0/24 is TEST-NET-3, so
# neither can be confused for a real machine if one leaks into an assertion.
STUB_HOSTNAME = "test-host.invalid"
STUB_ADDRESS = "203.0.113.7"


@pytest.fixture(autouse=True)
def no_real_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the hermetic tier hermetic, without asking every test to remember.

    `Config(host="0.0.0.0")` with no `resolver` falls through to the real
    `local_addresses()`, which runs `gethostname`, `getaddrinfo` and a UDP
    connect. Around twenty tests did exactly that, so the tier that
    `docs/tech-guidelines.md` section 7.4 calls hermetic was doing real DNS,
    and its answers changed with the machine it ran on.

    Stubbed here rather than by passing a resolver at every call site on
    purpose: a rule that every test has to remember is a rule that decays, and
    this one had already decayed by the time it was written down. A test that
    wants a specific answer still passes `resolver=` and overrides this.

    `tests/test_live_socket.py` is the documented exception to the hermetic
    rule and is marked `live`, so it is left alone.
    """
    if request.node.get_closest_marker("live"):
        return
    monkeypatch.setattr(
        "hitchrail.config.local_addresses", lambda: (STUB_HOSTNAME, STUB_ADDRESS)
    )


_real_gateway_mac = gateway.gateway_mac


def _no_gateway_read(*args: object, **kwargs: object) -> str:
    """The real reader only with tables a test handed in; bare, it refuses."""
    if args or kwargs:
        return _real_gateway_mac(*args, **kwargs)  # type: ignore[arg-type]
    raise AssertionError(
        "the real gateway reader was reached: pass gateway_mac= to gateway_verdict, "
        "or monkeypatch hitchrail.gateway.gateway_mac"
    )


def _no_nudge(ip: str) -> None:
    raise AssertionError(f"a test tried to put a datagram on the wire, to {ip}")


@pytest.fixture(autouse=True)
def no_real_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same rule for the network identity reader (#207, security audit).

    `gateway_verdict` with no seam reads this machine's `/proc/net/route` and
    `/proc/net/arp` and, when the gateway's entry is absent, sends a datagram
    to it. A test that reached it would pass or fail by the runner's network,
    which is the defect the first version of the exit 2 test had. Stubbed for
    every test; `tests/test_gateway.py` hands its own tables in.
    """
    monkeypatch.setattr("hitchrail.gateway.gateway_mac", _no_gateway_read)
    monkeypatch.setattr("hitchrail.gateway._nudge", _no_nudge)


# The real reader, kept for the tiers that run a real child and want the
# real answer about it: the browser harness and the live tmux tier.
REAL_CWD_OF = procs.cwd_of
REAL_ARGV_OF = procs.argv_of


# And the pidfd calls, for the same tiers, passed as `Engine(**REAL_PIDFD)`.
class PidfdCalls(TypedDict):
    open_pidfd: Callable[[int], int]
    send_signal: Callable[[int, int], None]
    close_pidfd: Callable[[int], None]


REAL_PIDFD: PidfdCalls = {
    "open_pidfd": procs.open_pidfd,
    "send_signal": procs.send_signal,
    "close_pidfd": procs.close_pidfd,
}


def _no_pidfd(*args: object) -> None:
    raise AssertionError(
        f"a real pidfd call was reached with {args}: pass open_pidfd=, send_signal= and "
        "close_pidfd= to Engine, or use FakePidfd"
    )


def _no_proc_cwd(pid: int) -> Path:
    raise AssertionError(
        f"the real /proc/{pid}/cwd reader was reached: pass cwd_of= to Engine, or use "
        "FakePidfd.cwd_of"
    )


class PluginUpdateGuard:
    """What `no_real_plugin_update` yields (#310).

    The refusal below runs on `PluginRuns`'s own daemon thread, not the
    test's: `_run`'s `except Exception` catches it and records an ordinary
    `internal_error`, so the AssertionError itself never reaches the test
    that forgot `plugin_operation=`. `fired` is how the fixture's own
    teardown notices anyway, on the test's thread, where a bare
    `pytest.fail` would land. `expect()` is the one escape hatch, for the
    single test that deliberately omits `plugin_operation=` to prove this
    guard exists.
    """

    def __init__(self) -> None:
        self.fired: list[AssertionError] = []
        self.expected = False

    def expect(self) -> None:
        self.expected = True

    def check(self) -> None:
        """Called at the fixture's own teardown, on the test's thread, which
        is what makes an unexpected firing loud (#310)."""
        if self.fired and not self.expected:
            raise AssertionError(
                "the real plugin update guard fired, but only failed the run's "
                "own daemon thread (#310): pass plugin_operation= to create_app, "
                "or call no_real_plugin_update.expect() if this test means to "
                "reach it"
            ) from self.fired[0]


@pytest.fixture(autouse=True)
def no_real_plugin_update(monkeypatch: pytest.MonkeyPatch) -> Iterator[PluginUpdateGuard]:
    """The same rule for the plugin update (#297), and a sharper one: every
    other seam here reads the machine, and this one CHANGES it. `create_app`
    with no `plugin_operation` builds the real operation, so any test that
    posts to `/api/plugins/update` with valid credentials would refresh the
    developer's marketplaces and update their plugins. Replaced where the
    server looks it up; `test_plugin_runs.py` tests the real builder directly.
    """
    guard = PluginUpdateGuard()

    def operation_for(_agent_binary: str, *, handle: object = None) -> Callable[..., object]:
        def refuse(_report: object) -> object:
            exc = AssertionError(
                "a test reached the REAL plugin update, which would update this "
                "machine's own plugins: pass `plugin_operation=` to `create_app`"
            )
            guard.fired.append(exc)
            raise exc

        return refuse

    monkeypatch.setattr("hitchrail.server.operation_for", operation_for)
    yield guard
    guard.check()


@pytest.fixture(autouse=True)
def no_real_proc_cwd(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same rule for the pid route's directory check (#264). An engine
    built with no `cwd_of` seam would read `/proc/<pid>/cwd` for a fake pid
    and answer by whatever this machine happens to be running there."""
    monkeypatch.setattr("hitchrail.procs.cwd_of", _no_proc_cwd)


def _no_proc_argv(pid: int) -> tuple[str, ...]:
    raise AssertionError(
        f"a test read the REAL command line of pid {pid}: pass `argv_of=` to `Engine`"
    )


@pytest.fixture(autouse=True)
def no_real_proc_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same rule for the command line of a project with its own start
    command (#530): a fake pid would be matched by whatever holds it here."""
    monkeypatch.setattr("hitchrail.procs.argv_of", _no_proc_argv)


@pytest.fixture(autouse=True)
def no_real_pidfd(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same rule for the calls that signal (#418). Since `end_anyway`
    kills through a handle, an engine built with no pidfd seam whose stop
    expired on a prompt would `pidfd_open` a fake pid on the machine running
    the suite and send whatever holds it a SIGHUP. A tier with a real child
    passes `**REAL_PIDFD`."""
    for name in ("open_pidfd", "send_signal", "close_pidfd"):
        monkeypatch.setattr(f"hitchrail.procs.{name}", _no_pidfd)


@pytest.fixture(autouse=True)
def no_real_cgroups(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same rule for the memory ceiling reader (#250).

    `Engine()` with no `ceiling_fn` binds `ram.memory_ceiling_mb`, which reads
    `/proc/<pid>/cgroup` and walks `/sys/fs/cgroup`. Twenty-odd engines in
    the hermetic tier are built that way, so every running-row test read the
    host's cgroup tree for a fake pid; the read failed on every machine so
    far, which is why nothing had differed yet, and a pid collision would
    change an answer. Stubbed for every test, the e2e harness included: it
    passes its own reader explicitly and is unaffected, and no tier has a
    reason to read the real tree, since every pid any tier uses is fake.

    `test_no_engine_built_with_defaults_reads_the_real_cgroup_tree` is the
    guard: an engine built with no seam reaches this stub and nothing else.
    """
    monkeypatch.setattr("hitchrail.ram.memory_ceiling_mb", _stub_ceiling)


def _stub_ceiling(pid: int, **kw: object) -> int | None:
    STUB_CEILING_CALLS.append(pid)
    return None


STUB_CEILING_CALLS: list[int] = []


#: Every variable `src/hitchrail/` reads from the environment. The autouse
#: fixture below removes all of them, and
#: `test_every_environment_variable_the_product_reads_is_scrubbed` fails if a
#: new read appears that is not named here.
#:
#: Naming the CONSTANTS rather than the strings, so a rename moves both ends at
#: once instead of leaving a scrub for a variable nothing reads any more.
AMBIENT_ENV = (JOURNAL_ENV, TOKEN_ENV, CONFIG_HOME_ENV)


@pytest.fixture(autouse=True)
def no_ambient_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite must not care whether the developer runs it under systemd, or
    runs Hitchrail at all.

    #110 made `banner()` degrade when `JOURNAL_STREAM` is set, which systemd
    puts in the environment of any service whose stdout it connected to the
    journal. That variable is inherited, so a shell started from a user unit
    has it, and three banner tests written years before #110 went red on a
    machine where nothing about them had changed.

    #203 is the same failure one variable over, and it is the one that showed
    what a partial scrub costs. `HITCHRAIL_TOKEN` is what an operator sets to
    keep a phone's saved link working across restarts, so it is exported on
    exactly the machines where this project is developed. Four `test_cli.py`
    tests asserting the generated-nothing default failed there and passed in
    CI, which is the wrong way round: the control was tested where nobody was
    looking and untested where the work happens.

    It did not fail the person who introduced it. It failed a first time
    contributor on PR #187, who met a red suite, could not tell whether it was
    their change, and deselected six tests to get a clean run.

    This is the same rule as `no_real_network` above and the same rule the
    tiers already follow: the fixtures describe an EMPTY machine, and a test
    that wants one of these set sets it itself.
    """
    for name in AMBIENT_ENV:
        monkeypatch.delenv(name, raising=False)


# #167. `cli.main` configures logging for the whole process, as it must,
# and a test calling it would otherwise leave that configuration behind:
# `hitchrail` no longer propagating, so every later `caplog` reads nothing,
# and a handler bound to a capture stream pytest has since closed. Put back
# exactly what each touched logger had.
_CONFIGURED_LOGGERS = ("", "hitchrail", "uvicorn", "uvicorn.error", "uvicorn.access")


@pytest.fixture(autouse=True)
def logging_is_restored() -> Iterator[None]:
    saved = []
    for name in _CONFIGURED_LOGGERS:
        log = logging.getLogger(name)
        saved.append((log, log.handlers[:], log.level, log.propagate, log.disabled))
    yield
    for log, handlers, level, propagate, disabled in saved:
        log.handlers[:] = handlers
        log.setLevel(level)
        log.propagate = propagate
        log.disabled = disabled


@pytest.fixture(autouse=True)
def no_real_config_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#154. `settings.default_config_path()` reads `XDG_CONFIG_HOME` and falls
    back to the home directory, so a test that builds a config without
    `--config` would read the developer's real `~/.config/hitchrail/` and its
    state file could hide a root from a test that never mentioned it. Every
    test gets an empty config directory of its own; one that wants a file
    writes it there or passes `--config`."""
    monkeypatch.setenv(CONFIG_HOME_ENV, str(tmp_path / "xdg"))


# -- Phase 4 fakes ---------------------------------------------------------
#
# Every external surface the engine touches, faked behind the seams the
# adapters were built with. `args` in a scripted process table is built by
# CALLING `claude_ipc.launch_argv`, never pasted, so a change to the argument
# ORDER breaks the tests instead of silently making `detached` undetectable.


class FakeTmux(Tmux):
    """A Tmux whose server is a dict.

    Keyed by PROJECT name rather than tmux session name, because every test
    reads better that way. The real sanitising and prefixing is exercised in
    `tests/test_tmux.py`; what this stands in for is the server.
    """

    def __init__(
        self,
        prefix: str = "hr-",
        sessions: dict[str, int] | None = None,
        foreign: dict[str, int] | None = None,
    ) -> None:
        super().__init__(prefix=prefix, run=self._never)
        self.sessions: dict[str, int] = dict(sessions or {})
        # #85. Sessions on the same server that are not ours, keyed by session
        # NAME here because a test reads better that way, and inverted to
        # pid -> name on the way out because that is the question derivation
        # asks. A real `list-panes -a` returns both halves in one call, so the
        # fake returns both from one method for the same reason.
        self.foreign: dict[str, int] = dict(foreign or {})
        self.pane_text: dict[str, str] = {}
        self.killed: list[str] = []
        self.started: list[tuple[str, str, list[str]]] = []
        self.pane_kept: list[tuple[str, bool]] = []
        self.capture_lines: list[int] = []
        self.capture_escapes: list[bool] = []
        self.dead_panes: set[str] = set()
        self.sent: list[tuple[str, tuple[str, ...]]] = []
        self.panes_calls = 0
        self.capture_calls = 0
        self.next_pid = 1000
        self.fail_panes = False
        # #102. A `new_session` that reports unavailable may have created the
        # session anyway: `subprocess`'s timeout kills the tmux CLIENT and
        # undoes nothing the server already did. `fail_new_session` models that
        # by raising AFTER recording the session, which is the only shape the
        # defect has. `fail_has_session` models tmux still being unreachable
        # when the cleanup asks.
        self.fail_new_session: Exception | None = None
        self.fail_has_session: Exception | None = None
        # Whether the server got far enough to create the session before the
        # client was killed. Both outcomes are real and they need different
        # handling, so the fake expresses both rather than one.
        self.new_session_creates = True
        # The pid of the server the fake stands for, or None (#189): a test
        # about an agent that outlived its pane under OUR server sets it to
        # the tmux row it put in the process table.
        self.server_pid: int | None = None

    @staticmethod
    def _never(argv: list[str]) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"FakeTmux must never shell out: {argv}")

    def panes(self) -> Panes:
        self.panes_calls += 1
        if self.fail_panes:
            # What a real one returns with no server running: legitimately
            # "no sessions", which is NOT the same as a failed ps.
            return Panes(ours={}, foreign={})
        return Panes(
            ours={self.session_name(project): pid for project, pid in self.sessions.items()},
            foreign={pid: name for name, pid in self.foreign.items()},
            server_pid=self.server_pid,
        )

    def has_session(self, project: str) -> bool:
        if self.fail_has_session is not None:
            raise self.fail_has_session
        return project in self.sessions

    def pane_pid(self, project: str) -> int | None:
        return self.sessions.get(project)

    def new_session(self, project: str, cwd: str, argv: list[str]) -> None:
        self.started.append((project, cwd, argv))
        if self.new_session_creates:
            self.next_pid += 1
            self.sessions[project] = self.next_pid
        # AFTER the session exists, deliberately. A fake that raised first
        # could not express #102 at all, and a test written against it would
        # prove the cleanup never runs.
        if self.fail_new_session is not None:
            raise self.fail_new_session

    def kill_session(self, project: str) -> None:
        self.killed.append(project)
        self.sessions.pop(project, None)
        # A killed session takes its pane text with it, the way a real one
        # does. Without this a test could capture output from a session that
        # no longer exists and never notice, which is exactly the mistake #66
        # is about.
        self.pane_text.pop(project, None)

    def pane_is_dead(self, project: str) -> bool:
        """Defaults to ALIVE, which is the safe answer: the caller kills on
        True, and a fake that guessed dead would let a test pass while the
        real code ended a healthy agent."""
        return project in self.dead_panes

    def keep_pane_on_exit(self, project: str, keep: bool) -> None:
        """#66's `remain-on-exit`, recorded rather than performed.

        Recorded as a LIST rather than a flag, because the property that
        matters is that it is cleared once per successful start: a fake that
        stored only the latest value cannot tell "set then cleared" from
        "never set".
        """
        self.pane_kept.append((project, keep))

    def capture_pane(self, project: str, lines: int = 40, escapes: bool = False) -> str:
        self.capture_calls += 1
        # Recorded, because #66 turns on WHICH read was asked for: a dead
        # start needs the whole scrollback and a log tail does not.
        self.capture_lines.append(lines)
        self.capture_escapes.append(escapes)
        if escapes and project not in self.pane_text:
            # The graceful stop verifies the input box before it types (#89),
            # and a fake with nothing to say would refuse every stop in the
            # suite. A test that cares what the box holds sets `pane_text`;
            # every other one is about the lifecycle around the stop rather
            # than about the box, and gets a clear one.
            #
            # ONLY where a session exists. A real `capture-pane` against a
            # project with no tmux session returns nothing, and handing back a
            # tidy empty box there made a detached agent look stoppable by
            # keystroke when it has no pane to type into at all.
            #
            # A session existing is still not the same as an AGENT being in it.
            # A `stale` pane holds a shell and draws no agent input box at all,
            # and this fake cannot tell the two apart because staleness is
            # derived from the process table, which it never sees. A test about
            # a pane that is not an agent has to say so through `pane_text`,
            # and `test_stopping_a_stale_session_is_refused_by_state_not_by_
            # screen` is what that looks like.
            return CLEAR_INPUT_BOX if project in self.sessions else ""
        return self.pane_text.get(project, "")

    def send_keys(self, project: str, *keys: str) -> None:
        self.sent.append((project, keys))

    def send_text(self, project: str, text: str) -> None:
        """#242's literal text, in the same list as the keys, because the
        property under test is the ORDER: clear, text, then `Enter`."""
        self.sent.append((project, (TYPED, text)))


# What `FakeTmux.sent` records ahead of literal text, so a typed prompt of
# `Enter` cannot read as the key.
TYPED = "<typed>"


class FakeClock:
    """A movable clock, plus the sleep that moves it.

    Passing `clock=c, sleep=c.sleep` is what lets a grace window be exercised
    in microseconds. A test that really sleeps is a test somebody deletes when
    the suite gets slow.
    """

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds

    # An unbounded wait is a real defect, and a test that HANGS on it is
    # nearly as bad as one that passes: CI stalls until a job timeout with no
    # useful output. This turns the hang into a failure with a message.
    max_sleeps = 1000

    def sleep(self, seconds: float) -> None:
        if len(self.slept) >= self.max_sleeps:
            raise AssertionError(
                f"slept {len(self.slept)} times without finishing: the wait "
                "under test is unbounded"
            )
        self.slept.append(seconds)
        self.advance(seconds)


class FakePidfd:
    """The pidfd seam's recorder (#107): one object behind all four callables,
    so a test that must prove the ORDER, handle before verification, can read
    one log.

    `fail_open` and `fail_send` are exceptions to raise at those points; `uid`
    is what `/proc/<pid>` reports as owner. `events` holds every call in
    order, and `ProcsWatch` beside it records the table reads, so "opened
    before the second look" is one list to assert on.
    """

    def __init__(
        self,
        *,
        fail_open: BaseException | None = None,
        fail_send: BaseException | None = None,
        uid: int | None = None,
        cwd: Path | None = None,
    ) -> None:
        self.events: list[tuple[str, object]] = []
        self.fail_open = fail_open
        self.fail_send = fail_send
        # Set by a test after construction: the close that fails (#426).
        self.fail_close: BaseException | None = None
        self.uid = uid if uid is not None else os.getuid()
        # Where the process runs, or None for "the folder the test's root
        # holds under the project's own name", set by the test through
        # `runs_in`. A test about another instance points it elsewhere.
        self.cwd = cwd
        self._next = 100

    def runs_in(self, path: Path) -> None:
        self.cwd = path

    def open(self, pid: int) -> int:
        self.events.append(("open", pid))
        if self.fail_open is not None:
            raise self.fail_open
        self._next += 1
        return self._next

    def send(self, pidfd: int, sig: int) -> None:
        self.events.append(("send", (pidfd, sig)))
        if self.fail_send is not None:
            raise self.fail_send

    def close(self, pidfd: int) -> None:
        self.events.append(("close", pidfd))
        if self.fail_close is not None:
            raise self.fail_close

    def owner(self, pid: int) -> int:
        self.events.append(("owner", pid))
        return self.uid

    def cwd_of(self, pid: int) -> Path:
        self.events.append(("cwd", pid))
        if self.cwd is None:
            raise AssertionError("the test did not say where the process runs: call runs_in()")
        return self.cwd

    @property
    def signals(self) -> list[int]:
        return [payload[1] for kind, payload in self.events if kind == "send"]  # type: ignore[index]

    @property
    def leaked(self) -> bool:
        """A handle opened and never closed, on any path."""
        opened = sum(1 for kind, _ in self.events if kind == "open" and self.fail_open is None)
        closed = sum(1 for kind, _ in self.events if kind == "close")
        return opened != closed


class ScriptedProcs:
    """A process table that CHANGES between reads, because the real one does.

    A start reads the table immediately after tmux returns and sees a session
    with no agent in it yet. A test handing the engine a table where the
    process already exists cannot see that.
    """

    def __init__(self, *stages: str) -> None:
        self.stages = list(stages)
        self.reads = 0

    def __call__(self) -> ProcTable:
        text = self.stages[min(self.reads, len(self.stages) - 1)]
        self.reads += 1
        return ProcTable(parse_ps(text))


# A real Claude Code input box with nothing typed in it, captured on
# 2026-09-02. The prompt is U+276F plus U+00A0. `tests/
# test_claude_ipc.py` holds the other two states and the argument for them.
CLEAR_INPUT_BOX = "\x1b[39m\u276f\xa0                     \n"

# The same row with something a person typed in it. Bright, which is the only
# thing that distinguishes it from the agent's own dim suggestion.
DIRTY_INPUT_BOX = "\x1b[39m\u276f\xa0half a sentence\n"

# #88's trust modal, the state #204 exists to answer. The ornament is the same
# U+276F, and what follows it is a colour reset and an ORDINARY space where the
# input box has U+00A0. That one character is the whole distinction, which is
# why this is a captured row rather than a description of one.
# A STALE pane, on a developer's machine. The agent is gone and a shell has the
# terminal, and that shell's prompt is U+276F because Starship, Pure and
# Powerlevel10k all use it by default.
#
# **Byte for byte the modal shape**: the ornament followed by an ordinary space.
# So `claude_ipc.awaits_answer` returns True about a SHELL, correctly by its own
# definition, and the refusal for this case has to live in the engine where the
# state is known. A fixture using `user@host:/tmp$ ` cannot show that, which is
# why the older stale test passed against code that would type here.
SHELL_PROMPT_STALE = "\x1b[39m\u276f\x1b[39m \n"

TRUST_MODAL = (
    "\x1b[39m \x1b[38;5;153m\u276f\x1b[39m \x1b[38;5;153mNo,\x1b[39m \x1b[38;5;153mexit\n"
)


def ps_row(
    pid: int,
    ppid: int,
    project: str | None = None,
    rss_kb: int = 1024,
    etime_s: int = 60,
    args: str | None = None,
) -> str:
    """One `ps` row.

    When `project` is given the command line is built by CALLING
    `launch_argv`, never pasted. `_find_detached` matches on the project name
    being the LAST element, so reordering that argv must break these tests
    rather than silently making every detached agent invisible.
    """
    if args is None:
        args = " ".join(launch_argv("claude", project)) if project else "sleep 60"
    return f"{pid} {ppid} {rss_kb} {etime_s} {args}\n"


def procs_from(text: str) -> Callable[[], ProcTable]:
    def _fn() -> ProcTable:
        return ProcTable(parse_ps(text))

    return _fn


def failing_procs() -> ProcTable:
    """What `snapshot` returns when `ps` itself failed: empty AND not ok."""
    return ProcTable([], ok=False)


# -- #214: the tiers that must never run unasked ------------------------------

# **`addopts` is not a guard, and criterion 4 of Phase 10 is that it stops
# pretending to be one.** `-m "not screenshots and not device"` lives in
# `addopts`, and pytest REPLACES the whole `-m` when a run supplies its own. So
# `uv run pytest -m e2e`, which `.claude/CLAUDE.md` documents as the command for the
# browser tier, collects the seven screenshot captures too, and an ordinary
# developer running the browser tier rewrites the published images.
#
# That is how run identity reached `docs/screenshots/` in a1c0acb: not by
# anybody running the capture tier, but by running the tier next to it.
#
# The `device` tier is the same hole with a worse floor. It drives a real
# Android phone over wireless adb, and #104's argument is that it is never
# silently skipped BECAUSE it is never silently selected. `-m e2e` selected it
# by accident just as readily.
#
# So the rule moves out of configuration a flag can drop and into collection:
# these markers run when a run ASKS for them by name, and not otherwise.
_NEVER_UNASKED = ("screenshots", "device")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Deselect the ask-for-me-by-name tiers unless the run named them.

    **Deselected rather than skipped**, deliberately: a skip is a green line
    saying a test did not run, and `.claude/CLAUDE.md` is explicit that a tier which
    skips everywhere looks like coverage while proving less than none. A
    deselection is counted and silent, which is what these are.

    **The `-m` expression is trusted when it MENTIONS the marker**, in either
    direction. `-m screenshots` selects them; `-m "not screenshots"` excludes
    them; both are a run that has thought about it, and neither needs this. Only
    an expression that never names the marker gets the rule applied, which is
    the accident this exists for.
    """
    # **Identifiers, not a substring (round 1 review).** `marker not in named`
    # over the raw expression means `-m "not devices"`, one plural typo, stands
    # the hook down for `device` and collects the real-Android tier. Measured
    # before the fix: 3 device tests collected. `--strict-markers` does not
    # catch it, because it validates marks on ITEMS, not the names inside a
    # `-m` expression, so an unregistered `devices` evaluates false and
    # `not devices` is true for everything.
    #
    # The same trap fires for any future marker holding one of these as a
    # substring: `-m device_farm` would have selected the phone tier.
    named = set(re.findall(r"[A-Za-z_]\w*", config.option.markexpr or ""))
    dropped = [
        item
        for item in items
        if any(
            item.get_closest_marker(marker) and marker not in named for marker in _NEVER_UNASKED
        )
    ]
    if not dropped:
        return
    config.hook.pytest_deselected(items=dropped)
    items[:] = [item for item in items if item not in dropped]
