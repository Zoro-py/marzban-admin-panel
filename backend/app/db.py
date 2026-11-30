from datetime import datetime, timezone

from sqlalchemy import bindparam, text, event
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.schema import CreateTable
from sqlmodel import SQLModel, Session, create_engine

from app.config import settings

# Imported for its side effect, and load-bearing: SQLModel.metadata is only
# populated by importing the modules that define the tables. Without this,
# init_db()'s create_all() has an EMPTY metadata and silently creates nothing
# — and _run_lightweight_migrations() then dies on the first statement that
# touches a table it assumed create_all had made. main.py happens to import
# the models transitively via the routers, so the app has always worked; any
# other entry point (a management script, a test, a migration runner) would
# hit the silent-no-op version. Importing it here makes that impossible
# instead of merely unlikely.
from app import models  # noqa: F401

connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
engine_kwargs = {"echo": False, "connect_args": connect_args}
if not settings.database_url.startswith("sqlite"):
    engine_kwargs.update({"pool_size": 20, "max_overflow": 10})
engine = create_engine(settings.database_url, **engine_kwargs)

if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()


def _run_lightweight_migrations() -> None:
    """No formal migration framework for a project this size — `create_all` only
    creates tables that don't exist yet, so a column added to models.py after a
    table already exists on a deployed server needs to be patched in by hand.
    Safe to run on every startup: each check is a no-op once the column exists."""
    with engine.begin() as conn:
        existing = {row[1] for row in conn.execute(text("PRAGMA table_info(account)"))}
        if existing and "billing_mode" not in existing:
            conn.execute(text("ALTER TABLE account ADD COLUMN billing_mode VARCHAR NOT NULL DEFAULT 'prepay'"))

        existing_customer = {row[1] for row in conn.execute(text("PRAGMA table_info(customer)"))}
        if existing_customer and "kind" not in existing_customer:
            # Label only ('individual' | 'family'); every pre-existing customer
            # stays 'individual', which is what they were. No money reads it.
            conn.execute(text("ALTER TABLE customer ADD COLUMN kind VARCHAR NOT NULL DEFAULT 'individual'"))
        if existing_customer and "archived_at" not in existing_customer:
            conn.execute(text("ALTER TABLE customer ADD COLUMN archived_at DATETIME"))
        if existing_customer:
            # Also when the column was already there (added by hand or by an
            # older partial run): the index must exist whenever the column does.
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_customer_kind ON customer (kind)"))

        existing_group = {row[1] for row in conn.execute(text("PRAGMA table_info(\"group\")"))}
        if existing_group and "billing_mode" not in existing_group:
            # Default existing groups to 'payg' (not 'prepay') on backfill — every
            # group created before this column existed was, by the original design,
            # a pay-as-you-go group; this keeps their behavior unchanged.
            conn.execute(text("ALTER TABLE \"group\" ADD COLUMN billing_mode VARCHAR NOT NULL DEFAULT 'payg'"))

        # Remembered because the backfill further down must run ONLY in the
        # startup that introduces this column (see there for why).
        billed_data_limit_is_new = bool(existing) and "billed_data_limit" not in existing
        if billed_data_limit_is_new:
            conn.execute(text("ALTER TABLE account ADD COLUMN billed_data_limit INTEGER NOT NULL DEFAULT 0"))

        if existing and "online_at" not in existing:
            conn.execute(text("ALTER TABLE account ADD COLUMN online_at DATETIME"))

        if existing and "subscription_url" not in existing:
            # No backfill: Marzban is the only place this value exists and we
            # can't invent it. The sync job fills it in for every account on
            # its next pass (see sync_marzban_fields), so leaving it NULL here
            # self-heals within one sync interval rather than needing a
            # migration that makes its own Marzban calls at startup.
            conn.execute(text("ALTER TABLE account ADD COLUMN subscription_url VARCHAR"))

        if existing and "auto_renew_enabled" not in existing:
            # Opt-out flag, defaults True — every account that already exists
            # keeps auto-renewing exactly as before; nobody's behavior changes
            # until they explicitly flip one off.
            conn.execute(text("ALTER TABLE account ADD COLUMN auto_renew_enabled BOOLEAN NOT NULL DEFAULT 1"))

        if existing and "deleted_at" not in existing:
            # Soft-delete marker for Delegate self-service (see models.py's
            # Account.deleted_at docstring) — NULL for every existing account.
            conn.execute(text("ALTER TABLE account ADD COLUMN deleted_at DATETIME"))

        if existing and "payg_low_balance_warned_at" not in existing:
            conn.execute(text("ALTER TABLE account ADD COLUMN payg_low_balance_warned_at DATETIME"))

        if existing and "debt_since" not in existing:
            # Shop bot's bounded-debt auto-renew (owner decision 2026-10-22) —
            # NULL for every existing account, which is correct: nobody has an
            # outstanding auto-renew debt before this feature existed.
            conn.execute(text("ALTER TABLE account ADD COLUMN debt_since DATETIME"))
            conn.execute(text("ALTER TABLE account ADD COLUMN auto_suspended BOOLEAN NOT NULL DEFAULT 0"))
            conn.execute(text("ALTER TABLE account ADD COLUMN debt_reminder_sent_at DATETIME"))

        if existing and "accounting_synced_at" not in existing:
            conn.execute(text("ALTER TABLE account ADD COLUMN accounting_synced_at DATETIME"))

        if existing and "first_seen_traffic" not in existing:
            conn.execute(text("ALTER TABLE account ADD COLUMN first_seen_traffic INTEGER NOT NULL DEFAULT 0"))
            conn.execute(text("ALTER TABLE account ADD COLUMN first_seen_traffic_at DATETIME"))
            # Backfill: for accounts that already existed before this column did, we
            # have no record of their traffic at "first seen" — the safe choice is to
            # start the observation window NOW (baseline = current lifetime total),
            # not to guess. This makes every pre-existing account correctly report
            # "insufficient data" until it accumulates a few real days of *observed*
            # growth, rather than resurrecting the exact misattribution bug this
            # column exists to prevent.
            now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")
            conn.execute(
                text(
                    "UPDATE account SET first_seen_traffic = lifetime_used_traffic, "
                    "first_seen_traffic_at = :now WHERE first_seen_traffic_at IS NULL"
                ),
                {"now": now},
            )

        # Real billing bug, not a schema change: usage_baseline (what billable
        # usage is measured FROM) was never initialized when an account was
        # first discovered — it defaulted to 0, so the very first settle for
        # any account with real pre-existing Marzban history would bill its
        # ENTIRE lifetime usage, not just usage since this dashboard started
        # tracking it. usage_baseline_at IS NULL unambiguously identifies
        # accounts that have never been through a settle/reset AND predate the
        # fix (every account created after the fix gets usage_baseline_at set
        # immediately) — same safe policy as first_seen_traffic above: start
        # the baseline now rather than guess, so nothing gets retroactively
        # billed for history this system was never tracking.
        now2 = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")
        conn.execute(
            text(
                "UPDATE account SET usage_baseline = lifetime_used_traffic, "
                "usage_baseline_at = :now WHERE usage_baseline_at IS NULL"
            ),
            {"now": now2},
        )

        # Correction to the fix directly above: it turned out to be too
        # conservative. It assumed pre-existing usage MIGHT already have been
        # paid for outside this system, so it excluded ALL history up to the
        # moment it ran from billing — but for an operator whose whole reason
        # for adopting this dashboard was billing they'd been doing by hand,
        # that history was real, unpaid, and needed to show up as debt, not
        # get silently zeroed out. Reset usage_baseline back to 0 for every
        # account that has genuinely never been billed through this system —
        # this does NOT charge anyone by itself (settling is still a separate,
        # explicit operator action); it only corrects the "pending" preview to
        # reflect the true unbilled amount so the operator can decide what to
        # do with it. "Never been billed" is determined per account:
        #   - a group member: the group has never been settled
        #     (Group.last_settled_at IS NULL)
        #   - standalone (no group): no charge-type ledger entry has ever
        #     referenced this account_id (covers settle, reset-with-charge,
        #     and manual invoices alike — any of those means it's already
        #     been billed at least once, so its baseline is left alone)
        # Self-limiting, not a one-shot flag: once a group is genuinely
        # settled or a standalone account is genuinely charged, the
        # corresponding WHERE condition stops matching it, so this becomes a
        # no-op for that account on every subsequent startup.
        # Pure SQL update to avoid fetching all accounts into memory
        conn.execute(text("CREATE TABLE IF NOT EXISTS _migration_marker (key VARCHAR PRIMARY KEY, applied_at DATETIME)"))
        
        already_zeroed = conn.execute(
            text("SELECT 1 FROM _migration_marker WHERE key = 'zero_unbilled_usage_baseline'")
        ).first()
        if not already_zeroed:
            conn.execute(
                text(
                    """
                    UPDATE account
                    SET usage_baseline = 0
                    WHERE 
                        (group_id IS NOT NULL AND group_id IN (SELECT id FROM "group" WHERE last_settled_at IS NULL))
                        OR 
                        (group_id IS NULL AND id NOT IN (SELECT DISTINCT account_id FROM ledgerentry WHERE type = 'charge' AND account_id IS NOT NULL))
                    """
                )
            )
            now_zero = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")
            conn.execute(
                text("INSERT INTO _migration_marker (key, applied_at) VALUES ('zero_unbilled_usage_baseline', :now)"),
                {"now": now_zero},
            )

        # Billing basis changed from lifetime_used_traffic to used_traffic (see
        # Account.usage_baseline's docstring) — used_traffic matches exactly
        # what Marzban itself shows as an account's current usage, which is
        # what an operator looking at both screens side by side expects to
        # see reflected here; lifetime_used_traffic (a separate, still-shown
        # "all-time total" figure) survives Marzban resets but doesn't match
        # what Marzban displays as the primary number. This needs a genuine
        # one-time migration, not a self-limiting WHERE clause like the fixes
        # above: an account that's ALREADY been settled has a usage_baseline
        # value that was captured against the OLD field (lifetime_used_traffic)
        # and is meaningless compared against the NEW one (used_traffic) — it
        # must be re-baselined to used_traffic exactly once, and never again
        # (re-applying "baseline = used_traffic now" on every later startup
        # would silently erase any real usage accrued between a genuine settle
        # and the next restart). Never-settled accounts need no action here:
        # their baseline is already 0 from the fix above, which is correct
        # under either field (0 means "everything since account creation is
        # billable" regardless of which counter that's measured against).
        already_rebaselined = conn.execute(
            text("SELECT 1 FROM _migration_marker WHERE key = 'used_traffic_billing_basis'")
        ).first()
        if not already_rebaselined:
            # Pure SQL update to avoid memory bottleneck
            conn.execute(
                text(
                    """
                    UPDATE account
                    SET usage_baseline = used_traffic
                    WHERE 
                        (group_id IS NOT NULL AND group_id IN (SELECT id FROM "group" WHERE last_settled_at IS NOT NULL))
                        OR 
                        (group_id IS NULL AND id IN (SELECT DISTINCT account_id FROM ledgerentry WHERE type = 'charge' AND account_id IS NOT NULL))
                    """
                )
            )
            now3 = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")
            conn.execute(
                text("INSERT INTO _migration_marker (key, applied_at) VALUES ('used_traffic_billing_basis', :now)"),
                {"now": now3},
            )

        # prepay bills the PACKAGE (data_limit), not usage (see
        # services.billable_bytes) -- billed_data_limit tracks how much of
        # the CURRENT package has already been charged for, same role as
        # usage_baseline plays for payg. It's a brand-new column defaulting
        # to 0 for every row, which would make every prepay account's full
        # package show up as newly pending -- correct for one that's
        # genuinely never been charged, wrong for one already paid via a
        # manual invoice (or a group settle) before this column existed. Same
        # "never billed vs already billed" reasoning as the usage_baseline
        # fix above, reusing ever_charged_account_ids: a genuinely
        # never-billed account (or one in a never-settled group) is left at 0
        # (its full package correctly shows as pending); one that's already
        # been charged is set to its current data_limit (nothing further
        # pending until the package grows). Self-limiting: once set to a
        # nonzero value here, or by an actual settle, this stops matching it.
        # NOT self-limiting, despite the reasoning above: billed_data_limit
        # legitimately returns to 0 in normal operation - sync_job sets it
        # there the moment a queued plan activates, which is exactly how the
        # new package becomes billable. Re-running this on every startup then
        # marked that fresh package as already charged, so a restart between
        # an activation and a settle wrote the whole package off. It is a
        # backfill for rows that predate the column, so it runs once.
        if billed_data_limit_is_new:
            conn.execute(
                text(
                    """
                    UPDATE account
                    SET billed_data_limit = IFNULL(data_limit, 0)
                    WHERE billed_data_limit = 0
                    AND (
                        (group_id IS NOT NULL AND group_id IN (SELECT id FROM "group" WHERE last_settled_at IS NOT NULL))
                        OR 
                        (group_id IS NULL AND id IN (SELECT DISTINCT account_id FROM ledgerentry WHERE type = 'charge' AND account_id IS NOT NULL))
                    )
                    """
                )
            )

        # "Every account belongs to one person unless it's deliberately
        # grouped" -- customer_id was being treated as an optional admin step
        # (assign a customer before an account can be billed), leaving every
        # account sync discovers unowned until someone manually links one.
        # The operator's actual model is the reverse: an account IS its own
        # billing identity by default, a Group is the occasional exception.
        # sync_job.py now provisions a personal Customer for every NEW
        # account it discovers going forward; this backfills the accounts
        # that were already sitting unowned before that changed. Self-limiting
        # like the fixes above: once customer_id is set (here, or later by an
        # operator explicitly clearing it back to unassigned), this stops
        # matching that account.
        unowned = conn.execute(
            text("SELECT id, marzban_username FROM account WHERE customer_id IS NULL AND group_id IS NULL")
        ).all()
        if unowned:
            now4 = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")
            for account_id, username in unowned:
                result = conn.execute(
                    text("INSERT INTO customer (name, is_group_rep, created_at) VALUES (:name, 0, :now)"),
                    {"name": username, "now": now4},
                )
                conn.execute(
                    text("UPDATE account SET customer_id = :cid WHERE id = :aid"),
                    {"cid": result.lastrowid, "aid": account_id},
                )

        # first_seen_traffic (the baseline the monthly-average-usage estimate
        # in services.monthly_avg_usage is measured from) is meant to be
        # frozen forever once set — but if lifetime_used_traffic ever drops
        # below it (a reset made directly in Marzban, an auto-activated next
        # plan, or anything else — see sync_job.py's own comment on the
        # matching going-forward fix), the baseline stays stuck ABOVE the
        # current counter, and max(0, lifetime_used_traffic -
        # first_seen_traffic) clamps to 0 and never recovers: the account
        # reads as using almost nothing no matter how much it actually uses,
        # forever. sync_job.py now detects and re-baselines this the moment
        # it happens going forward, but that only fires on a NEW drop — an
        # account already stuck in this state (bug reported 2026-09-16) needs
        # a one-time nudge to un-stick, since no further drop will ever be
        # detected for it while it's already sitting above the counter.
        # Self-limiting by construction: once re-baselined, first_seen_traffic
        # is no longer above lifetime_used_traffic, so this stops matching
        # that account on every later startup — no _migration_marker needed.
        conn.execute(
            text(
                """
                UPDATE account
                SET first_seen_traffic = lifetime_used_traffic,
                    first_seen_traffic_at = :now
                WHERE first_seen_traffic > lifetime_used_traffic
                """
            ),
            {"now": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")},
        )

        # index=True on a model column only becomes a real index via
        # create_all()'s CREATE TABLE — which is skipped entirely for a table
        # that already exists (same reason schema changes need the ALTER TABLE
        # calls above). Every column below already has index=True in
        # models.py; CREATE INDEX IF NOT EXISTS is what actually applies that
        # to a database that had the table before the column was marked
        # indexed. Names match SQLAlchemy's own `ix_<table>_<column>`
        # convention so a fresh database (where create_all did create these)
        # doesn't end up with a second, differently-named duplicate.
        conn.execute(text('CREATE INDEX IF NOT EXISTS ix_group_representative_customer_id ON "group" (representative_customer_id)'))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_account_customer_id ON account (customer_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_account_group_id ON account (group_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ledgerentry_type ON ledgerentry (type)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ledgerentry_date ON ledgerentry (date)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ledgerentry_customer_id ON ledgerentry (customer_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ledgerentry_group_id ON ledgerentry (group_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ledgerentry_account_id ON ledgerentry (account_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_accountevent_account_id ON accountevent (account_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_accountevent_date ON accountevent (date)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_onlinesnapshot_recorded_at ON onlinesnapshot (recorded_at)"))

        # GB figures on charge rows (see models.LedgerEntry.gb_amount /
        # consumed_gb). Nullable, no backfill: rows predating these columns
        # keep NULL, which every reader treats as "unknown" — never as zero.
        # A best-effort parse of the note text would put wrong numbers on old
        # financial rows; an honest blank can't.
        existing_ledger = {row[1] for row in conn.execute(text("PRAGMA table_info(ledgerentry)"))}
        if existing_ledger and "gb_amount" not in existing_ledger:
            conn.execute(text("ALTER TABLE ledgerentry ADD COLUMN gb_amount FLOAT"))
        if existing_ledger and "consumed_gb" not in existing_ledger:
            conn.execute(text("ALTER TABLE ledgerentry ADD COLUMN consumed_gb FLOAT"))
        if existing_ledger and "consumed_amount" not in existing_ledger:
            conn.execute(text("ALTER TABLE ledgerentry ADD COLUMN consumed_amount FLOAT"))
        if existing_ledger and "created_by" not in existing_ledger:
            # Operator attribution (see models.LedgerEntry.created_by) — NULL
            # on rows predating it: we cannot reconstruct who posted what
            # before this column existed, and a guessed username would be
            # worse than an honest blank.
            conn.execute(text("ALTER TABLE ledgerentry ADD COLUMN created_by VARCHAR"))
        if existing_ledger and "voided_at" not in existing_ledger:
            # Void stamp (2026-10-24, see models.LedgerEntry's void block) —
            # NULL for every existing row, which is correct: nothing was ever
            # voided before this existed. voided_by/void_reason ride the same
            # startup so the three can never be partially present.
            conn.execute(text("ALTER TABLE ledgerentry ADD COLUMN voided_at DATETIME"))
            conn.execute(text("ALTER TABLE ledgerentry ADD COLUMN voided_by VARCHAR"))
            conn.execute(text("ALTER TABLE ledgerentry ADD COLUMN void_reason VARCHAR"))

        # shopbindclaim is a genuinely NEW table (create_all mints it on any
        # DB that lacks it) — nothing to ALTER; this comment is the marker that
        # the 2026-10-24 bind-by-identity feature intentionally ships no
        # column migration on the live shopuser/customer tables.
        existing_event = {row[1] for row in conn.execute(text("PRAGMA table_info(accountevent)"))}
        if existing_event and "created_by" not in existing_event:
            conn.execute(text("ALTER TABLE accountevent ADD COLUMN created_by VARCHAR"))

        # queuedplan itself is a genuinely new table (created by create_all on
        # any DB that doesn't have it yet), but billing_mode was added to the
        # model AFTER that table first shipped — same "existing table, new
        # column" gap as everything else in this function. `existing_queued_plan`
        # comes back empty (not an error) on a DB where the table doesn't
        # exist yet either, so this is a no-op there too: create_all will make
        # the table with the column already in it.
        existing_queued_plan = {row[1] for row in conn.execute(text("PRAGMA table_info(queuedplan)"))}
        if existing_queued_plan and "billing_mode" not in existing_queued_plan:
            conn.execute(text("ALTER TABLE queuedplan ADD COLUMN billing_mode VARCHAR"))

        # Same gap, same fix: last_payg_monthly_settlement was added to
        # AppSettings after that (single-row) table already existed on any
        # deployed server. monthlysettlementbatch itself needs no entry here
        # — it's a genuinely new table, create_all handles it.
        existing_app_settings = {row[1] for row in conn.execute(text("PRAGMA table_info(appsettings)"))}
        if existing_app_settings and "last_payg_monthly_settlement" not in existing_app_settings:
            conn.execute(text("ALTER TABLE appsettings ADD COLUMN last_payg_monthly_settlement VARCHAR"))

        # Shop-bot customer link (2026-10-01): three nullable columns plus an
        # index each, same guarded pattern as the delegate invite block above
        # — nullable adds only, no table rebuild (SQLite ALTER TABLE ADD
        # COLUMN with no NOT NULL needs none). NULL shop_user_id = not
        # linked; a row with shop_link_token set is a PENDING invite (see
        # models.Customer's shop-link section).
        if existing_customer and "shop_user_id" not in existing_customer:
            conn.execute(text("ALTER TABLE customer ADD COLUMN shop_user_id INTEGER"))
        if existing_customer:
            # Re-run whenever the table exists, column or not — same "the
            # index must exist whenever the column does" rule as ix_customer_kind.
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_customer_shop_user_id ON customer (shop_user_id)"))
        if existing_customer and "shop_link_token" not in existing_customer:
            conn.execute(text("ALTER TABLE customer ADD COLUMN shop_link_token VARCHAR"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_customer_shop_link_token ON customer (shop_link_token)"))
        if existing_customer and "shop_link_expires_at" not in existing_customer:
            conn.execute(text("ALTER TABLE customer ADD COLUMN shop_link_expires_at DATETIME"))
        if existing_customer and "shop_link_linked_at" not in existing_customer:
            conn.execute(text("ALTER TABLE customer ADD COLUMN shop_link_linked_at DATETIME"))

        # Delegate invite links (2026-10-01): two new nullable columns, plus a
        # table REBUILD to make telegram_id nullable — SQLite cannot change a
        # column's nullability in place, so the standard copy-out/copy-back
        # rebuild is the only way. A PENDING invite row carries
        # telegram_id=NULL + claim_token/claim_expires_at (see models.Delegate's
        # docstring); the live production table is empty today, but dev DBs with
        # real delegate rows must survive this too, hence the full copy.
        delegate_cols = conn.execute(text("PRAGMA table_info(delegate)")).fetchall()
        existing_delegate = {row[1] for row in delegate_cols}
        if existing_delegate:
            if "claim_token" not in existing_delegate:
                conn.execute(text("ALTER TABLE delegate ADD COLUMN claim_token VARCHAR"))
                conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_delegate_claim_token ON delegate (claim_token)"))
            if "claim_expires_at" not in existing_delegate:
                conn.execute(text("ALTER TABLE delegate ADD COLUMN claim_expires_at DATETIME"))

            telegram_id_col = next((row for row in delegate_cols if row[1] == "telegram_id"), None)
            # PRAGMA table_info columns: (cid, name, type, notnull, dflt_value, pk).
            # The rebuild is guarded on the LIVE nullability, not on "some old
            # schema existed" — once it has run once, notnull is 0 and this
            # branch is a no-op on every later startup.
            if telegram_id_col is not None and telegram_id_col[3]:
                # Generated from the CURRENT model so it can never drift from
                # what create_all() would make on a fresh database.
                new_ddl = str(
                    CreateTable(models.Delegate.__table__)
                    .compile(dialect=sqlite_dialect.dialect())
                ).strip() + ";"
                new_columns = [c.name for c in models.Delegate.__table__.columns]
                # Copy every column that exists on BOTH sides, in the model's
                # order: on a pre-invite DB the two new columns don't exist on
                # the old table and stay NULL, which is exactly the PENDING-
                # free, fully-claimed state those rows were in anyway.
                copy_columns = [c for c in new_columns if c in existing_delegate]
                conn.execute(text("DROP TABLE IF EXISTS delegate_new"))
                conn.execute(text(new_ddl.replace(f"CREATE TABLE delegate (", "CREATE TABLE delegate_new (", 1)))
                conn.execute(text(
                    f"INSERT INTO delegate_new ({', '.join(copy_columns)}) "
                    f"SELECT {', '.join(copy_columns)} FROM delegate"
                ))
                conn.execute(text("DROP TABLE delegate"))
                conn.execute(text("ALTER TABLE delegate_new RENAME TO delegate"))
                # DROP TABLE took the old indexes with it — recreate every
                # indexed column's index, names matching SQLAlchemy's own
                # ix_<table>_<column> convention (same reasoning as the index
                # block further up).
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_delegate_customer_id ON delegate (customer_id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_delegate_group_id ON delegate (group_id)"))
                conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_delegate_telegram_id ON delegate (telegram_id)"))
                conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_delegate_claim_token ON delegate (claim_token)"))


def _run_shop_migrations() -> None:
    """Columns added to shop tables after they were first deployed.

    Separate from _run_lightweight_migrations only for readability — same
    rules apply (AGENTS.md §4.7): create_all() never ALTERs an existing table,
    so every one of these is a real statement that has to run, and every one
    is a no-op once its column exists.

    All of these support the order-first purchase flow. The old flow made a
    customer fund a wallet before choosing anything; these columns let a
    payment be bound to the plan it was sent for.
    """
    with engine.begin() as conn:
        user_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(shopuser)"))}
        if user_cols and "trial_taken_at" not in user_cols:
            conn.execute(text("ALTER TABLE shopuser ADD COLUMN trial_taken_at DATETIME"))

        topup_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(shoptopup)"))}
        if topup_cols and "for_debt" not in topup_cols:
            # Council 2026-10-24 routed-books debt payment: receipts the
            # customer designated as «پرداخت بدهی» — approved ones post a
            # ledger credit instead of wallet credit. NULL/0 for every
            # existing row: all historical top-ups were wallet credits.
            conn.execute(text("ALTER TABLE shoptopup ADD COLUMN for_debt BOOLEAN NOT NULL DEFAULT 0"))
        if topup_cols and "order_id" not in topup_cols:
            conn.execute(text("ALTER TABLE shoptopup ADD COLUMN order_id INTEGER"))
        if topup_cols and "reference_code" not in topup_cols:
            conn.execute(text("ALTER TABLE shoptopup ADD COLUMN reference_code VARCHAR"))
            # No backfill. A reference code exists so the CUSTOMER can quote it;
            # inventing one for a payment they were never told about would put a
            # code in the operator's dashboard that the customer has never seen.
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_shoptopup_reference_code ON shoptopup (reference_code)"))
        if topup_cols:
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_shoptopup_order_id ON shoptopup (order_id)"))

        settings_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(shopsettings)"))}
        account_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(account)"))}
        if account_cols and "service_name" not in account_cols:
            # The customer's own nickname for a service, set from the shop bot.
            conn.execute(text("ALTER TABLE account ADD COLUMN service_name VARCHAR"))
        if settings_cols and "shop_inbound_tags" not in settings_cols:
            # JSON-encoded list of Marzban inbound tags the shop puts into its
            # created accounts (see ShopSettings.shop_inbound_tags). NULL =
            # unselected = Marzban's own panel defaults.
            conn.execute(text("ALTER TABLE shopsettings ADD COLUMN shop_inbound_tags TEXT"))
        if settings_cols and "provisional_enabled" not in settings_cols:
            # Defaults ON for an existing shop: it only ever ADDS a small
            # service to a customer who has already sent a receipt, and an
            # operator who doesn't want it can switch it off on the Shop page.
            conn.execute(text("ALTER TABLE shopsettings ADD COLUMN provisional_enabled BOOLEAN NOT NULL DEFAULT 1"))
            conn.execute(text("ALTER TABLE shopsettings ADD COLUMN provisional_gb FLOAT NOT NULL DEFAULT 1.0"))
            conn.execute(text("ALTER TABLE shopsettings ADD COLUMN provisional_hours INTEGER NOT NULL DEFAULT 24"))

        order_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(shoporder)"))}
        if order_cols and "is_provisional" not in order_cols:
            conn.execute(text("ALTER TABLE shoporder ADD COLUMN is_provisional BOOLEAN NOT NULL DEFAULT 0"))
        if order_cols and "expiry_warned_at" not in order_cols:
            conn.execute(text("ALTER TABLE shoporder ADD COLUMN expiry_warned_at DATETIME"))
        if order_cols and "usage_warned_at" not in order_cols:
            conn.execute(text("ALTER TABLE shoporder ADD COLUMN usage_warned_at DATETIME"))
        if order_cols and "ended_warned_at" not in order_cols:
            conn.execute(text("ALTER TABLE shoporder ADD COLUMN ended_warned_at DATETIME"))
        if order_cols and "extends_account_id" not in order_cols:
            conn.execute(text("ALTER TABLE shoporder ADD COLUMN extends_account_id INTEGER"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_shoporder_extends_account_id ON shoporder (extends_account_id)"))
        if order_cols and "target_data_limit" not in order_cols:
            conn.execute(text("ALTER TABLE shoporder ADD COLUMN target_data_limit INTEGER"))
        if order_cols and "target_expire" not in order_cols:
            conn.execute(text("ALTER TABLE shoporder ADD COLUMN target_expire INTEGER"))
        if order_cols and "requested_username" not in order_cols:
            conn.execute(text("ALTER TABLE shoporder ADD COLUMN requested_username VARCHAR"))
        if order_cols and "service_name" not in order_cols:
            conn.execute(text("ALTER TABLE shoporder ADD COLUMN service_name VARCHAR"))
        if order_cols and "target_account_id" not in order_cols:
            conn.execute(text("ALTER TABLE shoporder ADD COLUMN target_account_id INTEGER"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_shoporder_target_account_id ON shoporder (target_account_id)"))
        if order_cols and "force_new_service" not in order_cols:
            conn.execute(text("ALTER TABLE shoporder ADD COLUMN force_new_service BOOLEAN NOT NULL DEFAULT 0"))
        if order_cols and "auto_renewed" not in order_cols:
            conn.execute(text("ALTER TABLE shoporder ADD COLUMN auto_renewed BOOLEAN NOT NULL DEFAULT 0"))
        if topup_cols and "overdue_notified_at" not in topup_cols:
            conn.execute(text("ALTER TABLE shoptopup ADD COLUMN overdue_notified_at DATETIME"))
        if topup_cols and "receipt_text" not in topup_cols:
            conn.execute(text("ALTER TABLE shoptopup ADD COLUMN receipt_text VARCHAR"))

        settings_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(shopsettings)"))}
        if settings_cols:
            for column, ddl in [
                ("shop_name", "ALTER TABLE shopsettings ADD COLUMN shop_name VARCHAR"),
                ("support_handle", "ALTER TABLE shopsettings ADD COLUMN support_handle VARCHAR"),
                ("approval_eta_minutes",
                 "ALTER TABLE shopsettings ADD COLUMN approval_eta_minutes INTEGER NOT NULL DEFAULT 30"),
                # Trial defaults to OFF on an existing shop even though it is the
                # single highest-value change here: turning on free accounts
                # under an operator who hasn't been told is not a migration's
                # decision to make.
                ("trial_enabled", "ALTER TABLE shopsettings ADD COLUMN trial_enabled BOOLEAN NOT NULL DEFAULT 0"),
                ("trial_gb", "ALTER TABLE shopsettings ADD COLUMN trial_gb FLOAT NOT NULL DEFAULT 1.0"),
                ("trial_hours", "ALTER TABLE shopsettings ADD COLUMN trial_hours INTEGER NOT NULL DEFAULT 24"),
                # Same reasoning as trial_enabled above: off by default on an
                # existing shop, and no rate until the operator sets one.
                ("payg_enabled", "ALTER TABLE shopsettings ADD COLUMN payg_enabled BOOLEAN NOT NULL DEFAULT 0"),
                ("payg_rate_per_gb", "ALTER TABLE shopsettings ADD COLUMN payg_rate_per_gb INTEGER"),
            ]:
                if column not in settings_cols:
                    conn.execute(text(ddl))


def init_db() -> None:
    SQLModel.metadata.create_all(engine)
    if settings.database_url.startswith("sqlite"):
        _run_lightweight_migrations()
        _run_shop_migrations()


def get_session():
    with Session(engine) as session:
        yield session
