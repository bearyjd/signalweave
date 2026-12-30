"""FastAPI application. Every data route needs a session; mutating routes also need the
X-SignalWeave header (which a cross-site page cannot send) and an adequate role."""
from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import asynccontextmanager, contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
from itertools import chain, repeat
from pathlib import Path
from statistics import median
from typing import Annotated, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from signalweave_analytics import (
    LEFT_OUT_RULE,
    RULE,
    arrivals_by_day,
    baseline_drift,
    build_digest,
    counted_again,
    detect_anomalies,
    dwell_durations,
    hour_of_week_baseline,
    hour_of_week_heatmap,
    learning_progress,
    local_midnight,
    not_measured_digest,
    occupancy_series,
    rain_by_day,
    rain_totals,
    unusual_bands,
    view_lines,
    weather_effect_by_day,
    weekly,
    wet_days,
    zone_counts,
)
from signalweave_analytics.digest import hour_floor
from signalweave_analytics.fusion import correlate
from signalweave_analytics.progress import DETECTOR_ASK, DETECTOR_COMMAND
from signalweave_core import (
    CoreService,
    advisories,
    cameras,
    delivery,
    history,
    maildelivery,
    nodecare,
    opsmetrics,
    privacy_surface,
    storagewatch,
    timeline,
    unrecognized,
    workfiles,
)
from signalweave_core.alertrules import ACTIVITY_TYPES, COOLDOWNS, MAX_RULES, NOW, AlertRules, TooManyRules
from signalweave_core.arrivals import COUNTED, arrivals, coverage_json, known_only, lines_json, periods, totals
from signalweave_core.attention import (
    IGNORE_HOURS,
    MAINTENANCE_MINUTES,
    Attention,
    StillReporting,
    without_node_times,
)
from signalweave_core.attention import reference as attention_reference
from signalweave_core.cameras import OPERATOR_TYPES, line_names
from signalweave_core.checklist import checklist
from signalweave_core.countcheck import KINDS as COUNT_KINDS
from signalweave_core.countcheck import LINE_KINDS as COUNT_LINE_KINDS
from signalweave_core.countcheck import NOTE as COUNT_NOTE
from signalweave_core.countcheck import WAYS as COUNT_WAYS
from signalweave_core.countcheck import Busy, CountChecks, NotYours
from signalweave_core.coverage import CROSSED, EVERYTHING, Coverage, Scope, coverage, watching
from signalweave_core.serverhelper import NotNow, ServerHelper
from signalweave_core.service import Places, StillWaiting, TooLarge, TooManyCommands, Unrevertable
from signalweave_core.storage import sqlite_fault_kind, sqlite_is_fault
from signalweave_core.suggest import HOURS as SUGGEST_HOURS
from signalweave_core.suggest import NOTE as SUGGEST_NOTE
from signalweave_core.suggest import suggest, valid_grid
from signalweave_core.walktest import NOTE as WALK_NOTE
from signalweave_core.walktest import WALK_SECONDS, WalkTests
from signalweave_core.workfiles import WorkFolder
from signalweave_events import format_ts, parse_ts
from signalweave_events.commands import ABSENT, SAME_NAME, starts_real, validate_settings
from signalweave_events.privacy import COLORS, EVENT_TYPES, NAME, permitted, redact
from signalweave_events.regions import COUNTRIES
from signalweave_events.zone_presets import ZONE_PRESETS
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import handover, journeys, names, secondstep
from . import tokens as tokens_module
from .accounts import Accounts
from .auth import CODE_ASKED, EVERYWHERE, NEW_PASSWORD_ASKED, ROLES, SESSION_S, AuthStore, password_trouble
from .cursors import BadCursor, Cursors
from .exporting import FORMATS, ClosingFile, ClosingStream, as_csv, cell, coverage_rows, jsonl, report_csv
from .places import Limits, NotShown, Place
from .secondstep import SecondStep, Wrong, is_app_code
from .tokens import DAYS as TOKEN_DAYS
from .tokens import MAX_LIVE, VIEWS, Refused, Tokens, carried
from .tokens import NAME as TOKEN_NAME

COOKIE = "sw_session"
NODE_ID = re.compile(r"[a-z][a-z0-9-]{0,40}")  # the same as scripts/init_secrets.py allows
VERSION = os.environ.get("SW_VERSION", "")  # set when the image is built (infrastructure/docker/Dockerfile.python)
VERSION = VERSION if re.fullmatch(r"[0-9A-Za-z._-]{1,64}", VERSION) else "unknown"
MAX_BODY = 16 * 1024
SHAPES = {"zones": "polygon", "lines": "points"}  # what a camera draws, and what holds the points
PREVIEW_MAX_AGE_S = 60
SIDECAR = ".tracks.json"  # the camera adapter's boxes and counts, beside the preview frame (W10, experimental)
SIDECAR_MAX_BYTES = 64_000
OVERLAY_KINDS = ("person", "vehicle", "animal", "package", "motion")  # the closed class list
OVERLAY_MAX_BOXES = 50
OVERLAY_NOTE = "Experimental. Boxes of the latest detections on the preview frame; a detector's guess, not a check."
RF_POINTS = 720
RADIO = ("rf.band_power", "rf.spectrum")
STATIC = Path(__file__).parent / "static"
# which page this server hands out: an open one that came with another says so. Not the version, which nobody needs who
# is not signed in, but a digest of files that anybody can fetch
PAGE = hashlib.sha256(b"\0".join(f.read_bytes() for f in sorted(STATIC.iterdir()) if f.is_file())).hexdigest()[:16]
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' blob: data:; frame-ancestors 'none'; "
                               "base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-SignalWeave-Page": PAGE,
}


STORAGE_FAULT = {
    "busy": "The server's database is busy. Try again in a moment.",
    "unwritable": "The server cannot use its storage. On the server, free space or check the disk "
                  "(docs/PI-OPERATIONS.md, Disk full).",
    "damaged": "The server's database is damaged. See docs/PI-OPERATIONS.md, Database damaged.",
}
# a request that changes something can fail after its change was stored, as a deletion does when only the clean-up fails
OUTCOME_UNKNOWN = (" What you asked for may have been done all the same: look before you try again. What was deleted "
                   "may stay in the database's journal until the server can write.")
NOT_NOW = "This is not available now. Try again later, or ask the person who looks after the server."  # not signed in
NO_TOKEN = "an API token cannot be used for this"  # said of any token, good or not
OPERATOR_ONLY = OPERATOR_TYPES
# what says that something happened there, and not how a sensor or a node is
OBSERVED = tuple(sorted({t.split(".")[0] + "." for t in EVENT_TYPES} - {"sensor.", "node."}))
# a filter value: compared with stored text, never a pattern
Text = Annotated[str | None, Query(max_length=128, pattern=r"^[^\x00-\x1f\x7f]*$")]
Zone = Annotated[str | None, Query(alias="zone", max_length=128, pattern=r"^[^\x00-\x1f\x7f]*$")]
Day = Annotated[str | None, Query(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
Source = Annotated[str, Query(pattern="^(all|real|simulated)$")]


class CodeNeeded(HTTPException):
    """The password was right, and this is still missing. `need` is for the page: "code", "setup" with a new key, or
    "password": one of the person's own."""

    def __init__(self, status: int, detail: str, need: str = "code", **more: str):
        super().__init__(status, detail)
        self.content = {"detail": detail, "need": need, **more}


class SessionEnded(Exception):
    """The session that asked for an export was ended while it ran."""


class SecurityHeaders:
    """Fixed headers on every answer, and no large bodies. Plain ASGI on purpose: a `@app.middleware("http")` function
    ends the answer normally when a stream breaks, so an export cut off half-way would look whole to the receiver."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def with_headers(message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(HEADERS)
            await send(message)

        # nothing here needs a large body; refuse before reading one
        given, app = Headers(scope=scope), self.app
        length = given.get("content-length")
        if "chunked" in given.get("transfer-encoding", "").lower():
            app = PlainTextResponse("length required", status_code=411)
        elif length and (not length.isdigit() or int(length) > MAX_BODY):
            app = PlainTextResponse("request too large", status_code=413)
        await app(scope, receive, with_headers)


def create_app(db_path: str, auth_path: str, *, profile: str = "production", secure_cookie: bool = True,
               allowed_hosts: tuple[str, ...] = ("localhost", "127.0.0.1"), tz_name: str = "UTC",
               metrics_token: str | None = None, preview_path: str | None = None,
               journey_path: str | None = None, db_warn_bytes: int = 2_048_000_000,
               disk_warn_bytes: int = advisories.DISK_WARN_MB * 1_000_000) -> FastAPI:
    journal = Path(journey_path) if journey_path else None
    auth = AuthStore(auth_path)
    api_tokens = Tokens(auth)
    second = SecondStep(auth)
    limits = Limits(auth)
    people = Accounts(auth)
    tz = ZoneInfo(tz_name)
    cursors = Cursors()
    first = CoreService(db_path, profile=profile, backfill=False)  # create schema up front
    store = first.storage  # closed: only asked what its errors mean
    first.close()

    @asynccontextmanager
    async def tidying(_: FastAPI):
        """While the API runs: what is past goes, also if nobody asks for anything."""
        async def tidy() -> None:
            waits = chain(tokens_module.TIDY_S, repeat(tokens_module.TIDY_S[-1]))
            while True:
                for what, job in (("tokens", api_tokens.tidy), ("tries and marks of second steps", second.tidy)):
                    try:
                        await asyncio.to_thread(job)
                    except sqlite3.Error as exc:
                        logging.getLogger("signalweave.api").warning("old %s were not deleted (%s)", what,
                                                                     type(exc).__name__)
                if journal:
                    try:
                        await asyncio.to_thread(journeys.expire, journal)
                    except (OSError, sqlite3.Error):
                        logging.getLogger("signalweave.api").warning("private journal cleanup unavailable")
                await asyncio.to_thread(tell_revoked)
                await asyncio.sleep(next(waits))
        workfiles.clear(workfiles.parent_of(db_path))  # what a killed process left
        task = asyncio.create_task(tidy())
        yield
        task.cancel()

    # Interactive docs are off: they load assets from a CDN.
    app = FastAPI(title="SignalWeave", docs_url=None, redoc_url=None, openapi_url=None, lifespan=tidying)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))

    @app.exception_handler(CodeNeeded)
    async def code_needed(request: Request, exc: CodeNeeded):
        return JSONResponse(exc.content, status_code=exc.status_code)

    @app.exception_handler(UnicodeEncodeError)
    async def unencodable_text(request: Request, exc: UnicodeEncodeError):
        # a lone surrogate (JSON "\\ud800") is legal JSON but cannot be hashed, stored or audited
        return JSONResponse({"detail": "text contains a character that cannot be stored"}, status_code=422)

    async def storage_fault(request: Request, exc: Exception):
        """A full, damaged or locked store, said in words a person can act on. The accounts are always in SQLite. Who is
        not signed in is told only that it does not work now."""
        lite = isinstance(exc, sqlite3.Error)
        kind = sqlite_fault_kind(exc) if lite else store.fault_kind(exc)
        if kind == "software" or not (sqlite_is_fault(exc) if lite else store.is_fault(exc)):
            raise exc  # not the store's fault: a bug, and a 500
        logging.getLogger("signalweave.api").error("a request failed: the store is %s (%s)", kind, type(exc).__name__)
        detail = STORAGE_FAULT[kind] if getattr(request.state, "signed_in", False) else NOT_NOW
        if detail != NOT_NOW and request.method not in ("GET", "HEAD"):
            detail += OUTCOME_UNKNOWN
        return JSONResponse({"detail": detail}, status_code=503, headers=HEADERS)

    for error in {sqlite3.DatabaseError, *store.transient_errors} - {MemoryError}:
        app.add_exception_handler(error, storage_fault)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        # FastAPI's own answer echoes the rejected input, which cannot be written as JSON when it holds NaN or
        # Infinity (a body of just `NaN` made it a 500), and repeats up to 16 KiB of the client's text. Say where
        # and what, never the value.
        return JSONResponse({"detail": [{"loc": list(e.get("loc", ())), "msg": str(e.get("msg", "invalid")),
                                         "type": str(e.get("type", "invalid"))} for e in exc.errors()[:20]]},
                            status_code=422, headers=HEADERS)

    app.add_middleware(SecurityHeaders)

    def core():
        c = CoreService(db_path, profile=profile, check_same_thread=False, backfill=False)
        try:
            yield c
        finally:
            c.close()

    def record(kind: str, detail: dict) -> None:
        """An audit record from where a route has no core."""
        with contextmanager(core)() as c:
            c.audit(now(), kind, detail)

    def tell_revoked() -> bool:
        """Whether the audit log now has every revocation of a token. If not, the next look tries again."""
        try:
            api_tokens.tell(lambda detail: record("token.revoked", detail))
        except Exception as exc:  # noqa: BLE001 - the token is revoked all the same, and nothing else may stop for this
            logging.getLogger("signalweave.api").warning("a revoked token was not recorded (%s)", type(exc).__name__)
            return False
        return True

    def address(request: Request) -> str:
        return request.client.host if request.client else "?"

    def require(role: str, limited: bool = False):
        """`limited`: also for an account that sees only the places it was given (ADR-0041). Without it, as for every
        new route, such an account is refused. With it the route answers with `allowed`, or only about the account."""
        def check(request: Request):
            if carried(request.headers):
                raise HTTPException(401, NO_TOKEN)
            who = auth.who(request.cookies.get(COOKIE, ""))
            if not who:
                raise HTTPException(401, "not signed in")
            request.state.signed_in = True
            name, have, places = who
            if ROLES.index(have) < ROLES.index(role):
                raise HTTPException(403, f"requires {role}")
            if places is not EVERYWHERE and not limited:
                raise HTTPException(403, "this account sees only the places it was given, and this is not part of them")
            if request.method not in ("GET", "HEAD") and request.headers.get("x-signalweave") != "1":
                raise HTTPException(403, "missing X-SignalWeave header")
            return {"name": name, "role": have, "places": places}
        return check

    viewer, operator, admin = require("viewer"), require("operator"), require("admin")
    anybody = require("viewer", limited=True)

    def reads(role: str, events: bool = False, unrecorded: bool = False, limited: bool = False):
        """As `require`, for the few routes that an API token may read as well (ADR-0033); `events`: single events. A
        request with a token is judged by that alone, whatever cookie it has, and `signed_in` stays unset.
        `unrecorded`: also while its first use of the day cannot be recorded. `limited`: as in `require`, and so for a
        token that is limited to places."""
        person = require(role, limited)

        def check(request: Request):
            header = carried(request.headers)
            if not header:
                return person(request)
            if request.method != "GET":
                raise HTTPException(401, NO_TOKEN)
            token, why = api_tokens.check(header)
            ip = address(request)
            if not token:
                api_tokens.try_once_a_day(f"refused:{why.get('id', '')}", ip,
                                          lambda: record("token.refused", {**why, "from": ip}))
                raise HTTPException(401, "token not valid")
            if seconds := api_tokens.wait(token["id"]):
                raise HTTPException(429, "too many requests with this token", headers={"Retry-After": str(seconds)})
            use = f"used:{token['id']}", ip, lambda: record(
                "token.used", {"id": token["id"], "name": token["name"], "from": ip})
            if unrecorded:
                api_tokens.try_once_a_day(*use)
            elif not api_tokens.once_a_day(*use):
                raise HTTPException(503, NOT_NOW)
            api_tokens.note_use(token["id"], ip)
            if ROLES.index(token["view"]) < ROLES.index(role):
                raise HTTPException(403, f"requires a token with the {role}'s view")
            if events and not token["events"]:
                raise HTTPException(403, "requires a token that may read single events")
            if token["places"] is not EVERYWHERE and not limited:
                raise HTTPException(403, "this token reads only the places it was given, and this is not part of them")
            return {"name": f"token:{token['name']}", "role": token["view"], "places": token["places"],
                    "token": token["id"], "events": token["events"]}
        return check

    viewer_or_token, operator_or_token = reads("viewer"), reads("operator")
    event_reader = reads("viewer", events=True)
    # these answer a limited account too, with what `allowed` gives it (ADR-0041)
    figure_reader, history_reader = reads("viewer", limited=True), reads("viewer", events=True, limited=True)
    attention_reader = reads("viewer", unrecorded=True)  # it says that the disk is full, which stops the records

    def now() -> datetime:
        return datetime.now(timezone.utc)

    def reference(c: CoreService) -> datetime:
        """Wall-clock now. Only a simulated clock running far ahead moves it: ordinary skew on one
        node must not make the others look silent (core refuses timestamps over an hour ahead)."""
        return attention_reference(c, now())

    def window(c: CoreService, hours: float) -> str:
        return format_ts(reference(c) - timedelta(hours=hours))

    def window_for(who: dict, c: CoreService, days: int) -> str:
        """As `window`. For a token without single events it begins with an hour of the site: else a tool that asks each
        second would see to the second when something of a past day leaves the figures."""
        start = window(c, days * 24)
        if who.get("events", True):
            return start
        hour = parse_ts(start).astimezone(tz).replace(minute=0, second=0, microsecond=0)
        return format_ts(hour.astimezone(timezone.utc))

    def zone(name: str | None) -> ZoneInfo:
        try:
            return ZoneInfo(name) if name else tz
        except (ZoneInfoNotFoundError, ValueError):
            raise HTTPException(422, "unknown time zone") from None

    def zone_for(who: dict, name: str | None) -> ZoneInfo:
        """For figures by hour or day. A token without single events gets them in the site's zone only: hours that begin
        at other minutes would narrow down when something came."""
        z = zone(name)
        if not who.get("events", True) and z.key != tz.key:
            raise HTTPException(403, "a token without single events gets the figures in the site's time zone")
        return z

    def ts(value: str) -> str:
        try:
            return format_ts(parse_ts(value))
        except ValueError:
            raise HTTPException(422, "timestamps must be RFC 3339 UTC") from None

    # -- session -----------------------------------------------------------
    @app.get("/api/health")
    def health():
        return {"ok": True}

    @app.post("/api/login")
    def login(request: Request, response: Response, body: dict = Body(...), c: CoreService = Depends(core)):
        if request.headers.get("x-signalweave") != "1":
            raise HTTPException(403, "missing X-SignalWeave header")
        if carried(request.headers):  # nor does one help to get a cookie
            raise HTTPException(401, NO_TOKEN)
        name, password = str(body.get("username", ""))[:64], str(body.get("password", ""))[:256]
        ip = address(request)
        if not auth.attempt(ip, name):
            raise HTTPException(429, "too many attempts; try again later")
        # `new_password`: the answer to one that was saved may have been lost. Said to whoever sends one, right or wrong
        refused = HTTPException(401, "wrong user name or password" + (
            "; if you just chose a password of your own, sign in with that one" if body.get("new_password") else ""))
        known = auth.password_of(name)
        if not auth.confirm(name, password, ip):
            # the supplied name is not recorded on failure: people type passwords into that box
            # except of an account that is there and that nobody can get into: only an admin can help
            c.audit(now(), *(("auth.shut", {"user": name, "from": ip}) if auth.shut(name) else
                             ("auth.failed", {"from": ip})))
            raise refused
        # From here on the caller knows the password, and may be told what else is missing (ADR-0034).
        own = own_password(name, password, known, body.get("new_password"), ip) if auth.must_choose(name) else None
        said, state = {}, second.state(name)
        if state == "off":
            with auth._db() as db:
                token, role = signed_in(db, name, known, stepped=False, own=own)
                if own:  # inside, so that a password is never saved with an answer that says "try again"
                    signed_in_record(c, name, ip, own)
            if not own:
                c.audit(now(), "auth.login", {"user": name})
        else:
            token, role, said = step_up(name, known, code_in(body), state, ip, c, own)
        keep_signed_in(response, token)
        return {"name": name, "role": role, **said}

    def keep_signed_in(response: Response, token: str) -> None:
        response.set_cookie(COOKIE, token, max_age=SESSION_S, httponly=True, samesite="strict",
                            secure=secure_cookie, path="/")

    def own_password(name: str, given: str, known: bytes | None, new, ip: str):
        """For an account whose password an admin gave (ADR-0042): what puts the person's own in its place, for
        `signed_in`, or CodeNeeded. It is asked for before a code, and saved together with the session: a sign-in that
        fails for another reason leaves the given one as it is."""
        if not new:
            api_tokens.try_once_a_day(NEW_PASSWORD_ASKED + name, ip,
                                      lambda: record("auth.new_password_asked", {"user": name, "from": ip}))
            raise CodeNeeded(401, "An admin gave you this password and knows it. Choose one of your own.", "password")
        if trouble := password_trouble(new):
            raise CodeNeeded(401, trouble.replace("a password", "Your own password") + ".", "password")
        if new == given:
            raise CodeNeeded(401, "Choose another password than the one you were given.", "password")

        return lambda db: auth.choose(db, name, known, new)

    def signed_in_record(c: CoreService, name: str, ip: str, own=None, *before: tuple[str, dict]) -> None:
        """The records of a sign-in, all or none. Called last in the transaction of the accounts, once the session was
        found to count: a password that was chosen and then taken back must not be in the log."""
        first, *more = [*before, *([("auth.password_chosen", {"user": name, "from": ip})] if own else []),
                        ("auth.login", {"user": name})]
        c.audit(now(), *first, *more)

    def signed_in(db: sqlite3.Connection, name: str, known: bytes | None, *, stepped: bool, own=None
                  ) -> tuple[str, str]:
        """(a session token that counts, the role). Else 401, which takes back the transaction it is asked in: the
        password, the role or the rule was changed since it was looked at. `own`: see `own_password`."""
        if own:
            known = own(db)
        token = auth.open_session(db, name, known, stepped=stepped)
        who = token and auth.session(token, db)
        if not who:
            raise HTTPException(401, "your account was changed meanwhile; sign in again")
        return token, who[1]

    def code_in(body: dict) -> str:
        """As text only: a number has lost its first zeros."""
        code = body.get("code")
        return code[:64] if isinstance(code, str) else ""

    def step_up(name: str, known: bytes | None, code: str, state: str, ip: str, c: CoreService, own=None
                ) -> tuple[str, str, dict]:
        """(a session made with a second step, the role, what the page is told with it), or CodeNeeded. If an audit
        record cannot be written there is no session, and the code is still good. The records are in another database
        and are saved first: a crash just then can leave one of a sign-in that did not happen, never the reverse."""
        # somebody has the password, and there may be no other record. The page asks without a code too, so it is once a
        # day for an account and address. A wrong code for a second step that is on has a record of its own
        if not code or state == "due":
            api_tokens.try_once_a_day(CODE_ASKED + name, ip,
                                      lambda: record("auth.code_asked", {"user": name, "from": ip}))
        if state == "due":
            if not code:
                raise CodeNeeded(401, "This server asks for a second step. Set it up now.", "setup",
                                 **second.begin(name))
            try:
                with second.turning_on(name, code, first=True) as (db, codes):
                    db.execute("DELETE FROM sessions WHERE name=?", (name,))
                    token, role = signed_in(db, name, known, stepped=True, own=own)
                    signed_in_record(c, name, ip, own, ("auth.second_step_on", {"user": name, "from": ip}))
                    return token, role, {"codes": codes}
            except Wrong as exc:
                # without the key: the page still has it. `restart`: that one is void
                raise CodeNeeded(401, str(exc), "setup", **({"restart": "1"} if exc.wait else {})) from None
        if not code:
            raise CodeNeeded(401, "Enter the code from your authenticator app, or a recovery code.")
        with proving(name, code, ip, c, 401) as (db, _):
            token, role = signed_in(db, name, known, stepped=True, own=own)
            signed_in_record(c, name, ip, own)
        return token, role, {k: v for k, v in second.about(name).items() if k in ("codes_left", "wrong_codes")}

    @contextmanager
    def proving(name: str, code: str, ip: str, c: CoreService, status: int):
        """`SecondStep.proved`, with its records in the audit log, and CodeNeeded for a code that is not good."""
        try:
            with second.proved(name, code) as (db, how):
                if how == "recovery":
                    left = db.execute("SELECT count(*) FROM recovery_codes WHERE name=?", (name,)).fetchone()[0]
                    c.audit(now(), "auth.recovery_used", {"user": name, "from": ip, "left": left})
                yield db, how
        except Wrong as exc:
            if exc.counted:  # so there are at most as many records as tries
                c.audit(now(), "auth.code_failed", {"user": name, "from": ip})
            raise CodeNeeded(429 if exc.wait else status, str(exc)) from None

    @app.post("/api/logout")
    def logout(request: Request, response: Response, who=Depends(anybody)):
        auth.logout(request.cookies.get(COOKIE, ""))
        response.delete_cookie(COOKIE, path="/")
        return {"ok": True}

    @app.post("/api/logout-everywhere")
    def logout_everywhere(response: Response, who=Depends(anybody)):
        """End every session of the account that asks, on every device, this one included. The sessions end first, also
        if the store of the events, which has the audit log, cannot be written now: that is said in the server's log."""
        ended = auth.logout_everywhere(who["name"])
        response.delete_cookie(COOKIE, path="/")
        try:
            c = CoreService(db_path, profile=profile, check_same_thread=False, backfill=False)
            try:
                c.audit(now(), "auth.signed_out_everywhere", {"user": who["name"], "sessions": ended})
            finally:
                c.close()
        except (sqlite3.DatabaseError, *store.transient_errors) as exc:
            logging.getLogger("signalweave.api").error(
                "%d sessions were ended with 'sign out everywhere', but the audit log has no record of it (%s)",
                ended, type(exc).__name__)
        return {"ok": True}

    @app.get("/api/me")
    def me(request: Request, who=Depends(anybody)):
        """`places`, only for a limited account: how many it was given, and the names of those shown now."""
        about = {"name": who["name"], "role": who["role"]}
        if who["role"] == "admin" and journeys.authorized(journal, auth, request.cookies.get(COOKIE, ""), who["name"]):
            about["journey"] = True
        if who["places"] is not EVERYWHERE:
            with contextmanager(core)() as c:
                shown = allowed(c, who)["zones"]
            about["places"] = {"given": len(who["places"]), "shown": [
                {"node_id": node, "sensor_id": sensor, "place": place} for node, sensor, place in shown]}
        return {**about, "profile": profile, "timezone": tz_name, "second_step": second.state(who["name"]) == "on"}

    def journey_result(request, who, command=None):
        if journal is None:
            raise HTTPException(404, "Private journal unavailable.")
        at = now()
        try:
            with journeys.transaction(journal, at) as db:
                if not journeys.bound_session(db, auth, request.cookies.get(COOKIE, ""), who["name"]):
                    raise HTTPException(404, "Private journal unavailable.")
                receipt = journeys.apply(db, at, command) if command is not None else {}
                return {**journeys.snapshot(db, at), **receipt}
        except journeys.Conflict:
            raise HTTPException(409, "Journal changed, full or conflicting. Refresh before trying again.") from None
        except (ValueError, OverflowError):
            raise HTTPException(422, "Invalid journey command or report.") from None
        except (OSError, sqlite3.Error):
            raise HTTPException(503, "Private journal unavailable.") from None

    @app.get("/api/journey")
    def journey_view(request: Request, who=Depends(admin)):
        return journey_result(request, who)

    @app.post("/api/journey")
    def journey_change(request: Request, command: dict = Body(...), who=Depends(admin)):
        return journey_result(request, who, command)

    def confirm_person(request: Request, who: dict, password, c: CoreService, why: str, code: str = "") -> None:
        """Ask for the password again: an open session alone is not enough `why`. One answer for a missing and a wrong
        one, and the limits are those of the login. An account with a second step has to give a `code` too. That is
        used up, so check everything else before. A caller that passes none is refused for such an account."""
        refused = HTTPException(403, f"Not confirmed. Enter the password of your account {why}.")
        if not isinstance(password, str) or not 0 < len(password) <= 256:
            raise refused
        ip = address(request)
        # counted apart from sign-ins, with the same limits: behind a container's port everybody can have one address,
        # and who has no account must not stop the work of a person who is signed in
        counted = f"signed in, {ip}"
        if not auth.attempt(counted, who["name"]):
            raise HTTPException(429, "too many attempts; try again later")
        if not auth.confirm(who["name"], password, counted):
            c.audit(now(), "auth.confirm_failed", {"user": who["name"], "from": ip})
            raise refused
        state = second.state(who["name"])
        if state == "due":  # since this request began: its session does not count any more
            raise HTTPException(401, "not signed in")
        if state == "on":
            if not code:
                raise CodeNeeded(403, f"Enter a code from your authenticator app as well {why}, or a recovery code.")
            with proving(who["name"], code, ip, c, 403):
                pass

    # -- the second step (ADR-0034) -----------------------------------------
    def on_account(kind: str, who: dict, request: Request, c: CoreService, **more):
        """What writes the audit record of a change to a second step. Called inside the change: without it there is
        none."""
        return lambda: c.audit(now(), kind, {"user": who["name"], "from": address(request), **more})

    def still_signed_in(request: Request, db: sqlite3.Connection) -> None:
        """As `still_admin`, for what everybody may do to the own account."""
        if not auth.session(request.cookies.get(COOKIE, ""), db):
            raise HTTPException(401, "not signed in")

    @app.get("/api/account")
    def account(who=Depends(anybody)):
        """The second step of the account that asks. Never its key or a recovery code."""
        about = second.about(who["name"])
        since = about["since"] and format_ts(datetime.fromtimestamp(about["since"], timezone.utc))
        return {"name": who["name"], **about, "since": since}

    @app.post("/api/account/second-step")
    def second_step_begin(request: Request, body: dict = Body(...), who=Depends(anybody),
                          c: CoreService = Depends(core)):
        """`{password, code}`: a new key, shown here and never again. What the account has now stays until a code of the
        new one is confirmed, by the same session."""
        confirm_person(request, who, body.get("password"), c, "to set up a second step", code_in(body))
        return second.begin(who["name"], request.cookies.get(COOKIE, ""))

    @app.post("/api/account/second-step/confirm")
    def second_step_confirm(request: Request, body: dict = Body(...), who=Depends(anybody),
                            c: CoreService = Depends(core)):
        """`{code}` of the new key. It switches the second step on, ends the other sessions of the account, and returns
        the recovery codes, once."""
        try:
            here = request.cookies.get(COOKIE, "")
            with second.turning_on(who["name"], code_in(body), here, first=False) as (db, codes):
                second.only_session(db, who["name"], here)
                if not auth.session(here, db):  # ended while this ran: it must not turn on what the owner cannot use
                    raise HTTPException(401, "not signed in")
                on_account("auth.second_step_on", who, request, c)()
        except Wrong as exc:
            raise HTTPException(409 if exc.wait else 403, str(exc)) from None
        return {"codes": codes}

    @app.post("/api/account/second-step/off")
    def second_step_off(request: Request, body: dict = Body(...), who=Depends(anybody), c: CoreService = Depends(core)):
        """`{password, code}`. Not while this server asks for a second step."""
        about = second.about(who["name"])
        if about["on"] and about["required"]:
            raise HTTPException(409, "this server asks for a second step, so it cannot be turned off")
        confirm_person(request, who, body.get("password"), c, "to turn off your second step", code_in(body))
        try:
            second.turn_off(who["name"], on_account("auth.second_step_off", who, request, c),
                            lambda db: still_signed_in(request, db))
        except secondstep.Refused as exc:
            raise HTTPException(409, str(exc)) from None
        return {"on": False}

    @app.post("/api/account/recovery-codes")
    def recovery_codes(request: Request, body: dict = Body(...), who=Depends(anybody), c: CoreService = Depends(core)):
        """`{password, code}`: eight new recovery codes, shown once. The ones before are void."""
        confirm_person(request, who, body.get("password"), c, "to make new recovery codes", code_in(body))
        try:
            return {"codes": second.new_codes(who["name"], on_account("auth.recovery_made", who, request, c),
                                              lambda db: still_signed_in(request, db))}
        except secondstep.Refused as exc:
            raise HTTPException(409, str(exc)) from None

    @app.post("/api/account/password")
    def own_password_change(request: Request, response: Response, body: dict = Body(...), who=Depends(anybody),
                            c: CoreService = Depends(core)):
        """`{password, new_password, code}`. All sessions of the account end, and the tokens that it made. The answer
        has the cookie of a new session: somebody with a copy of the one that asked is out."""
        new, here = new_password_in(body), request.cookies.get(COOKIE, "")
        if new == body.get("password"):
            raise HTTPException(409, "the new password is the present one: choose another")
        confirm_person(request, who, body.get("password"), c, "to change it", code_in(body))
        token = people.own(who["name"], new, here, record=lambda kinds: [
            c.audit(now(), kind, {**detail, "from": address(request)}) for kind, detail in kinds])
        if not token:  # the session ended while the password was looked at, by another new one perhaps
            raise HTTPException(401, "not signed in")
        keep_signed_in(response, token)
        return {"changed": True}

    @app.get("/api/accounts")
    def accounts(who=Depends(admin)):
        """Every account, its role, whether it has a second step and whether its password is still one that was `given`,
        and who must have a second step. `seen` stands for the account as it is, for the changes below."""
        rule, listed = people.listed()
        return {"rule": rule, "rules": secondstep.RULES, "accounts": listed}

    @app.put("/api/accounts/second-step-rule")
    def second_step_rule(request: Request, body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """`{rule, password, code}`. To ask it of more people the admin needs a second step, and a code from the app:
        that shows that codes fit the server's clock."""
        rule, code = body.get("rule"), code_in(body)
        if rule not in secondstep.RULES:
            raise HTTPException(422, "rule must be one of " + ", ".join(secondstep.RULES))
        if second.asks_more(rule):
            if second.state(who["name"]) != "on":
                raise HTTPException(409, "turn on your own second step first")
            if code and not is_app_code(code):
                raise HTTPException(409, "enter the 6 digits from the app here, not a recovery code: they show that "
                                         "the clock of the server is right")
        confirm_person(request, who, body.get("password"), c, "to change who needs a second step", code)
        try:
            second.set_rule(rule, who["name"], on_account("auth.second_step_rule", who, request, c, rule=rule),
                            lambda db: still_admin(request, db))
        except secondstep.Refused as exc:
            raise HTTPException(409, str(exc)) from None
        return {"rule": rule}

    @app.post("/api/accounts/second-step-reset")
    def second_step_reset(request: Request, body: dict = Body(...), who=Depends(admin),
                          c: CoreService = Depends(core)):
        """`{name, password, code}`: takes away the second step of somebody who lost it, and ends the sessions of that
        account. The name is in the body, because names are free text."""
        name = body.get("name")
        if not isinstance(name, str) or name not in {a["name"] for a in second.accounts()[1] if a["on"]}:
            raise HTTPException(404, "no account of this name has a second step")
        if name == who["name"]:
            raise HTTPException(409, "for your own account use Your sign-in")
        confirm_person(request, who, body.get("password"), c, "to reset a second step", code_in(body))
        if not second.reset(name, lambda: c.audit(now(), "auth.second_step_reset", {
                "user": name, "by": who["name"], "from": address(request)}), lambda db: still_admin(request, db)):
            raise HTTPException(404, "no account of this name has a second step")
        return {"reset": True}

    # -- accounts that see only some places (ADR-0041) ----------------------
    def places_in(body: dict, key: str) -> set[Place]:
        """`[{node_id, sensor_id, places: [name, ...]}, ...]`: by sensor, so that a long list fits into a request."""
        listed = body.get(key, [])
        if not (isinstance(listed, list) and all(
                isinstance(x, dict) and set(x) == {"node_id", "sensor_id", "places"} and isinstance(x["places"], list)
                and all(isinstance(s, str) for s in (x["node_id"], x["sensor_id"], *x["places"])) for x in listed)):
            raise HTTPException(422, f"{key} must be a list of {{node_id, sensor_id, places}}")
        return {(x["node_id"], x["sensor_id"], place) for x in listed for place in x["places"]}

    def new_password_in(body: dict) -> str:
        if trouble := password_trouble(new := body.get("new_password")):
            raise HTTPException(422, trouble.replace("a password", "the new password"))
        return new

    def new_name_in(body: dict) -> str:
        if not names.allowed(name := body.get("name")):
            raise HTTPException(422, names.RULE)
        return name

    def account_changed(request: Request, who: dict, body: dict, c: CoreService, why: str, change) -> None:
        """`change(rehearse=…, guard=…, record=…)` is one of `Limits` or `Accounts`. It is asked
        twice: a code is good once, so not for something that is refused then. The audit records are written inside
        the change: without them there is none."""
        def record(kinds: list[tuple[str, dict]]) -> None:
            first, *more = [(kind, {**detail, "by": who["name"], "from": address(request)}) for kind, detail in kinds]
            c.audit(now(), *first, *more)

        def still(db: sqlite3.Connection) -> None:
            still_admin(request, db)
        try:
            change(rehearse=True, guard=still)
            confirm_person(request, who, body.get("password"), c, why, code_in(body))
            change(guard=still, record=record)
        except UnicodeError:
            raise  # not a refusal: text that cannot be stored, which has an answer of its own
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    def account_in(body: dict) -> dict:
        """The name (in the body, because names are free text) and `seen`, as the lists of accounts give them."""
        if not isinstance(body.get("name"), str) or not isinstance(body.get("seen"), str):
            raise HTTPException(422, "name and seen are needed, as GET /api/accounts gives them")
        return {"name": body["name"], "seen": body["seen"]}

    @app.get("/api/accounts/places")
    def account_places(who=Depends(admin), c: CoreService = Depends(core)):
        """`places`: the zones and lines that viewers are shown now, which are those that can be given. `accounts`:
        every account that is limited, with the `places` it has, and every other viewer. A place that was given and is
        not in the first list is not shown to anybody now. `trouble`: why nobody can sign in to an account, and what to
        do."""
        lines = cameras.line_names(c)
        def said(places) -> list[dict]:
            return [{"node_id": node, "sensor_id": sensor, "place": place,
                     **({"line": True} if (node, sensor, place) in lines else {})}
                    for node, sensor, place in sorted(places)]
        return {"places": said(AlertRules(c).zones_shown(reference(c))),
                "accounts": [{**a, **({"places": said(a["places"])} if "places" in a else {})}
                             for a in limits.overview()]}

    @app.put("/api/accounts/places")
    def account_places_change(request: Request, body: dict = Body(...), who=Depends(admin),
                              c: CoreService = Depends(core)):
        """`{name, seen, add, remove, password, code}`: limits a viewer to places, or changes which, and signs it out.
        `add` and `remove`: see `places_in`. 409 if the account was changed since `seen`, if one of `add` is not shown
        now, and if it cannot be limited."""
        account, add, remove = account_in(body), places_in(body, "add"), places_in(body, "remove")
        shown, done = AlertRules(c).zones_shown(reference(c)), []

        def change(**how) -> None:
            done[:] = limits.change(account["name"], add, remove, shown=shown, seen=account["seen"], **how)
            if not any(done):
                raise ValueError("it is so already: nothing was changed")
        account_changed(request, who, body, c, "to change what an account sees", change)
        return {"limited": done[0], "added": len(done[1]), "taken": len(done[2])}

    @app.post("/api/accounts/unlimited")
    def account_unlimited(request: Request, body: dict = Body(...), who=Depends(admin),
                          c: CoreService = Depends(core)):
        """`{name, seen, password, code}`: the account sees all that viewers see again, and is signed out. 409 if
        it is no viewer: an older version may have made it an admin, and that is let in on the server only."""
        account = account_in(body)

        def change(**how) -> None:
            if not limits.lift(account["name"], seen=account["seen"], only_viewer=True, **how):
                raise ValueError(f"{account['name']} is not limited")
        account_changed(request, who, body, c, "to let an account see everything", change)
        return {"unlimited": True}

    @app.post("/api/accounts/limited")
    def account_limited(request: Request, body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """`{name, new_password, add, password, code}`: a new viewer that is limited to these places from its first
        moment, none perhaps. Never a new password for an account that is there, nor another role."""
        name, new_password, add = new_name_in(body), new_password_in(body), places_in(body, "add")
        shown = AlertRules(c).zones_shown(reference(c))
        account_changed(request, who, body, c, "to make an account",
                       lambda **how: limits.make(name, new_password, add, shown=shown, **how))
        return {"name": name, "places": len(add)}

    # -- making and changing accounts (ADR-0042) ----------------------------
    def another(who: dict, account: dict) -> dict:
        """Nobody does these to the own account: so the admin who asks stays one, and there is always one left."""
        if account["name"] == who["name"]:
            raise HTTPException(409, "not for your own account: your password is changed under Your sign-in, and the "
                                     "rest by another admin")
        return account

    @app.post("/api/accounts")
    def account_make(request: Request, body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """`{name, role, new_password, password, code}`: a new account that sees all that its role sees. The person
        chooses another password at the first sign-in."""
        name, role, new = new_name_in(body), body.get("role"), new_password_in(body)
        if role not in ROLES:
            raise HTTPException(422, "role must be one of " + ", ".join(ROLES))
        account_changed(request, who, body, c, "to make an account", lambda **how: people.make(name, new, role, **how))
        return {"name": name, "role": role}

    @app.post("/api/accounts/password")
    def account_password(request: Request, body: dict = Body(...), who=Depends(admin),
                         c: CoreService = Depends(core)):
        """`{name, seen, new_password, password, code}`: for somebody else, who chooses another at the next sign-in. The
        role, the places and the second step stay."""
        account, new = another(who, account_in(body)), new_password_in(body)
        account_changed(request, who, body, c, "to give an account a new password",
                        lambda **how: people.password(account["name"], new, seen=account["seen"], **how))
        return {"changed": True}

    @app.put("/api/accounts/role")
    def account_role(request: Request, body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """`{name, seen, role, password, code}`: the password stays. 409 for a limited account, but to viewer."""
        account, role = another(who, account_in(body)), body.get("role")
        if role not in ROLES:
            raise HTTPException(422, "role must be one of " + ", ".join(ROLES))
        account_changed(request, who, body, c, "to change a role",
                        lambda **how: people.role(account["name"], role, seen=account["seen"], **how))
        return {"role": role}

    @app.post("/api/accounts/delete")
    def account_delete(request: Request, body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """`{name, seen, password, code}`."""
        account = another(who, account_in(body))
        account_changed(request, who, body, c, "to delete an account",
                        lambda **how: people.delete(account["name"], seen=account["seen"], **how))
        return {"deleted": True}

    @app.post("/api/accounts/sign-out")
    def account_sign_out(request: Request, body: dict = Body(...), who=Depends(admin),
                         c: CoreService = Depends(core)):
        """`{name, password, code}`: ends every session of somebody else's account. No `seen`: it does no harm to one
        that was changed meanwhile, and may be urgent."""
        name = another(who, account_in({**body, "seen": ""}))["name"]
        account_changed(request, who, body, c, "to sign an account out", lambda **how: people.sign_out(name, **how))
        return {"signed_out": True}

    # -- API tokens (ADR-0033) ---------------------------------------------
    def places_said(places) -> list[dict]:
        return [{"node_id": node, "sensor_id": sensor, "place": place} for node, sensor, place in sorted(places)]

    @app.get("/api/tokens")
    def tokens(who=Depends(admin)):
        """The tokens, also those that ended in the last 30 days. Never the secret of one. `places`: only of a token
        that is limited to them."""
        def when(at: float | None) -> str | None:
            return at and format_ts(datetime.fromtimestamp(at, timezone.utc))
        return {"days": TOKEN_DAYS, "max": MAX_LIVE, "tokens": [
            {"id": t["id"], "name": t["name"], "view": t["view"], "events": bool(t["events"]), "by": t["maker"],
             "made": when(t["made"]), "ends": when(t["expires"]), "revoked": when(t["revoked"]), "state": t["state"],
             "used": when(t["used_at"]), "used_from": t["used_from"],
             **({"places": places_said(t["places"])} if t["places"] else {})} for t in api_tokens.listed()]}

    @app.post("/api/tokens")
    def token_make(request: Request, body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """`{name, view, events, days, password}`, and `places` (see `places_in`) for a token that reads only those:
        a viewer's, with places that viewers are shown now. The answer is the only one that ever has the token."""
        name, view, days = body.get("name"), body.get("view", "viewer"), body.get("days", 90)
        events = body.get("events", False)
        if not isinstance(name, str) or not TOKEN_NAME.fullmatch(name):
            raise HTTPException(422, "name: up to 40 letters, digits, spaces, dots, _ or -, starting with a letter or "
                                     "digit")
        if view not in VIEWS or type(events) is not bool or type(days) is not int or days not in TOKEN_DAYS:
            raise HTTPException(422, "view must be viewer or operator, events true or false, and days one of "
                                     + ", ".join(map(str, TOKEN_DAYS)))
        places = None
        if "places" in body:  # whatever is sent here, it never makes a token that is not limited
            places = places_in(body, "places")
            if view != "viewer" or not places:
                raise HTTPException(422, "a token that is limited to places has a viewer's view and one place at least")
        maker = api_tokens.maker(who["name"])
        try:
            api_tokens.room(name)  # a code is good once: not for something that is refused then
            if places and (unknown := places - AlertRules(c).zones_shown(reference(c))):
                raise NotShown(unknown)
            confirm_person(request, who, body.get("password"), c, "to make a token", code_in(body))
            where = {"places": ["/".join(map(redact, p)) for p in sorted(places)]} if places else {}
            made = api_tokens.make(name, view, events, days, maker, lambda token_id: c.audit(
                now(), "token.created", {"by": who["name"], "id": token_id, "name": name, "view": view,
                                         "events": events, "days": days, **where}), places=places)
            return {**made, **({"places": places_said(places)} if places else {})}
        except (Refused, NotShown) as exc:
            raise HTTPException(409, str(exc)) from None

    @app.post("/api/tokens/{token_id}/revoke")
    def token_revoke(token_id: str, who=Depends(admin)):
        """From the next request on. It is revoked before it is recorded: a full disk must not keep a token alive.
        `recorded`: false if the audit log cannot be written now; the record is then made later."""
        if api_tokens.revoke(token_id, who["name"]) is None:
            raise HTTPException(404, "no such token")
        return {"revoked": True, "recorded": tell_revoked()}

    # -- data --------------------------------------------------------------
    def hide_location(events: list[dict], role: str) -> list[dict]:
        if role == "viewer":
            for e in events:
                e["metadata"].pop("lat", None)
                e["metadata"].pop("lon", None)
                e["metadata"].pop("moving", None)  # when the node travelled is when somebody did
                if str(e["metadata"].get("dropped_event_type")).startswith(OPERATOR_ONLY):
                    del e["metadata"]["dropped_event_type"]  # a note that one was dropped names its type
        return events

    def allowed(c: CoreService, who: dict) -> dict:
        """What a role may read of the events, for the functions that read or count them. A viewer is not told who is at
        home, how the sensors are laid out, nor anything of what a camera saw in a zone it may be masking now. Every
        figure for a viewer is made without those events: a total that held them would tell them by a subtraction. A
        limited account may know of what a viewer may know of in the places it was given, and of nothing else. `who`
        always says which it is: one without `places` is an error here, and not somebody who sees everything."""
        if who["places"] is not EVERYWHERE:
            now_shown = AlertRules(c).zones_shown(reference(c))
            return {"exclude": OPERATOR_ONLY, "zones": Places(tuple(sorted(who["places"] & now_shown)),
                                                              tuple(sorted(who["places"] - now_shown)))}
        if who["role"] != "viewer":
            return {"exclude": (), "zones": None}
        return {"exclude": OPERATOR_ONLY, "zones": tuple(sorted(AlertRules(c).zones_shown(reference(c))))}

    def heard_by(c: CoreService, who: dict) -> dict:
        """`allowed`, for what is said of the sensors. A token without single events is told only what they report of
        themselves: when one was last heard would else be when somebody came home."""
        may = allowed(c, who)
        return may if who.get("events", True) else {**may, "exclude": tuple(sorted({*may["exclude"], *OBSERVED}))}

    def by_hour(who: dict) -> ZoneInfo | None:
        """For `Scope.hours`: who may not read single events is told of the view of a camera by the hour of the site,
        because its end tells to the second when a light was switched on (ADR-0035)."""
        return tz if who["role"] == "viewer" or not who.get("events", True) else None

    def limited(who: dict) -> dict:
        """What says that a role is given only part of the events. Not whether there are others: that would tell."""
        return {"limited": True} if who["role"] == "viewer" else {}

    def brief(seen: Coverage) -> dict:
        """The state and seconds of a coverage, for an answer that has no room for the whole of it."""
        times = seen.times
        return {"state": times.state, **{k: times.seconds()[k] for k in ("watched_s", "length_s")}}

    @app.get("/api/events")
    def events(response: Response, type: str | None = None, prefix: str | None = None,
               limit: int = Query(100, ge=1, le=1000),
               skip_states: str | None = Query(None, pattern=r"^[a-z_]{1,20}(,[a-z_]{1,20}){0,7}$"),
               keep: int | None = Query(None, ge=1, le=1000),
               said: str | None = Query(None, alias="coverage", pattern="^header$"),
               who=Depends(history_reader), c: CoreService = Depends(core)):
        """`skip_states` (labels, comma separated) and `keep` apply to the rows `limit` selected, in that order:
        leave out the events whose metadata state is listed, then keep the newest `keep`. The Overview feed shows
        only the newest 50 non-ok health events of the last 300, and need not carry the rest to the browser.

        `coverage=header`: the header `X-SignalWeave-Coverage` says what was watched from `since`, the oldest event that
        `limit` selected (with none, 24 hours ago), up to now (ADR-0029). No header for a `type` or `prefix` that is not
        of a kind that coverage is told of, or if that oldest event is stamped ahead of the clock here."""
        asked = type or prefix
        with c.snapshot() if said else nullcontext():
            may = allowed(c, who)
            rows = c.events(type, prefix=prefix, limit=limit, **may)
            if said and (not asked or asked.startswith(EVERYTHING)):
                ref = reference(c)
                since = parse_ts(rows[0]["timestamp"]) if rows else ref - timedelta(hours=24)
                if since < ref:  # else a node's clock runs fast, and there is no time to speak of
                    seen = brief(coverage(c, since, ref, ref, Scope(
                        (asked,) if asked else EVERYTHING, others=True, viewer_zones=may["zones"],
                        hours=by_hour(who))))
                    response.headers["X-SignalWeave-Coverage"] = "; ".join(
                        [seen.pop("state"), f"since={format_ts(since)}", *(f"{k}={v}" for k, v in seen.items())])
        if skip_states:
            skip = skip_states.split(",")
            rows = [e for e in rows if e["metadata"].get("state") not in skip]
        if keep:
            rows = rows[-keep:]
        return hide_location(rows, who["role"])

    # -- event history: any past range, filtered, paged, exported ------------
    SOURCES = {"all": None, "real": False, "simulated": True}

    def midnight(day: str, z: ZoneInfo, plus: int = 0, *, until: bool = False) -> str:
        try:
            return format_ts(local_midnight(date.fromisoformat(day) + timedelta(plus), z, until=until))
        except (ValueError, OverflowError):
            raise HTTPException(422, "no such day") from None

    def period(day: Day = None, since: Text = None, until: Text = None,
               tz_override: str | None = Query(None, alias="tz")) -> tuple[str, str, ZoneInfo]:
        """`day`: a calendar day of the time zone (23 or 25 hours when the clocks change, never an instant of another
        date, see `local_midnight`); or `since` and `until`."""
        z = zone(tz_override)
        if day is not None and since is None and until is None:
            return midnight(day, z), midnight(day, z, 1, until=True), z
        if day is not None or since is None or until is None:
            raise HTTPException(422, "give a day, or since and until")
        return ts(since), ts(until), z

    def selection(type: Text = None, node: Text = None, sensor: Text = None, zone_name: Zone = None,
                  upper_color: Text = None, lower_color: Text = None,
                  source: Source = "all", when=Depends(period), who=Depends(history_reader),
                  c: CoreService = Depends(core)) -> history.Selection:
        if any(color is not None and color not in COLORS for color in (upper_color, lower_color)):
            raise HTTPException(422, "unknown clothing color")
        return history.Selection(when[0], when[1], type or None, node or None, sensor or None, zone_name or None,
                                 SOURCES[source], upper_color=upper_color, lower_color=lower_color, **allowed(c, who))

    def fusion_window(who=Depends(admin), when=Depends(period), node: Text = None, c: CoreService = Depends(core)):
        start, end, tzinfo = when
        span = parse_ts(end) - parse_ts(start)
        if not timedelta(0) < span <= timedelta(days=31, hours=1):
            raise HTTPException(422, "Choose a window of up to 31 days.")

        at = reference(c)
        cutoffs = {category: at - timedelta(days=days) for category, days in c.retention.days.items()}

        def read(left, right):
            sel = history.Selection(left, right, synthetic=True, node=node or None)
            events = []
            try:
                for batch in history.batches(c, sel):
                    for event in batch:
                        if event.get("provenance", {}).get("synthetic") is not True:
                            continue
                        if parse_ts(event["timestamp"]) < cutoffs[event["retention_category"]]:
                            continue
                        # Recheck old lab rows against today's contract before analysis.
                        policy = profile if event["event_type"] == "wireless.identifier_observed" else "production"
                        if permitted(event, policy) is not None:
                            continue
                        events.append(event)
                    if len(events) > 5000:
                        raise HTTPException(413, "Too many events. Choose a shorter period or one node.")
            except history.EventsDeleted:
                raise HTTPException(409, "History changed. Reload this review.") from None
            return events

        return start, end, tzinfo, read

    def dashboard_review(events):
        model = correlate(events)
        # The dashboard needs citations and kinds only. Raw values stay out of its responses.
        for pattern in model["patterns"]:
            if pattern["kind"] == "selector":
                pattern["key"].pop("value", None)
                for observation in pattern["observations"]:
                    observation["selector"].pop("value", None)
        return model

    @app.get("/api/fusion/tactical")
    def tactical(window=Depends(fusion_window)):
        start, end, _, read = window
        if parse_ts(end) - parse_ts(start) > timedelta(hours=25):
            raise HTTPException(422, "Choose one day or a shorter period.")
        return dashboard_review(read(start, end))

    def macro_review(group: str = Query("day", pattern="^(day|week|node)$"),
                     category: str = Query("all", pattern="^(all|appearance|selector|enrolled)$"),
                     node: Text = None, window=Depends(fusion_window)):
        start, end, tzinfo, read = window
        try:
            before = format_ts(parse_ts(start) - (parse_ts(end) - parse_ts(start)))
        except OverflowError:
            raise HTTPException(422, "No preceding period available.") from None
        events = read(start, end)
        model = dashboard_review(events)
        earlier = correlate(read(before, start))
        buckets = {}
        for event in events:
            day = parse_ts(event["timestamp"]).astimezone(tzinfo).date()
            key = event["node_id"] if group == "node" else (
                day if group == "day" else day - timedelta(days=day.weekday())).isoformat()
            buckets.setdefault(key, []).append(event)

        def metrics(report):
            macro = report["macro"]
            counts = macro["patterns_by_kind"]
            row = {"patterns": sum(counts.values()) if category == "all" else counts[category],
                   "gps_node_hours": macro["covered_node_hours"], "gaps": len(macro["coverage_gaps"])}
            for kind, field in (("appearance", "person_episodes"), ("selector", "selector_observations")):
                if category in ("all", kind):
                    row[field] = macro[field]
                    row[field + "_per_hour"] = macro["rates_per_covered_hour"][field]
            return row

        return {"synthetic": True, "since": start, "until": end, "timezone": str(tzinfo), "group": group,
                "category": category, "node": node, "previous_since": before,
                "current": metrics(model), "previous": metrics(earlier),
                "groups": [{"bucket": key, **metrics(correlate(rows))} for key, rows in sorted(buckets.items())],
                "patterns": [p for p in model["patterns"] if category in ("all", p["kind"])],
                "associations": model["associations"], "coverage": model["coverage"]}

    @app.get("/api/fusion/macro")
    def macro(report=Depends(macro_review)):
        return report

    @app.get("/api/fusion/macro/export")
    def export_macro(fmt: str = Query("csv", pattern="^(csv|json)$"), report=Depends(macro_review)):
        summary = {k: v for k, v in report.items() if k not in ("patterns", "associations", "coverage")}
        headers = {"Content-Disposition": f'attachment; filename="synthetic-patterns.{fmt}"'}
        if fmt == "json":
            return JSONResponse(summary, headers=headers)
        out = io.StringIO()
        writer = csv.writer(out)
        filters = {k: v for k, v in summary.items() if k not in ("current", "previous", "groups")}
        writer.writerow([*filters, "bucket", *summary["current"]])
        for row in [{"bucket": k, **summary[k]} for k in ("current", "previous")] + summary["groups"]:
            writer.writerow([cell(v) for v in (*filters.values(), *row.values())])
        return Response(out.getvalue(), media_type="text/csv", headers=headers)

    @app.get("/api/range")
    def day_range(since: Day = None, until: Day = None, tz_override: str | None = Query(None, alias="tz"),
                  who=Depends(figure_reader)):
        """The instants a range starts and ends that begins with the day `since` and ends before the day `until`, for
        the forms that take dates. It holds no instant of a day outside, also where midnight comes twice."""
        z = zone(tz_override)
        return {"timezone": str(z), "since": since and midnight(since, z),
                "until": until and midnight(until, z, until=True)}

    @app.get("/api/history")
    def event_history(limit: int = Query(100, ge=1, le=1000), order: str = Query("asc", pattern="^(asc|desc)$"),
                      cursor: str | None = Query(None, max_length=400), sel: history.Selection = Depends(selection),
                      when=Depends(period), who=Depends(history_reader), c: CoreService = Depends(core)):
        """One page of the events of a day or range, oldest first (`order=desc`: newest first). `next` asks for the
        page after it, with the same filters. Paging until `more` is false gives every matching event once: those
        that arrive meanwhile come at the end, marked `late`, and `next` still finds later ones after that. `limited`
        is there only for a viewer, who is not given every event. If the zones a viewer may see change, the list has to
        be loaded again. `coverage`, on the first page only: what was watched of the time of the list (ADR-0029)."""
        context = json.dumps([who["role"], order, sel.where(storage=c.storage)])
        try:
            at = cursors.open(cursor, context) if cursor is not None else None
        except BadCursor:
            raise HTTPException(422, "this list cannot be continued; load it again") from None
        with c.snapshot():
            page = history.page(c, sel, limit, newest_first=order == "desc", position=at)
            seen = {} if at else {"coverage": history.watched(c, sel, reference(c), by_hour(who)).as_json()}
        return {"timezone": str(when[2]), "since": sel.since, "until": sel.until,
                "events": hide_location(page.events, who["role"]), "next": cursors.seal(page.position, context),
                "more": page.more, "total": page.total, "late": page.late, **seen,
                **limited(who)}

    @app.get("/api/history/choices")
    def history_choices(when=Depends(period), said: str | None = Query(None, alias="coverage", pattern="^state$"),
                        who=Depends(history_reader), c: CoreService = Depends(core)):
        """What a day or range can be filtered by. A viewer's lists leave out what only operators may see.
        `coverage=state`: beside the counts, what was watched of that time (ADR-0029)."""
        with c.snapshot() if said else nullcontext():
            sel = history.Selection(when[0], when[1], **allowed(c, who))
            seen = {"coverage": brief(history.watched(c, sel, reference(c), by_hour(who)))} if said else {}
            return {**history.choices(c, sel), **seen, **limited(who)}

    def said_to(role: str, text: str) -> str:
        """A fixed sentence without the command only an admin could run."""
        return text if role == "admin" else text.replace(DETECTOR_COMMAND, DETECTOR_ASK)

    DIGEST_HISTORY_DAYS = 56
    PRESENT_SPAN_DAYS = 7  # CoreService.vehicles_present looks back this far whatever the window

    def analysis(c: CoreService, since: str, z: ZoneInfo, synthetic: bool | None, zones: tuple | None = None,
                 hours: ZoneInfo | None = None) -> dict:
        """The arrivals, what was watched and the rain from `since` on, shared by the summary, the digest and the
        learning-progress card. Call it within `c.snapshot()` together with the other figures of the answer."""
        now_ = reference(c)
        seen = arrivals(c, parse_ts(since), now_, z, synthetic, zones, hours)
        if isinstance(zones, Places):  # the weather is of no place
            return {"since": since, "now": now_, "seen": seen, "strata": None, "weather": None}
        buckets = c.rain_by_bucket(since) if synthetic is None else None  # the rollup does not tell the two apart
        rain = None if buckets is None else rain_by_day(buckets, z)
        # no rollup yet (core backfills it), or an offset that does not line up with its buckets (none in use
        # today), or one kind only: read the observations
        if rain is None:
            rain = rain_totals(c.rain_observations(since, synthetic), z)
        over = {day: n for day, n in seen.daily.items() if day != seen.today}
        return {"since": since, "now": now_, "seen": seen, "rain": rain, "strata": wet_days(rain),
                "weather": weather_effect_by_day(over, rain, skip=seen.skip)}

    def baseline(a: dict, z: ZoneInfo) -> dict:
        """It leaves out the hours that were not watched, not whole days: only today is skipped."""
        seen = a["seen"]
        return hour_of_week_baseline(seen.events, z, skip={seen.today}, strata=a["strata"], outages=seen.spans,
                                     span=(min(seen.daily), max(seen.daily)) if seen.daily else None)

    def needs_detector(c: CoreService, synthetic: bool | None, zones: tuple | Places | None = None,
                       seen: Coverage | None = None) -> bool:
        """True when every camera of the chosen source is known (by its own description) to emit no vehicle events,
        as with the motion detector: its quiet days are then not data. A node that does not say is not judged. For a
        limited account only the cameras of its zones are asked, and with one that is not shown it is not known.
        `seen`: the coverage of its visits up to now."""
        forgotten, own = c.forgotten_nodes(), None
        if isinstance(zones, Places):
            if seen is None or seen.unseen(now=True):
                return False
            lines = line_names(c)
            own = {place[:2] for place in zones if place not in lines}
        cams = [e["metadata"] for key, e in c.latest_sensor_adapters(synthetic).items()
                if key[0] not in forgotten and (own is None or key in own)
                and e["metadata"].get("vision_events") is True]
        return bool(cams) and not any(m.get("vehicle_events") is not False for m in cams)

    @app.get("/api/summary")
    def summary(days: int = Query(35, ge=1, le=400), tz_override: str | None = Query(None, alias="tz"),
                source: str = Query("all", pattern="^(all|real|simulated)$"),
                who=Depends(figure_reader), c: CoreService = Depends(core)):
        """`source`: all (the default), real or simulated events only. The answer says how many of each kind
        the window holds (`provenance`; `passages`: those at lines, which are not among the others), so a page that
        shows both can say so. An account that is limited to places gets nothing about the weather, and None for a 0
        of which it is not known that it is one."""
        z, syn = zone_for(who, tz_override), SOURCES[source]
        with c.snapshot():  # so that the counts and what was watched are of one state
            zones = allowed(c, who)["zones"]
            a = analysis(c, window_for(who, c, days), z, syn, zones, by_hour(who))
            seen, weather = a["seen"], a["weather"]
            evs, daily, skip = seen.events, seen.daily, seen.skip
            first, last = (date.fromisoformat(day(daily)) for day in (min, max)) if daily else (None, None)
            departures = arrivals_by_day(evs, z, "vision.vehicle.exited", first, last)
            dwell = dwell_durations(evs)
            occupancy = occupancy_series(evs, tz=z)
            nd = needs_detector(c, syn, zones, seen.coverage)
            base = baseline(a, z)
            if nd:  # no vehicle events can exist: a typical 0 would be a claim, so no cell has a value
                base = {**base, "all": [[None] * 24 for _ in range(7)]}
            base["measured"] = not nd
            # provenance covers every span a figure uses: the window, and the week `vehicles_present` looks back over
            present_since = window_for(who, c, PRESENT_SPAN_DAYS)
            since = min(a["since"], present_since)
            counts = c.synthetic_counts(since, exclude=CROSSED, zones=zones)  # a passage is no visit
            every = c.synthetic_counts(since, zones=zones)
            passages = {k: every[k] - counts[k] for k in counts}
            total = every
            if weather is not None:  # rain from the other kind skews the comparison
                weather_counts = c.synthetic_counts(since, "weather.")
                total = {k: every[k] + weather_counts[k] for k in counts}
            at_lines = lines_json(seen, z, c)
            if any("gone" in line for line in at_lines.values()):  # the list of the cameras can be behind their reports
                reported = {x["line"] for x in current_lines(c)}
                for line in reported & at_lines.keys():
                    at_lines[line].pop("gone", None)
            covered = coverage_json(seen, z)
            answer = {
                "timezone": str(z),
                "source": source,
                **limited(who),
                "provenance": {**counts, **({"passages": passages} if any(passages.values()) else {}),
                               "mixed": bool(total["real"] and total["simulated"])},
                "arrivals_by_day": daily,
                "departures_by_day": departures,
                "arrivals_by_week": weekly(daily, counted_again(evs, daily, z)),
                "departures_by_week": weekly(departures, counted_again(evs, departures, z, "vision.vehicle.exited")),
                **({} if weather is None else {"weather": weather}),
                "zones": zone_counts(evs),
                **({"lines": at_lines} if at_lines else {}),
                "heatmap": hour_of_week_heatmap(evs, tz=z),
                "dwell_median_s": median(dwell) if dwell else None,
                "vehicles_present": c.vehicles_present(a["now"], a["now"] - parse_ts(present_since), syn, zones),
                "visits": len(dwell),
                "occupancy": dict(list(occupancy.items())[-48:]),
                "busiest_hours": sorted(occupancy.items(), key=lambda kv: -kv[1])[:5],
                "baseline_hour_of_week": base,
                "needs_detector": nd,
                "outage_rule": f"{RULE} {LEFT_OUT_RULE}",
                "anomalies": [] if nd else detect_anomalies(daily, incomplete_days=skip, wet_days=a["strata"]),
                "incomplete_days": sorted(skip & set(daily)),
                "coverage": covered,
            }
            return known_only(seen, z, answer, covered) if isinstance(zones, Places) else answer

    @app.get("/api/digest")
    def digest(tz_override: str | None = Query(None, alias="tz"), hours: int = Query(24, ge=1, le=72),
               source: str = Query("all", pattern="^(all|real|simulated)$"),
               who=Depends(figure_reader), c: CoreService = Depends(core)):
        """The last `hours` complete local hours (default a day): arrivals, typical stay, unusual hours with the
        expected range, hours that were not watched throughout, sensors with gaps. Computed on each request,
        from fixed templates; nothing is sent anywhere. Experimental: not checked on real data."""
        z, syn = zone_for(who, tz_override), SOURCES[source]
        with c.snapshot():
            zones = allowed(c, who)["zones"]
            a = analysis(c, window_for(who, c, DIGEST_HISTORY_DAYS), z, syn, zones, by_hour(who))
            seen = a["seen"]
            nd = needs_detector(c, syn, zones, seen.coverage)
            end = hour_floor(a["now"], z)
            watched = coverage(c, end - timedelta(hours=hours), end, a["now"], seen.scope)
            out = (not_measured_digest(z, now=a["now"], hours=hours) if nd else
                   build_digest(seen.events, z, now=a["now"], site=seen.coverage.site, sensors=seen.coverage.sensors,
                                losses=seen.coverage.losses, hours=hours, limited=isinstance(zones, Places),
                                unseen=watched.unseen(), no_zone=watched.no_zone(),
                                first_day=date.fromisoformat(min(seen.daily)) if seen.daily else None))
            out["lines"] = [said_to(who["role"], line) for line in out["lines"]]
            counts = c.synthetic_counts(a["since"], exclude=CROSSED, zones=zones)
            out["lines"] += view_lines(watched.notes, z, by_hour=watched.by_hour)
            if isinstance(zones, Places):  # as in the summary: a 0 only where it is known to be one
                starts = [parse_ts(h["start"]) for h in out["hours"]]
                times = watched.over([(format_ts(at), at, at + timedelta(hours=1)) for at in starts])
                out["hours"] = [h if h["count"] or times[h["start"]].some else {**h, "count": None}
                                for h in out["hours"]]
                if not out["camera_report_hours"]:
                    out |= {k: out[k] or None for k in ("arrivals", "visits")}
            return {"source": source, **limited(who),
                    "provenance": {**counts, "mixed": bool(counts["real"] and counts["simulated"])},
                    "experimental": True, "needs_detector": nd, **out, "coverage": watched.as_json()}

    def progress_of(c: CoreService, a: dict, z: ZoneInfo, syn: bool | None,
                    zones: tuple | Places | None = None) -> dict:
        seen = a["seen"].coverage
        return learning_progress(daily=a["seen"].daily, skip=a["seen"].skip, baseline=baseline(a, z),
                                 weather=a["weather"], today=a["now"].astimezone(z).date(), tz=z,
                                 needs_detector=needs_detector(c, syn, zones, seen), real_only=syn is False,
                                 not_shown=seen.unseen(now=True), no_zone=seen.no_zone(now=True))

    def progress_for(c: CoreService) -> dict:
        """What the metrics read: real data only, the card's default window."""
        with c.snapshot():
            return progress_of(c, analysis(c, window(c, 35 * 24), tz, False), tz, False)

    @app.get("/api/progress")
    def progress(days: int = Query(35, ge=1, le=400), tz_override: str | None = Query(None, alias="tz"),
                 source: str = Query("all", pattern="^(all|real|simulated)$"),
                 who=Depends(figure_reader), c: CoreService = Depends(core)):
        """How much history the anomaly baseline, the hour-of-week baseline and the rain comparison have, against
        what each needs, and when each is expected to start. Fixed-template texts only."""
        z, syn = zone_for(who, tz_override), SOURCES[source]
        with c.snapshot():
            zones = allowed(c, who)["zones"]
            a = analysis(c, window_for(who, c, days), z, syn, zones, by_hour(who))
            out = progress_of(c, a, z, syn, zones)
            out["features"] = [{**f, "text": said_to(who["role"], f["text"])} for f in out["features"]]
            counts = c.synthetic_counts(a["since"], exclude=CROSSED, zones=zones)
            total = counts
            if a["weather"] is not None:  # as in the summary
                weather_counts = c.synthetic_counts(a["since"], "weather.")
                total = {k: counts[k] + weather_counts[k] for k in counts}
        return {"timezone": str(z), "source": source, "window_days": days,
                "provenance": {**counts, "mixed": bool(total["real"] and total["simulated"])}, **out}

    @app.get("/api/first-run")
    def first_run(said: str | None = Query(None, alias="coverage", pattern="^state$"), who=Depends(anybody),
                  c: CoreService = Depends(core)):
        """Whether the sensors now reporting are simulated, real or both, and the next step. The dashboard turns
        `state` and `next_step` into fixed texts; a silent sensor is not counted (it may have been replaced). For a
        limited account these are the sensors of its places, and there is no step: `unknown` if some of it cannot be
        shown, and None for a 0 then. `coverage=state`: also `coverage_24h`, what was watched of the time of
        `events_24h` (ADR-0029)."""
        with c.snapshot() if said else nullcontext():  # the counts and what was watched of their time
            may = allowed(c, who)
            status = c.sensor_status(reference(c), **may)  # once: a second call could differ only by a clock tick
            live = [v for v in status.values() if not v["stale"]]
            simulated = sum(v["synthetic"] for v in live)
            known = bool(status)  # sensors that have reported before, all silent now
            state = (("silent" if known else "empty") if not live else "simulated" if simulated == len(live)
                     else "real" if not simulated else "mixed")
            step = {"empty": "start_edge", "silent": "check_edge", "simulated": "enable_real",
                    "mixed": "finish_switching", "real": "none"}[state]
            counts = c.synthetic_counts(window(c, 24), "", **may)
            sensors = {"simulated": simulated, "real": len(live) - simulated}
            if isinstance(may["zones"], Places):
                step = "none"
                if may["zones"].missing:
                    state = state if state in ("simulated", "mixed") else "unknown"
                    sensors, counts = ({k: n or None for k, n in of.items()} for of in (sensors, counts))
            seen = {}
            if said:
                ref = reference(c)
                seen = {"coverage_24h": brief(coverage(c, parse_ts(window_for(who, c, 1)), ref, ref, Scope(
                    EVERYTHING, others=True, viewer_zones=may["zones"], hours=by_hour(who))))}
            return {"state": state, "next_step": step, "sensors": sensors, "events_24h": counts, **seen}

    @app.get("/api/setup")
    def setup(tz_override: str | None = Query(None, alias="tz"), who=Depends(admin), c: CoreService = Depends(core)):
        """What is left to set up, from stored data, with the exact next step. Reads only: it pairs and grants nothing.
        For admins, because its steps are commands on a node and admin forms."""
        return checklist(c, reference(c), zone(tz_override))

    @app.get("/api/sensors")
    def sensors(who=Depends(viewer_or_token), c: CoreService = Depends(core)):
        return c.sensor_status(reference(c), **heard_by(c, who))

    def forget_old(kept: dict, seconds: float) -> None:
        """Of answers kept for a while, as key -> (when, answer)."""
        for key, (at, _) in list(kept.items()):
            if not 0 <= time.monotonic() - at < seconds:
                kept.pop(key, None)

    STRIPS_S = 60.0
    strips: dict = {}  # what the strip depends on -> (when, value)

    @app.get("/api/sensors/timeline")
    def sensor_timeline(who=Depends(viewer_or_token), c: CoreService = Depends(core)):
        """The last 24 hours of each sensor in 15-minute cells, by when core received (ADR-0024)."""
        ref, may = reference(c), heard_by(c, who)
        # read once a minute however many viewers refresh; a new cell or a forgotten node reads again at once
        key = (ref.hour, ref.minute // nodecare.CELL_MIN, frozenset(c.forgotten_nodes()), *may.values())
        forget_old(strips, STRIPS_S)
        if key not in strips:
            strips[key] = time.monotonic(), nodecare.timeline(c, ref, **may)
        return strips[key][1]

    @app.get("/api/timeline")
    def period_timeline(hours: int = Query(24, ge=1, le=24 * 7), who=Depends(operator),
                        c: CoreService = Depends(core)):
        """Movement, radio levels, camera counts and registered devices of a period, side by side (ADR-0049)."""
        return timeline.timeline(c, reference(c), hours)

    @app.get("/api/unrecognized")
    def unrecognized_history(hours: int = Query(24, ge=1, le=24 * 30), who=Depends(operator),
                             c: CoreService = Depends(core)):
        """When something unregistered was on a node's network, how many at once, and where the node was (ADR-0048)."""
        return unrecognized.sightings(c, reference(c), hours)

    @app.get("/api/presence")
    def presence(who=Depends(operator), c: CoreService = Depends(core)):
        """Latest known state of each enrolled device. Withdrawn enrollments are not listed. `watching`: whether its
        sensor is reporting now (watched, not_watched, unknown); if it is not, the state is only the last one said."""
        latest: dict[tuple[str, str], dict] = {}
        with c.snapshot():
            for e in c.events("presence.enrolled_device"):
                latest[e["node_id"], e["metadata"]["enrollment_ref"]] = e
            shown = [(node, ref, e) for (node, ref), e in sorted(latest.items())
                     if not e["metadata"].get("withdrawn") and node not in c.forgotten_nodes()]
            now_ = watching(c, "presence.enrolled_device", {(node, e["sensor_id"]) for node, _, e in shown},
                            reference(c), NOW)
        return [{"ref": ref, "node_id": node, "present": e["metadata"]["present"], "since": e["timestamp"],
                 "watching": now_[node, e["sensor_id"]]} for node, ref, e in shown]

    @app.get("/api/adapters")
    def adapters(who=Depends(operator), c: CoreService = Depends(core)):
        """What each sensor is, as it last described itself. Read-only: settings live on the node."""
        state = {(v["node_id"], k.rsplit("/", 1)[-1]): v for k, v in c.sensor_status(reference(c)).items()}
        latest = c.latest_sensor_adapters()

        def health(n, s):
            if (n, s) not in state:
                return "unknown"
            return "silent" if state[n, s]["stale"] else state[n, s]["reported_state"]

        def enabled(n, s):  # judged on what the node last said, so a silent node does not look switched on
            return (n, s) not in state or state[n, s]["reported_state"] != "disabled"

        left_off = c.left_off()
        absent = {key for key, listed in c.sensor_options().items()
                  if any(o["option"] == ABSENT and o["chosen"] for o in listed)}
        return [{"node_id": n, "sensor_id": s, **e["metadata"], "described": e["timestamp"], "state": health(n, s),
                 "enabled": enabled(n, s), **({"absent": True} if (n, s) in absent else {}),
                 **({"left_off": True} if (n, s) in left_off else {})}
                for (n, s), e in sorted(latest.items()) if n not in c.forgotten_nodes()]

    # -- prepared settings of a sensor, chosen by name (ADR-0031) ------------
    @app.get("/api/sensor-options")
    def sensor_options(who=Depends(operator), c: CoreService = Depends(core)):
        """What the nodes offer to be chosen, by name and type. `real`: choosing it takes the password. `waiting`: a
        change of this sensor has no answer yet."""
        return [{"node_id": n, "sensor_id": s,
                 "choices": [{**o, "real": starts_real(o["option"], o["adapter"], o["synthetic"])} for o in listed],
                 "waiting": c.pending_touches(n, {"options": {s: ""}, "adapters": {s: {}}})}
                for (n, s), listed in c.sensor_options().items()]

    @app.get("/api/nodes/software")
    def node_software(who=Depends(operator), c: CoreService = Depends(core)):
        """The version of the server, and what each node says of its own (ADR-0037)."""
        return {"server": VERSION, "nodes": c.node_software()}

    def may_switch(c: CoreService, node: str, wanted: dict) -> None:
        """Only what the node itself has named, from what it runs now. The node checks all of it again."""
        said = next((n for n in c.node_software() if n["node_id"] == node), {})
        if not said.get("switchable"):
            raise HTTPException(422, "this node does not let the dashboard switch its version")
        if said["last_switch"] == "trying":
            raise HTTPException(409, "This node is switching its version now. Wait until it says how that ended.")
        if wanted["from"] != said["active"] or wanted["to"] not in (said["previous"], said["staged"]):
            raise HTTPException(409, "This node has other versions now. Look again.")

    def still_admin(request: Request, db: sqlite3.Connection | None = None) -> None:
        """The session may have been ended while the request ran: "sign out everywhere" has to stop that one too. `db`:
        to ask inside a transaction on the accounts, so that it cannot end before that is written."""
        who = auth.session(request.cookies.get(COOKIE, ""), db)
        if not who or who[1] != "admin":
            raise HTTPException(401, "not signed in")

    @app.get("/api/server")
    def server_state(who=Depends(admin), c: CoreService = Depends(core)):
        """The version of the server, and what the helper on it says, if there is one (ADR-0043)."""
        return {"version": VERSION, **ServerHelper(c).view(now())}

    @app.post("/api/server/requests")
    def server_request(request: Request, body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """Ask the helper on the server for a `backup`, for the `upgrade` to the version that was prepared there, or for
        the way `back` from the last upgrade. `target`: the id that `GET /api/server` gave with the version, empty for a
        backup. Takes the `password`, and the `code` of an account with a second step; both go no further. It is only
        written down here, and the helper decides."""
        password, code = body.pop("password", None), code_in(body)
        body.pop("code", None)
        if set(body) != {"action", "target"}:
            raise HTTPException(422, "send exactly these fields: action, target, password")
        try:
            helper = ServerHelper(c)
            helper.refuse(body["action"], body["target"], now())  # a code is good once: not for something refused then
            confirm_person(request, who, password, c, "to change the server", code)
            return {"id": helper.ask(**body, now=now(), actor=who["name"], guard=lambda: still_admin(request))}
        except NotNow as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/api/nodes")
    def nodes(who=Depends(operator_or_token), c: CoreService = Depends(core)):
        """Each node's last report about itself; null fields mean it never reported."""
        return c.node_status(reference(c), arrived_by=now())

    def previous_settings(c: CoreService, node: str, settings: dict, reading: dict) -> dict | None:
        """What the node had before this push (its last report, overlaid with its own applied commands that the
        report may not show yet), in the same vocabulary, so that the push can be reverted. None if any part is
        unknown: never reported, a camera with no zones (a push cannot make zones empty) or whose last report may not
        be all here yet, or an earlier command on the same sensors still waiting (it may yet be refused or expire, so
        what the node has is not known). `reading`: of the zones, the one that was checked."""
        if c.pending_touches(node, settings):
            return None
        prev: dict = {}
        # a report that is not all here yet says neither which zones and lines a camera has nor that it lost any
        heard = {s: at for (n, s), (at, whole) in AlertRules(c).heard_lately(reference(c)).items()
                 if n == node and whole}
        sent = c.commanded_settings(node, ("applied",), heard)
        enabled = {a["sensor_id"]: a["enabled"] for a in adapters(None, c) if a["node_id"] == node}
        enabled.update({s: v["enabled"] for s, v in sent["adapters"].items() if s in enabled})
        for sensor in settings.get("adapters", {}):
            if sensor not in enabled:
                return None
            prev.setdefault("adapters", {})[sensor] = {"enabled": enabled[sensor]}
        reported: dict[str, list] = {}
        for z in current_zones(c, reading):
            if z["node_id"] == node:
                reported.setdefault(z["sensor_id"], []).append({"name": z["zone"], "polygon": z["polygon"]})
        reported.update({s: zs for s, zs in sent["zones"].items() if s in reported})
        for sensor in settings.get("zones", {}):
            if sensor not in reported or sensor not in heard:
                return None
            prev.setdefault("zones", {})[sensor] = reported[sensor]
        if settings.get("lines"):
            # an older node says nothing of lines: it counts at none. Of a camera that is silent it is not known
            drawn: dict[str, list] = {s: [] for s in heard}
            for x in current_lines(c, reading):
                if x["node_id"] == node and x["sensor_id"] in drawn:
                    drawn[x["sensor_id"]].append({"name": x["line"], "points": x["points"]})
            drawn.update({s: xs for s, xs in sent["lines"].items() if s in drawn})
            if not drawn.keys() >= settings["lines"].keys():
                return None
            prev["lines"] = {sensor: drawn[sensor] for sensor in settings["lines"]}
        chosen = c.chosen(node)
        for sensor in settings.get("options", {}):
            if sensor not in chosen:
                return None
            if sent["options"].get(sensor, chosen[sensor]) != chosen[sensor]:
                return None  # the node applied another one: its list is still on the way, or it gave that up
            prev.setdefault("options", {})[sensor] = chosen[sensor]
        return None if validate_settings(prev) else prev

    @app.post("/api/nodes/{node}/settings/revert")
    def revert_settings(request: Request, node: str, body: dict = Body(...), who=Depends(admin),
                        c: CoreService = Depends(core)):
        """Put back what an applied push replaced, as a NEW command (ADR-0017): own sequence number, expiry and
        signature; the old command is never sent again. 404 unknown, 409 with a fixed reason if it cannot. A revert
        that starts a real sensor needs the `password`, and the `code` of an account with a second step (403)."""
        seq = body.get("seq")
        if not NODE_ID.fullmatch(node) or not isinstance(seq, int) or isinstance(seq, bool) or not 1 <= seq < 2**63:
            raise HTTPException(422, "node must be a node id and seq a command number")
        def checked() -> None:
            still_admin(request)
            if c.revert_blocker(node, seq) is None and one_name_twice(
                    c, node, c.replaced_by(node, seq)[1], AlertRules(c).zones_described(reference(c))):
                raise HTTPException(409, SAME_NAME)
        def send(rehearse: bool = False) -> int:
            return c.revert_command(node, seq, now(), who["name"], real=real, allowed=checked,
                                    rehearse=rehearse)
        try:
            if real := c.real_choices(node, c.replaced_by(node, seq)[1]):
                send(rehearse=True)  # a code is good once: not for something that is refused then
                confirm_person(request, who, body.get("password"), c, "to start a real sensor", code_in(body))
            back = send()
            return {"seq": back, "state": "pending", "reverts": seq}
        except Unrevertable as exc:
            raise HTTPException(404 if exc.code == "not_found" else 409, str(exc)) from None
        except StillWaiting as exc:
            raise HTTPException(409, str(exc)) from None
        except TooLarge as exc:
            raise HTTPException(422, str(exc)) from None
        except TooManyCommands as exc:
            raise HTTPException(429, str(exc)) from None

    @app.get("/api/pushes")
    def pushes(who=Depends(operator), c: CoreService = Depends(core)):
        """Each node's newest settings change and its result: applied, refused (with the node's reason), no answer
        yet, or timed out."""
        return c.push_results()

    @app.post("/api/nodes/{node}/settings")
    def push_settings(request: Request, node: str, settings: dict = Body(...), who=Depends(admin),
                      c: CoreService = Depends(core)):
        """Change a node's settings; they apply on the node as soon as it receives the command (ADR-0010).
        Closed vocabulary: switch adapters the node already has on or off, replace a camera's zones or its lines (409
        while it is not certain which it has: what is sent replaces them all), or choose by name what a sensor is, of
        what its node offers (ADR-0031). Or, alone, `release`: switch to another version that is on the node
        (ADR-0037); "applied" then says that the switch began. That, and a choice that starts a real sensor, needs the
        `password`, and the `code` of an account with a second step; both go no further. 409 too while an earlier
        change of the same sensor waits that this one may not be mixed with. Switching off never waits: it takes the
        place of what still waits for the same sensors.
        `started_from`, if given: {"zones": {sensor: stamp}, "lines": {sensor: stamp}}, the stamps that
        `GET /api/zones/drawn` gave with what the change was drawn from, one for each camera and kind in the change
        (else 422). 409, and nothing is sent, if the camera has others now, if it is not known which it has, or if
        somebody else's change of them has no answer yet. Without it the change replaces whatever the camera has. The
        answer has the `stamps` of what was sent."""
        started = settings.pop("started_from", None)
        password, code = settings.pop("password", None), code_in(settings)
        settings.pop("code", None)
        if {"real", "zones_for", "was"} & set(settings):  # the server's own word to the node, not the browser's
            raise HTTPException(422, "unknown or empty settings")
        if not NODE_ID.fullmatch(node) or not c.node_known(node):  # only ids that can hold a command key
            raise HTTPException(404, "unknown node")
        problem = validate_settings(settings)
        if problem:
            raise HTTPException(422, problem)
        if started is not None and not (isinstance(started, dict) and all(
                isinstance(stamps, dict) and all(isinstance(s, str) for s in stamps.values())
                for stamps in started.values()) and {k: set(v) for k, v in started.items()} == {
                k: set(settings[k]) for k in SHAPES if k in settings}):
            raise HTTPException(422, "started_from needs one stamp for each camera whose zones or lines are changed")
        known = {s for n, s in c.latest_sensor_adapters() if n == node}
        unknown = sorted({s for kind in ("adapters", "zones", "lines") for s in settings.get(kind, {})} - known)
        if unknown:
            raise HTTPException(422, "unknown sensor on that node")
        if options := settings.get("options"):
            offered = {(s, o["option"]) for (n, s), listed in c.sensor_options().items() if n == node for o in listed}
            if not offered.issuperset(options.items()):
                raise HTTPException(422, "the node does not offer this choice")
        drawn = {**settings.get("zones", {}), **settings.get("lines", {})}
        def replaced() -> dict | None:
            reading = certain_zones(c, node, drawn)
            if started:
                as_started(c, node, started, reading, who["name"])
            if drawn and one_name_twice(c, node, settings, reading):
                raise HTTPException(422, SAME_NAME)
            return previous_settings(c, node, settings, reading)
        def send(rehearse: bool = False) -> int:
            return c.queue_command(node, settings, now(), who["name"], previous=replaced,
                                   guard=lambda: still_admin(request), rehearse=rehearse)
        try:
            asked = None
            if options and (real := c.real_choices(node, settings)):
                settings, asked = {**settings, "real": real}, "to start a real sensor"
            elif release := settings.get("release"):  # always alone
                may_switch(c, node, release)
                asked = "to switch the version of a node"
            if asked:
                send(rehearse=True)  # a code is good once: not for something that is refused then
                confirm_person(request, who, password, c, asked, code)
            out = {"seq": send(), "state": "pending", **({"stamps": {
                kind: {s: stamp_of(node, s, kind, listed) for s, listed in settings[kind].items()}
                for kind in SHAPES if kind in settings}} if drawn else {})}
        except StillWaiting as exc:
            raise HTTPException(409, str(exc)) from None
        except TooLarge as exc:
            raise HTTPException(422, str(exc)) from None
        except TooManyCommands as exc:
            raise HTTPException(429, str(exc)) from None
        # Only said, never enforced: acting on a report that may be out of date could lock an admin out.
        if any(n["node_id"] == node and n["stale"] is False and n["remote_settings"] is False
               for n in c.node_status(reference(c))):
            out["pushes"] = "off"
        return out

    SLOW_S = 300.0  # drift and the RF baseline read weeks of data: kept this long (monotonic), not per request
    slow: dict = {}  # the zones a viewer may see, or None for all -> (when, value)

    def slow_checks(c: CoreService, zones: tuple | None = None) -> dict:
        """The baseline drift (real arrivals, last 120 days) and the learned RF baseline (real readings, 21 days)."""
        forget_old(slow, SLOW_S)
        if held := slow.get(zones):
            return held[1]
        ref = reference(c)
        try:
            seen = arrivals(c, ref - timedelta(days=120), ref, tz, False, zones)
            rf = unusual_bands(c.events("rf.band_power", since=format_ts(ref - timedelta(days=21)), synthetic=False,
                                        limit=200000), ref)
            value = {"drift": baseline_drift(seen.daily, seen.skip, today=ref.astimezone(tz).date()), "rf": rf}
        except Exception:  # noqa: BLE001 - an extra check must never take the needs-attention list down with it
            logging.getLogger("signalweave.api").exception("the baseline checks failed")
            value = {"drift": {"status": "not_enough_data"}, "rf": {"status": "not_enough_data", "cells": 0,
                                                                   "experimental": True, "items": []}}
        slow[zones] = time.monotonic(), value
        return value

    def attention_report(c: CoreService, zones: tuple | None = None) -> dict:
        """The list, and the advisories beside it (computed again each time; see signalweave_core.advisories)."""
        ref = reference(c)
        out, fault = storagewatch.attention(c, ref)
        out["advisories"] = (advisories.standing(c, out, Attention(c).silent_nodes(), fault, ref, disk_warn_bytes)
                             + advisories.drift_item(slow_checks(c, zones)["drift"])
                             + advisories.cert_items(os.environ, now()))
        return out

    @app.get("/api/attention")
    def attention(who=Depends(attention_reader), c: CoreService = Depends(core)):
        """What needs a person, grouped by node, in fixed wording (docs/DEPLOYMENT.md, Needs attention). A viewer is
        not given the advisories made from what only operators may read, nor since when a node or the server has a
        problem (`first_seen` is null): that tells when a status report came."""
        zones = allowed(c, who)["zones"]
        out = attention_report(c, zones)
        if who["role"] == "viewer":
            out["nodes"] = without_node_times(out["nodes"])
            out["advisories"] = advisories.for_viewer(out["advisories"], zones)
        return out

    @app.get("/api/rf/baseline")
    def rf_baseline(who=Depends(operator_or_token), c: CoreService = Depends(core)):
        """EXPERIMENTAL. Bands that are louder or quieter than usual for this hour, from stored `rf.band_power`
        readings only (real ones, last 21 days; kept up to 5 minutes). Fixed-template texts; no claim about hardware."""
        return slow_checks(c)["rf"]

    @app.post("/api/attention/ignore")
    def attention_ignore(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        hours = body.get("hours", 24)
        if type(hours) is not int or hours not in IGNORE_HOURS:
            raise HTTPException(422, "hours must be one of " + ", ".join(map(str, IGNORE_HOURS)))
        try:
            until = Attention(c).ignore(str(body.get("id", ""))[:64], hours, reference(c), who["name"], now())
        except KeyError:
            raise HTTPException(404, "no such issue") from None
        return {"ignored_until": format_ts(until)}

    @app.post("/api/attention/unignore")
    def attention_unignore(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        try:
            return {"removed": Attention(c).unignore(str(body.get("id", ""))[:64], now(), who["name"])}
        except KeyError:
            raise HTTPException(404, "no such issue") from None

    # -- saved alerts (ADR-0027) -------------------------------------------
    def alert_view(who: dict) -> dict:
        """What a role may know of: never an operator-only type, nor a zone that no sensor reports."""
        viewer_ = who["role"] == "viewer"
        return {"viewer": viewer_, "hidden": OPERATOR_ONLY if viewer_ else ()}

    WORD_S = 30.0  # every open page asks for the alerts every 10 seconds, and this reads the audit log
    words: dict = {}  # what the rules need to be watched -> (when, the word)
    CHANGES_S = 120.0  # a change is recorded far less often, and this reads up to a day
    changed: dict = {}  # (the span, what the rule needs to be watched) -> (when, the kinds of change)

    def alert_places(c: CoreService, who: dict) -> Callable[[], Places] | None:
        """For a limited account what tells the places that it is shown now; None for any other (ADR-0041). Asked only
        if a rule needs them: the open page polls, and to find them out takes reading the zone reports."""
        return None if who["places"] is EVERYWHERE else lambda: allowed(c, who)["zones"]

    def one_state(c: CoreService, who: dict):
        """For a limited account, which places are shown and what is in them are of one state. Not for the others: the
        list of problems, which only they may get, can write."""
        return nullcontext() if who["places"] is EVERYWHERE else c.snapshot()

    @app.get("/api/alerts")
    def alerts(who=Depends(anybody), c: CoreService = Depends(core)):
        """The saved rules and what matches them now. The open dashboard asks every 10 seconds, on every view. A
        limited account gets the rules of its places and what was seen there."""
        rules, ref = AlertRules(c), reference(c)

        def cameras_now(*scopes: Scope) -> str | None:
            forget_old(words, WORD_S)
            held = words.get(scopes)
            if held is None:
                held = words[scopes] = time.monotonic(), rules.cameras_now(ref, *scopes)
            return held[1]

        def changes_in(at: datetime, minutes: int, *scopes: Scope) -> list[str]:
            forget_old(changed, CHANGES_S)
            held = changed.get((minutes, scopes))
            if held is None:
                held = changed[minutes, scopes] = time.monotonic(), rules.changes_in(at, minutes, *scopes)
            return held[1]
        with one_state(c, who):
            return rules.current(ref, tz, **alert_view(who), places=alert_places(c, who), cameras_now=cameras_now,
                                 changes_in=changes_in)

    @app.get("/api/alerts/history")
    def alerts_history(days: int = Query(7, ge=1, le=90), who=Depends(history_reader),
                       c: CoreService = Depends(core)):
        """What the rules match in the stored data of the last `days` days of the site, today included."""
        ref = reference(c)
        since = local_midnight(ref.astimezone(tz).date() - timedelta(days - 1), tz)
        with one_state(c, who):
            return AlertRules(c).past(since, ref, tz, **alert_view(who), places=alert_places(c, who))

    @app.get("/api/alerts/choices")
    def alerts_choices(who=Depends(operator), c: CoreService = Depends(core)):
        """What a rule can be made of."""
        zones, lines = AlertRules(c).names_in_use(reference(c))
        return {"types": list(ACTIVITY_TYPES), "cooldowns": list(COOLDOWNS), "max_rules": MAX_RULES,
                "zones": sorted(zones), "lines": sorted(lines)}

    def save_rule(c: CoreService, body: dict, who: dict, rule_id: str | None = None) -> dict:
        try:
            return AlertRules(c).save(body, reference(c), now(), who["name"], rule_id)
        except KeyError:
            raise HTTPException(404, "no such rule") from None
        except TooManyRules:
            raise HTTPException(409, f"there can be {MAX_RULES} rules; delete one first") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/alerts/rules")
    def alert_rule_add(body: dict = Body(...), who=Depends(operator), c: CoreService = Depends(core)):
        return save_rule(c, body, who)

    @app.put("/api/alerts/rules/{rule_id}")
    def alert_rule_change(rule_id: str, body: dict = Body(...), who=Depends(operator), c: CoreService = Depends(core)):
        return save_rule(c, body, who, rule_id)

    @app.delete("/api/alerts/rules/{rule_id}")
    def alert_rule_remove(rule_id: str, who=Depends(operator), c: CoreService = Depends(core)):
        try:
            AlertRules(c).remove(rule_id, now(), who["name"])
        except KeyError:
            raise HTTPException(404, "no such rule") from None
        return {"removed": True}

    @app.put("/api/alerts/quiet")
    def alerts_quiet(body: dict = Body(...), who=Depends(operator), c: CoreService = Depends(core)):
        """`quiet`: null, or start and end in minutes of the site's day: no banner is shown between them."""
        if set(body) != {"quiet"}:
            raise HTTPException(422, "send quiet and nothing else")
        try:
            AlertRules(c).set_quiet(body["quiet"], now(), who["name"])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"quiet": body["quiet"]}

    # -- alerts that are sent (ADR-0028); core sends them, this process never connects to the address ----------------
    def delivery_change(change) -> None:
        try:
            change()
        except delivery.NoAddress:
            raise HTTPException(409, "there is nowhere to send to yet; an admin sets it") from None
        except delivery.Changed:
            raise HTTPException(409, "someone else changed where alerts go or switched sending on meanwhile. Look "
                                     "at what is there now, then save again") from None
        except KeyError:
            raise HTTPException(404, "no such rule") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/api/alerts/delivery")
    def alert_delivery(who=Depends(operator), c: CoreService = Depends(core)):
        """Whether and where alerts are sent. The path of the address and the token are never given out."""
        return delivery.Settings(c).report(now())

    @app.put("/api/alerts/delivery")
    def alert_delivery_save(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """`address` or `token` null: as it is. Another address drops the token unless one is given with it."""
        delivery_change(lambda: delivery.Settings(c).save(body, now(), who["name"]))
        return delivery.Settings(c).report(now())

    @app.delete("/api/alerts/delivery")
    def alert_delivery_remove(who=Depends(admin), c: CoreService = Depends(core)):
        delivery_change(lambda: delivery.Settings(c).remove(now(), who["name"]))
        return {"removed": True}

    @app.post("/api/alerts/delivery/test")
    def alert_delivery_test(who=Depends(admin), c: CoreService = Depends(core)):
        """Asks core to send a test. The result is in `GET /api/alerts/delivery` once `testing` is false."""
        delivery_change(lambda: delivery.Settings(c).test(now(), who["name"]))
        return {"testing": True}

    @app.put("/api/alerts/delivery/rules/{rule_id}")
    def alert_delivery_rule(rule_id: str, body: dict = Body(...), who=Depends(operator),
                            c: CoreService = Depends(core)):
        if set(body) != {"send"}:
            raise HTTPException(422, "send must be true or false, and nothing else")
        delivery_change(lambda: delivery.Settings(c).choose(rule_id, body["send"], now(), who["name"]))
        return {"send": body["send"]}

    # -- alerts by mail (ADR-0044): the same, with a mail server of the site in place of the address ------------------
    @app.get("/api/alerts/mail")
    def alert_mail(who=Depends(operator), c: CoreService = Depends(core)):
        """Whether alerts go out by mail. The password is never given out; the addresses only to admins."""
        return maildelivery.MailSettings(c).report(now(), admin=who["role"] == "admin")

    @app.put("/api/alerts/mail")
    def alert_mail_save(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """`password` null: as it is. Another server, port, security or user name needs it again."""
        delivery_change(lambda: maildelivery.MailSettings(c).save(body, now(), who["name"]))
        return maildelivery.MailSettings(c).report(now(), admin=True)

    @app.delete("/api/alerts/mail")
    def alert_mail_remove(who=Depends(admin), c: CoreService = Depends(core)):
        delivery_change(lambda: maildelivery.MailSettings(c).remove(now(), who["name"]))
        return {"removed": True}

    @app.post("/api/alerts/mail/test")
    def alert_mail_test(who=Depends(admin), c: CoreService = Depends(core)):
        """Asks core to send a test. The result is in `GET /api/alerts/mail` once `testing` is false."""
        delivery_change(lambda: maildelivery.MailSettings(c).test(now(), who["name"]))
        return {"testing": True}

    @app.put("/api/alerts/mail/rules/{rule_id}")
    def alert_mail_rule(rule_id: str, body: dict = Body(...), who=Depends(operator),
                        c: CoreService = Depends(core)):
        if set(body) != {"send"}:
            raise HTTPException(422, "send must be true or false, and nothing else")
        delivery_change(lambda: maildelivery.MailSettings(c).choose(rule_id, body["send"], now(), who["name"]))
        return {"send": body["send"]}

    @app.get("/api/nodes/forgotten")
    def nodes_forgotten(who=Depends(operator), c: CoreService = Depends(core)):
        return Attention(c).forgotten()

    def node_body(body: dict) -> str:
        node = body.get("node")
        if not isinstance(node, str) or not NODE_ID.fullmatch(node):
            raise HTTPException(422, "node must be a node id")
        return node

    @app.post("/api/nodes/forget")
    def nodes_forget(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """Leave a silent node out of the node views until it reports again (ADR-0024). Events are kept and the
        broker login stays: revoke it with scripts/init_secrets.py."""
        try:
            Attention(c).forget(node_body(body), reference(c), who["name"], now())
        except KeyError:
            raise HTTPException(404, "no such node") from None
        except StillReporting:
            raise HTTPException(409, "this node has reported recently; forget it once it is offline") from None
        return {"forgotten": True}

    @app.post("/api/nodes/restore")
    def nodes_restore(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        return {"restored": Attention(c).restore(node_body(body), now(), who["name"])}

    @app.post("/api/cameras/remove")
    def cameras_remove(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """This camera was removed, `at` a time between its last report (the default) and now: from then on nothing is
        missing without it (ADR-0029). It is expected again as soon as it reports."""
        node, sensor, at = node_body(body), body.get("sensor"), body.get("at")
        if not isinstance(sensor, str) or not NAME.fullmatch(sensor):
            raise HTTPException(422, "sensor must be a sensor id")
        if at is not None and not isinstance(at, str):
            raise HTTPException(422, "at must be a time")
        if at is not None:
            ts(at)  # 422 if it is no time
            at = parse_ts(at)
        try:
            ended = cameras.remove(c, node, sensor, at, reference(c), who["name"], now())
        except KeyError:
            raise HTTPException(404, "no such camera is expected") from None
        except cameras.StillThere:
            raise HTTPException(409, "this camera has reported recently; remove it once it is silent") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"removed": True, "at": format_ts(ended)}

    @app.get("/api/nodes/{node}/diagnostic")
    def node_diagnostic(node: str, who=Depends(operator), c: CoreService = Depends(core)):
        """What core has on record about a node, in fixed lines."""
        if not NODE_ID.fullmatch(node):
            raise HTTPException(422, "node must be a node id")
        try:
            return nodecare.diagnostic(c, node, reference(c), now())
        except KeyError:
            raise HTTPException(404, "no such node") from None

    @app.get("/api/attention/maintenance")
    def attention_maintenance(who=Depends(viewer), c: CoreService = Depends(core)):
        """What is in maintenance now, and the bounds (minutes) an admin may set."""
        low, high, default = MAINTENANCE_MINUTES
        return {"min_minutes": low, "max_minutes": high, "default_minutes": default,
                "items": Attention(c).maintenance(reference(c))}

    @app.post("/api/attention/maintenance")
    def attention_maintenance_set(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        low, high, default = MAINTENANCE_MINUTES
        minutes = body.get("minutes", default)
        if type(minutes) is not int or not low <= minutes <= high:
            raise HTTPException(422, f"minutes must be a whole number from {low} to {high}")
        node, sensor = body.get("node"), body.get("sensor") or ""
        if not isinstance(node, str) or not isinstance(sensor, str) or len(node) > 64 or len(sensor) > 64:
            raise HTTPException(422, "node must be a node id (and sensor, if given, a sensor id)")
        try:
            until = Attention(c).maintain(node, sensor, minutes, reference(c), who["name"], now())
        except KeyError:
            raise HTTPException(404, "no such node or sensor") from None
        return {"until": format_ts(until)}

    @app.post("/api/attention/maintenance/end")
    def attention_maintenance_end(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        node, sensor = body.get("node"), body.get("sensor") or ""
        if not isinstance(node, str) or not isinstance(sensor, str) or len(node) > 64 or len(sensor) > 64:
            raise HTTPException(422, "node must be a node id (and sensor, if given, a sensor id)")
        return {"removed": Attention(c).end_maintenance(node, sensor, now(), who["name"])}

    @app.get("/api/commands")
    def commands(who=Depends(operator), c: CoreService = Depends(core)):
        """Recent settings commands and whether the node has applied them."""
        out = c.commands(50)
        at = now()
        for cmd in out:  # how long a pending one has gone unanswered, so the dashboard can say what that may mean
            if cmd["state"] == "pending":
                cmd["waiting_s"] = max(0, int((at - parse_ts(cmd["issued"])).total_seconds()))
        return out

    def current_zones(c: CoreService, reading: dict | None = None) -> list[dict]:
        # Only the newest report of each camera, and only recent ones: a zone that was removed, masked or
        # replaced must not linger. `uncertain`: which report is the newest is not known, so these may not be its zones.
        # `reading`: what `zones_described` gave, if the caller has it already.
        reading = AlertRules(c).zones_described(reference(c)) if reading is None else reading
        forgotten, out = c.forgotten_nodes(), []
        rows = sorted((node, sensor, e["zone"], certain, e) for (node, sensor), (zones, certain) in reading.items()
                      if node not in forgotten for e in zones if e["event_type"] == "sensor.zones")
        for node, sensor, name, certain, e in rows:
            flat = e["metadata"]["polygon"]
            if len(flat) < 6:
                continue
            out.append({"node_id": node, "sensor_id": sensor, "zone": name, "described": e["timestamp"],
                        "polygon": [flat[i:i + 2] for i in range(0, len(flat) - 1, 2)],
                        **({} if certain else {"uncertain": True})})
        return out

    def current_lines(c: CoreService, reading: dict | None = None) -> list[dict]:
        """As `current_zones`, for the lines."""
        reading = AlertRules(c).zones_described(reference(c)) if reading is None else reading
        forgotten, out = c.forgotten_nodes(), []
        for (node, sensor), (said, certain) in sorted(reading.items()):
            for e in sorted(said, key=lambda e: e["zone"]):
                points = e["metadata"].get("points") or ()
                if e["event_type"] == "sensor.lines" and len(points) == 4 and node not in forgotten:
                    out.append({"node_id": node, "sensor_id": sensor, "line": e["zone"], "described": e["timestamp"],
                                "points": [points[:2], points[2:]], **({} if certain else {"uncertain": True})})
        return out

    def one_name_twice(c: CoreService, node: str, settings: dict, reading: dict) -> bool:
        """Whether a camera would have a zone and a line of one name after this change. What is sent for only one of the
        two is held against what the camera reports of the other. The node looks too, and it knows more."""
        for sensor in {*settings.get("zones", {}), *settings.get("lines", {})}:
            names = {"zones": {z["zone"] for z in current_zones(c, reading)
                               if (z["node_id"], z["sensor_id"]) == (node, sensor)},
                     "lines": {x["line"] for x in current_lines(c, reading)
                               if (x["node_id"], x["sensor_id"]) == (node, sensor)}}
            names |= {kind: {x["name"] for x in settings[kind][sensor]} for kind in ("zones", "lines")
                      if sensor in settings.get(kind, {})}
            if names["zones"] & names["lines"]:
                return True
        return False

    def stamp_of(node: str, sensor: str, kind: str, drawn: list[dict]) -> str:
        """A short stamp of the zones or lines of one camera, as they are shown and sent. Nothing else is in it, so
        whoever gets it has seen all it is made of. The points as a node reports them: to four digits."""
        said = sorted([x["name"], [[round(float(v), 4) + 0.0 for v in p] for p in x[SHAPES[kind]]]] for x in drawn)
        return hashlib.sha256(json.dumps([node, sensor, kind, said]).encode()).hexdigest()[:32]

    def drawn_now(c: CoreService, node: str, sensor: str, actor: str, reading: dict | None = None) -> dict:
        """What the editor starts from: the zones and lines of one camera, with a stamp of each kind if it is known
        which it has. `unknown` says why there is none: "silent", "uncertain", "unsaid" (an older node says nothing of
        lines) or "waiting" (somebody else's change has no answer yet). What this person sent last and has no answer to
        stands in place of what the camera reports, and its kind is in `sent`. Under one snapshot or lock."""
        rules, ref = AlertRules(c), reference(c)
        reading = rules.zones_described(ref) if reading is None else reading
        key, heard = (node, sensor), rules.heard_lately(ref)
        out: dict = {
            "zones": [{"name": z["zone"], "polygon": z["polygon"]} for z in current_zones(c, reading)
                      if (z["node_id"], z["sensor_id"]) == key],
            "lines": [{"name": x["line"], "points": x["points"]} for x in current_lines(c, reading)
                      if (x["node_id"], x["sensor_id"]) == key], "sent": [], "unknown": {}}
        if key not in heard or node in c.forgotten_nodes():
            out["unknown"] = dict.fromkeys(SHAPES, "silent")
        elif not (reading.get(key, ([], False))[1] and heard[key][1]):
            out["unknown"] = dict.fromkeys(SHAPES, "uncertain")
        elif key not in rules.lines_offered(ref):
            out["unknown"] = {"lines": "unsaid"}
        for who, said in c.unanswered_changes(node, now(), heard[key][0] if key in heard else ref):
            for kind in (k for k in SHAPES if sensor in said.get(k, {})):
                if who != actor:
                    out["unknown"].setdefault(kind, "waiting")
                elif kind not in out["unknown"]:
                    out[kind] = said[kind][sensor]
                    out["sent"] = sorted({*out["sent"], kind})
        out["stamps"] = {kind: stamp_of(node, sensor, kind, out[kind]) for kind in SHAPES if kind not in out["unknown"]}
        return out

    NOT_SENT = {
        "silent": "{camera} has not reported for more than two hours, so it is not known which {kind} it has. Nothing "
                  "was sent: it could have taken away what is there. Try again when the camera reports.",
        "uncertain": "It is not certain which {kind} {camera} has now, so nothing was sent.",
        "unsaid": "{camera} does not say that it can count at lines, so nothing was sent.",
        "waiting": "Somebody else's change of the {kind} of {camera} has no answer from the node yet, so nothing was "
                   "sent: it would have undone that change.",
        "changed": "The {kind} of {camera} were changed after you opened them, so nothing was sent: it would have "
                   "undone that change."}

    def as_started(c: CoreService, node: str, started: dict, reading: dict, actor: str) -> None:
        """409 if it is not known that a camera still has the zones or lines that the change was drawn from: what is
        sent replaces them all, so it would take away what was drawn meanwhile."""
        for sensor in sorted({s for stamps in started.values() for s in stamps}):
            there = drawn_now(c, node, sensor, actor, reading)
            for kind in (k for k in SHAPES if sensor in started.get(k, {})):
                why = there["unknown"].get(kind)
                if why or started[kind][sensor] != there["stamps"][kind]:
                    raise HTTPException(409, NOT_SENT[why or "changed"].format(kind=kind, camera=f"{node}/{sensor}"))

    def certain_zones(c: CoreService, node: str, sensors: list[str] | dict) -> dict:
        """409 if it is not certain which zones one of these cameras has now. The reading that says so: use what is in
        it, because another report may have come since."""
        said = AlertRules(c).zones_described(reference(c))
        for sensor in sorted(sensors):
            if not said.get((node, sensor), ([], True))[1]:
                raise HTTPException(409, f"It is not certain which zones or lines {node}/{sensor} has now, so "
                                         "they cannot be changed or tested. Wait for its next report (at most an "
                                         "hour) or restart the edge, then start again. If the node's clock is or was "
                                         "wrong, correct it; then this takes two hours.")
        return said

    @app.get("/api/zones")
    def zones(who=Depends(operator), c: CoreService = Depends(core)):
        """Property zones as last reported by each camera. Privacy masks are never reported. `uncertain`, only there if
        true: the camera may have other zones now, and the server refuses to change them."""
        return current_zones(c)

    @app.get("/api/lines")
    def lines(who=Depends(operator), c: CoreService = Depends(core)):
        """The lines that each camera last reported (experimental, ADR-0038): "in" is on the right hand of whoever goes
        from the first point to the second in the picture. `uncertain` as for the zones."""
        return current_lines(c)

    @app.get("/api/lines/cameras")
    def line_cameras(who=Depends(operator), c: CoreService = Depends(core)):
        """Which cameras can count at a line: `can` is "yes", "motion" (its detector knows no people or vehicles) or
        "older" (its node does not say that it can: its software is too old, or its first report is still to come)."""
        offered, forgotten = AlertRules(c).lines_offered(reference(c)), c.forgotten_nodes()
        return [{"node_id": node, "sensor_id": sensor, "can": "yes" if (node, sensor) in offered else
                 "motion" if e["metadata"].get("vehicle_events") is False else "older"}
                for (node, sensor), e in sorted(c.latest_sensor_adapters().items())
                if e["metadata"].get("vision_events") is True and node not in forgotten]

    @app.get("/api/zones/drawn")
    def zones_drawn(node: str = Query(max_length=64), sensor: str = Query(max_length=64), who=Depends(operator),
                    c: CoreService = Depends(core)):
        """The zones and lines of one camera to draw on, all of one moment, with the `stamps` that a change of them is
        sent with (`started_from`). A kind of which it is not known what the camera has is in `unknown` and has no
        stamp. A kind in `sent` is what the asker sent last: the node has not answered yet. 404 for a sensor that no
        node has described."""
        with c.snapshot():
            if (node, sensor) not in c.latest_sensor_adapters():
                raise HTTPException(404, "unknown sensor on that node")
            return drawn_now(c, node, sensor, who["name"])

    @app.get("/api/zones/presets")
    def zone_presets(who=Depends(operator)):
        """The closed list of ready-made zone shapes the editor offers (a starting point, adjusted by hand)."""
        return [{"name": n, "polygon": p} for n, p in ZONE_PRESETS.items()]

    def walk_reported(c: CoreService, reading: dict | None = None) -> dict[tuple[str, str], list[str]]:
        out: dict[tuple[str, str], list[str]] = {}
        for z in current_zones(c, reading):
            out.setdefault((z["node_id"], z["sensor_id"]), []).append(z["zone"])
        return out

    @app.get("/api/walktests")
    def walktests(who=Depends(operator), c: CoreService = Depends(core)):
        """Walk tests of cameras (experimental setup aid): per zone seen or not seen yet, counts only."""
        return {"note": WALK_NOTE, "walk_seconds": WALK_SECONDS,
                "tests": WalkTests(c).results(reference(c), walk_reported(c))}

    def camera_of(body: dict) -> tuple[str, str]:
        node, sensor = body.get("node"), body.get("sensor")
        if not isinstance(node, str) or not isinstance(sensor, str) or len(node) > 64 or len(sensor) > 64:
            raise HTTPException(422, "node and sensor must be ids")
        return node, sensor

    @app.post("/api/walktests")
    def walktest_start(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        node, sensor = camera_of(body)
        names = walk_reported(c, certain_zones(c, node, [sensor])).get((node, sensor))
        if not names:
            raise HTTPException(404, "that camera reports no zones")
        WalkTests(c).start(node, sensor, names, reference(c), who["name"], now())
        return {"tests": WalkTests(c).results(reference(c), walk_reported(c)), "note": WALK_NOTE,
                "walk_seconds": WALK_SECONDS}

    @app.post("/api/walktests/stop")
    def walktest_stop(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        node, sensor = camera_of(body)
        return {"stopped": WalkTests(c).stop(node, sensor, reference(c), who["name"])}

    # -- count checks (ADR-0030): none of these answers says what the camera counted while a check runs -------------
    def count_change(change):
        try:
            return change()
        except KeyError:
            raise HTTPException(404, "no such count check") from None
        except NotYours:
            raise HTTPException(403, "only the person who started a count check can tap for it") from None
        except Busy as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    def lines_reported(c: CoreService, reading: dict | None = None) -> dict[tuple[str, str], list[str]]:
        out: dict[tuple[str, str], list[str]] = {}
        for x in current_lines(c, reading):
            out.setdefault((x["node_id"], x["sensor_id"]), []).append(x["line"])
        return out

    @app.get("/api/countchecks")
    def countchecks(who=Depends(operator), c: CoreService = Depends(core)):
        return {"checks": CountChecks(c).results(now(), walk_reported(c), lines_reported(c)), "note": COUNT_NOTE}

    @app.post("/api/countchecks")
    def countcheck_start(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """`{node, sensor, zone, kind}`, or for one way of a line `{node, sensor, line, way, kind}`."""
        node, sensor = camera_of(body)
        at_line = "line" in body
        what, way, kind = "line" if at_line else "zone", body.get("way"), body.get("kind")
        name, kinds = body.get(what), tuple(COUNT_LINE_KINDS if at_line else COUNT_KINDS)
        if at_line and ("zone" in body or way not in COUNT_WAYS):
            raise HTTPException(422, "a check of a line names a line and a way, in or out, and no zone")
        if not at_line and "way" in body:
            raise HTTPException(422, "only a line has a way")
        if not isinstance(name, str) or kind not in kinds:
            raise HTTPException(422, f"{what} must be a {what}, and kind one of " + ", ".join(kinds))
        there = (lines_reported if at_line else walk_reported)(c, certain_zones(c, node, [sensor]))
        if name not in there.get((node, sensor), ()):
            raise HTTPException(404, f"that camera does not report this {what}")
        if c.latest_sensor_adapters().get((node, sensor), {}).get("metadata", {}).get("vehicle_events") is False:
            raise HTTPException(409, "This camera only sees motion, so it counts nothing yet. Switch its detector on.")
        return count_change(lambda: CountChecks(c).start(node, sensor, name, kind, now(), who["name"], way))

    @app.post("/api/countchecks/{check_id}/taps")
    def countcheck_taps(check_id: str, body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """Every 5 s, also without taps: `{elapsed_ms, taps: [{n, at_ms}], undo: [n]}`. Sending it again is harmless."""
        return count_change(lambda: CountChecks(c).contact(check_id, body, now(), who["name"]))

    @app.post("/api/countchecks/{check_id}/stop")
    def countcheck_stop(check_id: str, body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """The same body with the last taps, and `end_ms`, when it stopped; or `{}`: it ended at the last contact."""
        return count_change(lambda: CountChecks(c).stop(check_id, body, now(), who["name"]))

    @app.delete("/api/countchecks/{check_id}")
    def countcheck_delete(check_id: str, who=Depends(admin), c: CoreService = Depends(core)):
        count_change(lambda: CountChecks(c).delete(check_id, now(), who["name"]))
        return {"deleted": True}

    @app.get("/api/rf")
    def rf(hours: float = Query(24, gt=0, le=24 * 7), source: str = Query("all", pattern="^(all|real|simulated)$"),
           who=Depends(event_reader), c: CoreService = Depends(core)):
        """`source`: all (the default), real or simulated measurements only; `provenance` always counts both.
        `coverage`: when the radios were listening, also one that sent nothing in that time (ADR-0029)."""
        since, syn = window(c, hours), SOURCES[source]

        def thin(rows: list) -> list:
            """At most RF_POINTS rows spread over the whole window, always including the newest."""
            step = -(-len(rows) // RF_POINTS) or 1
            return rows[::-1][::step][::-1]

        with c.snapshot():
            powers, spectra = (c.events(t, since=since, synthetic=syn) for t in RADIO)
            ref = reference(c)
            seen = coverage(c, parse_ts(since), ref, ref, Scope(
                RADIO, others=True, synthetic=syn, viewer_zones=allowed(c, who)["zones"], hours=by_hour(who)))
        power: dict[str, list] = {}
        for e in powers:
            m = e["metadata"]
            power.setdefault(m["band"], []).append(
                [e["timestamp"], m["power_dbm"], m["noise_floor_dbm"], m["occupancy"]])
        spectrum: dict[str, list] = {}
        for e in spectra:
            m = e["metadata"]
            spectrum.setdefault(m["band"], []).append([e["timestamp"], m["bins_dbm"]])
        return {"source": source, "band_power": {k: thin(v) for k, v in power.items()},
                "spectrum": {k: thin(v) for k, v in spectrum.items()},
                "coverage": seen.as_json(),
                # by type, not "rf.": a count of sweep readings would tell a viewer that there was a sweep
                "provenance": {k: sum(c.synthetic_counts(since, t)[k] for t in RADIO) for k in ("real", "simulated")}}

    @app.get("/api/sweep")
    def sweep(seconds: int = Query(600, ge=1, le=600), who=Depends(operator), c: CoreService = Depends(core)):
        """EXPERIMENTAL (ADR-0047). What radios that are sweeping said lately: one row for each node, radio and band.
        `age_s`: how old the newest reading is, the time since it arrived plus the difference between its own time and
        its arrival (a late one is not the level now, and with a clock that is wrong nobody can tell).
        `points`: [arrival, level], in the order of arrival."""
        ref = now()
        rows: dict[tuple, dict] = {}
        for e, received in c.sweep_readings(format_ts(ref - timedelta(seconds=seconds))):
            m = e["metadata"]
            row = rows.setdefault((e["node_id"], e["sensor_id"], m["band"]), {
                "node": e["node_id"], "sensor": e["sensor_id"], "band": m["band"], "points": []})
            late = abs((parse_ts(received) - parse_ts(e["timestamp"])).total_seconds())
            row.update(age_s=max(0.0, (ref - parse_ts(received)).total_seconds()) + late,
                       band_count=m.get("band_count"), flags=e["quality"].get("flags", []),
                       simulated=bool(e["provenance"].get("synthetic")))
            row["points"].append([received, m["power_dbm"]])
        return {"rows": [rows[k] for k in sorted(rows)], "until": format_ts(ref),
                "countries": sorted(([code, name, plan] for code, (name, plan) in COUNTRIES.items()),
                                    key=lambda row: row[1])}

    @app.get("/api/storage")
    def storage(who=Depends(operator_or_token), c: CoreService = Depends(core)):
        """`database_bytes`: the file. `used_bytes`: what is in use, which `warn_bytes` is about. `reusable_bytes`:
        freed by deletes and filled first by new events; the file does not shrink. The last and `free_disk_bytes` are
        null where the store cannot say (PostgreSQL). A token without single events is not told how many there are of
        each kind: whoever asks often would see one come."""
        stats = c.storage_stats()
        if not who.get("events", True):
            del stats["events_by_type"], stats["events_by_source"]
        return {**stats, "warn_bytes": db_warn_bytes, "free_warn_bytes": disk_warn_bytes,
                "version": VERSION}

    def fresh_preview() -> Path:
        path = Path(preview_path) if preview_path else None
        if not path or not path.is_file() or time.time() - path.stat().st_mtime > PREVIEW_MAX_AGE_S:
            raise HTTPException(404, "no preview available")
        return path

    def sidecar(path: Path) -> dict:
        """The camera adapter's sidecar, or 404. It is a file: only its expected shape is believed."""
        side = Path(f"{path}{SIDECAR}")
        try:
            if time.time() - side.stat().st_mtime > PREVIEW_MAX_AGE_S or side.stat().st_size > SIDECAR_MAX_BYTES:
                raise HTTPException(404, "no detections available")
            data = json.loads(side.read_text())
        except (OSError, ValueError):
            raise HTTPException(404, "no detections available") from None
        if not isinstance(data, dict):
            raise HTTPException(404, "no detections available")
        return data

    @app.get("/api/preview")
    def preview(who=Depends(operator)):
        """Latest camera frame. The camera adapter writes it with privacy masks already applied."""
        return FileResponse(fresh_preview(), media_type="image/jpeg")

    @app.get("/api/preview/detections")
    def preview_detections(who=Depends(operator)):
        """Experimental overlay: boxes of the latest detections as numbers (0..1) and a class from a closed list.
        Behind the same guard as the frame: no fresh frame, no boxes. Never an image, an id or a track."""
        data = sidecar(fresh_preview())
        boxes = []
        for b in data.get("boxes", [])[:OVERLAY_MAX_BOXES] if isinstance(data.get("boxes"), list) else []:
            box = b.get("box") if isinstance(b, dict) else None
            if (isinstance(b, dict) and b.get("kind") in OVERLAY_KINDS and isinstance(box, list) and len(box) == 4
                    and all(type(v) in (int, float) and 0 <= v <= 1 for v in box)
                    and box[0] < box[2] and box[1] < box[3]):
                boxes.append({"kind": b["kind"], "box": [float(v) for v in box]})
        return {"note": OVERLAY_NOTE, "boxes": boxes}

    @app.get("/api/zones/suggestions")
    def zone_suggestions(who=Depends(operator), c: CoreService = Depends(core)):
        """Experimental: rectangles where activity tends to start, stop or pause, from coarse counts the camera
        adapter keeps in memory (never stored here). Fixed text, no accuracy claim."""
        data = sidecar(fresh_preview())
        if not valid_grid(data):
            raise HTTPException(404, "no detections available")
        existing = [z["polygon"] for z in current_zones(c)]
        return {"note": SUGGEST_NOTE, "window_hours": SUGGEST_HOURS, "suggestions": suggest(data, existing)}

    # -- administration ----------------------------------------------------
    # sign-ins, right or wrong, can be made by the thousand: `changes` leaves them out
    AUDIT_ABOUT = {"all": (), "accounts": ("account.", "auth."),
                   "changes": ("account.", *(f"auth.{x}" for x in ("password_", "second_step_", "recovery_")))}

    @app.get("/api/audit")
    def audit(limit: int = Query(200, ge=1, le=2000), before: int | None = Query(None, ge=1, le=2**63 - 1),
              about: str = Query("all", pattern="^(all|changes|accounts)$"), who=Depends(admin),
              c: CoreService = Depends(core)):
        """The newest records first. `next`: `before` for the older ones, null if there are none. `about`: only
        those of accounts and sign-ins, or only of changes of accounts, however many others lie between them."""
        records, older = c.audit_page(limit, before=before, prefixes=AUDIT_ABOUT[about])
        return {"chain_intact": c.verify_audit(), "records": records, "next": older}

    CONFIRMATION = ("dry_run", "confirm", "expect", "as_of")

    def confirmed_retention(body: dict, word: str, preview, change):
        """The one rule for every request that can shorten how long data is kept: count, then confirm that count."""
        try:
            if body.get("dry_run") is True:
                return {"dry_run": True, **preview()}
            expect, as_of = body.get("expect"), body.get("as_of")
            return change({"confirm": body.get("confirm") == word, "expect": expect if type(expect) is int else None,
                           "as_of": None if as_of is None else ts(str(as_of))})
        except privacy_surface.LevelNeedsConfirm as exc:
            raise HTTPException(409, f"{exc}; it would delete {exc.preview['count']} records now") from None
        except privacy_surface.ForgetChanged as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/api/retention")
    def retention(who=Depends(operator), c: CoreService = Depends(core)):
        return c.retention.days

    @app.put("/api/retention")
    def set_retention(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """Days per category; a category that is left out stays as it is. `dry_run`: what this would delete at the next
        sweep; changes nothing. Keeping any category for less time needs `confirm: "retention"`, `expect` (the
        dry-run count) and `as_of` (when it was counted), like the level. Keeping it for longer does not."""
        days = {k: v for k, v in body.items() if k not in CONFIRMATION}
        return confirmed_retention(
            body, "retention", lambda: privacy_surface.retention_change_preview(c, days, now()),
            lambda given: privacy_surface.change_retention(c, days, now(), who["name"], **given)["days"])

    @app.get("/api/export")
    def export(request: Request, who=Depends(admin), format: str = Query("jsonl", pattern="^(jsonl|csv)$"),
               sel: history.Selection = Depends(selection), when=Depends(period),
               rows: str | None = Query(None, alias="coverage", pattern="^rows$")):
        """The events of a day or range that pass the filters, streamed: a year does not have to fit in memory. The
        audit log gets a record before the first event leaves, and one with the row count when the export is over,
        `complete` or not. If events are deleted before they were read, the answer breaks off (409 if none has left
        yet), so what was received does not look whole. It breaks off too when the session that asked has ended.
        `coverage=rows`: the file begins with rows that say when nobody was watching (ADR-0029); they are not counted as
        events. The header `X-SignalWeave-Coverage` has the state."""
        # a connection of its own: it is used after this function has returned
        c = CoreService(db_path, profile=profile, check_same_thread=False, backfill=False)
        sent, token = {"rows": 0, "complete": False}, request.cookies.get(COOKIE, "")

        def counted(batches):
            for events in batches:
                if not auth.session(token):
                    raise SessionEnded
                sent["rows"] += len(events)
                yield events
            sent["complete"] = True

        def done() -> None:
            try:
                c.audit(now(), "data.exported", {**what, **sent})
            finally:
                c.close()

        try:
            colors = {k: v for k, v in (("upper_color", sel.upper_color), ("lower_color", sel.lower_color)) if v}
            what = {**colors, "by": who["name"], "since": sel.since, "until": sel.until, "format": format,
                    **privacy_surface.recorded_filters(c, since=sel.since, until=sel.until, node=sel.node,
                                                       sensor=sel.sensor, zone=sel.zone),
                    **({"type": sel.event_type if sel.event_type in EVENT_TYPES else True} if sel.event_type else {}),
                    **({"source": "simulated" if sel.synthetic else "real"} if sel.synthetic is not None else {})}
            watched: dict = {}
            batches = history.batches(c, sel, beside=lambda: watched.update(
                history.watched(c, sel, reference(c), by_hour(who)).as_json(limit=None)))
            head = next(batches, None)  # a store that cannot be read is an error answer, not a cut-off file
            c.audit(now(), "data.export_started", what)
        except history.EventsDeleted as exc:
            c.close()
            raise HTTPException(409, str(exc)) from None
        except BaseException:
            c.close()
            raise
        first = [coverage_rows(watched, {**colors,
            "type": sel.event_type, "node": sel.node, "sensor": sel.sensor, "zone": sel.zone,
            "source": {None: "all", False: "real", True: "simulated"}[sel.synthetic]}, when[2])] if rows else []
        out = chain(first, counted(chain([head] if head else [], batches)))
        return ClosingStream(as_csv(out, when[2]) if format == "csv" else jsonl(out), done,
                             media_type=FORMATS[format],
                             headers={"Content-Disposition": f"attachment; filename=signalweave.{format}",
                                      "X-SignalWeave-Coverage": "; ".join([watched["state"], *(
                                          f"{k}={watched[k]}" for k in ("watched_s", "length_s"))])})

    building = threading.Lock()  # one bundle at a time: each needs room on disk for all of its period

    @app.get("/api/handover")
    def handover_bundle(request: Request, who=Depends(admin), when=Depends(period)):
        """What was recorded in a day or range, as a zip to hand over (ADR-0050). It is built whole before the first
        byte leaves and recorded in the audit log, with the checksum of its manifest. 409 if events of the period
        were deleted while it was built; 429 while another is being built."""
        since, until, z = when
        if parse_ts(since) >= parse_ts(until):
            raise HTTPException(422, "until must be after since")
        if not building.acquire(blocking=False):  # held until the file is sent, so there is one copy at most
            raise HTTPException(429, "another bundle is being made; try again when it is done")
        work, token = None, request.cookies.get(COOKIE, "")

        def over() -> None:
            if work:
                work.remove()
            building.release()

        def still_allowed() -> None:
            if not auth.session(token):
                raise HTTPException(401, "not signed in")

        try:
            work = WorkFolder(db_path)
            c = CoreService(db_path, profile=profile, check_same_thread=False, backfill=False)
            try:
                bundle, detail = handover.build(c, work.path, since, until, tz=z, now=now(), by=who["name"],
                                                still_allowed=still_allowed)
                still_allowed()
                c.audit(now(), "data.handover", detail)
            finally:
                c.close()
        except BaseException as exc:
            over()
            if isinstance(exc, history.EventsDeleted):
                raise HTTPException(409, str(exc)) from None
            if isinstance(exc, handover.HandoverError):
                raise HTTPException(507, str(exc)) from None
            raise
        return ClosingFile(bundle, done=over, media_type="application/zip", filename="signalweave-handover.zip")

    REPORT_DAYS = 400

    @app.get("/api/report")
    def report(since: Day, until: Day, by: str = Query("day", pattern="^(day|week)$"),
               source: str = Query("real", pattern="^(real|simulated)$"),
               tz_override: str | None = Query(None, alias="tz"), who=Depends(figure_reader),
               c: CoreService = Depends(core)):
        """A CSV file of the visits in each day or ISO week from the day `since` up to the day `until`, which is not
        in it: a row for the site, one for each zone and one for each line, with what was watched (ADR-0029). Weeks are
        always whole. A count that is not known is an empty cell. Real and simulated events are never in one file."""
        z, at = zone_for(who, tz_override), reference(c)
        try:
            first, end = date.fromisoformat(since or ""), date.fromisoformat(until or "")
            asked = periods(first, end, by, at, z) if 0 < (end - first).days <= REPORT_DAYS else None
        except (ValueError, OverflowError):
            raise HTTPException(422, "no such day") from None
        if asked is None:
            raise HTTPException(422, f"until must be 1 to {REPORT_DAYS} days after since")
        with c.snapshot():
            rows = totals(c, asked, at, z, bool(SOURCES[source]), allowed(c, who)["zones"], by_hour(who))
        def told() -> None:
            c.audit(now(), "data.report", {"by": who["name"], "since": since, "until": until, "timezone": str(z),
                                           "period": by, "source": source})
        if "token" in who:  # a script may ask every minute
            if not api_tokens.once_a_day(f"report:{who['token']}", "", told):
                raise HTTPException(503, NOT_NOW)
        else:
            told()
        name = "-".join(["signalweave", "weekly" if by == "week" else "daily",
                         *([asked[0].name, "to", asked[-1].name] if asked else [])]) + ".csv"
        return Response(report_csv(rows, format_ts(now())), media_type=FORMATS["csv"],
                        headers={"Content-Disposition": f"attachment; filename={name}"})

    @app.post("/api/delete")
    def delete(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        if body.get("confirm") != "delete":
            raise HTTPException(422, "set confirm to 'delete'")
        simulated_only = body.get("simulated_only", False)
        if not isinstance(simulated_only, bool):  # never guessed: the other reading deletes more
            raise HTTPException(422, "simulated_only must be true or false")
        removed = c.delete_events(now(), who["name"], since=ts(str(body.get("since"))),
                                  until=ts(str(body.get("until"))), prefix=str(body.get("prefix", ""))[:64],
                                  simulated_only=simulated_only)
        return {"removed": removed}

    # -- privacy surface (ADR-0022) ----------------------------------------
    @app.get("/api/privacy")
    def privacy(who=Depends(viewer), c: CoreService = Depends(core)):
        """What this install stores and for how long, computed from its settings, as fixed sentences."""
        stated = privacy_surface.statement(c, now(), profile, preview=bool(preview_path))
        return {**stated, "levels": list(privacy_surface.LEVELS)}

    @app.put("/api/privacy/level")
    def privacy_level(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """`dry_run`: what the level would delete at the next sweep; changes nothing. Lowering the level needs
        `confirm: "level"`, `expect` (the dry-run count) and `as_of` (when it was counted). Raising it does not."""
        level = str(body.get("level"))
        return confirmed_retention(
            body, "level", lambda: privacy_surface.level_preview(c, level, now()),
            lambda given: privacy_surface.set_retention_level(c, level, now(), who["name"], **given))

    @app.get("/api/privacy/consents")
    def privacy_consents(who=Depends(operator), c: CoreService = Depends(core)):
        privacy_surface.clock(c, now(), advance=True)  # a reading for the consent clock (a new install needs two)
        return privacy_surface.consents_view(c, now())

    @app.post("/api/privacy/consent")
    def privacy_consent(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """Give a sensor a consent deadline, or renew one. Renewing does not switch a stopped sensor back on."""
        node, sensor, days = body.get("node_id"), body.get("sensor_id"), body.get("days")
        if not isinstance(node, str) or not isinstance(sensor, str) or isinstance(days, bool) \
                or not isinstance(days, int):
            raise HTTPException(422, "node_id, sensor_id and days are required")
        try:
            return privacy_surface.set_consent(c, node, sensor, days, now(), who["name"])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/privacy/consent/clear")
    def privacy_consent_clear(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        node, sensor = body.get("node_id"), body.get("sensor_id")
        if not isinstance(node, str) or not isinstance(sensor, str):
            raise HTTPException(422, "node_id and sensor_id are required")
        try:
            privacy_surface.clear_consent(c, node, sensor, now(), who["name"])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"cleared": True}

    @app.post("/api/privacy/forget")
    def privacy_forget(body: dict = Body(...), who=Depends(admin), c: CoreService = Depends(core)):
        """Delete data for a time range and/or a sensor and/or a zone. Without `confirm` it only counts; with
        confirm "forget" it needs `expect`, the count it returned, and refuses if the data changed since."""
        def opt(name: str, fn=lambda v: v):
            v = body.get(name)
            if v in (None, ""):
                return None
            if not isinstance(v, str):
                raise HTTPException(422, f"{name} must be text")
            return fn(v)
        crit = {"since": opt("since", ts), "until": opt("until", ts), "sensor": opt("sensor"), "zone": opt("zone")}
        try:
            counted = privacy_surface.forget_count(c, **crit)
            if body.get("confirm") is None:
                return {"dry_run": True, **counted, "not_removed": privacy_surface.not_removed(crit["zone"])}
            expect = body.get("expect")
            if body["confirm"] != "forget" or isinstance(expect, bool) or not isinstance(expect, int):
                raise HTTPException(422, "set confirm to 'forget' and expect to the counted number")
            removed = privacy_surface.forget(c, now(), who["name"], expect=expect, **crit)
            return {"dry_run": False, "removed": removed, "not_removed": privacy_surface.not_removed(crit["zone"])}
        except privacy_surface.ForgetChanged as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/metrics")
    def metrics(request: Request, c: CoreService = Depends(core)):
        given = request.headers.get("authorization", "").encode()
        if not metrics_token or not hmac.compare_digest(given, f"Bearer {metrics_token}".encode()):
            raise HTTPException(404)
        # the fixed token: from where it was used, once a day for each of a few addresses, beside the answer
        ip = address(request)
        try:
            api_tokens.try_once_a_day("used:metrics", ip, lambda: record("metrics.used", {"from": ip}))
        except sqlite3.Error as exc:  # no scrape fails because the accounts file cannot be read
            logging.getLogger("signalweave.api").warning("use of the metrics token was not noted (%s)",
                                                         type(exc).__name__)
        s = c.storage_stats()
        lines = [f'signalweave_build_info{{version="{VERSION}"}} 1',  # server_upkeep.py asks this after an upgrade
                 f"signalweave_database_bytes {s['database_bytes']}",
                 f"signalweave_database_used_bytes {s['used_bytes']}",
                 f"signalweave_database_warn_bytes {db_warn_bytes}",
                 f"signalweave_storage_free_warn_bytes {disk_warn_bytes}",
                 f"signalweave_audit_records {s['audit_records']}"]
        lines += ["# HELP signalweave_events Rows stored now. They count records, not activity: retention and "
                  "deletions lower them."]
        lines += [f'signalweave_events{{event_type="{t}",source="{"simulated" if syn else "real"}"}} {n}'
                  for t, syn, n in s["events_by_source"] if t != "rf.sweep"]  # a token is not told of a search
        stale = sum(v["stale"] for v in c.sensor_status(reference(c)).values() if not v["synthetic"])
        lines.append(f"signalweave_sensors_stale {stale}")
        ref = reference(c)
        cameras_seen = coverage(c, ref - timedelta(hours=24), ref, ref, Scope(COUNTED, synthetic=False))
        times = cameras_seen.times.seconds()
        lines += ["# HELP signalweave_coverage_seconds Seconds of the last 24 hours in which the real cameras were all "
                  "watched, one was not, or that is not known."]
        lines += [f'signalweave_coverage_seconds{{state="{state}"}} {times[f"{state}_s"]}'
                  for state in ("watched", "not_watched", "unknown")]
        lines += ["# HELP signalweave_camera_setup_changes Changes of the last 24 hours to the real cameras, "
                  "their zones and lines, that are on record. Counts before and after one may not compare.",
                  f"signalweave_camera_setup_changes {len(cameras_seen.changes)}"]
        of_radios = Scope(RADIO, others=True, known=True, synthetic=False)
        radios = coverage(c, ref - timedelta(hours=24), ref, ref, of_radios)
        if radios.sensors:  # absent without a real radio: 24 hours "unknown" would say that one is expected
            heard = radios.times.seconds()
            lines += ["# HELP signalweave_radio_coverage_seconds Seconds of the last 24 hours in which the real radios "
                      "were all listening, one was not, or that is not known."]
            lines += [f'signalweave_radio_coverage_seconds{{state="{state}"}} {heard[f"{state}_s"]}'
                      for state in ("watched", "not_watched", "unknown")]
        report = attention_report(c)
        for name, value in (("signalweave_database_reusable_bytes", s["reusable_bytes"]),
                            ("signalweave_storage_free_bytes", s["free_disk_bytes"]),
                            ("signalweave_storage_writable",
                             int(all(a["cause"] != "server_storage" for a in report["advisories"])))):
            if value is not None:
                lines.append(f"{name} {value}")
        rf = slow_checks(c)["rf"]
        per_node: dict[str, int] = {}
        for i in rf["items"]:
            per_node[i["node"]] = per_node.get(i["node"], 0) + 1
        lines += opsmetrics.lines(report, progress_for(c), report["advisories"], per_node if rf["cells"] else None)
        return PlainTextResponse("\n".join(lines) + "\n")

    # -- dashboard ---------------------------------------------------------
    @app.get("/")
    def index():
        return HTMLResponse((STATIC / "index.html").read_text(encoding="utf-8").replace('content="PAGE"',
                                                                                        f'content="{PAGE}"', 1))

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def app_from_env() -> FastAPI:
    env = os.environ
    token_file = env.get("SW_METRICS_TOKEN_FILE")
    return create_app(
        env.get("SW_DB_PATH", "/data/core.db"), env.get("SW_AUTH_DB", "/data/auth.db"),
        profile=env.get("SW_PROFILE", "production"),
        secure_cookie=env.get("SW_COOKIE_INSECURE") != "1",
        allowed_hosts=tuple(h.strip() for h in env.get("SW_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")),
        tz_name=env.get("SW_TIMEZONE", "UTC"),
        metrics_token=Path(token_file).read_text().strip() if token_file else None,
        preview_path=env.get("SW_PREVIEW_PATH"),
        journey_path=env.get("SW_JOURNEY_DB"),
        db_warn_bytes=int(env.get("SW_DB_WARN_MB", "2048")) * 1_000_000,
        disk_warn_bytes=advisories.disk_warn_bytes(env))
