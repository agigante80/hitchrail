"""Deriving what is running, from one look at the machine.

Split out of `engine` at #50, along the seam the design already names: this
module answers "what state is this project in", and the engine acts on the
answer. Nothing here mutates anything, and nothing here spawns or signals, so
the whole file can be read as a question rather than a decision.

The split is also why the parameters are explicit rather than an `Engine`.
Derivation needs the config, tmux, and whether a graceful stop is in flight;
passing those in keeps the dependency one way, and means these functions can
be tested with three plain values instead of a constructed engine.
"""

from __future__ import annotations

from collections.abc import Callable, Container, Mapping
from dataclasses import dataclass, field

from hitchrail import discovery
from hitchrail.agent import Agent
from hitchrail.agents import Agents, Configured, launch_folder
from hitchrail.config import Config
from hitchrail.procs import Proc, ProcTable
from hitchrail.sessions import MachineUnreadable, Session, State
from hitchrail.tmux import Tmux, TmuxUnavailable
from hitchrail.tmuxnames import is_tmux_argv, precedes_the_command


def _no_argv_reader(pid: int) -> tuple[str, ...]:
    """The default refuses: "no match" would read a live agent as `stopped`."""
    raise MachineUnreadable(f"no reader was given for the command line of pid {pid}")


@dataclass(frozen=True)
class Machine:
    """One consistent look at the machine, taken once per read.

    Two subprocess calls answer every project. Asking tmux per project is a
    spawn per row, and the design draws fifty rows.
    """

    table: ProcTable
    pane_pids: dict[str, int]
    owned: frozenset[int]
    # Which foreign tmux session, if any, owns each process on this machine
    # (#85). Every pid in a foreign pane's tree, mapped to that session's name,
    # from the SAME `list-panes -a` this class already pays for.
    #
    # Deliberately NOT merged into `owned`. A foreign pane owning an agent must
    # not make that agent ours: `find_detached` still has to FIND it, or the
    # row reads `stopped` and offers Start, which is the second agent in one
    # folder the whole derivation exists to prevent. This map changes what the
    # row SAYS about the agent, never whether it is found.
    foreign_owners: dict[int, str]
    # The pid of the tmux server on our socket, or None with none running
    # (#189), from the same `list-panes -a`. See `_held_by_another_server`.
    server_pid: int | None = None
    # Which folders each agent will not show a trust prompt for, keyed by the
    # agent's identifier, with None when that cannot be told (#88, #290). Read
    # ONCE per look, like everything else here: the alternative is a
    # `capture-pane` per running row on every listing, which is the cost the
    # design refused for the session link. An agent absent from the map reads
    # as unknown, never as untrusted.
    trusted: Mapping[str, frozenset[str] | None] = field(default_factory=dict)
    # What bounds a process, by pid (#243). A callable rather than a map,
    # because it is asked only for the pids that derive as sessions, a
    # handful, where a map would read the ancestry of every process in the
    # table. The engine supplies a cached reader; `look` defaults to none so
    # a machine looked at without one reports every ceiling as unknown.
    ceiling_mb: Callable[[int], int | None] = lambda pid: None
    # A process's argument list, by pid (#530). Asked only where a project has
    # its own start command, and only of processes carrying an agent's marker.
    argv_of: Callable[[int], tuple[str, ...]] = _no_argv_reader


def look(
    procs_fn: Callable[[], ProcTable],
    tmux: Tmux,
    agents: tuple[Configured, ...] = (),
    ceiling_mb: Callable[[int], int | None] = lambda pid: None,
    argv_of: Callable[[int], tuple[str, ...]] = _no_argv_reader,
) -> Machine:
    """One tmux call and one `ps` call, whatever the project count.

    Plus one trust read per agent in `agents`, for the same budget reason:
    each agent's trust map answers every project's question at once.

    **`ps` is read BEFORE tmux, deliberately, and #49 is why it says so.** The
    two reads cannot be one instant, so one of them is always the older, and
    which one decides what the product shows under load.

    Reading `ps` first makes the table the older. A session killed between the
    reads leaves its agent in the table with no pane owning it, so the row
    derives `detached`, with a pid. Reading tmux first would move that skew to
    `stale` instead, and turn the START race into a false `detached`.

    Neither is wrong, so the choice is made on which lie is safer. **A false
    `detached` is loud and recoverable**: the row shows a pid and offers a kill.
    **A false `stale` offers Start**, and a start gives a second agent in the
    same folder, which is the outcome this whole derivation exists to prevent.
    It is the same argument that rejected #85's narrow fix, and it is the
    design's oldest one.

    `test_the_process_table_is_read_before_the_pane_map` pins the order, so a
    reorder for readability fails rather than silently changing which failure
    the product shows.
    """
    table = procs_fn()
    if not table.ok:
        raise MachineUnreadable(
            "the process table could not be read, so no session state can "
            "be determined; this is not the same as nothing running"
        )
    try:
        panes = tmux.panes()
    except TmuxUnavailable as exc:
        # The other half of the same honesty. An empty pane map means no
        # sessions; a tmux that could not be run means we do not know, and
        # deriving `stopped` from it would report every running agent as
        # not running.
        raise MachineUnreadable(str(exc)) from exc
    owned: set[int] = set()
    for pid in panes.ours.values():
        owned.add(pid)
        # Descendants, not children: a shell usually sits between the pane
        # and the agent, and an agent one level down that is not counted as
        # owned is reported as somebody else's orphan.
        owned.update(p.pid for p in table.descendants(pid))
    # The same walk over everybody else's panes, and the same reason for
    # descendants rather than children: a shell sits between their pane and
    # their agent too. In memory only, over a table already read, so this costs
    # no call however many sessions the machine has.
    foreign_owners: dict[int, str] = {}
    for pid, session in panes.foreign.items():
        foreign_owners[pid] = session
        for proc in table.descendants(pid):
            foreign_owners.setdefault(proc.pid, session)
    return Machine(
        table=table,
        pane_pids=panes.ours,
        owned=frozenset(owned),
        foreign_owners=foreign_owners,
        server_pid=panes.server_pid,
        trusted={c.ident: c.agent.trusted() for c in agents},
        ceiling_mb=ceiling_mb,
        argv_of=argv_of,
    )


def derive(
    name: str,
    machine: Machine,
    config: Config,
    tmux: Tmux,
    stopping: Container[str],
    awaiting_input: Container[str] = (),
    agents: Agents | None = None,
) -> Session:
    # Built from the config when the caller has none: the mapping is a pure
    # function of it (#290), and the engine passes the one it holds.
    registry = agents or Agents(config)
    configured = registry.for_project(name)
    # #290. Every configured agent is asked, the root's own first, in BOTH
    # directions: the root's `agent` may have changed while one of the other
    # package's agents still ran, and asking only the new one reported that
    # agent `stopped` and offered a second in the same folder. A row found
    # through another package carries that package, so its link, its screen
    # reader and the keys a stop or answer types are its own (#290 review).
    asked = (configured, *(c for c in registry.all() if c is not configured))
    protected = config.self_project is not None and name == config.self_project
    # The SANITIZED name, because that is what tmux stored. Looking up the
    # raw name finds nothing and reports stopped while the agent runs.
    pane_pid = machine.pane_pids.get(tmux.session_name(name))

    if pane_pid is not None:
        # **#46. This direction is LOOSER than the orphan one below, and that is
        # a decision rather than an oversight.** It accepts any marked process
        # anywhere in the pane's tree, whatever project its command line names;
        # `find_detached` demands the exact argv tail.
        #
        # Ownership beats argv. A process inside our pane is ours whatever it
        # calls itself, and that survives a change to `launch_argv` that would
        # blind the orphan direction entirely. Tightening this to match the
        # project name would turn every running session `stale` the day that
        # argv changes, which is a far worse failure than the mislabelled pid it
        # would fix.
        #
        # The cost is real and narrow: an agent hand started in the wrong window
        # makes its pane's project show that agent's pid and link. Reachable
        # only by hand, because Hitchrail offers no flow that does it.
        #
        # **Written here because the risk is a later tidy up.** "Let us make
        # these consistent" resolved in the wrong direction is the failure this
        # project has already hit twice with removed workarounds, and both
        # behaviours now have a test that fails if either is changed.
        found = _pane_agent(name, pane_pid, machine, config, asked)
        if found is not None:
            owner, agent = found
            return live(
                name,
                agent.pid,
                machine,
                State.RUNNING,
                protected,
                config,
                stopping,
                # Only a RUNNING session can be waiting on the prompt, because
                # only a running one has an agent sitting at it. A stopped
                # project in an untrusted folder would hit it if somebody
                # started it, and warning before the fact is a different
                # feature from describing what is on screen now.
                awaiting_trust=_awaiting_trust(name, machine, config, owner),
                # Not derived here: the engine records it when a stop's wait
                # ends, because that is the one moment worth a `capture-pane`.
                awaiting_input=name in awaiting_input,
                configured=owner,
            )
        # A session with no agent in it. Not stopped: the shell is there.
        return Session(
            name=name,
            state=State.STALE,
            stopping=name in stopping,
            protected=protected,
        )

    orphan, owner = next(
        (
            (pid, c)
            for c in asked
            if (pid := find_detached(name, machine, config, c)) is not None
        ),
        (None, configured),
    )
    if orphan is not None:
        return live(
            name,
            orphan,
            machine,
            State.DETACHED,
            protected,
            config,
            stopping,
            # #85. `detached` means no session HITCHRAIL CAN ADDRESS owns this
            # agent, which is what this function has always derived and not
            # what the word implied. When another tool's session owns it we can
            # say so, and the row stops telling somebody their agent is
            # orphaned while it sits in a terminal they have open.
            #
            # `None` means we could not see an owner, NEVER that there is none:
            # `list-panes -a` covers the server on our socket and nothing else.
            # The copy above this has to keep that distinction; the old row
            # said "no tmux session" and was overclaiming.
            foreign_session=machine.foreign_owners.get(orphan),
            # #189. An owner the pane map could not see, found by ancestry:
            # a tmux server on another socket is a row in the same `ps` and
            # is the agent's ancestor. Set AFTER `find_detached` returned,
            # so what the row SAYS changes and what it FINDS does not; it
            # cannot name the session, only the server. Nothing here gates
            # an action; the engine reads it as "somebody holds this".
            foreign_server_pid=_held_by_another_server(orphan, machine),
            configured=owner,
        )

    # Never `stopping` here, whatever the marker says. The graceful stop is an
    # OVERLAY on a live session, and once nothing is running there is nothing
    # to overlay: the request either succeeded or the process died anyway, and
    # both are just "stopped". Reporting it left a real agent that obeyed in
    # one second showing a spinner until the marker expired thirty seconds
    # later. The engine drops the marker when it sees this, so the expiry does
    # not go on to report a stop that worked as a timeout.
    return Session(
        name=name,
        state=State.STOPPED,
        stopping=False,
        protected=protected,
    )


def _argv_tail(name: str, config: Config, configured: Configured) -> str:
    """What `configured` would start `name` with, after the binary."""
    argv = configured.agent.launch_argv(configured.binary, name, launch_folder(config, name))
    return " ".join(argv[1:])


def _pane_agent(
    name: str, pane_pid: int, machine: Machine, config: Config, asked: tuple[Configured, ...]
) -> tuple[Configured, Proc] | None:
    """The agent in a pane's tree, and which configured agent it is.

    #294. Markers overlap: agy's argv carries Claude Code's marker too, so
    the first marker match can name the wrong package, and its link and its
    stop with it. An agent whose whole launch tail the process ends with
    wins. The first marker match is kept otherwise, because a pane may hold
    an agent started by hand, which read `running` before #290 and must still.

    #530. A project's own launcher may stay the agent's parent with the
    project in its own arguments, and then IT is the first match: its pid
    finds no session link. So the agent is asked for by argument list first.

    A process that has not become the agent yet is skipped both ways: counted,
    an agent that died at once was a successful start.
    """
    if name in config.project_commands:
        tree = [p for p in machine.table.tree(pane_pid) if not precedes_the_command(p.args)]
        for c in asked:
            if ours := _launched(name, tree, machine, config, c.agent):
                return c, ours
    found = [
        (c, proc)
        for c in asked
        if (
            proc := machine.table.first_matching_in_tree(
                pane_pid, c.agent.marker, skip=precedes_the_command
            )
        )
    ]
    exact = (
        (c, proc)
        for c, proc in found
        if proc.args.rstrip().endswith(_argv_tail(name, config, c))
    )
    return next(exact, found[0] if found else None)


def find_detached(
    name: str, machine: Machine, config: Config, configured: Configured
) -> int | None:
    """An agent that outlived its terminal.

    Without this, such a session reads as stopped while it is very much
    alive, and starting again gives you two agents in one folder.

    Matched on the argv tail rather than a bare substring: a command line
    for project `ab` must not satisfy a lookup for `a`, which is the tmux
    prefix footgun one layer up.

    An earlier version matched only the marker and the name, and warned
    here that it depended on the project name being last in `launch_argv`.
    **Building the suffix from `launch_argv` removed that dependency**, so
    the warning is gone with it: appending a flag after the project name
    now changes both sides together. The tests build their process rows the
    same way, so the two cannot drift apart.

    The binary is stripped (`[1:]`) on purpose: an operator who changes
    `--agent-binary`, or an `env` wrapper at argv[0], must not blind the
    scan for agents that are already running.
    """
    # The WHOLE argv tail, not just the marker and the name. Matching on
    # those two alone claims any process that happens to mention both: a
    # `grep -r` for the marker across a project directory derived as a
    # detached agent for that project. Since a detached row refuses to
    # start, and a kill has no tmux session to kill, the project stayed
    # unstartable until the unrelated process exited.
    #
    # Built by calling `launch_argv`, so this cannot drift from what we
    # actually spawn, and the flags stay inside the quarantine.
    agent = configured.agent
    suffix = _argv_tail(name, config, configured)
    candidates: list[Proc] = []
    for proc in machine.table.matching(agent.marker):
        if proc.pid in machine.owned:
            continue
        # #84. A tmux server keeps the argv of the invocation that started it,
        # and that invocation ends with the command line of the first session,
        # so the server satisfies the suffix match above for whichever project
        # started it. Observed on a real machine as a row showing the server's
        # pid, RSS and uptime, and `ram_mb` is what the memory guard reads
        # before allowing a start.
        #
        # **Not reachable through our own `new_session`**, which chains
        # `; set-option ... remain-on-exit on` into the same command (#66) and
        # therefore does not end with the agent's argv. The server that carries
        # this shape is one somebody else started, and with no `tmux_socket`
        # configured that is the same server we talk to. A test written through
        # our adapter passes against the unfixed code, which is what happened.
        #
        # Skipped here rather than preferring the agent underneath it, because
        # the argv outlives the agent: once that first session ends, the server
        # keeps the command line and there is no child left to prefer.
        #
        # The pane direction skips more, `precedes_the_command`: the server is
        # the pane's parent and never below it, but a new pane is its copy.
        if is_tmux_argv(proc.args):
            continue
        candidates.append(proc)
    # #530. As well as the tail, never instead: an agent started before the
    # entry was written still has the default argv.
    if name in config.project_commands and (
        ours := _launched(name, candidates, machine, config, agent)
    ):
        return ours.pid
    return next((p.pid for p in candidates if p.args.rstrip().endswith(suffix)), None)


def _launched(
    name: str, procs: list[Proc], machine: Machine, config: Config, agent: Agent
) -> Proc | None:
    """The agent this project's own command started, among `procs`.

    The innermost, when a launcher that passed its own arguments on to the
    agent stayed its parent: both name the project, and only the lower one is
    the agent, whose pid the link and a Kill are for.
    """
    found = [
        p
        for p in procs
        if agent.marker in p.args and _launched_for(name, p, machine, config, agent)
    ]
    pids = {p.pid for p in found}
    inner = (
        p for p in found if pids.isdisjoint(d.pid for d in machine.table.descendants(p.pid))
    )
    # A cycle in a moving table leaves no innermost; still not "none found".
    return next(inner, found[0] if found else None)


def _launched_for(
    name: str, proc: Proc, machine: Machine, config: Config, agent: Agent
) -> bool:
    """Whether a process is the agent this project's own command started.

    Its flags are the launcher's, so there is no tail to match, and a looser
    match on the `ps` line is one a `grep` for the marker satisfies. The
    arguments are read with their boundaries instead. An unreadable list is an
    unreadable machine, never a "no": that would offer Start beside a live
    agent.
    """
    try:
        argv = machine.argv_of(proc.pid)
    except (FileNotFoundError, ProcessLookupError):
        return False  # exited since `ps` was read
    except OSError as exc:
        raise MachineUnreadable(
            f"the command line of pid {proc.pid} could not be read: {exc}"
        ) from exc
    return agent.runs_project(argv, name, launch_folder(config, name))


def _awaiting_trust(
    name: str, machine: Machine, config: Config, configured: Configured
) -> bool:
    """Whether this project's folder will stop the agent on a trust prompt.

    False when we could not read the map, never True. Unknown is not untrusted,
    and claiming otherwise would put a warning on every running row at once the
    first time that undocumented file changes shape.

    Resolved through `discovery`, and that is the whole of the correctness
    here. `engine.start` passes `discovery.project_path(...)` to `tmux -c`, so
    the path the agent was launched in, and therefore the key Claude Code
    records, is the RESOLVED one. `--root` defaults to `"."` and `Config` does
    not resolve it, so a naive `root / name` join produces the relative string
    `"vessel"` under the default invocation, matches nothing, and puts the
    warning on every running row permanently. A symlinked root fails the same
    way, and that is what the regression test uses, since a `tmp_path` root is
    already resolved and would agree with the mistake.

    A project that has gone away between the listing and here is not trusted as
    far as we can tell, which is the same answer as unknown and reaches nobody:
    a row for a folder that no longer exists is not rendered.
    """
    trusted = machine.trusted.get(configured.ident)
    if trusted is None:
        return False
    try:
        folder = discovery.resolve_identifier(config.roots, name)
    # A symlink loop or a failing filesystem, as in `agents.launch_folder` (#502).
    except (discovery.NoSuchProject, ValueError, RuntimeError, OSError):
        return False
    return not configured.agent.folder_is_trusted(folder, trusted)


def _tmux_server_above(pid: int, table: ProcTable) -> int | None:
    """The nearest ancestor that is a tmux server, or None (#189).

    `is_tmux_argv` is the one predicate, so `tmuxinator` and friends are not
    claimed here either: the walk answers "a tmux holds this, one we do not
    talk to", never "some program with tmux in its name".
    """
    for ancestor in table.ancestors(pid):
        if is_tmux_argv(ancestor.args):
            return ancestor.pid
    return None


def _held_by_another_server(orphan: int, machine: Machine) -> int | None:
    """The pid of a tmux server that holds `orphan` and is not ours (#189).

    None when a foreign pane on our own socket already owns it, since
    `foreign_session` names that better, and None when the server above it
    IS ours: the pane map on our socket saw no pane owning this agent, so it
    outlived its pane under our server (a pane killed while the agent
    ignored the hangup), which is exactly the detached case End exists for.
    Calling our own server "one Hitchrail is not configured for" would be
    false, and would withhold End from the one process it was built to end.
    """
    if orphan in machine.foreign_owners:
        return None
    above = _tmux_server_above(orphan, machine.table)
    if above is None or above == machine.server_pid:
        return None
    return above


def live(
    name: str,
    pid: int,
    machine: Machine,
    state: State,
    protected: bool,
    config: Config,
    stopping: Container[str],
    configured: Configured,
    awaiting_trust: bool = False,
    awaiting_input: bool = False,
    foreign_session: str | None = None,
    foreign_server_pid: int | None = None,
) -> Session:
    proc = machine.table.by_pid.get(pid)
    return Session(
        name=name,
        state=state,
        pid=pid,
        ram_mb=machine.table.tree_rss_mb(pid),
        ram_limit_mb=machine.ceiling_mb(pid),
        uptime_s=proc.etime_s if proc else 0,
        # `bridge_url` reads a file. `session_url` would capture a pane,
        # which is a subprocess per running row on every list. The link is
        # simply absent until the agent writes it, and the API's /url route
        # pays for the fallback when somebody actually asks for a link.
        url=configured.agent.bridge_url(pid),
        stopping=name in stopping,
        protected=protected,
        awaiting_trust=awaiting_trust,
        awaiting_input=awaiting_input,
        foreign_session=foreign_session,
        foreign_server_pid=foreign_server_pid,
        agent=configured.ident,
    )
