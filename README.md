# Group data products

This is the shared group repository in a federated four-repository setup. It defines group domain products (`domains/`), part contract requirements (`part-contracts/`), pinned listings of business unit products (`listings/`), the ODCS template (`templates/`), the repository index (`repositories.yaml`) and the reusable contract CI workflow.

## How the four repositories connect

```text
  dpm-example-bu-a-data-products (BU A owns its products)  ──┐
                                                      ├──► PRs call shared CI & part-contracts in
  dpm-example-bu-b-data-products (BU B owns its products)  ──┘     dpm-example-group-data-products (group hub)
                                                               │
                                         repositories.yaml + listings/ + merged commits
                                                               ▼
                                          Registry job syncs Git & runs data contract tests
                                                               │
                                                               ▼
                                      data-product-marketplace (App UI & /mcp for agents)
```

| Repository | Role | Key links between repositories |
| --- | --- | --- |
| [dpm-example-group-data-products](https://github.com/philtief/dpm-example-group-data-products) | **Group hub** | `repositories.yaml` registers the BU repos; `part-contracts/` sets required schemas for BU parts; `listings/` pins approved BU products to exact BU commits; `domains/` holds group products assembled from BU parts; `.github/workflows/contract-ci.yml` runs CI for every repo. |
| [dpm-example-bu-a-data-products](https://github.com/philtief/dpm-example-bu-a-data-products) | **Business unit A** | `products/<product_name>/` holds BU A's ODPS specs and ODCS contracts. `.github/workflows/ci.yml` calls the group's reusable workflow; part contracts reference the group via `implementsContract`. Includes example PRs [#1](https://github.com/philtief/dpm-example-bu-a-data-products/pull/1), [#2](https://github.com/philtief/dpm-example-bu-a-data-products/pull/2) and [#3](https://github.com/philtief/dpm-example-bu-a-data-products/pull/3). |
| [dpm-example-bu-b-data-products](https://github.com/philtief/dpm-example-bu-b-data-products) | **Business unit B** | `products/<product_name>/` holds BU B's ODPS specs and ODCS contracts, checked by the same group workflow. |
| [data-product-marketplace](https://github.com/philtief/data-product-marketplace) | **Marketplace app** | Reads the registry built from merged commits and CI results; displays contracts, quality, lineage and serves `/mcp` for agents. |

Concrete example: [`motor_claims_notification`](https://github.com/philtief/dpm-example-bu-a-data-products/tree/main/products/motor_claims_notification) lives in BU A,
implements [`global_claims_notification_group-bu-a-part.odcs.yaml`](https://github.com/philtief/dpm-example-group-data-products/blob/main/part-contracts/global_claims_notification_group-bu-a-part.odcs.yaml) in the group repo,
is pinned for group discovery in [`listings/bu-a-motor_claims_notification.yaml`](https://github.com/philtief/dpm-example-group-data-products/blob/main/listings/bu-a-motor_claims_notification.yaml),
and feeds [`domains/claims/global_claims_notification_group`](https://github.com/philtief/dpm-example-group-data-products/blob/main/domains/claims/global_claims_notification_group/odps.yaml).

## Contract CI

Pull requests and pushes to `main` run `.github/workflows/ci.yml`, which calls the group's
[reusable workflow](.github/workflows/contract-ci.yml). Its five jobs use [checks/run_ci.py](checks/run_ci.py):

| Check | What it checks |
| --- | --- |
| `schema` | Every ODPS and ODCS document against the bundled JSON schemas. |
| `lint` | Changed contracts with Data Contract CLI 1.2.11. |
| `breaking` | Contract changes against the base commit, including removed columns. |
| `conformance` | Business unit parts against the group's required columns, types and quality rules. |
| `product-ids` | Globally unique product and output-port contract IDs using each repository's `id_prefix` from `repositories.yaml` (`bu_a_`, `bu_b_`, `group_`). |

The workflow checks out the group's `checks/` and `part-contracts/` at `.contract-ci`.
Contract tests against data run in the registry's Databricks job; GitHub-hosted CI checks the files.
