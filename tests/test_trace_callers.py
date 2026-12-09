"""trace_callers.py acceptance scenarios on a fixture repo (local git only, no network/DB).

Function app_close_step(bigint):
  P-legacy: database-service repository native query -> DatabaseStepService -> database route
            -> objectives StepWorkflowService.finishSteps (service-to-service, no REST)
            -> autoClose -> StepEventConsumer.onStep (@KafkaListener)
            -> StepCleanupJob.nightly (@Scheduled)               (shared by two methods)
  P-new:    requests document requests-close-step (appCloseStep mutation) -> RequestStepGraphqlService
            -> RequestStepV1ApiController (REST)                   (partially migrated)
"""
import contextlib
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
import trace_callers as tc  # noqa: E402

D = "backend/services/database/src/main/java/com/zarthi/databaseservice/"
O = "backend/services/objectives/src/main/java/com/zarthi/objectives/"
R = "backend/services/requests/src/main/java/com/zarthi/requests/"
FILES = {
    D + "repository/StepRepository.java": """package x;
public interface StepRepository {
    @Query(value = "SELECT * FROM app_close_step(:stepId)", nativeQuery = true)
    Object closeStep(@Param("stepId") Long stepId);
}
""",
    D + "service/DatabaseStepService.java": """package x;
public class DatabaseStepService {
    private StepRepository stepRepository;
    public Object closeStep(Long id) {
        return stepRepository.closeStep(id);
    }
}
""",
    D + "api/DatabaseStepV1ApiController.java": """package x;
public class DatabaseStepV1ApiController implements DatabaseStepV1Api {
    private DatabaseStepService databaseStepService;
    @Override
    public ResponseEntity<Object> databaseStepCloseV001Post(Long id) {
        return ResponseEntity.ok(databaseStepService.closeStep(id));
    }
}
""",
    "backend/shared/step-database-common/src/main/java/com/zarthi/stepdb/dto/api/DatabaseStepV1Api.java": """package x;
public interface DatabaseStepV1Api {
    String PATH_DATABASE_STEP_CLOSE_V001_POST = "/database/step/close/v0.0.1";
    @RequestMapping(
        method = RequestMethod.POST,
        value = DatabaseStepV1Api.PATH_DATABASE_STEP_CLOSE_V001_POST,
        produces = { "application/json" }
    )
    default ResponseEntity<Object> databaseStepCloseV001Post(
        Long id
    ) {
        return null;
    }
}
""",
    O + "service/StepWorkflowService.java": """package x;
public class StepWorkflowService {
    private GenericWebClientService genericWebClientService;
    public void finishSteps(Long id) {
        String url = ServiceUrls.getDatabaseServiceUrl(DatabaseStepV1Api.PATH_DATABASE_STEP_CLOSE_V001_POST);
        genericWebClientService.post(url, id);
    }
    public void autoClose(Long id) {
        finishSteps(id);
    }
}
""",
    O + "consumer/StepEventConsumer.java": """package x;
public class StepEventConsumer {
    private StepWorkflowService stepWorkflowService;
    @KafkaListener(topics = "steps")
    public void onStep(String msg) {
        stepWorkflowService.autoClose(1L);
    }
}
""",
    O + "service/StepCleanupJob.java": """package x;
public class StepCleanupJob {
    private StepWorkflowService stepWorkflowService;
    @Scheduled(cron = "0 0 * * * *")
    public void nightly() {
        stepWorkflowService.finishSteps(2L);
    }
}
""",
    "backend/services/requests/src/main/resources/graphql-documents/requests-close-step.graphql":
        "mutation RequestsCloseStep($input: AppCloseStepInput!) {\n  appCloseStep(input: $input) { clientMutationId }\n}\n",
    R + "service/RequestStepGraphqlService.java": """package x;
public class RequestStepGraphqlService {
    private static final String DOC_CLOSE_STEP = "requests-close-step";
    public void closeStep(Long id) {
        postgraphileClientService.executeQueryByDocumentName(DOC_CLOSE_STEP, id, Object.class, null, null);
    }
}
""",
    R + "service/RequestStepService.java": """package x;
public class RequestStepService {
    private GenericWebClientService genericWebClientService;
    public void closeStep(Long id) {
        genericWebClientService.post(ServiceUrls.getDatabaseServiceUrl(DatabaseStepV1Api.PATH_DATABASE_STEP_CLOSE_V001_POST), id);
    }
}
""",
    R + "api/RequestStepV1ApiController.java": """package x;
public class RequestStepV1ApiController implements RequestStepV1Api {
    private RequestStepService requestStepService;
    private RequestStepGraphqlService requestStepGraphqlService;
    @Override
    public ResponseEntity<Void> requestStepCloseV001Post(Long id) {
        requestStepGraphqlService.closeStep(id);
        return ResponseEntity.ok().build();
    }
}
""",
    "backend/shared/request-common/src/main/java/com/zarthi/req/dto/api/RequestStepV1Api.java": """package x;
public interface RequestStepV1Api {
    String PATH_REQUEST_STEP_CLOSE_V001_POST = "/request/step/close/v0.0.1";
    @RequestMapping(
        method = RequestMethod.POST,
        value = RequestStepV1Api.PATH_REQUEST_STEP_CLOSE_V001_POST
    )
    default ResponseEntity<Void> requestStepCloseV001Post(
        Long id
    ) {
        return null;
    }
}
""",
}


class TraceCallers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="zmig-trace-")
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
        with open(os.path.join(self.data, "config.json"), "w") as f:
            json.dump({"app_repo": self.repo}, f)
        self._env = mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_DATA": self.data, "HOME": self.tmp})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def trace(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = tc.main(list(argv) + ["--json"])
        return rc, json.loads(out.getvalue())

    def entries(self, res):
        return sorted((p["entry"]["kind"], p["mechanism"]) for p in res["paths"] if not p["possibly_dead"])

    def test_detects_inline_python_and_typescript_graphql_callers(self):
        clients = (("ai/push_bot/workload.py", '"' * 3), ("frontend/src/workload.ts", chr(96)))
        for rel, delimiter in clients:
            p = os.path.join(self.repo, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write("QUERY = " + delimiter + "query Affinity { appWorkAllocationWorkloadAffinity { result } }" + delimiter)
        rc, result = self.trace("--function", "app_work_allocation_workload_affinity")
        self.assertEqual(rc, 0)
        self.assertEqual(result["status"], "function-backed")
        self.assertEqual(len(result["paths"]), 2)
        self.assertTrue(all(path["entry"]["kind"] == "direct-graphql-client" for path in result["paths"]))

    def test_same_named_legacy_method_is_not_a_caller_and_is_possibly_dead(self):
        # the controller calls requestStepGraphqlService.closeStep, not requestStepService.closeStep
        rc, res = self.trace("--function", "app_close_step")
        dead = [p for p in res["paths"] if p["possibly_dead"]]
        self.assertEqual(len(dead), 1, [p["entry"] for p in res["paths"]])
        self.assertEqual(dead[0]["hops"][-1]["class"], "RequestStepService")
        self.assertEqual(res["possibly_dead_paths"], [dead[0]["id"]])
        self.assertTrue(res["partially_migrated"])  # the objectives legacy paths are still live

    def test_function_without_rest_endpoint_called_by_other_service_and_partially_migrated(self):
        rc, res = self.trace("--function", "app_close_step")
        self.assertEqual(rc, 0, res)
        self.assertEqual(self.entries(res), [("event-consumer", "database-service"),
                                             ("rest-endpoint", "postgraphile"),
                                             ("scheduled-job", "database-service")])
        self.assertEqual(res["overall_entry"], "multiple-entry-points")
        self.assertTrue(res["partially_migrated"])                         # scenario 5
        self.assertEqual(res["status"], "partial")
        self.assertEqual(res["services"], ["database", "objectives", "requests"])
        self.assertEqual(res["start"]["documents"], ["requests-close-step"])  # scenario 4
        legacy = [p for p in res["paths"] if p["mechanism"] == "database-service" and not p["possibly_dead"]]
        for p in legacy:                                                    # scenarios 1 and 2
            self.assertEqual(p["services"]["db_access"], "database")
            self.assertEqual(p["services"]["callers"], ["objectives"])
            self.assertIsNone(p["services"]["api"])                         # no REST endpoint on this path
            kinds = [h["kind"] for h in p["hops"]]
            self.assertIn("http-call", kinds)
            self.assertEqual(p["hops"][0]["class"], "StepRepository")
        # scenario 3: finishSteps is shared by two entry points
        shared = [h["method"] for p in legacy for h in p["hops"] if h["method"] == "finishSteps"]
        self.assertEqual(len(shared), 2)

    def test_start_from_graphql_field_and_document(self):
        rc, res = self.trace("--gql-field", "appCloseStep")
        self.assertEqual(rc, 0)
        self.assertTrue(res["partially_migrated"])
        rc, res = self.trace("--document", "requests-close-step")
        self.assertEqual(self.entries(res), [("rest-endpoint", "postgraphile")])
        self.assertEqual(res["paths"][0]["services"]["document_owner"], "requests")

    def test_start_from_service_method(self):
        rc, res = self.trace("--method", "objectives:StepWorkflowService#finishSteps")
        self.assertEqual(rc, 0, res)
        self.assertEqual(sorted(p["entry"]["kind"] for p in res["paths"]), ["event-consumer", "scheduled-job"])

    def test_start_from_endpoint(self):
        rc, res = self.trace("--endpoint", "POST /request/step/close/v0.0.1")
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["paths"][0]["entry"]["kind"], "rest-endpoint")
        self.assertIn("/request/step/close/v0.0.1", res["paths"][0]["entry"]["detail"])

    def test_unreferenced_function_is_unknown_with_missing_evidence(self):
        rc, res = self.trace("--function", "app_nobody_calls_this")
        self.assertEqual(rc, 1)
        self.assertEqual(res["overall_entry"], "unknown")
        self.assertTrue(res["missing_evidence"])

    def test_names(self):
        self.assertEqual(tc.to_camel("app_close_step"), "appCloseStep")
        self.assertEqual(tc.to_snake("appCloseStep"), "app_close_step")


if __name__ == "__main__":
    unittest.main()
