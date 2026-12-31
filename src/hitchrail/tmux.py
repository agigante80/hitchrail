"""A thin tmux adapter, carrying the target addressing footguns.

**The adapter only.** What a valid tmux name IS, and what a tmux invocation
looks like, moved to `tmuxnames.py` at #93: pure functions over strings do not
belong in the module that spawns processes as the user. `lint-imports` asserts
the direction, so the vocabulary cannot grow a subprocess later.

Everything here exists because a tmux target spec does not mean what it looks
like. Each behaviour below was verified against a real tmux 3.4 on a private
socket rather than recalled, and #27 keeps that honest with a live tier: the
tests in this layer prove the adapter builds the target it believes in, which
is a different and weaker claim than the target doing what we believe.

This module is in the engine layer and imports nothing from the web layer;
`lint-imports` enforces it.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from hitchrail.tmuxnames import BINARY, could_be_ours, foreign_name, sanitize

# What a subprocess call looks like from here. Injected so the whole engine can
# be tested without a machine, which is the single seam the architecture rests
# on. `procs` consumes this alias too.
Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


class NotOurSession(ValueError):
    """Refusing to touch a session that does not carry the configured prefix."""


class TmuxUnavailable(OSError):
    """tmux could not be EXECUTED, so nothing about sessions can be known.

    Distinct from tmux running and reporting nothing, which is the ordinary
    state of a machine with nothing started. `procs.ProcTable.ok` draws the
    same line for the process table, and for the same reason: collapsing the
    two makes a live agent read as `detached`, which refuses to start and whose
    kill has no session to kill, so the project becomes unstartable.

    #28's preflight refuses to start at all when tmux is missing. This is what
    happens if it disappears while running.
    """


# The one format the pane map reads, and what ends each of its records: the
# format's `:` plus the newline tmux prints after every pane. `panes` explains
# why it is not a newline alone (#175). `#{pid}` is the SERVER's pid, the same
# on every record, and it rides here so that `derive` can tell our own server
# from another one in the process tree without a second call (#189).
PANE_FORMAT = "#{pid} #{session_name} #{pane_pid}:"
RECORD_END = ":\n"


@dataclass(frozen=True)
class Panes:
    """One `list-panes -a`, split by whether the session carries our prefix.

    Two shapes rather than one, because the two halves answer different
    questions. `ours` is keyed by SESSION NAME, since the caller has a project
    and wants its pane. `foreign` is keyed by PANE PID, since the caller has a
    process and wants to know whether anything owns it.

    `foreign` names are already escaped through `display_name`: they come from
    whoever created that session and end up on a screen.
    """

    ours: dict[str, int]
    foreign: dict[int, str]
    # The pid of the server that answered, or None when none is running
    # (#189). What `derive` compares an agent's tmux ancestor against: our
    # own server above an agent no pane of ours owns is an agent that
    # outlived its pane, which is the detached case, not another tool's.
    server_pid: int | None = None


# How long any single tmux call may take before it is abandoned (#67).
#
# **Bounded because these run inside an HTTP handler.** `subprocess.run` with no
# timeout waits forever, so a tmux that blocks, on a loaded machine, an NFS
# home, a server part way through a restart, does not make the listing slow: it
# makes the request never answer and the browser wait with it. A hang is a
# different failure from a slow answer and needs a different guard.
#
# Ten seconds is far beyond anything tmux does when it is working, which is
# milliseconds, so this can only fire on the case it is for.
_CALL_TIMEOUT_S = 10.0

# The last resort bound on the wait AFTER a kill (#299 round 1 review): the
# child received SIGKILL, which it cannot catch or delay, so this is not
# expected to fire. It exists so `_default_runner` returns close to `timeout`
# under every caller rather than blocking on however long reaping an already
# dead process happens to take.
_REAP_TIMEOUT_S = 2.0


def _scrub_flags(names: tuple[str, ...]) -> list[str]:
    """`-u NAME` for each, as separate argv elements. No shell, ever."""
    flags: list[str] = []
    for name in names:
        flags += ["-u", name]
    return flags


def _default_runner(
    argv: list[str], timeout: float = _CALL_TIMEOUT_S
) -> subprocess.CompletedProcess[str]:
    """The real one. An argument list, never a shell, and never checked.

    Never checked because a non zero return is normal here: `has-session` says
    no that way, and `list-panes` fails when no server is running at all. The
    callers below decide what each failure means. `Popen` has no `check`
    argument to set: it never raises on a return code, which is the same
    behaviour `subprocess.run`'s `check=False` gave.

    **The child is its own process group leader** (#299), the same fix as
    `claude_ipc.plugin_runner` and for the same reason: `subprocess.run`'s
    timeout handling kills only the pid it started, so a tmux invocation that
    shells out further, or a wedged one, could leave something behind that
    the bound was meant to end. `subprocess.run` never hands back the `Popen`
    a caller would need for `os.killpg`, so the wait and the kill are done
    here instead of through `run(timeout=)`.

    **The kill covers more than a timeout, and the reap after it is bounded**
    (#299 round 1 review), for the identical reason `claude_ipc.plugin_runner`
    has it: `subprocess.run` used to kill on `except: process.kill(); raise`
    too, so a `SIGINT` mid call was also a kill, and losing that when
    `run(timeout=)` was dropped left an orphaned child in its own session,
    unreachable by the terminal's own signal. And a plain second
    `communicate()` after the kill assumed EOF as soon as the group died,
    which is false whenever something left the group before dying and still
    holds the inherited pipe open; that read then waits for THAT process, not
    this call's own bound. Closing this process's ends of the pipes and
    waiting only for the child actually killed avoids depending on who else
    still holds them; the bounded `wait` below is the last resort if even
    that child is somehow slow to die after `SIGKILL`.
    """
    # S603 is ignored for this module in pyproject.toml, not inline: every
    # call here is an argument list built by `_argv`, and there is no shell.
    proc = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except BaseException:
        # `proc.pid`, not `os.getpgid(proc.pid)`: `start_new_session` above
        # makes this child its own group leader, so its pid IS the group id.
        # Asking the OS for "this pid's group" instead would, the day
        # `start_new_session` is ever dropped, answer with OUR OWN group and
        # turn this into hitchrail killing itself. Addressing `proc.pid`
        # directly means that mistake raises ProcessLookupError here instead,
        # which this suppresses the same way as an already exited child:
        # either way there is nothing left here to kill. Killed even when the
        # child was already reaped, for the reason `claude_ipc.plugin_runner`
        # gives at its own kill (#363).
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        # SIGKILL was sent; if the reap still does not land inside the
        # bound, nothing more this function can do.
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=_REAP_TIMEOUT_S)
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


class Tmux:
    """One prefix, one optional socket, and every tmux call this project makes.

    The display name and the tmux name are deliberately different things. A
    caller passes the project name it got from `discovery`; everything sent to
    tmux goes through `sanitize` first, so nothing outside this class needs to
    know the two can differ.

    The runner is injected and defaults to the real one, which is the seam that
    lets the whole engine be tested without a machine.
    """

    def __init__(
        self,
        prefix: str,
        socket: str | None = None,
        run: Runner | None = None,
        scrub_env: tuple[str, ...] = (),
    ) -> None:
        if not prefix:
            # Refused here, not only in `Config`. Every guard in this class is
            # "does the name carry our prefix", and an empty prefix makes every
            # name on the server carry it, including the developer's own. The
            # module holding the dangerous operation enforces its own
            # precondition rather than trusting the caller came through Config.
            raise NotOurSession(
                "a tmux session prefix is required: without one, every session "
                "on the server looks like ours and the kill guard is vacuous"
            )
        self.prefix = prefix
        self.socket = socket
        # #113. Variable names the spawned agent must NOT inherit. Passed in
        # rather than named here: which variable holds the API token is
        # configuration vocabulary, and this module knows about tmux.
        self.scrub_env = scrub_env
        self._run: Runner = run or _default_runner

    def _argv(self, *args: str) -> list[str]:
        """Every call goes through here, which is what keeps the socket on.

        A method that assembles its own argv and forgets `-S` talks to a
        different server than the rest of the class, which presents as a
        session that exists and does not.
        """
        base = [BINARY]
        if self.socket:
            base += ["-S", self.socket]
        return [*base, *args]

    def session_name(self, project: str) -> str:
        """The name a session is CREATED with. Not a target: see below."""
        return f"{self.prefix}{sanitize(project)}"

    def session_target(self, project: str) -> str:
        """A session target, anchored.

        Without the '=', `has-session -t hr-vessel` prefix matches and resolves
        `hr-vessel-social`. Verified on tmux 3.4. A stopped project then reports
        a sibling's session as its own, which the interface renders as running.
        """
        return f"={self.session_name(project)}"

    def pane_target(self, project: str) -> str:
        """A pane target, anchored AND colon terminated. Both are required.

        `list-panes` takes a pane target, and on a bare `=hr-vessel` it ignores
        the anchor and falls back to prefix matching: verified on tmux 3.4, a
        session that does not exist returned its sibling's pane pid. The
        trailing ':' qualifies the string as a session target, after which the
        anchor is honoured and a missing session is correctly refused.

        The colon looks like a typo and is load bearing. There is a named
        regression test for it.
        """
        return f"={self.session_name(project)}:"

    # -- reading -------------------------------------------------------

    def _try(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        """Run, turning "could not be executed" into a distinct failure.

        The runner's `Popen` raises before there is a returncode when tmux
        is absent or not executable. An earlier version of this method turned that
        into a non zero return, on the reasoning that every caller already
        treats non zero as "no".

        **That reasoning was wrong twice.** `new_session`, `kill_session` and
        `send_keys` discard the return entirely, so they do not treat it as
        anything. And for the read methods it collapses "we could not look"
        into "nothing is there", which made a live agent derive as `detached`
        when tmux went missing. That is the guard failing open that control 7
        forbids, and it is the same unstartable outcome `_find_detached` was
        just fixed for.

        So it raises instead, and the engine turns it into an honest refusal.
        A tmux that RUNS and says no still returns non zero, unchanged: that is
        an answer, not a failure.

        **This closes only the "could not execute" half.** A tmux that ran and
        FAILED still returns non zero, and the three write methods still
        discard it: a duplicate session name, or a `-c` directory that does not
        exist, is silently nothing. That is pre existing and belongs to the
        ticket that owns start failures, because reporting it needs somewhere
        for the output to go.
        """
        try:
            return self._run(argv)
        except (OSError, subprocess.TimeoutExpired) as exc:
            # A timeout joins "could not be run" rather than becoming a 500.
            # Both mean we did not get an answer, and the honest report for
            # that is the same one: we cannot say what is running. A traceback
            # out of a request handler would say something much less useful.
            #
            # The REASON, never the exception's own text. `TimeoutExpired`
            # stringifies as the entire argv, and this message becomes the body
            # of a 503 that a client reads, so it would hand over the socket
            # path, the projects root and the agent binary's path to anyone who
            # could make tmux hang. The `OSError` arm did not have that problem
            # and quietly acquired it when the timeout was folded in. The
            # original is chained, so a log still has everything.
            raise TmuxUnavailable(
                f"tmux could not be run ({type(exc).__name__}), so no session "
                "state can be determined; this is not the same as no sessions "
                "existing"
            ) from exc

    def _server_pid(self) -> int | None:
        """The pid of the server on our socket, or None with none running.
        `display-message -p` answers without a client and without a session,
        which `list-panes -a` does not."""
        result = self._try(self._argv("display-message", "-p", "#{pid}"))
        if result.returncode != 0:
            return None
        try:
            return int(result.stdout)
        except ValueError:
            return None

    def has_session(self, project: str) -> bool:
        return (
            self._try(self._argv("has-session", "-t", self.session_target(project))).returncode
            == 0
        )

    def panes(self) -> Panes:
        """Every pane on the server, split into ours and everyone else's, in ONE call.

        The engine asks this once per list, not once per project. A call per
        project is a subprocess spawn per row, and at the row counts the design
        draws that is the difference between a page load and a stall. There is
        a test asserting the single call, because the cost of losing it is
        invisible until the folder is large.

        **This was `pane_pids`, returning only ours, and #85 is why it is not.**
        `list-panes -a` has always returned every pane on the server and this
        method threw the foreign ones away, so an agent alive inside another
        tool's session was owned by a pane we had seen and discarded, and
        derivation called it an orphan. Returning both is free: the foreign
        panes come from the same call, in the same output, and there is exactly
        one method rather than one that answers half the question and another
        that repeats the call to answer the rest.

        **What we learn about foreign sessions and what we do about them are
        different things.** Nothing here widens what can be created, signalled
        or killed: that is fixed by the empty prefix refusal in `__init__` and
        the fact that every write path builds its target from `session_name`.
        A test asserts it separately from anything that reads this.

        A non zero return means no session, which is the ordinary state of
        a machine with nothing started, not an error. Usually it also means
        no SERVER, and not always: with `exit-empty off` in the operator's
        tmux.conf the server outlives its last session, and an agent that
        ignored the hangup when its pane died is still that server's child.
        So the server's pid is asked for separately then, one more call in
        the no-session state only, or `derive` names our own server as one
        Hitchrail is not configured for and withholds End from exactly the
        process it was built for (round 1 review of #189).
        """
        result = self._try(self._argv("list-panes", "-a", "-F", PANE_FORMAT))
        if result.returncode != 0:
            return Panes(ours={}, foreign={}, server_pid=self._server_pid())
        ours: dict[str, int] = {}
        foreign: dict[int, str] = {}
        server_pid: int | None = None
        # Records end in `:` + the newline tmux prints after each one, and
        # NOT at every newline (#175). A session name can hold a newline on
        # tmux up to 3.1, which stores `innocent\nhr-main~vessel` verbatim
        # and prints it over two lines, so `splitlines()` handed the parser a
        # second line that was exactly a name `could_be_ours` accepts followed
        # by a FOREIGN pane's pid, which put that pid into `ours`, hid the
        # agent under it, and derived `stopped` for a folder that has an
        # agent. 3.2 escapes the newline to the two characters `\n` on the
        # way in (`session_check_name`, CHANGES "3.1c to 3.2"), so the live
        # tier cannot reach this and the unit tier carries the raw input.
        #
        # The invariant is NOT "a name cannot hold `:`", which the round 1
        # review found false: 3.7a admits `:`, `.` and the empty name
        # (CHANGES "3.7 to 3.7a", `clean_name` in `tmux.c`) where 3.2 to
        # 3.7 rewrote the two characters to `_` and up to 3.1 refused them.
        # The invariant is that no version stores BOTH a `:` and a raw
        # newline: `:` is refused exactly on the versions that store the
        # newline, and the newline is escaped on every version that stores
        # the `:`. So `:\n` cannot occur inside a name on any of them, a pid
        # cannot hold either character, and the terminator is unambiguous.
        for record in result.stdout.split(RECORD_END):
            if not record:
                # The empty string after the last terminator, or no output.
                continue
            # `rpartition`, not `partition`. The pid is the LAST field and
            # cannot contain a space; a session NAME can, and ours cannot only
            # because `NAME_PATTERN` refuses one (#173). Foreign names are not
            # ours to constrain, and splitting on the first space turned
            # `my work 4242` into the pid `work 4242`, dropped the line, and
            # left the agent inside that session looking unowned: the exact
            # defect #85 exists to remove, reached through the parser.
            # The server pid is the FIRST field and cannot contain a space;
            # the pane pid is the LAST and cannot either; the name is what is
            # left between them, spaces and all.
            raw_server, _, rest = record.partition(" ")
            name, _, raw_pid = rest.rpartition(" ")
            try:
                server = int(raw_server)
                pid = int(raw_pid)
            except ValueError:
                # One malformed line must not lose the well formed ones.
                continue
            if server_pid is None:
                server_pid = server
            # An EMPTY name is a session, not a malformed record. Some tmux
            # versions refuse one (which, #278 found once misstated), so this
            # branch dropped the record as a format guard; 3.7a admits the
            # empty name, and a dropped record put its pane in neither map,
            # so an agent inside it derived as an orphan under our own
            # server, said "no session Hitchrail can address" and was
            # offered End (round 1 review of #189). It cannot be ours, since
            # ours carry the prefix, so it falls through to the foreign
            # half, where `foreign_name` gives it a placeholder.
            # **A name we could not have created is not ours, and that is
            # not belt and braces.** `session_name` is `prefix +
            # sanitize(<root-label>~<folder>)`, and `could_be_ours` asks
            # exactly whether a name is of that shape. It used to be one
            # test, "has a space", because `NAME_PATTERN` refused one; #173
            # admitted a space into a folder name, so `hr-main~my app` is
            # now ours and `hr-my project` still is not, since it holds no
            # `~`.
            #
            # Without this, `rpartition` makes things WORSE than the parser it
            # replaced for one input: a foreign session called `hr-my project`
            # used to be dropped as malformed and now classifies as ours, which
            # puts a foreign pane pid into `owned`, hides the agent underneath
            # it, and derives `stopped`. `stopped` offers Start, and Start on a
            # folder that already has an agent is the second agent in one
            # folder this whole module's derivation exists to prevent. Found in
            # review, and it is the reverted narrow fix's outcome reached
            # through the parser.
            if not name.startswith(self.prefix) or not could_be_ours(name[len(self.prefix) :]):
                # Keyed by PID rather than by name, because the question asked
                # of this half is "who owns this process", never "where is
                # session X".
                #
                # Escaped and bounded by `foreign_name`, which is where the
                # reasons are. This is the only string the interface renders
                # that no allowlist of ours constrains.
                #
                # Assignment, not `setdefault` (#176): two panes cannot share a
                # pane pid, so it announced a collision rule that is the one
                # `ours` needs below and this map cannot reach.
                foreign[pid] = foreign_name(name)
                continue
            # A session already seen keeps its FIRST pane: a window split must
            # not change which pid a project reports.
            ours.setdefault(name, pid)
        return Panes(ours=ours, foreign=foreign, server_pid=server_pid)

    def pane_pid(self, project: str) -> int | None:
        """One session's pane pid. For detail paths; `pane_pids` for lists."""
        result = self._try(
            self._argv("list-panes", "-t", self.pane_target(project), "-F", "#{pane_pid}")
        )
        if result.returncode != 0:
            return None
        fields = result.stdout.split()
        if not fields:
            return None
        try:
            return int(fields[0])
        except ValueError:
            return None

    def capture_pane(self, project: str, lines: int = 40, escapes: bool = False) -> str:
        """The tail of a pane. Empty when it cannot be read, never an exception.

        `-J` joins wrapped lines, so a long line reads as one line rather than
        as the terminal's arbitrary column count. `-S -<lines>` bounds the
        history: without it this returns the whole scrollback.

        `lines=0` means the WHOLE scrollback, for the one caller that needs it:
        a start that died. tmux writes its own "Pane is dead (status N)" line
        into the visible pane, so a bounded read of a dead pane can return that
        and nothing else, while what the agent actually printed has scrolled
        above it.

        `escapes=True` adds `-e`, which keeps the colour sequences. OFF by
        default because every other caller shows this text to a person or puts
        it in an error, where the escapes are noise. The one caller that wants
        them needs to tell dim text from bright, which is the only difference
        between what a program suggested and what a person typed, and it is
        invisible without them.
        """
        result = self._try(
            self._argv(
                "capture-pane",
                "-p",
                "-J",
                *(("-e",) if escapes else ()),
                "-S",
                "-" if lines == 0 else f"-{lines}",
                "-t",
                self.pane_target(project),
            )
        )
        return result.stdout if result.returncode == 0 else ""

    # -- writing -------------------------------------------------------

    def new_session(self, project: str, cwd: str, argv: list[str]) -> None:
        """Detached, in the project's directory, running the given argv.

        **The child inherits our whole environment except what `scrub_env`
        names** (#109, closed by #113). The engine names the token variable
        there. The mechanism, and why the obvious `env=` on this call is not
        it, is in the comment on the first statement below.

        Created with the plain session NAME. Only targets carry the `=` anchor;
        passing an anchored string to `-s` would create a session whose name
        begins with an equals sign.

        **`remain-on-exit` is chained into the SAME invocation**, and all three
        parts of that sentence are load bearing (#66).

        Chained, because an agent that dies on a bad flag takes the pane, the
        window, the session and then the whole server with it in under fifty
        milliseconds. A second `tmux` call arrives to find nothing, and the
        engine's first poll is at 250ms. In one command list tmux executes both
        before it handles the child's exit: measured 6 of 6 against a process
        that exits immediately.

        Set on the SESSION, never with `-g`. `Config.tmux_socket` defaults to
        `None`, so this adapter drives the user's own default tmux server, and
        a global option there would stop panes closing for every session they
        own. That is a persistent change to something we do not own.

        Cleared again by `keep_pane_on_exit(project, False)` as soon as a start
        succeeds, because left on it changes the normal path too: a graceful
        exit would leave a dead pane, the session would linger, and the engine
        would derive `stale` where the truth is `stopped`.

        **A timeout here leaves a mess this method cannot clean** (#67, found in
        review). `subprocess` kills the tmux CLIENT it was waiting on, not the
        server, so the session may exist with `remain-on-exit` still on while
        the caller is told tmux was unavailable and never reaches the release.
        That session then reads `stale` for as long as it lives.
        Deliberately not handled here: guessing at whether a session was created
        means asking tmux again, which is the call that just failed, and the
        honest report is still that we do not know. The engine's dead start
        cleanup is the place that already reasons about a start that did not
        come up, and #102 carries it.
        """
        # #113. The agent must not inherit `HITCHRAIL_TOKEN`. It grants it
        # nothing: it runs as this user with permissions skipped and could read
        # the operator's `EnvironmentFile` anyway. What it changes is how easy
        # the token is to stumble INTO, because "print your environment" is an
        # ordinary request, the answer lands in a pane, and the log drawer
        # shows panes.
        #
        # **`env=` on this call is the obvious fix and it does nothing.** A new
        # pane gets the environment of the SERVER, taken when the server
        # started, so filtering a client invocation changes nothing once one is
        # running, which is the normal state of a developer's machine.
        #
        # Measured on tmux 3.4 against a pre existing server, because the
        # ticket's warning is that each candidate silently does nothing in the
        # wrong case:
        #
        #   inherited by default     printenv -> the real token
        #   new-session -e VAR=      printenv -> empty, rc 0. SET, not absent
        #   env -u VAR in the argv   printenv -> rc 1. Genuinely unset
        #
        # `env -u` also touches nothing belonging to tmux, which
        # `set-environment -g -u` could not say, and it EXECS the agent and is
        # replaced by it, so the prefix never reaches `ps`. That last part is
        # not cosmetic: `find_detached` matches on the argv tail.
        if self.scrub_env:
            argv = ["env", *_scrub_flags(self.scrub_env), *argv]
        # #530. tmux ends a command at a `;` closing ANY argument, so `a;` in
        # an operator's start command ran the rest as a tmux command, and lost
        # the `;` when last. `\;` is its escape, undone before the exec.
        argv = [f"{a[:-1]}\\;" if a.endswith(";") else a for a in argv]

        self._try(
            self._argv(
                "new-session",
                "-d",
                "-s",
                self.session_name(project),
                "-c",
                cwd,
                *argv,
                ";",
                "set-option",
                "-t",
                # `pane_target`, not `session_target`. `remain-on-exit` is a
                # WINDOW option, and `set-option -t =hr-vessel` is refused with
                # "no such window" while `=hr-vessel:` resolves. Same rule as
                # `list-panes`, verified the same way: the trailing colon
                # qualifies the string as a session, after which tmux finds its
                # window. Third command in this module with that requirement.
                self.pane_target(project),
                "remain-on-exit",
                "on",
            )
        )

    def pane_is_dead(self, project: str) -> bool:
        """Whether the pane is being kept alive past a process that exited.

        Only meaningful while `remain-on-exit` is on, which is exactly the
        window a start is in. It is what tells a session whose agent DIED from
        one whose agent is merely slow to appear, and those need opposite
        answers: the first should be cleaned up, the second must be left
        alone because the agent is fine.

        False when it cannot be determined, because the caller acts
        destructively on True and a guess is not a reason to kill something.
        """
        result = self._try(
            self._argv("list-panes", "-t", self.pane_target(project), "-F", "#{pane_dead}")
        )
        if result.returncode != 0:
            return False
        return result.stdout.split() == ["1"]

    def keep_pane_on_exit(self, project: str, keep: bool) -> None:
        """Turn `remain-on-exit` on or off for one session.

        Only ever called with `False`, by the engine, once a start has been
        confirmed. It exists as a method rather than as an inline argv so the
        session target goes through `session_target`, which is what stops
        `hr-vessel` addressing `hr-vessel-social`.
        """
        self._try(
            self._argv(
                "set-option",
                "-t",
                # `pane_target` for the same reason as `new_session`: this is a
                # window option and the bare anchor is refused.
                self.pane_target(project),
                "remain-on-exit",
                "on" if keep else "off",
            )
        )

    def kill_session(self, project: str) -> None:
        """Scoped, always. No code path here reaches `kill-server`.

        **The scoping is enforced in `__init__`, not here**, and that is worth
        stating because the obvious guard in this method is a tautology. A
        version of this read:

            name = self.session_name(project)
            if not name.startswith(self.prefix):
                raise NotOurSession(project)

        `session_name` builds the name FROM `self.prefix`, so the condition can
        never be true. Mutating `.prefix` after construction does not reach it
        either, because both sides read the same attribute. It was removed
        rather than left as decoration: a guard that looks meaningful and
        cannot execute is worse than none, because a reader concludes this
        method is defended and stops looking.

        What actually protects the developer's tmux server is the empty prefix
        refusal in `__init__`, which fires, is tested, and is the case that
        would otherwise make every session on the server look like ours.
        """
        self._try(self._argv("kill-session", "-t", self.session_target(project)))

    def send_keys(self, project: str, *keys: str) -> None:
        """Each key is its own argument, deliberately.

        tmux distinguishes `C-c` the key from `C-c` the literal text by
        argument position, never by quoting, so joining them sends the
        characters instead of the keystroke.

        This method knows nothing about what it is sending. What to send in
        order to stop an agent is Claude Code's business and lives in
        `claude_ipc`; a `stop()` convenience here would put the agent's
        semantics in the tmux adapter, where a second agent could not replace
        them.

        **What this writes is attributed to the operator** (#91). It goes to
        the pty, and an agent reading its stdin cannot tell it from a keyboard.
        That is the whole reason the graceful stop works, and it means a caller
        here can put words in a person's mouth. `claude_ipc` is the only module
        allowed to call this, asserted by a grep in `tests/test_claude_ipc.py`,
        because `lint-imports` cannot see a method call and enforcing it here
        would mean this module importing the quarantine.
        """
        self._try(self._argv("send-keys", "-t", self.pane_target(project), *keys))

    def send_text(self, project: str, text: str) -> None:
        """Type `text` as characters, never as key names or flags (#242).

        `-l` makes tmux skip the key name lookup, so `Enter` arrives as five
        characters. `--` ends the options, and without it a text beginning
        with `-` is parsed as one: verified on tmux 3.4, `send-keys -l -t
        =hr-x: -X` answers "not in a mode" and types nothing.

        Attributed to the operator exactly as `send_keys` is, and called from
        `claude_ipc` alone for the same reason; the grep covers both.
        """
        self._try(self._argv("send-keys", "-l", "-t", self.pane_target(project), "--", text))
