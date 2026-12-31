"""Session naming and target addressing: the four tmux footguns.

Every behaviour asserted here was verified against a real tmux 3.4 on a private
socket before the code was written, because the whole module rests on target
specs not meaning what they look like. #27 pins those premises with a live
tmux; this tier pins that the adapter builds what it believes it builds.
"""

from __future__ import annotations

import re
import signal
import subprocess
from pathlib import Path

import pytest

from hitchrail.procs import _default_runner as procs_runner
from hitchrail.tmux import (
    PANE_FORMAT,
    RECORD_END,
    NotOurSession,
    Panes,
    Tmux,
    TmuxUnavailable,
    _scrub_flags,
)
from hitchrail.tmux import _default_runner as tmux_runner
from hitchrail.tmuxnames import UNNAMED_SESSION, sanitize

# -- sanitize --------------------------------------------------------------


# -- target addressing -----------------------------------------------------


def test_the_session_name_carries_the_prefix() -> None:
    assert Tmux(prefix="hr-").session_name("vessel") == "hr-vessel"


def test_the_session_target_is_anchored() -> None:
    """Named regression, footgun 2.

    Verified on tmux 3.4: `has-session -t hr-vessel` SUCCEEDS against a session
    called `hr-vessel-social`, because the target prefix matches. The `=`
    forces an exact match. Remove it and a stopped project reports a sibling as
    running.
    """
    assert Tmux(prefix="hr-").session_target("vessel") == "=hr-vessel"


def test_the_pane_target_is_anchored_and_colon_terminated() -> None:
    """Named regression, footgun 3, and the colon is the load bearing half.

    Verified on tmux 3.4: `list-panes -t "=hr-vessel"` ignores the anchor and
    prefix matches, returning a NONEXISTENT session's sibling's pane pid. The
    trailing ':' qualifies the string as a session target, after which the
    anchor is honoured. Both characters are required and neither is decoration.
    """
    assert Tmux(prefix="hr-").pane_target("vessel") == "=hr-vessel:"


def test_targets_are_built_from_the_sanitized_name() -> None:
    """Or the adapter addresses a name tmux never stored."""
    tmux = Tmux(prefix="hr-")
    assert tmux.session_target("dotted.site") == f"=hr-{sanitize('dotted.site')}"
    assert "." not in tmux.session_target("dotted.site")


def test_a_custom_prefix_is_honoured() -> None:
    assert Tmux(prefix="test-").session_target("x") == "=test-x"


# -- the operations (#23) --------------------------------------------------


class FakeRunner:
    """Records argv and returns scripted output, so no tmux is executed."""

    def __init__(
        self,
        stdout: dict[str, str] | None = None,
        rc: dict[str, int] | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self._stdout = stdout or {}
        self._rc = rc or {}

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        verb = next((a for a in argv if a in _VERBS), "")
        return subprocess.CompletedProcess(
            argv, self._rc.get(verb, 0), self._stdout.get(verb, ""), ""
        )


_VERBS = {
    "has-session",
    "list-panes",
    "new-session",
    "kill-session",
    "capture-pane",
    "send-keys",
    "display-message",
}


def drive_every_method(tmux: Tmux) -> None:
    """Exercise the whole public surface, for the sweeps below."""
    tmux.has_session("p")
    tmux.panes()
    tmux.pane_pid("p")
    tmux.capture_pane("p")
    tmux.new_session("p", "/srv/p", ["claude"])
    tmux.send_keys("p", "C-c")
    tmux.send_text("p", "-x")
    tmux.keep_pane_on_exit("p", True)
    tmux.pane_is_dead("p")
    tmux.kill_session("p")


def test_has_session_uses_the_anchored_target() -> None:
    runner = FakeRunner()
    assert Tmux(prefix="hr-", run=runner).has_session("vessel") is True
    assert runner.calls[-1] == ["tmux", "has-session", "-t", "=hr-vessel"]


def test_the_pane_map_is_one_call_whatever_the_session_count() -> None:
    """The performance contract, asserted rather than hoped for.

    The engine calls this once per list, not once per project. A call per
    project is a subprocess spawn per row.
    """
    runner = FakeRunner(
        stdout={"list-panes": "9 hr-main~a 1:\n9 hr-main~b 2:\n9 hr-main~c 3:\n"}
    )
    tmux = Tmux(prefix="hr-", run=runner)
    assert tmux.panes().ours == {"hr-main~a": 1, "hr-main~b": 2, "hr-main~c": 3}
    assert len(runner.calls) == 1
    assert "-a" in runner.calls[0]


def test_both_halves_of_the_pane_map_come_from_the_same_call() -> None:
    """#85. Reading who else is on the server must not cost a second call.

    The whole reason foreign panes are affordable is that `list-panes -a`
    already returned them and this adapter threw them away. A version that
    asked twice would be the per row spawn the budget forbids, arrived at from
    a different direction.
    """
    runner = FakeRunner(stdout={"list-panes": "9 cc-vessel 111:\n9 hr-main~vessel 4242:\n"})
    panes = Tmux(prefix="hr-", run=runner).panes()
    assert panes.ours == {"hr-main~vessel": 4242}
    assert panes.foreign == {111: "cc-vessel"}
    assert len(runner.calls) == 1


def test_a_foreign_session_is_named_but_never_ours() -> None:
    """#85 changed this test's meaning, deliberately, and it is kept for that.

    It asserted that sessions we did not create are invisible in BOTH
    directions, which is what made an agent inside one of them read as an
    orphan. Foreign sessions are now visible to the READ path and still absent
    from `ours`, which is what every write path builds its target from.
    """
    runner = FakeRunner(stdout={"list-panes": "9 work 111:\n9 hr-main~vessel 4242:\n"})
    panes = Tmux(prefix="hr-", run=runner).panes()
    assert panes.ours == {"hr-main~vessel": 4242}
    assert "work" not in panes.ours
    assert panes.foreign == {111: "work"}


def test_a_prefixed_name_we_could_not_have_created_is_not_ours() -> None:
    """Found in review of #85, and it is the parser making things worse.

    `rpartition` fixed a foreign name with a space being DROPPED. For one
    input it made the outcome worse instead: `hr-my project` classified as
    ours, its pane pid landed in `owned`, the agent underneath was hidden,
    and the row derived `stopped`. `stopped` offers Start, and Start on a
    folder that already has an agent is the second agent in one folder the
    whole derivation exists to prevent.

    The test used to be "has a space". #173 admitted a space into a folder
    name, so it is now "could `session_name` have produced this": `hr-my
    project` holds no `~` and cannot be `<label>~<folder>`, `hr-my lab~x`
    has a space in the label, and `hr-main~a.b` holds a separator that
    `sanitize` would have encoded. None is ours.
    """
    lines = [
        "hr-my project 5000",
        "hr-my lab~x 5001",
        "hr-main~a.b 5002",
        "hr-main~vessel 4242",
    ]
    runner = FakeRunner(stdout={"list-panes": "".join(f"9 {line}:\n" for line in lines)})
    panes = Tmux(prefix="hr-", run=runner).panes()
    assert panes.ours == {"hr-main~vessel": 4242}
    assert panes.foreign == {5000: "hr-my project", 5001: "hr-my lab~x", 5002: "hr-main~a.b"}


def test_our_own_session_for_a_folder_with_a_space_is_ours() -> None:
    """#173's pane map half: `hr-main~my app` is exactly what `session_name`
    makes of the project `main~my app`, and it must land in `ours` with the
    right pid, or a running agent derives as detached and the row offers
    the wrong action. `rpartition` reads the pid from the end, so the space
    inside the name never reaches `int()`."""
    tmux = Tmux(
        prefix="hr-",
        run=FakeRunner(
            stdout={"list-panes": "9 hr-main~my app 4242:\n9 hr-main~vessel 4243:\n"}
        ),
    )
    assert tmux.session_name("main~my app") == "hr-main~my app"
    panes = tmux.panes()
    assert panes.ours == {"hr-main~my app": 4242, "hr-main~vessel": 4243}
    assert panes.foreign == {}


def test_a_foreign_session_name_with_a_space_survives_the_parse() -> None:
    """#85, and the reason the split is `rpartition`.

    A foreign name is chosen by whoever made that session. Splitting on the
    FIRST space read the pid as `work 111`, dropped the line, and left the
    agent inside that session looking unowned: the defect this ticket removes,
    reintroduced by the parser.
    """
    runner = FakeRunner(stdout={"list-panes": "9 my work 111:\n9 hr-main~vessel 4242:\n"})
    panes = Tmux(prefix="hr-", run=runner).panes()
    assert panes.foreign == {111: "my work"}
    assert panes.ours == {"hr-main~vessel": 4242}


def test_a_foreign_session_name_is_escaped_on_the_way_in() -> None:
    """It reaches a screen, and nothing downstream would know to escape it.

    A session name is chosen by whoever created it, so it can carry the control
    sequences `display_name` exists to defuse. Escaped here, at the boundary
    where untrusted output enters, rather than at each of the places that
    render it.
    """
    runner = FakeRunner(stdout={"list-panes": "9 ev\x1b[2Jil 111:\n"})
    # The ESC is escaped and the rest is left alone, which is exactly enough:
    # `[2J` without an ESC in front of it is four printable characters.
    assert Tmux(prefix="hr-", run=runner).panes().foreign == {111: "ev\\u001b[2Jil"}


def test_a_failed_list_panes_is_an_empty_map_not_an_exception() -> None:
    """No tmux server running is the normal state, not an error."""
    runner = FakeRunner(rc={"list-panes": 1, "display-message": 1})
    panes = Tmux(prefix="hr-", run=runner).panes()
    assert panes.ours == {}
    assert panes.foreign == {}
    assert panes.server_pid is None


def test_a_server_with_no_session_still_names_its_pid() -> None:
    """`exit-empty off` keeps a server alive with no session, `list-panes -a`
    fails on it, and an agent that ignored the hangup when its pane died is
    still that server's child (round 1 review of #189). The pid comes from
    `display-message -p`, one more call in this state only, so `derive` can
    tell our own server from another one and keep End on the row."""
    runner = FakeRunner(rc={"list-panes": 1}, stdout={"display-message": "4321\n"})
    panes = Tmux(prefix="hr-", run=runner).panes()
    assert panes == Panes(ours={}, foreign={}, server_pid=4321)
    assert runner.calls[-1] == ["tmux", "display-message", "-p", "#{pid}"]
    assert (
        Tmux(
            prefix="hr-", run=FakeRunner(rc={"list-panes": 1}, stdout={"display-message": "x"})
        )
        .panes()
        .server_pid
        is None
    )


def test_a_malformed_pane_line_is_skipped_and_the_rest_survive() -> None:
    runner = FakeRunner(stdout={"list-panes": "9 hr-main~a notapid:\n9 hr-main~b 7:\n:\n"})
    assert Tmux(prefix="hr-", run=runner).panes().ours == {"hr-main~b": 7}


def test_the_first_pane_wins_for_a_multi_pane_session() -> None:
    runner = FakeRunner(stdout={"list-panes": "9 hr-main~a 10:\n9 hr-main~a 11:\n"})
    assert Tmux(prefix="hr-", run=runner).panes().ours == {"hr-main~a": 10}


def test_both_panes_of_one_foreign_session_survive_because_the_map_is_pid_keyed() -> None:
    """What this actually pins, renamed at #176.

    It used to be called "the first pane wins", which is the rule for `ours` and
    cannot apply here. `ours` is keyed by session NAME, so a second pane in one
    session would overwrite the first and change which pid a project reports;
    `setdefault` there is real. `foreign` is keyed by pane PID, and two panes
    cannot share one, so no collision rule is reachable and `setdefault` and
    plain assignment were indistinguishable through the public method. The test
    certified a hazard that was not there.

    The property that IS worth pinning is the keying itself. Both panes of one
    foreign session appear, because the question asked of this half is "who owns
    this process". A later change to name keying would silently lose one of two
    panes and answer that question wrongly for the survivor.
    """
    runner = FakeRunner(stdout={"list-panes": "9 cc-a 10:\n9 cc-a 11:\n"})
    foreign = Tmux(prefix="hr-", run=runner).panes().foreign
    # The length FIRST and with the message, because that is the assertion whose
    # failure explains itself: under name keying one pane is lost and the reader
    # needs to be told which property broke. A dict equality above it would fail
    # first and print two dicts.
    assert len(foreign) == 2, f"a name keyed map keeps one of these, got {foreign}"
    assert foreign == {10: "cc-a", 11: "cc-a"}


def test_pane_pid_uses_the_colon_terminated_target() -> None:
    """Named regression, footgun 3, at the call site rather than the builder."""
    runner = FakeRunner(stdout={"list-panes": "4242\n"})
    assert Tmux(prefix="hr-", run=runner).pane_pid("vessel") == 4242
    assert "=hr-vessel:" in runner.calls[-1]


@pytest.mark.parametrize(
    ("stdout", "rc"), [("", 1), ("", 0), ("notapid\n", 0)], ids=["failed", "empty", "junk"]
)
def test_pane_pid_is_none_when_it_cannot_be_read(stdout: str, rc: int) -> None:
    runner = FakeRunner(stdout={"list-panes": stdout}, rc={"list-panes": rc})
    assert Tmux(prefix="hr-", run=runner).pane_pid("vessel") is None


def test_an_empty_prefix_is_refused_at_construction() -> None:
    """The scoping guard, and it lives HERE rather than in `kill_session`.

    An empty prefix is the case that matters: every session name then starts
    with it, so every session on the server looks like ours. `Config` refuses
    one for exactly this reason, and this module refuses it too rather than
    trusting its caller came through Config.

    There was a second test named for `kill_session` refusing an unprefixed
    name. It constructed `Tmux(prefix="")` inside `pytest.raises`, so the
    refusal came from here anyway and its `runner.calls == []` was trivially
    true because no object was ever built. It duplicated this one under a name
    asserting a defence that does not exist, which is the exact failure
    `kill_session`'s docstring cites as the reason its tautological guard was
    removed.
    """
    with pytest.raises(NotOurSession, match="prefix is required"):
        Tmux(prefix="")


def test_kill_session_targets_only_the_anchored_name() -> None:
    runner = FakeRunner()
    Tmux(prefix="hr-", run=runner).kill_session("vessel")
    assert runner.calls[-1] == ["tmux", "kill-session", "-t", "=hr-vessel"]


def test_no_method_can_reach_kill_server() -> None:
    """The rule that protects the developer's own tmux server.

    A bare `tmux` honours $TMUX over $TMUX_TMPDIR, so from inside a session
    `kill-server` destroys the real one and every window in it.
    """
    runner = FakeRunner()
    drive_every_method(Tmux(prefix="hr-", run=runner))
    assert runner.calls, "the sweep drove nothing, so it proves nothing"
    assert not any("kill-server" in argv for argv in runner.calls)


def test_every_target_this_adapter_names_carries_our_prefix() -> None:
    """#85's second Done when, pinned where it can actually fail (#176).

    The test this replaces lived in `test_engine.py` and asserted that a
    detached row left `killed`, `started` and `sent` empty. Every one of those
    assertions passed against the code as it was BEFORE #85, because `stop` and
    `kill` refuse on `DETACHED` before touching tmux at all. It measured the
    refusal, not the scoping, and its last assertion could not fail under any
    implementation.

    **Every target, not a list of write verbs.** The first version of this test
    checked an allowlist of `new-session`, `kill-session` and `send-keys`, and
    review found the hole immediately: `set-option` is a write, `new_session`
    chains one, and `keep_pane_on_exit` is a whole public method the sweep never
    drove. An allowlist has to be kept in sync with the adapter by hand, and the
    thing it is guarding against is precisely somebody adding a call.

    Asserting on the SHAPE instead needs no list: whatever verb it belongs to,
    a `-t` or `-s` argument names a session, and every one of them must carry
    the prefix. Reads pick it up as a bonus, which is right: a read on somebody
    else's session is a smaller fault than a write, and still not ours to make.

    Lowercase `-t` and `-s` only. Capital `-S` is two different flags in tmux,
    the socket path before the verb and the history start in
    `capture-pane -S -40`, and neither names a session.

    **Stripping `=` and `:` is not laundering invariant 3.** Both decorations
    are load bearing and have their own named regression tests,
    `test_has_session_uses_the_anchored_target` and
    `test_pane_pid_uses_the_colon_terminated_target`. What this asserts is the
    part underneath them, and that pointer is here so nobody "simplifies" the
    anchoring on the strength of seeing it discarded.
    """
    runner = FakeRunner()
    drive_every_method(Tmux(prefix="hr-", run=runner))
    assert runner.calls, "the sweep drove nothing, so it proves nothing"

    targets: list[tuple[str, str]] = []
    for argv in runner.calls:
        verb = next((a for a in argv if a in _VERBS or a == "set-option"), "?")
        for i, arg in enumerate(argv[:-1]):
            if arg in {"-t", "-s"}:
                targets.append((verb, argv[i + 1]))

    # Coverage is asserted STRUCTURALLY, next door in
    # `test_the_sweep_drives_every_public_method`, not by a number here. A
    # threshold was tried and was two below the real count, so deleting the two
    # calls this test was written to add left it green: the count had exactly
    # enough slack to hide the defect it was fixing.
    assert targets, "the sweep produced no targets at all, so it proves nothing"
    for verb, target in targets:
        assert target.lstrip("=").rstrip(":").startswith("hr-"), (
            f"`{verb}` named `{target}`, which is outside the configured prefix, "
            f"so this adapter can reach a session that is not ours"
        )


def test_the_sweep_drives_every_public_method() -> None:
    """The sweeps above are only as good as what `drive_every_method` calls.

    Two sweeps in this file assert properties of `runner.calls`, and both are
    silently narrowed by a method the driver forgets. That already happened:
    `keep_pane_on_exit` and `pane_is_dead` were absent, so a `keep_pane_on_exit`
    that dropped the prefix passed every hermetic test in the project.

    Asserted by introspection rather than by a count or a list, because the
    failure mode is a method being ADDED to the adapter, and a hand maintained
    list is exactly what does not notice that.
    """
    import inspect

    # The methods that ISSUE A CALL, not every public one. `session_name`,
    # `session_target` and `pane_target` are pure builders: they return a string
    # and touch no runner, so driving them adds nothing to a sweep over
    # `runner.calls`, and their shapes have named tests of their own.
    #
    # Derived from the source rather than listed, for the same reason the sweep
    # itself stopped using an allowlist: a list is what fails to notice an
    # addition, which is the whole failure mode here.
    spawns = {
        name
        for name, value in vars(Tmux).items()
        if not name.startswith("_") and callable(value) and "_argv(" in inspect.getsource(value)
    }
    driven = set(re.findall(r"tmux\.(\w+)\(", inspect.getsource(drive_every_method)))
    missing = spawns - driven
    assert not missing, (
        f"`drive_every_method` never calls {sorted(missing)}, and each of those "
        f"builds an argv, so every sweep in this file is blind to what they send. "
        f"Add them to the driver."
    )


def test_the_socket_is_carried_on_every_call() -> None:
    """A method that builds argv by hand and forgets -S talks to another server."""
    runner = FakeRunner()
    drive_every_method(Tmux(prefix="hr-", socket="/run/hr/hr.sock", run=runner))
    for argv in runner.calls:
        assert argv[:3] == ["tmux", "-S", "/run/hr/hr.sock"], argv


def test_the_server_pid_call_carries_the_socket() -> None:
    """#278. The sweep above drives `panes()` with a `list-panes` that
    succeeds, so `_server_pid`'s `display-message` never runs in it. That is
    the one call whose socket matters most: answered by a different server,
    its pid would make an agent under OUR server look held by another, and
    End would be offered on it. Driven here with `list-panes` failing, the
    no-session state that makes the adapter ask."""
    runner = FakeRunner(rc={"list-panes": 1})
    Tmux(prefix="hr-", socket="/run/hr/hr.sock", run=runner).panes()
    asked = [argv for argv in runner.calls if "display-message" in argv]
    assert asked, "the no-session state never asked the server for its pid"
    for argv in asked:
        assert argv[:3] == ["tmux", "-S", "/run/hr/hr.sock"], argv


def test_no_socket_means_no_socket_flag() -> None:
    """`-S` is two different flags in tmux, told apart only by position.

    Before the verb it is the socket path; after it, `capture-pane -S -40` is
    where the history starts. So this asserts the SLOT, not the absence of the
    string: a blanket "-S not in argv" fails on a correct capture-pane call,
    which is how this test was wrong the first time.
    """
    runner = FakeRunner()
    drive_every_method(Tmux(prefix="hr-", run=runner))
    assert runner.calls
    for argv in runner.calls:
        assert argv[1] != "-S", argv


def test_new_session_is_detached_and_carries_the_working_directory() -> None:
    runner = FakeRunner()
    Tmux(prefix="hr-", run=runner).new_session("vessel", "/srv/vessel", ["claude", "--x"])
    argv = runner.calls[-1]
    assert argv[:4] == ["tmux", "new-session", "-d", "-s"]
    assert "-c" in argv and "/srv/vessel" in argv

    # The agent argv is no longer last: #66 chains a `set-option` after it.
    # Asserted as a contiguous run rather than by position, so the test says
    # "these arguments arrive together and in this order" and stays true
    # whatever is appended next.
    split = argv.index(";")
    assert argv[split - 2 : split] == ["claude", "--x"]

    # Created with the plain name. Only TARGETS carry the anchor, and the
    # chained option is a target, so both spellings appear and each is in the
    # right place.
    assert argv[argv.index("-s") + 1] == "hr-vessel"
    assert argv[split + 1 :] == [
        "set-option",
        "-t",
        "=hr-vessel:",
        "remain-on-exit",
        "on",
    ]


def test_send_keys_passes_each_key_as_its_own_argument() -> None:
    """tmux tells `C-c` the key from `C-c` the text by argument position.

    Joining them into one string sends the literal characters instead.
    """
    runner = FakeRunner()
    Tmux(prefix="hr-", run=runner).send_keys("vessel", "/exit", "Enter")
    assert runner.calls[-1][-2:] == ["/exit", "Enter"]


def test_capture_pane_joins_wrapped_lines_and_bounds_the_history() -> None:
    runner = FakeRunner(stdout={"capture-pane": "output\n"})
    tmux = Tmux(prefix="hr-", run=runner)
    assert tmux.capture_pane("vessel", lines=10) == "output\n"
    argv = runner.calls[-1]
    assert "-p" in argv and "-J" in argv
    assert "-10" in argv


def test_capture_pane_is_empty_rather_than_raising_when_the_session_is_gone() -> None:
    runner = FakeRunner(rc={"capture-pane": 1})
    assert Tmux(prefix="hr-", run=runner).capture_pane("vessel") == ""


def test_no_claude_literal_leaks_into_this_module() -> None:
    """The quarantine is a usage rule, and `lint-imports` cannot see a string."""
    source = (Path(__file__).parent.parent / "src" / "hitchrail" / "tmux.py").read_text()
    assert "/exit" not in source
    assert "--remote-control" not in source


# -- tmux that cannot be run at all ----------------------------------------


def missing_tmux(argv: list[str]) -> subprocess.CompletedProcess[str]:
    raise FileNotFoundError(2, "No such file or directory", "tmux")


@pytest.mark.parametrize(
    "call",
    [
        lambda t: t.panes(),
        lambda t: t.has_session("p"),
        lambda t: t.pane_pid("p"),
        lambda t: t.capture_pane("p"),
        lambda t: t.new_session("p", "/srv/p", ["claude"]),
        lambda t: t.kill_session("p"),
        lambda t: t.send_keys("p", "C-c"),
    ],
    ids=["panes", "has_session", "pane_pid", "capture", "new", "kill", "keys"],
)
def test_a_tmux_that_cannot_be_run_raises_rather_than_lying(call: object) -> None:
    """ "Could not look" must not collapse into "nothing is there".

    An earlier version returned a synthetic non zero code, on the reasoning
    that every caller treats non zero as "no". That was wrong twice: the write
    methods discard the return entirely, so a failed start read as a successful
    one; and for the reads it made a LIVE agent derive as `detached`, which
    refuses to start and whose kill has no session to kill. The project became
    unstartable, which is the same outcome `_find_detached` was fixed for.
    """
    tmux = Tmux(prefix="hr-", run=missing_tmux)
    with pytest.raises(TmuxUnavailable):
        call(tmux)  # type: ignore[operator]


def test_a_tmux_that_runs_and_says_no_is_still_just_no() -> None:
    """The other half. A non zero return is an ANSWER, not a failure, and must
    keep meaning what it meant: no server running is the ordinary state of a
    machine with nothing started."""
    runner = FakeRunner(rc=dict.fromkeys(_VERBS, 1))
    tmux = Tmux(prefix="hr-", run=runner)
    assert tmux.panes().ours == {}
    assert tmux.has_session("p") is False
    assert tmux.pane_pid("p") is None
    assert tmux.capture_pane("p") == ""


# -- #67: an unbounded subprocess call in a request path is a hang ---------


def test_the_process_table_runner_passes_a_bound_to_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#67's third candidate, and a defect whatever CI is doing.

    This runs inside an HTTP handler. `subprocess.run` with no timeout waits
    forever, so a `ps` that blocks, on a loaded machine, an NFS home, a server
    part way through a restart, does not make the listing slow: it makes the
    request never answer and the browser wait with it.

    Asserted on the CALL rather than by spawning something slow. This tier is
    hermetic with every external surface faked, per `.claude/CLAUDE.md`, and a
    real `sleep 30` in it is exactly the kind of thing that tier exists not to
    have. That the bound then WORKS is `subprocess`'s business and is checked
    where a real process is already allowed, in `test_live_tmux.py`.
    """
    seen: dict[str, object] = {}

    def fake_run(argv: list[str], **kw: object) -> object:
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    procs_runner(["ps"])
    bound = seen.get("timeout")
    assert isinstance(bound, float), "no bound reached subprocess.run"
    assert 0 < bound <= 30, "the bound is not a bound"


def test_the_tmux_runner_passes_a_bound_to_communicate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tmux sibling of the test above.

    #299 moved this runner off `subprocess.run` onto its own `Popen`, so the
    group started for a timed out call can be killed by `os.killpg` rather
    than leaving a grandchild behind (`subprocess.run` never hands back the
    `Popen` a caller would need for that). The bound now reaches
    `Popen.communicate`, not `subprocess.run`, and this is the test that would
    have caught the runner losing it in that move.

    Also asserts `start_new_session=True` reached `Popen` (#299 round 1
    review, M3): the fake Popen used to ignore every constructor keyword, so
    this and the test below stayed green with that argument deleted
    entirely, which would make `os.killpg`'s target on a real timeout this
    process's OWN group rather than the child's.
    """
    seen: dict[str, object] = {}

    class FakeProcess:
        pid = 4242
        returncode = 0

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            seen["timeout"] = timeout
            return "", ""

    def fake_popen(*args: object, **kw: object) -> FakeProcess:
        seen["start_new_session"] = kw.get("start_new_session")
        return FakeProcess()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    tmux_runner(["tmux", "list-panes"])
    bound = seen.get("timeout")
    assert isinstance(bound, float), "no bound reached Popen.communicate"
    assert 0 < bound <= 30, "the bound is not a bound"
    assert seen["start_new_session"] is True, (
        "the child must be its own process group leader, or a timeout's "
        "os.killpg(proc.pid, ...) targets this process's own group instead (M3)"
    )


class _FakeStream:
    """What `proc.stdout`/`proc.stderr` need to be for the reap after a kill
    (#299 round 1 review, H1/M1): something `close()`able, so the runner can
    stop waiting on a pipe a grandchild outside the group might still hold."""

    def __init__(self, name: str, closed: list[str]) -> None:
        self._name = name
        self._closed = closed

    def close(self) -> None:
        self._closed.append(self._name)


def test_the_tmux_runner_kills_the_group_and_reraises_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#299 and its round 1 review (M2, M3). `subprocess.run`'s own timeout
    handling kills only the pid it started; a tmux invocation that shells out
    further would leave that behind. `os.killpg` is given `proc.pid` directly
    rather than `os.getpgid(proc.pid)` (M3): `start_new_session=True` below
    makes the child its own group leader, so its pid already IS the group id,
    and asking the OS for "this pid's group" would, the day `start_new_session`
    is ever dropped, answer with THIS TEST's own group instead of raising. The
    fake `Popen` asserts that argument is still passed, since the previous
    version of this test ignored every constructor keyword and would have
    stayed green either way.

    The reap after the kill is now a bounded `wait()` on closed pipes, not a
    second `communicate()` with no timeout (H1/M1): asserted here too, since a
    grandchild that left the group and still held the pipes open would make an
    unbounded second `communicate()` wait on ITS exit rather than the runner's
    own bound.
    """
    killed: list[tuple[int, int]] = []
    waited: list[float | None] = []
    closed: list[str] = []
    seen: dict[str, object] = {}

    class FakeProcess:
        pid = 4242
        returncode = -9
        calls = 0
        stdout = _FakeStream("stdout", closed)
        stderr = _FakeStream("stderr", closed)

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            self.calls += 1
            raise subprocess.TimeoutExpired(cmd=["tmux"], timeout=timeout or 0.0)

        def wait(self, timeout: float | None = None) -> int:
            waited.append(timeout)
            return self.returncode

    def fake_popen(*args: object, **kw: object) -> FakeProcess:
        seen["start_new_session"] = kw.get("start_new_session")
        return FakeProcess()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr("os.killpg", lambda pgid, sig: killed.append((pgid, sig)))

    with pytest.raises(subprocess.TimeoutExpired):
        tmux_runner(["tmux", "list-panes"])

    assert killed == [(4242, signal.SIGKILL)], "the whole group was not killed on timeout"
    assert seen["start_new_session"] is True, (
        "without this, the killpg above would target this process's own group (M3)"
    )
    assert set(closed) == {"stdout", "stderr"}, "the pipes were not closed before the reap"
    assert waited and all(isinstance(w, float) and 0 < w <= 5 for w in waited), (
        "the reap after the kill must stay bounded"
    )


def test_the_tmux_runner_kills_the_group_on_any_exception_not_only_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#299 round 1 review (M2), the tmux sibling of
    `claude_ipc`'s `test_the_real_runner_kills_the_group_on_any_exception_not_only_a_timeout`.
    `subprocess.run`'s own timeout handling was `except: process.kill();
    raise`, catching every exception, so a `SIGINT` mid call was also a kill;
    narrowing that to `except subprocess.TimeoutExpired` when this runner
    moved onto its own `Popen` would leave a tmux invocation's child orphaned
    in its own session on Ctrl-C. The test above only ever raises
    `TimeoutExpired`, so it cannot tell `except subprocess.TimeoutExpired`
    apart from `except BaseException`; this one raises `KeyboardInterrupt`
    from the fake `communicate` to do that.
    """
    killed: list[tuple[int, int]] = []
    waited: list[float | None] = []

    class FakeProcess:
        pid = 4242
        returncode = -2
        stdout = _FakeStream("stdout", [])
        stderr = _FakeStream("stderr", [])

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            raise KeyboardInterrupt

        def wait(self, timeout: float | None = None) -> int:
            waited.append(timeout)
            return self.returncode

    def fake_popen(*args: object, **kw: object) -> FakeProcess:
        return FakeProcess()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr("os.killpg", lambda pgid, sig: killed.append((pgid, sig)))

    with pytest.raises(KeyboardInterrupt):
        tmux_runner(["tmux", "list-panes"])

    assert killed == [(4242, signal.SIGKILL)], (
        "an exception other than a timeout must still kill the group (M2)"
    )
    assert waited and all(isinstance(w, float) and 0 < w <= 5 for w in waited), (
        "the reap after the kill must stay bounded"
    )


def test_a_tmux_that_never_answers_becomes_an_honest_refusal() -> None:
    """#67. The bound is half of it; what happens when it fires is the rest.

    `TimeoutExpired` is a `SubprocessError` and not an `OSError`, so before
    this it left the adapter unhandled and reached the client as a 500 with a
    traceback. "We did not get an answer" is exactly what `TmuxUnavailable`
    exists to say, and the engine turns that into the honest 503 rather than
    into "nothing is running".
    """
    import subprocess

    def wedged(argv: list[str]) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, 10.0)

    with pytest.raises(TmuxUnavailable):
        Tmux(prefix="hr-", run=wedged).panes()


def test_the_spawn_does_not_hand_the_agent_the_api_token() -> None:
    """#113. An agent Hitchrail starts inherited `HITCHRAIL_TOKEN`.

    The agent runs as the same user with `--dangerously-skip-permissions`, so it
    could read the operator's `EnvironmentFile` anyway and the variable grants no
    capability it did not have. What it changes is how easy the token is to
    stumble INTO: "print your environment" is an ordinary thing to ask an agent,
    prompt injection from a repository it reads is an ordinary thing to worry
    about, the result lands in a pane, and the log drawer shows panes.

    Measured on tmux 3.4 rather than chosen from the manual, because the ticket
    warns each option "silently does nothing" in the wrong case:

    - a pane inherits the variable from the SERVER, which took it when the
      server started, so filtering one client invocation changes nothing;
    - `new-session -e HITCHRAIL_TOKEN=` works even on a pre existing server, and
      leaves the variable SET AND EMPTY rather than absent;
    - `env -u` in the argv we already control leaves it genuinely UNSET
      (`printenv` exits 1), works whatever the server's state, mutates nothing
      belonging to tmux or to anybody else's sessions, and does not survive into
      `ps`, so argv tail matching is untouched.
    """
    run = FakeRunner()
    tmux = Tmux(prefix="hr-", run=run, scrub_env=("HITCHRAIL_TOKEN",))
    tmux.new_session("vessel", "/srv/vessel", ["claude", "--remote-control", "vessel"])

    spawn = next(c for c in run.calls if "new-session" in c)
    assert "env" in spawn and "-u" in spawn and "HITCHRAIL_TOKEN" in spawn
    assert spawn.index("env") < spawn.index("claude"), "the scrub must come before the agent"


def test_the_scrub_does_not_disturb_the_argv_tail_detection_matches_on() -> None:
    """`env` execs the agent and is replaced by it, so the prefix never reaches
    `ps`, verified on a real machine. The tail is what `find_detached` matches,
    and it is unchanged.

    The tail is read up to the `;` rather than off the end of the list, because
    #66 chains `set-option ... remain-on-exit on` after the agent's argv: the
    command does not END with what the agent runs, and asserting on `[-3:]`
    tests the chaining instead. Reading to the separator is also what makes
    this a real guard: the scrub goes in FRONT, so any implementation that put
    it behind, or that split an argument, moves these three elements.
    """
    run = FakeRunner()
    tmux = Tmux(prefix="hr-", run=run, scrub_env=("HITCHRAIL_TOKEN",))
    tmux.new_session("vessel", "/srv/vessel", ["claude", "--remote-control", "vessel"])

    spawn = next(c for c in run.calls if "new-session" in c)
    chained = spawn.index(";")
    assert spawn[chained - 3 : chained] == ["claude", "--remote-control", "vessel"]


def test_nothing_is_scrubbed_when_nothing_is_named() -> None:
    """The default. A `Tmux` built without the list spawns exactly what it was
    given, so this cannot quietly change what an unrelated caller runs."""
    run = FakeRunner()
    tmux = Tmux(prefix="hr-", run=run)
    tmux.new_session("vessel", "/srv/vessel", ["claude", "--remote-control", "vessel"])

    spawn = next(c for c in run.calls if "new-session" in c)
    assert "env" not in spawn


def test_an_argument_ending_in_a_semicolon_is_not_a_command_separator() -> None:
    """#530. tmux reads a trailing `;` on ANY argument as the end of a command,
    so an operator's `a;` split their launcher's argv in two and the rest was
    run as a tmux command; as the last argument it silently lost the `;`. A
    `;` elsewhere is left alone, and so is our own separator after the argv."""
    run = FakeRunner()
    tmux = Tmux(prefix="hr-", run=run, scrub_env=("HITCHRAIL_TOKEN",))
    tmux.new_session("vessel", "/srv/vessel", ["/opt/launch", "a;", "b;c", "d\\;", ";"])

    spawn = next(c for c in run.calls if "new-session" in c)
    chained = spawn.index(";")
    assert spawn[spawn.index("/opt/launch") : chained] == [
        "/opt/launch",
        "a\\;",
        "b;c",
        "d\\\\;",
        "\\;",
    ]


def test_an_unnamed_session_is_foreign_under_a_placeholder() -> None:
    """#175, and the round 1 review of #189. `docs/api.md` promises a name
    or null, and `""` is neither: `app.js` reads it as falsy and says "no
    session Hitchrail can address".

    Some tmux versions refuse an empty session name, and this record was
    DROPPED as a guard against a format change. 3.7a admits the empty name
    (CHANGES "3.7 to 3.7a"), and a dropped record put the pane in neither
    map: the agent inside it derived as an orphan under our own server and
    was offered End. It is a session, so it is foreign, under a placeholder.
    """
    runner = FakeRunner(stdout={"list-panes": "9  1234:\n9 cc-real 5678:\n"})
    panes = Tmux(prefix="hr-", run=runner).panes()

    assert panes.foreign == {1234: UNNAMED_SESSION, 5678: "cc-real"}, (
        f"an unnamed session produced {panes.foreign}: a pane in neither map "
        f"leaves its agent looking like an orphan. See #175."
    )
    assert panes.ours == {}
    assert UNNAMED_SESSION


def test_a_foreign_name_holding_a_newline_cannot_hand_the_map_a_pid() -> None:
    """#175, the newline half, with the ticket's own input.

    tmux up to 3.1 stores `innocent\\nhr-main~vessel` verbatim and prints it
    over two lines; 3.2 and later escape the newline on the way in, which
    `tests/test_live_tmux.py` shows on a real server, so this tier is the
    one that can hand the parser the raw input. Split at newlines, the
    second line was `hr-main~vessel 7777`: a name `could_be_ours` accepts,
    followed by a FOREIGN pane's pid. That pid went into `ours`, hid the
    agent under it, and derived `stopped` for a folder that has an agent,
    which offers Start, the second agent in one folder. Records end at
    `:\\n` now, and `:` is the one character no tmux stores in a session
    name, so the whole name arrives in one record and `could_be_ours`
    refuses it. It stays foreign, keyed by ITS pid, with the newline escaped
    like any other control character.
    """
    poison = "9 innocent\nhr-main~vessel 7777:\n9 hr-main~vessel 4242:\n"
    panes = Tmux(prefix="hr-", run=FakeRunner(stdout={"list-panes": poison})).panes()

    assert panes.ours == {"hr-main~vessel": 4242}, (
        f"a foreign pid reached `ours` through a newline in a foreign name: {panes.ours}"
    )
    assert panes.foreign == {7777: "innocent\\u000ahr-main~vessel"}


def test_the_pane_map_carries_the_servers_pid_and_none_without_a_server() -> None:
    """#189. `#{pid}` is the server's, the same on every record, read from
    the first that parses; with no server (a non zero exit) or no pane the
    map has no server to name. A record whose first field is not a pid is
    dropped whole rather than read as a name."""
    stdout = "17 hr-main~vessel 4:\n17 cc-x 5:\n"
    assert (
        Tmux(prefix="hr-", run=FakeRunner(stdout={"list-panes": stdout})).panes().server_pid
        == 17
    )
    assert Tmux(prefix="hr-", run=FakeRunner(rc={"list-panes": 1})).panes().server_pid is None
    assert (
        Tmux(prefix="hr-", run=FakeRunner(stdout={"list-panes": ""})).panes().server_pid is None
    )
    malformed = Tmux(prefix="hr-", run=FakeRunner(stdout={"list-panes": "hr-main~vessel 4:\n"}))
    assert malformed.panes() == Panes(ours={}, foreign={}, server_pid=None)


def test_a_record_is_never_ended_by_a_newline_alone() -> None:
    """The mechanism behind the test above, pinned on its own: the parser
    splits on the terminator, and `splitlines()` would pass the poison."""
    assert RECORD_END == ":\n"
    assert PANE_FORMAT.endswith(":")
    # A name holding a newline is ONE record whatever follows the newline,
    # never two records of which the second is ours.
    panes = Tmux(
        prefix="hr-", run=FakeRunner(stdout={"list-panes": "9 a\nhr-main~x 1:\n"})
    ).panes()
    assert panes.ours == {}
    assert panes.foreign == {1: "a\\u000ahr-main~x"}


# -- #135: pane_is_dead, whose caller acts destructively on True --------------


def test_pane_is_dead_asks_tmux_exactly_this() -> None:
    """#135. Every one of this method's 21 mutants survived the sweep.

    It was driven by `drive_every_method` for the prefix sweep and nothing else,
    so the target was checked and the rest of the argv was not. Deleting the
    verb, the `-F`, or the format string left the whole suite green.

    **Each argument is load bearing.** `-F '#{pane_dead}'` is the only reason
    the answer is a flag rather than a pane listing, and `pane_target` carries
    the trailing `:` that makes `=` take effect, which has its own test.
    """
    runner = FakeRunner(stdout={"list-panes": "0\n"})
    Tmux(prefix="hr-", run=runner).pane_is_dead("vessel")

    assert runner.calls[-1] == [
        "tmux",
        "list-panes",
        "-t",
        "=hr-vessel:",
        "-F",
        "#{pane_dead}",
    ]


def test_an_undeterminable_pane_counts_as_alive_not_dead() -> None:
    """The safe direction, and the one mutation that inverts it survived.

    `Engine._dead_start_output` calls `kill_session` when this returns True. So
    False on a failed call is not tidiness, it is the difference between leaving
    a session alone and killing an agent that was starting perfectly well.

    Mutants that survived here: `if result.returncode != 0` to `== 0`, and the
    `return False` under it to `return True`. The second is the destructive one.
    """
    refused = FakeRunner(rc={"list-panes": 1}, stdout={"list-panes": "1\n"})

    assert Tmux(prefix="hr-", run=refused).pane_is_dead("vessel") is False, (
        "a pane whose state could not be read was reported DEAD, and the caller "
        "kills on that answer"
    )


def test_a_dead_pane_and_a_live_one_are_read_from_the_flag() -> None:
    """The two success paths, which `== ["1"]` to `!= ["1"]` inverted while
    every test stayed green.

    Hermetic on purpose. The live tier proves tmux really answers `1` for a
    dead pane; this proves the adapter reads that answer the right way round,
    and it is the half that runs in the mutation selection.
    """
    dead = FakeRunner(stdout={"list-panes": "1\n"})
    alive = FakeRunner(stdout={"list-panes": "0\n"})

    assert Tmux(prefix="hr-", run=dead).pane_is_dead("vessel") is True
    assert Tmux(prefix="hr-", run=alive).pane_is_dead("vessel") is False


# -- #135: the argv nothing pinned -------------------------------------------
#
# `has-session` and `kill-session` had their argv asserted and produced no
# survivors. Every other verb was driven only by the prefix sweep, which reads
# the TARGET and ignores the rest, so a dropped flag or a mangled format string
# left the suite green. These pin the whole call.


def test_the_pane_map_asks_for_every_pane_in_one_format() -> None:
    """`-a` is what makes this one call rather than one per session, which the
    performance contract above already asserts. The FORMAT is what makes the
    answer parseable, and nothing checked it: `#{session_name} #{pane_pid}` is
    two fields separated by one space, and the parser below splits on it.
    """
    runner = FakeRunner(stdout={"list-panes": "9 hr-main~vessel 4:\n"})
    Tmux(prefix="hr-", run=runner).panes()

    assert runner.calls[-1] == [
        "tmux",
        "list-panes",
        "-a",
        "-F",
        "#{pid} #{session_name} #{pane_pid}:",
    ]


def test_pane_pid_asks_for_the_pid_format_and_reads_the_first_field() -> None:
    """Two properties in one call because they are one claim: what is asked
    for, and how the answer is read.

    The refusal paths matter as much as the value. A pane that cannot be read
    gives `None`, not a guess, and both `returncode != 0` and the empty-fields
    branch had mutants that survived.
    """
    runner = FakeRunner(stdout={"list-panes": "4321\n"})
    tmux = Tmux(prefix="hr-", run=runner)

    assert tmux.pane_pid("vessel") == 4321
    assert runner.calls[-1] == [
        "tmux",
        "list-panes",
        "-t",
        "=hr-vessel:",
        "-F",
        "#{pane_pid}",
    ]

    assert Tmux(prefix="hr-", run=FakeRunner(rc={"list-panes": 1})).pane_pid("v") is None
    assert Tmux(prefix="hr-", run=FakeRunner(stdout={"list-panes": ""})).pane_pid("v") is None


def test_capture_pane_asks_for_the_whole_scrollback_or_a_bounded_tail() -> None:
    """`-p -J -S` are each load bearing and none was asserted.

    `-p` prints to stdout rather than to a buffer, `-J` joins wrapped lines so a
    long line reads as one, and `-S` sets the start line: `-` for the WHOLE
    scrollback, which is what a dead start needs because tmux writes its own
    "Pane is dead" line into the visible pane and the agent's output has
    scrolled above it.
    """
    runner = FakeRunner(stdout={"capture-pane": "out"})
    tmux = Tmux(prefix="hr-", run=runner)

    tmux.capture_pane("vessel", lines=40)
    assert runner.calls[-1] == [
        "tmux",
        "capture-pane",
        "-p",
        "-J",
        "-S",
        "-40",
        "-t",
        "=hr-vessel:",
    ]

    tmux.capture_pane("vessel", lines=0)
    assert runner.calls[-1][5] == "-", "lines=0 must ask for the WHOLE scrollback"

    tmux.capture_pane("vessel", lines=40, escapes=True)
    assert "-e" in runner.calls[-1], (
        "without -e the capture loses the colour that tells a suggestion from "
        "what a person typed"
    )
    assert Tmux(prefix="hr-", run=FakeRunner(rc={"capture-pane": 1})).capture_pane("v") == ""


def test_keep_pane_on_exit_sets_the_option_both_ways() -> None:
    """The `remain-on-exit` workaround, which is what makes a dead start's
    output readable at all. Every mutant on this line survived, including ones
    that inverted `on`/`off` and dropped the option name.
    """
    runner = FakeRunner()
    tmux = Tmux(prefix="hr-", run=runner)

    tmux.keep_pane_on_exit("vessel", True)
    assert runner.calls[-1] == [
        "tmux",
        "set-option",
        "-t",
        "=hr-vessel:",
        "remain-on-exit",
        "on",
    ]

    tmux.keep_pane_on_exit("vessel", False)
    assert runner.calls[-1][-1] == "off", (
        "the engine clears this after a start; on/off inverted"
    )


def test_send_keys_targets_the_pane_and_passes_the_keys_through() -> None:
    """`pane_target`, not `session_target`: the keys go to a pane, and the
    trailing colon is what makes the anchor take effect.
    """
    runner = FakeRunner()
    Tmux(prefix="hr-", run=runner).send_keys("vessel", "C-c", "Enter")

    assert runner.calls[-1] == ["tmux", "send-keys", "-t", "=hr-vessel:", "C-c", "Enter"]


# -- #233: the two survivors in tmux that are not message prose ---------------


def test_every_scrubbed_name_reaches_the_argv_not_only_the_last() -> None:
    """#233. `flags += ["-u", name]` mutated to `flags =` survived.

    **It is equivalent today and a token leak the day it is not.** `Engine`
    builds the adapter with `scrub_env=(TOKEN_ENV,)`, one name, and with one
    element `=` and `+=` produce the same list. Add a second thing worth
    scrubbing and the assignment silently keeps only the last, so the first is
    handed to the agent's environment.

    `_scrub_flags` is what keeps `HITCHRAIL_TOKEN` out of the child, so the
    failure mode is the token reaching a process the operator did not intend to
    give it. Asserted with two names, which is the case the production caller
    does not exercise yet.
    """
    assert _scrub_flags(("FIRST", "SECOND")) == ["-u", "FIRST", "-u", "SECOND"], (
        "only the last name was scrubbed, so anything before it stays in the "
        "child's environment"
    )
    assert _scrub_flags(()) == []
    assert _scrub_flags(("ONLY",)) == ["-u", "ONLY"]


def test_the_real_runner_captures_text_and_does_not_raise_on_a_refusal() -> None:
    """#233. Ten survivors lived in `_default_runner`'s keyword arguments and
    every one of them survived, because this tier injects a runner and never
    calls the real one.

    Each argument is load bearing and the docstring names one of them:

    - `stdout`/`stderr` piped, or one of them is `None` and every parser here
      reads an attribute that is not there
    - `text=True`, or it is `bytes` and every `.split()` and `in` test compares
      against the wrong type
    - never checked, and this is the one the docstring argues: **a non zero
      return is normal here.** `has-session` says no that way and `list-panes`
      fails when no server is running at all, so raising on either would turn
      an ordinary answer into an exception out of a method documented to
      answer False.

    #299 moved this runner from `subprocess.run(..., check=False)` to its own
    `Popen`, for the group kill a timeout needs; `check` has no `Popen`
    equivalent to drop or mutate, so the pair of `check=None` /
    argument-dropped survivors this test used to also cover
    (`test_the_remaining_runner_survivors_are_equivalent_to_the_default`,
    removed with that move) no longer has anything to survive against.

    **This spawns `echo` and `false`, never tmux.** The tier's hermetic property
    is that no test here starts a tmux server, and that still holds: these are
    two of the cheapest processes on the machine and neither leaves anything
    behind.
    """
    ran = tmux_runner(["echo", "hello"])

    assert ran.stdout == "hello\n", (
        "output was not captured as text, so every parser in this module reads "
        f"the wrong type or nothing at all: {ran.stdout!r}"
    )
    assert isinstance(ran.stdout, str), "bytes, not str: `text=True` was dropped"
    assert ran.returncode == 0

    # The refusal path, which is the ordinary answer rather than an error.
    refused = tmux_runner(["false"])

    assert refused.returncode != 0, "a failing command reported success"
    assert refused.stdout == "", "a failing command still captures its (empty) output"


def test_capture_panes_default_depth_is_a_tuning_number_not_a_boundary() -> None:
    """#233. `lines: int = 40` mutated to `41` survives, and is left alive.

    Three callers rely on the default: `claude_ipc` twice and `engine` once,
    all reading a pane to judge whether an agent is waiting for a person. One
    more line of scrollback does not change that judgment, and there is no
    boundary at 40: it is a depth chosen to be enough, not a limit that
    something breaks either side of.

    Pinning it would assert a NUMBER rather than a property, and the next person
    who tunes it would get a red test for a change that is theirs to make. What
    is worth asserting is that the default reaches the argv at all, and that
    `lines=0` still means the whole scrollback, which
    `test_capture_pane_asks_for_the_whole_scrollback_or_a_bounded_tail` does.
    """
    runner = FakeRunner(stdout={"capture-pane": "out"})
    Tmux(prefix="hr-", run=runner).capture_pane("vessel")

    assert runner.calls[-1][4] == "-S", "the depth flag moved, so the default reaches nothing"
    assert runner.calls[-1][5].startswith("-"), "the default depth is not a negative line count"


def test_send_text_is_literal_and_ends_the_options_before_the_text() -> None:
    """#242. `-l` so a key name arrives as characters, and `--` so a text
    beginning with `-` is not parsed as a flag: without it tmux 3.4 reads
    `-X` as its own option and types nothing.
    """
    runner = FakeRunner()
    Tmux(prefix="hr-", run=runner).send_text("vessel", "-X Enter")

    assert runner.calls[-1] == [
        "tmux",
        "send-keys",
        "-l",
        "-t",
        "=hr-vessel:",
        "--",
        "-X Enter",
    ]
