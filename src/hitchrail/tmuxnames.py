"""What a valid tmux name IS, and what a tmux invocation looks like.

Pure functions over strings. No subprocess, no state, no server, and a test
asserts it cannot acquire one.

**Split out of `tmux.py` at #93**, along the seam this project has now taken
three times: `hostnames.py` beside `config.py`, `projectnames.py` beside
`discovery.py`, and this beside the adapter. The sentence from the first one is
true here with the nouns changed: the vocabulary is what the adapter reaches
for, the adapter holds the footguns and the spawning, and the dependency runs
one way.

`tmuxnames`, not `tmux_names`: the two modules it is modelled on carry no
underscore, and a third spelling of the same idea is a small tax on everyone who
later has to remember which one this was.

**This module IS security relevant, and `.claude/rules/security.md` names it.**
#93 proposed that the rules should load for "the half that spawns", on the
reading that the vocabulary is inert. It is not. `sanitize`'s injectivity is
what stops two projects reaching one tmux session, and since #119 made a project
`<root-label>~<folder>` that property carries the multi root guarantee too: a
collision here means tapping Stop on one project stops another's agent.
`is_tmux_argv` decides whether a tmux server's own argv is mistaken for an agent
(#84). `projectnames.py` is in that list for exactly this reason and is the
precedent.
"""

from __future__ import annotations

from pathlib import PurePosixPath

from hitchrail.projectnames import display_name

# tmux reads both of these as target separators, so neither may appear in a
# session name. `-` is the escape character, which is why it is escaped too.
_SEPARATORS = (".", ":")

# Marks a name that went through the encoding below. A name that would
# otherwise start with it is encoded as well, which is what keeps the encoded
# and unencoded forms disjoint and therefore the whole mapping injective.
_ENCODED_PREFIX = "e-"

# The binary every call in this class invokes. Named once so `is_tmux_argv`
# below and `_argv` cannot disagree about what tmux is called.
BINARY = "tmux"


def is_tmux_argv(args: str) -> bool:
    """Whether a command line is an invocation of tmux itself.

    A tmux server keeps the argv of the invocation that started it, for life,
    and that invocation ends with the command the first session was asked to
    run. So a scan looking for a program by its argv tail finds the server too.
    #84, and `derive.find_detached` is where that costs something.

    Two mechanics, both checked against `ps -eww -o args` output on 2026-09-02
    rather than assumed.

    **argv[0], not a substring anywhere.** The argument after `-c` is a path we
    do not control, so a search of the whole line refuses anything running
    under a directory called tmux.

    **Its basename, because argv[0] is however the caller spelled it.** A
    leading `env -u TMUX` does not survive into the process: env execs tmux and
    is replaced by it, so argv[0] arrives as `tmux` under the private socket
    tiers exactly as it does elsewhere.

    Deliberately NOT a check for `new-session`. `-S <socket>` sits between the
    binary and the subcommand, so anything anchored on those two as one string
    stops working under the invocation our own live tiers make.
    """
    head = args.split(maxsplit=1)
    if not head:
        return False
    return _is_tmux_binary(PurePosixPath(head[0]).name)


def precedes_the_command(args: str) -> bool:
    """Whether a pane's process has not become the command it was given yet.

    A pane starts as a fork of the tmux server, with the server's argv, then
    execs the `env` that `new_session` puts in front to scrub the token, and
    only then the agent. All three lines can carry the agent's own command
    line. `env` always execs or exits, so it is never the agent, whoever ran
    it: a launcher's `#!/usr/bin/env` line passes through here too.

    Seen 2026-12-31: on ubuntu-26.04 runners the first look after a start
    lands before the agent.
    """
    head = args.split(maxsplit=1)
    return bool(head) and (is_tmux_argv(args) or PurePosixPath(head[0]).name == "env")


def _is_tmux_binary(name: str) -> bool:
    """Whether a basename names tmux itself, allowing a version or build suffix.

    #96. `== BINARY` alone missed `tmux-3.4` and `tmux3`, and a server somebody
    ELSE started under such a name reopens #84 on that machine: its argv still
    ends with the agent's command line, so orphan attribution claims it and the
    row shows the server's pid, RSS and uptime, with `ram_mb` feeding the memory
    guard. Our own `_argv` invokes plain `BINARY`, so this can only ever be
    another tool's server on the same default socket, which is precisely #84's
    finding.

    **`startswith` is the obvious fix and it is wrong.** It claims `tmuxinator`,
    `tmuxp` and `tmuxifier`, which are real programs that SPAWN tmux. Claiming
    one hides a genuine agent, which is worse than the false negative it fixes.

    The rule that separates them: **a version or build suffix never begins with
    a letter, and another program's name always does.** `tmux-3.4`, `tmux3` and
    `tmux_next` are tmux; `tmuxinator` is a different program that happens to
    start with the same four characters.

    **Not `display-message -p '#{pid}'`, which the ticket suggested and which is
    exact.** It asks the server we are talking to, so it covers our own socket
    only and could not see the foreign server that is the whole case here.
    The adapter does make that call now, once per listing and only when no
    session answered `list-panes` (a9ffa7f), to learn our own server's pid;
    it still cannot name a server on another socket, which is why ancestry
    decides here.
    """
    if not name.startswith(BINARY):
        return False
    suffix = name[len(BINARY) :]
    return not suffix or not suffix[0].isalpha()


# How much of a foreign session's name a row will carry (#85).
#
# Our own names are bounded by `NAME_PATTERN` at 255; a foreign one is bounded
# by tmux, which is not a bound. Long enough that a real session name survives
# whole, short enough that a hostile one is a truncated string rather than a
# layout.
FOREIGN_NAME_MAX = 64


# What a foreign session with no name is called on the row. A real session
# could be named this too, and both are foreign, so nothing turns on it.
UNNAMED_SESSION = "(unnamed)"


def foreign_name(name: str) -> str:
    """A session name we did not create, made safe to put in a row (#85).

    Here rather than in the adapter for the reason #93 split this module out:
    it is a pure function of a string, and the adapter is the thing that spawns
    processes.

    Two separate jobs, and neither does the other's:

    - `display_name` defuses the terminal and bidi control characters a session
      name can carry, because a name chosen by whoever created that session
      reaches a screen through us.
    - The cap bounds LENGTH, which `display_name` does not touch. tmux accepts
      thousands of characters in a session name, and this is the only string
      the interface renders that no allowlist of ours constrains.

    **Escaped, then cut: the reverse of `claude_ipc._shown`, deliberately
    (#357).** That cap keeps a record of what `-y` ran, so it bounds the
    vendor's own text and lets escaping lengthen it (#305). This one bounds
    what a row RENDERS, and cutting first would let a name of controls reach
    six times the cap once escaped, which is the layout the cap exists to
    stop. The price is that a name padded with controls can push its own
    tail out of view, and this is another program's session, not a record
    anything relies on.

    **Neither of them is what makes this safe in a browser.** What stops markup
    is the interface writing it through `textContent`. Crediting the escaping
    with that job is how a later refactor moves the sink to `innerHTML`
    believing it is covered.
    """
    if not name.strip():
        # A name of only spaces renders just as blank, and 3.4 admits one
        # (#278), so it gets the placeholder too.
        #
        # tmux 3.7a admits an empty session name. `docs/api.md` promises a
        # name or null, and `""` is neither: `app.js` reads it as falsy and
        # renders "no session Hitchrail can address", the claim this field
        # exists to prevent, and a client that does not renders "in tmux
        # session " with nothing after it. A placeholder is a name.
        return UNNAMED_SESSION
    shown = display_name(name)
    if len(shown) <= FOREIGN_NAME_MAX:
        return shown
    # A marker rather than a silent cut, so a truncated name reads as one
    # rather than as a different session.
    return shown[:FOREIGN_NAME_MAX] + "(truncated)"


def sanitize(name: str) -> str:
    """Make a project name addressable as a tmux session, ONE TO ONE.

    tmux reads '.' and ':' as window and pane separators in a target spec.
    Verified on 3.4: a session created as `hr-dotted.site` is stored as
    `hr-dotted_site`, so it exists under a name nobody looked for and
    `has-session -t =hr-dotted.site` fails while the agent is running, which
    presents as the session having vanished. Emitting neither character
    sidesteps the rewrite rather than trying to predict it.

    Injectivity is the hard requirement here, not a nicety. If two project
    names collide onto one session name, one project reads as running because
    the other is, and stopping one kills the other's agent. That is the "two
    agents in one folder" outcome #11 fixed from the discovery side, reached
    from this one.

    **A digest suffix does not deliver it, which is why this is an escape
    encoding.** An earlier version returned `a-b-<6 hex of blake2b>` for `a.b`
    and returned already safe names unchanged. A project named literally
    `a-b-28b8f5` is already safe, so it came back unchanged and collided with
    `a.b`, and the colliding name is trivially computable by anyone who can
    create a folder. Widening the digest only raises the price: 6 hex is 24
    bits, so distinct names also birthday collide by accident somewhere around
    four thousand projects. Injective by construction beats injective by hash.

    The encoding is the usual escape and escape-the-escape:

        -  ->  --      .  ->  -d      :  ->  -c

    and the whole thing gets an `e-` prefix so encoded and unencoded names
    occupy disjoint spaces. A name that already starts with `e-` is encoded for
    the same reason. Names with neither separator are returned untouched, so
    the common case still reads plainly in `tmux ls`, and readability is the
    right thing to trade away here anyway: the project already keeps the
    display name apart from the tmux name.
    """
    if not _needs_encoding(name):
        return name
    body = name.replace("-", "--").replace(".", "-d").replace(":", "-c")
    return f"{_ENCODED_PREFIX}{body}"


def unsanitize(session: str) -> str | None:
    """The inverse of `sanitize`, or None for a string it could not have
    produced: an unencoded string carrying a separator, an encoded one with a
    dangling escape. Existence of this inverse is what "injective" means, and
    `could_be_ours` is the reason it is spelled out."""
    if not session.startswith(_ENCODED_PREFIX):
        return None if _needs_encoding(session) else session
    body = session[len(_ENCODED_PREFIX) :]
    out: list[str] = []
    i = 0
    escapes = {"-": "-", "d": ".", "c": ":"}
    while i < len(body):
        char = body[i]
        if char == "-":
            if i + 1 >= len(body) or body[i + 1] not in escapes:
                return None
            out.append(escapes[body[i + 1]])
            i += 2
        else:
            out.append(char)
            i += 1
    decoded = "".join(out)
    # An encoded form is only produced for a name that NEEDED encoding.
    return decoded if _needs_encoding(decoded) else None


def could_be_ours(session: str) -> bool:
    """Whether a session name, prefix already stripped, is one `session_name`
    could have created: `sanitize(<label>~<folder>)` with a label and folder
    the allowlist admits, the label spaceless (#173).

    The pane map used to disqualify a name by one test, "has a space",
    because `NAME_PATTERN` refused one. #173 admitted a space into a folder
    name, so that test would have handed our own `hr-main~my app` to the
    foreign half and derived a running agent as detached. The question was
    always "could we have created this", and this asks it.
    """
    from hitchrail.projectnames import NAME_PATTERN
    from hitchrail.roots import QUALIFIER

    identifier = unsanitize(session)
    if identifier is None:
        return False
    label, sep, folder = identifier.partition(QUALIFIER)
    if not sep or QUALIFIER in folder:
        return False
    return " " not in label and bool(NAME_PATTERN.match(label) and NAME_PATTERN.match(folder))


def _needs_encoding(name: str) -> bool:
    """A name is encoded if it holds a separator, or could be mistaken for one
    that was. The second half is what keeps the two spaces disjoint."""
    return any(sep in name for sep in _SEPARATORS) or name.startswith(_ENCODED_PREFIX)
