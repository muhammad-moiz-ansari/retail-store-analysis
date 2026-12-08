"""Prepare the LOCAL demo database: schema, demo accounts, one synthetic store day, aisle-relay roster, dashboard config.

Run by scripts/demo.sh with DATABASE_URL pointing at a local PostgreSQL database. Idempotent: a rerun rebuilds the
synthetic day and rewrites the config, and leaves accounts alone. Refuses a non-local database, so it can never
touch the team's shared one.
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.aisle_relay import setup_demo  # noqa: E402
from backend.database import connect, initialize  # noqa: E402
from backend.events import fixtures  # noqa: E402
from backend.events.ingest import validate  # noqa: E402
from backend.prepare_demo import build_config  # noqa: E402

CONFIG = Path(__file__).resolve().parents[1] / "data" / "outputs" / "demo" / "analytics.json"


def main() -> None:
    with connect() as conn:
        initialize(conn)
        accounts = setup_demo(conn)  # also seeds defaults; exits if the database is not local
        counts = fixtures.generate(conn)
        problems = validate(conn)
        if problems:
            raise SystemExit("Fixture day failed validation:\n" + "\n".join(problems))
        manager = conn.execute("SELECT id FROM users WHERE email = %s", (accounts[0],)).fetchone()["id"]
    start = fixtures.OPEN
    run = {"store_id": fixtures.STORE, "camera_ids": ["c1", "c2", "c3"], "zone_ids": [f"z{i}" for i in range(1, 7)],
           "home_zone": "z3", "start": start, "end": start + timedelta(minutes=fixtures.MINUTES)}
    config = build_config(run, fixtures.RUN_ID, manager, footfall_validated=True, attest_fixed_derivation=True)
    config["synthetic"] = True  # the fixture day is generated; the dashboard must say so
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(config, indent=1), encoding="utf-8")
    print(f"demo data ready: {sum(counts.values())} synthetic event rows, config at {CONFIG.relative_to(CONFIG.parents[3])}")


if __name__ == "__main__":
    main()
