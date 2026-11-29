# Data platform: lakes, ingestion, streams, analytics, database performance and dashboards

Contents: pick the path, DMS into an S3 lake, Spark writes, crawlers and Athena partitions, Lake Formation permissions, Firehose to Parquet to Spectrum, Redshift materialized views, Redshift federated queries, Aurora readers and replica auto scaling, cache-aside with ElastiCache, Amazon MSK for order streams, Quick Sight datasets and dashboards, doc sources. Stores for agents, LF-Tags and data cell filters, Firehose transform Lambdas, Kinesis, Managed Flink and MSK Connect are in `data-for-agents.md`; endpoints and private subnets in `network-and-iam.md`. Rules marked "observed in testing" were seen in real builds but aren't stated in the AWS docs; the rest come from the docs listed at the end.

## Pick the path

| Need | Path | Watch for |
|---|---|---|
| Copy OLTP databases into a lake and keep it current | DMS full load + CDC to S3 as Parquet, Glue crawler, Athena | System schemas in the mapping, CDC rows that append |
| Govern who sees which columns | Lake Formation in Lake Formation mode, column grants | IAMAllowedPrincipals left on, grant options |
| Stream JSON events into a queryable lake | Firehose with Parquet conversion, Glue table, Redshift Spectrum | Unregistered partitions, ignored `FailedPutCount` |
| Analytics on live OLTP rows without ETL | Redshift federated query to an Aurora reader | Endpoint choice, stale materialized views |
| Cut database time for repeated reads | Aurora reader endpoint plus ElastiCache cache-aside | A cache that never skips the database, stale balances |
| Ordered order flow between systems | Amazon MSK with an idempotent producer and manual commits | Template RF on a 2-AZ cluster, lost sends |
| Dashboards over the lake and the warehouse | Quick Sight on Athena (SPICE) and Redshift (SPICE or direct query) | Schema drift, RLS that owners bypass |

## DMS into an S3 lake

- Prepare MySQL sources with `binlog_format=ROW` and `binlog_row_image=FULL` (`binlog_checksum=NONE` is recommended) in the parameter group, automated backups on, and binlog retention that covers an outage: `CALL mysql.rds_set_configuration('binlog retention hours', 24);`.
- For PostgreSQL, set `rds.logical_replication=1` in the DB cluster parameter group. It is static, so reboot. It raises WAL volume, and a replication slot keeps WAL until DMS reads it, so a stopped task fills storage. The endpoint user needs `rds_replication` and SELECT, not the admin account.
- Give endpoints a Secrets Manager secret and a role that can read it, not a password. SSL mode `none` sends credentials and rows unencrypted inside the VPC; use `require` or `verify-full` with the RDS CA bundle.
- Put the replication instance in private subnets with the databases' security groups, and give it routes to S3 (gateway endpoint) and Secrets Manager (interface endpoint or NAT). Observed in testing: the console defaulted to the default VPC with "Publicly accessible" on, and premigration assessment on, which greys out start-on-create.
- Name the schemas you include. A selection rule of schema `%` and table `%` also copies the engine's system schemas: from MySQL that means `mysql/user/` (accounts and password hashes), `performance_schema/` and `sys/`, next to the business data. A crawler scoped to the business folder hides them from Athena, but anyone with `s3:GetObject` on the bucket can read them. `scripts/dms_lake_config.py mapping` writes include rules plus explicit system-schema excludes, and `lint` fails a mapping that selects a system schema.
- Files land under `<BucketFolder>/<schema>/<table>/`: full-load files are `LOAD00000001.*`, CDC files are named by timestamp. With `IncludeOpForFullLoad` on, every row has the I/U/D column as its first field, not just CDC rows.
- CDC appends. An UPDATE or DELETE becomes a new row with `U` or `D`, so `COUNT(*)` on the raw table is right only while the source is insert-only. Query a current-state view, and order same-second changes by the `$AR_H_CHANGE_SEQ` header, which `dms_lake_config.py` adds as a column:

```sql
CREATE OR REPLACE VIEW "lake_db"."loans_current" AS
SELECT * FROM (
  SELECT t.*, row_number() OVER (PARTITION BY "accountnum"
                                 ORDER BY "dms_commit_ts" DESC, "dms_change_seq" DESC) AS dms_rn
  FROM "lake_db"."loans" t)
WHERE dms_rn = 1 AND coalesce("op", 'I') <> 'D'
```

- The view still shows the old key after an UPDATE that changes the primary key, and full-load rows have no change sequence. For heavy update traffic, write Iceberg and `MERGE INTO` instead (see `data-for-agents.md`).
- `DatePartitionEnabled` partitions CDC files by commit date, applies only to ongoing changes in a full load + CDC task, and can't be combined with `PreserveTransactions` or `CdcPath`.
- A crawler names its table after the folder it points at. Pointed at a schema folder, it makes one table named after the schema, with the source tables as `partition_0`. Point it one level deeper for one table per source table.
- Source columns stored as `varchar` arrive as `string`, including money written like `$1,234.56`. Type columns at the source, or in a curated zone written by a Glue job.

## Spark writes, crawlers and Athena partitions

- `mode("overwrite")` on a partitioned path replaces the whole output path in Spark's default (static) mode, so the other partitions' rows are deleted. Set `partitionOverwriteMode` to `dynamic` to overwrite only the partitions the job writes:

```python
(df.write.mode("overwrite").option("partitionOverwriteMode", "dynamic")
   .partitionBy("dt").parquet("s3://example-bucket/orders/"))
```

- Observed in testing: `saveAsTable` plus a crawler on the same path gave two catalog tables over one location. Let one of them own the table.
- `StartCrawler` on a running crawler returns `CrawlerRunningException`, so starting a crawl per new file fails under load. Athena reads new files under a partition it already knows without a crawl; only new partitions need registering, with partition projection, `MSCK REPAIR TABLE` or `ALTER TABLE ... ADD PARTITION`. For growing lakes, `RecrawlPolicy` `CRAWL_NEW_FOLDERS_ONLY` crawls only new folders.
- Athena's `"$path"` pseudo-column shows the S3 object each row came from: `SELECT "$path", count(*) FROM db.orders GROUP BY 1` finds duplicate or stray files.

## Lake Formation permissions

- A new account is in IAM compatibility mode: `IAMAllowedPrincipals` holds Super on existing catalog resources, and "Use only IAM access control" is on for new ones, so IAM policies decide and Lake Formation grants do nothing.
- Switch before you create the database: make yourself admin, revoke `CREATE_DATABASE` from `IAMAllowedPrincipals`, and clear both default-permission settings. The settings apply to new databases and tables only, so a database created first keeps the IAM-only grants until you revoke them one by one.
- `PutDataLakeSettings` writes the whole structure, and an omitted `CreateDatabaseDefaultPermissions` or `CreateTableDefaultPermissions` counts as empty. Read with `GetDataLakeSettings`, change, write back:

```python
s = lf.get_data_lake_settings()["DataLakeSettings"]
s.update(DataLakeAdmins=[{"DataLakePrincipalIdentifier": admin_arn}],
         CreateDatabaseDefaultPermissions=[], CreateTableDefaultPermissions=[])
lf.put_data_lake_settings(DataLakeSettings=s)
```

- Register the bucket with `HybridAccessEnabled=False` (Lake Formation mode). Hybrid access mode keeps IAM access working next to Lake Formation; observed in testing, the console preselected it.
- Let the Glue JDBC connection reference the database secret instead of a typed password; the `SECRET_ID` connection property worked in testing. The connection's security group needs a self-referencing inbound rule for all TCP, and its subnet a route to S3. Scope the Glue role's `secretsmanager:GetSecretValue` to that one secret, not `*`.
- A blueprint is a Glue workflow of crawlers and jobs. Observed in testing: the database snapshot blueprint left the JDBC source tables (which point at the live database) and `_temp_*` staging tables in the governed database. Grant nothing on them, or move them out.
- Column grants come as an include list (`ColumnNames`) or an exclude list (`ColumnWildcard.ExcludedColumnNames`). An include list hides a new column, an exclude list shows it, so use include lists on tables with personal data.
- A grant option on a column-limited SELECT lets the recipient grant only those columns. To let someone delegate access without the PII columns, give them a column-limited SELECT with the grant option; an all-columns grant option lets them re-grant everything.
- Delegation needs both the Lake Formation grant option and IAM permission for `lakeformation:GrantPermissions`.
- Observed in testing: ListPermissions showed "All data access" as `TableWithColumns` with `ColumnWildcard`, not as `Table`. A diff must treat both as the same grant, and ALL as including the permissions listed next to it.
- Keep grants as code: `scripts/lf_permission_plan.py plan` diffs a spec against ListPermissions, `audit` lists readers of sensitive columns and every grant option, `apply` grants 20 entries per BatchGrantPermissions call and never revokes.
- Lake Formation changes are not checked when someone queries a Redshift materialized view over a lake table, so the view's own grants are the control.
- Personas as IAM users with console passwords in one shared secret can't be audited per person. Map IAM Identity Center groups or roles to Lake Formation instead.

## Firehose to Parquet to Spectrum

- With record format conversion on, `SizeInMBs` can't be below 64 and defaults to 128, `CompressionFormat` must be `UNCOMPRESSED` (Snappy is applied in the conversion), and S3 is the only destination.
- The Glue table is the contract. Firehose writes only the columns it declares, with its types: a field the producer sends as an int lands as a string if the table says `string`. Use the OpenX JSON SerDe unless your timestamps need the Hive one; the Hive SerDe rejects numbers sent as strings.
- A Prefix with no `!{timestamp:...}` gets `yyyy/MM/dd/HH/` appended, in UTC by default, and a crawler names those folders `partition_0` to `partition_3`. Write `key=value` folders to get named columns:

```json
"Prefix": "trades/year=!{timestamp:yyyy}/month=!{timestamp:MM}/day=!{timestamp:dd}/hour=!{timestamp:HH}/",
"ErrorOutputPrefix": "errors/!{firehose:error-output-type}/!{timestamp:yyyy/MM/dd}/",
"BufferingHints": {"SizeInMBs": 128, "IntervalInSeconds": 300}
```

- Prefix rules: an ErrorOutputPrefix with expressions must contain `!{firehose:error-output-type}`, the Prefix can't, ErrorOutputPrefix can be null only when Prefix has no expressions, `partitionKeyFrom*` can't appear in ErrorOutputPrefix, and each evaluates to 512 characters at most. `scripts/firehose_ingest.py prefix` checks them and predicts the crawler's partition columns.
- A partitioned table shows only registered partitions. A crawl that runs while the first file is landing can make the table partitioned and register no partitions, so `count(*)` returns 0 until a later crawl (observed in testing). Register each new folder with a scheduled crawl or `ALTER TABLE ... ADD PARTITION` (up to 100 per statement on a Glue catalog), and watch `svv_external_partitions`. An unpartitioned table sees new files at once but can't prune.
- Spectrum reads a partition folder and its subfolders, and skips files starting with `.`, `_` or `#` or ending in `~`.
- A crawler set to update the table definition rewrites a curated table, for example by adding partition keys. For tables whose DDL you own, log changes only or register partitions with DDL.
- PutRecordBatch takes 500 records, 1,000 KB per record and 4 MB per call. It can return HTTP 200 with `FailedPutCount` above 0; each failed entry has `ServiceUnavailableException` or `InternalFailure`. A producer that never reads the response drops those records silently. Resend only the failed entries (`firehose_ingest.py send`, or `put_batches` in code) and deduplicate on a record ID, because a timed-out call may have landed.
- Firehose bills each record rounded up to 5 KB, so a million 233-byte records bill as about 5 GB. Send fewer, larger records where the consumer allows.
- Money typed as `double` prints float noise such as `13752.070000000002`. Declare it as `decimal(18,2)` in the Glue table, or cast before summing.

## Redshift materialized views

- A materialized view can't contain ORDER BY, LIMIT or OFFSET. For a top-N report, keep the GROUP BY in the view, so it holds every group, and sort and limit when you read it.
- AUTO REFRESH YES isn't allowed when the view uses an external schema. Schedule `REFRESH MATERIALIZED VIEW` after each partition registration, and publish the last refresh time with the report. Observed in testing: `stv_mv_info.is_stale` showed `u` (unknown) for such views.
- A view over a federated table is a snapshot until the next refresh: it answers faster than the federated query but doesn't see new rows in the source.
- On standard lake tables, refresh falls back to a full recompute for aggregating views after files are deleted or rewritten. Redshift doesn't create automated views from queries on external tables, and automatic rewrite on lake tables works only for Iceberg, so reports must name the view.
- The result cache is never used for queries on Spectrum tables. `SVL_QLOG.source_query` is NULL when a query didn't use the cache. Observed in testing: query editor v1 ran each Run in its own session, so `SET enable_result_cache_for_session TO OFF` didn't carry to the next Run.
- Name aggregate columns (`AS total_payment`), or the view gets a generated name like `sum`.

## Redshift federated queries

```sql
CREATE EXTERNAL SCHEMA lending
FROM MYSQL DATABASE 'lending'
URI 'example.cluster-ro-abc123.REGION.rds.amazonaws.com'   -- bare host; PORT defaults to 3306 (5432 for PostgreSQL)
IAM_ROLE 'arn:aws:iam::111122223333:role/RedshiftFederation'
SECRET_ARN 'arn:aws:secretsmanager:REGION:111122223333:secret:aurora-ro-AbCdEf';
SELECT schemaname, esoptions FROM svv_external_schemas;    -- shows the URI, role and secret in use
```

- Federated queries are read-only, run at READ COMMITTED against MySQL, don't work with concurrency scaling, and read zero MySQL dates as NULL. There is no `ALTER SCHEMA`: drop and create again to change the URI.
- Point a MySQL schema at the cluster reader endpoint. A replica's instance endpoint breaks when auto scaling removes that replica or a failover promotes it. For Aurora PostgreSQL, a reader endpoint can raise "invalid snapshot"; use an instance endpoint, or set `pg_federation_repeatable_read` to false for the session.
- Every federated query costs Aurora I/O and CPU, which is why it goes to a reader.
- The role trusts `redshift.amazonaws.com` and can read that one secret (plus `kms:Decrypt` for a customer managed key). Redshift and Aurora must route to each other, and Aurora's security group must allow the port from Redshift's.
- Federate as a read-only database user with its own secret, not the master user. Redshift never needs the password: the schema reads the secret through the role, so don't paste it into apps, shells or the Redshift admin field. A password pasted through a clipboard bridge can arrive as non-ASCII bytes and fail with access denied (observed in testing).

## Aurora readers and replica auto scaling

| Endpoint | Use |
|---|---|
| Cluster (`<name>.cluster-<id>...`) | Writes, and reads that must see the caller's own write |
| Reader (`<name>.cluster-ro-<id>...`) | Read traffic; balances connections, not queries, across current replicas |
| Custom (`<name>.cluster-custom-<id>...`) | A chosen set of replicas, for example analytics only |
| Instance | Diagnostics; tied to one instance through failovers and scale-in |

- Route application reads to the reader endpoint, not an instance endpoint. With no healthy replica the reader endpoint connects to the writer, and writes then succeed, so enforce read-only with a read-only database user.
- Replica lag is usually tens of milliseconds, never zero, so a read after a write goes to the writer.
- Aurora Auto Scaling needs at least one reader, keeps 0 to 15 replicas between min and max, and removes only the replicas it created. New replicas get the primary's instance class and promotion tier 15. The target metric averages every reader, manual ones included, and each metric can have one policy. Cooldowns default to 300 s.
- A minimum is a floor applied at once: with one manual replica and min 3, Aurora starts adding two replicas right away. Each replica is billed, so set min to what availability needs.
- A DB cluster parameter group applies to every instance; a DB parameter group to one. Static parameters wait for a reboot (`DBClusterParameterGroupStatus` shows `pending-reboot`); dynamic ones apply immediately. Observed in testing: the console's create form defaulted to a DB parameter group and an older engine family. Test a change on a clone first, since a shared cluster group hits every instance.

## Cache-aside with ElastiCache

- Check that a hit skips the database. Code that runs the query and `SETEX` on every request, hit or miss, saves nothing. Prove a cache from `CacheHits`, `CacheMisses` and GET against SET counts, not from latency alone: SETs close to GETs means the app writes on every request.

```python
import datetime, decimal, hashlib, json, random

def query_key(sql: str, params) -> str:
    """Hash the SQL and the parameter values with their types. Raw SQL as the key leaks text into Redis,
    and keeping only dict keys would make {"id": 1} and {"id": 2} share a key."""
    p = dict(params) if isinstance(params, dict) else list(params)
    blob = json.dumps([sql.strip(), p], sort_keys=True, default=lambda o: [type(o).__name__, str(o)])
    return "q:" + hashlib.sha256(blob.encode()).hexdigest()[:32]

def _cacheable(o):
    if isinstance(o, (decimal.Decimal, datetime.date)):
        return str(o)
    raise TypeError(type(o).__name__)             # a cursor or generator must not be cached as its repr

def get_or_load(cache, key: str, loader, ttl: int = 120):
    try:
        raw = cache.get(key)
    except Exception:                             # the cache is an optimisation: read the database
        return loader(), False
    if raw is not None:
        return json.loads(raw), True
    value = loader()
    try:                                          # +/-10% jitter so keys loaded together don't expire together
        cache.setex(key, max(1, round(ttl * random.uniform(0.9, 1.1))), json.dumps(value, default=_cacheable))
    except Exception:                             # not JSON, or the cache is down: return it uncached
        pass
    return value, False
```

- Delete affected keys on every write, or the next read after a data load is a hit that serves the old result. Empty results are cached too, so a row inserted after a miss stays invisible until the TTL ends. Never serve balances that feed a transaction decision from the cache.
- JSON turns `Decimal` into strings; convert money back to `Decimal`, and don't cache values JSON can't hold.
- With cluster mode disabled, a replication group has one shard: a primary for writes and up to five read replicas.
- With in-transit encryption set to required, unencrypted connections are dropped; clients use `rediss://host:6379`. Add an AUTH token or RBAC users as well, since a cache with no access control serves cached account data to anyone with network reach.
- Separate the causes before claiming a win. If the task size changed in the same deploy, a miss on the new setup tells you what the cache added. When network round trips dominate, a lower query time barely moves what users see.
- A database password in a plain task-definition environment variable is readable by anyone with `ecs:DescribeTaskDefinition` and copied into every revision. Use the container definition's `secrets` with a Secrets Manager `valueFrom`, injected by the execution role.

## Amazon MSK for order streams

| MSK default (no custom configuration) | 2 AZs | 3 AZs |
|---|---|---|
| `default.replication.factor` | 2 | 3 |
| `min.insync.replicas` | 1 | 2 |
| `auto.create.topics.enable`, `num.partitions` | false, 1 | false, 1 |
| `unclean.leader.election.enable` | true (false with tiered storage) | true (false with tiered storage) |
| `allow.everyone.if.no.acl.found` | true | true |

- The console's Standard-broker configuration template ships RF 3 and min ISR 2, the 3-AZ values. Turning on auto-create with it unchanged on a 2-broker cluster makes topic creation fail, and min ISR 2 blocks `acks=all` writes whenever a broker restarts. Keep min ISR at RF minus 1 at most. `scripts/msk_config_lint.py` fails both cases, and warns on the unclean-election default.
- Express brokers fix RF 3, min ISR 2 and unclean election off.
- A configuration change is a new revision applied to the cluster with a rolling broker restart. Observed in testing: on 2 brokers it took about 30 minutes, and the operation showed 0% the whole time; judge by cluster State.
- Auto-create lets any client that can reach the brokers create a topic by mistyping its name. Create topics explicitly with their RF and partitions.
- Clients use 9092 plaintext, 9094 TLS, 9096 SASL/SCRAM and 9098 IAM inside AWS. An unauthenticated plaintext cluster with a broker security group open to 0.0.0.0/0 lets anyone with a route read or inject orders, and an admin UI such as Kafdrop on a public load balancer can read every message and delete topics. Use IAM auth over TLS, allow 9098 only from producer and consumer security groups, and keep admin UIs private.
- A fire-and-forget producer loses whatever is still buffered when the process exits. Observed in testing with kafka-python, most of a million-record burst never reached the topic. Flush and check every send:

```python
producer = KafkaProducer(bootstrap_servers=brokers, security_protocol="SSL", acks="all",
                         enable_idempotence=True, value_serializer=lambda v: json.dumps(v).encode())
futures = [producer.send("orders", key=o["order_id"].encode(), value=o) for o in orders]
producer.flush()
failed = [f for f in futures if f.failed()]          # resend or alert; never assume delivery
```

- A consumer that auto-commits while writing synchronously skips or replays records when the write fails, for example on DynamoDB throttling. Commit after the write, make the write idempotent (keyed by order ID with a create-only condition), and retry throttles with backoff. See `data-for-agents.md` for DynamoDB writes.
- A table keyed on the investor alone overwrites each order with the next one. Key on investor plus order time and ID.
- A one-partition topic has one active consumer per group, whatever the fleet size. Scale consumers on `MaxOffsetLag`, `SumOffsetLag` or `EstimatedMaxTimeLag`, with partitions at least the maximum consumer count.

## Quick Sight datasets and dashboards

- When a SPICE refresh fails after a column was dropped from the Glue table, add it back with `ALTER TABLE ... ADD COLUMNS` and run a full refresh until it shows COMPLETED. Athena reads Parquet columns by name by default, so adding a column anywhere works; CSV and TSV are read by position, so add columns only at the end.
- SPICE datasets need a refresh to see new data; direct query hits the source on every visual. Observed in testing: the first direct-query preview against a Redshift Serverless workgroup failed with "The connection attempt failed" and worked on retry.
- Observed in testing: a dataset-level filter had no "is not null" option, and a custom Exclude list also dropped null rows. Analysis-level filters have null options.
- Cast string dates in the dataset with an explicit format (`yyyy-MM-dd`) before building time visuals or forecasts.
- A calculated column can arrive as a dimension that offers only Count; convert it to a measure before averaging.
- Row-level security (Enterprise edition) takes a rules dataset flagged as one (`UseAs` `RLS_RULES`) with a user or group column plus one column per restricted field. A user with no rule sees nothing, NULL means all values, commas separate values, and only text fields can be restricted.
- Dataset owners still see all rows. Test RLS as a reader who isn't an owner.
- Column-level security restricts named columns to chosen users. In a table's Values well, a restricted column shows `Not Authorized`; in most other visuals the visual disappears.

## Doc sources

- DMS: dms/latest/userguide/CHAP_Target.S3.html, CHAP_Source.PostgreSQL.html, CHAP_Tasks.CustomizingTasks.TableMapping.SelectionTransformation.Expressions.html; dms/latest/sbs/mysql-s3datalake.stepbystep.html; dms/latest/APIReference/API_S3Settings.html
- Glue: glue/latest/dg/incremental-crawls.html, setup-vpc-for-glue-access.html, connection-JDBC-VPC.html; glue/latest/webapi/API_StartCrawler.html
- Spark on AWS: emr/latest/ReleaseGuide/emr-spark-committer-reqs.html (dynamic partition overwrite)
- Lake Formation: lake-formation/latest/dg/change-settings.html, initial-lf-config.html, hybrid-access-mode-new.html, granting-table-permissions.html, required-permissions-for-grant.html, workflows-about.html; APIReference/API_BatchGrantPermissions.html
- Firehose: firehose/latest/dev/enable-record-format-conversion.html, record-format-conversion.html, s3-prefixes.html, s3-object-name.html, limits.html; APIReference/API_PutRecordBatch.html, API_BufferingHints.html
- Redshift: redshift/latest/dg/c-spectrum-external-tables.html, materialized-view-create-sql-command.html, materialized-view-external-table.html, c_challenges_achieving_high_performance_queries.html, federated-limitations.html
- Aurora: AmazonRDS/latest/AuroraUserGuide/Aurora.Endpoints.Reader.html, Aurora.Integrating.AutoScaling.html, parameter-groups-overview.html; rds/latest/auroraextendedcontent/aurora-faq-availability-and-durability.html
- ElastiCache: AmazonElastiCache/latest/dg/Replication.Redis.Groups.html, in-transit-encryption-enable.html, CacheMetrics.Redis.html
- ECS: AmazonECS/latest/developerguide/specifying-sensitive-data-tutorial.html
- MSK: msk/latest/developerguide/msk-default-configuration.html, msk-configuration-express-read-only.html, port-info.html, bestpractices.html, consumer-lag.html; MSK/2.0/APIReference/v2-clusters-clusterarn.html
- Athena: athena/latest/ug/handling-schema-updates-chapter.html, select.html ("$path"), msck-repair-table.html, partitions.html, partition-projection-setting-up.html
- Quick Sight: quick/latest/userguide/restrict-access-to-a-data-set-using-row-level-security.html, restrict-access-to-a-data-set-using-column-level-security.html, create-a-database-data-set.html
