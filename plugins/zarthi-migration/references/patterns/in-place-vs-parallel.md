# In-place vs parallel style

The style comes from `services.<service>.style` in config and is stored in the manifest.

## Parallel (objectives)
- New code goes into a `*GraphqlService` bean, e.g.
  `backend/services/objectives/src/main/java/com/zarthi/objectives/service/RequestModuleGraphqlService.java`
  (also `RequestModuleActionableGraphqlService.java`). The legacy method in `requestModuleService` /
  `requestModuleActionableService` / `requestModuleFilterService` stays untouched.
- The controller switch is one line: the call target changes from the legacy bean to the GraphQL
  bean. Example (RequestsModuleV1ApiController.java:84):
  `return ResponseEntity.ok(requestModuleGraphqlService.getListOpenRequestForParent(basicQueryRequest));`
- Allowed controller change (guard §4.3): annotations and signature lines unchanged, ≤ 5 changed
  lines, no added `ResponseEntity.status`, `HttpStatus.`, `throw new`, `@ExceptionHandler`, `if (`,
  `try {`, `catch (`. All logic lives in the service.
- App key: `@Value("${objectives.app.id:}") private String objectiveAppId;` (RequestModuleGraphqlService.java:427-428).
- Document names are `private static final String DOC_... = "<file-name-without-.graphql>";`
  constants at the top of the class (e.g. lines 244-272).
- The manifest lists the GraphqlService under `service_classes` with `allowed_methods` and
  `allow_new_methods: true`. Changing an existing method outside the list asks.
- The class is large (5,309 lines): read in slices; never rewrite the file with Write.

## In-place (orders, timesheet, opportunity, requests, excel-service per config)
- The existing service method is rewritten: each database-service call is replaced following the
  adapter rule (`adapter-rule.md`). The controller does not change (`controller_switch: false`).
- The rest of the method body (mapping, validation, error handling) stays as legacy wrote it.
- requests: `RequestModuleV1ApiService` holds the 4 remaining `getDatabaseServiceUrl` calls and the
  only 4 `@Transactional` uses; write paths need `write-paths.md`.

## Client call forms (both styles)
- `postgraphileClientService.executeQueryByDocumentName(DOC, request, Resp.class, appId, userUuid)`
  (`PostgraphileClientService.java`; an overload adds one more trailing argument).
- `PostgraphileHelper.executeGraphQl(postgraphileClientService, requestInterceptorService, appId, DOC, request, Resp.class)`
  (`PostgraphileHelper.java:19`), which derives `x-user-id` via `PostgraphileHelper.getUserUuidId`.
- Use whichever form the target class already uses. website, chat, users use the helper.
- Both live in `backend/shared/postgraphile-client-common/` (shared_client_edit tier: do not edit).

## Choosing
Never switch a service's style inside an endpoint migration. If the config style looks wrong for
the service, stop and ask the user.
