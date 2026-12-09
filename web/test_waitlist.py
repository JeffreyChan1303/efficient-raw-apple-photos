import http.client
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from server import create_server


class WaitlistTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "state" / "waitlist.sqlite"
        self.server = create_server(0, self.database)
        self.addCleanup(self.server.server_close)
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None):
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
            client.request(method, path, body, headers or {})
            response = client.getresponse()
            return response.status, dict(response.headers), response.read().decode("utf-8")

    def signup(self, email):
        return self.request("POST", "/waitlist", urlencode({"email": email}),
                            {"Content-Type": "application/x-www-form-urlencoded"})

    def addresses(self):
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute("SELECT email, joined_at FROM beta_waitlist").fetchall()

    def test_signup_is_persisted_and_idempotent_without_disclosing_the_address(self):
        status, headers, _ = self.signup("Beta@EXAMPLE.com")
        self.assertEqual(status, 303)
        self.assertEqual(self.signup("beta@example.com")[0], 303)
        location = urlsplit(headers["Location"])
        status, _, body = self.request("GET", f"{location.path}?{location.query}")
        self.assertEqual(status, 200)
        self.assertIn("You’re on the waitlist.", body)
        self.assertNotIn("Beta@example.com", body)
        [(email, timestamp)] = self.addresses()
        self.assertEqual(email, "Beta@example.com")
        self.assertTrue(timestamp)

    def test_invalid_and_cross_origin_requests_do_not_persist(self):
        _, headers, _ = self.signup("missing@")
        self.assertIn("signup=invalid", headers["Location"])
        status, _, _ = self.request(
            "POST", "/waitlist", urlencode({"email": "beta@example.com"}),
            {"Content-Type": "application/x-www-form-urlencoded", "Origin": "https://example.net"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(self.addresses(), [])

    def test_private_files_are_not_served(self):
        self.signup("beta@example.com")
        self.assertEqual(self.request("GET", "/styles.css")[0], 200)
        for path in ("/state/waitlist.sqlite", "/server.py", "/README.md", "/../server.py",
                     "/archive_dashboard.py", "/viewing/" + "a" * 64 + ".mov",
                     "/download/" + "a" * 64 + ":0"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0], 404)

    def test_public_demo_shows_only_the_example_workflow(self):
        status, _, body = self.request("GET", "/demo")
        self.assertEqual(status, 200)
        self.assertIn("Full-quality archive", body)
        self.assertIn("Smaller viewing copy", body)
        self.assertIn("No personal media", body)
        self.assertNotIn("/viewing/", body)
