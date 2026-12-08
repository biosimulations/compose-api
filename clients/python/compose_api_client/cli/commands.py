"""``compose-api``: the command line for compose-api (docs/plan-cli.md, step C).

Every API operation is claimed by exactly one command (``@claims``); ``tests/client/test_cli.py`` fails when the
spec has an operation no command claims, or a command claims one the spec lacks.

Exit codes (`ext.errors.ExitCode`, documented in docs/cli.md): 0 success; 1 the API or a job reported a failure;
2 usage; 3 sign-in required or the session expired; 4 forbidden; 5 network failure or rate limit; 6 configuration,
credential storage or protocol error; 7 a wait timed out; 130 cancelled.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import functools
import importlib.metadata
import importlib.resources
import inspect
import json
import math
import os
import stat
import sys
import time
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, TypeVar

import click
import httpx
import typer

from compose_api_client.cli.render import (
    Output,
    emit,
    err,
    event_line,
    lines,
    plain,
    printable,
    printable_lines,
    resolve,
    span_tree,
)
from compose_api_client.ext import (
    DEFAULT_URL,
    BadRequest,
    CliError,
    ComposeSession,
    EnvironmentToken,
    ExitCode,
    JobState,
)
from compose_api_client.ext.credentials import TOKEN_ENV_VAR
from compose_api_client.ext.errors import UsageError
from compose_api_client.ext.json_types import JsonValue
from compose_api_client.models import FavoriteKind, ImageStatus, SedmlRunResult, Verification, Visibility
from compose_api_client.types import Unset

if TYPE_CHECKING:  # annotations only: importing these at run time would load the [auth] extra for every command
    from compose_api_client.auth.models import SessionRecord
    from compose_api_client.cli.wiring import Wiring
    from compose_api_client.ext.credentials import TokenSource
    from compose_api_client.profiles import CliSettings

try:
    __version__ = importlib.metadata.version("compose-api-client")
except importlib.metadata.PackageNotFoundError:
    __version__ = "0.0.0"

PROG = "compose-api"
EXIT_JOB = int(ExitCode.FAILURE)
EXIT_USAGE = int(ExitCode.USAGE)
EXIT_AUTH = int(ExitCode.AUTH_REQUIRED)
EXIT_FORBIDDEN = int(ExitCode.FORBIDDEN)
EXIT_NETWORK = int(ExitCode.NETWORK)
EXIT_CONFIG = int(ExitCode.CONFIG)
EXIT_TIMEOUT = int(ExitCode.WAIT_TIMEOUT)
EXIT_API = int(ExitCode.FAILURE)
EXIT_NOT_FOUND = int(ExitCode.FAILURE)
EXIT_INTERRUPT = int(ExitCode.CANCELLED)

CLAIMS: dict[str, str] = {}  # operationId -> command
MAX_VALIDATION_LINES = 5  # an invalid document's violations shown, at most
F = TypeVar("F", bound=Callable[..., Any])


def claims(command: str, *operation_ids: str) -> Callable[[F], F]:
    """Record that ``command`` exercises ``operation_ids``."""

    def mark(fn: F) -> F:
        for op in operation_ids:
            if op in CLAIMS:
                raise RuntimeError(f"{op} is claimed by both {CLAIMS[op]!r} and {command!r}")
            CLAIMS[op] = command
        return fn

    return mark


@dataclass
class Settings:
    url: str = DEFAULT_URL
    profile: str | None = None
    timeout: float = 300.0
    output: Output = Output.AUTO
    token: str | None = None
    verbose: bool = False
    quiet: bool = False
    url_explicit: bool = False
    ephemeral_auth: bool = False  # sign in for this command only (--ephemeral-auth)
    method: str = "auto"  # how --ephemeral-auth signs in: auto, browser, url or device


def _note(message: str) -> None:
    err.print(f"compose-api: note: {message}", markup=False, highlight=False, soft_wrap=True)


def make_session(settings: Settings) -> ComposeSession:
    """The session every API command uses. Tests replace this to inject a transport.

    The API is the profile's (`--profile`), unless `--url` names it. `--ephemeral-auth` signs in now and keeps
    nothing; otherwise the credential is what `auth.signed_in_session` gives any program: `COMPOSE_API_TOKEN`, else the
    profile's stored session, else none, which the API allows, and none at all when `--url` names another API than the
    profile's. A stored session that exists but cannot be read is an error, never a silent anonymous call.
    """
    from compose_api_client import profiles
    from compose_api_client.auth.signed_in import signed_in_session
    from compose_api_client.cli import auth_commands  # its `Wiring` is what tests replace

    loaded = profiles.load_cli_settings(settings.profile).settings
    wiring = auth_commands.Wiring()
    url = settings.url if settings.url_explicit else None
    env_token = TOKEN_ENV_VAR in os.environ
    if settings.ephemeral_auth:
        if env_token:
            raise UsageError(f"--ephemeral-auth and {TOKEN_ENV_VAR} both supply credentials; use one of them")
        if url is not None and not loaded.matches_url(url):
            raise UsageError(
                f"--ephemeral-auth signs in to profile {loaded.profile!r} ({loaded.api_base_url}), and --url names"
                " another API; drop --url, or choose the matching --profile"
            )
        return ComposeSession(
            loaded.api_base_url,
            tokens=_ephemeral_tokens(loaded, settings, wiring),
            timeout=settings.timeout,
            ca_bundle=loaded.ca_bundle,
            transport=wiring.sync_api_transport,
        )
    session = signed_in_session(
        loaded,
        url=url,
        timeout=settings.timeout,
        open_store=wiring.store_factory,
        transport=wiring.sync_api_transport,
        auth0_transport=wiring.auth0_transport,
    )
    if env_token and isinstance(session.tokens, EnvironmentToken):
        _note(f"using {TOKEN_ENV_VAR} from the environment instead of a stored session")
    elif env_token:
        _note(
            f"--url does not match profile {loaded.profile!r} ({loaded.api_base_url}); calling anonymously"
            f" without {TOKEN_ENV_VAR}"
        )
    return session


def _ephemeral_tokens(profile: CliSettings, settings: Settings, wiring: Wiring) -> TokenSource:
    """Sign in for this one command and hold the session in memory only; nothing is stored or renewed."""
    from compose_api_client.auth.models import SignInMethod, SignInRequest
    from compose_api_client.auth.signin import ephemeral_session
    from compose_api_client.auth.sources import OneCommandSession
    from compose_api_client.cli.render import notify
    from compose_api_client.cli.wiring import run as run_network

    profile.require_client_id()
    request = SignInRequest(signup=False, provider=None, method=SignInMethod(settings.method), persistent=False)

    async def sign_in() -> SessionRecord:
        async with ephemeral_session(
            profile, request, notify=notify, launcher=wiring.browser(), transport=wiring.auth0_transport
        ) as record:
            return record

    return OneCommandSession(run_network(sign_in())).as_sync_source()


app = typer.Typer(
    name="compose-api",
    help="Drive compose-api: submit simulations, wait for them, fetch results, inspect the catalogue.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)
simulators_app = typer.Typer(help="Registered simulator versions.", no_args_is_help=True)
processes_app = typer.Typer(help="Registered process-bigraph processes.", no_args_is_help=True)
steps_app = typer.Typer(help="Registered process-bigraph steps.", no_args_is_help=True)
curated_app = typer.Typer(help="Run an SBML model with a curated simulator.", no_args_is_help=True)
app.add_typer(simulators_app, name="simulators")
app.add_typer(processes_app, name="processes")
app.add_typer(steps_app, name="steps")
app.add_typer(curated_app, name="curated")
datasets_app = typer.Typer(help="The files runs produced.", no_args_is_help=True)
app.add_typer(datasets_app, name="datasets")
simulations_app = typer.Typer(help="Find simulations and their ids.", no_args_is_help=True)
sedml_app = typer.Typer(help="Run SED-ML archives on several solvers and compare them.", no_args_is_help=True)
comparisons_app = typer.Typer(
    help="A SED-ML task's runs on several solvers, and how they compare.", no_args_is_help=True
)
app.add_typer(simulations_app, name="simulations")
environments_app = typer.Typer(
    help="The environments documents run in, and the process interfaces each provides.", no_args_is_help=True
)
app.add_typer(environments_app, name="environments")
app.add_typer(sedml_app, name="sedml")
app.add_typer(comparisons_app, name="comparisons")
biomodels_app = typer.Typer(help="EBI BioModels: search, describe, download, run.", no_args_is_help=True)
biosimulations_app = typer.Typer(
    help="biosimulations.org projects: search, describe, download, run.", no_args_is_help=True
)
app.add_typer(biomodels_app, name="biomodels")
app.add_typer(biosimulations_app, name="biosimulations")
suites_app = typer.Typer(help="Regression and reproducibility suites of SED-ML models.", no_args_is_help=True)
app.add_typer(suites_app, name="suites")
auth_app = typer.Typer(help="Sign up, sign in, check or end a session.", no_args_is_help=True)
app.add_typer(auth_app, name="auth")
config_app = typer.Typer(help="Inspect the CLI configuration.", no_args_is_help=True)
app.add_typer(config_app, name="config")
favorites_app = typer.Typer(
    help="Your stars on simulations, comparisons and suite runs (needs `compose-api auth login`).",
    no_args_is_help=True,
)
app.add_typer(favorites_app, name="favorites")

# Literal lists, so building the CLI does not import the auth package; tests/cli/test_commands.py keeps them in step.
#: The identity providers `auth signup` / `auth login` can start with (`compose_api_client.auth.models.Provider`).
PROVIDERS = click.Choice(["email", "google"])
#: How a sign-in reaches the person (`compose_api_client.auth.models.SignInMethod`).
METHODS = click.Choice(["auto", "browser", "url", "device"])
#: Who may read a run (`compose_api_client.models.Visibility`).
VISIBILITIES = click.Choice([v.value for v in Visibility])
#: What can be starred (`compose_api_client.models.FavoriteKind`).
FAVORITE_KINDS = click.Choice([k.value for k in FavoriteKind])


def _print_version(value: bool) -> None:
    """`--version`: this client's version. The `version` command asks the server for its own."""
    if value:
        print(f"{PROG} {__version__}")
        raise typer.Exit


@app.callback()
def root(
    ctx: typer.Context,
    url: Annotated[str | None, typer.Option(envvar="COMPOSE_API_URL", help="Service base URL.")] = None,
    profile: Annotated[
        str | None,
        typer.Option("--profile", envvar="COMPOSE_API_CLI_PROFILE", help="Profile to use (default: production)."),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option(
            envvar="COMPOSE_API_TIMEOUT",
            help="HTTP timeout, seconds (downloads use the full value; other requests cap at 60 s).",
        ),
    ] = 300.0,
    output: Annotated[
        Output,
        typer.Option("--output", "-o", envvar="COMPOSE_API_OUTPUT", help="auto: table on a terminal, else json."),
    ] = Output.AUTO,
    token_removed: Annotated[
        str | None,
        typer.Option("--token", hidden=True, help="Removed: use auth login or COMPOSE_API_TOKEN."),
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Log HTTP requests; tracebacks on errors.")] = False,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="No progress lines.")] = False,
    ephemeral_auth: Annotated[
        bool,
        typer.Option(
            "--ephemeral-auth",
            help="Sign in for this command only, keeping credentials in memory (for hosts without a credential store).",
        ),
    ] = False,
    method: Annotated[
        str,
        typer.Option(
            "--method",
            click_type=METHODS,
            help="How --ephemeral-auth signs in: auto (device over SSH, else browser), browser, url or device.",
        ),
    ] = "auto",
    version: Annotated[
        bool,
        typer.Option(
            "--version", is_eager=True, callback=_print_version, help="Print this program's version and exit."
        ),
    ] = False,
) -> None:
    if token_removed is not None:  # never echo the value: it is a bearer typed onto a command line
        err.print(
            "compose-api: error: --token is no longer supported; use `compose-api auth login`, or set"
            f" {TOKEN_ENV_VAR} for automation",
            markup=False,
            highlight=False,
            soft_wrap=True,
        )
        raise typer.Exit(EXIT_USAGE)
    # Given at all, even as `--method auto`: only --ephemeral-auth reads it.
    if ctx.get_parameter_source("method") not in (None, click.core.ParameterSource.DEFAULT) and not ephemeral_auth:
        raise click.UsageError("--method chooses how --ephemeral-auth signs in, so it needs --ephemeral-auth")
    ctx.obj = Settings(
        url=url if url is not None else DEFAULT_URL,
        profile=profile,
        timeout=timeout,
        output=output,
        verbose=verbose,
        quiet=quiet,
        url_explicit=url is not None,
        ephemeral_auth=ephemeral_auth,
        method=method,
    )
    if verbose:
        import logging

        logging.basicConfig(level=logging.INFO, format="%(message)s")
        logging.getLogger("httpx").setLevel(logging.INFO)


def _settings(ctx: click.Context) -> Settings:
    obj = ctx.find_root().obj
    return obj if isinstance(obj, Settings) else Settings()


def _emit_envelope(enabled: bool, category: str, message: str, code: int) -> int:
    if enabled:
        print(json.dumps({"error": {"category": category, "message": message, "exit_code": int(code)}}))
    return int(code)


def _validation_lines(e: BadRequest) -> list[str]:
    """What the API said was wrong with the request, escaped and capped: its own message (`api_message`: the string
    `detail` most of its 400s answer, e.g. an unsupported file type), or an invalid document's message and violations
    (`{"message", "violations"}`, as the registry check answers). Other text in an answer is never shown."""
    if e.api_message is not None:
        return [printable(e.api_message)]
    if not isinstance(e.detail, dict):
        return []
    lines = [str(e.detail["message"])] if isinstance(e.detail.get("message"), str) else []
    for violation in e.violations[:MAX_VALIDATION_LINES]:
        lines.append(violation if isinstance(violation, str) else json.dumps(violation, default=str))
    return [printable(line) for line in lines]


def _report(e: BaseException, settings: Settings, *, emit_envelope: bool = False) -> int | None:
    """Print ``e`` to stderr and return its exit code; ``None`` for an exception the CLI does not own."""
    if isinstance(e, KeyboardInterrupt):
        err.print(f"{PROG}: cancelled", markup=False, highlight=False, soft_wrap=True)
        return _emit_envelope(emit_envelope, "cancelled", "cancelled", EXIT_INTERRUPT)
    if isinstance(e, CliError):  # every error this program owns, API failures and wait timeouts included
        err.print(f"{PROG}: error: {printable_lines(e.message)}", markup=False, highlight=False, soft_wrap=True)
        if isinstance(e, BadRequest):
            for line in _validation_lines(e):
                err.print(f"  - {line}", markup=False, highlight=False, soft_wrap=True)
        return _emit_envelope(emit_envelope, e.category, e.message, int(e.exit_code))
    if isinstance(e, httpx.HTTPError):
        msg = f"cannot reach {settings.url}: {e}"
        err.print(f"[red]cannot reach {printable(settings.url)}[/]: {printable_lines(str(e))}", highlight=False)
        return _emit_envelope(emit_envelope, "network", msg, EXIT_NETWORK)
    if isinstance(e, (FileNotFoundError, IsADirectoryError)):
        err.print(f"[red]{printable_lines(str(e))}[/]", highlight=False)
        return _emit_envelope(emit_envelope, "usage", str(e), EXIT_USAGE)
    return None


#: ``--json`` on every command: the same as ``--output json`` before the command name.
JSON_OPTION = inspect.Parameter(
    "json_output",
    inspect.Parameter.KEYWORD_ONLY,
    default=False,
    annotation=Annotated[bool, typer.Option("--json", help="Print JSON (the same as --output json).")],
)
#: The same option, accepted but left out of the help (``handled_hidden_json``).
HIDDEN_JSON_OPTION = JSON_OPTION.replace(
    annotation=Annotated[bool, typer.Option("--json", hidden=True, help="Print JSON (the same as --output json).")]
)


def handled(fn: F) -> F:
    """Map exceptions to a message on stderr and the documented exit code (``--verbose`` re-raises), and give the
    command a ``--json`` option. Every command goes through here or ``handled_hidden_json``, so every command takes
    it."""
    return _handled(fn, JSON_OPTION)


def handled_hidden_json(fn: F) -> F:
    """``handled``, with ``--json`` accepted but left out of the help: the auth commands document ``-o json`` alone,
    so their help doesn't offer two spellings of one option, and a script that passes ``--json`` to every command
    keeps working."""
    return _handled(fn, HIDDEN_JSON_OPTION)


def _handled(fn: F, json_option: inspect.Parameter) -> F:
    @functools.wraps(fn)
    def wrapper(*args: object, json_output: bool = False, **kwargs: object) -> object:
        # Typer passes a plain click.Context, so test for that: a typer.Context check never matched, and the
        # --verbose re-raise below never saw the real settings.
        ctx = next((a for a in args if isinstance(a, click.Context)), kwargs.get("ctx"))
        if json_output and isinstance(ctx, click.Context):
            root = ctx.find_root()
            root.obj = dataclasses.replace(_settings(ctx), output=Output.JSON)
        settings = _settings(ctx) if isinstance(ctx, click.Context) else Settings()
        envelope = bool(json_output) or settings.output is Output.JSON
        try:
            return fn(*args, **kwargs)
        except (typer.Exit, click.ClickException):
            raise  # an exit status, or a usage error Click reports itself
        except (Exception, KeyboardInterrupt) as e:
            if settings.verbose:
                raise
            code = _report(e, settings, emit_envelope=envelope)
            if code is None:  # a bug: name its type only, since its message or traceback may hold a credential
                message = f"internal error ({type(e).__name__}); this is a bug in {PROG}"
                err.print(f"{PROG}: error: {message}", markup=False, highlight=False, soft_wrap=True)
                code = _emit_envelope(envelope, "internal", message, EXIT_JOB)
            raise typer.Exit(code) from None

    signature = inspect.signature(fn, eval_str=True)
    wrapper.__signature__ = signature.replace(  # type: ignore[attr-defined]
        parameters=[*signature.parameters.values(), json_option]
    )
    wrapper.__annotations__ = {**fn.__annotations__, "json_output": json_option.annotation}
    return wrapper  # type: ignore[return-value]


def _progress(settings: Settings, label: str) -> Callable[[JobState], None]:
    start = time.monotonic()

    def show(state: JobState) -> None:
        if settings.quiet:
            return
        job = f" (slurm {state.slurm_job})" if state.slurm_job else ""
        err.print(f"[dim]{time.monotonic() - start:5.0f}s[/] {label}: [bold]{state.status}[/]{job}")

    return show


def _state_record(sim_id: int, state: JobState) -> dict[str, Any]:
    rec: dict[str, Any] = {"simulation_id": sim_id, "status": state.status}
    if state.record is not None:
        rec |= {k: v for k, v in state.record.to_dict().items() if k not in ("status",)}
    return rec


def _finish_job(
    ctx: typer.Context,
    s: ComposeSession,
    sim_id: int,
    *,
    poll: float,
    wait_timeout: float | None,
    download: Path | None,
    extract: bool,
) -> None:
    settings = _settings(ctx)
    state = s.wait(sim_id, poll=poll, timeout=wait_timeout, on_update=_progress(settings, f"simulation {sim_id}"))
    rec = _state_record(sim_id, state)
    if state.ok and download is not None:
        files = s.extract(sim_id, download) if extract else [s.download(sim_id, f"{download}/")]
        rec["files"] = [str(f) for f in files]
    emit(settings.output, rec)
    if not state.ok:
        raise typer.Exit(EXIT_JOB)


# -- service ------------------------------------------------------------------------------------------------------


@app.command()
@claims("health", "check_health_health_get")
@handled
def health(ctx: typer.Context) -> None:
    """Is the service up, and which version."""
    with make_session(_settings(ctx)) as s:
        emit(_settings(ctx).output, s.health())


@app.command()
@claims("version", "get_version_version_get")
@handled
def version(ctx: typer.Context) -> None:
    """The service's version."""
    with make_session(_settings(ctx)) as s:
        v = s.version()
    if _settings(ctx).output is Output.JSON:
        emit(Output.JSON, v)
    else:
        lines([v])


@simulators_app.command("list")
@claims("simulators list", "get-simulator-list")
@handled
def simulators_list(ctx: typer.Context) -> None:
    """Simulator versions: id, definition hash, base image, creation time."""
    with make_session(_settings(ctx)) as s:
        reg = s.simulators()
    rows = []
    for v in reg.versions:
        rep = v.container_def.representation
        base = next((ln.split(":", 1)[1].strip() for ln in rep.splitlines() if ln.startswith("From:")), "")
        rows.append({
            "id": v.database_id,
            "hash": v.container_def_hash,
            "base_image": base,
            "packages": len(v.packages or []),
            "created_at": str(v.created_at) if v.created_at else None,
        })
    settings = _settings(ctx)
    emit(
        settings.output,
        rows if settings.output is not Output.JSON else reg,
        ["id", "hash", "base_image", "packages", "created_at"],
    )


@processes_app.command("list")
@claims("processes list", "get-processes-list")
@handled
def processes_list(ctx: typer.Context) -> None:
    """Registered processes."""
    with make_session(_settings(ctx)) as s:
        emit(_settings(ctx).output, s.processes(), ["database_id", "name", "module", "compute_type"])


@steps_app.command("list")
@claims("steps list", "get-steps-list")
@handled
def steps_list(ctx: typer.Context) -> None:
    """Registered steps."""
    with make_session(_settings(ctx)) as s:
        emit(_settings(ctx).output, s.steps(), ["database_id", "name", "module", "compute_type"])


@environments_app.command("list")
@claims("environments list", "list-environments")
@handled
def environments_list(ctx: typer.Context) -> None:
    """Environments: the `--simulator` to run in each, its image, and whether its manifest is current."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        envs = s.environments()
    rows = [
        {
            "name": e.name,
            "simulator": e.simulator,
            "components": e.components,
            "errors": e.errors,
            "stale": e.stale,
            "image": e.image,
        }
        for e in envs
    ]
    emit(
        settings.output,
        rows if settings.output is not Output.JSON else [e.to_dict() for e in envs],
        ["name", "simulator", "components", "errors", "stale", "image"],
    )


@app.command()
@claims("catalog", "list-registry-entries")
@handled
def catalog(ctx: typer.Context) -> None:
    """The catalog: every registry entry with its curation level, and the environments that provide its classes.

    Discovery and trust, not runnability: most `listed` entries are in no environment (docs/plan-sedml.md)."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        entries = s.catalog()
    rows = [
        {
            "id": e.id,
            "level": str(e.level),
            "package": e.package,
            "pin": e.version or (e.commit[:12] if isinstance(e.commit, str) else None),
            "environments": ", ".join(
                f"{x.name} ({x.components})" for x in (e.environments if isinstance(e.environments, list) else [])
            )
            or None,
        }
        for e in entries
    ]
    emit(
        settings.output,
        rows if settings.output is not Output.JSON else [e.to_dict() for e in entries],
        ["id", "level", "package", "pin", "environments"],
    )


@app.command()
@claims("solvers", "list-solvers")
@handled
def solvers(ctx: typer.Context) -> None:
    """The solvers SED-ML runs can use: each one's class, environment, KiSAO algorithms (default first)."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        found = s.solvers()
    rows = [
        {
            "id": x.id,
            "name": x.name,
            "environment": x.environment,
            "algorithms": ", ".join(x.algorithms),
            "address": x.address,
        }
        for x in found
    ]
    emit(
        settings.output,
        rows if settings.output is not Output.JSON else [x.to_dict() for x in found],
        ["id", "name", "environment", "algorithms", "address"],
    )


@environments_app.command("manifest")
@claims("environments manifest", "get-environment-manifest")
@handled
def environments_manifest(
    ctx: typer.Context, name: Annotated[str, typer.Argument(help="The environment, e.g. registry_env.")]
) -> None:
    """An environment's interface manifest: its steps and processes, their config schemas and ports.

    `--output json` prints the manifest itself (pbg-interfaces/1), which other tools read as it is."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        manifest = s.environment_manifest(name)
    if settings.output is Output.JSON:
        emit(Output.JSON, manifest.to_dict())
        return
    rows = [
        {
            "address": c.address,
            "kind": c.kind,
            "dynamic_ports": c.dynamic_ports,
            "entry": c.registry_entry.id if c.registry_entry else None,
        }
        for c in manifest.components
    ]
    emit(settings.output, rows, ["address", "kind", "dynamic_ports", "entry"])


@environments_app.command("headers")
@claims("environments headers", "get-environment-headers")
@handled
def environments_headers(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The environment, e.g. registry_env.")],
    out: Annotated[
        Path | None, typer.Option("--out", "-o", help="Write one <module>.pbl per module into this directory.")
    ] = None,
) -> None:
    """An environment's interfaces as .pblang header files: what a composite imports (`import module.{Name};`).

    Prints every module's file, or writes them into `--out`; `--output json` prints them with each class's
    declaration."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        headers = s.environment_headers(name)
    if settings.output is Output.JSON:
        emit(Output.JSON, headers.to_dict())
    elif out is not None:
        out.mkdir(parents=True, exist_ok=True)
        for m in headers.modules:
            (out / f"{m.module}.pbl").write_text(m.text)
        print(f"wrote {len(headers.modules)} header file(s) to {out}", file=sys.stderr)
    else:
        print("\n".join(m.text for m in headers.modules), end="")


def _emit_image_status(settings: Settings, status: ImageStatus) -> None:
    """An image status: one row per image record (the available one first), or the status itself as JSON."""
    if settings.output is Output.JSON:
        emit(Output.JSON, status.to_dict())
        return
    build = status.build if not isinstance(status.build, Unset) and status.build is not None else None
    print(
        f"simulator {status.simulator_id} ({status.container_def_hash[:12]}): {status.state}"
        + (f"; newest build run {build.database_id} {build.status} ({build.backend})" if build else "")
    )
    rows = [
        {
            "id": i.database_id,
            "kind": i.kind,
            "available": i.available,
            "size": i.size_bytes,
            "digest": (i.digest or "")[:19],
            "run": i.hpcrun_id,
            "location": i.location,
        }
        for i in (status.images if isinstance(status.images, list) else [])
    ]
    if rows:
        emit(settings.output, rows, ["id", "kind", "available", "size", "digest", "run", "location"])


@environments_app.command("images")
@claims("environments images", "get-environment-images")
@handled
def environments_images(
    ctx: typer.Context, name: Annotated[str, typer.Argument(help="The environment, e.g. registry_env.")]
) -> None:
    """Whether an environment's current image is built: its image records and its newest build run."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        _emit_image_status(settings, s.environment_images(name))


@environments_app.command("build")
@claims("environments build", "build-environment")
@handled
def environments_build(
    ctx: typer.Context, name: Annotated[str, typer.Argument(help="The environment, e.g. registry_env.")]
) -> None:
    """Make an environment's current image available: pulled or built unless it is, joining a build under way.

    Returns at once; `environments images` follows the build."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        _emit_image_status(settings, s.build_environment(name))


_VERSION_COLUMNS = ["number", "state", "origin", "resolved_at", "image", "lock_sha256", "created_by", "note"]
_ENV_ARG = Annotated[str, typer.Argument(help="The environment, e.g. registry_env.")]
_NUMBER_ARG = Annotated[int, typer.Argument(help="The version's number (registry_env@3 is 3).")]


def _version_row(v: object) -> dict[str, JsonValue]:
    row = {c: plain(getattr(v, c, None)) for c in _VERSION_COLUMNS}
    lock = row["lock_sha256"]
    row["lock_sha256"] = lock[:12] if isinstance(lock, str) and lock else None
    return row


@environments_app.command("versions")
@claims("environments versions", "list-environment-versions")
@handled
def environments_versions(ctx: typer.Context, name: _ENV_ARG) -> None:
    """An environment's versions, newest first, and the default a run that names none gets."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        listed = s.environment_versions(name)
    if resolve(settings.output) is Output.JSON:
        emit(settings.output, listed)
        return
    print(f"{listed.environment} ({listed.kind}): default @{listed.default} (chosen by {listed.default_source})")
    versions = listed.versions if isinstance(listed.versions, list) else []
    emit(settings.output, [_version_row(v) for v in versions], _VERSION_COLUMNS)


@environments_app.command("version")
@claims("environments version", "get-environment-version")
@handled
def environments_version(
    ctx: typer.Context,
    name: _ENV_ARG,
    number: _NUMBER_ARG,
    against: Annotated[
        int | None,
        typer.Option("--against", help="Another version's number: list how this one's packages differ from it."),
    ] = None,
) -> None:
    """One version: what it was made from, its lock, and what it installed and provides. With --against, the
    packages added, removed or at another version since that one, as their images installed them."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        version = s.environment_version(name, number, against=against)
    if against is None or resolve(settings.output) is Output.JSON:
        emit(settings.output, version)
        return
    found = version.changes if not isinstance(version.changes, Unset) else None
    changes = [c.to_dict() for c in found or []]
    if not changes:
        print(f"{name}@{number} installs the same packages as {name}@{against}")
        return
    emit(settings.output, changes, columns=["name", "before", "after"], title=f"{name}@{against} → {name}@{number}")


@environments_app.command("export")
@claims("environments export", "export-environment-version")
@handled
def environments_export(
    ctx: typer.Context,
    name: _ENV_ARG,
    number: _NUMBER_ARG,
    out: Annotated[Path, typer.Option("--out", "-o", help="Directory to write the files into.")] = Path("."),
    export_format: Annotated[
        str | None,
        typer.Option(
            "--format",
            help="pixi (pixi.toml, pixi.lock), uv (pyproject.toml, uv.lock; without conda) or requirements;"
            " pixi by default for a composed version.",
        ),
    ] = None,
) -> None:
    """Write the files that recreate a version locally: a composed version's pixi.toml and pixi.lock (then
    `pixi install --frozen`) or, when it needs nothing from conda, its pyproject.toml and uv.lock (then `uv sync`);
    a shared one's uv lock as requirements.txt (then `uv pip install -r`). Both describe CPython on Linux x86-64, the
    platform the image runs."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        exported = s.export_environment_version(name, number, format=export_format)
    out.mkdir(parents=True, exist_ok=True)
    files = exported.files.to_dict()
    for file_name, text in files.items():
        (out / Path(str(file_name)).name).write_text(str(text))  # names only: nothing outside --out
    if resolve(settings.output) is Output.JSON:
        emit(settings.output, {"format": exported.format_, "files": sorted(str(f) for f in files), "out": str(out)})
        return
    print(f"{exported.environment}@{exported.number} ({exported.format_}): wrote {', '.join(sorted(files))} to {out}")


@environments_app.command("compliance")
@claims("environments compliance", "get-environment-version-compliance", "run-environment-version-compliance")
@handled
def environments_compliance(
    ctx: typer.Context,
    name: _ENV_ARG,
    number: _NUMBER_ARG,
    run: Annotated[
        bool, typer.Option("--run", help="Run the cases again first (needs the environment administrator role).")
    ] = False,
) -> None:
    """Where each entry of a version stands there: `tested` when its compliance cases passed in it, and the components
    a generic check refuses (a step whose results accumulate, say)."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        report = s.run_environment_compliance(name, number) if run else s.environment_compliance(name, number)
    if resolve(settings.output) is Output.JSON:
        emit(settings.output, report)
        return
    entries = report.entries if isinstance(report.entries, list) else []
    rows = [
        {
            "entry": e.entry,
            "level": e.level,
            "cases": ", ".join(f"{c.case} {c.state}" for c in (e.cases if isinstance(e.cases, list) else [])) or "-",
        }
        for e in entries
    ]
    emit(settings.output, rows, ["entry", "level", "cases"])
    for component in report.refused if isinstance(report.refused, list) else []:
        print(f"refused: {component}")
    for finding in report.findings if isinstance(report.findings, list) else []:
        reason = finding.additional_properties.get("accepted")
        if reason:  # a failure the version accepts: admitted, and said so
            print(f"accepted: {finding['component']} ({finding['check']}): {reason}")


@environments_app.command("create")
@claims("environments create", "create-environment-version")
@handled
def environments_create(
    ctx: typer.Context,
    name: _ENV_ARG,
    resolved_at: Annotated[
        datetime.datetime | None, typer.Option(help="A shared environment: resolve as of this time (UTC); default now.")
    ] = None,
    image: Annotated[str | None, typer.Option(help="A prebuilt environment: its image, by digest.")] = None,
    note: Annotated[str | None, typer.Option(help="Why this version exists.")] = None,
    entry: Annotated[
        list[str] | None,
        typer.Option(
            "--entry",
            help="Move a flagged entry to another commit, id=<commit>, or id=main for its default branch's head"
            " (`updates: main`); an entry flagged `branches` takes id=<branch>:<commit>, a full commit on that branch"
            " of its own repository, and its version runs for administrators only until one makes it the default."
            " Repeatable; docs/plan-entry-updates.md.",
        ),
    ] = None,
) -> None:
    """Make a new version (or answer the existing one with the same definition). Its image builds in the background
    (`environments versions` shows it ready); it does not become the default. Needs the environment administrator
    role."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(
            settings.output,
            s.create_environment_version(
                name, resolved_at=resolved_at, image=image, note=note, entries=_entry_moves(entry or [])
            ),
        )


@environments_app.command("mash-up")
@claims("environments mash-up", "create-mash-up-version", "check-mash-up-version")
@handled
def environments_mash_up(
    ctx: typer.Context,
    entry: Annotated[
        list[str] | None,
        typer.Option(
            "--entry",
            help="An entry at another commit, as its `updates` flag allows: id=<branch>:<commit> for `branches`, a"
            " full commit on that branch of its own repository (repeatable, at least one).",
        ),
    ] = None,
    with_entry: Annotated[
        list[str] | None,
        typer.Option("--with", help="Another entry of the mash-up, at the manifest's commit (repeatable)."),
    ] = None,
    note: Annotated[str | None, typer.Option(help="Why this version exists.")] = None,
    check: Annotated[
        bool,
        typer.Option(
            "--check",
            help="Only ask whether the version would be made (and where it would be built), making nothing: before the"
            " commits are pushed.",
        ),
    ] = False,
) -> None:
    """Make a version of the mash-up of exactly these entries (the mash-up is made if it does not exist): a branch's
    commit built from source, runnable by you and the other environment administrators until an administrator makes it
    the default (`environments default`), whatever the entries' flags; it never becomes the default itself. Needs the
    environment administrator role (built from unreviewed code, as root, in the privileged build pod), or, on a service
    with a builder repository, the builder role: then any entry moves to a commit on a branch of its own repository, and
    the version is built on GitHub's runners and is never the default. With --check, nothing is made."""
    moves = _entry_moves(entry or [])
    if not moves:
        raise UsageError("give at least one --entry id=<branch>:<commit>")
    settings = _settings(ctx)
    with make_session(settings) as s:
        if check:
            emit(settings.output, s.check_mash_up_version(moves, with_entries=with_entry or [], note=note))
        else:
            emit(settings.output, s.create_mash_up_version(moves, with_entries=with_entry or [], note=note))


def _entry_moves(given: list[str]) -> dict[str, str | dict[str, str]]:
    """`--entry id=ref`, or `--entry id=branch:commit` (git allows no `:` in a branch's name), each once."""
    moves: dict[str, str | dict[str, str]] = {}
    for item in given:
        entry_id, eq, ref = item.partition("=")
        if not eq or not entry_id.strip() or not ref.strip():
            raise UsageError(f"--entry {item!r}: give id=<commit>, id=main, or id=<branch>:<commit>")
        if entry_id.strip() in moves:
            raise UsageError(f"--entry names {entry_id.strip()!r} twice")
        branch, colon, commit = (part.strip() for part in ref.strip().rpartition(":"))
        if colon and not (branch and commit):
            raise UsageError(f"--entry {item!r}: give id=<branch>:<commit>")
        moves[entry_id.strip()] = {"branch": branch, "commit": commit} if colon else ref.strip()
    return moves


@environments_app.command("default")
@claims("environments default", "set-environment-default")
@handled
def environments_default(ctx: typer.Context, name: _ENV_ARG, number: _NUMBER_ARG) -> None:
    """Make a ready version the one runs get when they name none. Needs the environment administrator role."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.set_environment_default(name, number))


@environments_app.command("inspect")
@claims("environments inspect", "inspect-environment-version")
@handled
def environments_inspect(ctx: typer.Context, name: _ENV_ARG, number: _NUMBER_ARG) -> None:
    """Read a version's image back again: what it installed and the interfaces it provides (in the background;
    `environments version` shows them). For a prebuilt image, or a shared one built before builds read images back.
    Needs the environment administrator role."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.inspect_environment_version(name, number))


@environments_app.command("retire")
@claims("environments retire", "retire-environment-version")
@handled
def environments_retire(ctx: typer.Context, name: _ENV_ARG, number: _NUMBER_ARG) -> None:
    """Retire a version: it refuses new runs; its images are kept. Needs the environment administrator role."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.retire_environment_version(name, number))


def _version_label(ref: object) -> str | None:
    """``registry_env@5`` from a version reference as ``to_dict`` gives it; None when there is none."""
    return f"{ref['environment']}@{ref['number']}" if isinstance(ref, dict) else None


@simulators_app.command("history")
@claims("simulators history", "list-simulators")
@handled
def simulators_history(ctx: typer.Context) -> None:
    """Every simulator that is an environment version or that runs you can read used, newest first: the versions it
    is (none for one from before versions), and how many runs used it and when."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        used = s.simulators_used()
    rows = [
        {
            **(row := simulator.to_dict()),
            "versions": ", ".join(filter(None, (_version_label(v) for v in row["versions"]))) or "(before versions)",
        }
        for simulator in used
    ]
    emit(
        settings.output,
        rows if settings.output is not Output.JSON else [simulator.to_dict() for simulator in used],
        ["simulator_id", "container_def_hash", "versions", "run_count", "first_run_at", "last_run_at"],
        title=f"{len(rows)} simulators",
    )


@simulators_app.command("show")
@claims("simulators show", "get-simulator")
@handled
def simulators_show(
    ctx: typer.Context, simulator_id: Annotated[int, typer.Argument(help="The simulator's id.")]
) -> None:
    """One simulator: its container definition, the versions it is, and the runs that used it (`simulations list
    --simulator-id` lists them)."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.simulator(simulator_id).to_dict())


@simulators_app.command("images")
@claims("simulators images", "get-simulator-images")
@handled
def simulators_images(
    ctx: typer.Context, simulator_id: Annotated[int, typer.Argument(help="The simulator's id.")]
) -> None:
    """Whether a simulator's image is built: its image records and its newest build run."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        _emit_image_status(settings, s.simulator_images(simulator_id))


@simulators_app.command("build")
@claims("simulators build", "build-simulator")
@handled
def simulators_build(
    ctx: typer.Context, simulator_id: Annotated[int, typer.Argument(help="The simulator's id.")]
) -> None:
    """Make a simulator's image available: pulled or built unless it is, joining a build under way."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        _emit_image_status(settings, s.build_simulator(simulator_id))


# -- running ------------------------------------------------------------------------------------------------------

Poll = Annotated[float, typer.Option(help="Seconds between status checks.")]
WaitTimeout = Annotated[float | None, typer.Option(help="Give up waiting after this many seconds (exit 5).")]
Wait = Annotated[bool, typer.Option("--wait", "-w", help="Wait for the job to finish; exit 1 unless it completed.")]
#: who may read a new run (docs/plan-favorites-and-studies.md, F3)
RunVisibility = Annotated[
    str | None,
    typer.Option(
        help="private (the default signed in: you and admins) or public (anyone); anonymous runs are public.",
        click_type=VISIBILITIES,
    ),
]
Download = Annotated[
    Path | None, typer.Option("--download", "-d", help="With --wait: save the results archive into this directory.")
]
Extract = Annotated[bool, typer.Option(help="With --download: unpack the archive instead of saving the zip.")]


def _positive_finite(value: float) -> float:
    if not math.isfinite(value) or value <= 0:
        raise typer.BadParameter("must be a positive, finite number")
    return value


def _omex_archive(path: Path) -> None:
    """An .omex is a ZIP: refuse anything else before signing in or uploading. Other documents (.pbg) pass."""
    if path.suffix.lower() != ".omex":
        return
    shown = printable(str(path))
    try:
        info = path.stat()
    except OSError:
        raise UsageError(f"cannot read {shown}") from None
    if not stat.S_ISREG(info.st_mode):
        raise UsageError(f"{shown} is not a regular file")
    try:
        is_zip = info.st_size > 0 and zipfile.is_zipfile(path)
    except OSError:
        raise UsageError(f"cannot read {shown}") from None
    if not is_zip:
        raise UsageError(f"{shown} is not an OMEX archive (a ZIP file); nothing was uploaded")


@app.command()
@claims("run", "run-simulation")
@handled
def run(
    ctx: typer.Context,
    document: Annotated[Path, typer.Argument(help="The .omex (or .pbg) to run.", exists=True, dir_okay=False)],
    simulator: Annotated[
        str | None, typer.Option(help="A prebuilt simulator image by name (the older form of --environment).")
    ] = None,
    environment: Annotated[
        str | None,
        typer.Option(
            help="The environment to run in (`environments list`); omitted: inferred from the document's classes."
        ),
    ] = None,
    interval: Annotated[
        float, typer.Option(callback=_positive_finite, help="Simulation interval passed to the runner.")
    ] = 1.0,
    batch: Annotated[bool, typer.Option(help="Submit as a batch job (smaller partition, 1 CPU).")] = False,
    tag: Annotated[
        list[str] | None, typer.Option("--tag", "-t", help="A tag to find the run by later (repeatable).")
    ] = None,
    description: Annotated[str | None, typer.Option(help="What the run is for.")] = None,
    environment_version: Annotated[
        int | None,
        typer.Option(
            min=1, help="The version of the environment to run in (registry_env@3 is 3); omitted: its default."
        ),
    ] = None,
    visibility: RunVisibility = None,
    wait: Wait = False,
    download: Download = None,
    extract: Extract = False,
    poll: Poll = 5.0,
    wait_timeout: WaitTimeout = None,
) -> None:
    """Submit a simulation. Prints its ids; with --wait, its final state (and the files, with --download)."""
    settings = _settings(ctx)
    _omex_archive(document)  # before any sign-in or upload
    with make_session(settings) as s:
        sim = s.submit(
            document,
            simulator=simulator,
            interval=interval,
            batch=batch,
            tags=tag or (),
            description=description,
            environment_version=environment_version,
            environment=environment,
            visibility=visibility,
        )
        if not wait:
            emit(settings.output, sim)
            return
        if not settings.quiet:
            err.print(f"submitted simulation {sim.simulation_database_id}")
        _finish_job(
            ctx, s, sim.simulation_database_id, poll=poll, wait_timeout=wait_timeout, download=download, extract=extract
        )


@curated_app.command("copasi")
@claims("curated copasi", "run-copasi")
@handled
def curated_copasi(
    ctx: typer.Context,
    sbml: Annotated[Path, typer.Argument(help="The SBML model.", exists=True, dir_okay=False)],
    start: Annotated[float, typer.Option(help="Start time.")],
    duration: Annotated[float, typer.Option(help="Duration.")],
    points: Annotated[int, typer.Option(help="Number of output points.")],
    visibility: RunVisibility = None,
    wait: Wait = False,
    download: Download = None,
    extract: Extract = False,
    poll: Poll = 5.0,
    wait_timeout: WaitTimeout = None,
) -> None:
    """Run an SBML model with COPASI."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        sim = s.submit_copasi(sbml, start=start, duration=duration, points=points, visibility=visibility)
        if not wait:
            emit(settings.output, sim)
            return
        _finish_job(
            ctx, s, sim.simulation_database_id, poll=poll, wait_timeout=wait_timeout, download=download, extract=extract
        )


@curated_app.command("tellurium")
@claims("curated tellurium", "run-tellurium")
@handled
def curated_tellurium(
    ctx: typer.Context,
    sbml: Annotated[Path, typer.Argument(help="The SBML model.", exists=True, dir_okay=False)],
    start: Annotated[float, typer.Option(help="Start time.")],
    end: Annotated[float, typer.Option(help="End time.")],
    points: Annotated[int, typer.Option(help="Number of output points.")],
    visibility: RunVisibility = None,
    wait: Wait = False,
    download: Download = None,
    extract: Extract = False,
    poll: Poll = 5.0,
    wait_timeout: WaitTimeout = None,
) -> None:
    """Run an SBML model with Tellurium."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        sim = s.submit_tellurium(sbml, start=start, end=end, points=points, visibility=visibility)
        if not wait:
            emit(settings.output, sim)
            return
        _finish_job(
            ctx, s, sim.simulation_database_id, poll=poll, wait_timeout=wait_timeout, download=download, extract=extract
        )


# -- jobs ---------------------------------------------------------------------------------------------------------


@app.command()
@claims("status", "get-simulation-status", "get-simulations-status-batch")
@handled
def status(
    ctx: typer.Context,
    simulation_ids: Annotated[list[int], typer.Argument(min=1, help="One or more simulation ids.")],
) -> None:
    """Job state of one simulation, or of several in one call. "submitting" means no SLURM job yet."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        if len(simulation_ids) == 1:
            sid = simulation_ids[0]
            emit(settings.output, _state_record(sid, s.status(sid)))
            return
        runs = {r.sim_id: r for r in s.statuses(simulation_ids)}
    rows = [
        _state_record(sid, JobState.of(runs[sid]) if sid in runs else JobState("submitting")) for sid in simulation_ids
    ]
    emit(settings.output, rows, ["simulation_id", "status", "slurmjobid", "start_time", "end_time", "error_message"])


@app.command()
@claims("wait")
@handled
def wait(
    ctx: typer.Context,
    simulation_ids: Annotated[list[int], typer.Argument(min=1, help="One or more simulation ids.")],
    poll: Poll = 5.0,
    wait_timeout: WaitTimeout = None,
) -> None:
    """Wait until each simulation finishes; exit 1 unless all completed."""
    settings = _settings(ctx)
    rows = []
    with make_session(settings) as s:
        for sid in simulation_ids:
            state = s.wait(sid, poll=poll, timeout=wait_timeout, on_update=_progress(settings, f"simulation {sid}"))
            rows.append(_state_record(sid, state))
    emit(settings.output, rows if len(rows) > 1 else rows[0])
    if any(r["status"] != "completed" for r in rows):
        raise typer.Exit(EXIT_JOB)


@app.command()
@claims("results", "get-simulation-results-file")
@handled
def results(
    ctx: typer.Context,
    simulation_id: Annotated[int, typer.Argument(help="The simulation id.")],
    out: Annotated[
        Path | None, typer.Option("--out", "-O", help="Write the zip here (a file, or a directory).")
    ] = None,
    extract: Annotated[Path | None, typer.Option(help="Unpack the archive into this directory instead.")] = None,
) -> None:
    """Fetch a finished simulation's results archive."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        if extract is not None:
            files = s.extract(simulation_id, extract)
        else:
            files = [s.download(simulation_id, out if out is not None else Path.cwd())]
    emit(settings.output, {"simulation_id": simulation_id, "files": [str(f) for f in files]})


# -- finding simulations ------------------------------------------------------------------------------------------

SIMULATION_COLUMNS = [
    "simulation_id", "created_at", "simulator_id", "simulator", "version", "status", "queued",
    "slurm_job_id", "end_time", "tags",
]  # fmt: skip


def queued(row: dict[str, Any]) -> str:
    """Where a run still `submitting` is on its way to SLURM: "requested #3", "preparing", "submitting (attempt 2)"."""
    submission = row.get("submission") or {}
    state = submission.get("state")
    if row.get("status") != "submitting" or not state:
        return ""
    if state == "requested" and submission.get("position"):
        return f"requested #{submission['position']}"
    attempts = submission.get("attempts") or 0
    return f"{state} (attempt {attempts + 1})" if attempts else str(state)


_UNITS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_since(value: str) -> datetime.datetime:
    """``30m``, ``6h``, ``2d`` or ``1w`` ago, or an ISO 8601 time (UTC if it names no zone)."""
    text = value.strip()
    if text[:-1].isdigit() and text[-1:] in _UNITS:
        return datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(seconds=int(text[:-1]) * _UNITS[text[-1]])
    try:
        moment = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as e:
        raise typer.BadParameter(f"{value!r}: use 30m, 6h, 2d, 1w, or an ISO time") from e
    return moment if moment.tzinfo else moment.replace(tzinfo=datetime.UTC)


def parse_labels(values: list[str] | None) -> dict[str, str]:
    """``key:value`` options as a mapping; the server says which keys exist."""
    parsed: dict[str, str] = {}
    for value in values or []:
        key, sep, rest = value.partition(":")
        if not sep or not key or not rest:
            raise typer.BadParameter(f"{value!r}: use key:value, e.g. source:biomodels")
        parsed[key] = rest
    return parsed


@simulations_app.command("list")
@claims("simulations list", "list-simulations")
@handled
def simulations_list(
    ctx: typer.Context,
    status: Annotated[
        str | None, typer.Option(help="Only this state: submitting, running, completed, failed, timeout, ...")
    ] = None,
    simulator: Annotated[
        str | None, typer.Option(help="Only this prebuilt simulator (name), or a container-definition hash prefix.")
    ] = None,
    simulator_id: Annotated[
        int | None, typer.Option(help="Only those that used this simulator (`simulators history` lists them).")
    ] = None,
    environment: Annotated[
        str | None, typer.Option(help="Only those that ran in a version of this environment.")
    ] = None,
    environment_version: Annotated[
        str | None, typer.Option(help="Only those that ran in this version, name@number, e.g. registry_env@5.")
    ] = None,
    since: Annotated[
        str | None, typer.Option(help="Only those created since: 30m, 6h, 2d, 1w, or an ISO time.")
    ] = None,
    label: Annotated[
        list[str] | None,
        typer.Option(help="Only those with this label, key:value, e.g. source:biomodels (repeatable, all must match)."),
    ] = None,
    tag: Annotated[
        list[str] | None, typer.Option(help="Only those with this tag (repeatable, all must match).")
    ] = None,
    mine: Annotated[bool, typer.Option("--mine", help="Only those you submitted (needs `compose-api login`).")] = False,
    favorite: Annotated[
        bool, typer.Option("--favorite", help="Only those you starred (`compose-api favorites add`).")
    ] = False,
    limit: Annotated[int, typer.Option(help="At most this many.")] = 50,
    offset: Annotated[int, typer.Option(help="Skip this many (for the next page).")] = 0,
) -> None:
    """Simulations you can read, newest first, each with its latest SLURM job. The ids are what every other command
    takes."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        page = s.simulations(
            status=status,
            simulator=simulator,
            since=parse_since(since) if since else None,
            labels=parse_labels(label),
            tags=tag or (),
            limit=limit,
            offset=offset,
            simulator_id=simulator_id,
            environment=environment,
            environment_version=environment_version,
            mine=mine,
            favorite=favorite,
        )
    rows = [
        {
            **(row := sim.to_dict()),
            "queued": queued(row),
            "version": _version_label(row.get("environment_version")),
        }
        for sim in page.simulations
    ]
    shown = f"{offset + 1}-{offset + len(rows)}" if rows else "0"
    emit(settings.output, rows, SIMULATION_COLUMNS, title=f"simulations {shown} of {page.total}")


@simulations_app.command("show")
@claims("simulations show", "get-simulation")
@handled
def simulations_show(
    ctx: typer.Context, simulation_id: Annotated[int, typer.Argument(help="The simulation id.")]
) -> None:
    """One simulation: its simulator, its latest SLURM job, and how many events and datasets its run recorded."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.simulation(simulation_id).to_dict())


@simulations_app.command("cancel")
@claims("simulations cancel", "cancel-simulation")
@handled
def simulations_cancel(
    ctx: typer.Context, simulation_id: Annotated[int, typer.Argument(help="The simulation id.")]
) -> None:
    """Cancel a run (sign in first: `compose-api auth login`). A queued run is withdrawn at once; a run SLURM has is
    cancelled there, and its status reads cancelled once the service sees that."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.cancel_simulation(simulation_id).to_dict())


@simulations_app.command("visibility")
@claims("simulations visibility", "change-simulation-visibility")
@handled
def simulations_visibility(
    ctx: typer.Context,
    simulation_id: Annotated[int, typer.Argument(help="The simulation id.")],
    visibility: Annotated[str, typer.Argument(help="public or private.", click_type=VISIBILITIES)],
) -> None:
    """Make a run you own public or private. The other runs of every comparison it is in change with it."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.change_simulation_visibility(simulation_id, visibility).to_dict())


# -- favorites ---------------------------------------------------------------------------------------------------------

FAVORITE_KIND = typer.Argument(help="simulation, comparison or suite_run.", click_type=FAVORITE_KINDS)
FAVORITE_REF = typer.Argument(
    help="A simulation's or a comparison's id; a suite run as <suite>@<number>, e.g. smoke@22."
)


@favorites_app.command("add")
@claims("favorites add", "add-favorite")
@handled
def favorites_add(ctx: typer.Context, kind: Annotated[str, FAVORITE_KIND], ref: Annotated[str, FAVORITE_REF]) -> None:
    """Star a simulation, a comparison or a suite run. Your stars are yours alone; starring it again changes
    nothing."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.add_favorite(kind, ref).to_dict())


@favorites_app.command("remove")
@claims("favorites remove", "remove-favorite")
@handled
def favorites_remove(
    ctx: typer.Context, kind: Annotated[str, FAVORITE_KIND], ref: Annotated[str, FAVORITE_REF]
) -> None:
    """Unstar it."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.remove_favorite(kind, ref).to_dict())


@favorites_app.command("list")
@claims("favorites list", "list-favorites")
@handled
def favorites_list(
    ctx: typer.Context,
    kind: Annotated[
        str | None, typer.Option(help="Only this kind: simulation, comparison or suite_run.", click_type=FAVORITE_KINDS)
    ] = None,
) -> None:
    """Your stars, newest first. `simulations list --favorite` and `comparisons list --favorite` show them in full."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, [f.to_dict() for f in s.favorites(kind)], ["kind", "ref", "created_at"])


# -- events and traces --------------------------------------------------------------------------------------------


@app.command()
@claims("events", "get-simulation-events")
@handled
def events(
    ctx: typer.Context,
    simulation_id: Annotated[int, typer.Argument(help="The simulation id.")],
    follow: Annotated[
        bool, typer.Option("--follow", "-f", help="Keep printing new events until the job has finished.")
    ] = False,
    level: Annotated[str | None, typer.Option(help="Only events at this level: debug, info, warning, error.")] = None,
    event: Annotated[str | None, typer.Option(help="Only events with this name, e.g. job.end.")] = None,
    poll: Poll = 5.0,
) -> None:
    """A simulation's events: from the API, the job script and the simulator's engine. JSON output is JSON lines."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        for record in s.iter_events(simulation_id, follow=follow, poll=poll, level=level, event=event):
            event_line(settings.output, record.to_dict())


@app.command()
@claims("trace", "get-simulation-trace", "get-simulation-trace-chrome")
@handled
def trace(
    ctx: typer.Context,
    simulation_id: Annotated[int, typer.Argument(help="The simulation id.")],
    chrome: Annotated[
        Path | None,
        typer.Option(help="Save the trace as a Chrome Trace Event file instead; open it in ui.perfetto.dev."),
    ] = None,
) -> None:
    """A simulation's spans as a tree, each with its own events; or, with --chrome, a file for Perfetto."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        if chrome is not None:
            chrome.write_text(json.dumps(s.trace_chrome(simulation_id).to_dict()))
            emit(settings.output, {"simulation_id": simulation_id, "files": [str(chrome)]})
            return
        tree = s.trace(simulation_id).to_dict()
    if resolve(settings.output) is Output.JSON:
        emit(settings.output, tree)
    elif not tree.get("roots"):
        err.print(f"simulation {simulation_id} has no spans recorded (yet)")
    else:
        span_tree(tree["roots"])


# -- datasets -----------------------------------------------------------------------------------------------------

DATASET_COLUMNS = ["id", "simulation_id", "path", "kind", "size_bytes", "available"]


@datasets_app.command("list")
@claims("datasets list", "list-datasets")
@handled
def datasets_list(
    ctx: typer.Context,
    simulation: Annotated[int | None, typer.Option("--sim", help="Only this simulation's datasets.")] = None,
    kind: Annotated[str | None, typer.Option(help="Only this kind: results, table, figure, archive, ...")] = None,
    q: Annotated[str | None, typer.Option("--match", help="Only paths or names containing this.")] = None,
    missing: Annotated[bool, typer.Option(help="List datasets whose file is gone instead.")] = False,
    limit: Annotated[int, typer.Option(help="At most this many.")] = 100,
) -> None:
    """The files runs produced: one simulation's, or every one you may read, newest simulations first."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        page = s.datasets(simulation_id=simulation, kind=kind, q=q, available=not missing, limit=limit)
    rows = [d.to_dict() for d in page.datasets]
    emit(settings.output, rows, DATASET_COLUMNS, title=f"{len(rows)} of {page.total} datasets")


@datasets_app.command("show")
@claims("datasets show", "get-dataset")
@handled
def datasets_show(ctx: typer.Context, dataset_id: Annotated[str, typer.Argument(help="The dataset id.")]) -> None:
    """Everything recorded about one dataset."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.dataset(dataset_id).to_dict())


@datasets_app.command("get")
@claims("datasets get", "get-dataset-content")
@handled
def datasets_get(
    ctx: typer.Context,
    dataset_id: Annotated[str, typer.Argument(help="The dataset id.")],
    out: Annotated[
        Path | None, typer.Option("--out", "-O", help="Write it here (a file, or a directory). Default: here.")
    ] = None,
) -> None:
    """Download a dataset's file."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        path = s.download_dataset(dataset_id, out if out is not None else Path.cwd())
    emit(settings.output, {"dataset_id": dataset_id, "files": [str(path)]})


@datasets_app.command("file")
@claims("datasets file", "get-dataset-file")
@handled
def datasets_file(
    ctx: typer.Context,
    dataset_id: Annotated[str, typer.Argument(help="The dataset id (a directory dataset: a results bundle or zarr).")],
    subpath: Annotated[str, typer.Argument(help="The file inside it, e.g. .zattrs or u/0.0.")],
    out: Annotated[
        Path | None, typer.Option("--out", "-O", help="Write it here (a file, or a directory). Default: here.")
    ] = None,
) -> None:
    """Download one file from inside a directory dataset."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        path = s.download_dataset_file(dataset_id, subpath, out if out is not None else Path.cwd())
    emit(settings.output, {"dataset_id": dataset_id, "files": [str(path)]})


@app.command("build-status")
@claims("build-status", "get-simulator-build-status")
@handled
def build_status(
    ctx: typer.Context,
    simulator_id: Annotated[int, typer.Argument(help="The simulator id (from a submission's simulator_database_id).")],
    wait: Wait = False,
    poll: Poll = 5.0,
    wait_timeout: WaitTimeout = None,
) -> None:
    """State of a simulator's container build."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        if wait:
            state = s.wait_build(
                simulator_id, poll=poll, timeout=wait_timeout, on_update=_progress(settings, f"build {simulator_id}")
            )
        else:
            state = s.build_status(simulator_id)
    rec = _state_record(simulator_id, state)
    rec["simulator_id"] = rec.pop("simulation_id")
    emit(settings.output, rec)
    if wait and not state.ok:
        raise typer.Exit(EXIT_JOB)


# -- the spec -----------------------------------------------------------------------------------------------------


def bundled_spec() -> dict[str, Any]:
    """The OpenAPI document this client was generated from."""
    text = importlib.resources.files("compose_api_client").joinpath("openapi.json").read_text()
    return dict(json.loads(text))


def fetch_spec(settings: Settings) -> dict[str, Any]:
    """The live service's OpenAPI document. Tests replace this."""
    from compose_api_client import profiles
    from compose_api_client.ext._policy import tls_verification

    if settings.url_explicit:
        r = httpx.get(
            f"{settings.url.rstrip('/')}/openapi.json",
            timeout=settings.timeout,
            follow_redirects=False,
            trust_env=False,
        )
    else:
        loaded = profiles.load_cli_settings(settings.profile).settings
        r = httpx.get(
            f"{loaded.api_base_url.rstrip('/')}/openapi.json",
            timeout=settings.timeout,
            verify=tls_verification(loaded.ca_bundle),
            follow_redirects=False,
            trust_env=False,
        )
    r.raise_for_status()
    return dict(r.json())


def operations(spec: dict[str, Any]) -> dict[str, str]:
    """operationId -> "METHOD /path"."""
    ops = {}
    for path, item in spec.get("paths", {}).items():
        for method, op in item.items():
            if isinstance(op, dict) and "operationId" in op:
                ops[op["operationId"]] = f"{method.upper()} {path}"
    return ops


@app.command()
@claims("openapi")
@handled
def openapi(
    ctx: typer.Context,
    server: Annotated[bool, typer.Option(help="Fetch the live service's /openapi.json instead.")] = False,
    diff: Annotated[
        bool, typer.Option(help="Compare this client's operations with the live service's; exit 1 on skew.")
    ] = False,
) -> None:
    """The OpenAPI document: this client's (default) or the service's; --diff reports skew between them."""
    settings = _settings(ctx)
    if not (server or diff):
        emit(Output.JSON, bundled_spec())
        return
    live = fetch_spec(settings)
    if not diff:
        emit(Output.JSON, live)
        return
    mine, theirs = operations(bundled_spec()), operations(live)
    report = {
        "client_version": bundled_spec().get("info", {}).get("version"),
        "service_version": live.get("info", {}).get("version"),
        "only_in_client": sorted(set(mine) - set(theirs)),
        "only_in_service": sorted(set(theirs) - set(mine)),
        "moved": sorted(op for op in set(mine) & set(theirs) if mine[op] != theirs[op]),
    }
    emit(settings.output, report)
    if report["only_in_client"] or report["only_in_service"] or report["moved"]:
        raise typer.Exit(EXIT_JOB)


@config_app.command("show")
@handled
def config_show(ctx: typer.Context) -> None:
    """Print the effective profile and where each value came from. Profiles hold no secrets."""
    from compose_api_client import profiles  # pydantic and platformdirs; none of the sign-in machinery

    settings = _settings(ctx)
    loaded = profiles.load_cli_settings(settings.profile)
    view = loaded.public_view()
    if resolve(settings.output) is Output.JSON:
        print(json.dumps(view, indent=2))
    else:
        profile, config_file = view["profile"], view["config_file"]
        rows = [
            ("profile", profile["value"], profile["source"]),
            ("config file", config_file["path"], "found" if config_file["found"] else "not found"),
            *((name, entry["value"], entry["source"]) for name, entry in view["settings"].items()),
            *((name, value, "derived") for name, value in view["derived"].items()),
        ]
        width = max(len(name) for name, _, _ in rows)
        for name, value, source in rows:
            print(f"{name:<{width}}  {'-' if value is None else value}  ({source})")
    if loaded.settings.auth0_client_id is None:
        print(
            f"{PROG}: note: auth0_client_id is not set, so profile {loaded.settings.profile!r} cannot sign in yet",
            file=sys.stderr,
        )


@auth_app.command("signup")
@handled_hidden_json
def auth_signup(
    ctx: typer.Context,
    provider: Annotated[
        str,
        typer.Option(
            click_type=PROVIDERS,
            help="Identity provider: email or google. With --method device it is advice: the page chooses.",
        ),
    ] = "email",
    method: Annotated[
        str,
        typer.Option(
            "--method",
            click_type=METHODS,
            help="How to sign in: auto (device over SSH, else browser), browser, url (print the link) or device.",
        ),
    ] = "auto",
) -> None:
    """Create an account in the browser, then sign in."""
    from compose_api_client.cli import auth_commands

    settings = _settings(ctx)
    ns = argparse.Namespace(
        profile=settings.profile,
        provider=provider,
        method=method,
        json=resolve(settings.output) is Output.JSON,
    )
    code = auth_commands.signup(ns)
    if code != 0:
        raise typer.Exit(code)


@auth_app.command("login")
@handled_hidden_json
def auth_login(
    ctx: typer.Context,
    provider: Annotated[
        str | None,
        typer.Option(
            click_type=PROVIDERS,
            help="Identity provider: email or google. With --method device it is advice: the page chooses.",
        ),
    ] = None,
    method: Annotated[
        str,
        typer.Option(
            "--method",
            click_type=METHODS,
            help="How to sign in: auto (device over SSH, else browser), browser, url (print the link) or device.",
        ),
    ] = "auto",
) -> None:
    """Sign in in the browser or with a device code."""
    from compose_api_client.cli import auth_commands

    settings = _settings(ctx)
    ns = argparse.Namespace(
        profile=settings.profile,
        provider=provider,
        method=method,
        json=resolve(settings.output) is Output.JSON,
    )
    code = auth_commands.login(ns)
    if code != 0:
        raise typer.Exit(code)


@auth_app.command("status")
@claims("auth status", "get-current-principal")
@handled_hidden_json
def auth_status(
    ctx: typer.Context,
    verify: Annotated[
        bool, typer.Option("--verify", help="Refresh if needed and confirm the identity with the API.")
    ] = False,
) -> None:
    """Show the stored session without contacting any server, unless --verify is given."""
    from compose_api_client.cli import auth_commands

    settings = _settings(ctx)
    ns = argparse.Namespace(
        profile=settings.profile,
        verify=verify,
        json=resolve(settings.output) is Output.JSON,
    )
    code = auth_commands.status(ns)
    if code != 0:
        raise typer.Exit(code)


@auth_app.command("logout")
@handled_hidden_json
def auth_logout(
    ctx: typer.Context,
    local_only: Annotated[
        bool, typer.Option("--local-only", help="Erase the local session without contacting Auth0.")
    ] = False,
) -> None:
    """Revoke the refresh token with Auth0 and erase the stored session."""
    from compose_api_client.cli import auth_commands

    settings = _settings(ctx)
    ns = argparse.Namespace(
        profile=settings.profile,
        local_only=local_only,
        json=resolve(settings.output) is Output.JSON,
    )
    code = auth_commands.logout(ns)
    if code != 0:
        raise typer.Exit(code)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line on `argv` (default: `sys.argv[1:]`) and return its exit status.

    The console script and `python -m compose_api_client.cli` both exit with this, so the program and its tests share
    one entry point. Commands report their own errors (`handled`); what reaches here is Click's: an exit status, a
    usage error, or an abort.
    """
    try:
        result = app(args=None if argv is None else list(argv), prog_name=PROG, standalone_mode=False)
    except click.exceptions.Exit as exc:  # --help, --version, and typer.Exit inside a callback
        return exc.exit_code
    except click.ClickException as exc:  # usage errors: unknown command or option, bad value, missing argument
        exc.show()
        return exc.exit_code
    except (click.exceptions.Abort, KeyboardInterrupt):
        print(f"{PROG}: cancelled", file=sys.stderr)
        return EXIT_INTERRUPT
    return result if isinstance(result, int) else int(ExitCode.OK)


# -- SED-ML runs and comparisons ----------------------------------------------------------------------------------

Archive = Annotated[
    Path, typer.Argument(help="A COMBINE/OMEX archive with SED-ML and its models.", exists=True, dir_okay=False)
]
SolverOption = Annotated[
    list[str] | None, typer.Option("--solver", "-s", help="A solver id (repeatable); all when omitted.")
]
VersionsOption = Annotated[
    list[str] | None,
    typer.Option(
        "--environment-version",
        help="An environment version to run in: environment@number (registry_env@2) or environment@default"
        " (repeatable); an environment not named runs at its default.",
    ),
]


def _listed(value: object) -> list[str]:
    """A generated model's optional list field (`UNSET` when absent) as a list."""
    return [str(v) for v in value] if isinstance(value, list) else []


@sedml_app.command("preview")
@claims("sedml preview", "preview-sedml")
@handled
def sedml_preview(ctx: typer.Context, archive: Archive, solver: SolverOption = None) -> None:
    """Translate an archive without running it: its tasks, the solvers that accept each, and the findings."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        preview = s.sedml_preview(archive, solvers=solver or ())
    if settings.output is Output.JSON:
        emit(Output.JSON, preview.to_dict())
        return
    rows = [
        {
            "task": t.task,
            "sedml": t.sedml,
            "solvers": ", ".join(t.solvers),
            "refused": ", ".join(_listed(t.refused)) or None,
            "reports": ", ".join(_listed(t.reports)),
        }
        for t in preview.tasks
    ]
    emit(settings.output, rows, ["task", "sedml", "solvers", "refused", "reports"])
    for f in preview.findings:
        err.print(f"{f.severity} {f.code} {f.solver or ''} {f.task or ''}: {f.message}")


@sedml_app.command("run")
@claims("sedml run", "run-sedml")
@handled
def sedml_run(
    ctx: typer.Context,
    archive: Archive,
    solver: SolverOption = None,
    task: Annotated[list[str] | None, typer.Option(help="A SED-ML task id (repeatable); all when omitted.")] = None,
    tag: Annotated[list[str] | None, typer.Option("--tag", "-t", help="A tag for every run (repeatable).")] = None,
    description: Annotated[str | None, typer.Option(help="What the runs are for.")] = None,
    environment_version: VersionsOption = None,
    visibility: RunVisibility = None,
) -> None:
    """Run each task once per solver; prints each task's comparison and its runs."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        result = s.sedml_run(
            archive,
            solvers=solver or (),
            tasks=task or (),
            tags=tag or (),
            description=description,
            environment_versions=environment_version or (),
            visibility=visibility,
        )
    if settings.output is Output.JSON:
        emit(Output.JSON, result.to_dict())
        return
    rows = [
        {"comparison": c.comparison_id, "task": c.task, "solver": m.solver, "simulation": m.simulation_id}
        for c in result.comparisons
        for m in c.members
    ]
    emit(settings.output, rows, ["comparison", "task", "solver", "simulation"])


@comparisons_app.command("list")
@claims("comparisons list", "list-comparisons")
@handled
def comparisons_list(
    ctx: typer.Context,
    source: Annotated[str | None, typer.Option(help="Only this source, e.g. upload:x.omex.")] = None,
    favorite: Annotated[
        bool, typer.Option("--favorite", help="Only those you starred (`compose-api favorites add`).")
    ] = False,
    limit: Annotated[int, typer.Option(help="At most this many.")] = 25,
    offset: Annotated[int, typer.Option(help="Skip this many.")] = 0,
) -> None:
    """Comparisons, newest first."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        page = s.comparisons(source=source, favorite=favorite, limit=limit, offset=offset)
    rows = [
        {
            "comparison": c.comparison_id,
            "name": c.name,
            "status": str(c.status),
            "close": c.close,
            "solvers": ", ".join(m.solver for m in c.members),
        }
        for c in page.comparisons
    ]
    emit(settings.output, rows if settings.output is not Output.JSON else [c.to_dict() for c in page.comparisons],
         ["comparison", "name", "status", "close", "solvers"])  # fmt: skip


@comparisons_app.command("show")
@claims("comparisons show", "get-comparison")
@handled
def comparisons_show(
    ctx: typer.Context, comparison_id: Annotated[int, typer.Argument(help="The comparison id.")]
) -> None:
    """One comparison: its runs, and per report the worst data set once every run has finished."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.comparison(comparison_id).to_dict())


VERIFICATION_COLUMNS = ["verification", "state", "simulators", "agree", "references", "error"]


def _verification_row(v: Verification) -> dict[str, Any]:
    d = v.to_dict()
    return {
        "verification": d["verification_id"],
        "state": d["state"],
        "simulators": ", ".join(_listed(d.get("simulators"))),
        "agree": d.get("verify_close"),
        "references": ", ".join(_listed(d.get("references"))) or None,
        "error": d.get("last_error"),
    }


@comparisons_app.command("verify")
@claims("comparisons verify", "verify-comparison")
@handled
def comparisons_verify(
    ctx: typer.Context,
    comparison_id: Annotated[int, typer.Argument(help="The comparison id.")],
    simulator: Annotated[
        list[str] | None,
        typer.Option("--simulator", help="A simulator, name or name:version; repeat. Default: the service's."),
    ] = None,
) -> None:
    """Check a comparison against BioSimulators' simulators through biosim's /verify (queued; poll with
    `comparisons verifications`)."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        v = s.verify_comparison(comparison_id, simulator or None)
    emit(settings.output, v.to_dict() if settings.output is Output.JSON else [_verification_row(v)],
         VERIFICATION_COLUMNS)  # fmt: skip


@comparisons_app.command("verifications")
@claims("comparisons verifications", "list-comparison-verifications")
@handled
def comparisons_verifications(
    ctx: typer.Context, comparison_id: Annotated[int, typer.Argument(help="The comparison id.")]
) -> None:
    """A comparison's verifications, oldest first: their state, and whether BioSimulators' simulators agree."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        found = s.comparison_verifications(comparison_id)
    emit(settings.output, [v.to_dict() for v in found] if settings.output is Output.JSON
         else [_verification_row(v) for v in found], VERIFICATION_COLUMNS)  # fmt: skip


# -- sources -------------------------------------------------------------------------------------------------------

Out = Annotated[Path | None, typer.Option("--out", "-O", help="Write the archive here (a file or a directory).")]


def _save_archive(content: bytes, name: str, out: Path | None) -> Path:
    target = out if out is not None else Path.cwd()
    path = target / name if target.is_dir() else target
    path.write_bytes(content)
    return path


def _run_rows(result: SedmlRunResult) -> list[dict[str, Any]]:
    return [
        {"comparison": c.comparison_id, "task": c.task, "solver": m.solver, "simulation": m.simulation_id}
        for c in result.comparisons
        for m in c.members
    ]


@biomodels_app.command("search")
@claims("biomodels search", "search-biomodels")
@handled
def biomodels_search(
    ctx: typer.Context,
    query: Annotated[str, typer.Argument(help="Words to search for.")],
    limit: Annotated[int, typer.Option(help="At most this many.")] = 20,
    all_models: Annotated[bool, typer.Option("--all", help="Not only manually curated models.")] = False,
) -> None:
    """Search EBI BioModels (manually curated models unless --all)."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        hits = s.biomodels_search(query, limit=limit, curated=not all_models)
    emit(settings.output, [h.to_dict() for h in hits], ["id", "name", "format"])


@biomodels_app.command("show")
@claims("biomodels show", "get-biomodel")
@handled
def biomodels_show(ctx: typer.Context, model_id: Annotated[str, typer.Argument(help="e.g. BIOMD0000000012")]) -> None:
    """One BioModels entry: name, curation status, latest revision."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.biomodel(model_id).to_dict())


@biomodels_app.command("get")
@claims("biomodels get", "get-biomodel-omex")
@handled
def biomodels_get(
    ctx: typer.Context, model_id: Annotated[str, typer.Argument(help="e.g. BIOMD0000000012")], out: Out = None
) -> None:
    """Download the entry's COMBINE archive."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        path = _save_archive(s.biomodel_omex(model_id), f"{model_id}.omex", out)
    emit(settings.output, {"model": model_id, "file": str(path)})


@biomodels_app.command("run")
@claims("biomodels run", "run-biomodel")
@handled
def biomodels_run(
    ctx: typer.Context,
    model_id: Annotated[str, typer.Argument(help="e.g. BIOMD0000000012")],
    solver: SolverOption = None,
    tag: Annotated[list[str] | None, typer.Option("--tag", "-t", help="A tag for every run (repeatable).")] = None,
    environment_version: VersionsOption = None,
    visibility: RunVisibility = None,
) -> None:
    """Run the entry's SED-ML once per solver; prints each task's comparison and its runs."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        result = s.run_biomodel(
            model_id,
            solvers=solver or (),
            tags=tag or (),
            environment_versions=environment_version or (),
            visibility=visibility,
        )
    emit(settings.output, _run_rows(result) if settings.output is not Output.JSON else result.to_dict(),
         ["comparison", "task", "solver", "simulation"])  # fmt: skip


@biosimulations_app.command("search")
@claims("biosimulations search", "search-biosimulations-projects")
@handled
def biosimulations_search(
    ctx: typer.Context,
    query: Annotated[str, typer.Argument(help="Part of a project id.")] = "",
    limit: Annotated[int, typer.Option(help="At most this many.")] = 20,
) -> None:
    """biosimulations.org projects whose id contains the query."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        found = s.biosimulations_search(query, limit=limit)
    emit(settings.output, [p.to_dict() for p in found], ["id", "run", "updated"])


@biosimulations_app.command("show")
@claims("biosimulations show", "get-biosimulations-project")
@handled
def biosimulations_show(ctx: typer.Context, project_id: Annotated[str, typer.Argument(help="The project id.")]) -> None:
    """One project: its run and the simulator that ran it."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.biosimulations_project(project_id).to_dict())


@biosimulations_app.command("get")
@claims("biosimulations get", "get-biosimulations-omex")
@handled
def biosimulations_get(
    ctx: typer.Context, project_id: Annotated[str, typer.Argument(help="The project id.")], out: Out = None
) -> None:
    """Download the project's archive."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        path = _save_archive(s.biosimulations_omex(project_id), f"{project_id}.omex", out)
    emit(settings.output, {"project": project_id, "file": str(path)})


@biosimulations_app.command("reference")
@claims("biosimulations reference", "get-biosimulations-reference")
@handled
def biosimulations_reference(
    ctx: typer.Context, project_id: Annotated[str, typer.Argument(help="The project id.")]
) -> None:
    """The project's original results: each report's labels and number of points (--output json for the values)."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        reference = s.biosimulations_reference(project_id)
    if settings.output is Output.JSON:
        emit(Output.JSON, reference)
        return
    rows = [{"report": k, "labels": len(v), "points": len(next(iter(v.values()), []))} for k, v in reference.items()]
    emit(settings.output, rows, ["report", "labels", "points"])


@biosimulations_app.command("run")
@claims("biosimulations run", "run-biosimulations-project")
@handled
def biosimulations_run(
    ctx: typer.Context,
    project_id: Annotated[str, typer.Argument(help="The project id.")],
    solver: SolverOption = None,
    tag: Annotated[list[str] | None, typer.Option("--tag", "-t", help="A tag for every run (repeatable).")] = None,
    environment_version: VersionsOption = None,
    visibility: RunVisibility = None,
) -> None:
    """Run the project's SED-ML once per solver, its original results as the reference."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        result = s.run_biosimulations_project(
            project_id,
            solvers=solver or (),
            tags=tag or (),
            environment_versions=environment_version or (),
            visibility=visibility,
        )
    emit(settings.output, _run_rows(result) if settings.output is not Output.JSON else result.to_dict(),
         ["comparison", "task", "solver", "simulation"])  # fmt: skip


@comparisons_app.command("series")
@claims("comparisons series", "get-comparison-series")
@handled
def comparisons_series(
    ctx: typer.Context,
    comparison_id: Annotated[int, typer.Argument(help="The comparison id.")],
    report: Annotated[str, typer.Option(help="The SED-ML report id.")],
) -> None:
    """One report's columns from each run and each reference (JSON; a table lists what is there)."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        series = s.comparison_series(comparison_id, report)
    if settings.output is Output.JSON:
        emit(Output.JSON, series.to_dict())
        return
    data = series.to_dict()
    rows = [
        {"from": name, "kind": kind, "labels": len(columns)}
        for kind in ("solvers", "references")
        for name, columns in data[kind].items()
    ]
    emit(settings.output, rows, ["from", "kind", "labels"])


# -- suites --------------------------------------------------------------------------------------------------------

SuiteName = Annotated[str, typer.Argument(help="The suite, e.g. biomodels-ode-sample.")]


@suites_app.command("list")
@claims("suites list", "list-suites")
@handled
def suites_list(ctx: typer.Context) -> None:
    """The suites: their sources, solvers and accepted baseline run."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        found = s.suites()
    rows = [
        {
            "name": x.name,
            "sources": len(x.sources),
            "solvers": ", ".join(_listed(x.solvers)) or "all",
            "baseline": x.baseline if isinstance(x.baseline, int) else None,
        }
        for x in found
    ]
    emit(settings.output, rows if settings.output is not Output.JSON else [x.to_dict() for x in found],
         ["name", "sources", "solvers", "baseline"])  # fmt: skip


@suites_app.command("runs")
@claims("suites runs", "list-suite-runs")
@handled
def suites_runs(ctx: typer.Context, name: SuiteName) -> None:
    """A suite's runs, newest first."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, [r.to_dict() for r in s.suite_runs(name)], ["number", "created_at", "status"])


@suites_app.command("show")
@claims("suites show", "get-suite-run")
@handled
def suites_show(
    ctx: typer.Context, name: SuiteName, number: Annotated[int, typer.Argument(help="The run's number.")]
) -> None:
    """One suite run: per source, whether the solvers agree, match references, and drifted from the baseline."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        view = s.suite_run(name, number)
    if settings.output is Output.JSON:
        emit(Output.JSON, view.to_dict())
        return
    rows = [
        {
            "source": r.get("source"),
            "task": r.get("task"),
            "status": r.get("status"),
            "agree": r.get("close"),
            "references": r.get("close_to_references"),
            "worst": r.get("worst_label"),
            "drift": ", ".join(f"{k}:{'ok' if v.get('close') else 'DRIFT'}" for k, v in (r.get("drift") or {}).items())
            or None,
            "known": ", ".join(sorted(r.get("known_problems") or {})) or None,
            "excused": r.get("excused") or None,
            "resolved": ", ".join(r.get("resolved") or []) or None,
            "note": r.get("expected") or r.get("failure"),
        }
        for r in view.to_dict()["rows"]
    ]
    columns = ["source", "task", "status", "agree", "references", "worst", "drift", "known", "excused", "resolved"]
    emit(settings.output, rows, [*columns, "note"])


@suites_app.command("run")
@claims("suites run", "run-suite")
@handled
def suites_run(
    ctx: typer.Context,
    name: SuiteName,
    environment_version: Annotated[
        list[str],
        typer.Option(
            "--environment-version",
            help="Required (repeatable): the environment versions the suite runs in, environment@number"
            " (registry_env@2), environment@default, or default (every environment at its default). The run"
            " records them as numbers.",
        ),
    ],
) -> None:
    """Run every source of the suite on its solvers; prints the new run's number and the versions it runs in."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.run_suite(name, environment_versions=environment_version).to_dict())


@suites_app.command("verify")
@claims("suites verify", "verify-suite-run")
@handled
def suites_verify(
    ctx: typer.Context,
    name: SuiteName,
    number: Annotated[int, typer.Argument(help="The run's number.")],
    all_: Annotated[
        bool,
        typer.Option(
            "--all", help="Every finished comparison, not only those that differ or lack agreeing references."
        ),
    ] = False,
) -> None:
    """Queue a check against biosim's /verify for a suite run's finished comparisons."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.verify_suite_run(name, number, which="all" if all_ else "failing").to_dict())


ProblemId = Annotated[int, typer.Argument(help="The problem's id (suites problems).")]
_PROBLEM_COLUMNS = ["problem_id", "source", "solver", "category", "reason", "seen_run", "cleared_run"]


@suites_app.command("problems")
@claims("suites problems", "list-suite-problems")
@handled
def suites_problems_list(
    ctx: typer.Context,
    name: SuiteName,
    open_: Annotated[bool, typer.Option("--open", help="Only the open ones.")] = False,
    cleared: Annotated[bool, typer.Option("--cleared", help="Only the cleared ones.")] = False,
) -> None:
    """A suite's known problems, oldest first: each solver's expected failures, excused in its runs until cleared."""
    if open_ and cleared:
        raise UsageError("--open and --cleared exclude each other")
    settings = _settings(ctx)
    with make_session(settings) as s:
        found = s.suite_problems(name, cleared=True if cleared else False if open_ else None)
    emit(settings.output, [p.to_dict() for p in found], _PROBLEM_COLUMNS)


@suites_app.command("mark-problem")
@claims("suites mark-problem", "mark-suite-problem")
@handled
def suites_problems_mark(
    ctx: typer.Context,
    name: SuiteName,
    source: Annotated[str, typer.Argument(help="The suite's source, e.g. biomodels:BIOMD0000000039.")],
    category: Annotated[str, typer.Option(help="What kind of problem, e.g. NONINTEGER_STOICH.")],
    reason: Annotated[str, typer.Option(help="Why it fails or differs.")],
    solver: Annotated[
        str | None, typer.Option(help="The solver it applies to; omit for a problem of the whole source.")
    ] = None,
    seen_run: Annotated[int | None, typer.Option(help="The suite run it was first seen in.")] = None,
) -> None:
    """Record a known problem: the solver's failure or disagreement on the source is excused until it is cleared.
    Needs the suite curator role."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        found = s.mark_suite_problem(name, source, category=category, reason=reason, solver=solver, seen_run=seen_run)
    emit(settings.output, found.to_dict())


@suites_app.command("edit-problem")
@claims("suites edit-problem", "edit-suite-problem")
@handled
def suites_problems_edit(
    ctx: typer.Context,
    name: SuiteName,
    problem_id: ProblemId,
    category: Annotated[str | None, typer.Option(help="A new category.")] = None,
    reason: Annotated[str | None, typer.Option(help="A new reason.")] = None,
) -> None:
    """Change a known problem's category or reason. Needs the suite curator role."""
    if category is None and reason is None:
        raise UsageError("give --category, --reason or both")
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.edit_suite_problem(name, problem_id, category=category, reason=reason).to_dict())


@suites_app.command("clear-problem")
@claims("suites clear-problem", "clear-suite-problem")
@handled
def suites_problems_clear(
    ctx: typer.Context,
    name: SuiteName,
    problem_id: ProblemId,
    run: Annotated[int, typer.Option(help="The suite run that shows it fixed; earlier runs still excuse it.")],
) -> None:
    """Clear a known problem that no longer occurs (a suite run lists it as resolved). Needs the suite curator role."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        emit(settings.output, s.clear_suite_problem(name, problem_id, run).to_dict())


@app.command("build-log")
@claims("build-log", "get-simulator-build-log")
@handled
def build_log(
    ctx: typer.Context, simulator_id: Annotated[int, typer.Argument(help="The simulator id (a run's simulator_id).")]
) -> None:
    """The SLURM log of a simulator's newest container build."""
    settings = _settings(ctx)
    with make_session(settings) as s:
        text = s.build_log(simulator_id)
    if settings.output is Output.JSON:
        emit(Output.JSON, {"simulator_id": simulator_id, "log": text})
    else:
        print(text, end="")
