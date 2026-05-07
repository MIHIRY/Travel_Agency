"""
Travel Agency System — relational coherence validator.

Runs a battery of SQL checks against the seeded database. Each check returns
rows that VIOLATE the rule; an empty result means the rule passes.

Two severities:
  • HARD ERROR (E)  — relational integrity break. Caller (seed_data.py) should
                      rollback the transaction. Exit code 1 when standalone.
  • SOFT WARNING (W) — realistic-but-imperfect data (e.g. payment off by >5%).
                       Logged but does not abort.

Run standalone:
    python validate_data.py
"""

import os
import sys
import psycopg2
from psycopg2.extras import RealDictCursor

DB_CONFIG = {
    "dbname": os.getenv("TRAVEL_DB_NAME", "travel_agency"),
    "user": os.getenv("TRAVEL_DB_USER", "postgres"),
    "password": os.getenv("TRAVEL_DB_PASSWORD", "postgres"),
    "host": os.getenv("TRAVEL_DB_HOST", "localhost"),
    "port": int(os.getenv("TRAVEL_DB_PORT", "5432")),
}

# Demo "today" — must match seed_data.py
DEMO_TODAY = "2026-05-02"


# ----------------------------------------------------------------------------
# CHECK DEFINITIONS
#   Each tuple: (severity, label, sql_returning_violations, max_rows_to_show)
# ----------------------------------------------------------------------------
CHECKS = [
    # ---------- HARD ERRORS ----------
    ("E", "Trip groups where source equals destination", """
        SELECT group_id, source_location_id, destination_location_id
        FROM   trip_group
        WHERE  source_location_id = destination_location_id;
    """, 5),

    ("E", "Non-CarRental transports where source equals destination", """
        SELECT transportation_id, type, source_location_id, destination_location_id
        FROM   transportation
        WHERE  type <> 'CarRental'
          AND  source_location_id = destination_location_id;
    """, 5),

    ("E", "Accommodations linked to a trip but NOT located at the destination", """
        SELECT ga.group_id, ga.accommodation_id,
               a.location_id  AS accom_location,
               tg.destination_location_id AS trip_destination
        FROM   group_accommodation ga
        JOIN   trip_group     tg ON ga.group_id = tg.group_id
        JOIN   accommodation  a  ON ga.accommodation_id = a.accommodation_id
        WHERE  a.location_id <> tg.destination_location_id;
    """, 5),

    ("E", "Activities linked to a trip but NOT located at the destination", """
        SELECT gact.group_id, gact.activity_id,
               act.location_id AS act_location,
               tg.destination_location_id AS trip_destination
        FROM   group_activity gact
        JOIN   trip_group     tg  ON gact.group_id = tg.group_id
        JOIN   activity       act ON gact.activity_id = act.activity_id
        WHERE  act.location_id <> tg.destination_location_id;
    """, 5),

    ("E", "Trip groups with end_date before start_date", """
        SELECT group_id, start_date, end_date
        FROM   trip_group
        WHERE  end_date < start_date;
    """, 5),

    ("E", "Activities scheduled outside the trip date window", """
        SELECT gact.group_id, gact.activity_id,
               gact.scheduled_date, tg.start_date, tg.end_date
        FROM   group_activity gact
        JOIN   trip_group tg ON gact.group_id = tg.group_id
        WHERE  gact.scheduled_date < tg.start_date
           OR  gact.scheduled_date > tg.end_date;
    """, 5),

    ("E", "Hotel stays whose check-in/out fall outside the trip dates", """
        SELECT ga.group_id, ga.accommodation_id,
               ga.check_in, ga.check_out, tg.start_date, tg.end_date
        FROM   group_accommodation ga
        JOIN   trip_group tg ON ga.group_id = tg.group_id
        WHERE  ga.check_in  < tg.start_date
           OR  ga.check_out > tg.end_date;
    """, 5),

    ("E", "Reviews on trips that have not yet completed", """
        SELECT r.review_id, r.passenger_id, r.review_date,
               r.accommodation_id, r.transportation_id
        FROM   review r
        WHERE  (r.accommodation_id IS NOT NULL
                AND NOT EXISTS (
                    SELECT 1
                    FROM   trip_group         tg
                    JOIN   group_passenger    gp ON tg.group_id = gp.group_id
                    JOIN   group_accommodation ga ON tg.group_id = ga.group_id
                    WHERE  gp.passenger_id   = r.passenger_id
                      AND  ga.accommodation_id = r.accommodation_id
                      AND  tg.end_date < DATE %(today)s
                ))
           OR  (r.transportation_id IS NOT NULL
                AND NOT EXISTS (
                    SELECT 1
                    FROM   trip_group         tg
                    JOIN   group_passenger    gp ON tg.group_id = gp.group_id
                    JOIN   group_transportation gt ON tg.group_id = gt.group_id
                    WHERE  gp.passenger_id     = r.passenger_id
                      AND  gt.transportation_id = r.transportation_id
                      AND  tg.end_date < DATE %(today)s
                ));
    """, 5),

    ("E", "Ratings outside 1..5 (DB also enforces)", """
        SELECT review_id, rating FROM review WHERE rating < 1 OR rating > 5;
    """, 5),

    ("E", "Negative or zero prices", """
        SELECT 'transportation' AS tbl, transportation_id AS id, fare AS amt
          FROM transportation WHERE fare < 0
        UNION ALL
        SELECT 'accommodation', accommodation_id, rate_per_night
          FROM accommodation WHERE rate_per_night < 0
        UNION ALL
        SELECT 'activity', activity_id, price
          FROM activity WHERE price < 0
        UNION ALL
        SELECT 'payment', payment_id, amount
          FROM payment WHERE amount <= 0;
    """, 5),

    ("E", "Card last4 not 4 numeric digits", """
        SELECT payment_id, card_last4
        FROM   payment
        WHERE  card_last4 IS NOT NULL
          AND  card_last4 !~ '^[0-9]{4}$';
    """, 5),

    ("E", "Self-supervisor employees", """
        SELECT employee_id, name FROM employee WHERE supervisor_id = employee_id;
    """, 5),

    ("E", "Circular supervisor chains", """
        WITH RECURSIVE chain(employee_id, supervisor_id, depth, path) AS (
            SELECT employee_id, supervisor_id, 1, ARRAY[employee_id]
            FROM   employee
            WHERE  supervisor_id IS NOT NULL
            UNION ALL
            SELECT c.employee_id, e.supervisor_id, c.depth + 1,
                   c.path || e.supervisor_id
            FROM   chain c
            JOIN   employee e ON c.supervisor_id = e.employee_id
            WHERE  e.supervisor_id IS NOT NULL
              AND  c.depth < 20
              AND  NOT (e.supervisor_id = ANY(c.path))
        )
        SELECT employee_id, supervisor_id, depth, path
        FROM   chain
        WHERE  employee_id = ANY(path[2:array_length(path, 1)]);
    """, 5),

    # ---------- SOFT WARNINGS ----------
    ("W", "Trip groups whose passenger count != trip_group.size", """
        SELECT tg.group_id, tg.size, COUNT(gp.passenger_id) AS pax_count
        FROM   trip_group tg
        LEFT JOIN group_passenger gp ON tg.group_id = gp.group_id
        GROUP BY tg.group_id, tg.size
        HAVING tg.size <> COUNT(gp.passenger_id);
    """, 10),

    ("W", "Payments off by >15% from the expected total cost", """
        WITH expected AS (
            SELECT  tg.group_id,
                    COALESCE((SELECT SUM(t.fare)
                              FROM group_transportation gt
                              JOIN transportation t ON gt.transportation_id = t.transportation_id
                              WHERE gt.group_id = tg.group_id), 0) * tg.size
                  + COALESCE((SELECT SUM(a.rate_per_night
                                         * (1 - a.discount_pct / 100.0)
                                         * (ga.check_out - ga.check_in)
                                         * ga.num_rooms)
                              FROM group_accommodation ga
                              JOIN accommodation a ON ga.accommodation_id = a.accommodation_id
                              WHERE ga.group_id = tg.group_id), 0)
                  + COALESCE((SELECT SUM(act.price)
                              FROM group_activity gact
                              JOIN activity act ON gact.activity_id = act.activity_id
                              WHERE gact.group_id = tg.group_id), 0) * tg.size
                  AS expected_total
            FROM    trip_group tg
        ),
        paid AS (
            SELECT group_id, SUM(amount) AS total_paid
            FROM   payment
            GROUP BY group_id
        )
        SELECT  e.group_id,
                ROUND(e.expected_total::numeric, 2) AS expected,
                COALESCE(p.total_paid, 0)           AS paid,
                ROUND(((COALESCE(p.total_paid, 0) - e.expected_total)
                       / NULLIF(e.expected_total, 0) * 100)::numeric, 1) AS pct_drift
        FROM    expected e
        LEFT JOIN paid p ON e.group_id = p.group_id
        WHERE   e.expected_total > 0
          AND   ABS(COALESCE(p.total_paid, 0) - e.expected_total)
              / e.expected_total > 0.15;
    """, 10),

    ("W", "Trips with no transportation linked", """
        SELECT tg.group_id, tg.start_date, tg.end_date
        FROM   trip_group tg
        LEFT JOIN group_transportation gt ON tg.group_id = gt.group_id
        WHERE  gt.group_id IS NULL;
    """, 10),

    ("W", "Trips with no accommodation linked", """
        SELECT tg.group_id, tg.start_date, tg.end_date
        FROM   trip_group tg
        LEFT JOIN group_accommodation ga ON tg.group_id = ga.group_id
        WHERE  ga.group_id IS NULL;
    """, 10),

    ("W", "Reviews dated before the trip's end_date", """
        SELECT r.review_id, r.passenger_id, r.review_date,
               r.accommodation_id, r.transportation_id
        FROM   review r
        WHERE  EXISTS (
            SELECT 1 FROM trip_group tg
            JOIN   group_passenger gp ON tg.group_id = gp.group_id
            WHERE  gp.passenger_id = r.passenger_id
              AND  r.review_date < tg.end_date
              AND  ((r.accommodation_id IS NOT NULL
                     AND EXISTS (SELECT 1 FROM group_accommodation ga
                                 WHERE ga.group_id = tg.group_id
                                   AND ga.accommodation_id = r.accommodation_id))
                 OR (r.transportation_id IS NOT NULL
                     AND EXISTS (SELECT 1 FROM group_transportation gt
                                 WHERE gt.group_id = tg.group_id
                                   AND gt.transportation_id = r.transportation_id)))
        )
        AND NOT EXISTS (
            SELECT 1 FROM trip_group tg2
            JOIN   group_passenger gp2 ON tg2.group_id = gp2.group_id
            WHERE  gp2.passenger_id = r.passenger_id
              AND  r.review_date >= tg2.end_date
              AND  ((r.accommodation_id IS NOT NULL
                     AND EXISTS (SELECT 1 FROM group_accommodation ga2
                                 WHERE ga2.group_id = tg2.group_id
                                   AND ga2.accommodation_id = r.accommodation_id))
                 OR (r.transportation_id IS NOT NULL
                     AND EXISTS (SELECT 1 FROM group_transportation gt2
                                 WHERE gt2.group_id = tg2.group_id
                                   AND gt2.transportation_id = r.transportation_id)))
        );
    """, 10),
]


def run_checks(cur) -> bool:
    """
    Execute every check. Returns True iff zero hard errors.
    Caller passes a live cursor (typically wrapped in a transaction).
    """
    hard_failed = 0
    soft_failed = 0
    plain_cur = cur.connection.cursor()

    for severity, label, sql, max_rows in CHECKS:
        plain_cur.execute(sql, {"today": DEMO_TODAY})
        rows = plain_cur.fetchall()
        tag = "ERROR" if severity == "E" else "WARN "
        if not rows:
            print(f"  [PASS]  {label}")
            continue
        if severity == "E":
            hard_failed += 1
        else:
            soft_failed += 1
        print(f"  [{tag}] {label}  ({len(rows)} row(s))")
        for r in rows[:max_rows]:
            print(f"           {r}")
        if len(rows) > max_rows:
            print(f"           ... and {len(rows) - max_rows} more")

    print()
    if hard_failed:
        print(f"FAIL — {hard_failed} hard error(s), {soft_failed} warning(s).")
        return False
    print(f"PASS — 0 hard errors, {soft_failed} soft warning(s).")
    return True


def main():
    conn = psycopg2.connect(**DB_CONFIG)
    cur = conn.cursor()
    try:
        ok = run_checks(cur)
    finally:
        cur.close()
        conn.close()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
