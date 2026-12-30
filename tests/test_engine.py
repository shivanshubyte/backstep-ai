import psycopg
import pytest

from .conftest import ENGINE, URL, run, state, undo


def one(con, sql, *a):
    return con.execute(sql, a or None).fetchone()[0]


def test_preview_changes_nothing_and_counts_the_cascade(db):
    before = state(db)
    p = one(db, "select backstep.preview('delete from customers where id <= 10')")
    assert p["rows"] == {"public.customers": {"deleted": 10}, "public.orders": {"deleted": 20}} and not p["ran"]
    p = one(db, "select backstep.preview('drop table customers cascade')")
    assert "drops table public.customers with 20 rows" in p["schema"] and "drops view public.spend" in p["schema"]
    assert state(db) == before and one(db, "select count(*) from backstep.actions") == 0


def test_same_value_changed_by_someone_else_is_a_conflict(db):
    a = run(db, "update customers set balance = 0")["action"]
    db.execute("update customers set balance = 500 where id = 3")
    before = state(db)
    r = undo(db, a)
    assert not r["ok"] and [(c["row"], c["why"], c["who"]) for c in r["conflicts"]] == [("id=3", "changed again later: balance", "someone outside Backstep")]
    assert state(db) == before                                       # safe mode: all or nothing
    r = undo(db, a, mode="keep")
    assert r["ok"] and one(db, "select balance from customers where id=3") == 500 and float(one(db, "select balance from customers where id=4")) == 4.4


def test_force_lets_the_old_value_win(db):
    a = run(db, "update customers set balance = 0")["action"]
    db.execute("update customers set balance = 500 where id = 3")
    assert undo(db, a, mode="force")["ok"] and float(one(db, "select balance from customers where id=3")) == 3.3


def test_conflict_names_the_later_agent_action(db):
    a = run(db, "update customers set name = 'one' where id = 1")["action"]
    b = run(db, "update customers set name = 'two' where id = 1")["action"]
    assert undo(db, a)["conflicts"][0]["action"] == b
    assert undo(db, a, b)["ok"] and one(db, "select name from customers where id=1") == "c1"


def test_cannot_remove_a_row_others_now_use(db):
    a = run(db, "insert into customers (id, name) values (900, 'bot')")["action"]
    db.execute("insert into orders (customer_id, total) values (900, 5)")
    r = undo(db, a)
    assert not r["ok"] and "missing row in public.customers" in r["conflicts"][0]["why"]
    assert one(db, "select count(*) from customers where id=900") == 1


def test_undo_of_a_delete_when_the_email_was_taken(db):
    a = run(db, "delete from customers where id = 1")["action"]
    db.execute("insert into customers (id, name, email) values (77, 'new', 'c1@x.in')")
    assert "unique values" in undo(db, a)["conflicts"][0]["why"]


def test_rows_in_a_table_dropped_later(db):
    a = run(db, "insert into audit (msg) values ('bot')")["action"]
    b = run(db, "drop table audit")["action"]
    assert undo(db, a)["conflicts"][0] == {"table": "public.audit", "row": "*", "why": "the table was dropped later; undo that first", "action": b}
    assert undo(db, a, b)["ok"] and one(db, "select count(*) from audit") == 3


def test_new_orders_survive_a_restored_table(db):
    a = run(db, "drop table customers cascade")["action"]
    db.execute("insert into orders (id, customer_id, total) values (500, 7, 1)")       # the shop keeps selling
    r = undo(db, a)
    assert r["ok"] and r["notes"] == [] and one(db, "select count(*) from orders") == 41
    with pytest.raises(psycopg.errors.ForeignKeyViolation):                              # and the link is enforced again
        db.execute("insert into orders (customer_id, total) values (12345, 1)")


def test_exact_values_for_awkward_types(db):
    db.execute("""create type mood as enum ('ok', 'bad');
        create table odd (id uuid primary key default gen_random_uuid(), f float8, r real, n numeric, b bytea, ts timestamptz, d date, iv interval, j json, jb jsonb,
          arr text[], m int[][], ip inet, rng int4range, md mood, big bigint, c char(5), "Weird ""Name" text, twice int generated always as (big::int * 2) stored);
        insert into odd (f, r, n, b, ts, d, iv, j, jb, arr, m, ip, rng, md, big, c, "Weird ""Name") values
          (0.1+0.2, 1.1, 123456789012345678901234567890.000100, '\\x00ff10', '2026-12-30 13:17:01.123456+05:30', 'infinity', '1 mon 2 days 03:04:05.6', '{"b": 1,   "a": 1, "a": 2}',
           '{"x": 1.10}', array['a,b', null, '"q"'], '{{1,2},{3,4}}', '10.0.0.1/8', '[1,5)', 'bad', 21, 'ab', E'नमस्ते\\n''"'),
          ('NaN', '-Infinity', 'NaN', '', '-infinity', '0044-03-15 BC', '-1 day', '[null]', '[null]', '{}', null, null, 'empty', null, 9, null, '')""")
    db.execute("select backstep.protect()")
    full = lambda: db.execute("select t::text from odd t order by 1").fetchall()  # noqa: E731
    before = full()
    for sql in ("delete from odd", "truncate odd", "update odd set f = 0, r = 0, n = 0, b = null, ts = now(), d = now(), iv = null, j = null, jb = null, arr = null, m = null, ip = null, rng = null, md = 'ok', big = 1, c = null, \"Weird \"\"Name\" = null"):
        for tz in ("UTC", "Asia/Kolkata"):
            db.execute(f"set timezone = '{tz}'; set intervalstyle = 'sql_standard'")
            a = run(db, sql)["action"]
            db.execute("set timezone = 'America/New_York'; set intervalstyle = 'postgres'")
            assert undo(db, a)["ok"]
            db.execute("reset timezone; reset intervalstyle")
            assert full() == before


def test_your_triggers_do_not_react_to_an_undo(db):
    db.execute("""create function shout() returns trigger language plpgsql as $$ begin insert into audit (msg) values ('fired'); new.city := 'changed'; return new; end $$;
                  create trigger shout before update on customers for each row execute function shout()""")
    a = run(db, "update customers set name = 'x' where id = 1")["action"]
    assert one(db, "select count(*) from audit where msg = 'fired'") == 1
    assert undo(db, a)["ok"]
    assert one(db, "select count(*) from audit where msg = 'fired'") == 0 and one(db, "select city from customers where id = 1") == "Pune"


def test_a_failing_statement_leaves_no_trace(db):
    before = state(db)
    with pytest.raises(psycopg.errors.DivisionByZero):
        run(db, "delete from orders; select 1/0")
    assert state(db) == before and one(db, "select count(*) from backstep.actions") == 0


def test_what_cannot_be_undone_is_refused_first(db):
    db.execute("create sequence tickets")
    r = run(db, "drop sequence tickets")
    assert not r["ran"] and "cannot rebuild a sequence" in r["cannot_undo"][0]
    assert one(db, "select to_regclass('tickets')::text") == "tickets"
    assert run(db, "drop sequence tickets", allow_loss=True)["ran"]


def test_agents_cannot_touch_the_history(db):
    a = run(db, "delete from customers")["action"]
    for sql in ("delete from backstep.changes", "drop schema backstep cascade", 'truncate "backstep".actions', "drop schema backstep_trash_1 cascade"):
        with pytest.raises(psycopg.errors.RaiseException):
            run(db, sql)
    assert undo(db, a)["ok"]


def test_undo_twice_says_so(db):
    a = run(db, "delete from orders")["action"]
    undo(db, a)
    assert "already undone" in undo(db, a)["error"]


def test_plain_connection_with_pgoptions(db):
    """How shell commands are tracked: psql, psycopg, node-postgres and friends all honour PGOPTIONS."""
    a = one(db, "select backstep.begin_action('agent', 'psql -c ...')")
    db.execute("select backstep.end_action()")
    with psycopg.connect(URL.rsplit("/", 1)[0] + "/" + db.name_, options=f"-c backstep.action={a}", autocommit=True) as other:
        other.execute("delete from orders where id < 10")
    db.execute("delete from orders where id = 11")
    assert undo(db, a)["ok"] and one(db, "select count(*) from orders") == 39


def test_forget(db):
    a = run(db, "drop table audit")["action"]
    db.execute("update backstep.actions set at = now() - interval '40 days'")
    assert one(db, "select backstep.forget('30 days')") == 1
    assert one(db, "select count(*) from pg_namespace where nspname like 'backstep_trash%%'") == 0 and "error" in undo(db, a)


def test_works_without_superuser(db):
    """Managed databases give you an owner, not a superuser: triggers cannot be paused, so undo runs in dependency order."""
    db.execute("drop role if exists shop_owner; create role shop_owner login password 'x'")
    name = db.name_
    db.execute(f"drop schema backstep cascade; grant create on database {name} to shop_owner; alter schema public owner to shop_owner; "
               "alter table customers owner to shop_owner; alter table orders owner to shop_owner; alter table audit owner to shop_owner; alter view spend owner to shop_owner")
    host = URL.split("@")[1].split("/")[0]
    with psycopg.connect(f"postgresql://shop_owner:x@{host}/{name}", autocommit=True) as con:
        con.execute("set client_min_messages = error")
        con.execute(ENGINE)
        con.execute("select backstep.protect()")
        before = state(con)
        for sql in ("delete from customers where id < 9", "drop table customers cascade", "truncate customers cascade", "alter table orders drop column note"):
            r = run(con, sql)
            assert undo(con, r["action"])["ok"], sql
            assert state(con) == before, sql
        a = run(con, "insert into customers (id, name) values (900, 'bot')")["action"]
        con.execute("insert into orders (customer_id, total) values (900, 5)")
        r = undo(con, a)                                                  # must not cascade into the order
        assert not r["ok"] and "rows in public.orders use it now" in r["conflicts"][0]["why"]
        assert con.execute("select count(*) from orders where customer_id = 900").fetchone()[0] == 1
    db.execute("drop owned by shop_owner cascade; drop role shop_owner")


@pytest.mark.parametrize("damage", ["delete from t", "update t set a = 'x', b = b + 1", "insert into t (id, a) select 10000 + i, 'n' from generate_series(1, 300) i"])
def test_bulk_paths_agree_with_careful_ones(db, damage):
    """Many rows at once, a few of them touched by someone else afterwards."""
    db.execute("create table t (id int primary key, a text, b int, c text); insert into t select i, 'a'||i, i, 'c' from generate_series(1, 300) i; select backstep.protect()")
    a = run(db, damage)["action"]
    if damage.startswith("insert"):
        db.execute("update t set c = 'mine' where id = 10005")
        r = undo(db, a, mode="keep")
        assert r["ok"] and [c["row"] for c in r["conflicts"]] == ["id=10005"] and one(db, "select count(*) from t") == 301
    elif damage.startswith("delete"):
        db.execute("insert into t values (7, 'mine', 0, 'c')")
        r = undo(db, a, mode="keep")
        assert [c["row"] for c in r["conflicts"]] == ["id=7"] and one(db, "select count(*) from t") == 300 and one(db, "select a from t where id = 7") == "mine"
    else:
        db.execute("update t set c = 'mine' where id = 5; update t set b = 999 where id = 6")
        r = undo(db, a, mode="keep")
        assert [c["row"] for c in r["conflicts"]] == ["id=6"]
        assert db.execute("select a, b, c from t where id in (4, 5, 6) order by id").fetchall()[:2] == [("a4", 4, "c"), ("a5", 5, "mine")] and one(db, "select b from t where id = 6") == 999


def test_partitions_and_children(db):
    db.execute("create table p (id int, k int, primary key (id, k)) partition by list (k); create table p1 partition of p for values in (1); insert into p values (1, 1), (2, 1); select backstep.protect()")
    a = run(db, "delete from p")["action"]
    assert undo(db, a)["ok"] and one(db, "select count(*) from p") == 2


def test_columns_named_like_our_variables(db):
    names = "a b c d e f g h i j k l m n o p q r s t u v w x y z rel op tab before after action cur img keys cols live name id tg_op old_value new_value".split()
    db.execute("create table clash (" + ", ".join(f'"{n}" int' for n in names) + ', primary key ("t", "k"))')
    db.execute("insert into clash select " + ", ".join(["g"] * len(names)) + " from generate_series(1, 80) g; select backstep.protect()")
    before = state(db)
    for sql in ("delete from clash", 'delete from clash where "t" < 9', 'update clash set "a" = 0, "x" = 0, "before" = 0', 'update clash set "b" = 0 where "k" = 3', "truncate clash",
                'alter table clash drop column "x"', "drop table clash", 'insert into clash ("t", "k") select 1000 + g, g from generate_series(1, 60) g', 'insert into clash ("t", "k") values (-1, -1)'):
        r = undo(db, run(db, sql)["action"])
        assert r["ok"], (sql, r)
        assert state(db) == before, sql


def test_a_user_named_like_our_schema_is_turned_away(db):
    db.execute("drop role if exists backstep; create role backstep superuser")
    try:
        with pytest.raises(psycopg.errors.RaiseException, match="another user name"):
            db.execute("set role backstep; " + ENGINE)
    finally:
        db.execute("reset role; drop role backstep")
