---
name: implement
description: Implement an approved Zarthi endpoint migration at phase mapped. Documents, Lombok DTOs, GraphqlService or in-place adapter methods, controller switch, tests, then check_variables and audit_diff.
---

# implement

Precondition: phase `mapped`, scope applied (`ledger.py status --json` shows the allowlist); write
units with a REST path in scope need either a captured legacy endpoint baseline for each
scenario or a recorded lead waiver. Script
form and drafts dir as in `migrate`. Work only inside the allowlist. A guard "ask" for a path
outside it means: stop, propose a scope change (`ledger.py propose-scope`), wait for the grant.

Read first: `${CLAUDE_PLUGIN_ROOT}/references/patterns/in-place-vs-parallel.md`,
`references/patterns/adapter-rule.md`, `references/zarthi/security-context.md`. Load
`state-variant-documents.md`, `dynamic-tables.md`, `nested-writes.md`, `view-replacement.md`
only when the feasibility report uses them. Large classes: Grep for the method, then Read with
offset/limit ≤ 150 lines. Edit with exact `old_string`; never rewrite a service class with Write.

## 1. Documents
- One operation per file: `backend/services/<svc>/src/main/resources/graphql-documents/<name>.graphql`.
  File name (without `.graphql`) = the `DOC_` constant value. Operation name: PascalCase of the
  same words.
- Never edit or rename a document with >1 Java call site; add a new document.
- One document per state variant; Java chooses the document with legacy's condition, in legacy's order.
- Id columns: `condition:` over `filter:` where the Condition type has the field.
- Select only fields legacy uses. Types from the live introspection, not the committed schema.
- No `mutation` in a read document. Writes: follow the write-path decisions in the feasibility report.
- Mutation documents (only fields listed in the manifest's `mutation_fields`): one mutation
  operation per document; V5 shape `field(input: $input) { <payload fields> }` with input and payload
  names taken from introspection (`<Fn>Input`, `<Fn>Payload`); select every payload value legacy read
  afterwards; one document per write step when legacy steps are separate (record atomicity in the
  feasibility report).

## 2. DTOs
- Hand-written Lombok classes in `<svc>/src/main/java/.../dto/graphql/<feature>/`:
  `@Data @Builder @NoArgsConstructor @AllArgsConstructor` (example:
  `backend/services/objectives/src/main/java/com/zarthi/objectives/dto/graphql/ActiveChildrenListGqlRequest.java`).
- Request DTO field names = document variable names (or `@JsonProperty`). Java types match how the
  server renders the scalar (pitfall: `Long priceInInr` vs a string-rendered value).
- Response DTO mirrors the selection set (`allX { nodes { ... } }`), nested static classes allowed.
- No `Map` request or response DTOs, except dynamic tables (`executeRawQuery` + `DynamicGraphQLParserService`).
- Never change legacy or contract DTOs (`dto/api`, `dto/model`).

## 3. Service code
**Parallel (objectives):** add a public method to the `*GraphqlService` with the same parameters and
return type as the legacy method. Add `private static final String DOC_... = "<file name>";`.
Use the existing `@Value("${<svc>.app.id:}")` field. Copy legacy downstream logic unchanged.
Leave the legacy method untouched.

**In-place (requests, excel-service, ...):** replace each database-service call with a private
adapter method returning the same legacy DTO. The rest of the method stays as legacy wrote it.

**Both:**
- Adapter semantics: GraphQL `BusinessException` → empty legacy DTO; `null` data → what legacy saw on
  an empty body; transport errors propagate; null-check ids from partial data.
- Use the client form the class already uses (`executeQueryByDocumentName` or `PostgraphileHelper.executeGraphQl`).
- appId per the feasibility report (`null` when the caller sends `X-App-Id`, else the service key).
- Java filter/sort/paging only where the report says the schema lacks it.
- No new behaviour, no new validation, no cache, no logging of keys or headers.

## 4. Controller (parallel only, `controller_switch: true`)
Change only the call target, e.g. (RequestsModuleV1ApiController.java:84):
`return ResponseEntity.ok(requestModuleGraphqlService.getListOpenRequestForParent(basicQueryRequest));`
Keep annotations and signatures. ≤ 5 changed lines. Never add `ResponseEntity.status`, `HttpStatus.`,
`throw new`, `@ExceptionHandler`, `if (`, `try {`, `catch (`. In-place: controller unchanged.

## 5. Tests (`<svc>/src/test/**`)
Per new method or adapter, with `PostgraphileClientService` mocked:
- success mapping to the legacy DTO, field by field;
- `BusinessException` → empty legacy DTO (or the legacy outcome from the sheet);
- `null` data; transport error propagates;
- variant selection picks the right `DOC_` for each legacy branch;
- controller delegates to the new bean (parallel).
Mutation endpoints add (mandatory, no waiver): request construction (variables sent, nulls for
nullable inputs), payload (de)serialization, GraphQL error and empty/null payload → legacy outcome,
and in multi-step writes a failure at each step (what legacy left behind vs what the new code leaves).
No `@Nested` classes (surefire skips them). These tests prove wiring, not parity.

## 6. Checks (mandatory before finishing)
1. For each new or changed document:
   `check_variables.py <doc.graphql> --dto <RequestDto.java> --schema-env dev --json`.
   No schema cache yet → run without `--schema-env` and record "variable types unchecked" as ASSUMPTION.
   Fix every missing/extra variable and type mismatch. Fix `condition:` lint hits or justify them.
2. `check_variables.py --service <svc>`: no document-name collision; note call-site counts.
2b. Mutation documents (and any document with a response DTO):
   `check_mutation.py <doc> --dto <Req.java> --response-dto <Resp.java> --schema-env dev`. Zero
   errors, then `ledger.py add-evidence --kind static --level VERIFIED --claim "check_mutation clean: <docs>" --source check_mutation.py`.
3. `run_tests.sh <svc> -Dtest=<NewTestClasses>`. Exit 76 → request `net_build`, rerun with `--online`.
4. `audit_diff.py --endpoint <svc>/<slug>`. Must exit 0. Violations: revert the stray change or
   propose scope; never ask for a broader scope just to pass. It also fails on documents and
   `dto/graphql` classes left without a caller, new or orphaned by the change: remove them (put the
   old ones in the scope proposal). Keeping one needs an approved deviation `unused file approved: <path>`.
   Warnings (`unguarded-get`, `no-error-code`, `universal-view`) do not fail it: fix each one or note
   the legacy `file:line` that justifies it, and pass the list to the reviewer.

## 7. Record and advance
- `ledger.py add-evidence --kind check --level VERIFIED --claim "check_variables clean: <docs>" --source "check_variables.py"`
- `ledger.py add-evidence --kind check --level VERIFIED --claim "audit_diff exit 0" --source "audit_diff.py --endpoint <svc>/<slug> @ <HEAD sha>"`
- `ledger.py set-phase implemented`. Next: `validate` skill.
