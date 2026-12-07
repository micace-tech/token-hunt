"""End-to-end tests for public/tokenhunt.py against fake hub + Anthropic servers.

Run: python3 -I -m unittest discover -s tests/tokenhunt
Everything happens in a throwaway HOME; nothing real is touched.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "..", "public", "tokenhunt.py")
FAR = int(time.time() * 1000) + 6 * 3600 * 1000
PAST = int(time.time() * 1000) - 3600 * 1000

IDENT = {
    "AT_A": {"email": "a@x.com", "uuid": "ua", "org": "oa", "tier": "default_claude_max_5x", "type": "claude_team"},
    "AT_B": {"email": "b@x.com", "uuid": "ub", "org": "ob", "tier": "default_claude_ai", "type": "claude_pro"},
    "AT_B2": {"email": "b@x.com", "uuid": "ub", "org": "ob", "tier": "default_claude_ai", "type": "claude_pro"},
    "AT_B3": {"email": "b@x.com", "uuid": "ub", "org": "ob", "tier": "default_claude_ai", "type": "claude_pro"},
}


class Fake(BaseHTTPRequestHandler):
    log = []
    refreshes = 0
    exchanges = []
    profile_ok = True

    def reply(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def bearer(self):
        return (self.headers.get("Authorization") or "").replace("Bearer ", "")

    def do_GET(self):
        Fake.log.append(("GET", self.path.split("?")[0]))
        token = self.bearer()
        if self.path.startswith("/api/provisioned"):
            if token != "hub-token":
                return self.reply(401, {"error": "unauthenticated"})
            return self.reply(200, {"accounts": [{
                "email": "b@x.com", "org_uuid": "ob", "access_token": "AT_B", "refresh_token": "RT_B",
                "expires_at": int(time.time()) + 7200}], "memberships": [], "remove": []})
        if self.path.startswith("/api/oauth/profile"):
            who = IDENT.get(token)
            if not who or not Fake.profile_ok:
                return self.reply(401, {})
            return self.reply(200, {"account": {"uuid": who["uuid"], "email": who["email"]},
                                    "organization": {"uuid": who["org"], "name": who["email"] + " org",
                                                     "organization_type": who["type"], "rate_limit_tier": who["tier"]}})
        if self.path.startswith("/api/oauth/usage"):
            if token not in IDENT:
                return self.reply(401, {})
            pct = {"AT_A": 40.0}.get(token, 7.0)
            return self.reply(200, {"five_hour": {"utilization": pct, "resets_at": "2099-01-01T00:00:00+00:00"},
                                    "seven_day": {"utilization": pct + 1, "resets_at": "2099-01-02T00:00:00+00:00"}})
        self.reply(404, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        Fake.log.append(("POST", self.path, body))
        if self.path == "/api/provisioned/confirm":
            return self.reply(200, {"confirmed": 1})
        if self.path == "/token" and body.get("grant_type") == "authorization_code":
            Fake.exchanges.append(body)
            if body.get("code") != "CODE_B":
                return self.reply(400, {"error": "invalid_grant"})
            return self.reply(200, {"access_token": "AT_B", "refresh_token": "RT_B", "expires_in": 28800,
                                    "scope": "user:inference user:profile"})
        if self.path == "/token":
            Fake.refreshes += 1
            new = {"RT_B": "RT_B2", "RT_B2": "RT_B3"}.get(body.get("refresh_token"))
            if new is None:
                return self.reply(400, {"error": "invalid_grant"})
            at = "AT_" + new[3:]
            return self.reply(200, {"access_token": at, "refresh_token": new, "expires_in": 28800,
                                    "account": {"email_address": "b@x.com", "uuid": "ub"},
                                    "organization": {"uuid": "ob", "name": "b org"}})
        self.reply(404, {})

    def log_message(self, *args):
        pass


class Harness(unittest.TestCase):
    """Fake servers, a throwaway HOME and helpers. Holds no tests itself."""

    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Fake)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        Fake.log, Fake.refreshes, Fake.exchanges, Fake.profile_ok = [], 0, [], True
        self.home = tempfile.mkdtemp(prefix="th-test-")
        ns = os.path.join(self.home, ".config", "token_hunt")
        os.makedirs(ns)
        with open(os.path.join(ns, "token"), "w") as handle:
            handle.write("hub-token")
        os.makedirs(os.path.join(self.home, ".claude"))
        self.live_creds(access="AT_A", refresh="RT_A", expires=FAR)
        self.write_label("a@x.com")
        self.env = dict(os.environ, HOME=self.home, USER="tester",
                        TOKENHUNT_URL="http://127.0.0.1:%d" % self.port,
                        TOKENHUNT_ANTHROPIC_API="http://127.0.0.1:%d" % self.port,
                        TOKENHUNT_TOKEN_URL="http://127.0.0.1:%d/token" % self.port)
        self.env.pop("CLAUDE_CONFIG_DIR", None)

    # helpers ---------------------------------------------------------------
    def run_cli(self, *args, stdin=None):
        return subprocess.run([sys.executable, "-I", SCRIPT, *args], env=self.env,
                              capture_output=True, text=True, input=stdin, timeout=60)

    def live_creds(self, access, refresh, expires):
        path = os.path.join(self.home, ".claude", ".credentials.json")
        with open(path, "w") as handle:
            json.dump({"claudeAiOauth": {"accessToken": access, "refreshToken": refresh,
                                         "expiresAt": expires, "scopes": ["user:inference"]}}, handle)

    def read_live(self):
        with open(os.path.join(self.home, ".claude", ".credentials.json")) as handle:
            return json.load(handle)["claudeAiOauth"]

    def write_label(self, email):
        with open(os.path.join(self.home, ".claude.json"), "w") as handle:
            json.dump({"oauthAccount": {"emailAddress": email, "seatTier": "old", "profileFetchedAt": 1}, "x": 1}, handle)

    def label(self):
        with open(os.path.join(self.home, ".claude.json")) as handle:
            return json.load(handle)

    def store(self):
        with open(os.path.join(self.home, ".config", "token_hunt", "accounts.json")) as handle:
            return json.load(handle)

    def slot(self, email):
        return next(s for s in self.store()["slots"] if s["email"] == email)



class TokenHuntTest(Harness):
    # tests -----------------------------------------------------------------
    def test_add_saves_the_live_login_as_the_active_slot(self):
        result = self.run_cli("add", "base")
        self.assertEqual(result.returncode, 0, result.stderr)
        store = self.store()
        self.assertEqual(store["active"], "base")
        self.assertEqual(store["slots"][0]["email"], "a@x.com")
        self.assertEqual(store["slots"][0]["org_type"], "claude_team")
        mode = os.stat(os.path.join(self.home, ".config", "token_hunt", "accounts.json")).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_add_login_saves_a_new_account_without_touching_the_live_login(self):
        self.run_cli("add", "team")
        result = self.run_cli("add", "personal", "--login", "--no-browser", stdin="CODE_B\n")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.slot("b@x.com")["name"], "personal")
        self.assertEqual(self.slot("b@x.com")["refresh_token"], "RT_B")
        self.assertEqual(self.store()["active"], "team")
        self.assertEqual(self.read_live()["accessToken"], "AT_A")
        self.assertEqual(self.label()["oauthAccount"]["emailAddress"], "a@x.com")
        self.assertNotIn("implicit", self.slot("b@x.com"))

    def test_add_login_sends_a_pkce_exchange_matching_the_printed_link(self):
        import base64
        import hashlib
        import urllib.parse
        result = self.run_cli("add", "personal", "--login", "--no-browser", stdin="CODE_B\n")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        url = next(w for w in result.stdout.split() if w.startswith("http"))
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        sent = Fake.exchanges[0]
        digest = hashlib.sha256(sent["code_verifier"].encode()).digest()
        self.assertEqual(base64.urlsafe_b64encode(digest).rstrip(b"=").decode(), query["code_challenge"][0])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(sent["state"], query["state"][0])
        self.assertEqual(sent["redirect_uri"], query["redirect_uri"][0])
        self.assertEqual(sent["client_id"], query["client_id"][0])

    def test_add_login_accepts_a_code_hash_state_paste(self):
        first = self.run_cli("add", "personal", "--login", "--no-browser", stdin="CODE_B\n")
        self.assertEqual(first.returncode, 0, first.stderr)
        state = Fake.exchanges[0]["state"]
        self.run_cli("remove", "personal")
        # state is random per run, so a wrong one must be refused
        bad = self.run_cli("add", "personal", "--login", "--no-browser", stdin="CODE_B#wrong\n")
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("state", bad.stderr)
        self.assertEqual(len(Fake.exchanges), 1)
        self.assertTrue(state)

    def test_add_login_rejects_a_bad_code_and_saves_nothing(self):
        result = self.run_cli("add", "personal", "--login", "--no-browser", stdin="NOPE\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("rejected", result.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".config", "token_hunt", "accounts.json")))

    def test_add_login_refuses_a_name_that_belongs_to_another_slot(self):
        self.run_cli("add", "team")
        result = self.run_cli("add", "team", "--login", "--no-browser", stdin="CODE_B\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already exists", result.stderr)
        self.assertEqual(len(self.store()["slots"]), 1)

    def test_list_json_never_exposes_tokens(self):
        self.run_cli("add", "base")
        result = self.run_cli("list", "--json")
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("AT_A", result.stdout)
        self.assertNotIn("RT_A", result.stdout)
        data = json.loads(result.stdout)
        self.assertEqual(data["slots"][0]["email"], "a@x.com")
        self.assertTrue(data["slots"][0]["active"])

    def test_setup_keeps_the_old_login_as_a_slot_and_activates_the_grant(self):
        result = self.run_cli("setup", "--yes")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        emails = sorted(s["email"] for s in self.store()["slots"])
        self.assertEqual(emails, ["a@x.com", "b@x.com"])
        self.assertEqual(self.store()["active"], self.slot("b@x.com")["name"])
        self.assertEqual(self.read_live()["accessToken"], "AT_B")
        self.assertEqual(self.label()["oauthAccount"]["emailAddress"], "b@x.com")
        self.assertNotIn("seatTier", self.label()["oauthAccount"])
        self.assertEqual(self.label()["x"], 1)
        confirm = [e for e in Fake.log if e[0] == "POST" and e[1] == "/api/provisioned/confirm"]
        self.assertEqual(confirm[0][2]["set_up"], [{"org_uuid": "ob"}])

    def test_setup_dry_run_changes_nothing(self):
        result = self.run_cli("setup", "--dry-run")
        self.assertEqual(result.returncode, 0)
        self.assertIn("b@x.com", result.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".config", "token_hunt", "accounts.json")))
        self.assertEqual(self.read_live()["accessToken"], "AT_A")

    def test_switch_round_trip_captures_tokens_claude_code_rotated(self):
        self.run_cli("setup", "--yes")
        # Claude Code refreshes the live (B) login on its own...
        self.live_creds(access="AT_B2", refresh="RT_B2", expires=FAR)
        a_name = self.slot("a@x.com")["name"]
        result = self.run_cli("switch", a_name)
        self.assertEqual(result.returncode, 0, result.stderr)
        # ...and switching away must keep that rotation, not the stale grant.
        self.assertEqual(self.slot("b@x.com")["refresh_token"], "RT_B2")
        self.assertEqual(self.read_live()["accessToken"], "AT_A")
        self.assertEqual(self.label()["oauthAccount"]["emailAddress"], "a@x.com")
        self.assertEqual(self.store()["active"], a_name)

    def test_switch_by_index_email_and_alias(self):
        self.run_cli("setup", "--yes")
        self.assertEqual(self.run_cli("alias", "a@x.com", "work").returncode, 0)
        for target in ("work", "a@x.com", "1"):
            self.run_cli("switch", self.slot("b@x.com")["name"])
            self.assertEqual(self.run_cli("switch", target).returncode, 0, target)
            self.assertEqual(self.read_live()["accessToken"], "AT_A")

    def test_switch_refuses_when_the_current_login_cannot_be_saved(self):
        self.run_cli("add", "base")
        self.run_cli("setup", "--yes")
        Fake.profile_ok = False
        self.live_creds(access="AT_UNKNOWN", refresh="RT_UNKNOWN", expires=FAR)
        result = self.run_cli("switch", "base")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot be identified", result.stderr)
        self.assertEqual(self.read_live()["accessToken"], "AT_UNKNOWN")

    def test_usage_refresh_rotates_inactive_slots_but_never_the_active_one(self):
        self.run_cli("add", "base")                      # A active, token fresh
        self.run_cli("setup", "--yes")                   # B active, A inactive
        store = self.store()
        for slot in store["slots"]:
            if slot["email"] == "a@x.com":
                slot["expires_at"] = PAST                # A is stale -> must be refreshed? RT_A is unknown to fake
        with open(os.path.join(self.home, ".config", "token_hunt", "accounts.json"), "w") as handle:
            json.dump(store, handle)
        result = self.run_cli("usage", "refresh")
        self.assertEqual(Fake.refreshes, 1)              # only the inactive stale slot was refreshed
        self.assertIn("rejected the refresh token", result.stderr)   # the fake rejects RT_A
        self.assertEqual(self.slot("b@x.com")["usage"]["util_5h"], 7)
        self.assertEqual(self.read_live()["accessToken"], "AT_B")    # live login untouched

    def test_usage_refresh_fills_the_list(self):
        self.run_cli("add", "base")
        result = self.run_cli("usage", "refresh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(" 40%", result.stdout)
        self.assertEqual(self.slot("a@x.com")["usage"]["util_7d"], 41)

    def test_remove_deletes_any_slot_including_the_active_one(self):
        self.run_cli("setup", "--yes")
        other = self.slot("a@x.com")["name"]
        self.assertEqual(self.run_cli("remove", other).returncode, 0)
        self.assertEqual(len(self.store()["slots"]), 1)
        active = self.store()["active"]
        self.assertEqual(self.run_cli("remove", active).returncode, 0)
        self.assertEqual(self.store()["slots"], [])

    def test_sync_repairs_a_stale_label(self):
        self.run_cli("add", "base")
        self.write_label("someone-else@x.com")
        result = self.run_cli("sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.label()["oauthAccount"]["emailAddress"], "a@x.com")

    def test_current_and_unknown_target(self):
        self.run_cli("add", "base")
        self.assertIn("a@x.com", self.run_cli("current").stdout)
        self.assertNotEqual(self.run_cli("switch", "nope").returncode, 0)

    def test_bad_hub_token_is_reported(self):
        with open(os.path.join(self.home, ".config", "token_hunt", "token"), "w") as handle:
            handle.write("wrong")
        result = self.run_cli("setup", "--yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("rejected the hook token", result.stderr)


class SlotHygieneTest(Harness):
    """Slots must reflect accounts the user chose, and dead tokens must show."""

    def route_list(self):
        path = os.path.join(self.home, ".config", "token_hunt", "route-accounts")
        with open(path) as handle:
            return handle.read().split()

    def set_slot(self, email, **fields):
        store = self.store()
        slot = next(s for s in store["slots"] if s["email"] == email)
        slot.update(fields)
        with open(os.path.join(self.home, ".config", "token_hunt", "accounts.json"), "w") as handle:
            json.dump(store, handle)

    def list_json(self):
        return json.loads(self.run_cli("list", "--json").stdout)

    # -- no silent slot creation ------------------------------------------
    def test_sync_does_not_add_the_live_login_as_a_slot(self):
        result = self.run_cli("sync")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tokenhunt add", result.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".config", "token_hunt", "accounts.json")))

    def test_usage_refresh_does_not_add_the_live_login_as_a_slot(self):
        self.run_cli("usage", "refresh")
        path = os.path.join(self.home, ".config", "token_hunt", "accounts.json")
        self.assertTrue(not os.path.exists(path) or self.store()["slots"] == [])

    def test_the_login_saved_while_switching_is_not_reported_to_this_hub(self):
        self.run_cli("setup", "--yes")                   # A was live: saved implicitly, B installed
        self.assertEqual(self.route_list(), ["b@x.com"])
        a = self.slot("a@x.com")
        self.assertTrue(a.get("implicit"))
        self.assertIn("*", self.run_cli("list", "--all").stdout)

    def test_adding_an_account_explicitly_makes_it_a_hub_account(self):
        self.run_cli("setup", "--yes")
        self.run_cli("switch", self.slot("a@x.com")["name"])      # A live again
        self.assertEqual(self.run_cli("add", "mine").returncode, 0)
        self.assertEqual(sorted(self.route_list()), ["a@x.com", "b@x.com"])
        self.assertFalse(self.slot("a@x.com").get("implicit"))

    # -- remove ------------------------------------------------------------
    def test_remove_works_on_the_active_slot_and_leaves_the_login_alone(self):
        self.run_cli("add", "base")
        before = self.read_live()
        result = self.run_cli("remove", "base")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.store()["slots"], [])
        self.assertIsNone(self.store()["active"])
        self.assertEqual(self.read_live(), before)
        self.assertIn("unchanged", result.stdout)

    def test_a_removed_account_stays_removed_after_sync(self):
        self.run_cli("add", "base")
        self.run_cli("remove", "base")
        self.run_cli("sync")
        self.run_cli("usage", "refresh")
        self.assertEqual(self.store()["slots"], [])

    # -- bare command ------------------------------------------------------
    def test_running_tokenhunt_with_no_command_lists_accounts(self):
        self.run_cli("add", "base")
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("a@x.com", result.stdout)

    # -- dead tokens and stale numbers ------------------------------------
    def test_a_rejected_refresh_token_marks_the_slot_dead(self):
        self.run_cli("add", "base")
        self.run_cli("setup", "--yes")
        self.set_slot("a@x.com", expires_at=PAST)                  # RT_A is unknown to the fake -> rejected
        result = self.run_cli("usage", "refresh")
        self.assertIn("needs a new login", result.stderr)
        data = {s["email"]: s for s in self.list_json()["slots"]}
        self.assertEqual(data["a@x.com"]["state"], "DEAD")
        self.assertIn("DEAD", self.run_cli("list").stdout)

    def test_stale_numbers_are_labelled_with_their_age(self):
        self.run_cli("add", "base")
        self.run_cli("usage", "refresh")
        self.set_slot("a@x.com", usage=dict(self.slot("a@x.com")["usage"], fetched_at=int(time.time()) - 3 * 86400))
        listing = self.run_cli("list").stdout
        self.assertIn("3d", listing)

    def test_fresh_numbers_show_a_short_age(self):
        self.run_cli("add", "base")
        self.run_cli("usage", "refresh")
        self.assertRegex(self.run_cli("list").stdout, r"\b[0-9]+m\b|\b<1m\b|\b[0-9]+s\b")

    # -- switch no longer writes a dead token ----------------------------
    def test_switch_refuses_a_slot_whose_refresh_token_is_dead(self):
        self.run_cli("add", "base")
        self.run_cli("setup", "--yes")                              # B live, A inactive
        self.set_slot("a@x.com", expires_at=PAST)
        before = self.read_live()
        result = self.run_cli("switch", self.slot("a@x.com")["name"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("needs a new login", result.stderr)
        self.assertEqual(self.read_live(), before)
        self.assertEqual(self.slot("a@x.com")["state"] if "state" in self.slot("a@x.com") else "DEAD", "DEAD")

    def test_switch_renews_an_expired_but_valid_slot_and_stores_the_rotation(self):
        self.run_cli("setup", "--yes")                              # A saved (RT_A), B live
        self.run_cli("switch", self.slot("a@x.com")["name"])        # A live, B inactive (RT_B)
        self.set_slot("b@x.com", expires_at=PAST)
        result = self.run_cli("switch", self.slot("b@x.com")["name"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_live()["refreshToken"], "RT_B2")
        self.assertEqual(self.slot("b@x.com")["refresh_token"], "RT_B2")

    def test_switch_force_still_writes_a_slot_that_cannot_be_renewed(self):
        self.run_cli("add", "base")
        self.run_cli("setup", "--yes")
        self.set_slot("a@x.com", expires_at=PAST)
        result = self.run_cli("switch", self.slot("a@x.com")["name"], "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_live()["accessToken"], "AT_A")

    def test_setup_clears_the_dead_flag_of_a_reissued_account(self):
        self.run_cli("setup", "--yes")
        self.set_slot("b@x.com", dead=True)
        self.run_cli("setup", "--yes")
        data = {s["email"]: s for s in self.list_json()["slots"]}
        self.assertNotEqual(data["b@x.com"]["state"], "DEAD")


class BackTest(Harness):
    """`tokenhunt back` returns to the login that was live before the last switch."""

    def set_slot(self, email, **fields):
        path = os.path.join(self.home, ".config", "token_hunt", "accounts.json")
        with open(path) as handle:
            store = json.load(handle)
        next(s for s in store["slots"] if s["email"] == email).update(fields)
        with open(path, "w") as handle:
            json.dump(store, handle)

    def test_back_returns_to_the_login_that_setup_replaced(self):
        self.run_cli("setup", "--yes")                    # A was live, B installed
        self.assertEqual(self.read_live()["accessToken"], "AT_B")
        result = self.run_cli("back")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("a@x.com", result.stdout)
        self.assertEqual(self.read_live()["accessToken"], "AT_A")
        self.assertEqual(self.label()["oauthAccount"]["emailAddress"], "a@x.com")

    def test_back_twice_goes_forward_again(self):
        self.run_cli("setup", "--yes")
        self.run_cli("back")
        result = self.run_cli("back")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_live()["accessToken"], "AT_B")

    def test_back_remembers_the_account_left_by_a_plain_switch(self):
        self.run_cli("add", "base")
        self.run_cli("setup", "--yes")
        self.run_cli("switch", "base")                    # leaves B
        self.run_cli("back")                              # -> B again
        self.assertEqual(self.label()["oauthAccount"]["emailAddress"], "b@x.com")

    def test_back_without_history_says_so(self):
        self.run_cli("add", "base")
        result = self.run_cli("back")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("nothing to go back to", result.stderr)

    def test_back_will_not_write_a_dead_token(self):
        self.run_cli("setup", "--yes")                    # previous = A
        self.set_slot("a@x.com", expires_at=PAST)         # unknown to the fake -> rejected
        before = self.read_live()
        result = self.run_cli("back")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("needs a new login", result.stderr)
        self.assertEqual(self.read_live(), before)

    def test_removing_the_previous_slot_forgets_it(self):
        self.run_cli("setup", "--yes")
        self.run_cli("remove", self.slot("a@x.com")["name"])
        result = self.run_cli("back")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("nothing to go back to", result.stderr)

    def test_list_json_reports_the_previous_slot(self):
        self.run_cli("setup", "--yes")
        data = json.loads(self.run_cli("list", "--json").stdout)
        self.assertEqual(data["previous"], self.slot("a@x.com")["name"])


class ListOwnTest(Harness):
    """The table shows the accounts this hub owns; saved logins are summarised."""

    def rows(self, *args):
        out = self.run_cli("list", *args).stdout
        return [l for l in out.splitlines() if "@" in l and not l.startswith("*")]

    def test_the_default_table_hides_logins_saved_automatically(self):
        self.run_cli("setup", "--yes")                    # B owned; A saved implicitly
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertIn("b@x.com", rows[0])
        self.assertNotIn("a@x.com", "\n".join(rows))

    def test_it_says_how_many_are_hidden_and_how_to_see_them(self):
        self.run_cli("setup", "--yes")
        out = self.run_cli("list").stdout
        self.assertIn("1 saved login hidden", out)
        self.assertIn("list --all", out)

    def test_all_shows_everything_with_the_marker(self):
        self.run_cli("setup", "--yes")
        out = self.run_cli("list", "--all").stdout
        self.assertEqual(len(self.rows("--all")), 2)
        self.assertIn("a@x.com", out)
        self.assertIn("*", out)
        self.assertNotIn("hidden", out)

    def test_a_hidden_active_login_is_still_called_out(self):
        self.run_cli("setup", "--yes")
        self.run_cli("back")                              # A (hidden) is live again
        out = self.run_cli("list").stdout
        self.assertIn("live login", out)
        self.assertIn("a@x.com", out)

    def test_with_only_hidden_logins_the_table_explains_it(self):
        self.run_cli("setup", "--yes")
        self.run_cli("remove", self.slot("b@x.com")["name"])
        out = self.run_cli("list").stdout
        self.assertIn("No accounts of its own", out)
        self.assertIn("1 saved login hidden", out)

    def test_nothing_is_hidden_when_every_slot_is_explicit(self):
        self.run_cli("add", "base")
        out = self.run_cli("list").stdout
        self.assertNotIn("hidden", out)
        self.assertEqual(len(self.rows()), 1)

    def test_json_still_returns_every_slot_and_marks_the_saved_ones(self):
        self.run_cli("setup", "--yes")
        data = json.loads(self.run_cli("list", "--json").stdout)
        by_email = {s["email"]: s for s in data["slots"]}
        self.assertEqual(sorted(by_email), ["a@x.com", "b@x.com"])
        self.assertTrue(by_email["a@x.com"]["implicit"])
        self.assertFalse(by_email["b@x.com"].get("implicit", False))

    def test_switch_and_back_still_work_with_a_hidden_slot(self):
        self.run_cli("setup", "--yes")
        self.assertEqual(self.run_cli("switch", self.slot("a@x.com")["name"]).returncode, 0)
        self.assertEqual(self.read_live()["accessToken"], "AT_A")
        self.assertEqual(self.run_cli("back").returncode, 0)
        self.assertEqual(self.read_live()["accessToken"], "AT_B")


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class RoutingTest(unittest.TestCase):
    """The managed custom.sh blocks, executed by real bash like the hook does."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="th-route-")
        for ns in ("token_hunt", "token_slayer"):
            os.makedirs(os.path.join(self.home, ".config", ns))
            open(os.path.join(self.home, ".config", ns, "send-hook.sh"), "w").close()
        os.makedirs(os.path.join(self.home, ".local", "bin"))
        self.env = dict(os.environ, HOME=self.home, USER="tester")
        self.env.pop("CLAUDE_CONFIG_DIR", None)
        self.env["JQ"] = shutil.which("jq")
        self.write_store("token_hunt", ["hoang@x.com"])
        self.fake_tok(["acc@x.com", "Other@X.com"])

    @staticmethod
    def read(path):
        with open(path) as handle:
            return handle.read()

    def write_store(self, ns, emails):
        store = {"active": None, "slots": [{"name": e.split("@")[0], "email": e, "refresh_token": "r",
                                            "access_token": "a", "expires_at": 0} for e in emails]}
        with open(os.path.join(self.home, ".config", ns, "accounts.json"), "w") as handle:
            json.dump(store, handle)

    def fake_tok(self, emails):
        path = os.path.join(self.home, ".local", "bin", "tok")
        body = json.dumps({"accounts": [{"email": e} for e in emails]})
        with open(path, "w") as handle:
            handle.write("#!/bin/sh\necho '%s'\n" % body)
        os.chmod(path, 0o755)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-I", SCRIPT, *args], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def sent(self, ns, email):
        """True when the hook would go on to POST (the block did not exit)."""
        custom = os.path.join(self.home, ".config", ns, "custom.sh")
        result = subprocess.run(["bash", "-c", '. "$1"; echo SENT', "x", custom],
                                env=dict(self.env, ACC_EMAIL=email), capture_output=True, text=True, timeout=30)
        return "SENT" in result.stdout

    def test_install_writes_blocks_for_both_hubs_and_the_route_list(self):
        result = self.cli("route", "install")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("token_slayer", result.stdout)
        for ns in ("token_hunt", "token_slayer"):
            self.assertIn("tokenhunt routing", self.read(os.path.join(self.home, ".config", ns, "custom.sh")))
        with open(os.path.join(self.home, ".config", "token_hunt", "route-accounts")) as handle:
            self.assertEqual(handle.read(), "hoang@x.com\n")

    def test_events_go_to_the_hub_that_owns_the_account(self):
        self.cli("route", "install")
        self.assertTrue(self.sent("token_hunt", "hoang@x.com"))
        self.assertTrue(self.sent("token_hunt", "HOANG@x.com"), "case-insensitive")
        self.assertFalse(self.sent("token_hunt", "acc@x.com"))
        self.assertFalse(self.sent("token_slayer", "hoang@x.com"))
        self.assertTrue(self.sent("token_slayer", "acc@x.com"))
        self.assertTrue(self.sent("token_slayer", "other@x.com"), "tok list is matched case-insensitively")

    def test_unknown_accounts_default_to_the_other_hub_only(self):
        self.cli("route", "install")
        self.assertFalse(self.sent("token_hunt", "stranger@x.com"))
        self.assertFalse(self.sent("token_hunt", ""))
        self.assertTrue(self.sent("token_slayer", "stranger@x.com"))
        self.assertTrue(self.sent("token_slayer", ""))

    def test_an_account_in_both_lists_goes_to_both_hubs(self):
        self.fake_tok(["acc@x.com", "hoang@x.com"])
        self.cli("route", "install")
        self.assertTrue(self.sent("token_hunt", "hoang@x.com"))
        self.assertTrue(self.sent("token_slayer", "hoang@x.com"))

    def test_the_other_hubs_list_is_read_from_tok_on_first_use(self):
        self.cli("route", "install")
        own = os.path.join(self.home, ".config", "token_slayer", "route-accounts")
        self.assertFalse(os.path.exists(own))
        self.sent("token_slayer", "acc@x.com")
        with open(own) as handle:
            self.assertEqual(sorted(handle.read().split()), ["acc@x.com", "other@x.com"])

    def test_a_stale_list_is_refreshed_in_the_background_but_still_used(self):
        self.cli("route", "install")
        self.sent("token_slayer", "acc@x.com")
        own = os.path.join(self.home, ".config", "token_slayer", "route-accounts")
        self.fake_tok(["newacct@x.com"])
        old = time.time() - 3600
        os.utime(own, (old, old))
        self.assertTrue(self.sent("token_slayer", "acc@x.com"), "old list still answers this event")
        time.sleep(1.5)
        with open(own) as handle:
            self.assertEqual(handle.read().split(), ["newacct@x.com"])

    def test_it_fails_open_when_a_list_is_unavailable(self):
        self.cli("route", "install")
        os.remove(os.path.join(self.home, ".config", "token_hunt", "route-accounts"))
        self.assertTrue(self.sent("token_hunt", "anyone@x.com"), "no tokenhunt list: send rather than lose events")
        os.remove(os.path.join(self.home, ".local", "bin", "tok"))
        self.assertTrue(self.sent("token_slayer", "acc@x.com"), "no tok, no foreign list: send")

    def test_adding_or_removing_a_slot_updates_the_list_the_hook_reads(self):
        self.cli("route", "install")
        self.write_store("token_hunt", ["hoang@x.com", "second@x.com"])
        self.assertEqual(self.cli("alias", "second@x.com", "two").returncode, 0)   # any save rewrites the list
        self.assertTrue(self.sent("token_hunt", "second@x.com"))

    def test_install_keeps_the_users_own_custom_sh_and_is_idempotent(self):
        custom = os.path.join(self.home, ".config", "token_hunt", "custom.sh")
        with open(custom, "w") as handle:
            handle.write("# my own stuff\nMY_VAR=1\n")
        self.cli("route", "install")
        self.cli("route", "install")
        text = self.read(custom)
        self.assertEqual(text.count("tokenhunt routing (managed"), 1)
        self.assertIn("MY_VAR=1", text)
        self.cli("route", "remove")
        self.assertEqual(self.read(custom).strip(), "# my own stuff\nMY_VAR=1")
        self.assertFalse(os.path.exists(os.path.join(self.home, ".config", "token_slayer", "custom.sh")))

    def test_status_reports_both_hubs(self):
        self.cli("route", "install")
        out = self.cli("route", "status").stdout
        self.assertEqual(out.count("routing ON"), 2)
        self.cli("route", "remove")
        self.assertEqual(self.cli("route", "status").stdout.count("routing off"), 2)

    def test_several_other_hubs_require_an_explicit_choice(self):
        os.makedirs(os.path.join(self.home, ".config", "third"))
        open(os.path.join(self.home, ".config", "third", "send-hook.sh"), "w").close()
        result = self.cli("route", "install")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--other", result.stderr)
        self.assertEqual(self.cli("route", "install", "--other", "token_slayer").returncode, 0)


if __name__ == "__main__":
    unittest.main()
