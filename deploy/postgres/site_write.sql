-- The site's one write: "Mark as sent" on the Notices page (D-0211, 2B; web/app.py notice_sent).
--
-- Run once, as the database owner or a superuser, in database agol. The cluster change itself (the role's password in a
-- Secret, the web Deployment's environment) is in kubernetes-config; this file is what that change runs.
--
-- Why a schema of its own: schema ledger is replaced whole by every copy from the workstation (tools/ledger_pg.py), so
-- a row the site put there would be lost. site_write is an inbox: tools/notice.py copies its rows into the ledger
-- (pull), and the site shows a site row only until the ledger has one for that batch.
--
-- Why a role of its own: agol_site stays read-only (default_transaction_read_only, pg_read_all_data). agol_site_write
-- may only read and add rows to these two tables: no UPDATE, no DELETE, no other schema. agol_site and agol_ledger read
-- them through pg_read_all_data.

CREATE ROLE agol_site_write LOGIN PASSWORD :'site_write_password';   -- psql -v site_write_password=...

CREATE SCHEMA IF NOT EXISTS site_write;
REVOKE ALL ON SCHEMA site_write FROM PUBLIC;
GRANT USAGE ON SCHEMA site_write TO agol_site_write;

-- One row per recipient of a batch the site recorded (the list that was due when "Mark as sent" was pressed; its batch
-- id is a hash of that list, so it is the file that was downloaded). Same columns as the ledger's DELETE_Notice.
CREATE TABLE IF NOT EXISTS site_write.notice_export (
    batch_id        text        NOT NULL,
    exported_at     timestamptz NOT NULL DEFAULT now(),
    role            text        NOT NULL CHECK (role IN ('student', 'supervisor')),
    account_key     text        NOT NULL,
    recipient_email text,
    student_email   text,
    entra_status    text,
    items           integer,
    groups_owned    integer,
    feature_gb      double precision,
    file_gb         double precision,
    rule            text,
    recorded_by     text        NOT NULL
);

-- One row per batch: the day it was sent, and its deadline (that day plus 30). A batch is sent once.
CREATE TABLE IF NOT EXISTS site_write.notice_sent (
    batch_id    text        PRIMARY KEY,
    sent_on     date        NOT NULL,
    deadline    date        NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    recorded_by text        NOT NULL
);

GRANT SELECT, INSERT ON site_write.notice_export, site_write.notice_sent TO agol_site_write;
