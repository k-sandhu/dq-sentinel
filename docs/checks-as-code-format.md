# Checks as code: bundle format, plan and apply

Keep check configuration in git. Export your checks as a **bundle** (YAML), review
changes in a pull request, then `plan` and `apply` the bundle against a Sentinel
instance. The flow works like Terraform: you review a diff first, and apply runs
exactly that diff or nothing at all.

This page is the format contract. The #177 export/import pane and the
`/api/v1/checks-as-code/*` endpoints (#238) both follow it, and both use the same
serializer (`backend/app/core/checks_as_code.py::serialize_bundle`).

## Format (`version: 1`)

```yaml
version: 1
datasets:
  - connection: warehouse-prod      # Connection.name: names, never ids
    schema: analytics               # omitted when the dataset has no schema
    table: orders
    checks:
      - name: "orders: not_null on id"   # matching key within the dataset
        type: not_null                   # a check type key (GET /api/v1/checks/types)
        column: id                       # omitted for table-level checks
        params: {}
        severity: error                  # info | warn | error
        schedule_kind: interval          # interval | cron | null
        schedule_expr: "1440"            # minutes (interval) or a cron expression
        status: active                   # proposed | active | disabled
        rationale: "..."                 # optional; omitted = leave unchanged
      - name: no future rows
        type: custom_sql
        params:
          sql: "SELECT * FROM orders WHERE created_at > CURRENT_TIMESTAMP"
```

Rules:

- **`version: 1` is required.** Unknown keys at any level are rejected, so a typo
  can't be silently ignored.
- **Names, not ids.** Connections are matched on `Connection.name`. Datasets are
  matched on `(connection, schema, table)`, and checks on their `name` within the
  dataset. Because of this, a bundle works on any instance that uses the same names.
- **No secrets.** A bundle only refers to connections by name. It never defines
  them, so it has no place for a DSN or credentials. Apply never creates
  connections or datasets: register datasets first (`POST /datasets/register`).
- **PII-safe and injection-neutral.** Export writes no profile or sample data.
  It also leaves out the free-text `rationale` of any check on a column listed
  in the dataset's `pii_columns`. Values of `sql` and `where` params are
  written as double-quoted YAML strings. YAML anchors and aliases are rejected
  on input.
- **Deterministic.** Datasets are sorted by (connection, schema, table), checks by
  name, and param keys alphabetically. Exporting twice gives identical bytes,
  and planning an export against the instance it came from gives an empty plan.
- **Defaults.** If a field is omitted, its default applies: `severity: error`,
  `schedule_kind: interval`, `schedule_expr: "1440"`, `status: active`,
  `params: {}`. The exception is `rationale`: if it's omitted, the live value is
  left unchanged.
- **Out of scope:** checks owned by the dataset monitor pack (`origin: system`)
  or by data contracts (`origin: contract`). Their owners reconcile them, so
  bundles never export, match or prune them. Checks that apply creates get
  `origin: code`.
- **Unique names.** Within a dataset, check names must be unique, both in the
  bundle and among live checks that the bundle refers to.

## Endpoints

All three endpoints accept a human session or a scoped service-account token
(see [API tokens](api-tokens.md)).

| Endpoint | Role | What it does |
|---|---|---|
| `GET /api/v1/checks-as-code/export?dataset_id=&connection=&format=yaml\|json` | any | Bundle of the checks you can see |
| `POST /api/v1/checks-as-code/plan` `{bundle, prune}` | editor | Read-only diff |
| `POST /api/v1/checks-as-code/apply` `{bundle, plan_hash, prune}` | editor + editor on every referenced connection | Applies exactly the reviewed plan |

`bundle` is either YAML text or a JSON object. A malformed bundle returns 422,
with path-qualified errors such as `datasets[0].checks[2].severity`.

### Plan

```json
{"plan_hash": "<sha256>", "prune": false,
 "creates": [{"dataset": "warehouse-prod/analytics.orders", "name": "...", "check_type": "...", "column": "id", "changes": {}}],
 "updates": [{"dataset": "...", "name": "...", "check_id": 12, "rename": false, "previous_name": null,
              "changes": {"params.max": {"before": 120, "after": 150}, "severity": {"before": "warn", "after": "error"}}}],
 "deletes": [],
 "errors": [{"path": "datasets[1].checks[0].column", "message": "unknown column 'emial' on this dataset"}],
 "summary": {"creates": 1, "updates": 1, "deletes": 0}}
```

- **Normalized before diffing.** Incoming params go through the same validator
  as the UI and API (`validate_check`), so formatting differences never show up
  as drift.
- **Rename detection.** Suppose a bundle check doesn't match any live check by
  name, but exactly one unmatched live check on the same dataset has the same
  `(type, column)`. Plan reports that pair as an update with `rename: true`,
  not as a delete plus a create.
- **A check's type can't change.** If a bundle check has the same name as a
  live check but a different type, plan reports an error. To change the type,
  give the new check a different name.
- **Deletes need `prune: true`.** Without it, live checks that aren't in the
  bundle are left alone, so you can adopt checks-as-code one dataset or check
  at a time. With prune, those checks are archived. Their run, exception and
  audit history is kept.
- **Errors are reported in the plan.** Problems such as an unknown connection,
  dataset, type, column, params or schedule appear in `errors[]`, and the rest
  of the plan still renders.
- **Hidden connections look missing.** A connection you aren't granted access to
  produces the same `not found` error as a connection that doesn't exist, so a
  bundle can't be used to probe other teams' connections.
- **Column checks need introspection.** Unknown columns are only detected on
  datasets that have been profiled or schema-snapshotted.

### Apply

The apply endpoint runs these steps in order:

1. It computes the plan again.
2. If `errors[]` isn't empty, it returns **422** and nothing is written.
3. If you lack editor access on any referenced connection, it returns **404** or
   **403**.
4. If the `plan_hash` you sent doesn't match the recomputed one, it returns
   **409**. The hash covers the bundle, the dataset ids it resolved to, and the
   live definition of every check on those datasets. Any edit since your plan
   therefore invalidates it. Run plan again and review the new diff.
5. It writes every change through the same code path the UI uses
   (`core/check_authoring`). Each change is validated, audited (`check.create`,
   `check.update`, `check.archive`), and saved as a new check version. To roll
   back a bad apply, restore the previous version of each check.
6. It commits all changes in one transaction, together with a single
   `checks_as_code.apply` audit row that records the counts and the `plan_hash`.
   If any step fails, everything is rolled back.

## CI sketch

```bash
PLAN=$(curl -sf -H "Authorization: Bearer $DQS_TOKEN" -H 'Content-Type: application/json' \
  --data "$(jq -n --rawfile b checks/orders.yaml '{bundle:$b}')" $SENTINEL/api/v1/checks-as-code/plan)
echo "$PLAN" | jq '.summary, .errors'        # post as a PR comment
# after review/merge:
curl -sf -H "Authorization: Bearer $DQS_TOKEN" -H 'Content-Type: application/json' \
  --data "$(jq -n --rawfile b checks/orders.yaml --arg h "$(echo "$PLAN" | jq -r .plan_hash)" \
  '{bundle:$b, plan_hash:$h}')" $SENTINEL/api/v1/checks-as-code/apply
```

Use an **editor** token scoped to the connections the repo manages. A viewer
token can export but can't plan or apply.
