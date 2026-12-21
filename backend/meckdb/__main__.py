"""Command line: python -m meckdb <init|county|mls|status|glance>

  init                  create or update the tables and functions
  county [layer]        work on county layers that are due (or one named layer)
  mls                   pull MLS changes since the watermark
  status                where every source stands
  glance <pid>          print the at-a-glance bundle for a parcel

The database comes from DATABASE_URL (a libpq connection string).
"""
import json
import os
import pathlib
import sys

import psycopg

from . import county, mls
from .layers import ddl

SQL_DIR = pathlib.Path(__file__).resolve().parent.parent / "sql"


def connect():
    return psycopg.connect(os.environ["DATABASE_URL"])


def init(conn):
    conn.execute((SQL_DIR / "schema.sql").read_text())
    conn.execute(ddl())
    conn.execute((SQL_DIR / "glance.sql").read_text())
    conn.commit()


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "status"
    budget = int(os.environ.get("BUDGET_SECONDS", "480"))
    with connect() as conn:
        if cmd == "init":
            init(conn)
            print("database ready")
        elif cmd == "county":
            county.tick(conn, budget, only=argv[2] if len(argv) > 2 else None)
        elif cmd == "mls":
            try:
                pages = os.environ.get("MLS_MAX_PAGES")
                mls.sync(conn, budget, max_pages=int(pages) if pages else None)
            except mls.Stop as e:
                print("mls: stopped:", e)
        elif cmd == "glance":
            row = conn.execute("select glance(%s, %s)", (argv[2], "--mls" in argv)).fetchone()
            print(json.dumps(row[0], indent=1, default=str))
        else:
            for r in conn.execute("select source, run_id, cursor is not null, rows_last_run, last_finished, "
                                  "watermark, last_error from sync_state order by source"):
                print(*r, sep=" | ")


if __name__ == "__main__":
    main(sys.argv)
