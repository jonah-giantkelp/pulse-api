-- Automatic relink writes its outcome to sync_log so the admin artist view
-- shows "bandsintown: 12345-foo → 67890-foo" next to the run that did it.
alter table sync_log drop constraint if exists sync_log_status_check;
alter table sync_log add constraint sync_log_status_check
  check (status in ('success', 'error', 'skipped', 'relinked', 'unlinked'));
