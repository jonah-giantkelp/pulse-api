-- Admin layer: admin flag, error explanations, source health views.

alter table user_approvals add column if not exists is_admin boolean not null default false;

-- One row per distinct error *shape* (message with ids/urls/numbers stripped).
-- The sentence is written once (rule or AI) and reused for every matching row.
create table if not exists error_explanations (
    shape_hash text primary key,
    shape text not null,
    source text,
    sentence text not null,
    severity text not null default 'unknown'
        check (severity in ('stale_id','blocked','rate_limited','transient','bug','unknown')),
    origin text not null default 'rule' check (origin in ('rule','ai','manual')),
    created_at timestamptz not null default now()
);

alter table sync_log add column if not exists error_shape text;
create index if not exists idx_sync_log_source_time on sync_log(source, synced_at desc);
create index if not exists idx_sync_log_shape on sync_log(error_shape) where error_shape is not null;

-- Per artist × source: latest outcome plus 7-day counts.
create or replace view artist_source_health as
with latest as (
    select distinct on (artist_id, source)
        artist_id, source, status, synced_at, events_found, error_message, error_shape
    from sync_log
    order by artist_id, source, synced_at desc
),
week as (
    select artist_id, source,
           count(*) as attempts_7d,
           count(*) filter (where status = 'error') as errors_7d
    from sync_log
    where synced_at > now() - interval '7 days'
    group by artist_id, source
)
select l.artist_id, l.source,
       l.status as last_status, l.synced_at as last_at, l.events_found as last_events,
       l.error_message as last_error_raw, e.sentence as last_error_sentence, e.severity,
       coalesce(w.attempts_7d, 0) as attempts_7d, coalesce(w.errors_7d, 0) as errors_7d
from latest l
left join week w using (artist_id, source)
left join error_explanations e on e.shape_hash = l.error_shape;

-- Per source × day: attempts, errors, events.
create or replace view system_source_health as
select source,
       (synced_at at time zone 'Europe/London')::date as day,
       count(*) as attempts,
       count(*) filter (where status = 'error') as errors,
       coalesce(sum(events_found), 0) as events
from sync_log
group by source, day;

-- 'budget' severity: paid quota exhausted (RapidAPI 429s mean this, not rate limiting).
alter table error_explanations drop constraint if exists error_explanations_severity_check;
alter table error_explanations add constraint error_explanations_severity_check
    check (severity in ('stale_id','blocked','rate_limited','budget','transient','bug','unknown'));
