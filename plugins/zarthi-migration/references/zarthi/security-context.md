# Security context

## RLS by app trusted key
- RLS keys on `app.CURRENT_APP_ID`, the app trusted key (sent as `x-app-id`; `sql_readonly.py`
  sets it with `set_config` for SQL baselines).
- Each table has a scope for a key: **1** all rows · **2** any valid user · **3** per-row lists.
- The default objectives key has scope 1 on core tables.
- Views owned by `admin` skip RLS (non-forced tables). `users` is FORCE RLS.
- Each service has its own `<service>.app.id` property (e.g. `objectives.app.id`,
  `@Value("${objectives.app.id:}")` in RequestModuleGraphqlService.java:427). The key value is a
  secret: never read the yaml directly, never print it. `config_get.py yaml <service> <key>` redacts.

## Which appId to pass
`UserContextWebClientFilter`
(`backend/shared/spring-services-core/src/main/java/com/zarthi/core/config/UserContextWebClientFilter.java`)
adds the caller's `X-App-Id` to every WebClient call. Passing an appId as well duplicates `x-app-id`
→ RLS returns **0 rows**.
- Caller sent `X-App-Id` → pass `appId = null`.
- Caller did not → pass the service key.
Check what the target class already does (objectives passes `objectiveAppId`); a difference between
the class convention and this rule goes into the feasibility report, not a silent change.

## User headers
- `x-user-id` = caller's user uuid (`PostgraphileHelper.getUserUuidId`, empty string when absent).
- No `x-user-id` → the client sends `x-skip-permission: true`.
- Scope 2/3 tables return different rows per user: replay with a realistic user uuid
  (`dev_user_uuid` in config) and also with none if legacy allows that call.

Observed: `PostgraphileHelper.executeGraphQl` logs `appId` at INFO (PostgraphileHelper.java:27).
It is shared-client code (tier 3): do not edit it in an endpoint migration, never add similar
logs, and mention it as an open item if the endpoint passes the key through the helper.

## Node permissions
PostGraphile does **not** enforce node (column) permissions. If legacy hid columns per role in
Java, keep that Java code.

## Error semantics
- The client throws `BusinessException` on GraphQL errors (`!response.isValid()`) and returns
  `null` on empty data.
- Partial data with errors can count as success → null-check ids before using them.

## Headers that pass through
`X-Cache` and `X-Subscription-ID` pass through. PostGraphile has a Redis query cache with CDC/Kafka
invalidation: never build your own cache.

## For the feasibility report
- Tables read/written, scope of the service key on each (VERIFIED by approved `db_read`, else ASSUMPTION).
- appId decision (null vs key) with source.
- Behaviour with and without `x-user-id`.
- Views replaced by base tables (RLS changes; `../patterns/view-replacement.md`).
