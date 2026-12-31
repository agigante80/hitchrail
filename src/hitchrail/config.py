"""Runtime configuration, and the refusals that depend on it.

The host and origin vocabulary these refusals are built from lives in
`hostnames.py`, split out at #18. This module owns the dataclass, its checks
and the derived allowlists; that one owns what a valid host or origin IS.
"""

from __future__ import annotations

import contextlib
import ipaddress
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from hitchrail.agentconfig import AgentConfigError, AgentSpec, check_agents
from hitchrail.gateway import normalise_mac
from hitchrail.hostnames import (
    DEFAULT_PORTS,
    HOSTNAME_PATTERN,
    LOOPBACK_NAMES,
    MAX_HOSTNAME_LENGTH,
    Resolver,
    is_loopback_host,
    is_secure_context_host,
    is_valid_host,
    is_wildcard_host,
    local_addresses,
    normalise_host,
    normalise_origin,
    origin_forms,
    origin_parts,
    split_origin,
)
from hitchrail.projectcommands import ProjectCommandError, check_project_commands
from hitchrail.projectnames import explain_name
from hitchrail.roots import Root, RootError, check_roots, split_identifier

# Re exported for the modules and tests that already import these from here.
# The owner is `hostnames`; this keeps one import site working rather than
# hiding which module defines what.
__all__ = [
    "DEFAULT_PORTS",
    "HOSTNAME_PATTERN",
    "LOOPBACK_NAMES",
    "MAX_HOSTNAME_LENGTH",
    "Config",
    "ConfigError",
    "Resolver",
    "is_loopback_host",
    "is_valid_host",
    "is_wildcard_host",
    "local_addresses",
    "normalise_host",
    "normalise_origin",
    "origin_forms",
]


# #265. The ceiling on `stop_timeout`, one hour, in the one validator so the
# flag and the settings route refuse alike. The settings page's field carries
# the same number as its `max`, and `tests/test_settings_route.py` asserts
# the two agree.
MAX_STOP_TIMEOUT_S = 3600
# #242. The wrap up prompt is typed into the agent's box as one literal line,
# so a newline would send half of it and a control character would be read as
# a key. 4096 is a paragraph, not a document: an instruction that long belongs
# in a slash command the prompt names.
STOP_PROMPT_MAX = 4096
# Under ten seconds the agent cannot finish a turn it was just handed, and the
# setting would be a slower Stop, not a wrap up.
STOP_PROMPT_TIMEOUT_MIN = 10
# #239. What an expiry does when the pane shows a prompt. `ask` is design
# 4.3 step 4 unchanged: report, never escalate. `end_anyway` is the operator
# deciding that answer once, in advance, and it is the existing kill, never a
# key typed into the prompt: which key means "exit" is Claude Code knowledge.
STOP_POLICIES = ("ask", "end_anyway")


class ConfigError(ValueError):
    """The configuration is not one Hitchrail is willing to run with."""


def remote_reach(
    host: str,
    extra_hosts: tuple[str, ...] = (),
    extra_origins: tuple[str, ...] = (),
) -> str | None:
    """Can anything outside this machine reach a server configured like this?

    Returns the reason, phrased for an error message, or None.

    **The bind address is not the whole answer, which is what #108 fixed.** It
    used to be: the token refusal asked `is_loopback` and nothing else. Behind a
    reverse proxy that is false. `tailscale serve`, an nginx or an SSH forward
    all hand a request to 127.0.0.1, so Hitchrail saw a loopback socket,
    concluded it was local only and demanded no token while a whole network
    could reach it. `--allow-origin`'s own help text names that deployment, so
    the project already knew proxies exist.

    An allowlist entry is a declaration, not a hint. `--allow-host` and
    `--allow-origin` exist for no purpose except making a non local name work,
    so a non loopback entry in either is the operator saying that something
    beyond this machine will arrive. That is a better source of truth than the
    bind, which anything in front of it can forward to.

    Module level, and the CLI calls it rather than restating the rule, for the
    reason `is_loopback_host` gives: two copies of this would drift, and the one
    that drifts is the one deciding whether a token is demanded at all. The CLI
    also has to ask before a Config exists, so this cannot be a property.
    """
    if not is_loopback_host(host):
        return "binding to anything but loopback"
    for entry in extra_hosts:
        if not is_loopback_host(entry):
            return f"--allow-host {entry} says something outside this machine can reach it"
    for entry in extra_origins:
        # Parsed rather than pattern matched, and failures are ignored here:
        # `_check_extra_origins` owns rejecting a malformed origin and runs
        # first, so anything unparseable has already raised by the time this
        # is consulted from `__post_init__`. The CLI calls this BEFORE
        # constructing a Config, though, so a bad entry must not crash here on
        # its way to that refusal.
        try:
            hostname = split_origin(entry).hostname
        except ValueError:
            continue
        if hostname and not is_loopback_host(hostname):
            return f"--allow-origin {entry} says something outside this machine can reach it"
    return None


# The one setting that may arrive in the environment, and the only one that
# ever will. Every other option stays a flag: this is not the start of an
# environment based configuration layer.
#
# It exists because argv is world readable and the environment is not. Measured
# on Linux rather than recalled: `/proc/<pid>/cmdline` is mode 444 and
# `/proc/<pid>/environ` is mode 400, and a `/proc` mounted without `hidepid`
# lets any local user read the first. So `--token` shows the secret to every
# account on the machine, and `ps` does it for them.
#
# **It lives HERE rather than in `cli`, which is the only module that reads it
# from the environment, because #113 gave it a second reader.** The engine has
# to name the variable to strip it out of what it spawns, and the import
# contract forbids the engine layer importing `cli`. Two string literals of the
# same variable name in two layers is exactly the drift that makes a scrub stop
# scrubbing silently, so there is one.
TOKEN_ENV = "HITCHRAIL_TOKEN"  # noqa: S105  the NAME of a variable, not a secret


def check_agent_binary(raw: str) -> str:
    """The value actually spawned: `raw`, stripped. A binary name beginning
    with '-' becomes a flag in an argv slot, and there is no shell anywhere in
    this project to blame instead: argv[0] starting with a hyphen is read as
    an option by whatever ends up parsing it.

    Module level rather than a method, and the one place this shape is
    checked (#302): `Config.__post_init__` and `cli.update_plugins_command`
    used to run two copies of this that only looked alike, and only one of
    them wrote the stripped value back, so the server spawned an operator's
    trailing whitespace that its own refusal had already rejected.
    """
    binary = raw.strip()
    if not binary or binary.startswith("-"):
        raise ConfigError(f"not an acceptable agent binary: {raw!r}")
    return binary


@dataclass(frozen=True)
class Config:
    """Validated at construction, so an unsafe configuration cannot exist.

    Checking later, wherever somebody remembers to, is how a refusal becomes
    optional. `frozen=True` is part of that: a mutable Config could be edited
    past its own refusals after __post_init__ has run.

    The allowlist is resolved once here rather than on every read. It was a
    plain property, which meant `gethostname`, `getaddrinfo` and a UDP socket
    on every access, and the middleware reads it once per request on the event
    loop. It also meant two reads inside one request could disagree, which is
    not a property an allowlist is allowed to have.
    """

    roots: tuple[Root, ...]
    host: str = "127.0.0.1"
    port: int = 8787
    # #167. Out of the repr: a `Config` is exactly what somebody logs while
    # debugging, `%r` of a dataclass prints every field, and this one is the
    # security boundary. `test_the_token_never_reaches_a_log` holds it.
    token: str | None = field(default=None, repr=False)
    extra_hosts: tuple[str, ...] = ()
    extra_origins: tuple[str, ...] = ()
    session_prefix: str = "hr-"
    stop_timeout: float = 30.0
    # #242. What Stop types before the exit sequence, queued behind the task
    # in flight rather than interrupting it, and how long the agent has to
    # finish it.
    # `None` is today's Stop. No default prompt: what "wrap up" means is the
    # operator's (decided 2026-10-01).
    stop_prompt: str | None = None
    stop_prompt_timeout: float = 300.0
    stop_policy: str = "ask"
    hard_floor_mb: int = 1536
    soft_floor_mb: int = 3072
    session_mb: int = 1536
    # Named for the role, not the vendor. Hitchrail launches one agent today and
    # the default below says which. The name is operator facing, and
    # docs/versioning.md makes renaming an operator facing name a MAJOR, so it
    # is worth costing nothing now rather than a major version later. See the
    # multi agent note in the design's section 3.
    agent_binary: str = "claude"
    # #196. The absolute path `cli.preflight` resolved `agent_binary` to,
    # filled in by `cli.main` once preflight succeeds, before `Engine` and
    # `create_app` are built. `None` is not "unresolved and about to be
    # spawned anyway": it is what every Config built outside `cli.main`
    # already is, `support.make_config` included, and `spawn_agent_binary`
    # below falls back to `agent_binary` for exactly that case. Kept apart
    # from `agent_binary` itself, rather than overwritten in place, so a
    # static read of the field name can tell "what the operator typed" from
    # "what preflight found on this machine" and hold every spawn site to
    # the second: see the AST guard in test_source_guards.py for #298.
    resolved_agent_binary: str | None = None
    # #290. The agents a root may name besides the default, from the config
    # file's `[agents.<id>]` tables; `agentconfig` says what one IS.
    agents: Mapping[str, AgentSpec] = field(default_factory=dict)
    # #530. A project's own start command, by identifier; `projectcommands`
    # says what one IS. Out of the repr: an argument may be a secret.
    project_commands: Mapping[str, tuple[str, ...]] = field(default_factory=dict, repr=False)
    # The default is Claude Code's state directory. The field name is neutral
    # because the directory is the agent adapter's business, not the server's.
    sessions_dir: Path = field(default_factory=lambda: Path.home() / ".claude" / "sessions")
    # Where the agent records which folders it has been trusted with (#88).
    # A seam like `sessions_dir` beside it, for the same reason: the engine has
    # to be testable without the developer's own home directory deciding what
    # a row says.
    agent_config_path: Path = field(default_factory=lambda: Path.home() / ".claude.json")
    # #154. Where the interface's one preference lives: which configured roots
    # it has hidden. Hitchrail's own file, never the operator's, and `None`
    # means the choice does not outlive the process, which is what a test and
    # a bare `Engine(config)` want. `roots` is every configured root whatever
    # this file says; the engine holds the narrowing, because a request can
    # change it and a frozen Config cannot.
    state_path: Path | None = None
    # The config file that was read, or none, shown on the settings page. A
    # record, not an input: nothing reads the file through it.
    config_path: Path | None = None
    # #238. Where each value came from, `flag`, `file`, `env` or `default`,
    # by field name, filled by `cli.build_config` and shown on the settings
    # page. Not validated, and not read by any control: a source tag decides
    # whether a request may write a value, never what the value is.
    sources: Mapping[str, str] = field(default_factory=dict)
    # #152. Both or neither. The certificate is loaded at construction, so a
    # file that cannot be read or does not parse refuses BEFORE the bind:
    # the failure that must never happen is plain HTTP served on the port
    # the operator believed was TLS, and that is what "refuse at startup"
    # buys. Operator supplied filesystem paths, and nothing to do with
    # `resolve_child`: they are outside every root on purpose.
    tls_cert: Path | None = None
    tls_key: Path | None = None
    # #207. The MAC of the default gateway on the network the operator meant,
    # normalised in `__post_init__`; `cli.preflight` refuses a start whose
    # gateway is another. `None` is the check off. `gateway.py` says what it
    # guards against, and what it does not.
    expect_gateway_mac: str | None = None
    tmux_socket: str | None = None
    self_project: str | None = None
    resolver: Resolver | None = None

    _allowed_hosts: tuple[str, ...] = field(init=False, repr=False, default=())
    _allowed_origins: frozenset[str] = field(init=False, repr=False, default=frozenset())

    def __post_init__(self) -> None:
        # #120. Every refusal a set of roots can earn lives in `roots.py`,
        # beside what a root IS, for the same reason the host vocabulary lives
        # in `hostnames.py` rather than here. Re-raised as ConfigError so a
        # caller still catches one type for "this configuration will not run".
        try:
            check_roots(self.roots)
        except RootError as exc:
            raise ConfigError(str(exc)) from exc

        # The bind address is stored canonical, not as it was typed. It is
        # validated through is_valid_host, which normalises before matching, so
        # `[::1]` and ` 127.0.0.1 ` passed validation and were then handed to
        # uvicorn verbatim by the CLI (phase 5), where socket.bind raises
        # gaierror.
        # `[::1]` is the spelling people copy out of a browser's address bar,
        # so it is worth accepting rather than refusing; it just has to be
        # written down in the form that can be bound.
        object.__setattr__(self, "host", normalise_host(self.host) or self.host)

        self._check_token()
        self._check_session_prefix()
        object.__setattr__(self, "agent_binary", check_agent_binary(self.agent_binary))
        self._check_resolved_agent_binary()
        try:
            check_agents(self.agents, ((r.label, r.agent) for r in self.roots))
            check_project_commands(self.project_commands, [r.label for r in self.roots])
        except (AgentConfigError, ProjectCommandError) as exc:
            raise ConfigError(str(exc)) from exc
        self._check_numbers()
        self._check_bind_host()
        self._check_extra_hosts()
        self._check_extra_origins()
        self._check_self_project()
        self._check_tls()
        self._check_gateway_mac()

        reach = remote_reach(self.host, self.extra_hosts, self.extra_origins)
        if reach and not self.token:
            raise ConfigError(
                f"a token is required when {reach}: anyone who can reach this "
                "API can run code as you"
            )

        hosts = self._resolve_allowed_hosts()
        object.__setattr__(self, "_allowed_hosts", hosts)
        object.__setattr__(self, "_allowed_origins", self._derive_allowed_origins(hosts))

    def _check_token(self) -> None:
        """`None` means no token. `""` is a token that matches nothing safely.

        An empty string is not None, so it switched the middleware ON with a
        secret that `compare_digest(b"", b"")` answers True for: a request
        carrying `Cookie: hitchrail_token=` was served. An operator reaches
        this by passing an unset shell variable, `--token "$HITCHRAIL_TOKEN"`,
        and believes they configured authentication.

        The floor is deliberately low rather than a policy. The CLI generates
        24 bytes; this only has to catch the empty and blank cases that mean
        "the operator thinks there is a token and there is not".
        """
        if self.token is None:
            return
        if not self.token.strip():
            raise ConfigError(
                "an empty token is not a token: pass a real one, or omit it "
                "entirely to run on loopback with no authentication"
            )

    def _check_session_prefix(self) -> None:
        """An empty prefix makes the tmux kill guard vacuous.

        "Never kill a session whose name does not carry the configured prefix"
        is what stands between a stop and the developer's own tmux sessions,
        and every session name satisfies `startswith("")`. The guard is only
        worth what its prefix is worth, so the prefix cannot be nothing.
        """
        prefix = self.session_prefix
        if not prefix.strip() or prefix != prefix.strip():
            raise ConfigError(f"session prefix must be non blank and unpadded: {prefix!r}")
        if any(c in prefix for c in ".:") or any(c.isspace() for c in prefix):
            raise ConfigError(
                f"session prefix must not contain whitespace, '.' or ':': {prefix!r}. "
                "tmux reads '.' and ':' as window and pane separators, so a session "
                "named with one can be created and then never addressed"
            )

    @property
    def spawn_agent_binary(self) -> str:
        """What every spawn site runs (#196, #298): the absolute path
        `resolved_agent_binary` carries, or `agent_binary` itself when
        nothing has resolved it, which is every Config built outside
        `cli.main`, `support.make_config` included. `launch_argv`,
        `find_detached` and the plugin update all read this property and
        never the field directly; the AST guard in test_source_guards.py enforces
        that everywhere but here and in `cli.update_plugins_command`, which
        resolves and checks its own copy before it ever builds a Config."""
        return self.resolved_agent_binary or self.agent_binary

    @property
    def tls(self) -> bool:
        """Whether this server terminates TLS itself. The scheme of every
        derived origin, every banner link and the cookie's `Secure` flag."""
        return self.tls_cert is not None

    @property
    def scheme(self) -> str:
        return "https" if self.tls else "http"

    @property
    def cookie_is_secure(self) -> bool:
        """Whether the token cookie carries `Secure` (#269).

        `tls` alone was the rule, and behind a TLS terminating proxy that is
        too narrow: the operator gives `--allow-origin https://box.lan` and
        binds plain HTTP on loopback, so the cookie went out without
        `Secure` and the browser then offered it to `http://box.lan` on ANY
        port, since cookies are not port scoped.

        The rule is: our own TLS, or a LOOPBACK bind whose every non
        loopback origin is https. Both halves of that second clause are
        load bearing, and the bind is the one the first version left out
        (round 1 review of this phase's batch 4). The origins say what the
        operator meant; the bind says what a browser can actually do. With
        `--host 0.0.0.0`, `_derive_allowed_origins` emits
        `http://box.lan:8787` for every allowed host, because our own scheme
        is http, so a phone that opens the LAN address directly is a request
        we accept, answer 200 to, and hand a cookie the browser throws away:
        every request after it is a 401 and the grant page loops forever
        with a correct token. Bound to loopback, nothing off the machine
        connects DIRECTLY, and what arrives through the proxy carries the
        proxy's scheme, which is the https one the origins name. Not "that
        path cannot exist": `remote_reach` above says why a bind address is
        not the whole answer, and a plain http forwarder onto our own port
        is one. Since #391 that forwarder's origin is not derived, so its
        grant is refused by name rather than answered with a cookie its
        browser drops; `plain_origins_withheld` says which hosts.

        It stays FALSE for a plain HTTP LAN deployment, which is the failure
        the original rule was avoiding: a `Secure` cookie there is never
        sent back and the tool silently stops working, and
        `--allow-origin http://box.lan` is how that deployment is spelled.

        Loopback origins are ignored for the test. `http://localhost` is a
        secure context in Chrome and Firefox, which send a `Secure` cookie
        on it, and a developer's own `http://127.0.0.1` beside a proxy
        origin must not turn the flag off for everybody else. Safari does
        not, which is why a loopback-only deployment (no proxy origin at
        all) still gets `False` from the first half of the rule.
        """
        if self.tls:
            return True
        return is_loopback_host(self.host) and self.proxied_origins_are_https

    @property
    def proxied_origins_are_https(self) -> bool:
        """The origins' half of `cookie_is_secure`, apart from the bind, so
        the CLI's advice to bind loopback asks the rule it describes (#394)."""
        proxied = [parts for entry in self.extra_origins if (parts := origin_parts(entry))]
        return bool(proxied) and all(scheme == "https" for scheme, _ in proxied)

    @property
    def https_origin_hosts(self) -> frozenset[str]:
        """Every host an `--allow-origin https://` entry names, normalised as
        `_allowed_hosts` is, loopback included. The CLI asks this rather than
        parsing the entries again (#439)."""
        parts = (origin_parts(entry, loopback=True) for entry in self.extra_origins)
        return frozenset(host for p in parts if p and p[0] == "https" for host in p[1:])

    @property
    def plain_origins_withheld(self) -> tuple[str, ...]:
        """The allowed hosts whose plain http origin is NOT derived (#391);
        `_derive_allowed_origins` says why. Asked of the cookie rule rather
        than restating it, since two readers of one rule drift (#269). A host
        a browser treats as a secure context is kept, `http://localhost`
        among them; `localhost.localdomain` is not one (#436), so its plain
        origin is withheld although `is_loopback_host` is true of it."""
        return self._withheld_among(self._allowed_hosts)

    def _withheld_among(self, hosts: tuple[str, ...]) -> tuple[str, ...]:
        """The rule, over the hosts it is handed. The derivation passes its
        own rather than reading the field, so no order of assignments in
        `__post_init__` can leave it reading `()` and withhold nothing (#437)."""
        if self.tls or not self.cookie_is_secure:
            return ()
        return tuple(h for h in hosts if not is_secure_context_host(h))

    def _check_tls(self) -> None:
        """One flag without the other is a configuration error, not half a
        configuration. Both must name a file.

        The pair is NOT loaded here (#267). It was, once, so a bad pair
        refused at construction; but `Preferences.apply` rebuilds a `Config`
        to validate a settings value, so every settings write re-read the
        private key from disk and a key rotated after start answered a
        stop-wait change with "cannot be loaded, so nothing will be served"
        while serving the response. `cli.build_tls_context` loads it once,
        before the bind, with the same refusal and exit code.
        """
        if (self.tls_cert is None) != (self.tls_key is None):
            missing = "--tls-key" if self.tls_key is None else "--tls-cert"
            given = "--tls-cert" if self.tls_key is None else "--tls-key"
            raise ConfigError(f"{given} needs {missing}: TLS takes both or neither")
        if self.tls_cert is None or self.tls_key is None:
            return
        for flag, path in (("--tls-cert", self.tls_cert), ("--tls-key", self.tls_key)):
            if not path.is_file():
                raise ConfigError(f"{flag} {path}: not a readable file")
        # #268. A plain `http://` origin off loopback beside our own TLS is a
        # deployment that cannot work: the cookie is `Secure` and is never
        # sent back on that origin, so the grant succeeds and every request
        # after it is refused. A proxy in front of an HTTPS backend speaks
        # https to the browser; the loopback exception is a developer's own
        # tools on the same machine, and it holds for Chrome and Firefox,
        # which treat `http://localhost` as a secure context for cookies,
        # and not for Safari, which drops a Secure cookie there.
        for entry in self.extra_origins:
            if (parts := origin_parts(entry)) and parts[0] == "http":
                raise ConfigError(
                    f"--allow-origin {entry!r} is plain http and --tls-cert is set: the "
                    f"session cookie is Secure with TLS on and would never be sent back "
                    f"on that origin. Give the origin as https, or drop --tls-cert"
                )

    def _check_gateway_mac(self) -> None:
        """Six octets in any of the usual spellings, stored in one."""
        if self.expect_gateway_mac is None:
            return
        mac = normalise_mac(self.expect_gateway_mac)
        if mac is None:
            raise ConfigError(
                f"--expect-gateway-mac {self.expect_gateway_mac!r} is not a MAC address: "
                f"six pairs of hex digits, like aa:bb:cc:dd:ee:ff"
            )
        object.__setattr__(self, "expect_gateway_mac", mac)

    def _check_resolved_agent_binary(self) -> None:
        """The one property `resolved_agent_binary` must have: only preflight
        sets it, from a `shutil.which` lookup that is required to answer with
        an absolute path or nothing (#298). A relative value here would mean
        a second, less careful resolver wrote it, and spawning it would put
        the bug this field exists to remove right back in argv[0]."""
        if self.resolved_agent_binary is None:
            return
        if not Path(self.resolved_agent_binary).is_absolute():
            raise ConfigError(
                f"resolved_agent_binary {self.resolved_agent_binary!r} is not "
                "absolute: only cli.preflight's own lookup may set this field"
            )

    def _check_numbers(self) -> None:
        if not (1 <= self.port <= 65535):
            raise ConfigError(f"port out of range: {self.port}")
        self.check_stop_timeout(self.stop_timeout)
        object.__setattr__(self, "stop_prompt", self.check_stop_prompt(self.stop_prompt))
        self.check_stop_prompt_timeout(self.stop_prompt_timeout)
        self.check_stop_policy(self.stop_policy)
        for name in ("hard_floor_mb", "soft_floor_mb", "session_mb"):
            value = getattr(self, name)
            if value < 0:
                raise ConfigError(f"{name} must not be negative: {value}")
        if self.soft_floor_mb < self.hard_floor_mb:
            # The soft floor is the "ask first" threshold and the hard floor is
            # the refusal. Inverted, the confirmation gate can never fire and
            # the guard silently loses a step.
            raise ConfigError(
                f"soft floor {self.soft_floor_mb} is below hard floor "
                f"{self.hard_floor_mb}, which makes the confirmation gate unreachable"
            )

    @staticmethod
    def check_stop_timeout(seconds: float) -> None:
        """The one validator for the wait, callable without a Config (#267):
        `Preferences.apply` used to rebuild the whole dataclass to reach it,
        which re-ran every check including a file read."""
        if seconds <= 0:
            raise ConfigError(f"stop timeout must be positive: {seconds}")
        if seconds > MAX_STOP_TIMEOUT_S:
            # #265. A wait past an hour is not one anybody is watching, and
            # the engine held a `stopping` marker for it; the page polls in
            # 700 ms ticks against a deadline, so the browser timer overflow
            # the ticket first blamed is not what it does (review, round 1).
            raise ConfigError(
                f"stop timeout must be at most {MAX_STOP_TIMEOUT_S} seconds: {seconds}"
            )

    @staticmethod
    def check_stop_prompt(prompt: str | None) -> str | None:
        """The one validator for the wrap up prompt, returning its stored form.

        Stripped, and empty means none: a settings form that is cleared sends
        `""`, and a prompt of nothing would type `Enter` into an empty box.
        """
        if prompt is None:
            return None
        prompt = prompt.strip()
        if not prompt:
            return None
        if len(prompt) > STOP_PROMPT_MAX:
            raise ConfigError(
                f"stop prompt must be at most {STOP_PROMPT_MAX} characters: {len(prompt)}"
            )
        if not prompt.isprintable():
            # Never echoed back: a refusal is logged, and what an operator
            # typed as an instruction to their agent is theirs.
            raise ConfigError(
                "stop prompt must be one line of printable text: it is typed "
                "into the agent's box, where a newline sends and a control "
                "character is a key"
            )
        return prompt

    @staticmethod
    def check_stop_policy(policy: str) -> None:
        if policy not in STOP_POLICIES:
            raise ConfigError(
                f"stop policy must be one of {', '.join(STOP_POLICIES)}: {policy!r}"
            )

    @staticmethod
    def check_stop_prompt_timeout(seconds: float) -> None:
        if not (STOP_PROMPT_TIMEOUT_MIN <= seconds <= MAX_STOP_TIMEOUT_S):
            raise ConfigError(
                f"stop prompt timeout must be between {STOP_PROMPT_TIMEOUT_MIN} "
                f"and {MAX_STOP_TIMEOUT_S} seconds: {seconds}"
            )

    def _check_bind_host(self) -> None:
        """The bind address goes through the same door as everything else.

        It used to skip this entirely, so `--host box.lan:8787` was accepted,
        landed in the allowlist verbatim where it could never match a Host
        header, and produced `http://[box.lan:8787]:8787` as an allowed origin
        because the port's colon misfired the IPv6 bracketing.
        """
        if self.host.strip() == "*":
            # `*` is a spelling of "any host" for an ALLOWLIST, and
            # is_wildcard_host counts it as one. It is not an address, and the
            # CLI hands this field straight to uvicorn, where it dies at bind
            # time with a message about getaddrinfo.
            raise ConfigError(
                "'*' is not an address to bind to: use 0.0.0.0 for every IPv4 "
                "interface, or :: for every interface"
            )
        if is_wildcard_host(self.host):
            return
        if not is_valid_host(self.host):
            raise ConfigError(
                f"not a bare host to bind to: {self.host!r}. Give the host on its "
                "own, with no port, scheme or path; the port is --port"
            )
        # #395. uvicorn's socket is IPv6 only (asyncio sets IPV6_V6ONLY), and
        # binding a mapped address on one is EINVAL: a startup traceback.
        # Not `contextlib.suppress(ValueError)` round the raise: ConfigError
        # is a ValueError, and the refusal would be suppressed with it.
        try:
            mapped = ipaddress.IPv6Address(self.host).ipv4_mapped
        except ValueError:
            mapped = None
        if mapped is not None:
            raise ConfigError(
                f"{self.host!r} is an IPv4 mapped address, which cannot be "
                f"bound here: give {mapped} instead"
            )

    def _check_extra_hosts(self) -> None:
        for entry in self.extra_hosts:
            if is_wildcard_host(entry) or entry.strip().startswith("*"):
                raise ConfigError(
                    "a wildcard allowed host defeats the point of the allowlist; "
                    "name the hosts explicitly"
                )
            if not is_valid_host(entry):
                raise ConfigError(
                    f"not a bare hostname: {entry!r}. Give the host on its own, with "
                    "no port, scheme or path, because the Host header is compared "
                    "with the port already stripped"
                )

    def _check_self_project(self) -> None:
        """A protection that silently does not apply is worse than none.

        `protected` is plain string equality, so a value that can never match
        disables the lock with nothing said anywhere: the operator believes the
        session hosting Hitchrail cannot be stopped, and its stop control
        behaves like any other. There is no undo, and it takes the interface
        down with it.

        Shape AND existence, because shape alone leaves the likeliest mistakes
        in place. `./hitchrail` and `hitchrail/` are refused by shape;
        `Hitchrail` and `hitchrai` are well shaped and still never match, and a
        capital letter and a typo are exactly what a person gets wrong.

        Existence costs a filesystem read at construction, which this class
        otherwise avoids. The argument for paying it: this flag cannot be
        satisfied by a folder that is not there, because it names the project
        Hitchrail runs in. If it is absent, the flag was meaningless whatever
        we do, and refusing says so where accepting hides it.

        Reached through `projectnames`, not `discovery`, so the rule is the one
        the rest of the project uses and the dependency stays one way, exactly
        as `config` reaches for `hostnames`. Past `explain_name` a name holds
        no separator and no leading dot, so `root / name` is a direct child by
        construction.
        """
        if self.self_project is None:
            return
        # #119: it names a folder in a specific root, so it is a qualified
        # identifier. A bare name would be ambiguous exactly where being wrong
        # is worst, which is the one project that must never be stopped.
        try:
            label, name = split_identifier(self.self_project)
        except RootError as exc:
            raise ConfigError(f"--self-project {self.self_project!r}: {exc}") from exc
        reason = explain_name(name)
        if reason is not None:
            raise ConfigError(
                f"--self-project {self.self_project!r} is not a project name: {reason}"
            )
        matches = [r for r in self.roots if r.label == label]
        if not matches:
            raise ConfigError(
                f"--self-project {self.self_project!r} names root {label!r}, "
                "which is not configured"
            )
        if not (matches[0].path / name).is_dir():
            raise ConfigError(
                f"--self-project {self.self_project!r} is not a folder in "
                f"{matches[0].path}. The protection is a name comparison, so a "
                "name that is not there never matches and the session hosting "
                "Hitchrail would be stoppable with nothing to say so"
            )

    def _check_extra_origins(self) -> None:
        """An origin is a scheme, a host and a port, and nothing else.

        Configured rather than guessed, because a TLS terminating proxy's
        origin cannot be derived from our own bind: the scheme is the proxy's,
        the port is the proxy's, and only the operator knows either.
        """
        for entry in self.extra_origins:
            if "*" in entry:
                raise ConfigError(
                    f"a wildcard origin defeats the point of the check: {entry!r}"
                )
            try:
                parts = split_origin(entry)
            except ValueError as exc:
                # urlsplit validates bracketed netlocs itself and raises before
                # any refusal in this function runs, so `http://[::1].` came
                # out as a bare `Invalid IPv6 URL` rather than a ConfigError
                # naming the entry. The port is already wrapped below for the
                # same class of deferred failure; this is the other half.
                raise ConfigError(
                    f"not an origin: {entry!r}. Give scheme://host[:port], "
                    "for example https://box.lan:8443"
                ) from exc
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                raise ConfigError(
                    f"not an origin: {entry!r}. Give scheme://host[:port], "
                    "for example https://box.lan:8443"
                )
            # `username` alone is not enough: for `http://:pass@box.lan`,
            # urlsplit gives username='' which is falsy, and the entry was
            # accepted and then could never match anything.
            if parts.path or parts.query or parts.fragment or parts.username or parts.password:
                raise ConfigError(
                    f"an origin carries no path, query, fragment or userinfo: {entry!r}"
                )
            if parts.netloc.endswith(":"):
                # urlsplit reads `http://box.lan:` as port None rather than an
                # error, so it was accepted and then could never match: a
                # browser sends `http://box.lan`, never a bare trailing colon.
                #
                # Checked on the netloc, not the whole string. An earlier
                # version stripped a trailing `]` first, which made every IPv6
                # literal ending in `::` look like an empty port and refused
                # `http://[2001:db8::]` with a message about something the
                # operator never wrote.
                raise ConfigError(f"origin has an empty port: {entry!r}")
            try:
                port = parts.port
            except ValueError as exc:
                # urlsplit defers parsing the port until it is read, so a
                # non numeric one only surfaces here.
                raise ConfigError(f"not a valid port in origin {entry!r}") from exc
            if port is not None and not (1 <= port <= 65535):
                raise ConfigError(f"port out of range in origin {entry!r}")
            if not is_valid_host(parts.hostname):
                raise ConfigError(f"not a valid host in origin {entry!r}")

    @property
    def is_loopback(self) -> bool:
        return is_loopback_host(self.host)

    @property
    def allowed_hosts(self) -> tuple[str, ...]:
        """Hosts the server will answer to. Never contains a wildcard."""
        return self._allowed_hosts

    @property
    def allowed_origins(self) -> frozenset[str]:
        """Exact origins the browser may claim on a mutating request."""
        return self._allowed_origins

    def _resolve_allowed_hosts(self) -> tuple[str, ...]:
        """One canonical form per host, whatever door it came in by.

        `::1` appears once, bare. It used to appear twice, bare and bracketed,
        which was a workaround for a matcher that could not strip brackets. The
        matcher normalises now, so two spellings of one host would only be a
        thing that can disagree with itself.
        """
        hosts = ["localhost", "127.0.0.1", "::1"]

        if is_wildcard_host(self.host):
            # We are listening on every interface, so the bind string cannot
            # tell us what the phone will type. Ask the machine.
            resolve = self.resolver or local_addresses
            # A reading we could not take degrades to loopback only, which is
            # still a working allowlist. Never widen on a failed lookup.
            with contextlib.suppress(OSError, UnicodeError):
                hosts.extend(resolve())
        else:
            hosts.append(self.host)

        hosts.extend(self.extra_hosts)
        # The resolver is an external surface, so its output is filtered on the
        # way out too: a wildcard or an unparseable name from it must never
        # reach the allowlist just because it arrived from the operating system.
        normalised = (normalise_host(h) for h in hosts)
        return tuple(
            dict.fromkeys(
                h for h in normalised if h and not is_wildcard_host(h) and is_valid_host(h)
            )
        )

    def _derive_allowed_origins(self, hosts: tuple[str, ...]) -> frozenset[str]:
        """Exactly the origins we can know, plus exactly the ones configured.

        We know our own bind: our scheme, the hosts we answer to, our port.
        That is derived.

        Everything else is configured, and that is the change. An earlier
        version guessed `https://{host}` for every allowed host, which made any
        HTTPS service on port 443 of the same machine a same origin caller
        against an API equivalent to a shell. The module's own argument for
        refusing `http://{host}` is that port 80 is a port like any other, and
        that applies to 443 unchanged.

        A TLS terminating reverse proxy is the case the guess was for, and it
        is precisely the case we cannot derive: the scheme is the proxy's, the
        port is the proxy's, and only the operator knows either. So it is
        `extra_origins`, and the README says so.

        **What we can know excludes an origin the cookie cannot work on
        (#391, decided 2026-10-07).** A loopback bind behind https origins
        sets a `Secure` cookie, and a browser on `http://box.lan:8787`
        discards it, so deriving that origin for a declared `--allow-host`
        accepted a grant and then refused every request after it with a
        correct token, forever. Two alternatives were declined: keeping it
        (the loop above), and dropping `Secure` for a request that arrived
        on it, which brings back the per request cookie rule #269 decided
        against. Withheld, the grant meets the origin refusal, which names
        the origin, and the startup block says which ones and how to get
        them back: `--allow-origin http://box.lan:8787` given explicitly,
        which also turns `Secure` off, because the cookie rule reads it.
        """
        withheld = set(self._withheld_among(hosts))
        origins: set[str] = set()
        for host in hosts:
            if host in withheld:
                continue
            # `self.scheme`, not "http": with TLS on, a browser sends
            # `https://host:port`, and deriving `http` here refused every
            # mutating request with a 403 blaming the origin check. That is
            # premortem 1 of the Phase 14 plan, and the hermetic test for it
            # is parametrised over both schemes.
            origins.update(origin_forms(self.scheme, host, self.port))
        for entry in self.extra_origins:
            parts = split_origin(entry)
            assert parts.hostname is not None  # validated in _check_extra_origins
            # normalise_host, not parts.hostname raw: urlsplit lowercases but
            # keeps a trailing root dot, so `--allow-origin https://box.lan.`
            # would be stored in a spelling no browser sends.
            origins.update(
                origin_forms(parts.scheme, normalise_host(parts.hostname), parts.port)
            )
        return frozenset(origins)
