"""
Travel Agency System — controlled synthetic data generator.

Demo-ready: every record is geographically, temporally, and financially consistent.
After seeding, validate_data.py runs automatically inside the same transaction;
hard errors (FK breaks, source==destination, hotel/activity not at destination,
rating out of range, etc.) trigger a rollback. Soft warnings (payment drift,
group size mismatch within tolerance) print to stdout but do not abort.

Order of operations:
    truncate -> location -> passenger -> employee -> transportation
    -> accommodation -> activity -> trip_group -> junctions
    -> payment -> review -> validation -> commit/rollback

Determinism: Faker.seed(42) and random.seed(42) make every run identical.
Demo "today": 2026-05-02. Trips dated before this are eligible for reviews;
trips dated after are eligible for the /browse search demo.
"""

import random
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta

import psycopg2
from faker import Faker

# ----- DB CONFIG -----
DB_CONFIG = {
    "dbname": os.getenv("TRAVEL_DB_NAME", "travel_agency"),
    "user": os.getenv("TRAVEL_DB_USER", "postgres"),
    "password": os.getenv("TRAVEL_DB_PASSWORD", "postgres"),
    "host": os.getenv("TRAVEL_DB_HOST", "localhost"),
    "port": int(os.getenv("TRAVEL_DB_PORT", "5432")),
}

# ----- DEMO CONSTANTS -----
DEMO_TODAY        = date(2026, 5, 2)
FUTURE_WINDOW     = (date(2026, 5, 3),  date(2026, 8, 31))
PAST_WINDOW       = (date(2025, 6, 1),  date(2026, 4, 25))
PEAK_MONTHS       = {6, 7, 8, 12}
OFF_PEAK_MONTHS   = {3, 4, 10, 11}

# ----- TARGET ROW COUNTS -----
N_LOCATIONS      = 40
N_PASSENGERS     = 80
N_EMPLOYEES      = 40   # 5 directors + 10 managers + 25 agents
N_TRANSPORTATION = 280  # anchor + spoke + random fill
N_ACCOMMODATIONS = 150  # every city ≥2, anchors ≥5
N_ACTIVITIES     = 180  # every city ≥2, curated cities full catalog
N_TRIP_GROUPS    = 70

fake = Faker()
Faker.seed(42)
random.seed(42)

# ============================================================================
# CITY METADATA
#   (city, state, country, region, coastal, popularity_tier)
#   tier 1 = heavy traffic, tier 2 = medium, tier 3 = light
# ============================================================================
CITY_DATA = [
    ("New York",       "NY",  "USA",            "North America", False, 1),
    ("Los Angeles",    "CA",  "USA",            "North America", True,  2),
    ("Chicago",        "IL",  "USA",            "North America", False, 3),
    ("Miami",          "FL",  "USA",            "North America", True,  3),
    ("Las Vegas",      "NV",  "USA",            "North America", False, 3),
    ("San Francisco",  "CA",  "USA",            "North America", True,  3),
    ("Seattle",        "WA",  "USA",            "North America", True,  3),
    ("Boston",         "MA",  "USA",            "North America", True,  3),
    ("Honolulu",       "HI",  "USA",            "North America", True,  3),
    ("Denver",         "CO",  "USA",            "North America", False, 3),
    ("London",         None,  "UK",             "Europe",        True,  1),
    ("Paris",          None,  "France",         "Europe",        False, 1),
    ("Rome",           None,  "Italy",          "Europe",        True,  2),
    ("Barcelona",      None,  "Spain",          "Europe",        True,  3),
    ("Berlin",         None,  "Germany",        "Europe",        False, 3),
    ("Amsterdam",      None,  "Netherlands",    "Europe",        True,  3),
    ("Vienna",         None,  "Austria",        "Europe",        False, 3),
    ("Prague",         None,  "Czech Republic", "Europe",        False, 3),
    ("Athens",         None,  "Greece",         "Europe",        True,  3),
    ("Lisbon",         None,  "Portugal",       "Europe",        True,  3),
    ("Tokyo",          None,  "Japan",          "Asia",          True,  1),
    ("Seoul",          None,  "South Korea",    "Asia",          True,  3),
    ("Bangkok",        None,  "Thailand",       "Asia",          True,  2),
    ("Singapore",      None,  "Singapore",      "Asia",          True,  2),
    ("Hong Kong",      None,  "China",          "Asia",          True,  3),
    ("Mumbai",         "MH",  "India",          "Asia",          True,  3),
    ("Delhi",          "DL",  "India",          "Asia",          False, 3),
    ("Dubai",          None,  "UAE",            "Middle East",   True,  1),
    ("Istanbul",       None,  "Turkey",         "Europe/Asia",   True,  3),
    ("Bali",           None,  "Indonesia",      "Asia",          True,  3),
    ("Sydney",         "NSW", "Australia",      "Oceania",       True,  2),
    ("Melbourne",      "VIC", "Australia",      "Oceania",       True,  3),
    ("Auckland",       None,  "New Zealand",    "Oceania",       True,  3),
    ("Toronto",        "ON",  "Canada",         "North America", False, 3),
    ("Vancouver",      "BC",  "Canada",         "North America", True,  3),
    ("Mexico City",    None,  "Mexico",         "Latin America", False, 3),
    ("Cancun",         None,  "Mexico",         "Latin America", True,  3),
    ("Rio de Janeiro", None,  "Brazil",         "Latin America", True,  3),
    ("Buenos Aires",   None,  "Argentina",      "Latin America", True,  3),
    ("Cape Town",      None,  "South Africa",   "Africa",        True,  3),
]
CITY_BY_NAME = {row[0]: row for row in CITY_DATA}

# Region pairs where overland transport (Bus/CarRental cross-city) is plausible.
# Within the same region is always allowed; this set adds a few cross-region edges.
OVERLAND_PAIRS = {
    frozenset(["Europe/Asia", "Europe"]),
    frozenset(["Europe/Asia", "Asia"]),
    frozenset(["Middle East", "Asia"]),
}

# Anchor routes are over-seeded so the live demo never sees an empty browse page.
# Each route gets multiple flights, hotels, activities, and (when realistic) cruises.
ANCHOR_ROUTES = [
    ("New York",      "London"),
    ("Los Angeles",   "Tokyo"),
    ("Miami",         "Cancun"),
    ("Dubai",         "Mumbai"),
    ("New York",      "Paris"),
    ("San Francisco", "Honolulu"),
    ("Singapore",     "Bali"),
]
ANCHOR_DESTS = {dst for _, dst in ANCHOR_ROUTES} | {src for src, _ in ANCHOR_ROUTES}

# Real airlines, scoped by region so flights look believable.
CARRIERS_BY_REGION = {
    "North America": ["Delta", "United", "American Airlines", "JetBlue", "Alaska Airlines"],
    "Europe":        ["British Airways", "Lufthansa", "Air France", "KLM", "Iberia", "Virgin Atlantic"],
    "Asia":          ["JAL", "ANA", "Singapore Airlines", "Cathay Pacific", "Korean Air", "Thai Airways"],
    "Middle East":   ["Emirates", "Qatar Airways", "Etihad"],
    "Oceania":       ["Qantas", "Air New Zealand"],
    "Latin America": ["LATAM", "Aeromexico", "Avianca"],
    "Africa":        ["South African Airways", "Ethiopian Airlines"],
    "Europe/Asia":   ["Turkish Airlines"],
}

CRUISE_LINES = [
    "Royal Caribbean", "Norwegian Cruise Line", "Carnival Cruise Line",
    "MSC Cruises", "Celebrity Cruises", "Princess Cruises", "Holland America",
]

# ============================================================================
# HOTEL NAMING (semi-fictional, city-themed)
# ============================================================================
HOTEL_THEMES = {
    "New York":      ["Manhattan", "Hudson", "Park Avenue", "Tribeca", "Empire", "Brooklyn Bridge"],
    "London":        ["Westminster", "Kensington", "Mayfair", "Royal", "Greenwich", "Thames"],
    "Paris":         ["Etoile", "Marais", "Saint-Germain", "Eiffel", "Opera", "Champs"],
    "Tokyo":         ["Sakura", "Ginza", "Shibuya", "Asakusa", "Imperial", "Roppongi"],
    "Dubai":         ["Marina", "Downtown", "Burj", "Palm", "Jumeirah", "Desert Pearl"],
    "Mumbai":        ["Marine Drive", "Colaba", "Bandra", "Gateway", "Juhu", "Worli"],
    "Los Angeles":   ["Hollywood", "Sunset", "Beverly", "Pacific", "Santa Monica", "Venice Beach"],
    "Miami":         ["South Beach", "Brickell", "Coconut Grove", "Art Deco", "Bayside"],
    "Cancun":        ["Hotel Zone", "Playa", "Riviera", "Caribbean", "Maya Beach"],
    "San Francisco": ["Bay Bridge", "Nob Hill", "Fisherman's Wharf", "Golden Gate", "Union Square"],
    "Honolulu":      ["Waikiki", "Diamond Head", "Aloha", "Pacific Pearl", "Royal Hawaiian"],
    "Singapore":     ["Marina Bay", "Orchard", "Sentosa", "Raffles", "Clarke Quay"],
    "Bali":          ["Ubud", "Seminyak", "Kuta", "Nusa Dua", "Canggu"],
    "Rome":          ["Trastevere", "Vatican", "Colosseo", "Pantheon", "Borghese"],
    "Sydney":        ["Harbour", "Bondi", "Darling", "Opera House", "Manly"],
    "Bangkok":       ["Sukhumvit", "Silom", "Riverside", "Old City", "Siam"],
}
HOTEL_SUFFIXES = ["Hotel", "Suites", "Inn", "Resort", "Lodge", "House", "Plaza", "Boutique"]
HOTEL_TYPE_WEIGHTS = {
    "Hotel": 0.40, "Resort": 0.20, "Hostel": 0.10,
    "Airbnb": 0.15, "Lodge": 0.10, "Motel": 0.05,
}
HOTEL_TYPE_RATE_MULT = {
    "Hotel": 1.0, "Resort": 1.5, "Hostel": 0.25,
    "Airbnb": 0.7, "Lodge": 0.85, "Motel": 0.45,
}
FACILITY_POOL = ["Pool", "Gym", "Wi-Fi", "Spa", "Restaurant",
                 "Parking", "Beach Access", "Bar", "Concierge", "Room Service"]

# ============================================================================
# ACTIVITY CATALOGS
#   Curated per anchor / tier-1 city; everywhere else uses generic catalog.
#   Schema: (name, type, base_duration_hrs, (lo_price, hi_price))
# ============================================================================
CURATED_ACTIVITIES = {
    "London": [
        ("London Eye Ride",            "Sightseeing", 1.5, (35, 65)),
        ("Tower of London Tour",       "Cultural",    3.0, (40, 90)),
        ("Westminster Walking Tour",   "Sightseeing", 2.5, (25, 60)),
        ("Thames River Cruise",        "Sightseeing", 2.0, (30, 70)),
        ("Harry Potter Studio",        "Cultural",    5.0, (90, 160)),
        ("West End Show",              "Cultural",    3.0, (80, 200)),
        ("British Museum Pass",        "Cultural",    3.0, (20, 50)),
    ],
    "Paris": [
        ("Eiffel Tower Skip-the-Line", "Sightseeing", 2.0, (50, 120)),
        ("Louvre Museum Tour",         "Cultural",    3.0, (40, 100)),
        ("Seine River Dinner Cruise",  "Food & Drink", 3.0, (90, 180)),
        ("Versailles Day Trip",        "Cultural",    8.0, (80, 160)),
        ("Montmartre Wine Tasting",    "Food & Drink", 2.5, (60, 130)),
        ("Champs-Elysees Walking Tour","Sightseeing", 2.0, (25, 55)),
    ],
    "Tokyo": [
        ("Sushi Making Class",         "Food & Drink", 3.0, (70, 140)),
        ("Mt Fuji Day Trip",           "Adventure",   10.0, (120, 240)),
        ("Shibuya Walking Tour",       "Sightseeing", 2.5, (25, 60)),
        ("Tea Ceremony Experience",    "Cultural",    2.0, (50, 110)),
        ("Tokyo Skytree Observation",  "Sightseeing", 1.5, (30, 70)),
        ("Tsukiji Market Tour",        "Food & Drink", 3.0, (60, 130)),
    ],
    "New York": [
        ("Statue of Liberty Ferry",    "Sightseeing", 3.0, (30, 70)),
        ("Broadway Show Ticket",       "Cultural",    3.0, (90, 250)),
        ("Central Park Bike Rental",   "Outdoor",     3.0, (20, 50)),
        ("Empire State Observatory",   "Sightseeing", 1.5, (45, 80)),
        ("MoMA Museum Pass",           "Cultural",    3.0, (25, 60)),
        ("Brooklyn Food Tour",         "Food & Drink", 3.0, (70, 140)),
    ],
    "Los Angeles": [
        ("Universal Studios Day Pass", "Adventure",   8.0, (110, 200)),
        ("Hollywood Sign Hike",        "Outdoor",     3.0, (20, 50)),
        ("Disneyland Day Pass",        "Adventure",  10.0, (130, 220)),
        ("Santa Monica Pier Tour",     "Sightseeing", 2.0, (25, 55)),
        ("Beverly Hills Bus Tour",     "Sightseeing", 2.5, (40, 80)),
    ],
    "Miami": [
        ("South Beach Walking Tour",   "Sightseeing", 2.0, (20, 50)),
        ("Everglades Airboat",         "Adventure",   4.0, (80, 160)),
        ("Art Deco District Tour",     "Cultural",    2.0, (30, 60)),
        ("Sunset Sailing Cruise",      "Water Sport", 3.0, (70, 140)),
        ("Wynwood Walls Art Walk",     "Cultural",    2.0, (25, 55)),
    ],
    "Cancun": [
        ("Snorkeling at MUSA",         "Water Sport", 4.0, (60, 120)),
        ("Chichen Itza Day Trip",      "Cultural",   10.0, (100, 180)),
        ("Cenote Swimming Tour",       "Adventure",   5.0, (70, 140)),
        ("Catamaran to Isla Mujeres",  "Water Sport", 6.0, (80, 160)),
        ("Xcaret Eco Park",            "Adventure",   8.0, (110, 200)),
    ],
    "Dubai": [
        ("Desert Safari with Dinner",  "Adventure",   6.0, (100, 200)),
        ("Burj Khalifa At The Top",    "Sightseeing", 1.5, (50, 120)),
        ("Dubai Marina Dhow Cruise",   "Water Sport", 3.0, (70, 140)),
        ("Skydive Dubai",              "Adventure",   2.0, (450, 700)),
        ("Old Dubai Heritage Tour",    "Cultural",    3.0, (40, 90)),
    ],
    "Mumbai": [
        ("Elephanta Caves Day Trip",   "Cultural",    6.0, (40, 90)),
        ("Bollywood Studio Tour",      "Cultural",    4.0, (50, 110)),
        ("Mumbai Heritage Walk",       "Sightseeing", 3.0, (20, 50)),
        ("Dharavi Community Tour",     "Cultural",    3.0, (30, 70)),
        ("Gateway of India Boat",      "Sightseeing", 1.5, (15, 40)),
    ],
    "San Francisco": [
        ("Alcatraz Island Tour",       "Cultural",    3.0, (50, 110)),
        ("Golden Gate Bike Tour",      "Outdoor",     4.0, (40, 90)),
        ("Cable Car Day Pass",         "Sightseeing", 2.0, (15, 40)),
        ("Napa Valley Wine Day",       "Food & Drink", 10.0, (130, 250)),
        ("Pier 39 Sea Lion Tour",      "Wildlife",    1.5, (15, 40)),
    ],
    "Honolulu": [
        ("Pearl Harbor Memorial",      "Cultural",    4.0, (30, 70)),
        ("Diamond Head Sunrise Hike",  "Outdoor",     3.0, (20, 50)),
        ("Waikiki Surfing Lesson",     "Water Sport", 2.0, (70, 130)),
        ("Hawaiian Luau Dinner",       "Cultural",    4.0, (110, 200)),
        ("Hanauma Bay Snorkeling",     "Water Sport", 4.0, (50, 110)),
    ],
    "Singapore": [
        ("Gardens by the Bay",         "Sightseeing", 3.0, (30, 70)),
        ("Sentosa Island Day Pass",    "Adventure",   8.0, (60, 130)),
        ("Night Safari",               "Wildlife",    4.0, (50, 110)),
        ("Marina Bay River Cruise",    "Sightseeing", 2.0, (30, 70)),
        ("Hawker Centre Food Tour",    "Food & Drink", 3.0, (60, 120)),
    ],
    "Bali": [
        ("Uluwatu Temple Sunset",      "Cultural",    4.0, (40, 90)),
        ("Mt Batur Sunrise Trek",      "Adventure",   8.0, (60, 130)),
        ("Ubud Yoga Retreat Day",      "Wellness",    6.0, (50, 110)),
        ("Kuta Surfing Lesson",        "Water Sport", 2.0, (40, 90)),
        ("Tegallalang Rice Terraces",  "Sightseeing", 4.0, (35, 80)),
    ],
}

GENERIC_ACTIVITIES = [
    ("City Walking Tour",       "Sightseeing", 2.0, (15, 50)),
    ("Local Cooking Class",     "Food & Drink", 3.0, (50, 130)),
    ("Wine Tasting",            "Food & Drink", 2.0, (40, 110)),
    ("Helicopter City Tour",    "Adventure",   1.5, (180, 400)),
    ("Hot Air Balloon Ride",    "Adventure",   2.0, (160, 380)),
    ("Local Museum Pass",       "Cultural",    3.0, (15, 50)),
    ("Day Hike to Viewpoint",   "Outdoor",     6.0, (20, 60)),
    ("Photography Walking Tour","Cultural",    3.0, (40, 90)),
]
GENERIC_COASTAL_ACTIVITIES = [
    ("Snorkeling Trip",         "Water Sport", 3.0, (40, 100)),
    ("Sunset Sailing Cruise",   "Water Sport", 3.0, (60, 140)),
    ("Whale Watching",          "Wildlife",    4.0, (70, 160)),
    ("Beach Yoga Retreat",      "Wellness",    2.0, (25, 60)),
]

# ============================================================================
# CITY HOTEL TIER (overrides type-multiplier with absolute base bands)
# ============================================================================
LUXURY_CITIES = {"New York", "London", "Paris", "Tokyo", "Dubai",
                 "Singapore", "Hong Kong", "Sydney", "Honolulu"}
BUDGET_CITIES = {"Bangkok", "Bali", "Mexico City", "Cancun",
                 "Mumbai", "Delhi", "Istanbul", "Prague",
                 "Buenos Aires", "Cape Town"}

# ============================================================================
# HELPERS
# ============================================================================
def season_multiplier(d: date) -> float:
    if d.month in PEAK_MONTHS:     return 1.25
    if d.month in OFF_PEAK_MONTHS: return 0.90
    return 1.0


def is_completed(end: date) -> bool:
    return end < DEMO_TODAY


def overland_ok(meta_a, meta_b) -> bool:
    """Return True if Bus / cross-city CarRental is plausible between two cities."""
    if meta_a is None or meta_b is None:
        return False
    if meta_a[3] == meta_b[3]:                       # same region
        return True
    return frozenset([meta_a[3], meta_b[3]]) in OVERLAND_PAIRS


def cruise_ok(meta_a, meta_b) -> bool:
    """Both cities must be coastal/island for a Cruise to make sense."""
    return bool(meta_a and meta_b and meta_a[4] and meta_b[4])


def valid_transport_types(city_a: str, city_b: str) -> list[str]:
    meta_a = CITY_BY_NAME.get(city_a)
    meta_b = CITY_BY_NAME.get(city_b)
    types = ["Flight", "Flight", "Flight"]
    if overland_ok(meta_a, meta_b):
        types += ["Bus", "CarRental", "CarRental"]
    if cruise_ok(meta_a, meta_b):
        types.append("Cruise")
    return types


def carrier_for_route(src_city: str, dst_city: str) -> str:
    """Pick a carrier whose home region is one of the route's endpoints."""
    src_region = CITY_BY_NAME[src_city][3]
    dst_region = CITY_BY_NAME[dst_city][3]
    pool = []
    pool += CARRIERS_BY_REGION.get(src_region, [])
    pool += CARRIERS_BY_REGION.get(dst_region, [])
    if not pool:
        pool = ["Delta"]
    return random.choice(pool)


def domestic_or_international(src_city: str, dst_city: str) -> str:
    return "domestic" if CITY_BY_NAME[src_city][2] == CITY_BY_NAME[dst_city][2] else "international"


def random_date_in(window: tuple[date, date]) -> date:
    lo, hi = window
    delta = (hi - lo).days
    return lo + timedelta(days=random.randint(0, delta))


# ============================================================================
# TRUNCATE
# ============================================================================
def truncate_all(cur):
    cur.execute("""
        TRUNCATE TABLE
            review, payment,
            group_activity, group_accommodation, group_transportation, group_passenger,
            trip_group, activity, accommodation, transportation,
            employee, passenger, location
        RESTART IDENTITY CASCADE;
    """)


# ============================================================================
# SEED: LOCATION
# ============================================================================
def seed_locations(cur):
    rows = [(c, s, ctry) for (c, s, ctry, *_rest) in CITY_DATA[:N_LOCATIONS]]
    cur.executemany(
        "INSERT INTO location (city, state, country) VALUES (%s, %s, %s);",
        rows,
    )
    print(f"  OK {len(rows)} locations")


# ============================================================================
# SEED: PASSENGER (Faker only for names/emails/phones)
# ============================================================================
def seed_passengers(cur):
    genders = ["Male", "Female", "Other", "Prefer not to say"]
    rows = []
    for _ in range(N_PASSENGERS):
        rows.append((
            fake.name(),
            random.choices(genders, weights=[45, 45, 5, 5])[0],
            random.randint(18, 75),
            fake.unique.email(),
            fake.phone_number()[:30],
        ))
    cur.executemany(
        "INSERT INTO passenger (name, gender, age, email, phone) VALUES (%s, %s, %s, %s, %s);",
        rows,
    )
    print(f"  OK {N_PASSENGERS} passengers")


# ============================================================================
# SEED: EMPLOYEE (3-level hierarchy: 5 Director -> 10 Manager -> 25 Agent)
# ============================================================================
def seed_employees(cur):
    # Directors
    director_rows = []
    for _ in range(5):
        director_rows.append((
            fake.name(), "Director",
            fake.date_between(start_date="-12y", end_date="-5y"),
            None,
        ))
    cur.executemany(
        "INSERT INTO employee (name, role, join_date, supervisor_id) "
        "VALUES (%s, %s, %s, %s) RETURNING employee_id;",
        director_rows,
    )
    cur.execute("SELECT employee_id FROM employee WHERE role = 'Director';")
    director_ids = [r[0] for r in cur.fetchall()]

    # Managers
    manager_rows = []
    for _ in range(10):
        manager_rows.append((
            fake.name(), "Manager",
            fake.date_between(start_date="-8y", end_date="-2y"),
            random.choice(director_ids),
        ))
    cur.executemany(
        "INSERT INTO employee (name, role, join_date, supervisor_id) "
        "VALUES (%s, %s, %s, %s);",
        manager_rows,
    )
    cur.execute("SELECT employee_id FROM employee WHERE role = 'Manager';")
    manager_ids = [r[0] for r in cur.fetchall()]

    # Agents
    agent_rows = []
    agent_roles = ["Travel Agent", "Senior Agent", "Customer Support"]
    for _ in range(N_EMPLOYEES - 5 - 10):
        agent_rows.append((
            fake.name(), random.choice(agent_roles),
            fake.date_between(start_date="-5y", end_date="today"),
            random.choice(manager_ids),
        ))
    cur.executemany(
        "INSERT INTO employee (name, role, join_date, supervisor_id) "
        "VALUES (%s, %s, %s, %s);",
        agent_rows,
    )
    print(f"  OK {N_EMPLOYEES} employees (5 directors, 10 managers, "
          f"{N_EMPLOYEES - 15} agents)")


# ============================================================================
# SEED: TRANSPORTATION (anchor over-seed first, then weighted fill)
# ============================================================================
def _make_transport_row(src_id, src_city, dst_id, dst_city, ttype,
                        depart: datetime):
    """Build one transportation tuple. Cars are same-source-and-destination."""
    src_meta = CITY_BY_NAME[src_city]
    dst_meta = CITY_BY_NAME[dst_city]
    same_country = src_meta[2] == dst_meta[2]
    same_region  = src_meta[3] == dst_meta[3]

    carrier = flight_no = cruise_no = car_type = rental_days = conf_id = None
    tcls = None
    arrive = depart + timedelta(hours=2)

    if ttype == "Flight":
        if same_country:
            base_lo, base_hi = 80, 400
        else:
            base_lo, base_hi = 400, 2000
        base_fare = random.uniform(base_lo, base_hi)
        flight_hrs = random.randint(1, 5) if same_region else random.randint(8, 17)
        arrive = depart + timedelta(hours=flight_hrs, minutes=random.randint(0, 59))
        carrier = carrier_for_route(src_city, dst_city)
        flight_no = f"{carrier[:2].upper()}{random.randint(100, 9999)}"
        tcls = random.choices(["Economy", "Business", "First"], weights=[72, 22, 6])[0]
        if   tcls == "Business": base_fare *= random.uniform(2.2, 3.2)
        elif tcls == "First":    base_fare *= random.uniform(4.5, 6.5)
        fare = round(base_fare * season_multiplier(depart.date()), 2)

    elif ttype == "Cruise":
        base_fare = random.uniform(800, 3500)
        cruise_days = random.randint(5, 14)
        arrive = depart + timedelta(days=cruise_days)
        cruise_no = f"CR{random.randint(1000, 9999)}"
        carrier   = random.choice(CRUISE_LINES)
        tcls      = random.choice(["Interior", "Oceanview", "Balcony", "Suite"])
        if   tcls == "Balcony": base_fare *= 1.3
        elif tcls == "Suite":   base_fare *= 1.8
        fare = round(base_fare * season_multiplier(depart.date()), 2)

    elif ttype == "CarRental":
        rental_days = random.randint(2, 14)
        daily_rate  = random.uniform(30, 120) * season_multiplier(depart.date())
        fare        = round(daily_rate * rental_days, 2)
        arrive      = depart + timedelta(days=rental_days)
        car_type    = random.choice(["Economy", "SUV", "Sedan", "Luxury", "Van", "Convertible"])
        conf_id     = fake.uuid4()[:8].upper()
        # Car rental: source = destination (rented at the destination city)
        src_id = dst_id

    elif ttype == "Bus":
        base_fare = random.uniform(15, 120)
        bus_hrs   = random.randint(2, 12)
        arrive    = depart + timedelta(hours=bus_hrs, minutes=random.randint(0, 30))
        fare      = round(base_fare * season_multiplier(depart.date()), 2)

    return (
        ttype, src_id, dst_id,
        depart, arrive, fare, tcls,
        carrier, flight_no, cruise_no,
        car_type, rental_days, conf_id,
    )


def seed_transportation(cur):
    cur.execute("SELECT location_id, city FROM location;")
    loc_rows = cur.fetchall()
    id_by_city = {city: lid for lid, city in loc_rows}
    all_ids    = [lid for lid, _ in loc_rows]

    rows = []

    # ---- Phase 1: anchor routes get rich coverage in BOTH directions ----
    for a_city, b_city in ANCHOR_ROUTES:
        for src_city, dst_city in [(a_city, b_city), (b_city, a_city)]:
            src_id = id_by_city[src_city]; dst_id = id_by_city[dst_city]
            # 3 flights spread across past + future windows, mixed classes
            for _ in range(3):
                depart_day = random_date_in((PAST_WINDOW[0], FUTURE_WINDOW[1]))
                depart = datetime.combine(depart_day,
                                          datetime.min.time()) + timedelta(hours=random.randint(6, 22))
                rows.append(_make_transport_row(src_id, src_city, dst_id, dst_city,
                                                "Flight", depart))
            # 1 cruise if both coastal
            if cruise_ok(CITY_BY_NAME[src_city], CITY_BY_NAME[dst_city]):
                depart_day = random_date_in((PAST_WINDOW[0], FUTURE_WINDOW[1]))
                depart = datetime.combine(depart_day, datetime.min.time())
                rows.append(_make_transport_row(src_id, src_city, dst_id, dst_city,
                                                "Cruise", depart))
        # 1 car rental at the destination of the canonical direction
        dst_id = id_by_city[b_city]
        depart_day = random_date_in(FUTURE_WINDOW)
        depart = datetime.combine(depart_day, datetime.min.time())
        rows.append(_make_transport_row(dst_id, b_city, dst_id, b_city,
                                        "CarRental", depart))

    # ---- Phase 1b: spoke coverage — every non-anchor city has 2 in + 2 out
    #                to/from random anchor cities so any anchor↔city demo works.
    anchor_cities = sorted(ANCHOR_DESTS)
    non_anchor_cities = [c for (c, *_rest) in CITY_DATA if c not in ANCHOR_DESTS]
    for nc in non_anchor_cities:
        nc_id = id_by_city[nc]
        for anchor in random.sample(anchor_cities, k=2):
            a_id = id_by_city[anchor]
            depart_day = random_date_in((PAST_WINDOW[0], FUTURE_WINDOW[1]))
            depart = datetime.combine(depart_day,
                                      datetime.min.time()) + timedelta(hours=random.randint(6, 22))
            rows.append(_make_transport_row(nc_id, nc, a_id, anchor, "Flight", depart))
        for anchor in random.sample(anchor_cities, k=2):
            a_id = id_by_city[anchor]
            depart_day = random_date_in((PAST_WINDOW[0], FUTURE_WINDOW[1]))
            depart = datetime.combine(depart_day,
                                      datetime.min.time()) + timedelta(hours=random.randint(6, 22))
            rows.append(_make_transport_row(a_id, anchor, nc_id, nc, "Flight", depart))

    # ---- Phase 2: random fill weighted by destination tier ----
    tier_weight = {1: 5, 2: 3, 3: 1}
    weighted_ids = []
    for lid, city in loc_rows:
        weighted_ids += [lid] * tier_weight[CITY_BY_NAME[city][5]]

    city_by_id = {lid: c for lid, c in loc_rows}
    while len(rows) < N_TRANSPORTATION:
        src_id = random.choice(weighted_ids)
        dst_id = random.choice(weighted_ids)
        if src_id == dst_id:
            continue
        src_city = city_by_id[src_id]
        dst_city = city_by_id[dst_id]
        valid = valid_transport_types(src_city, dst_city)
        ttype = random.choice(valid)
        depart_day = random_date_in((PAST_WINDOW[0], FUTURE_WINDOW[1]))
        depart = datetime.combine(depart_day,
                                  datetime.min.time()) + timedelta(hours=random.randint(6, 22))
        rows.append(_make_transport_row(src_id, src_city, dst_id, dst_city, ttype, depart))

    cur.executemany(
        """
        INSERT INTO transportation (
            type, source_location_id, destination_location_id,
            departure_time, arrival_time, fare, travel_class,
            carrier, flight_number, cruise_number,
            car_type, rental_days, confirmation_id
        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s);
        """,
        rows,
    )
    print(f"  OK {len(rows)} transportation rows "
          f"({sum(1 for r in rows if r[0]=='Flight')} flights, "
          f"{sum(1 for r in rows if r[0]=='Cruise')} cruises, "
          f"{sum(1 for r in rows if r[0]=='CarRental')} car rentals, "
          f"{sum(1 for r in rows if r[0]=='Bus')} buses)")


# ============================================================================
# SEED: ACCOMMODATION
# ============================================================================
def _hotel_name(city: str, atype: str) -> str:
    theme = random.choice(HOTEL_THEMES.get(city, [city]))
    suffix = random.choice(HOTEL_SUFFIXES)
    if atype == "Hostel":
        suffix = "Hostel"
    elif atype == "Resort":
        suffix = "Resort"
    elif atype == "Motel":
        suffix = "Motel"
    elif atype == "Airbnb":
        return f"{theme} Apartment by {fake.last_name()}"
    return f"The {theme} {suffix}"


def _hotel_rate(city: str, atype: str) -> float:
    if city in LUXURY_CITIES:
        base = random.uniform(150, 500)
    elif city in BUDGET_CITIES:
        base = random.uniform(25, 130)
    else:
        base = random.uniform(60, 220)
    return round(base * HOTEL_TYPE_RATE_MULT[atype], 2)


def seed_accommodations(cur):
    cur.execute("SELECT location_id, city FROM location;")
    loc_rows = cur.fetchall()
    id_by_city = {city: lid for lid, city in loc_rows}

    rows = []

    def _hotel_row(loc_id, city):
        atype = random.choices(list(HOTEL_TYPE_WEIGHTS),
                               weights=list(HOTEL_TYPE_WEIGHTS.values()))[0]
        rate = _hotel_rate(city, atype)
        discount = round(random.uniform(0, 20), 2) if random.random() < 0.3 else 0.0
        return (
            loc_id, _hotel_name(city, atype), atype,
            max(rate, 12.0),
            ", ".join(random.sample(FACILITY_POOL, random.randint(2, 6))),
            discount,
        )

    # Phase 1a: every city gets 2 hotels so empty-result demos are impossible
    for lid, city in loc_rows:
        for _ in range(2):
            rows.append(_hotel_row(lid, city))

    # Phase 1b: anchor destinations get 3 more (5 total each)
    for city in ANCHOR_DESTS:
        loc_id = id_by_city[city]
        for _ in range(3):
            rows.append(_hotel_row(loc_id, city))

    # Phase 2: weighted fill across all cities
    tier_weight = {1: 4, 2: 2, 3: 1}
    weighted_loc = []
    for lid, city in loc_rows:
        weighted_loc += [(lid, city)] * tier_weight[CITY_BY_NAME[city][5]]
    while len(rows) < N_ACCOMMODATIONS:
        loc_id, city = random.choice(weighted_loc)
        rows.append(_hotel_row(loc_id, city))

    cur.executemany(
        "INSERT INTO accommodation (location_id, name, type, rate_per_night, "
        "facilities, discount_pct) VALUES (%s, %s, %s, %s, %s, %s);",
        rows,
    )
    print(f"  OK {len(rows)} accommodations")


# ============================================================================
# SEED: ACTIVITY
# ============================================================================
def seed_activities(cur):
    cur.execute("SELECT location_id, city FROM location;")
    loc_rows = cur.fetchall()
    id_by_city = {city: lid for lid, city in loc_rows}

    rows = []

    def _activity_row(loc_id, name, atype, base_dur, lo, hi):
        price = round(random.uniform(lo, hi), 2)
        duration = round(base_dur + random.uniform(-0.25, 0.5), 2)
        return (loc_id, name, atype, price, max(duration, 0.5))

    # Phase 1a: every curated city gets its full catalog
    for city, catalog in CURATED_ACTIVITIES.items():
        if city not in id_by_city:
            continue
        loc_id = id_by_city[city]
        for name, atype, base_dur, (lo, hi) in catalog:
            rows.append(_activity_row(loc_id, name, atype, base_dur, lo, hi))

    # Phase 1b: every non-curated city gets 2 generic activities so no empty pages
    for lid, city in loc_rows:
        if city in CURATED_ACTIVITIES:
            continue
        coastal = CITY_BY_NAME[city][4]
        pool = list(GENERIC_ACTIVITIES) + (GENERIC_COASTAL_ACTIVITIES if coastal else [])
        for name, atype, base_dur, (lo, hi) in random.sample(pool, k=2):
            rows.append(_activity_row(lid, name, atype, base_dur, lo, hi))

    # Phase 2: random fill with generics at any city
    while len(rows) < N_ACTIVITIES:
        loc_id, city = random.choice(loc_rows)
        coastal = CITY_BY_NAME[city][4]
        pool = list(GENERIC_ACTIVITIES)
        if coastal:
            pool += GENERIC_COASTAL_ACTIVITIES
        name, atype, base_dur, (lo, hi) = random.choice(pool)
        rows.append(_activity_row(loc_id, name, atype, base_dur, lo, hi))

    cur.executemany(
        "INSERT INTO activity (location_id, name, type, price, duration_hours) "
        "VALUES (%s, %s, %s, %s, %s);",
        rows,
    )
    print(f"  OK {len(rows)} activities")


# ============================================================================
# SEED: TRIP_GROUPS (anchor + tier-weighted, mix of past + future)
# ============================================================================
PURPOSE_WEIGHTS = {
    "Leisure": 30, "Business": 18, "Honeymoon": 8, "Family Vacation": 18,
    "Adventure": 14, "Conference": 8, "Wedding": 4,
}
PURPOSE_DURATION = {
    "Leisure":         (5, 14), "Business":  (2, 6),
    "Honeymoon":       (7, 14), "Family Vacation": (5, 14),
    "Adventure":       (4, 12), "Conference": (3, 7),
    "Wedding":         (4, 9),
}


def seed_trip_groups(cur):
    cur.execute("SELECT location_id, city FROM location;")
    loc_rows = cur.fetchall()
    id_by_city = {city: lid for lid, city in loc_rows}
    cur.execute("SELECT employee_id FROM employee;")
    emp_ids = [r[0] for r in cur.fetchall()]

    tier_weight = {1: 5, 2: 3, 3: 1}
    weighted_loc = []
    for lid, city in loc_rows:
        weighted_loc += [(lid, city)] * tier_weight[CITY_BY_NAME[city][5]]

    rows = []

    # Phase 1: 2 future + 1 past trip per anchor route, direction randomized
    for a_city, b_city in ANCHOR_ROUTES:
        for window in [FUTURE_WINDOW, FUTURE_WINDOW, PAST_WINDOW]:
            src_city, dst_city = (a_city, b_city) if random.random() < 0.5 else (b_city, a_city)
            purpose = random.choices(list(PURPOSE_WEIGHTS),
                                     weights=list(PURPOSE_WEIGHTS.values()))[0]
            d_lo, d_hi = PURPOSE_DURATION[purpose]
            nights = random.randint(d_lo, d_hi)
            start = random_date_in((window[0], window[1] - timedelta(days=nights)))
            end   = start + timedelta(days=nights)
            size  = random.randint(1, 6)
            rows.append((
                size, id_by_city[src_city], id_by_city[dst_city],
                purpose, start, end,
                random.choice(emp_ids) if random.random() > 0.2 else None,
            ))

    # Phase 2: weighted random fill
    while len(rows) < N_TRIP_GROUPS:
        src_id, src_city = random.choice(weighted_loc)
        dst_id, dst_city = random.choice(weighted_loc)
        if src_id == dst_id:
            continue
        # Mix of past (40%) and future (60%) so reviews + browse both demo well
        in_past = random.random() < 0.40
        window = PAST_WINDOW if in_past else FUTURE_WINDOW
        purpose = random.choices(list(PURPOSE_WEIGHTS),
                                 weights=list(PURPOSE_WEIGHTS.values()))[0]
        d_lo, d_hi = PURPOSE_DURATION[purpose]
        nights = random.randint(d_lo, d_hi)
        start = random_date_in((window[0], window[1] - timedelta(days=nights)))
        end   = start + timedelta(days=nights)
        size  = random.randint(1, 6)
        rows.append((
            size, src_id, dst_id, purpose, start, end,
            random.choice(emp_ids) if random.random() > 0.2 else None,
        ))

    cur.executemany(
        """
        INSERT INTO trip_group (size, source_location_id, destination_location_id,
                                purpose, start_date, end_date, booked_by_employee_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s);
        """,
        rows,
    )
    print(f"  OK {len(rows)} trip groups")


# ============================================================================
# SEED: JUNCTIONS  (passengers, transports, accommodations, activities)
# Strict invariants enforced here:
#   • COUNT(group_passenger by group) == trip_group.size
#   • accommodation.location_id == trip_group.destination_location_id
#   • activity.location_id == trip_group.destination_location_id
#   • transport endpoints match trip endpoints (or CarRental at destination)
#   • activity.scheduled_date BETWEEN trip.start_date AND trip.end_date
# ============================================================================
def seed_junctions(cur):
    cur.execute("""
        SELECT tg.group_id, tg.size, tg.start_date, tg.end_date,
               tg.source_location_id, tg.destination_location_id,
               ls.city AS src_city, ld.city AS dst_city
        FROM   trip_group tg
        JOIN   location ls ON tg.source_location_id      = ls.location_id
        JOIN   location ld ON tg.destination_location_id = ld.location_id;
    """)
    groups = cur.fetchall()

    cur.execute("SELECT passenger_id FROM passenger;")
    pax_ids = [r[0] for r in cur.fetchall()]

    cur.execute("""
        SELECT t.transportation_id, t.type,
               t.source_location_id, t.destination_location_id, t.departure_time
        FROM   transportation t;
    """)
    trans_rows = cur.fetchall()

    # Indexes for fast lookup
    trans_by_route = defaultdict(list)
    cars_by_dest   = defaultdict(list)
    flights_by_route = defaultdict(list)
    for tid, ttype, src, dst, depart in trans_rows:
        trans_by_route[(src, dst)].append((tid, ttype, depart))
        if ttype == "Flight":
            flights_by_route[(src, dst)].append((tid, depart))
        if ttype == "CarRental":
            cars_by_dest[dst].append(tid)

    cur.execute("SELECT accommodation_id, location_id FROM accommodation;")
    accom_by_loc = defaultdict(list)
    for aid, lid in cur.fetchall():
        accom_by_loc[lid].append(aid)

    cur.execute("SELECT activity_id, location_id FROM activity;")
    act_by_loc = defaultdict(list)
    for aid, lid in cur.fetchall():
        act_by_loc[lid].append(aid)

    gp_rows, gt_rows, ga_rows, gact_rows = [], [], [], []

    for row in groups:
        gid, size, sd, ed, src_lid, dst_lid, src_city, dst_city = row

        # ---- Passengers: exactly `size` distinct passengers ----
        chosen_pax = random.sample(pax_ids, k=min(size, len(pax_ids)))
        for pax in chosen_pax:
            gp_rows.append((
                gid, pax,
                f"{random.randint(1, 30)}{random.choice('ABCDEF')}",
                fake.uuid4()[:10].upper(),
                random.choice([None, None, None, "Vegetarian meal",
                               "Window seat", "Wheelchair access"]),
            ))

        # ---- Transport: prefer flight on this route within trip window ----
        candidates = [
            (tid, dt) for tid, dt in flights_by_route.get((src_lid, dst_lid), [])
            if dt and sd - timedelta(days=2) <= dt.date() <= ed
        ]
        if not candidates:
            candidates = flights_by_route.get((src_lid, dst_lid), [])
        if candidates:
            tid, _ = random.choice(candidates)
            gt_rows.append((gid, tid, 1))

        # ---- Accommodation: must be in destination city ----
        dest_accoms = accom_by_loc.get(dst_lid, [])
        if dest_accoms:
            chosen = random.sample(dest_accoms, k=min(1, len(dest_accoms)))
            for aid in chosen:
                ga_rows.append((gid, aid, sd, ed, max(1, size // 2)))

        # ---- Activities: spread across distinct days within [sd, ed] ----
        dest_acts = act_by_loc.get(dst_lid, [])
        if dest_acts:
            n_acts = min(random.randint(0, 3), len(dest_acts))
            chosen_acts = random.sample(dest_acts, k=n_acts)
            trip_days = max(1, (ed - sd).days)
            day_offsets = random.sample(range(trip_days + 1),
                                        k=min(n_acts, trip_days + 1))
            for act_id, off in zip(chosen_acts, day_offsets):
                sched = sd + timedelta(days=off)
                gact_rows.append((gid, act_id, sched, random.randint(1, size)))

    cur.executemany(
        "INSERT INTO group_passenger (group_id, passenger_id, seat_number, "
        "ticket_number, special_requests) VALUES (%s, %s, %s, %s, %s) "
        "ON CONFLICT DO NOTHING;",
        gp_rows,
    )
    cur.executemany(
        "INSERT INTO group_transportation (group_id, transportation_id, leg_order) "
        "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING;",
        gt_rows,
    )
    cur.executemany(
        "INSERT INTO group_accommodation (group_id, accommodation_id, check_in, "
        "check_out, num_rooms) VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING;",
        ga_rows,
    )
    cur.executemany(
        "INSERT INTO group_activity (group_id, activity_id, scheduled_date, "
        "num_participants) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING;",
        gact_rows,
    )
    print(f"  OK junctions: {len(gp_rows)} GP, {len(gt_rows)} GT, "
          f"{len(ga_rows)} GA, {len(gact_rows)} GAct")


# ============================================================================
# SEED: PAYMENT
#   70% pay exactly the expected total, 30% drift +/- 5-15%.
#   This keeps Q6 ("underfunded trips") returning rows for the demo.
# ============================================================================
def seed_payments(cur):
    cur.execute("""
        SELECT  tg.group_id, tg.size,
                (tg.end_date - tg.start_date) AS nights,
                COALESCE((SELECT SUM(t.fare)
                          FROM group_transportation gt
                          JOIN transportation t ON gt.transportation_id = t.transportation_id
                          WHERE gt.group_id = tg.group_id), 0) AS trans_fare,
                COALESCE((SELECT SUM(a.rate_per_night
                                     * (1 - a.discount_pct / 100.0)
                                     * (ga.check_out - ga.check_in)
                                     * ga.num_rooms)
                          FROM group_accommodation ga
                          JOIN accommodation a ON ga.accommodation_id = a.accommodation_id
                          WHERE ga.group_id = tg.group_id), 0) AS hotel_cost,
                COALESCE((SELECT SUM(act.price)
                          FROM group_activity gact
                          JOIN activity act ON gact.activity_id = act.activity_id
                          WHERE gact.group_id = tg.group_id), 0) AS act_cost
        FROM    trip_group tg
        ORDER BY tg.group_id;
    """)
    groups = cur.fetchall()

    types = ["Credit Card", "Debit Card", "PayPal", "Bank Transfer", "Cash"]
    type_weights = [50, 25, 15, 7, 3]
    rows = []
    for g in groups:
        gid, size, nights, trans_fare, hotel_cost, act_cost = g
        nights = max(int(nights or 1), 1)
        expected = (float(trans_fare) * size
                    + float(hotel_cost)
                    + float(act_cost) * size)
        expected = max(expected, 50.0)

        if random.random() < 0.70:
            amount = round(expected, 2)
        else:
            amount = round(expected * random.uniform(0.85, 1.15), 2)

        ptype = random.choices(types, weights=type_weights)[0]
        last4  = f"{random.randint(0, 9999):04d}" if "Card" in ptype else None
        expiry = (f"{random.randint(1, 12):02d}/{random.randint(2026, 2030)}"
                  if "Card" in ptype else None)
        # Payment is taken at booking time, ~14-30 days before trip start
        cur.execute("SELECT start_date FROM trip_group WHERE group_id = %s;", (gid,))
        sd = cur.fetchone()[0]
        pay_date = datetime.combine(
            sd - timedelta(days=random.randint(7, 30)),
            datetime.min.time(),
        ) + timedelta(hours=random.randint(8, 22))

        rows.append((gid, ptype, last4, expiry, amount, pay_date))

    cur.executemany(
        "INSERT INTO payment (group_id, payment_type, card_last4, expiry_date, "
        "amount, payment_date) VALUES (%s, %s, %s, %s, %s, %s);",
        rows,
    )
    print(f"  OK {len(rows)} payments")


# ============================================================================
# SEED: REVIEWS  (only for completed trips; ~60% coverage)
# ============================================================================
def seed_reviews(cur):
    """Seed reviews for completed trips.

    Goal: generate 50+ reviews for demo, while staying valid under the
    validator rules (passenger must be on a completed trip that includes the
    reviewed accommodation/transportation).
    """
    target_review_count = 50

    cur.execute(
        """
        SELECT tg.group_id, tg.end_date
        FROM   trip_group tg
        WHERE  tg.end_date < %s;
        """,
        (DEMO_TODAY,),
    )
    completed = cur.fetchall()
    completed_gids = [r[0] for r in completed]

    positive = [
        "Absolutely loved it — exceeded all expectations.",
        "Fantastic experience, would highly recommend.",
        "Great value for money, very comfortable.",
        "Staff were incredibly helpful and friendly.",
        "Smooth and pleasant from start to finish.",
    ]
    mixed = [
        "Decent overall but a few minor hiccups.",
        "Good experience but slightly overpriced.",
        "Fine for the price, nothing extraordinary.",
        "Mostly good but the service was slow.",
    ]
    negative = [
        "Disappointing — did not match the description.",
        "Would not recommend, many issues throughout.",
        "Poor quality for the price paid.",
    ]

    def review_text(r):
        if r >= 4:
            return random.choice(positive)
        if r == 3:
            return random.choice(mixed)
        return random.choice(negative)

    # Precompute eligible pools per completed trip.
    eligible = []
    for gid, end_date in completed:
        cur.execute(
            "SELECT passenger_id FROM group_passenger WHERE group_id = %s;",
            (gid,),
        )
        pax_pool = [r[0] for r in cur.fetchall()]
        if not pax_pool:
            continue

        cur.execute(
            "SELECT accommodation_id FROM group_accommodation WHERE group_id = %s;",
            (gid,),
        )
        accoms = [r[0] for r in cur.fetchall()]
        cur.execute(
            "SELECT transportation_id FROM group_transportation WHERE group_id = %s;",
            (gid,),
        )
        transports = [r[0] for r in cur.fetchall()]

        targets = [("accom", aid) for aid in accoms] + [("trans", tid) for tid in transports]
        if not targets:
            continue

        eligible.append({
            "gid": gid,
            "end_date": end_date,
            "pax": pax_pool,
            "targets": targets,
        })

    rows = []
    seen = set()  # (passenger_id, kind, target_id)
    max_attempts = target_review_count * 80
    attempts = 0

    while len(rows) < target_review_count and attempts < max_attempts and eligible:
        attempts += 1
        trip = random.choice(eligible)
        pax = random.choice(trip["pax"])
        kind, target_id = random.choice(trip["targets"])

        key = (pax, kind, target_id)
        if key in seen:
            continue

        review_date = trip["end_date"] + timedelta(days=random.randint(1, 21))
        if review_date >= DEMO_TODAY:
            review_date = DEMO_TODAY - timedelta(days=1)

        rating = random.choices([1, 2, 3, 4, 5], weights=[5, 8, 17, 35, 35])[0]
        rows.append(
            (
                pax,
                rating,
                review_text(rating),
                review_date,
                target_id if kind == "accom" else None,
                target_id if kind == "trans" else None,
            )
        )
        seen.add(key)

    if len(rows) < target_review_count:
        print(f"  WARN only generated {len(rows)} reviews (target was {target_review_count})")

    cur.executemany(
        "INSERT INTO review (passenger_id, rating, review_text, review_date, "
        "accommodation_id, transportation_id) VALUES (%s, %s, %s, %s, %s, %s);",
        rows,
    )
    print(f"  OK {len(rows)} reviews ({len(completed_gids)} completed trips eligible)")


# ============================================================================
# IN-LINE VALIDATION (delegates to validate_data.run_checks)
# ============================================================================
def run_inline_validation(cur) -> bool:
    """Returns True if hard checks pass; False triggers rollback."""
    from validate_data import run_checks
    return run_checks(cur)


# ============================================================================
# MAIN
# ============================================================================
def main():
    print("Connecting to PostgreSQL...")
    conn = psycopg2.connect(**DB_CONFIG)
    conn.autocommit = False
    cur = conn.cursor()

    try:
        print("Truncating existing data...")
        truncate_all(cur)

        print("Seeding data...")
        seed_locations(cur)
        seed_passengers(cur)
        seed_employees(cur)
        seed_transportation(cur)
        seed_accommodations(cur)
        seed_activities(cur)
        seed_trip_groups(cur)
        seed_junctions(cur)
        seed_payments(cur)
        seed_reviews(cur)

        print("\nValidating relational coherence...")
        ok = run_inline_validation(cur)
        if not ok:
            conn.rollback()
            print("\nFAIL — hard validation errors above. Rolling back.")
            sys.exit(1)

        conn.commit()
        print("\nDONE — all data inserted, validated, and committed.")
    except Exception as e:
        conn.rollback()
        print(f"\nERROR: {e}")
        raise
    finally:
        cur.close()
        conn.close()


if __name__ == "__main__":
    main()
