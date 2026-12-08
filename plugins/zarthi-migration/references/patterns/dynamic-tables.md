# Dynamic tables

## When it applies
Only when the table or column set is chosen at run time (e.g. CDS table metadata). Production has
19 `executeRawQuery` calls vs 43 static document calls; these raw calls are the **only** accepted
`Map` responses.

## How
- Build the query text at run time and call `postgraphileClientService.executeRawQuery(...)`
  (`PostgraphileClientService.java:59`, overload at :78).
- Parse with `DynamicGraphQLParserService`
  (`backend/services/cds/src/main/java/com/zarthi/cds/service/DynamicGraphQLParserService.java`;
  also used in `backend/services/requests/.../service/RequestModuleV1ApiService.java`).
- Copy the legacy table/column name validation exactly. If legacy has none and user input reaches
  the query text, record the injection risk as a deviation for the user; do not add checks silently.
- Keep `condition:` over `filter:` for id columns here too.

## Do not
- Do not use raw queries or `Map` DTOs for static tables because it is faster to write.
- Do not reuse a dynamic path to dodge `check_variables.py`.
- Static endpoints: hand-written Lombok DTOs in `dto/graphql` (`@Data @Builder @NoArgsConstructor
  @AllArgsConstructor`), never `Map<String, Object>` request or response types.

Note: some existing static code builds `Map<String,Object> variables` for
`executeQueryByDocumentName` (e.g. RequestModuleGraphqlService.java:1567-1577). For new code use a
request DTO, so `check_variables.py` can verify names.
