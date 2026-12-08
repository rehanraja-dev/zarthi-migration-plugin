# Adapter rule

Goal: downstream legacy code runs unchanged, so legacy behaviour (including quirks) survives.

## Rule
Replace each database-service call with a **private method that returns the same legacy DTO**:
- Build the GraphQL request DTO from the same inputs legacy sent.
- Execute the document (client or helper form, as the class already does).
- Map the GraphQL response into the legacy response DTO, field by field, with legacy types.
- On GraphQL `BusinessException` (the client throws it when `!response.isValid()`): return an
  **empty legacy DTO**, because legacy got an error body decoded into the DTO with unknown fields
  ignored, i.e. a DTO with null fields.
- On empty data the client returns `null`: map it as legacy would see an empty body.
- Transport errors (timeouts, connection refused) **propagate**, as in legacy.
- Null-check ids in partial data: data with errors can still count as success.

Everything after the call (null handling, NPEs on null page fields, status codes, sorting, paging
in Java) is copied unchanged from legacy.

## Shape
```java
// Replaces: genericWebClientService.post(getDatabaseServiceUrl() + "/<legacy path>", req, LegacyPage.class)
private LegacyPage fetchLegacyPage(LegacyReq req) {
    XyzGqlRequest gqlReq = XyzGqlRequest.builder().ownerId(req.getOwnerId()).build();
    try {
        XyzGqlResponse resp = PostgraphileHelper.executeGraphQl(
                postgraphileClientService, requestInterceptorService, appIdFor(), DOC_XYZ, gqlReq, XyzGqlResponse.class);
        return toLegacyPage(resp);          // null resp -> what legacy saw on empty body
    } catch (BusinessException e) {
        return new LegacyPage();            // legacy: error body -> DTO with null fields -> 200
    }
}
```
`appIdFor()` is a placeholder: follow `zarthi/security-context.md` for the appId value.
ASSUMPTION: the exact empty/null mapping per endpoint is confirmed by the behavior sheet, not this sketch.

## Do not
- Do not "fix" the NPE→500 or 200-with-nulls behaviour; reproduce it.
- Do not throw a new exception type where legacy returned a DTO.
- Do not merge two legacy calls into one document if legacy behaviour depends on one failing
  independently of the other (partial results). Merging is a deviation.
- Do not change downstream method signatures to accept GraphQL DTOs.

## Tests
Unit tests per adapter: success mapping, `BusinessException` → empty DTO, null data, transport
error propagates. These prove wiring only; parity comes from replay.
