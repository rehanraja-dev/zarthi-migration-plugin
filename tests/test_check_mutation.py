"""Level 1 static mutation validation (check_mutation.py). No network, no DB."""
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures" / "scripts"))
import zmstub  # noqa: E402

cv, cm = zmstub.load("check_variables", "check_mutation")


def T(kind, name=None, of=None):
    t = {"kind": kind, "name": name}
    if of is not None:
        t["ofType"] = of
    return t


def NN(t):
    return T("NON_NULL", of=t)


SC = lambda n: T("SCALAR", n)  # noqa: E731
OBJ = lambda n: T("OBJECT", n)  # noqa: E731
INP = lambda n: T("INPUT_OBJECT", n)  # noqa: E731


def field(name, type_, args=()):
    return {"name": name, "type": type_, "args": [{"name": a, "type": t, "defaultValue": None} for a, t in args]}


def inp(name, type_, default=None):
    return {"name": name, "type": type_, "defaultValue": default}


RAW = {"__schema": {"queryType": {"name": "Query"}, "mutationType": {"name": "Mutation"}, "subscriptionType": None,
                    "types": [
    {"kind": "OBJECT", "name": "Query", "fields": [field("actionableByInRecordId", OBJ("Actionable"),
                                                         [("inRecordId", NN(SC("BigInt")))])]},
    {"kind": "OBJECT", "name": "Mutation", "fields": [
        field("updateActionable", OBJ("UpdateActionablePayload"), [("input", NN(INP("UpdateActionableInput")))]),
        field("deleteMultipleRequestsToData", SC("Boolean"), [("keys", NN(T("LIST", of=NN(SC("JSON")))))]),
        field("appFnCloseActionable", OBJ("AppFnCloseActionablePayload"),
              [("input", NN(INP("AppFnCloseActionableInput")))]),
        field("runRequestsAclRefresh", OBJ("RunRequestsAclRefreshPayload"),
              [("input", NN(INP("RunRequestsAclRefreshInput")))]),
        field("zmZarthiV2CleanupRequestsToData", OBJ("RunRequestsAclRefreshPayload"),
              [("input", NN(INP("RunRequestsAclRefreshInput")))])]},
    {"kind": "INPUT_OBJECT", "name": "UpdateActionableInput", "inputFields": [
        inp("clientMutationId", SC("String")), inp("inRecordId", NN(SC("BigInt"))),
        inp("actionablePatch", NN(INP("ActionablePatch")))]},
    {"kind": "INPUT_OBJECT", "name": "ActionablePatch", "inputFields": [
        inp("actionableStatus", SC("Dropdown")), inp("actionableName", SC("SingleLineText"))]},
    {"kind": "INPUT_OBJECT", "name": "AppFnCloseActionableInput", "inputFields": [
        inp("clientMutationId", SC("String")), inp("pActionableId", NN(SC("BigInt"))),
        inp("pReason", SC("String")), inp("pForce", NN(SC("Boolean")), default="false")]},
    {"kind": "INPUT_OBJECT", "name": "RunRequestsAclRefreshInput", "inputFields": [inp("clientMutationId", SC("String"))]},
    {"kind": "OBJECT", "name": "UpdateActionablePayload", "fields": [
        field("clientMutationId", SC("String")), field("actionable", OBJ("Actionable")), field("query", OBJ("Query"))]},
    {"kind": "OBJECT", "name": "AppFnCloseActionablePayload", "fields": [
        field("clientMutationId", SC("String")), field("boolean", SC("Boolean")), field("query", OBJ("Query"))]},
    {"kind": "OBJECT", "name": "RunRequestsAclRefreshPayload", "fields": [
        field("clientMutationId", SC("String")), field("query", OBJ("Query"))]},
    {"kind": "OBJECT", "name": "Actionable", "fields": [
        field("inRecordId", SC("BigInt")), field("actionableStatus", SC("Dropdown")),
        field("actionableName", SC("SingleLineText"))]},
    {"kind": "SCALAR", "name": "BigInt"}, {"kind": "SCALAR", "name": "String"}, {"kind": "SCALAR", "name": "Boolean"},
    {"kind": "SCALAR", "name": "Dropdown"}, {"kind": "SCALAR", "name": "SingleLineText"}]}}

SCHEMA, INDEX = cv.Schema(RAW), cm.RawIndex(RAW)

REQ_DTO = """package x;
public class UpdateActionableGqlRequest {
    private UpdateInput input;
    public static class UpdateInput {
        private String inRecordId;
        private Patch actionablePatch;
    }
    public static class Patch { private String actionableStatus; }
}
"""
RESP_DTO = """package x;
public class UpdateActionableGqlResponse {
    private Payload updateActionable;
    public static class Payload { private ActionableNode actionable; }
    public static class ActionableNode { private Long inRecordId; private String actionableStatus; }
}
"""


class CheckMutationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def write(self, name, text):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as fh:
            fh.write(text)
        return p

    def java(self, text):
        name = re.search(r"public class (\w+)", text).group(1)
        return self.write(name + ".java", text)

    def run_check(self, doc, dto=None, resp=None, schema=True, cfg=None):
        d = self.write("doc.graphql", doc)
        return cm.check(d, SCHEMA if schema else None, INDEX if schema else None, cfg or {},
                        self.java(dto) if dto else None, self.java(resp) if resp else None)

    VALID = """mutation UpdateActionableStatus($input: UpdateActionableInput!) {
  updateActionable(input: $input) { actionable { inRecordId actionableStatus } }
}"""

    def test_valid_mutation_with_request_and_response_dto(self):
        r = self.run_check(self.VALID, REQ_DTO, RESP_DTO)
        self.assertEqual(r["errors"], [], r)
        self.assertEqual(r["mutation"]["root_fields"], ["updateActionable"])

    def test_scalar_result_requires_no_selection_set(self):
        doc = "mutation Remove($keys: [JSON!]!) { deleteMultipleRequestsToData(keys: $keys) }"
        self.assertEqual(self.run_check(doc)["errors"], [])
        bad = doc.replace("keys: $keys)", "keys: $keys) { id }")
        self.assertTrue(any("scalar or enum" in e for e in self.run_check(bad)["errors"]))

    def test_malformed_mutation(self):
        r = self.run_check("mutation Broken($input: UpdateActionableInput!) { updateActionable(input: $input) { ")
        self.assertTrue(any(e.startswith("parse:") for e in r["errors"]), r["errors"])

    def test_incorrect_variable_type(self):
        doc = """mutation Close($id: String!) {
  appFnCloseActionable(input: {pActionableId: $id}) { boolean }
}"""
        r = self.run_check(doc)
        self.assertTrue(any("$id" in e and "BigInt" in e for e in r["errors"]), r["errors"])

    def test_missing_required_variable_and_input_field(self):
        # required input field pActionableId not provided; pForce has a default so it is optional
        doc = """mutation Close($reason: String) {
  appFnCloseActionable(input: {pReason: $reason}) { boolean }
}"""
        r = self.run_check(doc)
        self.assertTrue(any("required input field pActionableId missing" in e for e in r["errors"]), r["errors"])
        self.assertFalse(any("pForce" in e for e in r["errors"]))
        # a non-null variable with no DTO field is never sent (reused check_variables rule)
        doc2 = """mutation Close($id: BigInt!) { appFnCloseActionable(input: {pActionableId: $id}) { boolean } }"""
        dto = "package x;\npublic class CloseReq { private String other; }\n"
        r2 = self.run_check(doc2, dto)
        self.assertTrue(any("$id" in e and "never sent" in e for e in r2["errors"]), r2["errors"])

    def test_input_dto_unknown_and_missing_fields(self):
        dto = REQ_DTO.replace("private Patch actionablePatch;", "private String bogus;")
        r = self.run_check(self.VALID, dto)
        self.assertTrue(any("required input field actionablePatch missing" in e for e in r["errors"]), r["errors"])
        self.assertTrue(any("bogus is not an input field" in e for e in r["errors"]), r["errors"])

    def test_invalid_response_mapping(self):
        bad = RESP_DTO.replace("private ActionableNode actionable;", "private ActionableNode updatedActionable;")
        r = self.run_check(self.VALID, REQ_DTO, bad)
        self.assertTrue(any("actionable is selected but Payload has no field actionable" in e
                            for e in r["errors"]), r["errors"])

    def test_multiple_result_fields(self):
        doc = """mutation TwoSteps($a: UpdateActionableInput!, $b: AppFnCloseActionableInput!) {
  updateActionable(input: $a) { actionable { inRecordId } }
  appFnCloseActionable(input: $b) { boolean }
}"""
        r = self.run_check(doc)
        self.assertEqual(r["errors"], [], r["errors"])
        self.assertTrue(any("2 root mutation fields" in w and "ASSUMPTION" in w for w in r["warnings"]))

    def test_empty_result(self):
        r = self.run_check("mutation Refresh { runRequestsAclRefresh(input: {}) }")
        self.assertTrue(any("payload needs a selection set" in e for e in r["errors"]), r["errors"])
        r2 = self.run_check("mutation Refresh { runRequestsAclRefresh(input: {}) { clientMutationId } }")
        self.assertTrue(any("selects no data field" in w for w in r2["warnings"]), r2["warnings"])

    def test_unknown_root_field_and_denylist(self):
        r = self.run_check("mutation X { doesNotExist(input: {}) { clientMutationId } }")
        self.assertTrue(any("not a field of Mutation" in e for e in r["errors"]))
        r2 = self.run_check("mutation Clean { zmZarthiV2CleanupRequestsToData(input: {}) { clientMutationId } }")
        self.assertTrue(any("denylist" in e for e in r2["errors"]), r2["errors"])

    def test_nullability_warning(self):
        doc = """mutation Close($id: BigInt!) { appFnCloseActionable(input: {pActionableId: $id}) { boolean } }"""
        dto = "package x;\npublic class CloseReq { private Long id; }\n"
        r = self.run_check(doc, dto)
        self.assertTrue(any("$id is BigInt!" in w for w in r["warnings"]), r["warnings"])

    def test_without_schema_only_static_checks(self):
        r = self.run_check(self.VALID, schema=False)
        self.assertTrue(any("no schema cache" in w for w in r["warnings"]))
        self.assertEqual(r["errors"], [])

    def test_query_response_mapping_also_checked(self):
        doc = "query One($id: BigInt!) { actionableByInRecordId(inRecordId: $id) { inRecordId actionableName } }"
        resp = ("package x;\npublic class OneResp { private Node actionableByInRecordId;\n"
                "  public static class Node { private Long inRecordId; } }\n")
        r = self.run_check(doc, resp=resp)
        self.assertTrue(any("actionableName is selected" in e for e in r["errors"]), r["errors"])


if __name__ == "__main__":
    unittest.main()
