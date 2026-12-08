import os
import tempfile
import unittest
from datetime import datetime, timedelta

from app import create_app, get_db


class FoodBridgeWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        db_path = os.path.join(self.temp_dir.name, "test.sqlite3")
        upload_path = os.path.join(self.temp_dir.name, "uploads")
        self.app = create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "test-secret",
                "DATABASE": db_path,
                "UPLOAD_FOLDER": upload_path,
            }
        )
        self.client = self.app.test_client()
        self._create_user("donor@example.test", "Donor", "donor")
        self._create_user("ngo@example.test", "Neighbourhood NGO", "ngo")
        self._create_user("volunteer@example.test", "Volunteer", "volunteer")
        self._create_user("other@example.test", "Other NGO", "ngo")

    def tearDown(self):
        self.temp_dir.cleanup()

    def _create_user(self, email, name, role):
        from werkzeug.security import generate_password_hash

        with self.app.app_context():
            get_db().execute(
                """INSERT INTO users (name, email, password_hash, role, organization, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (name, email, generate_password_hash("test-password"), role, name, datetime.now().isoformat()),
            )
            get_db().commit()

    def _login(self, email):
        response = self.client.post(
            "/login", data={"email": email, "password": "test-password"}
        )
        self.assertEqual(response.status_code, 302)

    def _post_donation(self, deadline=None):
        prepared = datetime.now().replace(second=0, microsecond=0)
        deadline = deadline or (datetime.now() + timedelta(hours=5))
        return self.client.post(
            "/donations/new",
            data={
                "food_name": "Vegetable meals",
                "category": "Prepared meals",
                "quantity": "25",
                "unit": "servings",
                "prepared_at": prepared.isoformat(timespec="minutes"),
                "deadline": deadline.replace(second=0, microsecond=0).isoformat(timespec="minutes"),
                "pickup_address": "12 Community Road",
                "storage_conditions": "Kept chilled",
                "condition_notes": "Contains dairy",
            },
            follow_redirects=True,
        )

    def test_verified_delivery_credits_points_once_and_updates_impact(self):
        self._login("donor@example.test")
        response = self._post_donation()
        self.assertIn(b"Donation posted", response.data)

        with self.app.app_context():
            donation_id = get_db().execute(
                "SELECT id FROM donations"
            ).fetchone()["id"]

        self._login("ngo@example.test")
        response = self.client.post(f"/donations/{donation_id}/accept", follow_redirects=True)
        self.assertIn(b"Donation accepted", response.data)

        with self.app.app_context():
            assignment_id = get_db().execute(
                "SELECT id FROM volunteer_assignments WHERE donation_id = ?", (donation_id,)
            ).fetchone()["id"]

        self._login("volunteer@example.test")
        self.client.post(f"/assignments/{assignment_id}/accept")
        self.client.post(
            f"/assignments/{assignment_id}/status", data={"status": "Picked Up"}
        )
        self.client.post(
            f"/assignments/{assignment_id}/status", data={"status": "Delivered"}
        )

        self._login("ngo@example.test")
        response = self.client.post(
            f"/donations/{donation_id}/verify", follow_redirects=True
        )
        self.assertIn(b"2 reward point(s)", response.data)
        second = self.client.post(f"/donations/{donation_id}/verify")
        self.assertEqual(second.status_code, 403)

        with self.app.app_context():
            donation = get_db().execute(
                "SELECT status FROM donations WHERE id = ?", (donation_id,)
            ).fetchone()
            credits = get_db().execute(
                "SELECT COUNT(*) AS count FROM reward_transactions WHERE donation_id = ?",
                (donation_id,),
            ).fetchone()["count"]
            points = get_db().execute(
                "SELECT SUM(points) AS total FROM reward_transactions WHERE donor_id = 1"
            ).fetchone()["total"]
        self.assertEqual(donation["status"], "Completed")
        self.assertEqual(credits, 1)
        self.assertEqual(points, 2)

    def test_second_ngo_cannot_accept_and_wrong_volunteer_cannot_update(self):
        self._login("donor@example.test")
        self._post_donation()
        with self.app.app_context():
            donation_id = get_db().execute("SELECT id FROM donations").fetchone()["id"]
        self._login("ngo@example.test")
        self.client.post(f"/donations/{donation_id}/accept")
        self._login("other@example.test")
        response = self.client.post(f"/donations/{donation_id}/accept", follow_redirects=True)
        self.assertIn(b"no longer available", response.data)

        with self.app.app_context():
            assignment_id = get_db().execute(
                "SELECT id FROM volunteer_assignments WHERE donation_id = ?", (donation_id,)
            ).fetchone()["id"]
        self._login("volunteer@example.test")
        self.client.post(f"/assignments/{assignment_id}/accept")
        self._login("donor@example.test")
        response = self.client.post(
            f"/assignments/{assignment_id}/status", data={"status": "Picked Up"}
        )
        self.assertEqual(response.status_code, 403)

    def test_expired_collection_deadline_is_rejected(self):
        self._login("donor@example.test")
        response = self._post_donation(datetime.now() - timedelta(minutes=10))
        self.assertIn(b"collection deadline has passed", response.data)
        with self.app.app_context():
            count = get_db().execute("SELECT COUNT(*) AS count FROM donations").fetchone()["count"]
        self.assertEqual(count, 0)

    def test_reward_redemption_deducts_points_and_creates_reference(self):
        self._login("donor@example.test")
        with self.app.app_context():
            db = get_db()
            db.execute(
                """INSERT INTO reward_transactions
                   (donor_id, points, transaction_type, description, created_at)
                   VALUES (1, 200, 'credit', 'Test credit', ?)""",
                (datetime.now().isoformat(),),
            )
            db.commit()
        response = self.client.post(
            "/rewards", data={"reward": "partner-coupon"}, follow_redirects=True
        )
        self.assertIn(b"FB-", response.data)
        with self.app.app_context():
            balance = get_db().execute(
                "SELECT SUM(points) AS total FROM reward_transactions WHERE donor_id = 1"
            ).fetchone()["total"]
            redemption_count = get_db().execute(
                "SELECT COUNT(*) AS count FROM reward_redemptions WHERE donor_id = 1"
            ).fetchone()["count"]
        self.assertEqual(balance, 0)
        self.assertEqual(redemption_count, 1)

    def test_role_dashboards_and_donation_detail_render(self):
        self._create_user("admin@example.test", "Platform Admin", "admin")
        for email in (
            "donor@example.test",
            "ngo@example.test",
            "volunteer@example.test",
            "admin@example.test",
        ):
            self._login(email)
            response = self.client.get("/dashboard")
            self.assertEqual(response.status_code, 200, email)
            self.assertIn(b"FoodBridge", response.data)

        self._login("donor@example.test")
        self._post_donation()
        with self.app.app_context():
            donation_id = get_db().execute("SELECT id FROM donations").fetchone()["id"]
        response = self.client.get(f"/donations/{donation_id}")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Donation journey", response.data)

    def test_post_without_csrf_token_is_rejected(self):
        guarded_app = create_app(
            {
                "SECRET_KEY": "csrf-test-secret",
                "DATABASE": os.path.join(self.temp_dir.name, "csrf.sqlite3"),
                "UPLOAD_FOLDER": os.path.join(self.temp_dir.name, "csrf-uploads"),
            }
        )
        response = guarded_app.test_client().post(
            "/register",
            data={
                "name": "No Token",
                "email": "no-token@example.test",
                "password": "test-password",
                "role": "donor",
            },
        )
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
