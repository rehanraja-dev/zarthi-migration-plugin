"""v0.5.0 function classification: legacy vs function-backed vs migrated (fixture repo, local git only).

  app_legacy_fn       orders repository native query (raw-sql)            -> legacy
  app_fb_step         document orders-fb-step calls appFbStep (aliased,    -> function-backed
                      plus an `extend type Mutation` declaration)
  app_mixed_fn        raw-sql path + document calling appMixedFn          -> partial (logic still in DB)
  app_reimpl_step     no reference left; the service now uses CRUD         -> not-referenced (start: ask)
                      documents createOrderStep / orderStepById
  orders-table-schema root field cdsTableSchema (not CRUD, no app prefix) -> migrated (never downgraded
                                                                             without evidence)
"""
import contextlib
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "plugins", "zarthi-migration", "scripts"))
import inventory  # noqa: E402
import trace_callers as tc  # noqa: E402

O = "backend/services/orders/src/main/java/com/zarthi/orders/"
DOCS = "backend/services/orders/src/main/resources/graphql-documents/"
ROUTES = [("orderLegacyV001Post", "PATH_ORDER_LEGACY", "/orders/legacy/v0.0.1"),
          ("orderStepCompleteV001Post", "PATH_ORDER_STEP_COMPLETE", "/orders/step/complete/v0.0.1"),
          ("orderStepCreateV001Post", "PATH_ORDER_STEP_CREATE", "/orders/step/create/v0.0.1"),
          ("orderMixedV001Post", "PATH_ORDER_MIXED", "/orders/mixed/v0.0.1"),
          ("orderTableSchemaV001Post", "PATH_ORDER_TABLE_SCHEMA", "/orders/table-schema/v0.0.1")]
API = "package x;\npublic interface OrderV1Api {\n" + "".join(
    '    String %s = "%s";\n' % (c, p) for _, c, p in ROUTES) + "".join(
    "    @RequestMapping(\n        method = RequestMethod.POST,\n        value = OrderV1Api.%s\n    )\n"
    "    default ResponseEntity<Object> %s(\n        Long id\n    ) {\n        return null;\n    }\n" % (c, m)
    for m, c, _ in ROUTES) + "}\n"

FILES = {
    "backend/shared/orders-common/src/main/java/com/zarthi/orders/dto/api/OrderV1Api.java": API,
    O + "repository/OrderStepRepository.java": """package x;
public interface OrderStepRepository {
    @Query(value = "SELECT * FROM app_legacy_fn(:id)", nativeQuery = true)
    Object legacyFn(@Param("id") Long id);
    @Query(value = "SELECT * FROM app_mixed_fn(:id)", nativeQuery = true)
    Object mixedLegacy(@Param("id") Long id);
}
""",
    O + "service/OrderLegacyService.java": """package x;
public class OrderLegacyService {
    private OrderStepRepository orderStepRepository;
    public Object runLegacy(Long id) {
        return orderStepRepository.legacyFn(id);
    }
    public Object runMixedLegacy(Long id) {
        return orderStepRepository.mixedLegacy(id);
    }
}
""",
    O + "service/OrderGraphqlService.java": """package x;
public class OrderGraphqlService {
    private static final String DOC_FB = "orders-fb-step";
    public Object completeStep(Long id) {
        return postgraphileClientService.executeQueryByDocumentName(DOC_FB, id, Object.class, null, null);
    }
    public Object createStep(Long id) {
        postgraphileClientService.executeQueryByDocumentName("orders-step-create", id, Object.class, null, null);
        return postgraphileClientService.executeQueryByDocumentName("orders-step-by-id", id, Object.class, null, null);
    }
    public Object mixedNew(Long id) {
        return postgraphileClientService.executeQueryByDocumentName("orders-mixed-new", id, Object.class, null, null);
    }
    public Object tableSchema(Long id) {
        return postgraphileClientService.executeQueryByDocumentName("orders-table-schema", id, Object.class, null, null);
    }
}
""",
    O + "api/OrderV1ApiController.java": """package x;
public class OrderV1ApiController implements OrderV1Api {
    private OrderLegacyService orderLegacyService;
    private OrderGraphqlService orderGraphqlService;
    @Override
    public ResponseEntity<Object> orderLegacyV001Post(Long id) {
        return ResponseEntity.ok(orderLegacyService.runLegacy(id));
    }
    @Override
    public ResponseEntity<Object> orderStepCompleteV001Post(Long id) {
        return ResponseEntity.ok(orderGraphqlService.completeStep(id));
    }
    @Override
    public ResponseEntity<Object> orderStepCreateV001Post(Long id) {
        return ResponseEntity.ok(orderGraphqlService.createStep(id));
    }
    @Override
    public ResponseEntity<Object> orderMixedV001Post(Long id) {
        if (id > 0) {
            return ResponseEntity.ok(orderLegacyService.runMixedLegacy(id));
        }
        return ResponseEntity.ok(orderGraphqlService.mixedNew(id));
    }
    @Override
    public ResponseEntity<Object> orderTableSchemaV001Post(Long id) {
        return ResponseEntity.ok(orderGraphqlService.tableSchema(id));
    }
}
""",
    DOCS + "orders-fb-step.graphql": """# step 1 complete without actionable
mutation OrdersFbStep($pId: BigInt!, $pJson: JSON!) {
    done: appFbStep(input: { pId: $pId, pJson: $pJson }) {
        clientMutationId
        result { step1Id actionableId }
    }
}

extend type Mutation {
    appFbStep(input: AppFbStepInput!): AppFbStepPayload
}

input AppFbStepInput {
    pId: BigInt!
    pJson: JSON!
}
""",
    DOCS + "orders-step-create.graphql":
        "mutation OrdersStepCreate($input: CreateOrderStepInput!) {\n"
        "    createOrderStep(input: $input) { orderStep { id status } }\n}\n",
    DOCS + "orders-step-by-id.graphql":
        "query OrdersStepById($id: BigInt!) {\n    orderStepById(id: $id) { id status }\n    __typename\n}\n",
    DOCS + "orders-mixed-new.graphql":
        "mutation OrdersMixedNew($input: AppMixedFnInput!) {\n"
        "    appMixedFn(input: $input) { clientMutationId }\n}\n",
    DOCS + "orders-table-schema.graphql":
        'query OrdersTableSchema {\n    cdsTableSchema(name: "orders") { nodes { column } }\n}\n',
}


class FunctionBackedTrace(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="zmig-fb-")
        self.repo = os.path.join(self.tmp, "zarthi-app")
        for rel, text in FILES.items():
            p = os.path.join(self.repo, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(text)
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        subprocess.run(["git", "-C", self.repo, "init", "-q"], check=True, env=env)
        self.data = os.path.join(self.tmp, "data")
        os.makedirs(self.data)
        self.write_cfg({})
        self._env = mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_DATA": self.data, "HOME": self.tmp})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_cfg(self, extra):
        with open(os.path.join(self.data, "config.json"), "w") as f:
            json.dump(dict({"app_repo": self.repo}, **extra), f)

    def trace(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = tc.main(list(argv) + ["--json"])
        return rc, json.loads(out.getvalue())

    # ------------------------------------------------------------- the three required cases
    def test_legacy_database_mechanism(self):
        rc, res = self.trace("--function", "app_legacy_fn")
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["status"], "legacy")
        self.assertEqual(res["start_allowed"], "yes")
        self.assertEqual([p["status"] for p in res["paths"]], ["legacy"])
        self.assertEqual(res["paths"][0]["mechanism"], "raw-sql")
        self.assertEqual(res["function_backed_paths"], [])
        self.assertTrue(res["logic_in_database"])

    def test_postgraphile_function_mutation_is_function_backed_not_migrated(self):
        rc, res = self.trace("--function", "app_fb_step")
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["status"], "function-backed")
        self.assertNotEqual(res["status"], "migrated")
        self.assertEqual(res["start_allowed"], "yes")           # start --function may initialise it
        self.assertTrue(res["logic_in_database"])
        p = res["paths"][0]
        self.assertEqual((p["mechanism"], p["status"]), ("postgraphile", "function-backed"))
        self.assertEqual(p["function_fields"], ["appFbStep"])  # alias `done:` resolved
        self.assertEqual(p["function_confidence"], "exact")
        self.assertEqual(p["entry"]["kind"], "rest-endpoint")
        self.assertEqual(res["function_backed_paths"], [p["id"]])

    def test_function_reimplemented_with_java_and_crud_documents(self):
        # the function itself has no reference left: never reported as migrated or legacy, and never assumed
        rc, res = self.trace("--function", "app_reimpl_step")
        self.assertEqual(rc, 1)
        self.assertEqual(res["status"], "not-referenced")
        self.assertEqual(res["start_allowed"], "ask")
        self.assertTrue(any("reimplemented" in m for m in res["missing_evidence"]))
        # the replacement documents use CRUD root fields only: migrated, start refused
        for doc in ("orders-step-create", "orders-step-by-id"):
            rc, res = self.trace("--document", doc)
            self.assertEqual(rc, 0, res)
            self.assertEqual(res["status"], "migrated", doc)
            self.assertEqual(res["start_allowed"], "no")
            self.assertFalse(res["paths"][0]["function_backed"])
            self.assertFalse(res["logic_in_database"])
        rc, res = self.trace("--gql-field", "createOrderStep")
        self.assertEqual(res["status"], "migrated")

    # ------------------------------------------------------------- mixes and non-downgrade
    def test_legacy_plus_function_backed_is_partial_and_startable(self):
        rc, res = self.trace("--function", "app_mixed_fn")
        self.assertEqual(rc, 0, res)
        self.assertEqual(sorted(p["status"] for p in res["paths"]), ["function-backed", "legacy"])
        self.assertEqual(res["status"], "partial")
        self.assertEqual(res["start_allowed"], "yes")
        self.assertTrue(res["logic_in_database"])
        self.assertEqual(res["overall_entry"], "rest-endpoint")  # both paths share one controller method

    def test_document_and_field_starts_detect_function_fields_heuristically(self):
        rc, res = self.trace("--document", "orders-fb-step")
        self.assertEqual(res["status"], "function-backed")
        self.assertEqual(res["paths"][0]["function_confidence"], "heuristic")  # app* naming convention
        rc, res = self.trace("--gql-field", "appFbStep")
        self.assertEqual(res["status"], "function-backed")

    def test_unclassified_root_field_is_not_downgraded(self):
        rc, res = self.trace("--document", "orders-table-schema")
        self.assertEqual(res["status"], "migrated")
        self.assertEqual(res["paths"][0]["function_fields"], [])
        # with evidence (a configured pattern) the same document becomes function-backed
        self.write_cfg({"function_field_patterns": ["^cds[A-Z]"]})
        rc, res = self.trace("--document", "orders-table-schema")
        self.assertEqual(res["status"], "function-backed")

    def test_crud_names_never_match_function_patterns(self):
        tracer = tc.Tracer(tc.Repo(self.repo), function_field_patterns=[r"^app", r"^all", r"^create"])
        for f in ("allAppSteps", "createAppStep", "updateAppStepById", "appStepById", "deleteAppStep"):
            self.assertEqual(tracer.field_kind(f), ("data", None), f)
        self.assertEqual(tracer.field_kind("appFbStep"), ("function", "heuristic"))
        tracer.start_function_field = "appFbStep"
        self.assertEqual(tracer.field_kind("appFbStep"), ("function", "exact"))

    def test_root_fields_parser(self):
        self.assertEqual(tc.root_fields(FILES[DOCS + "orders-fb-step.graphql"]), ["appFbStep"])
        doc = ('query Q($a: Int = 1) {\n  x: allOrders(condition: {id: $a}) { nodes { id } }\n'
               '  orderById(id: 1) @include(if: true) { id }\n  ... on Query { node(id: "q") { id } }\n'
               '  __typename\n}\n# appIgnored(\n')
        self.assertEqual(tc.root_fields(doc), ["allOrders", "orderById"])
        self.assertEqual(tc.root_fields("{ appA { x } appB }"), ["appA", "appB"])

    def test_start_decision(self):
        self.assertEqual([tc.start_decision(s) for s in ("legacy", "partial", "function-backed", "migrated",
                                                         "not-referenced", "unknown")],
                         ["yes", "yes", "yes", "no", "ask", "ask"])

    def test_inventory_function_backlog_shows_status_and_start(self):
        # other test files import inventory with a stub zmlib (zmstub); use the real one here
        real = importlib.import_module("zmlib")
        p = mock.patch.object(inventory, "zmlib", real)
        p.start()
        self.addCleanup(p.stop)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = inventory.main(["--function", "app_legacy_fn", "--function", "app_fb_step", "--function",
                                 "app_reimpl_step", "--json"])
        self.assertEqual(rc, 0, out.getvalue())
        rows = {r["function"]: r for r in json.loads(out.getvalue())["functions"]}
        self.assertEqual((rows["app_legacy_fn"]["status"], rows["app_legacy_fn"]["start"]), ("legacy", "yes"))
        self.assertEqual((rows["app_fb_step"]["status"], rows["app_fb_step"]["start"]), ("function-backed", "yes"))
        self.assertEqual((rows["app_reimpl_step"]["status"], rows["app_reimpl_step"]["start"]),
                         ("not-referenced", "ask"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            inventory.main(["--function", "app_fb_step"])
        self.assertIn("function-backed = called through a PostGraphile function field", out.getvalue())


if __name__ == "__main__":
    unittest.main()
