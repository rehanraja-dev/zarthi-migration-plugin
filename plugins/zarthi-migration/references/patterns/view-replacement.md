# View replacement

## The risk
Some legacy JPA entities read database views. If the PostGraphile schema does not expose the view
(or exposes it without the needed filter/orderBy), the temptation is to read base tables instead.
That can silently change computed values. Production incident: `usage.total_price` was NULL in all
48,275 dev rows of the base table and shipped as ₹0.00; the view computed it.

## Procedure
1. Find the view behind the legacy entity (`@Table`/`@Subselect`/native query in database-service).
2. Read the view definition. Ask for `db_read` first, then use `sql_readonly.py` with a catalog
   `SELECT` (e.g. on `pg_views`). ASSUMPTION: `pg_get_viewdef` is not in the `sql_readonly.py`
   function allowlist; select the `definition` column of `pg_views` instead.
3. For **every** column the endpoint returns, classify: plain base column, renamed column, or
   computed (expression, join, aggregate, COALESCE, CASE).
4. For each computed column, reproduce the expression in the document (computed column / relation
   / aggregate) or in Java, and replay it against the view (`gql_replay.py --compare-sql` with a
   `SELECT` from the view).
5. Check NULL population of every base column you now read: a column that is NULL everywhere is a
   red flag that the view computed it.
6. RLS: views owned by `admin` skip RLS (non-forced tables); base tables apply RLS. Replacing a view
   can therefore change which rows the service key sees. Compare row counts per scope.

## Mixed approach (website precedent)
Website replaced a view by stitching several base-table documents together in Java. Acceptable when
every computed column is reproduced and replay shows parity. Note fetch volume and the 30 s
objectives WebClient read timeout.

## Report
Feasibility report lists the view, each computed column and how it is reproduced, with evidence.
Unreproducible column → `hold:decision`.
