import os
import re
import secrets
import sqlite3
import uuid
from datetime import datetime
from functools import wraps
from pathlib import Path

from flask import (
    Flask,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename


ROOT = Path(__file__).resolve().parent
ALLOWED_ROLES = {"donor", "ngo", "volunteer"}
ALLOWED_CATEGORIES = {
    "Prepared meals",
    "Bakery",
    "Produce",
    "Dairy",
    "Packaged food",
    "Other",
}
ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
IMAGE_SIGNATURES = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".webp": (b"RIFF",),
}
STATUSES = [
    "Pending",
    "Accepted",
    "Volunteer Assigned",
    "Picked Up",
    "Delivered",
    "Completed",
    "Cancelled",
]

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('donor', 'ngo', 'volunteer', 'admin')),
    organization TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS donations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    donor_id INTEGER NOT NULL REFERENCES users(id),
    ngo_id INTEGER REFERENCES users(id),
    food_name TEXT NOT NULL,
    category TEXT NOT NULL,
    quantity REAL NOT NULL CHECK (quantity > 0),
    unit TEXT NOT NULL,
    prepared_at TEXT NOT NULL,
    deadline TEXT NOT NULL,
    pickup_address TEXT NOT NULL,
    storage_conditions TEXT NOT NULL,
    condition_notes TEXT NOT NULL DEFAULT '',
    image_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'Pending'
        CHECK (status IN ('Pending', 'Accepted', 'Volunteer Assigned', 'Picked Up', 'Delivered', 'Completed', 'Cancelled')),
    created_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE TABLE IF NOT EXISTS volunteer_assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    donation_id INTEGER NOT NULL UNIQUE REFERENCES donations(id),
    ngo_id INTEGER NOT NULL REFERENCES users(id),
    volunteer_id INTEGER REFERENCES users(id),
    status TEXT NOT NULL DEFAULT 'Open'
        CHECK (status IN ('Open', 'Assigned', 'Picked Up', 'Delivered', 'Completed', 'Cancelled')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS donation_status_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    donation_id INTEGER NOT NULL REFERENCES donations(id),
    changed_by INTEGER REFERENCES users(id),
    status TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reward_transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    donor_id INTEGER NOT NULL REFERENCES users(id),
    donation_id INTEGER UNIQUE REFERENCES donations(id),
    points INTEGER NOT NULL,
    transaction_type TEXT NOT NULL CHECK (transaction_type IN ('credit', 'redeem')),
    description TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reward_redemptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    donor_id INTEGER NOT NULL REFERENCES users(id),
    reward_name TEXT NOT NULL,
    points_cost INTEGER NOT NULL,
    reference TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_donations_status_deadline ON donations(status, deadline);
CREATE INDEX IF NOT EXISTS idx_donations_donor ON donations(donor_id, created_at);
CREATE INDEX IF NOT EXISTS idx_history_donation ON donation_status_history(donation_id, created_at);
CREATE INDEX IF NOT EXISTS idx_transactions_donor ON reward_transactions(donor_id, created_at);
"""


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
        DATABASE=os.environ.get("DATABASE_PATH", str(ROOT / "foodbridge.sqlite3")),
        UPLOAD_FOLDER=os.environ.get("UPLOAD_FOLDER", str(ROOT / "static" / "uploads")),
        MAX_CONTENT_LENGTH=5 * 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "false").lower() == "true",
    )
    if test_config:
        app.config.update(test_config)
    Path(app.config["UPLOAD_FOLDER"]).mkdir(parents=True, exist_ok=True)
    Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)

    initialization_connection = sqlite3.connect(app.config["DATABASE"])
    try:
        initialization_connection.executescript(SCHEMA)
    finally:
        initialization_connection.close()

    @app.before_request
    def protect_forms():
        if request.method == "POST" and not app.config.get("TESTING"):
            token = session.get("_csrf_token")
            submitted = request.form.get("_csrf_token", "")
            if not token or not secrets.compare_digest(token, submitted):
                abort(400, description="Your form session expired. Please refresh and try again.")

    @app.context_processor
    def inject_template_values():
        if "_csrf_token" not in session:
            session["_csrf_token"] = secrets.token_urlsafe(32)
        return {
            "csrf_token": session["_csrf_token"],
            "current_user": get_current_user(),
            "now": datetime.now,
        }

    @app.teardown_appcontext
    def close_db(_error=None):
        connection = g.pop("db", None)
        if connection is not None:
            connection.close()

    @app.cli.command("create-admin")
    def create_admin():
        """Create an admin account from environment variables."""
        name = os.environ.get("ADMIN_NAME", "").strip()
        email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
        password = os.environ.get("ADMIN_PASSWORD", "")
        if not name or not email or len(password) < 12:
            raise SystemExit(
                "Set ADMIN_NAME, ADMIN_EMAIL and ADMIN_PASSWORD (at least 12 characters)."
            )
        try:
            get_db().execute(
                "INSERT INTO users (name, email, password_hash, role, created_at) VALUES (?, ?, ?, 'admin', ?)",
                (name, email, generate_password_hash(password), timestamp()),
            )
            get_db().commit()
        except sqlite3.IntegrityError as exc:
            raise SystemExit("An account already uses that email address.") from exc
        print("Admin account created.")

    @app.route("/")
    def index():
        stats = impact_stats()
        return render_template("index.html", stats=stats)

    @app.route("/about")
    def about():
        return render_template("about.html")

    @app.route("/impact")
    def impact():
        return render_template(
            "impact.html",
            stats=impact_stats(),
            leaders=get_leaderboard(),
        )

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")
            role = request.form.get("role", "")
            organization = request.form.get("organization", "").strip()
            phone = request.form.get("phone", "").strip()
            errors = validate_registration(name, email, password, role, organization, phone)
            if errors:
                for error in errors:
                    flash(error, "error")
            else:
                try:
                    get_db().execute(
                        """INSERT INTO users
                           (name, email, password_hash, role, organization, phone, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (
                            name,
                            email,
                            generate_password_hash(password),
                            role,
                            organization,
                            phone,
                            timestamp(),
                        ),
                    )
                    get_db().commit()
                    flash("Your FoodBridge account is ready. Please sign in.", "success")
                    return redirect(url_for("login"))
                except sqlite3.IntegrityError:
                    flash("An account with that email already exists.", "error")
        return render_template("register.html")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")
            user = get_db().execute(
                "SELECT * FROM users WHERE email = ?", (email,)
            ).fetchone()
            if user is None or not check_password_hash(user["password_hash"], password):
                flash("Email or password is incorrect.", "error")
            else:
                session.clear()
                session["user_id"] = user["id"]
                return redirect(url_for("dashboard"))
        return render_template("login.html")

    @app.post("/logout")
    @login_required
    def logout():
        session.clear()
        flash("You have been signed out.", "success")
        return redirect(url_for("index"))

    @app.route("/dashboard")
    @login_required
    def dashboard():
        user = get_current_user()
        if user["role"] == "donor":
            donations = get_db().execute(
                "SELECT * FROM donations WHERE donor_id = ? ORDER BY created_at DESC",
                (user["id"],),
            ).fetchall()
            transactions = get_db().execute(
                "SELECT * FROM reward_transactions WHERE donor_id = ? ORDER BY created_at DESC LIMIT 5",
                (user["id"],),
            ).fetchall()
            return render_template(
                "dashboard_donor.html",
                donations=donations,
                points=donor_balance(user["id"]),
                transactions=transactions,
                contribution_count=count_donations(user["id"]),
                badge=donor_badge(count_donations(user["id"])),
            )
        if user["role"] == "ngo":
            available = get_db().execute(
                """SELECT d.*, u.name AS donor_name, u.phone AS donor_phone FROM donations d
                   JOIN users u ON u.id = d.donor_id
                   WHERE d.status = 'Pending' AND d.deadline > ?
                   ORDER BY d.deadline LIMIT 20""",
                (timestamp(),),
            ).fetchall()
            accepted = get_db().execute(
                """SELECT d.*, u.name AS donor_name, u.phone AS donor_phone, a.id AS assignment_id,
                          v.name AS volunteer_name
                   FROM donations d JOIN users u ON u.id = d.donor_id
                   LEFT JOIN volunteer_assignments a ON a.donation_id = d.id
                   LEFT JOIN users v ON v.id = a.volunteer_id
                   WHERE d.ngo_id = ? AND d.status != 'Cancelled'
                   ORDER BY d.created_at DESC LIMIT 30""",
                (user["id"],),
            ).fetchall()
            return render_template(
                "dashboard_ngo.html", available=available, donations=accepted
            )
        if user["role"] == "volunteer":
            open_assignments = get_db().execute(
                """SELECT a.*, d.food_name, d.quantity, d.unit, d.deadline,
                          d.pickup_address, donor.name AS donor_name,
                          donor.phone AS donor_phone,
                          ngo.name AS ngo_name, ngo.organization AS ngo_organization,
                          ngo.phone AS ngo_phone
                   FROM volunteer_assignments a
                   JOIN donations d ON d.id = a.donation_id
                   JOIN users donor ON donor.id = d.donor_id
                   JOIN users ngo ON ngo.id = a.ngo_id
                   WHERE a.status = 'Open' AND d.deadline > ?
                   ORDER BY d.deadline LIMIT 20""",
                (timestamp(),),
            ).fetchall()
            assignments = get_db().execute(
                """SELECT a.*, d.food_name, d.quantity, d.unit, d.deadline,
                          d.pickup_address, ngo.name AS ngo_name,
                          ngo.organization AS ngo_organization
                   FROM volunteer_assignments a
                   JOIN donations d ON d.id = a.donation_id
                   JOIN users ngo ON ngo.id = a.ngo_id
                   WHERE a.volunteer_id = ? ORDER BY a.updated_at DESC LIMIT 30""",
                (user["id"],),
            ).fetchall()
            return render_template(
                "dashboard_volunteer.html",
                available=open_assignments,
                assignments=assignments,
            )
        return render_template(
            "dashboard_admin.html",
            users=get_db().execute(
                "SELECT id, name, email, role, organization, created_at FROM users ORDER BY created_at DESC"
            ).fetchall(),
            donations=get_db().execute(
                """SELECT d.*, donor.name AS donor_name, donor.phone AS donor_phone,
                          ngo.name AS ngo_name
                   FROM donations d JOIN users donor ON donor.id = d.donor_id
                   LEFT JOIN users ngo ON ngo.id = d.ngo_id
                   ORDER BY d.created_at DESC LIMIT 50"""
            ).fetchall(),
            transactions=get_db().execute(
                """SELECT t.*, u.name AS donor_name FROM reward_transactions t
                   JOIN users u ON u.id = t.donor_id ORDER BY t.created_at DESC LIMIT 20"""
            ).fetchall(),
            stats=impact_stats(),
        )

    @app.route("/donations/new", methods=["GET", "POST"])
    @role_required("donor")
    def new_donation():
        if request.method == "POST":
            values, errors = validate_donation_form(request.form)
            image_path = ""
            upload = request.files.get("image")
            if upload and upload.filename:
                try:
                    image_path = save_upload(upload, app.config["UPLOAD_FOLDER"])
                except ValueError as exc:
                    errors.append(str(exc))
            if errors:
                for error in errors:
                    flash(error, "error")
                if image_path:
                    Path(app.config["UPLOAD_FOLDER"], Path(image_path).name).unlink(missing_ok=True)
            else:
                connection = get_db()
                cursor = connection.execute(
                    """INSERT INTO donations
                       (donor_id, food_name, category, quantity, unit, prepared_at, deadline,
                        pickup_address, storage_conditions, condition_notes, image_path, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        get_current_user()["id"],
                        values["food_name"],
                        values["category"],
                        values["quantity"],
                        values["unit"],
                        values["prepared_at"],
                        values["deadline"],
                        values["pickup_address"],
                        values["storage_conditions"],
                        values["condition_notes"],
                        image_path,
                        timestamp(),
                    ),
                )
                add_history(cursor.lastrowid, get_current_user()["id"], "Pending", "Donation posted")
                connection.commit()
                flash("Donation posted. Nearby NGO partners can now review it.", "success")
                return redirect(url_for("dashboard"))
        return render_template("donation_form.html")

    @app.route("/donations/<int:donation_id>")
    @login_required
    def donation_detail(donation_id):
        donation = get_db().execute(
            """SELECT d.*, donor.name AS donor_name, ngo.name AS ngo_name
               FROM donations d JOIN users donor ON donor.id = d.donor_id
               LEFT JOIN users ngo ON ngo.id = d.ngo_id WHERE d.id = ?""",
            (donation_id,),
        ).fetchone()
        if donation is None:
            abort(404)
        user = get_current_user()
        is_donor = user["role"] == "donor" and user["id"] == donation["donor_id"]
        is_ngo = user["role"] == "ngo" and (
            user["id"] == donation["ngo_id"] or donation["status"] == "Pending"
        )
        if user["role"] != "admin" and not is_donor and not is_ngo:
            assignment = get_db().execute(
                "SELECT volunteer_id FROM volunteer_assignments WHERE donation_id = ?",
                (donation_id,),
            ).fetchone()
            if not assignment or assignment["volunteer_id"] != user["id"]:
                abort(403)
        history = get_db().execute(
            """SELECT h.*, u.name AS actor_name FROM donation_status_history h
               LEFT JOIN users u ON u.id = h.changed_by
               WHERE h.donation_id = ? ORDER BY h.created_at""",
            (donation_id,),
        ).fetchall()
        return render_template(
            "donation_detail.html",
            donation=donation,
            history=history,
            statuses=STATUSES,
        )

    @app.post("/donations/<int:donation_id>/accept")
    @role_required("ngo")
    def accept_donation(donation_id):
        connection = get_db()
        try:
            connection.execute("BEGIN IMMEDIATE")
            donation = connection.execute(
                "SELECT * FROM donations WHERE id = ?", (donation_id,)
            ).fetchone()
            if donation is None:
                abort(404)
            if donation["status"] != "Pending" or donation["deadline"] <= timestamp():
                connection.rollback()
                flash("This donation is no longer available.", "error")
                return redirect(url_for("dashboard"))
            ngo_id = get_current_user()["id"]
            changed = connection.execute(
                "UPDATE donations SET ngo_id = ?, status = 'Accepted' WHERE id = ? AND status = 'Pending'",
                (ngo_id, donation_id),
            )
            if changed.rowcount != 1:
                connection.rollback()
                flash("Another NGO has already accepted this donation.", "error")
                return redirect(url_for("dashboard"))
            now = timestamp()
            connection.execute(
                """INSERT INTO volunteer_assignments (donation_id, ngo_id, created_at, updated_at)
                   VALUES (?, ?, ?, ?)""",
                (donation_id, ngo_id, now, now),
            )
            add_history(donation_id, ngo_id, "Accepted", "Accepted by NGO")
            connection.commit()
            flash("Donation accepted. It is now available for volunteer pickup.", "success")
        except sqlite3.IntegrityError:
            connection.rollback()
            flash("This donation has already been accepted.", "error")
        return redirect(url_for("dashboard"))

    @app.post("/assignments/<int:assignment_id>/accept")
    @role_required("volunteer")
    def accept_assignment(assignment_id):
        connection = get_db()
        connection.execute("BEGIN IMMEDIATE")
        assignment = connection.execute(
            """SELECT a.*, d.deadline FROM volunteer_assignments a
               JOIN donations d ON d.id = a.donation_id WHERE a.id = ?""",
            (assignment_id,),
        ).fetchone()
        if assignment is None:
            abort(404)
        if assignment["status"] != "Open" or assignment["deadline"] <= timestamp():
            connection.rollback()
            flash("This pickup is no longer available.", "error")
        else:
            volunteer_id = get_current_user()["id"]
            connection.execute(
                """UPDATE volunteer_assignments SET volunteer_id = ?, status = 'Assigned', updated_at = ?
                   WHERE id = ? AND status = 'Open'""",
                (volunteer_id, timestamp(), assignment_id),
            )
            connection.execute(
                "UPDATE donations SET status = 'Volunteer Assigned' WHERE id = ? AND status = 'Accepted'",
                (assignment["donation_id"],),
            )
            add_history(
                assignment["donation_id"], volunteer_id, "Volunteer Assigned", "Volunteer accepted pickup"
            )
            connection.commit()
            flash("Pickup assigned to you. Review the donor and NGO details below.", "success")
        return redirect(url_for("dashboard"))

    @app.post("/assignments/<int:assignment_id>/status")
    @role_required("volunteer")
    def update_assignment_status(assignment_id):
        next_status = request.form.get("status", "")
        transitions = {"Picked Up": ("Assigned", "Volunteer Assigned"), "Delivered": ("Picked Up", "Picked Up")}
        if next_status not in transitions:
            abort(400)
        expected_assignment, expected_donation = transitions[next_status]
        connection = get_db()
        connection.execute("BEGIN IMMEDIATE")
        assignment = connection.execute(
            "SELECT * FROM volunteer_assignments WHERE id = ?", (assignment_id,)
        ).fetchone()
        if assignment is None:
            abort(404)
        if (
            assignment["volunteer_id"] != get_current_user()["id"]
            or assignment["status"] != expected_assignment
        ):
            connection.rollback()
            abort(403)
        connection.execute(
            "UPDATE volunteer_assignments SET status = ?, updated_at = ? WHERE id = ?",
            (next_status, timestamp(), assignment_id),
        )
        connection.execute(
            "UPDATE donations SET status = ? WHERE id = ? AND status = ?",
            (next_status, assignment["donation_id"], expected_donation),
        )
        add_history(
            assignment["donation_id"],
            get_current_user()["id"],
            next_status,
            "Volunteer updated delivery status",
        )
        connection.commit()
        flash("Pickup status updated.", "success")
        return redirect(url_for("dashboard"))

    @app.post("/donations/<int:donation_id>/verify")
    @role_required("ngo")
    def verify_delivery(donation_id):
        connection = get_db()
        connection.execute("BEGIN IMMEDIATE")
        donation = connection.execute(
            "SELECT * FROM donations WHERE id = ?", (donation_id,)
        ).fetchone()
        if donation is None:
            abort(404)
        if donation["ngo_id"] != get_current_user()["id"] or donation["status"] != "Delivered":
            connection.rollback()
            abort(403)
        completed_at = timestamp()
        connection.execute(
            "UPDATE donations SET status = 'Completed', completed_at = ? WHERE id = ? AND status = 'Delivered'",
            (completed_at, donation_id),
        )
        connection.execute(
            "UPDATE volunteer_assignments SET status = 'Completed', updated_at = ? WHERE donation_id = ?",
            (completed_at, donation_id),
        )
        points = max(1, int(donation["quantity"] // 10))
        connection.execute(
            """INSERT INTO reward_transactions
               (donor_id, donation_id, points, transaction_type, description, created_at)
               VALUES (?, ?, ?, 'credit', ?, ?)""",
            (
                donation["donor_id"],
                donation_id,
                points,
                "Verified donation: " + donation["food_name"],
                completed_at,
            ),
        )
        add_history(donation_id, get_current_user()["id"], "Completed", "Delivery verified by NGO")
        connection.commit()
        flash(f"Delivery verified. {points} reward point(s) credited to the donor.", "success")
        return redirect(url_for("dashboard"))

    @app.post("/donations/<int:donation_id>/cancel")
    @login_required
    def cancel_donation(donation_id):
        user = get_current_user()
        connection = get_db()
        connection.execute("BEGIN IMMEDIATE")
        donation = connection.execute(
            "SELECT * FROM donations WHERE id = ?", (donation_id,)
        ).fetchone()
        if donation is None:
            abort(404)
        permitted = (
            user["role"] == "admin"
            or (user["role"] == "donor" and user["id"] == donation["donor_id"] and donation["status"] == "Pending")
        )
        if not permitted or donation["status"] in ("Completed", "Cancelled", "Delivered"):
            connection.rollback()
            abort(403)
        connection.execute(
            "UPDATE donations SET status = 'Cancelled' WHERE id = ?", (donation_id,)
        )
        connection.execute(
            "UPDATE volunteer_assignments SET status = 'Cancelled', updated_at = ? WHERE donation_id = ?",
            (timestamp(), donation_id),
        )
        add_history(donation_id, user["id"], "Cancelled", "Donation cancelled")
        connection.commit()
        flash("Donation cancelled.", "success")
        return redirect(url_for("dashboard"))

    @app.route("/rewards", methods=["GET", "POST"])
    @role_required("donor")
    def rewards():
        user = get_current_user()
        if request.method == "POST":
            reward_key = request.form.get("reward", "")
            choices = {
                "partner-coupon": ("Partner coupon (demo)", 200),
                "supply-discount": ("Supply discount (demo)", 300),
            }
            if reward_key not in choices:
                abort(400)
            reward_name, cost = choices[reward_key]
            connection = get_db()
            connection.execute("BEGIN IMMEDIATE")
            balance = donor_balance(user["id"], connection)
            if balance < cost:
                connection.rollback()
                flash(f"You need {cost} points to redeem this reward.", "error")
            else:
                reference = "FB-" + secrets.token_hex(5).upper()
                now = timestamp()
                connection.execute(
                    """INSERT INTO reward_redemptions
                       (donor_id, reward_name, points_cost, reference, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (user["id"], reward_name, cost, reference, now),
                )
                connection.execute(
                    """INSERT INTO reward_transactions
                       (donor_id, points, transaction_type, description, created_at)
                       VALUES (?, ?, 'redeem', ?, ?)""",
                    (user["id"], -cost, "Redeemed " + reward_name, now),
                )
                connection.commit()
                flash("Reward redeemed. Your demo reference is " + reference, "success")
                return redirect(url_for("rewards"))
        return render_template(
            "rewards.html",
            balance=donor_balance(user["id"]),
            transactions=get_db().execute(
                "SELECT * FROM reward_transactions WHERE donor_id = ? ORDER BY created_at DESC",
                (user["id"],),
            ).fetchall(),
            redemptions=get_db().execute(
                "SELECT * FROM reward_redemptions WHERE donor_id = ? ORDER BY created_at DESC",
                (user["id"],),
            ).fetchall(),
        )

    @app.errorhandler(413)
    def too_large(_error):
        flash("That image is too large. Please upload an image under 5 MB.", "error")
        return redirect(request.referrer or url_for("new_donation"))

    return app


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(
            current_app_config_database(), detect_types=sqlite3.PARSE_DECLTYPES
        )
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def current_app_config_database():
    from flask import current_app

    return current_app.config["DATABASE"]


def get_current_user():
    user_id = session.get("user_id")
    if user_id is None:
        return None
    return get_db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if get_current_user() is None:
            flash("Please sign in to continue.", "error")
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


def role_required(*roles):
    def decorator(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            user = get_current_user()
            if user["role"] not in roles:
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    return decorator


def timestamp():
    return datetime.now().replace(microsecond=0).isoformat(timespec="seconds")


def validate_registration(name, email, password, role, organization="", phone=""):
    errors = []
    if len(name) < 2 or len(name) > 100:
        errors.append("Enter a name between 2 and 100 characters.")
    if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        errors.append("Enter a valid email address.")
    if len(password) < 8 or len(password) > 128:
        errors.append("Password must be between 8 and 128 characters.")
    if role not in ALLOWED_ROLES:
        errors.append("Choose a valid account type.")
    if len(organization) > 120:
        errors.append("Organisation name must be under 120 characters.")
    if len(phone) > 30:
        errors.append("Phone must be under 30 characters.")
    return errors


def parse_local_datetime(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            return parsed.astimezone().replace(tzinfo=None)
        return parsed
    except (TypeError, ValueError):
        return None


def validate_donation_form(form):
    values = {
        "food_name": form.get("food_name", "").strip(),
        "category": form.get("category", ""),
        "unit": form.get("unit", "").strip(),
        "pickup_address": form.get("pickup_address", "").strip(),
        "storage_conditions": form.get("storage_conditions", "").strip(),
        "condition_notes": form.get("condition_notes", "").strip(),
    }
    errors = []
    try:
        quantity = float(form.get("quantity", ""))
        if quantity <= 0 or quantity > 100000:
            raise ValueError
        values["quantity"] = quantity
    except (TypeError, ValueError):
        errors.append("Quantity must be a number greater than zero.")
        values["quantity"] = 0
    prepared = parse_local_datetime(form.get("prepared_at", ""))
    deadline = parse_local_datetime(form.get("deadline", ""))
    if not values["food_name"] or len(values["food_name"]) > 120:
        errors.append("Food name is required and must be under 120 characters.")
    if values["category"] not in ALLOWED_CATEGORIES:
        errors.append("Choose a valid food category.")
    if not values["unit"] or len(values["unit"]) > 30:
        errors.append("Enter the food quantity unit (for example, servings or kg).")
    if not values["pickup_address"] or len(values["pickup_address"]) > 300:
        errors.append("Enter a pickup address under 300 characters.")
    if not values["storage_conditions"] or len(values["storage_conditions"]) > 200:
        errors.append("Describe how the food is stored (up to 200 characters).")
    if len(values["condition_notes"]) > 1000:
        errors.append("Food condition notes must be under 1,000 characters.")
    if prepared is None:
        errors.append("Enter a valid preparation date and time.")
    if deadline is None:
        errors.append("Enter a valid safe collection deadline.")
    elif deadline <= datetime.now():
        errors.append("The collection deadline has passed. Choose a future deadline.")
    if prepared and deadline and prepared > deadline:
        errors.append("Preparation time must be before the collection deadline.")
    if prepared:
        values["prepared_at"] = prepared.isoformat(timespec="minutes")
    if deadline:
        values["deadline"] = deadline.isoformat(timespec="minutes")
    return values, errors


def save_upload(upload, upload_folder):
    safe_name = secure_filename(upload.filename or "")
    extension = Path(safe_name).suffix.lower()
    if not safe_name or extension not in ALLOWED_IMAGE_EXTENSIONS:
        raise ValueError("Upload a PNG, JPG, GIF or WEBP food image.")
    content = upload.stream.read(5 * 1024 * 1024 + 1)
    upload.stream.seek(0)
    if not content or len(content) > 5 * 1024 * 1024:
        raise ValueError("Image must be smaller than 5 MB.")
    signatures = IMAGE_SIGNATURES[extension]
    valid_signature = any(content.startswith(signature) for signature in signatures)
    if extension == ".webp":
        valid_signature = len(content) >= 12 and content.startswith(b"RIFF") and content[8:12] == b"WEBP"
    if not valid_signature:
        raise ValueError("The uploaded file does not appear to be a valid image.")
    stored_name = uuid.uuid4().hex + extension
    Path(upload_folder, stored_name).write_bytes(content)
    return "/static/uploads/" + stored_name


def add_history(donation_id, actor_id, status, note):
    get_db().execute(
        """INSERT INTO donation_status_history (donation_id, changed_by, status, note, created_at)
           VALUES (?, ?, ?, ?, ?)""",
        (donation_id, actor_id, status, note, timestamp()),
    )


def donor_balance(donor_id, connection=None):
    db = connection or get_db()
    row = db.execute(
        "SELECT COALESCE(SUM(points), 0) AS balance FROM reward_transactions WHERE donor_id = ?",
        (donor_id,),
    ).fetchone()
    return int(row["balance"])


def count_donations(donor_id):
    return get_db().execute(
        "SELECT COUNT(*) AS count FROM donations WHERE donor_id = ?", (donor_id,)
    ).fetchone()["count"]


def donor_badge(count):
    if count >= 25:
        return "Community Champion"
    if count >= 10:
        return "Hope Builder"
    if count >= 3:
        return "Food Saver"
    return "New Contributor"


def impact_stats():
    db = get_db()
    return {
        "completed": db.execute(
            "SELECT COUNT(*) AS value FROM donations WHERE status = 'Completed'"
        ).fetchone()["value"],
        "quantity": db.execute(
            "SELECT COALESCE(SUM(quantity), 0) AS value FROM donations WHERE status = 'Completed'"
        ).fetchone()["value"],
        "donors": db.execute(
            """SELECT COUNT(DISTINCT donor_id) AS value FROM donations
               WHERE status != 'Cancelled'"""
        ).fetchone()["value"],
        "ngos": db.execute(
            """SELECT COUNT(DISTINCT ngo_id) AS value FROM donations
               WHERE ngo_id IS NOT NULL AND status != 'Cancelled'"""
        ).fetchone()["value"],
        "pickups": db.execute(
            "SELECT COUNT(*) AS value FROM volunteer_assignments WHERE status = 'Completed'"
        ).fetchone()["value"],
        "users": db.execute("SELECT COUNT(*) AS value FROM users").fetchone()["value"],
    }


def get_leaderboard(limit=10):
    return get_db().execute(
        """SELECT u.id, u.name, COALESCE(SUM(d.quantity), 0) AS quantity,
                  COUNT(d.id) AS donations
           FROM users u JOIN donations d ON d.donor_id = u.id
           WHERE u.role = 'donor' AND d.status = 'Completed'
           GROUP BY u.id ORDER BY quantity DESC, donations DESC LIMIT ?""",
        (limit,),
    ).fetchall()


app = create_app()


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG", "false").lower() == "true")
