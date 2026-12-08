"""db_objects.py: read-only catalog inspection for write-path analysis. DB access is faked."""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures" / "scripts"))
import zmstub  # noqa: E402

cv, introspect, sql_readonly, dbo = zmstub.load("check_variables", "introspect", "sql_readonly", "db_objects")

TRIGGER_DEF = ("CREATE TRIGGER requests_actionables_validations BEFORE UPDATE OF actionable_status, ref_requests "
               "ON public.actionables FOR EACH ROW EXECUTE FUNCTION app_validate_actionable()")
FUNC_DEF = ("CREATE OR REPLACE FUNCTION public.app_view_requests_parent()\n RETURNS SETOF record\nAS $$\n"
            "BEGIN\n  PERFORM set_config('app.current_app_id', 'a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6', true);\n"
            "  UPDATE actionables SET actionable_status = 'Closed' WHERE in_record_id = 1;\nEND $$")


class DbObjectsTest(unittest.TestCase):
    def setUp(self):
        self.stub = zmstub.use(zmstub.make_stub(cfg={"envs": {"dev": {"db": {}}}}, approvals={("db_read", "dev")}),
                               dbo, cv, introspect, sql_readonly)
        self.sqls = []

    def run_db(self, argv, rows):
        def fake(db, sql, key, max_rows=5000, **kw):
            self.sqls.append(sql)
            return rows, False
        out = io.StringIO()
        with mock.patch.object(dbo.sql_readonly, "run_query", side_effect=fake), \
                mock.patch.object(dbo.introspect, "env_headers", return_value=({}, "k")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = dbo.main(argv)
        return rc, out.getvalue()

    def test_trigger_driven_side_effects_parsed(self):
        rc, out = self.run_db(["--env", "dev", "--json", "triggers", "actionables"],
                              [{"name": "requests_actionables_validations", "def": TRIGGER_DEF, "enabled": "O",
                                "function": "app_validate_actionable"}])
        self.assertEqual(rc, 0, out)
        t = json.loads(out)[0]
        self.assertEqual(t["timing"], "BEFORE")
        self.assertEqual(t["events"], [{"event": "UPDATE", "columns": ["actionable_status", "ref_requests"]}])
        self.assertEqual(t["level"], "ROW")
        sql_readonly.validate_sql(self.sqls[0])  # the catalog query passes the read-only validator

    def test_functions_detect_writes_and_never_print_bodies(self):
        rc, out = self.run_db(["--env", "dev", "--json", "functions", "--writes-only"],
                              [{"name": "app_close", "volatility": "v", "args": "p_id bigint", "returns": "void",
                                "src": FUNC_DEF},
                               {"name": "app_read", "volatility": "s", "args": "", "returns": "int",
                                "src": "SELECT 1"}])
        data = json.loads(out)
        self.assertEqual([r["name"] for r in data], ["app_close"])
        self.assertEqual(data[0]["writes"], ["UPDATE"])
        self.assertEqual(data[0]["volatility"], "VOLATILE")
        self.assertNotIn("a1b2c3d4", out)
        self.assertNotIn("src", data[0])
        sql_readonly.validate_sql(self.sqls[0])

    def test_function_definition_redacts_secrets(self):
        rc, out = self.run_db(["--env", "dev", "function", "app_view_requests_parent"],
                              [{"name": "app_view_requests_parent", "def": FUNC_DEF}])
        self.assertEqual(rc, 0, out)
        self.assertNotIn("a1b2c3d4e5f6", out)
        self.assertIn("set_config('app.current_app_id', '<redacted>'", out)
        self.assertIn("writes: UPDATE", out)
        sql_readonly.validate_sql(self.sqls[0])

    def test_policies_query_valid_and_redacted(self):
        rc, out = self.run_db(["--env", "dev", "--json", "policies", "actionables"],
                              [{"policyname": "p", "cmd": "SELECT", "permissive": "PERMISSIVE", "roles": "{public}",
                                "qual": "(current_setting('app.key') = 'ffffffffffffffffffffffffffffffff')",
                                "with_check": None}])
        self.assertNotIn("ffffffff", out)
        sql_readonly.validate_sql(self.sqls[0])

    def test_requires_db_read_and_valid_identifiers(self):
        zmstub.use(zmstub.make_stub(cfg={"envs": {"dev": {}}}), dbo)
        rc, out = self.run_db(["--env", "dev", "triggers", "actionables"], [])
        self.assertEqual(rc, 77)
        rc, out = self.run_db(["--env", "dev", "triggers", "actionables; drop table x"], [])
        self.assertEqual(rc, 2)

    def test_exposure_from_schema_cache(self):
        raw = {"__schema": {"queryType": {"name": "Query"}, "mutationType": {"name": "Mutation"},
                            "types": [{"kind": "OBJECT", "name": "Mutation",
                                       "fields": [{"name": "appCloseActionable", "type": {"kind": "OBJECT",
                                                                                         "name": "P"}, "args": []}]},
                                      {"kind": "OBJECT", "name": "Query", "fields": []}]}}
        s = cv.Schema(raw)
        self.assertEqual(dbo.exposure(s, "app_close_actionable"), "mutation field appCloseActionable")
        self.assertEqual(dbo.exposure(s, "nothing_here"), "not exposed")
        self.assertIn("unknown", dbo.exposure(None, "x"))


if __name__ == "__main__":
    unittest.main()
