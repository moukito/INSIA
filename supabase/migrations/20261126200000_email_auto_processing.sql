alter table public.schedule_items
  add column if not exists source_email_id bigint;

create unique index if not exists schedule_user_source_email_unique_idx
  on public.schedule_items (user_id, source_email_id)
  where source_email_id is not null;

create table if not exists public.email_auto_sync_state (
  user_id uuid primary key references auth.users (id) on delete cascade,
  uid_validity text not null,
  last_uid bigint not null default 0,
  updated_at timestamptz not null default now()
);

alter table public.email_auto_sync_state enable row level security;

create policy "Users read their email auto sync state"
  on public.email_auto_sync_state for select to authenticated
  using (user_id = (select auth.uid()));

create policy "Users create their email auto sync state"
  on public.email_auto_sync_state for insert to authenticated
  with check (user_id = (select auth.uid()));

create policy "Users update their email auto sync state"
  on public.email_auto_sync_state for update to authenticated
  using (user_id = (select auth.uid()))
  with check (user_id = (select auth.uid()));

grant select, insert, update on public.email_auto_sync_state to authenticated;
