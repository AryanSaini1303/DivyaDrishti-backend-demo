-- ============================================================
-- Jhaskcom — Divya Drishti sign-in check
-- Run once in the Supabase SQL editor (Jhaskcom project).
--
-- Divya Drishti lets only active super_admin users sign in (with Google).
-- Its database role, divya_drishti_ro, can't read public.users (no emails
-- or other personal data), so this function answers just one question —
-- "is this email an active super_admin?" — and returns the id and name
-- when it is. Nobody else may call it: anon and authenticated lose
-- EXECUTE, so it can't be probed through the public API.
-- ============================================================

create or replace function public.divya_drishti_admin_lookup(p_email text)
returns table (id uuid, full_name text)
language sql
stable
security definer
set search_path = public
as $$
  select u.id, u.full_name::text
  from public.users u
  where lower(u.email) = lower(btrim(p_email))
    and u.role = 'super_admin'
    and u.is_active = true
  limit 1
$$;

revoke all on function public.divya_drishti_admin_lookup(text) from public, anon, authenticated;
grant execute on function public.divya_drishti_admin_lookup(text) to divya_drishti_ro;

-- check: one row for an active super-admin's email, none for anyone else
--   set role divya_drishti_ro;
--   select * from public.divya_drishti_admin_lookup('you@example.com');
--   reset role;
