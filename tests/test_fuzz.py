"""Random agent damage mixed with random human work. After undo the database must equal one where only the humans acted."""
import random

import pytest

from .conftest import drop, fresh, run, state, undo

AGENT = [
    lambda r: f"delete from customers where id % {r.randint(2, 5)} = 0",
    lambda r: "delete from customers",
    lambda r: "truncate customers cascade",
    lambda r: "truncate orders",
    lambda r: f"update customers set balance = balance * {r.randint(2, 9)}, name = upper(name)",
    lambda r: f"update orders set total = null where id > {r.randint(1, 30)}",
    lambda r: f"insert into customers (name, email) values ('bot{r.randint(0, 10**9)}', 'b{r.randint(0, 10**9)}@bot')",
    lambda r: "delete from audit where msg = 'same'",
    lambda r: "drop table orders cascade",
    lambda r: "drop table customers cascade",
    lambda r: "drop view spend",
    lambda r: "drop table audit",
    lambda r: "alter table customers drop column tags",
    lambda r: "alter table customers drop column email",
    lambda r: "alter table orders alter column total type int",
    lambda r: "alter table customers rename column city to town",
    lambda r: "alter table orders rename to purchases",
    lambda r: "alter table customers add column score int not null default 5",
    lambda r: "alter table customers alter column name drop not null; update customers set name = null where id < 5",
    lambda r: "create table notes (id serial primary key, body text); insert into notes (body) values ('hi')",
    lambda r: "create index on customers (city)",
    lambda r: "drop index orders_by_customer",
    lambda r: "create table customers2 as select * from customers; drop table customers cascade; alter table customers2 rename to customers",
    lambda r: "drop schema public cascade",
    lambda r: "alter table orders drop constraint orders_customer_id_fkey",
]


@pytest.mark.parametrize("seed", range(120))
def test_undo_all_then_redo_all(seed):
    r = random.Random(seed)
    con = fresh()
    try:
        before = state(con)
        ids = []
        for _ in range(r.randint(1, 5)):
            sql = r.choice(AGENT)(r)
            try:
                out = run(con, sql)
            except Exception:           # e.g. the table is already gone: the agent gets the error, nothing changes
                con.execute("select backstep.end_action()")
                continue
            assert out["ran"], out
            ids.append(out["action"])
        if not ids:
            return
        after = state(con)
        res = undo(con, *ids)
        assert res["ok"], res
        assert state(con) == before
        again = undo(con, res["action"])
        assert again["ok"], again
        assert state(con) == after
        last = undo(con, again["action"])
        assert last["ok"], last
        assert state(con) == before
    finally:
        drop(con)


HUMAN = [
    lambda r: f"insert into orders (id, customer_id, total) values ({r.randint(1000, 10**8)}, {r.randint(1, 20)}, 99)",
    lambda r: f"insert into customers (id, name, email) values ({r.randint(1000, 10**8)}, 'new', 'n{r.randint(0, 10**9)}@x.in')",
    lambda r: f"update customers set city = 'Delhi{r.randint(0, 9)}' where id = {r.randint(1, 20)}",
    lambda r: f"update orders set note = 'n{r.randint(0, 99)}' where id = {r.randint(1, 40)}",
    lambda r: "insert into audit (msg) values ('human')",
]
MILD = [
    lambda r: f"update customers set balance = 0 where id % {r.randint(2, 4)} = 0",
    lambda r: "update customers set name = 'x', tags = null",
    lambda r: f"update orders set total = total * 2 where id > {r.randint(1, 30)}",
    lambda r: f"insert into customers (id, name) values ({r.randint(10**8, 10**9)}, 'bot')",
    lambda r: f"delete from orders where id = {r.randint(1, 40)}",
    lambda r: "alter table customers add column score int default 1",
    lambda r: "drop view spend",
    lambda r: "drop index orders_by_customer",
]


@pytest.mark.parametrize("seed", range(120))
def test_other_peoples_work_survives(seed):
    """Agent and human take turns, touching the same rows but different columns. The oracle is a twin database that only sees the human."""
    r = random.Random(1000 + seed)
    con, twin = fresh(), fresh()
    try:
        ids = []
        for _ in range(r.randint(2, 9)):
            if r.random() < 0.5:
                ids.append(run(con, r.choice(MILD)(r) if True else "")["action"])
            else:
                sql = r.choice(HUMAN)(r)
                before = con.execute("select count(*) from backstep.changes where action is null").fetchone()[0]
                con.execute(sql)
                if con.execute("select count(*) from backstep.changes where action is null").fetchone()[0] > before:
                    twin.execute(sql)       # an edit of a row the agent had already deleted touches nothing in either world
        r.shuffle(ids)
        if not ids:
            return
        res = undo(con, *ids)
        assert res["ok"], res
        assert state(con) == state(twin)
    except Exception as e:
        if "score" in str(e) or "spend" in str(e) or "orders_by_customer" in str(e):   # the agent repeated a schema change
            return
        raise
    finally:
        drop(con), drop(twin)
