# Legacy quirks (reproduce, never fix)

## Call path
BFF service → `GenericWebClientService`
(`backend/shared/spring-services-core/src/main/java/com/zarthi/core/service/GenericWebClientService.java`)
→ database-service (JPA, `backend/services/database`). URL built from `getDatabaseServiceUrl()`.

## Error handling
- `get`/`post` use `exchangeToMono` and **ignore the HTTP status**.
- database-service error bodies decode into the response DTO with unknown fields ignored. Result:
  - legacy returns **200 with null fields** for many database-service errors;
  - **NPE → 500** where downstream code maps null page fields;
  - **502** where decoding fails.
- A migration must reproduce these outcomes. The adapter rule (`../patterns/adapter-rule.md`)
  does this by returning an empty legacy DTO on GraphQL `BusinessException`.
- Record each quirk in the behavior sheet with `file:line` and the input that triggers it.

## Time and format
- database-service runs with `TimeZone.setDefault(UTC)`. `SimpleDateFormat` output is UTC with the
  JVM default locale. If legacy formatted dates in database-service, the migrated code must format
  in UTC explicitly, not in the BFF's default zone.
- Date strings vs epoch vs ISO: copy the exact legacy output format per field.

## Paging and order
- Legacy paging may happen in JPA (Pageable) or in Java after fetch-all. Copy where it happens,
  page size defaults, zero/one-based page index and total count semantics.
- Unstable legacy order (no ORDER BY, or ties) is legacy behaviour. Do not add a tie-break without
  an approved deviation.

## Kept legacy methods
Migrated endpoints keep legacy methods (parallel style), so raw `getDatabaseServiceUrl` counts
overstate the backlog. Backlog = controller routing (`inventory.py`).

## Checklist for the behavior sheet
- Inputs read (body fields, headers `user-id`, `X-App-Id`, user uuid), defaults applied.
- Each database-service call: path, request DTO, response DTO, what is used from it.
- Each branch and its condition; each error outcome (status + body).
- Null handling per output field; ordering; paging; date/number formats.
- Side effects (writes, Kafka, emails, other service calls) and their order.
