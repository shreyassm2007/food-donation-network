# FoodBridge

FoodBridge is a Flask and SQLite community platform for coordinating surplus-food donations between donors, NGOs and volunteers. The workflow tracks a donation from posting through collection and NGO delivery verification. Donor reward points are issued only after verification.

## Features

- Role-based donor, NGO, volunteer and admin workspaces.
- Donation listings with preparation time, deadline, pickup address, storage and condition details.
- NGO acceptance, volunteer pickup assignment, pickup/delivery updates and NGO verification.
- Status history and donor-visible progress.
- Reward ledger, demo redemption references, contribution milestones and impact leaderboard.
- Database-calculated impact totals and admin operational overview.
- Optional image uploads with extension, file signature and size checks.
- Password hashing, session-based authentication, CSRF checks and server-side validation.

The platform coordinates food redistribution; it does not inspect or certify food safety. Food details and safe handling remain the responsibility of donors and participating organisations. Coupon and discount redemptions are demo-only and do not represent established business partnerships.

## Run locally on Windows

Use Python 3.10 or later.

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$env:SECRET_KEY = "replace-this-with-a-long-random-secret"
python app.py
```

Open `http://127.0.0.1:5000`. The SQLite database is initialized automatically as `foodbridge.sqlite3`; uploaded images are stored under `static/uploads`.

To create an administrator, set a private password and run the Flask CLI command. Admin accounts cannot be created through public registration:

```powershell
$env:ADMIN_NAME = "FoodBridge Admin"
$env:ADMIN_EMAIL = "admin@example.org"
$env:ADMIN_PASSWORD = "use-a-unique-password-of-at-least-12-characters"
flask --app app create-admin
```

For production, set a private `SECRET_KEY`, `DATABASE_PATH`, `UPLOAD_FOLDER`, and `COOKIE_SECURE=true` in the deployment environment. The app generates a random key when one is not configured, which invalidates sessions on restart. Use persistent storage for SQLite and uploads; ephemeral Render filesystems do not retain them across deploys. A managed database and object storage are recommended for production scale. Do not commit credentials or the database file.

## Run tests

```powershell
python -m unittest discover -s tests -v
```

## Workflow and reward calculation

Donor posts a donation → NGO accepts it → a volunteer accepts the generated pickup assignment → volunteer marks it picked up and delivered → the accepting NGO verifies receipt → FoodBridge completes the donation and credits points once.

Points are `max(1, floor(quantity / 10))`, using the quantity number entered for that donation. Because units can differ (servings, kilograms, etc.), points are a prototype engagement measure rather than a nutritional or equivalent-weight measure. Redemption costs are deducted from the points ledger in the same database transaction that creates a unique reference.

## Deployment

The included `Procfile` runs `gunicorn app:app`. Configure environment variables in Render and attach persistent storage for the SQLite database and image uploads. Google Maps, location matching, notifications, QR verification, automated volunteer assignment, demand prediction and NGO verification are future enhancements, not implemented platform features.
