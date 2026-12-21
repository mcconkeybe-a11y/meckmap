"""Timers for the data plant, as a Blueprint the MeckMap Function App registers with one line:

    from jcb_data.functions import bp as jcb_bp
    app.register_functions(jcb_bp)

Settings it reads (the first two already exist for the MLS job):
    MECKMAP_DRIVE_ID       MeckMap site Documents library
    MECKMAP_STATE_ACCOUNT  private storage account (meckmapsyncd5e5d6); container MECKMAP_STATE_CONTAINER (mls-data)
    JCB_COUNTY_OFF=1       pause the county pulls without a redeploy
Schedules are UTC. Eastern times below are standard time (add an hour in summer).
"""
import json
import logging
import os

import azure.functions as func

from . import comps, county
from .arcgis import County
from .storage import BlobStore, SharePointStore, graph_token, storage_token

bp = func.Blueprint()
log = logging.getLogger("jcb_data")


def _blob():
    return BlobStore(os.environ["MECKMAP_STATE_ACCOUNT"], os.environ.get("MECKMAP_STATE_CONTAINER", "mls-data"),
                     storage_token())


def _sharepoint(folder):
    return SharePointStore(os.environ["MECKMAP_DRIVE_ID"], folder, graph_token())


# County layers: every 20 minutes from 1:00 to 5:40 AM Eastern, each run up to 8 minutes.
# Nothing here talks to MLS Grid.
@bp.timer_trigger(schedule="0 */20 6-10 * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
def jcb_county_tick(timer: func.TimerRequest) -> None:
    if os.environ.get("JCB_COUNTY_OFF") == "1":
        return
    log.info("jcb county: %s", json.dumps(county.tick(_blob(), _sharepoint(""), County(), budget_seconds=480)))


# Comps file: 7:00 AM Eastern, after the 6:15 MLS job has saved its raw pages. No MLS Grid requests.
@bp.timer_trigger(schedule="0 0 12 * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
def jcb_comps_daily(timer: func.TimerRequest) -> None:
    log.info("jcb comps: %s", json.dumps(comps.run(_blob(), _sharepoint(os.environ.get("MECKMAP_FOLDER", "MLS")))))


# One-off check from the portal (Code + Test > Run): can Azure reach the county server?
@bp.route(route="jcb-county-check", auth_level=func.AuthLevel.FUNCTION, methods=["GET", "POST"])
def jcb_county_check(req: func.HttpRequest) -> func.HttpResponse:
    try:
        body = {"ok": True, "counts": county.check(County())}
    except Exception as e:
        body = {"ok": False, "error": str(e)[:500]}
    return func.HttpResponse(json.dumps(body), mimetype="application/json")
