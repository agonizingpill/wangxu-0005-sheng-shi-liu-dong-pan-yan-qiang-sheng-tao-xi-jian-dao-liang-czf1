"""Mid-shift stocktakes and whole-basket supplemental station allocations.

A shift leader counts the sleeves already delivered partway through an open
laundry day and submits that count together with the stations needed to absorb
the shortfall.

Projection
    The full-day intake is projected from this stop's already-closed days that
    were counted at the same minute into their shift. The pooled completion
    ratio (summed final intake over summed stocktake counts across those days)
    is applied to today's count and rounded up. With no usable sample the
    pre-shift forecast is reused, and with no forecast either the received count
    itself. In every case the projection is never below what the shift has
    already received.

Supplement
    Only the part of the projection above the confirmed quota is supplemented.
    Each station is charged in whole baskets against the shift minutes it has
    left. The original quota is untouched; confirmed supplements count towards
    later coverage; a submission retried against the same stocktake resolves to
    the same plan instead of reserving station minutes twice. A day that closes
    with an observed count accepts no further supplement. The day view exposes
    the projection basis and the remaining gap.
"""

from math import ceil

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain.calendars import day, stop
from domain.stations import station


# --------------------------------------------------------------------------- #
# Shift window
# --------------------------------------------------------------------------- #


def shift_minutes(conn, stop_id):
    row = conn.execute(
        "SELECT coalesce(max(shift_minutes), 720) AS minutes "
        "FROM wash_stations WHERE stop_id=%s",
        (stop_id,),
    ).fetchone()
    return row["minutes"]


def require_open_day(conn, stop_id, work_on):
    registered = day(conn, stop_id, work_on)
    if not registered["is_open"]:
        raise DomainError(409, "A scheduled closure cannot take stocktakes")
    return registered


def require_supplementable(conn, stop_id, work_on):
    registered = require_open_day(conn, stop_id, work_on)
    if registered["received_sleeves"] is not None:
        raise DomainError(
            409, "The shift has closed with an observed count; supplements stop"
        )
    return registered


def require_confirmed_quota(conn, stop_id, work_on):
    row = conn.execute(
        "SELECT 1 FROM quota_plans WHERE stop_id=%s AND target_on=%s AND status='confirmed'",
        (stop_id, work_on),
    ).fetchone()
    if row is None:
        raise DomainError(409, "Confirm the day's quota before supplementing it")


# --------------------------------------------------------------------------- #
# Stocktakes
# --------------------------------------------------------------------------- #


def stocktakes(conn, stop_id, work_on=None):
    stop(conn, stop_id)
    if work_on is None:
        return conn.execute(
            "SELECT * FROM shift_stocktakes WHERE stop_id=%s "
            "ORDER BY work_on, minutes_into_shift",
            (stop_id,),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM shift_stocktakes WHERE stop_id=%s AND work_on=%s "
        "ORDER BY minutes_into_shift, id",
        (stop_id, work_on),
    ).fetchall()


def latest_stocktake(conn, stop_id, work_on, *, lock=False):
    clause = " FOR UPDATE" if lock else ""
    return conn.execute(
        "SELECT * FROM shift_stocktakes WHERE stop_id=%s AND work_on=%s "
        "ORDER BY minutes_into_shift DESC, id DESC LIMIT 1" + clause,
        (stop_id, work_on),
    ).fetchone()


def find_stocktake(conn, stop_id, work_on, minutes_into_shift, *, lock=False):
    clause = " FOR UPDATE" if lock else ""
    return conn.execute(
        "SELECT * FROM shift_stocktakes "
        "WHERE stop_id=%s AND work_on=%s AND minutes_into_shift=%s" + clause,
        (stop_id, work_on, minutes_into_shift),
    ).fetchone()


def insert_stocktake(
    conn, stop_id, work_on, minutes_into_shift, counted_sleeves, user_id
):
    """Insert once per (day, minute); an identical repeat returns the stored row."""
    existing = find_stocktake(conn, stop_id, work_on, minutes_into_shift, lock=True)
    if existing is not None:
        if existing["counted_sleeves"] == counted_sleeves:
            return existing
        raise DomainError(409, "A stocktake is already recorded for this shift minute")
    return conn.execute(
        "INSERT INTO shift_stocktakes"
        "(stop_id,work_on,minutes_into_shift,counted_sleeves,recorded_by) "
        "VALUES (%s,%s,%s,%s,%s) RETURNING *",
        (stop_id, work_on, minutes_into_shift, counted_sleeves, user_id),
    ).fetchone()


def add_stocktake(conn, stop_id, work_on, minutes_into_shift, counted_sleeves, user_id):
    """Record a stocktake, including a paper record backfilled after the day closed."""
    stop(conn, stop_id, lock=True)
    registered = require_open_day(conn, stop_id, work_on)
    if minutes_into_shift > shift_minutes(conn, stop_id):
        raise DomainError(409, "This stocktake falls outside the station shift")
    if (
        registered["received_sleeves"] is not None
        and counted_sleeves > registered["received_sleeves"]
    ):
        raise DomainError(
            409, "A closed day's stocktake cannot exceed its received count"
        )
    return insert_stocktake(
        conn, stop_id, work_on, minutes_into_shift, counted_sleeves, user_id
    )


def record_historical_stocktake(
    conn, stop_id, work_on, minutes_into_shift, counted_sleeves
):
    """Seed/backfill a closed day's paper stocktake without reopening it.

    ``recorded_at`` is pinned to the moment the shift was counted so rebuilt demo
    data hashes identically, unlike the operator-recorded rows that use now().
    """
    conn.execute(
        "INSERT INTO shift_stocktakes"
        "(stop_id,work_on,minutes_into_shift,counted_sleeves,recorded_at) "
        "VALUES (%s,%s,%s,%s, %s::date + %s::int * interval '1 minute') "
        "ON CONFLICT (stop_id,work_on,minutes_into_shift) DO NOTHING",
        (stop_id, work_on, minutes_into_shift, counted_sleeves, work_on, minutes_into_shift),
    )


# --------------------------------------------------------------------------- #
# Full-day projection
# --------------------------------------------------------------------------- #


def pre_shift_forecast(conn, stop_id, work_on):
    return conn.execute(
        "SELECT id, (result->>'recommended_sleeves')::int AS recommended "
        "FROM wash_estimates WHERE stop_id=%s AND target_on=%s AND result IS NOT NULL",
        (stop_id, work_on),
    ).fetchone()


def samples(conn, stop_id, work_on, minutes_into_shift):
    return conn.execute(
        """
        SELECT s.work_on, s.minutes_into_shift, s.counted_sleeves, d.received_sleeves
        FROM shift_stocktakes s
        JOIN wash_days d ON d.stop_id=s.stop_id AND d.work_on=s.work_on
        WHERE s.stop_id=%s AND s.minutes_into_shift=%s
          AND s.work_on < %s AND d.received_sleeves IS NOT NULL
        ORDER BY s.work_on
        """,
        (stop_id, minutes_into_shift, work_on),
    ).fetchall()


def project(conn, stop_id, work_on, minutes_into_shift, counted_sleeves):
    """Return ``(estimate_sleeves, basis)`` for the full-day intake."""
    observed = samples(conn, stop_id, work_on, minutes_into_shift)
    described = []
    counted_total = 0
    received_total = 0
    for row in observed:
        ratio = (
            row["received_sleeves"] / row["counted_sleeves"]
            if row["counted_sleeves"]
            else None
        )
        if ratio is not None:
            counted_total += row["counted_sleeves"]
            received_total += row["received_sleeves"]
        described.append(
            {
                "work_on": row["work_on"].isoformat(),
                "minutes_into_shift": row["minutes_into_shift"],
                "counted_sleeves": row["counted_sleeves"],
                "received_sleeves": row["received_sleeves"],
                "completion_ratio": round(ratio, 4) if ratio is not None else None,
            }
        )

    if counted_total:
        completion_ratio = received_total / counted_total
        estimate_sleeves = max(
            counted_sleeves, ceil(completion_ratio * counted_sleeves)
        )
        return estimate_sleeves, {
            "method": "same_minute_completion_ratio",
            "fallback": False,
            "minutes_into_shift": minutes_into_shift,
            "counted_sleeves": counted_sleeves,
            "sample_days": len(described),
            "samples": described,
            "sample_counted_sleeves": counted_total,
            "sample_received_sleeves": received_total,
            "completion_ratio": round(completion_ratio, 6),
            "estimate_sleeves": estimate_sleeves,
        }

    forecast = pre_shift_forecast(conn, stop_id, work_on)
    baseline = forecast["recommended"] if forecast is not None else counted_sleeves
    estimate_sleeves = max(counted_sleeves, baseline)
    return estimate_sleeves, {
        "method": "pre_shift_forecast" if forecast is not None else "counted_sleeves",
        "fallback": True,
        "reason": "no same-minute sample with a positive stocktake count",
        "minutes_into_shift": minutes_into_shift,
        "counted_sleeves": counted_sleeves,
        "samples": described,
        "pre_shift_forecast_sleeves": forecast["recommended"]
        if forecast is not None
        else None,
        "pre_shift_estimate_id": forecast["id"] if forecast is not None else None,
        "estimate_sleeves": estimate_sleeves,
    }


# --------------------------------------------------------------------------- #
# Coverage and station room
# --------------------------------------------------------------------------- #


def coverage(conn, stop_id, work_on, exclude_plan_id=0):
    row = conn.execute(
        """
        SELECT
          coalesce((SELECT sum(q.sleeves) FROM quota_plans p
                    JOIN station_quotas q ON q.plan_id=p.id
                    WHERE p.stop_id=%s AND p.target_on=%s AND p.status='confirmed'),0)
            AS quota_sleeves,
          coalesce((SELECT sum(q.sleeves) FROM supplement_plans p
                    JOIN supplement_quotas q ON q.plan_id=p.id
                    WHERE p.stop_id=%s AND p.target_on=%s AND p.status='confirmed'
                      AND p.id<>%s),0)
            AS supplement_sleeves
        """,
        (stop_id, work_on, stop_id, work_on, exclude_plan_id),
    ).fetchone()
    return {
        "confirmed_quota_sleeves": row["quota_sleeves"],
        "confirmed_supplement_sleeves": row["supplement_sleeves"],
        "coverage_sleeves": row["quota_sleeves"] + row["supplement_sleeves"],
    }


def station_room(conn, stop_id, work_on, exclude_plan_id=0):
    """Minutes already reserved and whole-basket room left per station."""
    rows = conn.execute(
        """
        SELECT s.id AS station_id, s.station_code, s.sleeve_batch_size,
               s.minutes_per_batch, s.shift_minutes,
          coalesce((SELECT sum(((q.sleeves + s.sleeve_batch_size - 1) / s.sleeve_batch_size)
                               * s.minutes_per_batch)
                    FROM quota_plans p JOIN station_quotas q ON q.plan_id=p.id
                    WHERE p.stop_id=s.stop_id AND p.target_on=%s
                      AND p.status='confirmed' AND q.station_id=s.id),0) AS quota_minutes,
          coalesce((SELECT sum(((q.sleeves + s.sleeve_batch_size - 1) / s.sleeve_batch_size)
                               * s.minutes_per_batch)
                    FROM supplement_plans p JOIN supplement_quotas q ON q.plan_id=p.id
                    WHERE p.stop_id=s.stop_id AND p.target_on=%s
                      AND p.status='confirmed' AND p.id<>%s AND q.station_id=s.id),0)
            AS supplement_minutes
        FROM wash_stations s
        WHERE s.stop_id=%s
        ORDER BY s.station_code
        """,
        (work_on, work_on, exclude_plan_id, stop_id),
    ).fetchall()
    rooms = []
    for row in rows:
        reserved = row["quota_minutes"] + row["supplement_minutes"]
        remaining = max(0, row["shift_minutes"] - reserved)
        rooms.append(
            {
                "station_id": row["station_id"],
                "station_code": row["station_code"],
                "sleeve_batch_size": row["sleeve_batch_size"],
                "minutes_per_batch": row["minutes_per_batch"],
                "shift_minutes": row["shift_minutes"],
                "reserved_minutes": reserved,
                "remaining_minutes": remaining,
                "remaining_sleeve_capacity": (remaining // row["minutes_per_batch"])
                * row["sleeve_batch_size"],
            }
        )
    return rooms


def validate_allocations(conn, stop_id, work_on, allocations, exclude_plan_id=0):
    """Each station appears once; every whole basket must fit the remaining shift."""
    seen = set()
    for allocation in allocations:
        if allocation["station_id"] in seen:
            raise DomainError(409, "Each station may appear only once in a supplement")
        seen.add(allocation["station_id"])
    rooms = {
        room["station_id"]: room
        for room in station_room(conn, stop_id, work_on, exclude_plan_id)
    }
    for allocation in allocations:
        assigned = station(conn, stop_id, allocation["station_id"])
        batches = -(-allocation["sleeves"] // assigned["sleeve_batch_size"])
        room = rooms[allocation["station_id"]]
        if batches * assigned["minutes_per_batch"] > room["remaining_minutes"]:
            raise DomainError(
                409,
                f"Station {assigned['station_code']} has no whole basket left in this shift",
            )


# --------------------------------------------------------------------------- #
# Supplement plans
# --------------------------------------------------------------------------- #

FIELDS = """
    p.id, p.stop_id, p.target_on, p.stocktake_id, p.basis, p.estimate_sleeves,
    p.coverage_sleeves, p.gap_sleeves, p.status, p.created_by, p.created_at,
    p.confirmed_by, p.confirmed_at
"""


def plan(conn, plan_id, *, lock=False):
    clause = " FOR UPDATE OF p" if lock else ""
    row = conn.execute(
        "SELECT " + FIELDS + " FROM supplement_plans p WHERE p.id=%s" + clause,
        (plan_id,),
    ).fetchone()
    if row is None:
        raise DomainError(404, "Supplement plan not found")
    return row


def plan_for_stocktake(conn, stop_id, work_on, stocktake_id, *, lock=False):
    clause = " FOR UPDATE OF p" if lock else ""
    return conn.execute(
        "SELECT " + FIELDS + " FROM supplement_plans p "
        "WHERE p.stop_id=%s AND p.target_on=%s AND p.stocktake_id=%s" + clause,
        (stop_id, work_on, stocktake_id),
    ).fetchone()


def preview(conn, plan_id):
    selected = plan(conn, plan_id)
    allocations = conn.execute(
        """
        SELECT q.station_id, s.station_code, q.sleeves,
               ((q.sleeves + s.sleeve_batch_size - 1) / s.sleeve_batch_size)
                   * s.minutes_per_batch AS reserved_minutes
        FROM supplement_quotas q JOIN wash_stations s ON q.station_id=s.id
        WHERE q.plan_id=%s ORDER BY s.station_code
        """,
        (plan_id,),
    ).fetchall()
    allocated = sum(row["sleeves"] for row in allocations)
    selected["allocated_sleeves"] = allocated
    selected["remaining_gap_sleeves"] = max(0, selected["gap_sleeves"] - allocated)
    return {"plan": selected, "allocations": allocations}


def normalized(form):
    return [
        {"station_id": row.station_id, "sleeves": row.sleeves}
        for row in form.allocations
    ]


def write_allocations(conn, plan_id, stop_id, allocations):
    # Replace the draft's allocations wholesale so a retry never stacks minutes.
    conn.execute("DELETE FROM supplement_quotas WHERE plan_id=%s", (plan_id,))
    for allocation in allocations:
        conn.execute(
            "INSERT INTO supplement_quotas(plan_id,station_id,stop_id,sleeves) "
            "VALUES (%s,%s,%s,%s)",
            (plan_id, allocation["station_id"], stop_id, allocation["sleeves"]),
        )


def submit(conn, stop_id, form, user_id):
    """Record a stocktake and its supplement allocation together, idempotently."""
    stop(conn, stop_id, lock=True)
    require_supplementable(conn, stop_id, form.work_on)
    require_confirmed_quota(conn, stop_id, form.work_on)
    if form.minutes_into_shift > shift_minutes(conn, stop_id):
        raise DomainError(409, "This stocktake falls outside the station shift")

    stocktake = insert_stocktake(
        conn,
        stop_id,
        form.work_on,
        form.minutes_into_shift,
        form.counted_sleeves,
        user_id,
    )
    existing = plan_for_stocktake(
        conn, stop_id, form.work_on, stocktake["id"], lock=True
    )
    if existing is not None and existing["status"] == "confirmed":
        return preview(conn, existing["id"])

    estimate_sleeves, basis = project(
        conn,
        stop_id,
        form.work_on,
        stocktake["minutes_into_shift"],
        stocktake["counted_sleeves"],
    )
    covered = coverage(conn, stop_id, form.work_on)
    gap = max(0, estimate_sleeves - covered["coverage_sleeves"])
    allocations = normalized(form)
    if sum(row["sleeves"] for row in allocations) > gap:
        raise DomainError(409, "Supplement allocations exceed the uncovered estimate")
    validate_allocations(conn, stop_id, form.work_on, allocations)

    if existing is not None:
        plan_id = existing["id"]
        conn.execute(
            """
            UPDATE supplement_plans
            SET basis=%s, estimate_sleeves=%s, coverage_sleeves=%s, gap_sleeves=%s
            WHERE id=%s
            """,
            (Jsonb(basis), estimate_sleeves, covered["coverage_sleeves"], gap, plan_id),
        )
    else:
        plan_id = conn.execute(
            """
            INSERT INTO supplement_plans
            (stop_id,target_on,stocktake_id,basis,estimate_sleeves,
             coverage_sleeves,gap_sleeves,created_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
            """,
            (
                stop_id,
                form.work_on,
                stocktake["id"],
                Jsonb(basis),
                estimate_sleeves,
                covered["coverage_sleeves"],
                gap,
                user_id,
            ),
        ).fetchone()["id"]
    write_allocations(conn, plan_id, stop_id, allocations)
    return preview(conn, plan_id)


def confirm(conn, plan_id, user_id):
    """Seal the supplement against the latest stocktake at confirmation time."""
    selected = plan(conn, plan_id)
    stop_id, work_on = selected["stop_id"], selected["target_on"]
    stop(conn, stop_id, lock=True)
    selected = plan(conn, plan_id, lock=True)
    if selected["status"] == "confirmed":
        return preview(conn, plan_id)
    require_supplementable(conn, stop_id, work_on)

    latest = latest_stocktake(conn, stop_id, work_on, lock=True)
    if latest is None:
        raise DomainError(409, "The laundry day has no stocktake to confirm against")
    estimate_sleeves, basis = project(
        conn, stop_id, work_on, latest["minutes_into_shift"], latest["counted_sleeves"]
    )
    covered = coverage(conn, stop_id, work_on, exclude_plan_id=plan_id)
    gap = max(0, estimate_sleeves - covered["coverage_sleeves"])
    rows = conn.execute(
        "SELECT station_id, sleeves FROM supplement_quotas WHERE plan_id=%s", (plan_id,)
    ).fetchall()
    allocated = sum(row["sleeves"] for row in rows)
    if allocated == 0:
        raise DomainError(
            409, "Assign at least one station before confirming the supplement"
        )
    if allocated > gap:
        raise DomainError(
            409, "The latest stocktake leaves less uncovered volume than allocated"
        )
    validate_allocations(conn, stop_id, work_on, rows, exclude_plan_id=plan_id)
    conn.execute(
        """
        UPDATE supplement_plans
        SET status='confirmed', confirmed_by=%s, confirmed_at=now(),
            basis=%s, estimate_sleeves=%s, coverage_sleeves=%s, gap_sleeves=%s
        WHERE id=%s
        """,
        (
            user_id,
            Jsonb(basis),
            estimate_sleeves,
            covered["coverage_sleeves"],
            gap,
            plan_id,
        ),
    )
    return preview(conn, plan_id)


def put_allocation(conn, plan_id, station_id, sleeves, user_id):
    """Adjust one draft station allocation; zero removes it."""
    selected = plan(conn, plan_id)
    stop(conn, selected["stop_id"], lock=True)
    selected = plan(conn, plan_id, lock=True)
    if selected["status"] != "draft":
        raise DomainError(409, "A confirmed supplement plan is immutable")
    require_supplementable(conn, selected["stop_id"], selected["target_on"])
    others = conn.execute(
        "SELECT coalesce(sum(sleeves),0) AS total FROM supplement_quotas "
        "WHERE plan_id=%s AND station_id<>%s",
        (plan_id, station_id),
    ).fetchone()["total"]
    if others + sleeves > selected["gap_sleeves"]:
        raise DomainError(409, "Supplement allocations exceed the uncovered estimate")
    if sleeves:
        station(conn, selected["stop_id"], station_id)
        validate_allocations(
            conn,
            selected["stop_id"],
            selected["target_on"],
            [{"station_id": station_id, "sleeves": sleeves}],
            exclude_plan_id=plan_id,
        )
        conn.execute(
            """
            INSERT INTO supplement_quotas(plan_id,station_id,stop_id,sleeves)
            VALUES (%s,%s,%s,%s)
            ON CONFLICT (plan_id,station_id) DO UPDATE SET sleeves=excluded.sleeves
            """,
            (plan_id, station_id, selected["stop_id"], sleeves),
        )
    else:
        conn.execute(
            "DELETE FROM supplement_quotas WHERE plan_id=%s AND station_id=%s",
            (plan_id, station_id),
        )
    return preview(conn, plan_id)


def day_status(conn, stop_id, work_on):
    """Projection basis, coverage, remaining gap and per-station room for one day."""
    stop(conn, stop_id)
    registered = day(conn, stop_id, work_on)
    listed = stocktakes(conn, stop_id, work_on)
    latest = listed[-1] if listed else None
    projection = None
    if latest is not None:
        estimate_sleeves, basis = project(
            conn,
            stop_id,
            work_on,
            latest["minutes_into_shift"],
            latest["counted_sleeves"],
        )
        projection = {
            "stocktake_id": latest["id"],
            "minutes_into_shift": latest["minutes_into_shift"],
            "counted_sleeves": latest["counted_sleeves"],
            "estimate_sleeves": estimate_sleeves,
            "basis": basis,
        }
    covered = coverage(conn, stop_id, work_on)
    plans = conn.execute(
        "SELECT id FROM supplement_plans WHERE stop_id=%s AND target_on=%s ORDER BY id",
        (stop_id, work_on),
    ).fetchall()
    return {
        "work_on": work_on,
        "wash_day": registered,
        "closed": registered["received_sleeves"] is not None,
        "stocktakes": listed,
        "projection": projection,
        "coverage": covered,
        "gap_sleeves": None
        if projection is None
        else max(0, projection["estimate_sleeves"] - covered["coverage_sleeves"]),
        "stations": station_room(conn, stop_id, work_on),
        "plans": [preview(conn, row["id"]) for row in plans],
    }
