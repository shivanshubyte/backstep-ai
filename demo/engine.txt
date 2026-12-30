-- Backstep: undo for anything that writes to Postgres. Plain PL/pgSQL, no extension, safe to re-run.
--
--   select backstep.protect();                     start recording every table (new ones are picked up by run())
--   select backstep.begin_action('agent', 'why');  returns an action id; changes on this connection belong to it
--   select backstep.run('any sql');                run SQL so that even DROP TABLE can be undone
--   select backstep.preview('any sql');            what would it do? runs it for real, then rolls it back
--   select backstep.undo(array[7, 8]);             undo those actions, keeping everyone else's later changes
--   select backstep.undo(array[9]);                an undo is an action too, so undoing it is redo
do $$ begin
    if current_user = 'backstep' then      -- Postgres would put this user's own new tables into our schema ("$user" comes first in search_path)
        raise exception 'Backstep cannot be installed by a database user named "backstep". Use another user name.';
    end if;
end $$;
create schema if not exists backstep;

create table if not exists backstep.actions (
    id        bigserial primary key,
    at        timestamptz not null default clock_timestamp(),
    actor     text not null,
    summary   text not null default '',
    kind      text not null default 'act' check (kind in ('act', 'undo', 'part')),
    parent    bigint references backstep.actions(id) on delete cascade,   -- an undo is made of one part per action it undoes
    undoes    bigint[] not null default '{}',
    undone_by bigint references backstep.actions(id)
);

-- One row per row changed, by anyone. action is null for changes made outside an action (your app, your team).
-- Images are json, not jsonb: json keeps the exact text of numbers and nested json columns.
create table if not exists backstep.changes (
    id     bigserial primary key,
    at     timestamptz not null default clock_timestamp(),
    action bigint references backstep.actions(id) on delete cascade,
    rel    oid not null,
    tab    text not null,
    op     "char" not null,
    before json,
    after  json
);
create index if not exists changes_action on backstep.changes (action);
create index if not exists changes_rel on backstep.changes (rel, id);

-- Schema changes, as steps that reverse them.
create table if not exists backstep.schema_steps (
    id     bigserial primary key,
    action bigint not null references backstep.actions(id) on delete cascade,
    seq    integer not null,           -- undo runs these in ascending order
    what   text not null,
    step   jsonb not null
);

-- A connection belongs to an action directly (backstep.action), or through a session whose current action changes over time
-- (backstep.session). Both can be set from outside with PGOPTIONS, which psql, psycopg, node-postgres and others honour.
create table if not exists backstep.sessions (session text primary key, action bigint);

create or replace function backstep.current_action() returns bigint language sql stable security definer set search_path = pg_catalog as
$$ select coalesce(nullif(current_setting('backstep.action', true), '')::bigint, (select action from backstep.sessions where session = nullif(current_setting('backstep.session', true), ''))) $$;

create or replace function backstep.begin_action(actor text, summary text default '', local boolean default false) returns bigint
language plpgsql security definer set search_path = pg_catalog as $$
declare a bigint;
begin
    insert into backstep.actions (actor, summary) values (actor, summary) returning id into a;
    perform set_config('backstep.action', a::text, local);
    return a;
end $$;

create or replace function backstep.end_action() returns void language sql as
$$ select set_config('backstep.action', '', false) $$;

-- ------------------------------------------------------------------ recording

create or replace function backstep.record() returns trigger
language plpgsql security definer set search_path = pg_catalog set timezone = 'UTC' set intervalstyle = 'iso_8601' set bytea_output = 'hex' set extra_float_digits = 1 as $$
#variable_conflict use_variable
declare a bigint := backstep.current_action();
begin
    if current_setting('backstep.pause', true) = 'on' then return null; end if;
    if tg_op = 'TRUNCATE' then
        execute format('insert into backstep.changes (action, rel, tab, op, before) select $1, $2, $3, ''D'', row_to_json(t.*) from only %I.%I t',
                       tg_table_schema, tg_table_name) using a, tg_relid, format('%I.%I', tg_table_schema, tg_table_name);
        return null;
    end if;
    if tg_level = 'STATEMENT' then          -- whole statements at once: far cheaper than one call per row
        if tg_op = 'DELETE' then
            insert into backstep.changes (action, rel, tab, op, before) select a, tg_relid, format('%I.%I', tg_table_schema, tg_table_name), 'D', row_to_json(t.*) from backstep_rows_seen t;
        else
            insert into backstep.changes (action, rel, tab, op, after) select a, tg_relid, format('%I.%I', tg_table_schema, tg_table_name), 'I', row_to_json(t.*) from backstep_rows_seen t;
        end if;
        return null;
    end if;
    if tg_op = 'UPDATE' and old is not distinct from new then
        return null;
    end if;
    insert into backstep.changes (action, rel, tab, op, before, after)
    values (a, tg_relid, format('%I.%I', tg_table_schema, tg_table_name), left(tg_op, 1)::"char",
            case when tg_op <> 'INSERT' then row_to_json(old) end, case when tg_op <> 'DELETE' then row_to_json(new) end);
    return null;
end $$;

create or replace function backstep.user_tables() returns table (rel oid, sch name, tab name) language sql stable as $$
    select c.oid, n.nspname, c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace
    where c.relkind = 'r' and c.relpersistence <> 't' and n.nspname !~ '^(pg_|information_schema$|backstep)'
      and not exists (select 1 from pg_depend d where d.classid = 'pg_class'::regclass and d.objid = c.oid and d.deptype = 'e')
$$;

-- Attach the recorder to every user table that lacks it. "always" keeps it on while undo has other triggers switched off.
create or replace function backstep.protect() returns integer language plpgsql as $$
declare t record; n integer := 0; x record;
begin
    for t in select u.*, c.relispartition or exists (select 1 from pg_inherits where inhrelid = u.rel) as child from backstep.user_tables() u join pg_class c on c.oid = u.rel
             where not exists (select 1 from pg_trigger g where g.tgrelid = u.rel and g.tgname = 'backstep_truncate') loop
        for x in select * from (values ('backstep_insert', 'after insert', 'referencing new table as backstep_rows_seen'), ('backstep_delete', 'after delete', 'referencing old table as backstep_rows_seen'),
                                       ('backstep_update', 'after update', null), ('backstep_truncate', 'before truncate', '')) v(name, event, seen) loop
            execute format('create trigger %I %s on %I.%I %s for each %s execute function backstep.record()', x.name, x.event, t.sch, t.tab, case when not t.child then x.seen end,
                           case when x.name = 'backstep_truncate' or (x.seen <> '' and not t.child) then 'statement' else 'row' end);
            execute format('alter table %I.%I enable always trigger %I', t.sch, t.tab, x.name);
        end loop;
        n := n + 1;
    end loop;
    return n;
end $$;

create or replace function backstep.unprotect() returns void language plpgsql as $$
declare t record;
begin
    for t in select u.sch, u.tab, g.tgname from backstep.user_tables() u join pg_trigger g on g.tgrelid = u.rel where g.tgname like 'backstep\_%' loop
        execute format('drop trigger %I on %I.%I', t.tgname, t.sch, t.tab);
    end loop;
end $$;

-- Row changes are recorded however they are made, but a dropped table can only be kept if it goes through run(). So on an agent's
-- connection, a DROP or a column type change made any other way is stopped with directions. Needs superuser; returns false without it.
create or replace function backstep.stop_untracked() returns event_trigger language plpgsql as $$
declare o record;
begin
    if current_setting('backstep.inside', true) = 'on' or backstep.current_action() is null then return; end if;
    if tg_event = 'table_rewrite' then
        if pg_event_trigger_table_rewrite_reason() & 4 = 4 then
            raise exception 'Backstep stopped this: changing a column type here could not be undone.' using hint = 'Run the same statement with: backstep sql "..."  (or the sql tool)';
        end if;
        return;
    end if;
    for o in select * from pg_event_trigger_dropped_objects() where object_type in ('table', 'table column') and schema_name !~ '^pg_' and not is_temporary loop
        raise exception 'Backstep stopped this: dropping % here could not be undone.', o.object_identity using hint = 'Run the same statement with: backstep sql "..."  (or the sql tool)';
    end loop;
end $$;

create or replace function backstep.guard() returns boolean language plpgsql as $$
begin
    drop event trigger if exists backstep_guard_drop;
    drop event trigger if exists backstep_guard_rewrite;
    create event trigger backstep_guard_drop on sql_drop execute function backstep.stop_untracked();
    create event trigger backstep_guard_rewrite on table_rewrite execute function backstep.stop_untracked();
    return true;
exception when insufficient_privilege then return false;
end $$;

-- ------------------------------------------------------------------ the shape of the schema

-- Every schema object we know how to put back, keyed by oid, with the SQL that defines it. Comparing the shape before and
-- after a statement tells us what it did to the schema, whatever the statement was.
create or replace function backstep.shape() returns table (kind text, id text, tab oid, name text, def text, extra jsonb)
language sql stable set search_path = pg_catalog as $$
    select 'table', u.rel::text, u.rel, format('%I.%I', u.sch, u.tab), null, jsonb_build_object('schema', u.sch, 'table', u.tab) from backstep.user_tables() u
    union all
    select 'column', a.attrelid || '.' || a.attnum, a.attrelid, a.attname, format_type(a.atttypid, a.atttypmod),
           jsonb_build_object('notnull', a.attnotnull, 'default', case when a.attgenerated = '' then pg_get_expr(d.adbin, d.adrelid) end,
                              'generated', case when a.attgenerated <> '' then pg_get_expr(d.adbin, d.adrelid) end, 'identity', a.attidentity)
    from backstep.user_tables() u join pg_attribute a on a.attrelid = u.rel and a.attnum > 0 and not a.attisdropped
         left join pg_attrdef d on d.adrelid = a.attrelid and d.adnum = a.attnum
    union all
    select 'constraint', k.oid::text, k.conrelid, k.conname, pg_get_constraintdef(k.oid), jsonb_build_object('type', k.contype, 'ref', k.confrelid::text)
    from pg_constraint k join backstep.user_tables() u on u.rel = k.conrelid where k.contype in ('p', 'u', 'f', 'c', 'x')
    union all
    select 'index', i.indexrelid::text, i.indrelid, i.indexrelid::regclass::text, pg_get_indexdef(i.indexrelid), '{}'
    from pg_index i join backstep.user_tables() u on u.rel = i.indrelid where not exists (select 1 from pg_constraint k where k.conindid = i.indexrelid)
    union all
    select 'trigger', g.oid::text, g.tgrelid, g.tgname, pg_get_triggerdef(g.oid), '{}'
    from pg_trigger g join backstep.user_tables() u on u.rel = g.tgrelid where not g.tgisinternal and g.tgname not like 'backstep\_%'
    union all
    select case c.relkind when 'm' then 'matview' else 'view' end, c.oid::text, c.oid, format('%I.%I', n.nspname, c.relname), pg_get_viewdef(c.oid), '{}'
    from pg_class c join pg_namespace n on n.oid = c.relnamespace where c.relkind in ('v', 'm') and n.nspname !~ '^(pg_|information_schema$|backstep)'
      and not exists (select 1 from pg_depend d where d.classid = 'pg_class'::regclass and d.objid = c.oid and d.deptype = 'e')
    union all
    select 'function', p.oid::text, null, p.oid::regprocedure::text, pg_get_functiondef(p.oid), '{}'
    from pg_proc p join pg_namespace n on n.oid = p.pronamespace where p.prokind in ('f', 'p') and n.nspname !~ '^(pg_|information_schema$|backstep)'
      and not exists (select 1 from pg_depend d where d.classid = 'pg_proc'::regclass and d.objid = p.oid and d.deptype = 'e')
    union all
    select 'schema', n.oid::text, null, n.nspname, null, '{}' from pg_namespace n where n.nspname !~ '^(pg_|information_schema$|backstep)'
    union all   -- seen, but not something we can rebuild: losing one of these is reported as not undoable
    select 'type', t.oid::text, null, t.oid::regtype::text, null, '{}' from pg_type t join pg_namespace n on n.oid = t.typnamespace
    where t.typtype in ('e', 'd', 'r') and n.nspname !~ '^(pg_|information_schema$|backstep)'
      and not exists (select 1 from pg_depend d where d.classid = 'pg_type'::regclass and d.objid = t.oid and d.deptype = 'e')
    union all
    select 'sequence', c.oid::text, null, c.oid::regclass::text, null, '{}' from pg_class c join pg_namespace n on n.oid = c.relnamespace
    where c.relkind = 'S' and n.nspname !~ '^(pg_|information_schema$|backstep)'
      and not exists (select 1 from pg_depend d where d.classid = 'pg_class'::regclass and d.objid = c.oid and d.deptype in ('a', 'i', 'e'))
    union all
    select 'policy', p.oid::text, p.polrelid, p.polname, null, '{}' from pg_policy p join backstep.user_tables() u on u.rel = p.polrelid
    union all
    select 'extension', e.oid::text, null, e.extname, null, '{}' from pg_extension e
    union all
    select 'partitioned table', c.oid::text, null, c.oid::regclass::text, null, '{}' from pg_class c join pg_namespace n on n.oid = c.relnamespace
    where c.relkind in ('p', 'f') and n.nspname !~ '^(pg_|information_schema$|backstep)'
$$;

-- constraints, indexes and triggers are matched by table and name, because Postgres rebuilds them under new oids
create or replace function backstep.shape_json() returns jsonb language sql stable as $$
    select coalesce(jsonb_object_agg(kind || ':' || case when kind in ('constraint', 'index', 'trigger') then tab || '.' || name else id end,
                    jsonb_build_object('kind', kind, 'id', id, 'tab', tab, 'name', name, 'def', def) || extra), '{}') from backstep.shape()
$$;

create or replace function backstep.pk(rel oid) returns text[] language sql stable as $$
    select array_agg(a.attname::text order by a.attnum) from pg_index i join pg_attribute a on a.attrelid = i.indrelid and a.attnum = any(i.indkey)
    where i.indrelid = rel and i.indisprimary
$$;

create or replace function backstep.full_name(rel oid) returns text language sql stable as
$$ select format('%I.%I', n.nspname, c.relname) from pg_class c join pg_namespace n on n.oid = c.relnamespace where c.oid = rel $$;

-- What a change of shape loses, and whether we can get it back. Items that belong to a lost table travel with it.
create or replace function backstep.losses(pre jsonb, post jsonb) returns table (item jsonb, now_ jsonb, how text) language sql stable as $$
    with lost_tables as (select (value->>'id')::oid as rel from jsonb_each(pre) where value->>'kind' = 'table' and not post ? key),
    d as (select key, value as v, post->key as p from jsonb_each(pre) where post->key is distinct from value)
    select v, p, case
        when v->>'kind' = 'table' and p is null then 'stash'
        when (v->>'tab')::oid in (select rel from lost_tables) and v->>'kind' <> 'constraint' then 'travels'
        when v->>'kind' = 'constraint' and (v->>'tab')::oid in (select rel from lost_tables) and v->>'type' <> 'f' then 'travels'
        when v->>'kind' = 'column' and (p is null or p->>'def' <> v->>'def') then
            case when backstep.pk((v->>'tab')::oid) is null then 'no: ' || backstep.full_name((v->>'tab')::oid) || ' has no primary key'
                 when p is null and v->>'name' = any(backstep.pk((v->>'tab')::oid)) then 'no: it is the primary key'
                 when v->>'generated' is not null then 'define' else 'save' end
        when v->>'kind' in ('type', 'sequence', 'policy', 'extension', 'partitioned table') and p is null then 'no: Backstep cannot rebuild a ' || (v->>'kind')
        else 'define' end
    from d
$$;

-- Move a table, with its data, indexes and triggers, out of sight. Foreign keys in both directions are cut (and recorded by
-- plan_undo) so the hidden copy neither blocks nor follows live changes.
create or replace function backstep.stash_table(a bigint, rel oid) returns text language plpgsql as $$
declare k record; trash text := 'backstep_trash_' || a; nm text := (select relname from pg_class where oid = rel);
begin
    execute format('create schema if not exists %I', trash);
    for k in select conname, conrelid from pg_constraint where contype = 'f' and (conrelid = rel or confrelid = rel) loop
        execute format('alter table %s drop constraint %I', backstep.full_name(k.conrelid), k.conname);
    end loop;
    execute format('alter table %s set schema %I', backstep.full_name(rel), trash);
    return format('%I.%I', trash, nm);
end $$;

create or replace function backstep.save_column(a bigint, rel oid, attnum text, col text) returns text language plpgsql as $$
declare t text := format('%I.%I', 'backstep_trash_' || a, 'col_' || rel || '_' || attnum);
        keys text := (select string_agg(quote_ident(x), ', ') from unnest(backstep.pk(rel)) x);
begin
    execute format('create schema if not exists %I', 'backstep_trash_' || a);
    execute format('create table %s as select %s, %I as old_value, null::text as new_value from %s', t, keys, col, backstep.full_name(rel));
    return t;
end $$;

-- Write the steps that turn shape `post` back into shape `pre`.
create or replace function backstep.plan_undo(a bigint, pre jsonb, post jsonb) returns void language plpgsql as $$
declare i record; v jsonb; p jsonb; t text; trash text := 'backstep_trash_' || a;
begin
    for i in select key, pre->key as v, post->key as p from (select jsonb_object_keys(pre) union select jsonb_object_keys(post)) k(key)
             where pre->key is distinct from post->key loop
        v := i.v; p := i.p; t := coalesce(v, p)->>'kind';
        insert into backstep.schema_steps (action, seq, what, step)
        select a, s.seq, s.what, s.step from (
            -- 1. clear away what the action made
            select 10 seq, 'remove view ' || (p->>'name') what, jsonb_build_object('sql', format('drop %s if exists %s', case t when 'matview' then 'materialized view' else 'view' end, p->>'name')) step
                where t in ('view', 'matview') and p is not null
            union all select case p->>'type' when 'f' then 20 else 21 end, 'remove constraint ' || (p->>'name'), jsonb_build_object('drop_constraint', p->>'name', 'rel', p->>'tab')
                where t = 'constraint' and p is not null
            union all select 22, 'remove trigger ' || (p->>'name'), jsonb_build_object('drop_trigger', p->>'name', 'rel', p->>'tab') where t = 'trigger' and p is not null
            union all select 23, 'remove index ' || (p->>'name'), jsonb_build_object('sql', format('drop index if exists %s', p->>'name')) where t = 'index' and p is not null
            union all select 25, 'allow empty ' || (p->>'name'), jsonb_build_object('nullable', p->>'name', 'rel', p->>'tab')
                where t = 'column' and v is not null and (p->>'notnull')::boolean and not (v->>'notnull')::boolean and post ? ('table:' || (v->>'tab'))
            union all select 85, 'require ' || (v->>'name'), jsonb_build_object('notnull', v->>'name', 'rel', v->>'tab')
                where t = 'column' and v is not null and (v->>'notnull')::boolean and not coalesce((p->>'notnull')::boolean, false) and post ? ('table:' || (v->>'tab'))
            union all select 24, 'remove function ' || (p->>'name'), jsonb_build_object('sql', format('drop routine if exists %s', p->>'name')) where t = 'function' and v is null
            union all select 30, 'remove table ' || (p->>'name'), jsonb_build_object('stash', p->>'id') where t = 'table' and v is null
            -- 2. put back what it took away
            union all select 40, 'restore schema ' || (v->>'name'), jsonb_build_object('sql', format('create schema if not exists %I', v->>'name')) where t = 'schema' and p is null
            union all select 50, 'restore table ' || (v->>'name'), jsonb_build_object('unstash', v->>'id', 'schema', v->>'schema') where t = 'table' and p is null
            union all select 51, 'rename table back to ' || (v->>'name'), jsonb_build_object('move', v->>'id', 'schema', v->>'schema', 'table', v->>'table') where t = 'table' and v is not null and p is not null
            union all select 60, 'remove column ' || (p->>'name'), jsonb_build_object('drop_column', p->>'name', 'rel', p->>'tab', 'num', split_part(p->>'id', '.', 2))
                where t = 'column' and v is null and pre ? ('table:' || (p->>'tab'))
            union all select 61, 'rename column back to ' || (v->>'name'), jsonb_build_object('rename_column', p->>'name', 'to', v->>'name', 'rel', v->>'tab')
                where t = 'column' and v is not null and p is not null and v->>'name' <> p->>'name'
            union all select 62, 'restore column ' || (v->>'name'),
                jsonb_build_object('column', v, 'was', p, 'rel', v->>'tab', 'saved', format('%I.%I', trash, 'col_' || replace(v->>'id', '.', '_')))
                where t = 'column' and v is not null and (post ? ('table:' || (v->>'tab'))) and (p is null or (p - '{name,notnull}'::text[]) <> (v - '{name,notnull}'::text[]))
            union all select 70, 'restore function ' || (v->>'name'), jsonb_build_object('sql', v->>'def') where t = 'function' and v is not null
            union all select 80, 'restore index ' || (v->>'name'), jsonb_build_object('sql', v->>'def') where t = 'index' and v is not null and post ? ('table:' || (v->>'tab'))
            union all select case v->>'type' when 'f' then 90 else 81 end, 'restore constraint ' || (v->>'name'), jsonb_build_object('add_constraint', v->>'name', 'def', v->>'def', 'rel', v->>'tab')
                where t = 'constraint' and v is not null and (v->>'type' = 'f' or post ? ('table:' || (v->>'tab')))
            union all select 91, 'restore trigger ' || (v->>'name'), jsonb_build_object('sql', v->>'def') where t = 'trigger' and v is not null and post ? ('table:' || (v->>'tab'))
            union all select 95, 'restore view ' || (v->>'name'), jsonb_build_object('sql', format('create %s %s as %s', case t when 'matview' then 'materialized view' else 'view' end, v->>'name', v->>'def'), 'order', v->>'id')
                where t in ('view', 'matview') and v is not null
            union all select 99, 'remove schema ' || (p->>'name'), jsonb_build_object('sql', format('drop schema if exists %I', p->>'name')) where t = 'schema' and v is null
        ) s;
    end loop;
    -- columns, constraints and so on of a table the action itself created disappear with it
    delete from backstep.schema_steps s where s.action = a and s.step ? 'rel' and not pre ? ('table:' || (s.step->>'rel')) and post ? ('table:' || (s.step->>'rel'));
    delete from backstep.schema_steps s using jsonb_each(post) e where s.action = a and s.seq = 23 and e.value->>'kind' = 'index' and s.what = 'remove index ' || (e.value->>'name')
        and not pre ? ('table:' || (e.value->>'tab'));
end $$;

create or replace function backstep.row_counts(a bigint, since bigint) returns jsonb language sql stable as $$
    select coalesce(jsonb_object_agg(tab, c), '{}') from (
        select tab, jsonb_strip_nulls(jsonb_build_object('deleted', nullif(count(*) filter (where op = 'D'), 0), 'updated', nullif(count(*) filter (where op = 'U'), 0),
                                                         'inserted', nullif(count(*) filter (where op = 'I'), 0))) c
        from backstep.changes where action = a and id > since group by tab) x
$$;

-- ------------------------------------------------------------------ running SQL

create or replace function backstep.attempt(sql text, a bigint, only_look boolean, allow_loss boolean) returns jsonb language plpgsql as $$
declare pre jsonb; post jsonb; lost jsonb := '[]'; stuck jsonb := '[]'; schema_says jsonb := '[]'; counts jsonb; l record; mark bigint; n bigint; plain boolean; t text; kept boolean := false; saved jsonb := '[]'; s jsonb;
begin
    if sql ~* '\mbackstep(_trash_\d+)?"?\s*\.' or sql ~* '\mschema\M[^;]*\mbackstep' or sql ~* 'backstep_(insert|delete|update|truncate)' then raise exception 'Backstep''s own tables are off limits to agents.'; end if;
    perform backstep.protect();
    perform set_config('backstep.inside', 'on', true);
    pre := backstep.shape_json();
    select coalesce(max(id), 0) into mark from backstep.changes;
    -- Try it for real. If nothing is lost for good, the attempt simply stands; otherwise it is rolled back and redone safely.
    begin
        execute sql;
        post := backstep.shape_json();
        counts := backstep.row_counts(a, mark);
        select coalesce(jsonb_agg(jsonb_build_object('item', x.item, 'now', x.now_, 'how', x.how)) filter (where x.how in ('stash', 'save')), '[]'),
               coalesce(jsonb_agg(format('%s %s (%s)', x.item->>'kind', x.item->>'name', substr(x.how, 5))) filter (where x.how like 'no:%'), '[]')
            into lost, stuck from backstep.losses(pre, post) x;
        if only_look or lost <> '[]' or stuck <> '[]' then raise exception using errcode = 'BKST0'; end if;
        kept := true;
    exception when sqlstate 'BKST0' then null;
    end;
    for l in select value from jsonb_array_elements(lost) loop
        if l.value->>'how' = 'stash' then
            execute format('select count(*) from %s', l.value->'item'->>'name') into n;
            schema_says := schema_says || to_jsonb(format('drops table %s with %s rows', l.value->'item'->>'name', n));
        else
            schema_says := schema_says || to_jsonb(format('%s column %s of %s', case when l.value->'now' = 'null' then 'drops' else 'changes the type of' end, l.value->'item'->>'name',
                                                          backstep.full_name((l.value->'item'->>'tab')::oid)));
        end if;
    end loop;
    select schema_says || coalesce(jsonb_agg(format('%s %s %s', case when p is null then 'drops' when v is null then 'creates' else 'changes' end, coalesce(v, p)->>'kind', coalesce(v, p)->>'name')), '[]')
        into schema_says from (select pre->k as v, post->k as p from (select jsonb_object_keys(pre) union select jsonb_object_keys(post)) q(k)) d
        where v is distinct from p and coalesce(v, p)->>'kind' in ('table', 'view', 'matview', 'function', 'schema', 'index', 'type', 'sequence') and not (coalesce(v, p)->>'kind' = 'table' and p is null);
    if only_look or (stuck <> '[]' and not allow_loss) then
        perform set_config('backstep.inside', '', true);
        return jsonb_build_object('ran', false, 'rows', counts, 'schema', schema_says, 'cannot_undo', stuck);
    end if;

    if not kept then
        plain := sql ~* '^\s*drop\s+(table|schema)\s[^;]*;?\s*$';
        perform backstep.drop_views(pre, post);
        for l in select value from jsonb_array_elements(lost) loop
            if l.value->>'how' = 'save' then
                saved := saved || jsonb_build_object('t', backstep.save_column(a, (l.value->'item'->>'tab')::oid, split_part(l.value->'item'->>'id', '.', 2), l.value->'item'->>'name'),
                                                     'rel', l.value->'item'->>'tab', 'col', l.value->'now'->>'name');
            else   -- keep the original; the statement gets a stand-in to drop (with the data, if a script might read it first)
                t := backstep.stash_table(a, (l.value->'item'->>'id')::oid);
                execute format('create table %s (like %s including defaults including generated including identity)', l.value->'item'->>'name', t);
                if not plain then
                    execute format('insert into %s (%s) overriding system value select %2$s from %3$s', l.value->'item'->>'name', backstep.plain_columns((l.value->'item'->>'id')::oid), t);
                end if;
            end if;
        end loop;
        execute sql;
        for s in select value from jsonb_array_elements(saved) loop
            if s->>'col' is not null then
                execute format('update %s s set new_value = t.%I::text from %s t where %s', s->>'t', s->>'col', backstep.full_name((s->>'rel')::oid), backstep.key_match('t', 's', backstep.pk((s->>'rel')::oid)));
            end if;
        end loop;
        post := backstep.shape_json();
        counts := backstep.row_counts(a, mark);
    end if;
    perform backstep.plan_undo(a, pre, post);
    perform backstep.protect();
    perform set_config('backstep.inside', '', true);
    return jsonb_build_object('ran', true, 'action', a, 'rows', counts, 'schema', schema_says, 'cannot_undo', stuck);
end $$;

create or replace function backstep.key_match(l text, r text, keys text[]) returns text language sql immutable as
$$ select string_agg(format('%s.%I = %s.%I', l, k, r, k), ' and ') from unnest(keys) k $$;

-- column lists for generated statements, always tied to an alias so a column named like one of our variables cannot interfere
create or replace function backstep.cols(names text[], alias text default null) returns text language sql immutable as
$$ select string_agg(coalesce(alias || '.', '') || quote_ident(k), ', ' order by o) from unnest(names) with ordinality u(k, o) $$;
create or replace function backstep.sets(names text[]) returns text language sql immutable as
$$ select string_agg(format('%I = b.%1$I', k), ', ') from unnest(names) k $$;
create or replace function backstep.same(names text[], l text, r text) returns text language sql immutable as
$$ select string_agg(format('%1$s.%2$I::text is not distinct from %3$s.%2$I::text', l, k, r), ' and ') from unnest(names) k $$;

create or replace function backstep.plain_columns(rel oid) returns text language sql stable as
$$ select string_agg(quote_ident(attname), ', ' order by attnum) from pg_attribute where attrelid = rel and attnum > 0 and not attisdropped and attgenerated = '' $$;

create or replace function backstep.drop_views(pre jsonb, post jsonb) returns void language plpgsql as $$
declare v record;
begin
    for v in select value->>'name' as name, value->>'kind' as kind from jsonb_each(pre) where value->>'kind' in ('view', 'matview') and not post ? key order by (value->>'id')::bigint desc loop
        execute format('drop %s if exists %s cascade', case v.kind when 'matview' then 'materialized view' else 'view' end, v.name);
    end loop;
end $$;

create or replace function backstep.run(sql text, actor text default 'agent', summary text default null, allow_loss boolean default false) returns jsonb language plpgsql as $$
declare a bigint := backstep.current_action(); own boolean := a is null; r jsonb;
begin
    if own then a := backstep.begin_action(actor, coalesce(summary, left(sql, 300)), true); end if;
    r := backstep.attempt(sql, a, false, allow_loss);
    if own then
        perform set_config('backstep.action', '', true);
        if not (r->>'ran')::boolean then delete from backstep.actions where id = a; end if;
    end if;
    return r;
end $$;

create or replace function backstep.preview(sql text) returns jsonb language plpgsql as $$
declare a bigint; r jsonb; before_ text := current_setting('backstep.action', true);
begin
    begin
        a := backstep.begin_action('preview', '', true);
        r := backstep.attempt(sql, a, true, false);
        raise exception using errcode = 'BKST1';
    exception when sqlstate 'BKST1' then null;
    end;
    return r;
end $$;

-- ------------------------------------------------------------------ undo

create or replace function backstep.apply_step(a bigint, s jsonb, notes jsonb) returns jsonb language plpgsql as $$
declare rel oid := nullif(s->>'rel', '')::oid; tab text := backstep.full_name(rel); c jsonb := s->'column'; w jsonb := s->'was'; col text; t text;
begin
    if s ? 'sql' then execute s->>'sql';
    elsif s ? 'stash' then
        if backstep.full_name((s->>'stash')::oid) is not null then perform backstep.stash_table(a, (s->>'stash')::oid); end if;
    elsif s ? 'unstash' then
        execute format('alter table %s set schema %I', backstep.full_name((s->>'unstash')::oid), s->>'schema');
    elsif s ? 'move' then
        execute format('alter table %s set schema %I', backstep.full_name((s->>'move')::oid), s->>'schema');
        if (select relname from pg_class where oid = (s->>'move')::oid) <> s->>'table' then
            execute format('alter table %s rename to %I', backstep.full_name((s->>'move')::oid), s->>'table');
        end if;
    elsif tab is null then null;
    elsif s ? 'drop_constraint' then execute format('alter table %s drop constraint if exists %I', tab, s->>'drop_constraint');
    elsif s ? 'drop_trigger' then execute format('drop trigger if exists %I on %s', s->>'drop_trigger', tab);
    elsif s ? 'rename_column' then execute format('alter table %s rename column %I to %I', tab, s->>'rename_column', s->>'to');
    elsif s ? 'nullable' then execute format('alter table %s alter column %I drop not null', tab, s->>'nullable');
    elsif s ? 'notnull' then
        begin execute format('alter table %s alter column %I set not null', tab, s->>'notnull');
        exception when not_null_violation then notes := notes || to_jsonb(format('%s of %s may be empty now: newer rows have no value', s->>'notnull', tab)); end;
    elsif s ? 'drop_column' then
        if backstep.pk(rel) is not null then perform backstep.save_column(a, rel, s->>'num', s->>'drop_column'); end if;
        execute format('alter table %s drop column %I', tab, s->>'drop_column');
    elsif s ? 'add_constraint' then
        begin
            execute format('alter table %s add constraint %I %s', tab, s->>'add_constraint', s->>'def');
        exception when foreign_key_violation or check_violation then
            execute format('alter table %s add constraint %I %s not valid', tab, s->>'add_constraint', s->>'def');
            notes := notes || to_jsonb(format('%s on %s is back, but some newer rows break it', s->>'add_constraint', tab));
        end;
    elsif s ? 'column' then
        col := c->>'name';
        if w = 'null' or w is null then
            execute format('alter table %s add column %I %s %s', tab, col, c->>'def',
                           case when c->>'generated' is not null then format('generated always as (%s) stored', c->>'generated')
                                when c->>'identity' in ('a', 'd') then format('generated %s as identity', case c->>'identity' when 'a' then 'always' else 'by default' end) else '' end);
        elsif w->>'def' <> c->>'def' then
            if w->>'default' is not null then execute format('alter table %s alter column %I drop default', tab, col); end if;
            execute format('alter table %s alter column %I type %s using %2$I::text::%3$s', tab, col, c->>'def');
        end if;
        if to_regclass(s->>'saved') is not null and c->>'generated' is null then   -- refill, except values someone changed since
            t := s->>'saved';
            perform set_config('backstep.pause', 'on', true);
            execute format('update %s t set %I = s.old_value from %s s where %s and (%L or t.%2$I::text is not distinct from s.new_value or s.new_value is null)', tab, col, t,
                           backstep.key_match('t', 's', backstep.pk(rel)), w = 'null' or w is null);
            perform set_config('backstep.pause', '', true);
        end if;
        if c->>'default' is not null and c->>'identity' = '' then execute format('alter table %s alter column %I set default %s', tab, col, c->>'default');
        elsif w->>'default' is not null then execute format('alter table %s alter column %I drop default', tab, col); end if;
    end if;
    return notes;
end $$;

create or replace function backstep.blame(r oid, after_change bigint, k json, keys text[], skip bigint[]) returns jsonb language plpgsql stable as $$
declare b record;
begin
    select c.action, coalesce(a.actor, 'someone outside Backstep') as actor into b from backstep.changes c left join backstep.actions a on a.id = c.action
    where c.rel = r and c.id > after_change and not coalesce(c.action = any(skip), false)
      and (select bool_and((coalesce(c.after, c.before)->>x) is not distinct from (k->>x) or (c.before->>x) is not distinct from (k->>x)) from unnest(keys) x)
    order by c.id desc limit 1;
    return case when found then jsonb_build_object('action', b.action, 'who', b.actor) else '{}' end;
end $$;

create or replace function backstep.key_text(k json, keys text[]) returns text language sql immutable as
$$ select coalesce((select string_agg(x || '=' || coalesce(k->>x, 'null'), ', ') from unnest(keys) x), left(k::text, 80)) $$;

-- Reverse one recorded change. Works column by column: if someone has since edited a different column of the same row, both survive.
create or replace function backstep.reverse(c backstep.changes, me bigint, mode text, skip bigint[]) returns jsonb
language plpgsql set timezone = 'UTC' set intervalstyle = 'iso_8601' set bytea_output = 'hex' set extra_float_digits = 1 as $$
declare tab text; keys text[] := backstep.pk(c.rel); cur json; cols text[]; clash text[]; n bigint; find text; live text[]; img json := coalesce(c.after, c.before); sch text; k record; used boolean;
begin
    select n1.nspname into sch from pg_class c1 join pg_namespace n1 on n1.oid = c1.relnamespace where c1.oid = c.rel;
    if sch is null then return null; end if;                                             -- a stand-in, gone with the action that used it
    tab := backstep.full_name(c.rel);
    if sch like 'backstep\_trash%' then
        if sch = 'backstep_trash_' || me then return null; end if;                       -- table the action created: already put away whole
        return jsonb_build_object('table', c.tab, 'row', '*', 'why', 'the table was dropped later; undo that first', 'action', substr(sch, 16)::bigint);
    end if;
    select array_agg(attname::text) into live from pg_attribute where attrelid = c.rel and attnum > 0 and not attisdropped and attgenerated = '';
    find := case when keys is null then 'row_to_json(t.*)::text = $1::text' else backstep.key_match('t', 'k', keys) end;
    execute format('select row_to_json(t.*) from only %s t, json_populate_record(null::%1$s, $1) k where %s limit 1 for update of t', tab, find) into cur using img;

    if c.op = 'D' then
        if cur is not null and keys is not null then
            if (select bool_and((cur->>x) is not distinct from (c.before->>x)) from unnest(live) x) then return null; end if;
            return jsonb_build_object('table', tab, 'row', backstep.key_text(img, keys), 'why', 'a row with this key exists again') || backstep.blame(c.rel, c.id, img, keys, skip);
        end if;
        select array_agg(x) into cols from json_object_keys(c.before) x where x = any(live);
        execute format('insert into %1$s (%2$s) overriding system value select %3$s from json_populate_record(null::%1$s, $1) b on conflict do nothing', tab, backstep.cols(cols), backstep.cols(cols, 'b')) using c.before;
        get diagnostics n = row_count;
        if n = 0 then return jsonb_build_object('table', tab, 'row', backstep.key_text(img, keys), 'why', 'another row now uses one of its unique values'); end if;
    elsif cur is null then
        if c.op = 'I' then return null; end if;                                          -- already gone
        return jsonb_build_object('table', tab, 'row', backstep.key_text(img, keys), 'why', 'the row was deleted later') || backstep.blame(c.rel, c.id, img, keys, skip);
    elsif c.op = 'I' then
        select array_agg(x) into clash from unnest(live) x where c.after::jsonb ? x and (cur->>x) is distinct from (c.after->>x);
        if clash is not null and mode <> 'force' then
            return jsonb_build_object('table', tab, 'row', backstep.key_text(img, keys), 'why', 'the new row was edited later: ' || array_to_string(clash, ', ')) || backstep.blame(c.rel, c.id, img, keys, skip);
        end if;
        if current_setting('session_replication_role') = 'origin' then      -- foreign keys are live: never let ON DELETE CASCADE take someone else's rows
            for k in select conrelid, conkey, confkey from pg_constraint where contype = 'f' and confrelid = c.rel loop
                execute format('select exists (select 1 from only %s c, json_populate_record(null::%s, $1) p where %s)', backstep.full_name(k.conrelid), tab,
                    (select string_agg(format('c.%I = p.%I', f.attname, g.attname), ' and ') from unnest(k.conkey, k.confkey) u(x, y)
                        join pg_attribute f on f.attrelid = k.conrelid and f.attnum = x join pg_attribute g on g.attrelid = c.rel and g.attnum = y)) into used using img;
                if used then return jsonb_build_object('table', tab, 'row', backstep.key_text(img, keys), 'why', 'rows in ' || backstep.full_name(k.conrelid) || ' use it now'); end if;
            end loop;
        end if;
        execute format('delete from only %s t using json_populate_record(null::%1$s, $1) k where t.ctid = (select t.ctid from only %1$s t where %s limit 1)', tab, find) using img;
    else
        select array_agg(x), array_agg(x) filter (where (cur->>x) is distinct from (c.after->>x) and (cur->>x) is distinct from (c.before->>x)) into cols, clash
            from unnest(live) x where c.after::jsonb ? x and c.before::jsonb ? x and (c.before->>x) is distinct from (c.after->>x);
        if cols is null then return null; end if;
        if clash is not null and mode <> 'force' then
            return jsonb_build_object('table', tab, 'row', backstep.key_text(img, keys), 'why', 'changed again later: ' || array_to_string(clash, ', ')) || backstep.blame(c.rel, c.id, img, keys, skip);
        end if;
        execute format('update only %1$s t set %2$s from json_populate_record(null::%1$s, $1) k, json_populate_record(null::%1$s, $2) b where t.ctid = (select t.ctid from only %1$s t where %3$s limit 1)',
                       tab, backstep.sets(cols), find) using img, c.before;
    end if;
    return null;
end $$;

create or replace function backstep.reverse_rows(a bigint, me bigint, mode text, skip bigint[], replica boolean) returns jsonb language plpgsql set timezone = 'UTC' as $$
declare c backstep.changes; r record; x jsonb; found_ jsonb := '[]'; done bigint[] := '{}'; ids bigint[]; cols text[]; live text[]; t text; twice boolean; waiting bigint[] := '{}'; still bigint[];
begin
    -- Fast path: when an action did one kind of thing to many rows, reverse all rows nobody has touched since in one statement.
    -- Whatever does not fit is left to the row-by-row path below, which can explain why.
    if replica then
        for r in select h.rel, min(h.op::text) as op, backstep.pk(h.rel) as keys from backstep.changes h where h.action = a group by h.rel having count(*) > 50 and count(distinct h.op) = 1 loop
            continue when r.keys is null or coalesce(backstep.full_name(r.rel), 'backstep_trash') like 'backstep\_trash%';
            t := backstep.full_name(r.rel);
            select array_agg(attname::text order by attnum) into live from pg_attribute, (select coalesce(before, after)::jsonb b from backstep.changes where action = a and rel = r.rel limit 1) q
                where attrelid = r.rel and attnum > 0 and not attisdropped and attgenerated = '' and b ? attname::text;
            continue when not r.keys <@ live;
            execute format('select count(*) <> count(distinct (%s)) from backstep.changes where action = $1 and rel = $2',
                           (select string_agg(format('coalesce(before, after)->>%L', k), ', ') from unnest(r.keys) k)) into twice using a, r.rel;
            continue when twice;                                   -- the action changed some row more than once: order matters
            if r.op = 'D' then
                execute format('with put as (insert into %1$s (%2$s) overriding system value select %3$s from backstep.changes c, json_populate_record(null::%1$s, c.before) b where c.action = $1 and c.rel = $2
                                on conflict do nothing returning %4$s)
                                select array_agg(c.id) from backstep.changes c, json_populate_record(null::%1$s, c.before) b join put on %5$s where c.action = $1 and c.rel = $2',
                               t, backstep.cols(live), backstep.cols(live, 'b'), backstep.cols(r.keys), backstep.key_match('put', 'b', r.keys)) into ids using a, r.rel;
            elsif r.op = 'I' then
                execute format('with gone as (delete from only %1$s t using backstep.changes c, json_populate_record(null::%1$s, c.after) k where c.action = $1 and c.rel = $2 and %2$s and (t.*)::text = (k.*)::text
                                returning c.id as done) select array_agg(done) from gone', t, backstep.key_match('t', 'k', r.keys)) into ids using a, r.rel;
            else
                select array_agg(u.name) into cols from unnest(live) u(name) where exists
                    (select 1 from backstep.changes h where h.action = a and h.rel = r.rel and (h.before->>u.name) is distinct from (h.after->>u.name));
                continue when cols is null or cols && r.keys;
                execute format('with fixed as (update only %1$s t set %2$s from backstep.changes c, json_populate_record(null::%1$s, c.before) b, json_populate_record(null::%1$s, c.after) k
                                where c.action = $1 and c.rel = $2 and %3$s and %4$s returning c.id as done) select array_agg(done) from fixed',
                               t, backstep.sets(cols), backstep.key_match('t', 'k', r.keys), backstep.same(cols, 't', 'k')) into ids using a, r.rel;
            end if;
            done := done || coalesce(ids, '{}');
        end loop;
    end if;
    create temp table if not exists backstep_done (id bigint primary key) on commit drop;
    delete from backstep_done;
    insert into backstep_done select unnest(done);
    for c in select * from backstep.changes where action = a and not exists (select 1 from backstep_done d where d.id = changes.id) order by id desc loop
        if replica then x := backstep.reverse(c, me, mode, skip);
        else                                             -- foreign keys are live: a row whose parent is not back yet waits its turn
            begin x := backstep.reverse(c, me, mode, skip);
            exception when foreign_key_violation then waiting := waiting || c.id; x := null; end;
        end if;
        if x is not null then found_ := found_ || x; end if;
    end loop;
    while waiting <> '{}' loop
        still := '{}';
        for c in select * from backstep.changes where id = any(waiting) order by id desc loop
            begin x := backstep.reverse(c, me, mode, skip);
                if x is not null then found_ := found_ || x; end if;
            exception when foreign_key_violation then still := still || c.id; end;
        end loop;
        if still = waiting then
            return found_ || (select jsonb_agg(jsonb_build_object('table', tab, 'row', backstep.key_text(coalesce(after, before), backstep.pk(rel)), 'why', 'it would point at a missing row')) from backstep.changes where id = any(still));
        end if;
        waiting := still;
    end loop;
    return found_;
end $$;

-- After the rows are back, no restored row may point at nothing, and nothing may point at a removed row.
create or replace function backstep.broken_links(parts bigint[], skip bigint[]) returns setof jsonb language plpgsql as $$
declare k record; cols text; r record;
begin
    for k in select c.*, (select array_agg(attname::text order by o) from unnest(c.conkey) with ordinality u(n, o) join pg_attribute on attrelid = c.conrelid and attnum = n) ck,
                    (select array_agg(attname::text order by o) from unnest(c.confkey) with ordinality u(n, o) join pg_attribute on attrelid = c.confrelid and attnum = n) pk
             from pg_constraint c where c.contype = 'f' and c.convalidated and (c.conrelid in (select rel from backstep.changes where action = any(parts) and op in ('I', 'U'))
                                                                              or c.confrelid in (select rel from backstep.changes where action = any(parts) and op in ('D', 'U'))) loop
        select string_agg(format('c.%I = p.%I', x, y), ' and ') into cols from unnest(k.ck, k.pk) u(x, y);
        for r in execute format('select row_to_json(c.*) j from only %s c where %s and not exists (select 1 from only %s p where %s) limit 5', backstep.full_name(k.conrelid),
                                (select string_agg(format('c.%I is not null', x), ' and ') from unnest(k.ck) x), backstep.full_name(k.confrelid), cols) loop
            return next jsonb_build_object('table', backstep.full_name(k.conrelid), 'row', backstep.key_text(r.j, backstep.pk(k.conrelid)),
                                           'why', 'it would point at a missing row in ' || backstep.full_name(k.confrelid)) || backstep.blame(k.conrelid, 0, r.j, coalesce(backstep.pk(k.conrelid), '{}'), skip || parts);
        end loop;
    end loop;
end $$;

-- Undone by `by_`, or standing again. Undoing an undo stands its targets up again, and so on down.
create or replace function backstep.mark(a bigint, by_ bigint) returns void language plpgsql as $$
begin
    update backstep.actions set undone_by = by_ where id = a;
    perform backstep.mark(u, case when by_ is null then a end) from (select unnest(undoes) u from backstep.actions where id = a) q;
end $$;

-- mode: safe  = all or nothing; on any conflict nothing changes and the conflicts are returned
--       keep  = undo what does not conflict, leave the rest as it is now
--       force = the old values win
--       look  = like safe, but always rolled back
create or replace function backstep.undo(ids bigint[], mode text default 'safe', actor text default 'you') returns jsonb
language plpgsql set timezone = 'UTC' as $$
declare top bigint; me bigint; parts bigint[] := '{}'; work bigint[]; a backstep.actions; s record; r record; c backstep.changes; conflicts jsonb := '[]'; notes jsonb := '[]'; x jsonb;
        prev text := current_setting('backstep.action', true); res jsonb; replica boolean := true; steps jsonb := '[]'; pre jsonb; did jsonb; shaped boolean; phase integer; split integer; later jsonb := '[]';
begin
    if mode not in ('safe', 'keep', 'force', 'look') then raise exception 'mode must be safe, keep, force or look'; end if;
    select array_agg(id order by id desc) into ids from backstep.actions where id = any(ids) and kind <> 'part' and undone_by is null;
    if ids is null then return jsonb_build_object('ok', false, 'conflicts', '[]'::jsonb, 'error', 'Nothing to undo: no such action, or it is already undone.'); end if;
    select array_agg(id order by id desc) into work from backstep.actions where (id = any(ids) and kind = 'act') or parent = any(ids);
    begin
        top := backstep.begin_action(actor, 'Undid ' || (select string_agg('#' || i, ', ' order by i) from unnest(ids) i), true);
        update backstep.actions set kind = 'undo', undoes = ids where id = top;
        perform set_config('backstep.inside', 'on', true);
        begin perform set_config('session_replication_role', 'replica', true);   -- your own triggers must not react to an undo
        exception when insufficient_privilege then replica := false; end;
        for a in select * from backstep.actions where id = any(work) order by id desc loop
            me := backstep.begin_action(actor, a.summary, true);
            update backstep.actions set kind = 'part', parent = top where id = me;
            parts := parts || me;
            shaped := exists (select 1 from backstep.schema_steps where action = a.id);
            if shaped then pre := backstep.shape_json(); end if;
            -- An action changed the schema and then rows (or both at once), so its undo opens the schema up, moves the rows, then tightens it.
            -- An undo did it in that order, so undoing the undo mirrors it: rows move before tables and columns go.
            split := case a.kind when 'act' then 80 else 30 end;
            for phase in 1..2 loop
                for s in select * from backstep.schema_steps where action = a.id and (seq < split) = (phase = 1) order by seq, (step->>'order')::bigint nulls first, id loop
                    if s.seq = 90 then
                        later := later || s.step;            -- foreign keys wait until every row is back
                        insert into backstep.schema_steps (action, seq, what, step) values (me, 20, 'remove constraint ' || (s.step->>'add_constraint'), jsonb_build_object('drop_constraint', s.step->>'add_constraint', 'rel', s.step->>'rel'));
                    else notes := backstep.apply_step(me, s.step, notes); end if;
                    steps := steps || to_jsonb(s.what);
                end loop;
                if phase = 1 then conflicts := conflicts || backstep.reverse_rows(a.id, me, mode, ids || work || parts, replica); end if;
            end loop;
            if shaped then perform backstep.plan_undo(me, pre, backstep.shape_json()); end if;
        end loop;
        for s in select distinct on (value->>'rel', value->>'add_constraint') value as step from jsonb_array_elements(later) loop
            if not exists (select 1 from pg_constraint where conrelid = (s.step->>'rel')::oid and conname = s.step->>'add_constraint') then
                notes := backstep.apply_step(me, s.step, notes);
            end if;
        end loop;
        if replica then select conflicts || coalesce(jsonb_agg(b), '[]') into conflicts from backstep.broken_links(parts, ids || work) b; end if;
        select coalesce(jsonb_object_agg(tab, n), '{}') into did from (select tab, jsonb_strip_nulls(jsonb_build_object('inserted', nullif(count(*) filter (where op = 'I'), 0),
            'updated', nullif(count(*) filter (where op = 'U'), 0), 'deleted', nullif(count(*) filter (where op = 'D'), 0))) n from backstep.changes where action = any(parts) group by tab) q;
        if mode = 'look' or (conflicts <> '[]' and mode = 'safe')
           or (mode in ('keep', 'force') and exists (select 1 from jsonb_array_elements(conflicts) q where q->>'why' like 'it would point%')) then
            raise exception using errcode = 'BKST2';
        end if;
        perform backstep.mark(i, top) from unnest(ids) i;
        if replica then perform set_config('session_replication_role', 'origin', true); end if;
        perform set_config('backstep.inside', '', true);
        res := jsonb_build_object('ok', true, 'action', top);
    exception when sqlstate 'BKST2' then
        res := jsonb_build_object('ok', mode = 'look' and conflicts = '[]');
    end;
    perform set_config('backstep.action', coalesce(prev, ''), false);
    return res || jsonb_build_object('rows', did, 'schema', steps, 'conflicts', conflicts, 'notes', notes);
end $$;

-- Forget history older than this. Frees the space and makes those actions permanent.
create or replace function backstep.forget(older_than interval) returns integer language plpgsql as $$
declare a record; n integer := 0;
begin
    for a in select id from backstep.actions where at < now() - older_than loop
        execute format('drop schema if exists %I cascade', 'backstep_trash_' || a.id);
        update backstep.actions set undone_by = null where undone_by = a.id;
        delete from backstep.actions where id = a.id;
        n := n + 1;
    end loop;
    delete from backstep.changes where action is null and at < now() - older_than;
    return n;
end $$;
