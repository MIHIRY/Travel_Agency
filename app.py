"""
Travel Agency System - Kayak/Expedia-style booking flow.
Run: python app.py
Then open http://localhost:5000

Pages:
  /             Search form (destination + dates + group size)
  /browse       Browse flights, hotels, activities for the chosen destination
  /plan         Pick which flight + hotel + activities to book (checkboxes)
  /confirm      Enter passenger info and confirm the booking (multi-table txn)
  /my-bookings  Look up bookings by passenger email
"""
import os
import re
from datetime import date, timedelta
from flask import Flask, render_template, request, redirect, url_for, flash, session
import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

DB_CONFIG = {
    "dbname": os.getenv("TRAVEL_DB_NAME", "travel_agency"),
    "user": os.getenv("TRAVEL_DB_USER", "postgres"),
    "password": os.getenv("TRAVEL_DB_PASSWORD", "postgres"),
    "host": os.getenv("TRAVEL_DB_HOST", "localhost"),
    "port": int(os.getenv("TRAVEL_DB_PORT", "5432")),
}

app = Flask(__name__)
app.secret_key = "ise503-demo-secret-key"


def get_conn():
    return psycopg2.connect(**DB_CONFIG, cursor_factory=RealDictCursor)


def load_complex_queries():
    """Load Q1..Q10 queries from queries.sql.

    Expected format:
        -- Q1. Title
        <SQL...>
    """
    queries_path = os.path.join(os.path.dirname(__file__), "queries.sql")
    with open(queries_path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    queries = {}
    current_id = None
    current_title = None
    buffer = []

    q_header = re.compile(r"^\s*--\s*Q(\d+)\.\s*(.+?)\s*$")

    def flush():
        nonlocal current_id, current_title, buffer
        if current_id is None:
            return
        sql_text = "".join(buffer).strip()
        if sql_text:
            queries[int(current_id)] = {"title": current_title, "sql": sql_text}
        current_id = None
        current_title = None
        buffer = []

    for line in lines:
        m = q_header.match(line)
        if m:
            flush()
            current_id = m.group(1)
            current_title = m.group(2)
            continue

        if current_id is not None:
            buffer.append(line)

    flush()
    return queries


@app.route("/", methods=["GET", "POST"])
def search():
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT location_id, city, country FROM location ORDER BY country, city;")
    locations = cur.fetchall()
    cur.close()
    conn.close()

    if request.method == "POST":
        source_id = int(request.form["source_id"])
        dest_id   = int(request.form["dest_id"])
        if source_id == dest_id:
            flash("Source and destination must be different cities.", "error")
            return render_template("search.html", locations=locations)
        if request.form["end_date"] < request.form["start_date"]:
            flash("Return date must be on or after the departure date.", "error")
            return render_template("search.html", locations=locations)
        size = int(request.form["size"])
        num_rooms = max(1, int(request.form.get("num_rooms", 1)))
        session["search"] = {
            "source_id":  source_id,
            "dest_id":    dest_id,
            "start_date": request.form["start_date"],
            "end_date":   request.form["end_date"],
            "size":       size,
            "num_rooms":  num_rooms,
            "purpose":    request.form["purpose"],
        }
        return redirect(url_for("browse"))

    return render_template("search.html", locations=locations)


@app.route("/browse")
def browse():
    s = session.get("search")
    if not s:
        return redirect(url_for("search"))

    conn = get_conn()
    cur = conn.cursor()

    cur.execute(
        """
        SELECT t.transportation_id, t.type, t.fare, t.travel_class,
               t.carrier, t.flight_number, t.departure_time, t.arrival_time,
               ls.city AS source_city, ld.city AS dest_city
        FROM   transportation t
        JOIN   location ls ON t.source_location_id      = ls.location_id
        JOIN   location ld ON t.destination_location_id = ld.location_id
        WHERE  t.source_location_id      = %s
        AND    t.destination_location_id = %s
        AND    t.type <> 'CarRental'
        ORDER BY t.fare ASC
        LIMIT 10;
        """,
        (s["source_id"], s["dest_id"]),
    )
    transports = cur.fetchall()

    cur.execute(
        """
        SELECT t.transportation_id, t.type, t.fare, t.car_type, t.rental_days,
               t.confirmation_id, ld.city AS dest_city
        FROM   transportation t
        JOIN   location ld ON t.destination_location_id = ld.location_id
        WHERE  t.type = 'CarRental'
        AND    t.source_location_id      = %s
        AND    t.destination_location_id = %s
        ORDER BY t.fare ASC
        LIMIT 10;
        """,
        (s["dest_id"], s["dest_id"]),
    )
    car_rentals = cur.fetchall()

    cur.execute(
        """
        SELECT a.accommodation_id, a.name, a.type, a.rate_per_night,
               a.facilities, a.discount_pct
        FROM   accommodation a
        WHERE  a.location_id = %s
        ORDER BY a.rate_per_night ASC
        LIMIT 10;
        """,
        (s["dest_id"],),
    )
    hotels = cur.fetchall()

    cur.execute(
        """
        SELECT a.activity_id, a.name, a.type, a.price, a.duration_hours
        FROM   activity a
        WHERE  a.location_id = %s
        ORDER BY a.price ASC;
        """,
        (s["dest_id"],),
    )
    activities = cur.fetchall()

    cur.execute("SELECT city, country FROM location WHERE location_id = %s;", (s["dest_id"],))
    dest = cur.fetchone()

    cur.close()
    conn.close()

    return render_template(
        "browse.html",
        search=s,
        dest=dest,
        transports=transports,
        car_rentals=car_rentals,
        hotels=hotels,
        activities=activities,
    )


@app.route("/plan", methods=["POST"])
def plan():
    if "search" not in session:
        return redirect(url_for("search"))

    session["plan"] = {
        "transport_id": int(request.form.get("transport_id", 0)) or None,
        "car_rental_id": int(request.form.get("car_rental_id", 0)) or None,
        "hotel_id": int(request.form.get("hotel_id", 0)) or None,
        "activity_ids": [int(x) for x in request.form.getlist("activity_ids")],
    }

    conn = get_conn()
    cur = conn.cursor()
    summary = {"transport": None, "car_rental": None, "hotel": None, "activities": []}

    if session["plan"]["transport_id"]:
        cur.execute(
            """
            SELECT t.type, t.carrier, t.flight_number, t.fare, t.travel_class,
                   ls.city AS source_city, ld.city AS dest_city
            FROM   transportation t
            JOIN   location ls ON t.source_location_id      = ls.location_id
            JOIN   location ld ON t.destination_location_id = ld.location_id
            WHERE  t.transportation_id = %s;
            """,
            (session["plan"]["transport_id"],),
        )
        summary["transport"] = cur.fetchone()

    if session["plan"]["car_rental_id"]:
        cur.execute(
            """
            SELECT t.type, t.car_type, t.rental_days, t.fare,
                   ld.city AS dest_city
            FROM   transportation t
            JOIN   location ld ON t.destination_location_id = ld.location_id
            WHERE  t.transportation_id = %s
            AND    t.type = 'CarRental';
            """,
            (session["plan"]["car_rental_id"],),
        )
        summary["car_rental"] = cur.fetchone()

    if session["plan"]["hotel_id"]:
        cur.execute(
            """
            SELECT name, type, rate_per_night, discount_pct
            FROM   accommodation WHERE accommodation_id = %s;
            """,
            (session["plan"]["hotel_id"],),
        )
        summary["hotel"] = cur.fetchone()

    if session["plan"]["activity_ids"]:
        cur.execute(
            """
            SELECT activity_id, name, type, price
            FROM   activity
            WHERE  activity_id = ANY(%s);
            """,
            (session["plan"]["activity_ids"],),
        )
        summary["activities"] = cur.fetchall()

    cur.close()
    conn.close()

    s = session["search"]
    nights = (
        (date.fromisoformat(s["end_date"]) - date.fromisoformat(s["start_date"])).days
        or 1
    )
    size = s["size"]
    num_rooms = s.get("num_rooms") or (size + 1) // 2

    transport_cost = float(summary["transport"]["fare"]) * size if summary["transport"] else 0
    car_cost = float(summary["car_rental"]["fare"]) if summary["car_rental"] else 0
    hotel_cost = (
        float(summary["hotel"]["rate_per_night"]) *
        (1 - float(summary["hotel"]["discount_pct"]) / 100) *
        nights * num_rooms
        if summary["hotel"] else 0
    )
    activity_cost = sum(float(a["price"]) * size for a in summary["activities"])
    total = round(transport_cost + car_cost + hotel_cost + activity_cost, 2)

    summary["transport_cost"] = round(transport_cost, 2)
    summary["car_cost"]       = round(car_cost, 2)
    summary["hotel_cost"]     = round(hotel_cost, 2)
    summary["activity_cost"]  = round(activity_cost, 2)
    summary["total"]          = total
    summary["nights"]         = nights
    summary["num_rooms"]      = num_rooms

    return render_template("plan.html", search=s, summary=summary)


@app.route("/confirm", methods=["GET", "POST"])
def confirm():
    if "search" not in session or "plan" not in session:
        return redirect(url_for("search"))

    if request.method == "POST":
        payment_amount_raw = request.form.get("payment_amount")
        card_last4 = request.form.get("card_last4")
        card_expiry = (request.form.get("card_expiry") or "").strip()
        if not payment_amount_raw or not card_last4 or not card_expiry:
            flash("Payment amount, card last 4 digits, and expiry are all required.", "error")
            return render_template("confirm.html", search=session["search"], plan=session["plan"])
        if not re.fullmatch(r"(0[1-9]|1[0-2])/20[2-9][0-9]", card_expiry):
            flash("Card expiry must be in MM/YYYY format (e.g. 12/2028).", "error")
            return render_template("confirm.html", search=session["search"], plan=session["plan"])
        if not re.fullmatch(r"[0-9]{4}", card_last4):
            flash("Card last 4 digits must be exactly four numbers.", "error")
            return render_template("confirm.html", search=session["search"], plan=session["plan"])
        try:
            if float(payment_amount_raw) <= 0:
                flash("Payment amount must be positive.", "error")
                return render_template("confirm.html", search=session["search"], plan=session["plan"])
        except ValueError:
            flash("Payment amount is not a valid number.", "error")
            return render_template("confirm.html", search=session["search"], plan=session["plan"])
        s = session["search"]
        p = session["plan"]

        names = request.form.getlist("passenger_name")
        emails = request.form.getlist("passenger_email")
        ages = request.form.getlist("passenger_age")
        genders = request.form.getlist("passenger_gender")
        payment_amount = float(payment_amount_raw)

        if len(names) != s["size"]:
            flash(f"Please provide details for exactly {s['size']} traveler(s).", "error")
            return render_template("confirm.html", search=s, plan=session["plan"])
        if any(not n.strip() for n in names):
            flash("Every traveler needs a full name.", "error")
            return render_template("confirm.html", search=s, plan=session["plan"])
        normalized_emails = [e.strip().lower() for e in emails]
        if any(not e for e in normalized_emails):
            flash("Every traveler needs an email address.", "error")
            return render_template("confirm.html", search=s, plan=session["plan"])
        if len(set(normalized_emails)) != len(normalized_emails):
            flash("Each traveler must have a unique email address.", "error")
            return render_template("confirm.html", search=s, plan=session["plan"])

        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute(
                """
                INSERT INTO trip_group (size, source_location_id, destination_location_id,
                                        purpose, start_date, end_date)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING group_id;
                """,
                (s["size"], s["source_id"], s["dest_id"], s["purpose"], s["start_date"], s["end_date"]),
            )
            group_id = cur.fetchone()["group_id"]

            for name, email, age, gender in zip(names, emails, ages, genders):
                cur.execute(
                    """
                    INSERT INTO passenger (name, email, age, gender)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (email) DO UPDATE SET email = EXCLUDED.email
                    RETURNING passenger_id;
                    """,
                    (name.strip(), email.strip(), int(age) if age else None, gender or None),
                )
                pid = cur.fetchone()["passenger_id"]

                cur.execute(
                    """
                    INSERT INTO group_passenger (group_id, passenger_id, ticket_number)
                    VALUES (%s, %s, %s)
                    ON CONFLICT DO NOTHING;
                    """,
                    (group_id, pid, f"TKT-{group_id}-{pid}"),
                )

            if p["transport_id"]:
                cur.execute(
                    """
                    INSERT INTO group_transportation (group_id, transportation_id, leg_order)
                    VALUES (%s, %s, 1);
                    """,
                    (group_id, p["transport_id"]),
                )

            if p.get("car_rental_id"):
                cur.execute(
                    """
                    INSERT INTO group_transportation (group_id, transportation_id, leg_order)
                    VALUES (%s, %s, 2);
                    """,
                    (group_id, p["car_rental_id"]),
                )

            if p["hotel_id"]:
                rooms_to_book = s.get("num_rooms") or (s["size"] + 1) // 2
                cur.execute(
                    """
                    INSERT INTO group_accommodation (group_id, accommodation_id,
                                                     check_in, check_out, num_rooms)
                    VALUES (%s, %s, %s, %s, %s);
                    """,
                    (group_id, p["hotel_id"], s["start_date"], s["end_date"], rooms_to_book),
                )

            start_d = date.fromisoformat(s["start_date"])
            end_d   = date.fromisoformat(s["end_date"])
            span_days = max((end_d - start_d).days + 1, 1)
            for i, aid in enumerate(p["activity_ids"]):
                sched = start_d + timedelta(days=i % span_days)
                cur.execute(
                    """
                    INSERT INTO group_activity (group_id, activity_id,
                                                scheduled_date, num_participants)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT DO NOTHING;
                    """,
                    (group_id, aid, sched, s["size"]),
                )

            cur.execute(
                """
                INSERT INTO payment (group_id, payment_type, card_last4,
                                     expiry_date, amount)
                VALUES (%s, 'Credit Card', %s, %s, %s);
                """,
                (group_id, card_last4, card_expiry, payment_amount),
            )

            conn.commit()
            flash(f"Booking confirmed. Your trip ID is #{group_id}.", "success")
            session.pop("search", None)
            session.pop("plan", None)
            return redirect(url_for("success", group_id=group_id))

        except Exception as e:
            conn.rollback()
            flash(f"Booking failed: {e}", "error")
        finally:
            cur.close()
            conn.close()

    return render_template("confirm.html", search=session["search"], plan=session["plan"])


@app.route("/success/<int:group_id>")
def success(group_id):
    conn = get_conn()
    cur = conn.cursor()

    cur.execute(
        """
        SELECT tg.group_id, tg.size, tg.purpose, tg.start_date, tg.end_date,
               ls.city || ', ' || ls.country AS source,
               ld.city || ', ' || ld.country AS destination
        FROM   trip_group tg
        JOIN   location ls ON tg.source_location_id      = ls.location_id
        JOIN   location ld ON tg.destination_location_id = ld.location_id
        WHERE  tg.group_id = %s;
        """,
        (group_id,),
    )
    trip = cur.fetchone()
    if not trip:
        cur.close(); conn.close()
        flash(f"Booking #{group_id} not found.", "error")
        return redirect(url_for("search"))

    cur.execute(
        """
        SELECT t.transportation_id, t.type, t.fare, t.travel_class,
               t.carrier, t.flight_number, t.cruise_number,
               t.car_type, t.rental_days,
               t.departure_time, t.arrival_time,
               gt.leg_order
        FROM   group_transportation gt
        JOIN   transportation t ON gt.transportation_id = t.transportation_id
        WHERE  gt.group_id = %s
        ORDER  BY gt.leg_order;
        """,
        (group_id,),
    )
    transports = cur.fetchall()

    cur.execute(
        """
        SELECT a.name, a.type, a.rate_per_night, a.discount_pct,
               ga.check_in, ga.check_out, ga.num_rooms
        FROM   group_accommodation ga
        JOIN   accommodation a ON ga.accommodation_id = a.accommodation_id
        WHERE  ga.group_id = %s;
        """,
        (group_id,),
    )
    hotels = cur.fetchall()

    cur.execute(
        """
        SELECT a.name, a.type, a.price, a.duration_hours,
               gact.scheduled_date, gact.num_participants
        FROM   group_activity gact
        JOIN   activity a ON gact.activity_id = a.activity_id
        WHERE  gact.group_id = %s
        ORDER  BY gact.scheduled_date;
        """,
        (group_id,),
    )
    activities = cur.fetchall()

    cur.execute(
        """
        SELECT p.name, p.email, gp.ticket_number
        FROM   group_passenger gp
        JOIN   passenger p ON gp.passenger_id = p.passenger_id
        WHERE  gp.group_id = %s
        ORDER  BY p.name;
        """,
        (group_id,),
    )
    passengers = cur.fetchall()

    cur.execute(
        """
        SELECT payment_type, card_last4, expiry_date, amount, payment_date
        FROM   payment
        WHERE  group_id = %s
        ORDER  BY payment_date;
        """,
        (group_id,),
    )
    payments = cur.fetchall()
    total_paid = sum(float(p["amount"]) for p in payments)

    cur.close(); conn.close()
    return render_template(
        "success.html",
        trip=trip, transports=transports, hotels=hotels,
        activities=activities, passengers=passengers,
        payments=payments, total_paid=total_paid,
    )


@app.route("/my-bookings")
def my_bookings():
    email = request.args.get("email", "").strip()
    bookings = []

    if email:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT  tg.group_id, tg.purpose, tg.start_date, tg.end_date,
                    ls.city || ', ' || ls.country AS source,
                    ld.city || ', ' || ld.country AS destination,
                    COALESCE(SUM(p.amount), 0)    AS total_paid,
                    STRING_AGG(DISTINCT acc.name, ', ') AS hotels,
                    STRING_AGG(DISTINCT act.name, ', ') AS activities
            FROM    passenger pas
            JOIN    group_passenger      gp  ON pas.passenger_id = gp.passenger_id
            JOIN    trip_group           tg  ON gp.group_id      = tg.group_id
            JOIN    location ls ON tg.source_location_id      = ls.location_id
            JOIN    location ld ON tg.destination_location_id = ld.location_id
            LEFT JOIN payment            p   ON tg.group_id = p.group_id
            LEFT JOIN group_accommodation ga ON tg.group_id = ga.group_id
            LEFT JOIN accommodation      acc ON ga.accommodation_id = acc.accommodation_id
            LEFT JOIN group_activity     gact ON tg.group_id = gact.group_id
            LEFT JOIN activity           act  ON gact.activity_id = act.activity_id
            WHERE   pas.email = %s
            GROUP BY tg.group_id, ls.city, ls.country, ld.city, ld.country
            ORDER BY tg.start_date DESC;
            """,
            (email,),
        )
        bookings = cur.fetchall()
        cur.close()
        conn.close()

    return render_template("my_bookings.html", email=email, bookings=bookings)


@app.route("/reviews", methods=["GET"])
def reviews():
    email = request.args.get("email", "").strip()
    trips = []
    if email:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT tg.group_id, tg.start_date, tg.end_date,
                   ld.city || ', ' || ld.country AS destination
            FROM   passenger p
            JOIN   group_passenger gp ON p.passenger_id = gp.passenger_id
            JOIN   trip_group       tg ON gp.group_id    = tg.group_id
            JOIN   location ld ON tg.destination_location_id = ld.location_id
            WHERE  p.email = %s
            AND    tg.end_date < CURRENT_DATE
            ORDER  BY tg.end_date DESC;
            """,
            (email,),
        )
        trips = cur.fetchall()
        cur.close(); conn.close()
    return render_template("reviews.html", email=email, trips=trips)


@app.route("/reviews/new/<int:group_id>", methods=["GET", "POST"])
def review_new(group_id):
    email = (request.values.get("email") or "").strip()
    conn = get_conn()
    cur = conn.cursor()

    cur.execute(
        """
        SELECT p.passenger_id
        FROM   passenger p
        JOIN   group_passenger gp ON p.passenger_id = gp.passenger_id
        JOIN   trip_group      tg ON gp.group_id   = tg.group_id
        WHERE  p.email = %s
        AND    gp.group_id = %s
        AND    tg.end_date < CURRENT_DATE;
        """,
        (email, group_id),
    )
    pax_row = cur.fetchone()
    if not pax_row:
        cur.close(); conn.close()
        flash("Trip not found, not yet completed, or you weren't on it.", "error")
        return redirect(url_for("reviews", email=email))
    passenger_id = pax_row["passenger_id"]

    if request.method == "POST":
        target_raw = (request.form.get("target") or "").strip()
        rating_raw = request.form.get("rating")
        review_text = (request.form.get("review_text") or "").strip() or None

        if ":" not in target_raw or not rating_raw:
            flash("Pick something to review and a rating.", "error")
            return redirect(url_for("review_new", group_id=group_id, email=email))
        target_kind, _, target_id_raw = target_raw.partition(":")
        if target_kind not in ("accommodation", "transportation"):
            flash("Pick something to review and a rating.", "error")
            return redirect(url_for("review_new", group_id=group_id, email=email))
        try:
            target_id = int(target_id_raw)
            rating = int(rating_raw)
        except ValueError:
            flash("Invalid review submission.", "error")
            return redirect(url_for("review_new", group_id=group_id, email=email))
        if not 1 <= rating <= 5:
            flash("Rating must be between 1 and 5.", "error")
            return redirect(url_for("review_new", group_id=group_id, email=email))

        if target_kind == "accommodation":
            cur.execute(
                "SELECT 1 FROM group_accommodation WHERE group_id = %s AND accommodation_id = %s;",
                (group_id, target_id),
            )
        else:
            cur.execute(
                "SELECT 1 FROM group_transportation WHERE group_id = %s AND transportation_id = %s;",
                (group_id, target_id),
            )
        if not cur.fetchone():
            cur.close(); conn.close()
            flash("That item isn't part of this trip.", "error")
            return redirect(url_for("review_new", group_id=group_id, email=email))

        try:
            cur.execute(
                """
                INSERT INTO review (passenger_id, rating, review_text,
                                    accommodation_id, transportation_id)
                VALUES (%s, %s, %s, %s, %s);
                """,
                (
                    passenger_id, rating, review_text,
                    target_id if target_kind == "accommodation" else None,
                    target_id if target_kind == "transportation" else None,
                ),
            )
            conn.commit()
            flash("Thanks — your review was posted.", "success")
        except Exception as e:
            conn.rollback()
            flash(f"Could not save review: {e}", "error")
        finally:
            cur.close(); conn.close()
        return redirect(url_for("reviews", email=email))

    cur.execute(
        """
        SELECT a.accommodation_id, a.name, a.type
        FROM   group_accommodation ga
        JOIN   accommodation a ON ga.accommodation_id = a.accommodation_id
        WHERE  ga.group_id = %s;
        """,
        (group_id,),
    )
    accoms = cur.fetchall()

    cur.execute(
        """
        SELECT t.transportation_id, t.type, t.carrier, t.flight_number,
               t.cruise_number, t.car_type
        FROM   group_transportation gt
        JOIN   transportation t ON gt.transportation_id = t.transportation_id
        WHERE  gt.group_id = %s
        ORDER  BY gt.leg_order;
        """,
        (group_id,),
    )
    transports = cur.fetchall()

    cur.execute(
        """
        SELECT tg.group_id, tg.start_date, tg.end_date,
               ld.city || ', ' || ld.country AS destination
        FROM   trip_group tg
        JOIN   location ld ON tg.destination_location_id = ld.location_id
        WHERE  tg.group_id = %s;
        """,
        (group_id,),
    )
    trip = cur.fetchone()

    cur.close(); conn.close()
    return render_template(
        "review_new.html", trip=trip, email=email,
        accoms=accoms, transports=transports,
    )


@app.route("/data")
def data_browser():
    conn = get_conn()
    cur = conn.cursor()

    cur.execute(
        """
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = 'public'
          AND table_type = 'BASE TABLE'
        ORDER BY table_name;
        """
    )
    tables = [row["table_name"] for row in cur.fetchall()]

    selected_table = (request.args.get("table") or "").strip()
    if not selected_table and tables:
        selected_table = "location" if "location" in tables else tables[0]

    columns = []
    rows = []
    row_count = None
    schema_columns = []

    if selected_table:
        if selected_table not in tables:
            flash("Unknown table.", "error")
            selected_table = tables[0] if tables else ""

        if selected_table:
            cur.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = %s
                ORDER BY ordinal_position;
                """,
                (selected_table,),
            )
            columns = [r["column_name"] for r in cur.fetchall()]

            cur.execute(
                """
                SELECT kcu.column_name
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu
                  ON tc.constraint_name = kcu.constraint_name
                 AND tc.table_schema = kcu.table_schema
                WHERE tc.table_schema = 'public'
                  AND tc.table_name = %s
                  AND tc.constraint_type = 'PRIMARY KEY'
                ORDER BY kcu.ordinal_position;
                """,
                (selected_table,),
            )
            pk_cols = {r["column_name"] for r in cur.fetchall()}

            cur.execute(
                """
                SELECT kcu.column_name,
                       ccu.table_name  AS foreign_table,
                       ccu.column_name AS foreign_column
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu
                  ON tc.constraint_name = kcu.constraint_name
                 AND tc.table_schema = kcu.table_schema
                JOIN information_schema.referential_constraints rc
                  ON tc.constraint_name = rc.constraint_name
                 AND tc.table_schema = rc.constraint_schema
                JOIN information_schema.constraint_column_usage ccu
                  ON rc.unique_constraint_name = ccu.constraint_name
                 AND rc.unique_constraint_schema = ccu.constraint_schema
                WHERE tc.table_schema = 'public'
                  AND tc.table_name = %s
                  AND tc.constraint_type = 'FOREIGN KEY'
                ORDER BY kcu.ordinal_position;
                """,
                (selected_table,),
            )
            fk_map = {}
            for r in cur.fetchall():
                fk_map.setdefault(r["column_name"], []).append(
                    {"table": r["foreign_table"], "column": r["foreign_column"]}
                )

            cur.execute(
                """
                SELECT column_name, data_type, is_nullable
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = %s
                ORDER BY ordinal_position;
                """,
                (selected_table,),
            )
            schema_columns = [
                {
                    "name": r["column_name"],
                    "type": r["data_type"],
                    "nullable": (r["is_nullable"] == "YES"),
                    "is_pk": (r["column_name"] in pk_cols),
                    "fk_refs": fk_map.get(r["column_name"], []),
                }
                for r in cur.fetchall()
            ]

            cur.execute(
                sql.SQL("SELECT COUNT(*) AS count FROM {};").format(
                    sql.Identifier(selected_table)
                )
            )
            row_count = cur.fetchone()["count"]

            cur.execute(
                sql.SQL("SELECT * FROM {} LIMIT 25;").format(
                    sql.Identifier(selected_table)
                )
            )
            rows = cur.fetchall()

    cur.close()
    conn.close()

    return render_template(
        "data.html",
        tables=tables,
        selected_table=selected_table,
        columns=columns,
        rows=rows,
        row_count=row_count,
        schema_columns=schema_columns,
    )


@app.route("/analytics")
def analytics():
    queries = load_complex_queries()
    selected_raw = (request.args.get("q") or "").strip()

    selected_id = None
    if selected_raw:
        try:
            selected_id = int(selected_raw)
        except ValueError:
            selected_id = None

    result = None
    if selected_id is not None:
        if selected_id not in queries:
            flash("Unknown query selection.", "error")
        else:
            conn = get_conn()
            cur = conn.cursor()
            try:
                cur.execute(queries[selected_id]["sql"])
                rows = cur.fetchall()
                columns = [d.name for d in cur.description] if cur.description else []
                result = {
                    "id": selected_id,
                    "title": queries[selected_id]["title"],
                    "columns": columns,
                    "rows": rows,
                    "row_count": len(rows),
                }
            except Exception as e:
                flash(f"Query failed: {e}", "error")
            finally:
                cur.close()
                conn.close()

    ordered_queries = [
        {"id": qid, "title": q["title"], "sql": q["sql"]}
        for qid, q in sorted(queries.items(), key=lambda x: x[0])
    ]

    return render_template(
        "analytics.html",
        queries=ordered_queries,
        selected_id=selected_id,
        result=result,
    )


if __name__ == "__main__":
    app.run(debug=True)
