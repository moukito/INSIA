alter table public.tasks
  add column if not exists source_email_id bigint;

create unique index if not exists tasks_user_source_email_unique_idx
  on public.tasks (user_id, source_email_id)
  where source_email_id is not null;
