# Services and repo map

State on `origin/production-baseline`, 2026-12-07.

## Done (0 database-service calls)
authentication, aws-s3, cds, chat, opportunity, orders, timesheet, users, website.

## In scope
| service | style | remaining legacy |
|---|---|---|
| objectives | parallel `*GraphqlService` + controller switch | ~32 controller routes to legacy `requestModuleService` + `requestModuleFilterService` (partial) |
| requests | in-place | 4 `getDatabaseServiceUrl` calls in `RequestModuleV1ApiService` |
| excel-service | in-place (config) | 2 |
| orders, cds | in-place (config) | no database-service calls left; units here start from a DB function |

Excluded: microsoft-teams-integration, zoho-desk-integration, kafka-service.
Backlog comes from controller routing (`inventory.py`), not raw call counts: migrated endpoints keep
their legacy methods. `inventory.py` also marks endpoints `in-progress` on task branches and open
PRs: never start one that is in progress elsewhere.

## Paths (objectives)
- Controller: `backend/services/objectives/src/main/java/com/zarthi/objectives/api/RequestsModuleV1ApiController.java`
- GraphQL services: `.../objectives/service/RequestModuleGraphqlService.java`, `RequestModuleActionableGraphqlService.java`
- GraphQL DTOs: `.../objectives/dto/graphql/` (e.g. `ActiveChildrenListGqlRequest.java`)
- Documents: `backend/services/objectives/src/main/resources/graphql-documents/*.graphql`

## Contract (tier 2, `contract_edit`)
- OpenAPI `backend/shared/**/*-apis.yml`.
- Generated interfaces committed as source, `@Generated` by openapi-generator, e.g.
  `backend/shared/objectives-frontend-common/src/main/java/com/zarthi/objectivesfrontendcommon/dto/api/RequestsModuleV1Api.java`.
- `dto/model/*`. Controllers `implements` the interface and `@Override` each method.
A migration never changes the contract.

## Shared client (tier 3, `shared_client_edit`)
- `backend/shared/postgraphile-client-common/`: `PostgraphileClientService` (`executeQueryByDocumentName`,
  `executeRawQuery`), `PostgraphileHelper.executeGraphQl`, `ExecutableOnlyDocumentSource` (strips
  schema type definitions from documents).
- `backend/shared/spring-services-core/`: `GenericWebClientService`, `UserContextWebClientFilter`.

## Schema
- `postgraphile-v5/schema.graphql` is stale (July). Introspect the live schema per env.
- Filter plugins `BigIntFilterPlugin`, `CastFilterTypesToTextPlugin` cast id columns to text.
- `GenericNestedMutationsPlugin`: nested writes, one transaction per mutation request.

## Build and test
- `run_tests.sh <service> [-Dtest=Pattern] [--online]` from `<app_repo>/backend`, offline by default,
  with a dead `POSTGRAPHILE_API_URL` so tests cannot reach dev.
- GraphQL codegen plugin is commented out in poms: DTOs are hand-written Lombok classes.

## Branches
- Base: `origin/production-baseline` (config `base_ref`).
- Personal branch `<task-branch>--<name>` (pattern `^modernization/task-[0-9]+/.+--[a-z0-9-]+$`),
  PR into the task branch. `git_safe.sh branch-check` verifies.
