import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures" / "scripts"))
import zmstub  # noqa: E402

(cv,) = zmstub.load("check_variables")
APP = zmstub.FIXTURES / "app"
LEDGER = zmstub.FIXTURES / "ledger"
DEMO = APP / "backend/services/demo"
DOCS = DEMO / "src/main/resources/graphql-documents"


def run(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = cv.main(argv)
    return code, out.getvalue()


class ParserTest(unittest.TestCase):
    def test_parse_operation_fragment_and_type_system(self):
        text = (DOCS / "demo-list.graphql").read_text()
        defs = cv.parse_document(text)
        kinds = [d["kind"] for d in defs]
        self.assertEqual(kinds, ["operation", "fragment", "typesystem", "typesystem"])
        op = defs[0]
        self.assertEqual((op["op"], op["name"]), ("query", "DemoList"))
        self.assertEqual([cv.type_str(v["type"]) for v in op["vars"]], ["[String!]", "String", "Int"])
        exe = cv.executable_text(text, defs)
        self.assertNotIn("scalar", exe)
        self.assertNotIn("type Ignored", exe)
        self.assertIn("fragment ReqParts", exe)

    def test_var_compatible(self):
        p = lambda s: cv.Parser("query Q($x: %s) { a }" % s).document()[0]["vars"][0]["type"]  # noqa: E731
        self.assertTrue(cv.var_compatible(p("[RecordId!]!"), p("[RecordId!]")))
        self.assertFalse(cv.var_compatible(p("[String!]"), p("[RecordId!]")))
        self.assertFalse(cv.var_compatible(p("Int"), p("Int!")))
        self.assertTrue(cv.var_compatible(p("Int"), p("Int!"), has_default=True))
        self.assertFalse(cv.var_compatible(p("ID"), p("[ID]")))

    def test_syntax_error(self):
        with self.assertRaises(cv.GraphQLSyntaxError):
            cv.parse_document("query Q { a(b: ) }")


class DtoTest(unittest.TestCase):
    def test_dto_fields_jsonproperty_static_nested_methods(self):
        text = (DEMO / "src/main/java/com/demo/dto/graphql/DemoListGqlRequest.java").read_text()
        fields, parent = cv.dto_fields(text, "DemoListGqlRequest")
        self.assertEqual(set(fields), {"ids", "owner", "first", "unusedExtra"})
        self.assertEqual(fields["ids"], "List<String>")
        self.assertIsNone(parent)
        inner, _ = cv.dto_fields(text, "Nested")
        self.assertEqual(inner, {"nestedOnly": "Long"})

    def test_call_sites_constant_literal_comment(self):
        sites = cv.call_sites(str(DEMO / "src/main/java"), "demo-list")
        self.assertEqual(len(sites), 3)
        self.assertEqual(cv.infer_dto(sites[0][2]), "DemoListGqlRequest")


class CheckDocumentTest(unittest.TestCase):
    def setUp(self):
        self.stub = zmstub.use(zmstub.make_stub(cfg={"app_repo": str(APP)}, ledger=LEDGER), cv)

    def test_type_mismatch_with_schema(self):
        schema, _ = cv.load_schema("dev")
        r = cv.check_document(str(DOCS / "demo-list.graphql"), str(DEMO), None, schema)
        self.assertTrue(any("$ids: [String!] feeds allRequests(filter).inRecordId.in ([RecordId!])" in e
                            for e in r["errors"]), r["errors"])
        self.assertEqual(len(r["errors"]), 1)
        self.assertEqual(r["dto"]["class"], "DemoListGqlRequest")
        self.assertEqual(len(r["call_sites"]), 3)
        self.assertTrue(any("shared document: 3" in w for w in r["warnings"]))
        self.assertTrue(any("unusedExtra" in i for i in r["info"]))

    def test_dto_mismatch_undeclared_and_condition_lint(self):
        schema, _ = cv.load_schema("dev")
        r = cv.check_document(str(DOCS / "demo-mismatch.graphql"), str(DEMO), None, schema)
        errs = "\n".join(r["errors"])
        self.assertIn("$undeclared used but not declared", errs)
        self.assertIn("$parentId (BigInt!) has no DTO field", errs)
        self.assertIn("$requestIds ([RecordId!]) has no DTO field but DTO has requestId", errs)
        self.assertTrue(any("use condition: { refRequestsInRecordId" in w for w in r["warnings"]), r["warnings"])

    def test_lint_without_schema_is_unverified(self):
        r = cv.check_document(str(DOCS / "demo-list.graphql"), str(DEMO), None, None)
        self.assertEqual(r["errors"], [])
        self.assertTrue(any("unverified" in w for w in r["warnings"]))

    def test_mutation_flagged_no_call_sites(self):
        schema, _ = cv.load_schema("dev")
        r = cv.check_document(str(DOCS / "demo-create.graphql"), str(DEMO), None, schema)
        self.assertEqual(r["errors"], [])
        self.assertTrue(any(i.startswith("mutation operation DemoCreate") for i in r["info"]))
        self.assertTrue(any("no Java call site" in i for i in r["info"]))

    def test_explicit_dto_inner_class(self):
        dto = str(DEMO / "src/main/java/com/demo/dto/graphql/DemoWriteDTO.java") + ":MismatchRequest"
        r = cv.check_document(str(DOCS / "demo-mismatch.graphql"), str(DEMO), dto, None)
        self.assertEqual(r["dto"]["fields"], {"requestId": "List<Long>"})

    def test_document_name_collision(self):
        root = APP / "backend/services/collide"
        r = cv.check_document(str(root / "src/main/resources/graphql-documents/same.graphql"), str(root))
        self.assertTrue(any("document-name collision" in e for e in r["errors"]))


class MainTest(unittest.TestCase):
    def setUp(self):
        self.stub = zmstub.use(zmstub.make_stub(cfg={"app_repo": str(APP)}, ledger=LEDGER), cv)

    def test_single_doc_exit_codes(self):
        code, out = run([str(DOCS / "demo-list.graphql"), "--schema-env", "dev"])
        self.assertEqual(code, 1)
        self.assertIn("ERROR $ids", out)
        code, _ = run([str(DOCS / "demo-create.graphql"), "--schema-env", "dev"])
        self.assertEqual(code, 0)
        self.assertEqual(self.stub.events[-1]["tool"], "check_variables")

    def test_service_mode_json(self):
        code, out = run(["--service", "demo", "--json", "--schema-env", "dev"])
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertEqual(len(data["results"]), 3)

    def test_missing_schema_cache_is_noted(self):
        code, out = run([str(DOCS / "demo-create.graphql"), "--schema-env", "stage"])
        self.assertEqual(code, 0)
        self.assertIn("no schema cache", out)

    def test_usage_errors(self):
        self.assertEqual(run([])[0], 2)
        self.assertEqual(run(["/no/such.graphql"])[0], 2)
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
            cv.main(["--help"])
        self.assertEqual(cm.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
