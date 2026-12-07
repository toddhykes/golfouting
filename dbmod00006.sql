-- Newest entry wins for live scores (run once in the Supabase SQL editor).
--
-- Without this, whichever save reaches the server LAST wins. A phone that was out
-- of signal sends its scores when it reconnects, and an older score can overwrite a
-- correction someone else made in the meantime. With this, a save that is older
-- than what is already stored for that hole is ignored, so the newest entry stays.
--
-- Safe to run more than once. To undo:
--   drop trigger if exists live_scores_keep_newest on live_scores;
--   drop function if exists live_scores_keep_newest();

create or replace function live_scores_keep_newest()
returns trigger
language plpgsql
as $$
begin
  if new.updated_at is not null
     and old.updated_at is not null
     and new.updated_at::timestamptz < old.updated_at::timestamptz then
    return null;   -- older than what's stored: keep the stored value
  end if;
  return new;
end;
$$;

drop trigger if exists live_scores_keep_newest on live_scores;
create trigger live_scores_keep_newest
  before update on live_scores
  for each row execute function live_scores_keep_newest();
