"""Azure Functions entry point: the scheduled syncs and the API MeckMap calls."""
import json
import logging
import os

import azure.functions as func
import psycopg

from meckdb import county, mls
from meckdb.__main__ import init

app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)
log = logging.getLogger("meckdb").info


_ready = False


def _conn():
    """Connect; on the first use after a start, create or update the tables."""
    global _ready
    conn = psycopg.connect(os.environ["DATABASE_URL"])
    if not _ready:
        init(conn)
        _ready = True
    return conn


# County layers: every 15 minutes, carry on whatever is due for up to 8 minutes.
@app.timer_trigger(schedule="0 */15 * * * *", arg_name="t", run_on_startup=False)
def county_tick(t: func.TimerRequest) -> None:
    with _conn() as conn:
        county.tick(conn, budget_seconds=480, log=log)


# MLS Grid: once an hour. With nothing new this is a single request.
@app.timer_trigger(schedule="0 7 * * * *", arg_name="t", run_on_startup=False)
def mls_tick(t: func.TimerRequest) -> None:
    with _conn() as conn:
        try:
            mls.sync(conn, budget_seconds=480, log=log)
        except mls.Stop as e:
            log(f"mls: stopped: {e}")


def _user(req):
    """Signed-in user's email, set by App Service authentication. Only trusted
    when authentication is switched on (AUTH_ENABLED), because without it a
    caller could type the header themselves."""
    if os.environ.get("AUTH_ENABLED", "").lower() != "true":
        return None
    return (req.headers.get("X-MS-CLIENT-PRINCIPAL-NAME") or "").strip().lower() or None


def _in(user, setting):
    allowed = {u.strip().lower() for u in os.environ.get(setting, "").split(",") if u.strip()}
    return bool(user) and user in allowed


def _json(body, status=200):
    return func.HttpResponse(json.dumps(body, default=str), status_code=status,
                             mimetype="application/json", headers={"Cache-Control": "private, no-store"})


def _guard(req):
    user = _user(req)
    if not _in(user, "APP_USERS"):
        return None, _json({"error": "not signed in as a MeckMap user"}, 403)
    return user, None


@app.route(route="glance/{pid}", methods=["GET"])
def glance(req: func.HttpRequest) -> func.HttpResponse:
    user, deny = _guard(req)
    if deny:
        return deny
    with _conn() as conn:
        row = conn.execute("select glance(%s, %s)", (req.route_params["pid"], _in(user, "MLS_USERS"))).fetchone()
    return _json(row[0]) if row[0] else _json({"error": "parcel not found"}, 404)


@app.route(route="search", methods=["GET"])
def search(req: func.HttpRequest) -> func.HttpResponse:
    user, deny = _guard(req)
    if deny:
        return deny
    q = (req.params.get("q") or "").strip().upper()
    if len(q) < 3:
        return _json([])
    with _conn() as conn:
        rows = conn.execute(
            "select distinct c.pid, c.address, z.zip from parcel_cama c left join parcel_zoning z using (pid) "
            "where c.pid = %s or c.address like %s order by c.address limit 25", (q, q + "%")).fetchall()
    return _json([{"pid": p, "address": a, "zip": z} for p, a, z in rows])


@app.route(route="status", methods=["GET"])
def status(req: func.HttpRequest) -> func.HttpResponse:
    user, deny = _guard(req)
    if deny:
        return deny
    with _conn() as conn:
        rows = conn.execute("select source, rows_last_run, last_finished, cursor is not null, last_error "
                            "from sync_state order by source").fetchall()
    return _json([{"source": s, "rows": r, "last_finished": f, "running": c, "error": e}
                  for s, r, f, c, e in rows])
