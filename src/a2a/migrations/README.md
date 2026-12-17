# A2A SDK Database Migrations

This directory handles the database schema updates for the A2A SDK. It uses a bundled CLI tool to simplify the migration process.

## Installation

To use the `a2a-db` migration tool, install the `a2a-sdk` with the `db-cli` extra.

| Extra | `uv` Command | `pip` Command |
| :--- | :--- | :--- |
| **CLI Only** | `uv add "a2a-sdk[db-cli]"` | `pip install "a2a-sdk[db-cli]"` |
| **All Extras** | `uv add "a2a-sdk[all]"` | `pip install "a2a-sdk[all]"` |


## User Guide for Integrators

When you install the `a2a-sdk`, you get a built-in command `a2a-db` which updates your database to make it compatible with the latest version of the SDK.

### 1. Recommended: Back up your database

Before running migrations, it is recommended to back up your database.

### 2. Set your Database URL
Migrations require the `DATABASE_URL` environment variable to be set with an `async-compatible` driver. 
You can set it globally with `export DATABASE_URL`. Examples for SQLite, PostgreSQL and MySQL, respectively:

```bash
export DATABASE_URL="sqlite+aiosqlite://user:pass@host:port/your_database_name"

export DATABASE_URL="postgresql+asyncpg://user:pass@localhost/your_database_name"

export DATABASE_URL="mysql+aiomysql://user:pass@localhost/your_database_name"
```

Or you can use the `--database-url` flag to specify the database URL for a single command.


### 3. Apply Migrations
Always run this command after installing or upgrading the SDK to ensure your database matches the required schema. This will upgrade the tables `tasks` and `push_notification_configs` in your database by adding columns `owner` and `last_updated` and an index `(owner, last_updated)` to the `tasks` table and a column `owner` to the `push_notification_configs` table.

Revision `b5e3d1c8a2f7` creates two additive tables, `task_versions` and `task_events`, used only by the clustered multi-server stores (`a2a.server.cluster`). It leaves the `tasks` table untouched, so deployments that use the default `DatabaseTaskStore` need not run it and are unaffected. Run it only when adopting a `VersionedTaskStore` for multi-server deployment.

Revision `4e8b1f6a2c9d` applies the A2A 1.1 schema changes: it adds the `generation` column to `tasks` and `task_events` (backfilling existing rows), adds the `timeline`, `created_at` and `updated_at` columns to `tasks`, and creates three additive tables, `a2a_replicas`, `a2a_task_claims` and `a2a_work_items`, used by `DatabaseWorkQueue` (`a2a.server.cluster`) to run each task on one replica of a multi-server deployment. On MySQL it also widens `task_events.event_data` (or the table set with `--task-events-table`) from `BLOB` to `LONGBLOB`, an `ALTER TABLE` on an existing table; downgrading leaves the column as `LONGBLOB`.

> [!NOTE]
> `a2a_work_items` stores each forwarded request as sent until the request finishes and its row is deleted, including any push-notification token or authentication credentials in it. These rows are not covered by the `encryption_key` of `DatabasePushNotificationConfigStore`; protect the database, its logs and its backups accordingly.

```bash
uv run a2a-db
```

### 4. Customizing Defaults with Flags
#### --add_columns_owner_last_updated-default-owner
Allows you to pass custom values for the new `owner` column. If not set, it will default to the value `legacy_v03_no_user_info`.

```bash
uv run a2a-db --add_columns_owner_last_updated-default-owner "admin_user"
```
#### --database-url
You can use the `--database-url` flag to specify the database URL for a single command.

```bash
uv run a2a-db --database-url "sqlite+aiosqlite:///my_database.db"
```
#### --tasks-table / --push-notification-configs-table
Custom tasks and push notification configs tables to update. If not set, the default are `tasks` and `push_notification_configs`.

```bash
uv run a2a-db --tasks-table "my_tasks" --push-notification-configs-table "my_configs"
```
#### --task-events-table / --task-versions-table / --replicas-table / --task-claims-table / --work-items-table
Custom names for the `task_events`, `task_versions` and `DatabaseWorkQueue` tables. If not set, the defaults are `task_events`, `task_versions`, `a2a_replicas`, `a2a_task_claims` and `a2a_work_items`. Pass the same names to downgrade as to upgrade, and the same work-queue names as `replica_table_name`, `claim_table_name` and `work_item_table_name` of `DatabaseWorkQueue`.

```bash
uv run a2a-db --replicas-table "my_replicas" --task-claims-table "my_claims" --work-items-table "my_items"
```
#### -v / --verbose
Enables verbose output by setting `sqlalchemy.engine` logging to `INFO`.

```bash
uv run a2a-db -v
```
#### --sql
Enables running migrations in `offline` mode. Migrations are generated as SQL scripts and printed to stdout instead of being run against the database.

```bash
uv run a2a-db --sql
```

### 5. Rolling Back
If you need to revert a change:

```bash
# Step back one version
uv run a2a-db downgrade -1

# Downgrade to a specific revision ID
uv run a2a-db downgrade <revision_id>

# Revert all migrations
uv run a2a-db downgrade base

# Revert all migrations in offline mode
uv run a2a-db downgrade head:base --sql
```

> [!NOTE]
> All flags except `--add_columns_owner_last_updated-default-owner` can be used during rollbacks.

### 6. Verifying Current Status
To see the current revision applied to your database:

```bash
uv run a2a-db current

# To see more details (like revision dates, if available)
uv run a2a-db current -v
```
---

## Developer Guide for SDK Contributors

If you are modifying the SDK models and need to generate new migration files, use the following workflow.

### Creating a New Migration
Developers should use the raw `alembic` command locally to generate migrations. Ensure you are in the project root.

```bash
# Detect changes in models.py and generate a script
uv run alembic revision --autogenerate -m "description of changes"
```

### Internal Layout
- `env.py`: Configures the migration engine and applies the mandatory `DATABASE_URL` check.
- `versions/`: Contains the migration history.
- `script.py.mako`: The template for all new migration files.
