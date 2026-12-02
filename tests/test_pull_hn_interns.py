import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import pull_hn_interns as hn  # noqa: E402


def test_only_intern_posts_with_a_company_address_count():
    post = "Acme | Software Engineer Intern | SF<p>Summer interns welcome. Apply: careers@acme.com or me@gmail.com"
    assert hn.parse_post(post) == ("Acme", ["careers@acme.com"])
    assert hn.parse_post("Acme | Staff Engineer | jobs@acme.com") is None  # no intern role
    assert hn.parse_post("Acme | Intern | apply on our site") is None  # no address


def test_known_and_blocked_addresses_are_skipped():
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE leads (email TEXT);
        CREATE TABLE suppression_list (value TEXT);
        INSERT INTO leads VALUES ('old@a.com');
        INSERT INTO suppression_list VALUES ('blocked.com');
    """)
    posts = {"hits": [{"parent_id": 1, "objectID": "9", "comment_text": c} for c in (
        "A | Intern | old@a.com", "B | Intern | hi@blocked.com", "C | Intern | new@c.com")], "nbPages": 1}
    thread = {"hits": [{"title": "Ask HN: Who is hiring? (December 2026)", "objectID": "1"}]}
    with patch.object(hn, "get", side_effect=[thread, posts]):
        assert list(hn.new_leads(conn)) == ["new@c.com"]
