# Hitchrail: technical guidelines

These are binding for all code in this repository, from the first commit.
Where a rule is enforced by tooling, the tooling is named. A rule that cannot
be enforced is stated as a review obligation instead.

## 1. Verify, do not recall

Any decision that is version dependent, security sensitive, or costly to get
wrong is researched against primary sources before it is made. Not recalled.

- Prefer official documentation, release notes, advisories and the package
  index over blog posts, answers and memory.
- Confirm that guidance applies to the version this project actually pins, not
  to whatever version the source was written against.
- Record the check: when a decision rests on a source, cite it in the pull
  request or in a comment next to the code.

This is not ceremony. Starlette went stable at 1.0 in March 2026 and removed
`on_startup`, `on_shutdown`, `add_event_handler()` and the `@app.route()`
decorator. Most examples in circulation, and most recollection, are written
against the 0.4x API and are simply wrong. The same trap exists for every fast
moving dependency here.

Security decisions never rest on memory. See section 5.

## 2. Reuse before invention

Use what exists: the project's own helpers first, then a maintained library,
then new code. Reinventing a solved problem is a defect, not diligence.

The counterweight matters just as much: do not add abstraction for its own
sake. An interface with one implementation and no second one in view is
overhead. Prefer a direct call, and introduce the seam when the second case
actually arrives.

Worked example, both halves at once. Server Sent Events are trivial to emit and
awkward to operate: ping keepalive, client disconnect detection and generator
shutdown are where hand rolled implementations fail. So `sse-starlette` is a
dependency rather than fifty lines of our own. In the other direction, there is
no `SessionBackend` abstract base class, because there is exactly one backend
and inventing a plugin point for it would be complexity with no payer.

## 3. Modules and boundaries

Every module answers three questions on its own: what does it do, how is it
used, and what does it depend on.

- `discovery` scans the root and creates folders. It knows nothing about tmux.
- `engine` derives state and starts and stops sessions. It knows nothing about
  HTTP and must not import Starlette.
- `claude_ipc` is the only package that knows Claude Code internals (one
  module per seam since #368, imported only through the package): how an
  agent is launched, stopped, found and linked to, and since #124 how its
  plugins are updated. The last makes it run subprocesses of its own.
- `agy_ipc` is the same quarantine for Antigravity (#294). Since #290 every
  agent is one such package, `<name>_ipc/`, and the engine reaches each only
  through the `Agent` protocol in `agent.py`, never by importing a submodule.
- `ram` reads memory and decides the guard. Pure, given its inputs.
- `server` is Starlette and routing. It orchestrates; it holds no logic worth
  testing separately.

The `engine` to `server` direction is enforced by an import-linter contract in
CI. Import boundaries defended only by good intentions do not survive.

### 3.1 Adding an agent package

An agent is a code change and a release, never a config file entry: the file
picks one of the packages below by name, and that closed set is the security
property (`agents.py` says why). A new one takes these steps, and each guard
named fails until it is done:

1. **A package `src/hitchrail/<name>_ipc/`** with an adapter class that
   satisfies `agent.Agent`: `package`, `marker`, `answer_keys`,
   `has_plugins`, the launch argv, whether an argv an operator's launcher
   produced is this agent on a given project (`runs_project`), trust, the
   session link, the stop and wrap up keys, answers and the screen reads. Implement only what was SEEN on the
   agent's screen, with the captured bytes quoted on the ticket; anything
   else answers as unknown (`None`, or an empty key set), because a guessed
   screen types into a person's draft. `agy_ipc/` is the smallest example.
2. **The marker and the argv tail are unique per agent.** Derivation tells
   two agents apart by command line alone, so the tail after the binary must
   name the project and carry nothing another agent's argv could.
   `test_a_pane_holding_agy_under_a_claude_root_is_agys` is the case that
   bit: both agents took `--remote-control`.
3. **Register the name** in `agentconfig.PACKAGE_NAMES` and `agents.PACKAGES`;
   a test holds the two sets equal.
4. **Add the package to `AGENT_PACKAGES` in `tests/support.py`.** The
   quarantine guards (nothing else types into a pane, nothing else names an
   agent's vocabulary, nobody imports past a package into a submodule) treat
   every listed package as inside, and every other module as outside.
5. **Add it to the import-linter contract** in `pyproject.toml`, as an engine
   layer module.
6. **A stand in for each tier:** a fake for the hermetic tests, and a script
   drawing the agent's captured screen in `test_live_tmux_agents.py` and the
   e2e harness's `agy_roots`, so a root of each agent runs in one test.
7. **No vendor name enters the operator or API contract.** The operator's
   identifier is what the page and the API show; `package` is the only place
   the agent's own name appears. `test_no_vendor_name_is_in_the_operator_contract`
   holds the flags to it.

When a file grows past roughly 400 lines, treat it as a signal that it is doing
more than one thing, and split along the seam that is already there.

## 4. Style and tooling

| Concern | Tool | Enforced |
|---|---|---|
| Lint | ruff | CI, blocking |
| Format | ruff format | CI, blocking |
| Types | mypy, strict | CI, blocking |
| Tests | pytest | CI, blocking |
| Boundaries | import-linter | CI, blocking |

**The repository root stays lean.** Anything that can live in a subdirectory
does. Every tool that can be configured from `pyproject.toml` is configured
there and not in its own dotfile: ruff, mypy and pytest read it natively, and
Import Linter reads a `[tool.importlinter]` section. A new tool that insists on
its own root level config file needs a reason before it is adopted.

- Full type annotations on everything public. `Any` needs a comment explaining
  why it is unavoidable.
- Docstrings state why, not what. The signature already says what.
- Comments earn their place by carrying information the code cannot: a
  workaround, a footgun, a decision that looks wrong and is not. A comment that
  restates the line above it is deleted.
- When a later change reverses an earlier decision, write the reason into the
  code. Otherwise the next reader relitigates it.

## 5. Security rules

Hitchrail spawns `claude --dangerously-skip-permissions`, or the command the
config file gives a project (`projectcommands.py`). Anyone who can drive its
API can run arbitrary code as the user who started it. Every rule below is
non negotiable and each has a test that asserts the refusal.

1. **No shell.** Subprocess calls take an argument list. `shell=True` is
   forbidden, with no exceptions.
2. **Host allowlist always on**, applied to every route including the event
   stream. This is DNS rebinding defence, and it is the exact hole that
   produced CVE-2026-32632 in Glances, a tool of the same shape.

   Implemented by `security.HostAllowlistMiddleware`, **not** by Starlette's
   `TrustedHostMiddleware`, which the design originally named. That one does
   `host.split(":")[0]`, so every IPv6 literal becomes `"["` and
   `http://[::1]:8787/` is refused whatever the allowlist holds; and its
   `www_redirect` default answers an unrecognised host with a redirect built
   from that same untrusted header. Ten lines of our own, argued against
   section 2 in `docs/superpowers/plans/2026-08-25-hitchrail-phase-2-security.md`
   and recorded in `docs/roadmap.md`.
3. **Origin checked on every mutating request.** This is the CSRF control for a
   same origin JSON API.
4. **A token is mandatory for any non loopback bind.** The server refuses to
   start without one. A README warning is not a mitigation. Compare tokens in
   constant time.
5. **The root is a hard boundary.** Resolve every path and confirm it is a
   direct child of a configured root before spawning anything or creating
   anything. Validate names against an allowlist pattern, never a denylist.
   A root is configured by a person with filesystem access, on the command
   line or in the config file, and by nothing else: no route accepts a path,
   and a request may only choose among the roots already configured.
6. **Never a bare `tmux kill-server`,** and never kill a session Hitchrail did not
   create. Scope every tmux invocation explicitly.
7. **Report refusals honestly.** A guard that fails open, or an error rendered
   as a success, is worse than no guard. If Hitchrail cannot determine a session's
   state, it says so rather than guessing.
8. **A secret in a URL is a secret in the log.** Redirecting it out of the
   address bar hides it from the browser and from nothing else. uvicorn builds
   its access line after the application returns, from the same scope dict the
   application was handed, so `?token=` was written to the server's log in
   cleartext on every grant until `security.TokenMiddleware` started clearing
   `scope["query_string"]` once the token is spent. Anything that carries a
   secret in a request target has to be followed all the way to where the
   server writes that target down.

   And note how far the rule reaches. Scrubbing our own log could never be
   sufficient while the secret was in the URL at all, because a reverse proxy,
   the `Referer` header and browser history sync each write that URL down
   somewhere we do not control. #21 ended it by moving the grant into a URL
   fragment, which no server ever receives: `hitchrail` now prints
   `/grant#token=`, and `GET /grant` serves a page whose only job is to read
   the fragment in the browser and POST it. The `?token=` form was kept so an
   already saved link would not break, and #115 deleted it before the first
   release rather than before 1.0.

   **The timing changed because the premise did.** "An already saved link"
   assumes something was published. Nothing had been: no tags, no release, and
   nothing had generated a query link since `banner()` moved to
   `/grant#token=`. The carrier was accept only, protecting compatibility with
   a version that never existed, and the window in which deleting it was free
   closed at the first release. Deleting it took `_scrub_grant_param` with it,
   and with that the whole class of "the token reaches the access log", plus a
   documented dependency on where uvicorn emits its access line.

   Read the whole arc rather than the ending. #20 cleared the token from our
   own access line, which was real and was not the fix; the guidelines said so
   at the time, naming the successor rather than calling the mitigation done.
   When a mitigation only narrows an exposure, say which one ends it, and
   write the ending down when it lands.

   The suite could not see this on its own: the live socket fixture ran at
   `log_level="warning"`, so the component under test was silenced by the test
   that was meant to observe it. A tier that quiets its subject proves less
   than it appears to.

9. **The token and pane content never enter a log line, at any level,**
   and every value that arrived in a request is escaped through
   `logs.shown` before it does (#167). The journal is persistent and read in
   a terminal: a token there is a token anyone in `systemd-journal` can use, a
   pane is whatever an agent printed while reading private code, and a
   control character from a forged `Host` is an escape sequence aimed at
   whoever reads the journal. A refusal names its code and whether a
   credential was offered, never what was offered, since a wrong token one
   character off is a token. `Config.token` is out of the dataclass `repr`
   for the same reason. There is no `trace` level: uvicorn's logs whole ASGI
   scopes, headers included.

## 6. Dependencies

The runtime budget is three: `starlette`, `uvicorn`, `sse-starlette`. A fourth
requires a written justification in the pull request that answers: what does it
do that we would otherwise write, how much of it do we use, who maintains it,
and what is the cost of removing it later.

Every dependency is audit surface for a tool with this blast radius. Development
dependencies are held to a lower bar, but the same question is still asked.

The frontend has no build step. Vanilla JavaScript and CSS, served as static
files. A `node_modules` tree would be larger than the auditable part of this
project, which defeats the point of it being auditable.

## 7. Testing

Every implementation includes automated test coverage appropriate to what it
changed. This is part of the work, not a follow up ticket.

### 7.1 The standard

Before writing tests, read how this project already tests the area you are
touching and follow that pattern. Do not introduce a second style alongside an
established one.

Then cover, for the behaviour you added or changed:

- the primary success path
- the edge cases the behaviour actually has
- the failure and error conditions, including every refusal
- the regression itself, when the change is a bug fix

Add or update whichever kind of test fits: unit, integration, end to end,
component. The type is chosen to suit the behaviour, not to suit convenience.

### 7.2 Done means run, not written

Work is not complete because the code type checks and the existing suite still
passes. Those say nothing about the behaviour just added.

Complete means: the relevant suites have been run, output inspected, failures
and regressions introduced by the change have been fixed, and the new behaviour
is protected by a test that would fail if the change were reverted. If a quality
gate exists, the change satisfies it.

Claiming completion without having run the tests is the single failure mode this
section exists to prevent.

### 7.3 Prove it in the running application

Where it is practical, verify behaviour through the actual runtime rather than
through unit tests and type checking alone. Unit tests confirm that a function
does what its author believed; they cannot confirm that the assembled
application does anything at all.

For this project that means an end to end tier: the real server, launched the
way a user launches it, against a temporary root and a fake `claude` shim,
driven through a browser. Use it for anything a unit test structurally cannot
see, including the SSE stream reconnecting, the stop escalation arriving in the
state the user is really in, the layout holding at a phone viewport, and the
host allowlist rejecting a forged `Host` on a live socket.

### 7.4 The tiers, and what each one can prove

Five tiers, and each exists because the one below it structurally cannot make
the claim. Four carry a marker so they can be selected or excluded; the unit
tier is what is left when none of them is.

| Tier | Marker | Touches | Can prove |
|---|---|---|---|
| Unit | none | nothing outside the process | a function does what its author believed |
| Integration | `integration` | the real Starlette app through `httpx.ASGITransport` | routing, middleware order, status codes, error bodies |
| Live socket | `live` | 127.0.0.1 on an ephemeral port | the DEPLOYED server refuses something |
| Live tmux | `live_tmux` | a real tmux on a private socket | our beliefs about an external tool are true |
| Browser | `e2e` | a real browser, a real server, a real tmux, a fake agent | what only a person at a screen can see |

The integration tier gained its marker in #37, at the start of Phase 5 and
before the tier tripled in size. Until then it was told apart from unit only by
whether a file imported `ASGITransport`, so a test that stopped reaching for
one silently changed tier.

The tiers **partition** the suite: every test is in exactly one, and
`tests/test_tiers.py` asserts both halves of that. A test carrying two tier
markers is in neither, because `-m "not integration"` excludes it from a live
run while `-m live` pulls it into one, so which tier it is depends on how you
ask. A test that drives a real app and declares nothing lands in the unit tier,
and the tier people run in a tight loop quietly stops being fast.

**The browser tier arrived with the interface**, as #38, and it is the only
tier that can see a sequence over time, a measured height or a viewport. It
drives a real server and a real tmux on a private socket, against a FAKE agent:
a test that starts a real Claude costs money, needs credentials, and cannot run
in CI.

It uses Playwright's ASYNC API. The sync one refuses to run inside an asyncio
event loop, and this project sets `asyncio_mode = "auto"`, so a sync browser
test poisons every async test in the same session: the symptom was 150 failures
and 50 errors in unrelated files, each of which passed perfectly on its own.

`httpx.ASGITransport` cannot stream, so the SSE route belongs in `live` rather
than here or in `integration`: the transport awaits the app to completion, and
an endless generator hangs it rather than failing.

The distinction that matters most is the bottom two rows. A fake encodes the
same belief the code does, so a test built on one proves the implementation
matches the intention and can never falsify the intention. Every tmux test in
the hermetic tier asserted the argv the adapter sent; all of them passed while
nobody had checked that `list-panes` without a trailing colon returns a
sibling's pane. Assume this gap exists wherever a fake stands in for an
external tool, and close it with a live tier rather than more fakes.

### 7.5 Coverage, and what it does not tell you

Coverage is measured on every CI run, branch coverage included, and reported
rather than gated. The reason is in 7.6: a percentage is satisfied by executing
lines without asserting on them.

What the number is good for is finding a REFUSAL nobody exercised. Four of the
first eight uncovered statements in this project were `raise` or an early
`return ""`, which is exactly the shape section 5's "test the refusals" rule
cares about. Read the missing lines; do not read the percentage.

What it is not good for is confidence. Three defects in this project shipped
green at 98% branch coverage, and every one was the precise failure the code
under test existed to prevent:

- `sanitize` was not injective, so two folders shared one tmux session.
- The deduplication tie break renamed a running project when a link appeared.
- A teardown assertion ran after its socket was deleted and could not fail.

Coverage saw all three as covered, because the lines ran. The tools that catch
this class are property based tests, which assert an invariant rather than
examples, and mutation testing, which measures whether the assertions would
notice a changed line at all. Property based tests are adopted: `tests/test_properties.py` expresses the
invariants with `hypothesis`, under a derandomized profile so a green run is
reproducible. **Every property there is verified to FAIL against a
deliberately broken implementation**, and that check is not ceremony: two of
the first four passed against broken code and had to be reformulated. One
compared two independently generated strings, which almost never draws a
colliding pair, and one asserted three things about host normalisation that a
one sided strip satisfies. A property that cannot fail is the same trap as a
teardown assertion that runs after its socket is deleted.

Mutation testing is adopted too, scoped to the modules between a web page
and a shell and to nothing else. `source_paths` under `[tool.mutmut]` in
`pyproject.toml` is the authority and this paragraph does not repeat it: it
said "five" for a day after the set became seven, and then named seven
modules for weeks after it became eleven. Its own dependency group, so
`uv sync` does not pull it, and a plain `uv sync` afterwards removes it again:

```sh
uv sync --group mutation
uv run mutmut run          # minutes, not seconds, since 3.8 mutates dataclass methods
uv run mutmut results      # the survivors
uv run mutmut show <name>  # one survivor as a diff
```

**Reported, never gated, for the same reason coverage is not.** A mutation
score is satisfiable without improving anything. What the run is for is the
list of survivors, and survivors are READ rather than counted: each one names
an operator that was flipped while every test stayed green, which is one
assertion that is missing or too loose.

The first pass found real ones, and the worst was an open redirect. Changing
`path[1:2]` to `path[2:2]` in `_safe_redirect_path` makes that slice always
empty, so the guard collapses to `startswith("/")` and `//evil.example`
survives as a `Location`. There WAS a test for it, parametrised with a
`protocol-relative` case, and it could not fail: httpx resolves
`//evil.example` as a netloc against its base url, so the application received
`scope["path"] == "/"`. The case had never tested anything.

Two lessons from that pass are worth keeping:

- **Scope the tests as carefully as the modules.** A first run excluded
  `tests/test_api.py` and reported gaps in the suite that were really gaps in
  the selection.
- **The repo shape guards must be deselected.** mutmut writes every mutant of a
  module into one file, so under a run `security.py` is 20877 lines. Any test
  that reads the source is inspecting a tree nobody wrote, and the size cap
  guard fails on every mutant before one is scored.

### 7.6 Standing rules

- Tests are hermetic. No test touches a real tmux server, a real Claude
  process, the network, or the filesystem outside a temporary root.
- **Two documented exceptions, both marked so they can be deselected:**
  `tests/test_live_tmux.py`, which drives a real tmux on a private socket under
  the `live_tmux` marker and is described in 7.4, and the socket tier below.
- **`tests/test_live_socket.py`.** It binds 127.0.0.1
  on an ephemeral port, talks to itself, and shuts down, and it is marked
  `live` so it can be deselected. It exists because section 5 asks for a forged
  `Host` to be refused on a live socket, and an `ASGITransport` test cannot
  make that claim: it proves the middleware is configured, not that the
  deployed server refuses anything, because a real request arrives through
  uvicorn's HTTP parser rather than through a dictionary a test constructed.
  A reader of these guidelines alone would otherwise conclude the suite opens
  no socket at all.
- External surfaces are faked behind injectable seams: tmux, the process table,
  memory readings, and the Claude state directory.
- **The E2E tier drives a private tmux server on its own socket**, addressed as
  `tmux -S "$SOCK"` and invoked through `env -u TMUX`. A bare `tmux` honours
  `$TMUX` over `$TMUX_TMPDIR`, so a suite run from inside tmux would otherwise
  talk to the developer's real server. It creates only prefixed sessions, kills
  only what it created, and never the server.
- Test the refusals, not only the successes. A security control with only a
  happy path test is untested.
- Every workaround for a documented footgun gets a named regression test that
  fails if the workaround is removed. A workaround with no test is a bug
  waiting to be reintroduced by someone tidying up.
- New behaviour arrives with its test in the same commit.
- Coverage is measured and reported, but not enforced as a percentage. A
  percentage gate is satisfied by executing lines without asserting on them,
  which rewards exactly the wrong behaviour. The gate is review against 7.1.

## 8. Documentation

- The README states what Hitchrail does, how to run it, and its limitations,
  including the ones that are inconvenient to admit.
- A stated limitation is a feature of the documentation. Do not soften it.
- `docs/superpowers/specs/` holds design documents. They are not updated to
  match drift; when a design changes materially, a new dated document supersedes
  the old one and says so.
