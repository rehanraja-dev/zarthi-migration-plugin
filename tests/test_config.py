import contextlib
import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "guard"))
from harness import GuardEnv, zmlib, PLUGIN, APP_YAML  # noqa: E402

sys.path.insert(0, os.path.join(PLUGIN, "scripts"))
import config_get  # noqa: E402


class Config(GuardEnv):
    def cg(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = config_get.main(list(argv))
        return rc, out.getvalue().strip()

    def test_load_config_defaults_and_missing(self):
        self.assertEqual(self.cfg["approval_ttl_minutes"], 60)
        self.assertEqual(self.cfg["sample_size"], 300)
        os.remove(os.path.join(self.data, "config.json"))
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(zmlib.ConfigMissing) as cm:
                zmlib.load_config()
        self.assertEqual(cm.exception.code, zmlib.EXIT_USAGE)
        self.assertEqual(zmlib.load_config(required=False), {})

    def test_override_and_fallbacks(self):
        alt = os.path.join(self.tmp, "alt.json")
        with open(alt, "w") as f:
            json.dump({"app_repo": "/x/y", "sample_size": 5}, f)
        os.environ["ZMIG_CONFIG"] = alt
        self.assertEqual(zmlib.load_config()["sample_size"], 5)
        del os.environ["ZMIG_CONFIG"]
        del os.environ["CLAUDE_PLUGIN_DATA"]
        self.assertEqual(str(zmlib.data_dir()), os.path.join(self.home, ".zarthi-migration"))
        os.makedirs(os.path.join(self.home, ".zarthi-migration"))
        with open(os.path.join(self.home, ".zarthi-migration", "data-dir.txt"), "w") as f:
            f.write(self.data + "\n")
        self.assertEqual(str(zmlib.data_dir()), self.data)
        del os.environ["CLAUDE_PLUGIN_ROOT"]
        self.assertEqual(str(zmlib.plugin_root()), os.path.realpath(PLUGIN))

    def test_keys_and_slugs(self):
        k = zmlib.repo_key(self.repo)
        self.assertRegex(k, r"^zarthi-app-[0-9a-f]{8}$")
        self.assertEqual(zmlib.ledger_root(self.cfg), zmlib.data_dir() / "ledger" / k)
        self.assertEqual(zmlib.slugify("POST /module/objective/meeting-listing/v0.0.1"),
                         "post-module-objective-meeting-listing-v0-0-1")
        self.assertEqual(zmlib.repo_rel(self.p("backend/x"), self.cfg), "backend/x")
        with self.assertRaises(ValueError):
            zmlib.repo_rel("/etc/hosts", self.cfg)

    def test_yaml_redaction(self):
        self.assertEqual(self.cg("yaml", "objectives", "objectives.app.id"), (0, "<redacted>"))
        self.assertEqual(self.cg("yaml", "objectives", "spring.application.name"), (0, "objectives"))
        self.assertEqual(self.cg("yaml", "objectives", "objectives.short.id"), (0, "abc"))
        self.assertEqual(self.cg("yaml", "objectives", "postgraphile.url"), (0, "http://localhost:5000/graphql"))
        self.assertEqual(self.cg("yaml", "objectives", "postgraphile.token"), (0, "<redacted>"))
        self.assertEqual(self.cg("yaml", "objectives", "postgraphile.hosts")[0], 1)  # list unsupported
        rc, out = self.cg("yaml", "objectives", "objectives")
        self.assertEqual(json.loads(out)["app"]["id"], "<redacted>")
        self.assertNotIn("0123456789abcdef", out)
        self.assertEqual(self.cg("yaml", "nope", "x")[0], 2)

    def test_get_and_read_secret(self):
        self.assertEqual(self.cg("get", "approval_ttl_minutes"), (0, "60"))
        self.assertEqual(self.cg("get", "missing.key")[0], 1)
        self.assertEqual(zmlib.read_secret("objectives", "objectives.app.id", self.cfg),
                         "0123456789abcdef0123456789abcdef")
        with self.assertRaises(zmlib.SecretUnavailable):
            zmlib.read_secret("objectives", "objectives.nope", self.cfg)
        events = (zmlib.ledger_root(self.cfg) / "events.jsonl").read_text()
        self.assertNotIn("0123456789abcdef", events)

    def test_looks_secret(self):
        self.assertTrue(zmlib.looks_secret("a.password", "hunter2xx"))
        self.assertFalse(zmlib.looks_secret("a.password", "short"))
        self.assertTrue(zmlib.looks_secret("a.url", "deadbeefdeadbeefdeadbeef"))
        self.assertTrue(zmlib.looks_secret("a.b", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0In0.sig"))
        self.assertFalse(zmlib.looks_secret("server.port", "8080"))

    def test_parse_yaml_first_document_and_env_default(self):
        d = zmlib.parse_yaml(self.read(APP_YAML))
        self.assertEqual(zmlib.yaml_get(d, "objectives.app.id"), "0123456789abcdef0123456789abcdef")
        self.assertIsNone(zmlib.yaml_get(zmlib.parse_yaml("a:\n  b: ${NOPE}\n"), "a.b"))
        self.assertEqual(zmlib.yaml_get(zmlib.parse_yaml("a.b.c: 1\n"), "a.b.c"), "1")

    def test_event_scrub(self):
        zmlib.append_event(cfg=self.cfg, event="t", detail="password=supersecret token: eyJabcdefg.hijklmnop.qrs",
                           cmd="psql -h host")
        ev = json.loads((zmlib.ledger_root(self.cfg) / "events.jsonl").read_text().splitlines()[-1])
        self.assertNotIn("supersecret", ev["detail"])
        self.assertNotIn("eyJabcdefg", ev["detail"])
        self.assertNotIn("-h host", json.dumps(ev))
        self.assertEqual(set(ev), set(zmlib.EVENT_FIELDS))

    def test_example_config_valid(self):
        with open(os.path.join(PLUGIN, "config.example.json")) as f:
            ex = json.load(f)
        for k in ("app_repo", "base_ref", "services", "envs", "approval_ttl_minutes", "attribution_patterns"):
            self.assertIn(k, ex)


if __name__ == "__main__":
    unittest.main()
