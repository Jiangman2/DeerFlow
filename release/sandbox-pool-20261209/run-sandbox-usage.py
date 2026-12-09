"""Read PostgreSQL in short batches. Only IDs and tool evidence go to local disk."""
import argparse
import csv
import fcntl
import io
import json
import os
import sqlite3
import subprocess
from pathlib import Path

START = "2026-12-07 00:00:00+08"
TOOLS = {"bash", "ls", "glob", "grep", "read_file", "write_file", "str_replace"}
K = ["kubectl", "-n", "deer-flow", "exec", "-i", "postgres-0", "-c", "postgres", "--",
     "sh", "-c", 'exec psql -X -q -w -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1']


def query(select):
    sql = f"""BEGIN READ ONLY;
SET LOCAL standard_conforming_strings=on;
SET LOCAL TIME ZONE 'Asia/Shanghai';
SET LOCAL statement_timeout='90s';
COPY ({select}) TO STDOUT WITH (FORMAT csv);
COMMIT;
"""
    r = subprocess.run(K, input=sql, capture_output=True, encoding="utf-8")
    if r.returncode:
        if "statement timeout" in r.stderr:
            raise TimeoutError("数据库单批查询超过 90 秒")
        raise RuntimeError(r.stderr.strip()[:550])
    return list(csv.reader(io.StringIO(r.stdout)))


def lit(value):
    return "'" + value.replace("'", "''") + "'"


def initialize(db):
    if db.execute("select count(*) from snapshot").fetchone()[0]:
        return
    rows = query(f"""WITH bounds AS MATERIALIZED (
      SELECT transaction_timestamp() AS cutoff, coalesce(max(id),0) AS hi FROM run_events
    )
    SELECT 'meta', cutoff::text, hi::text, '', '' FROM bounds
    UNION ALL
    SELECT 'run', r.run_id, r.thread_id, r.created_at::text, r.status
    FROM runs r CROSS JOIN bounds b WHERE r.created_at >= timestamptz '{START}'
      AND r.created_at <= b.cutoff""")
    with db:
        for kind, a, b, c, d in rows:
            if kind == "meta":
                db.execute("insert into snapshot values(?,?)", (a, int(b)))
            else:
                db.execute("insert into runs(id,thread,created,status) values(?,?,?,?)",(a,b,c,d))


def index_events(db, batch, cutoff, hi):
    pairs = ",".join(f"({lit(r)},{lit(t)})" for r,t in batch)
    rows = query(f"""SELECT e.id,e.run_id FROM (VALUES {pairs}) r(id,thread)
      CROSS JOIN LATERAL (
        SELECT id,run_id FROM run_events WHERE thread_id=r.thread AND run_id=r.id
        AND event_type IN ('llm.ai.response','llm.tool.result')
        AND id <= {hi} AND created_at <= {lit(cutoff)}::timestamptz OFFSET 0
      ) e""")
    db.executemany("insert into events(id,run) values(?,?)", rows)
    db.executemany("update runs set indexed=1 where id=?", [(r,) for r,_ in batch])


def read_events(db, batch):
    ids = ",".join(str(int(i)) for i,_ in batch)
    rows = query(f"""WITH clean AS MATERIALIZED (
        SELECT id,event_type,replace(content,chr(92)||'u0000',chr(92)||'uFFFD') AS body
        FROM run_events WHERE id IN ({ids})
      ), parsed AS MATERIALIZED (
        SELECT id,event_type,CASE WHEN pg_input_is_valid(body,'jsonb') THEN body::jsonb END AS m FROM clean
      )
      SELECT id,event_type,jsonb_typeof(m),m->>'name',m->>'tool_call_id',
        (SELECT json_agg(json_build_array(c->>'id',c->>'name'))
         FROM jsonb_array_elements(CASE WHEN event_type='llm.ai.response' AND
              jsonb_typeof(m->'tool_calls')='array' THEN m->'tool_calls' END) c)
      FROM parsed""")
    pending = dict(batch)
    for i, typ, shape, name, call_id, calls in rows:
        run = pending.pop(int(i))
        if shape != "object":
            db.execute("update runs set invalid=invalid+1 where id=?", (run,))
        elif typ == "llm.ai.response":
            for cid, tool in json.loads(calls or "[]"):
                if tool in TOOLS:
                    db.execute("update runs set requested=1 where id=?", (run,))
                if cid and tool:
                    db.execute("insert or ignore into calls values(?,?,?)", (run,cid,tool))
        elif name in TOOLS:
            db.execute("update runs set hit=1 where id=?", (run,))
        elif not name:
            db.execute("insert or ignore into unnamed values(?,?)", (run,call_id))
    for run in pending.values():  # An indexed event disappeared before its batch was read.
        db.execute("update runs set invalid=invalid+1 where id=?", (run,))
    db.executemany("update events set done=1 where id=?", [(i,) for i,_ in batch])


def process(db, table, flag, cols, size, callback):
    total = db.execute(f"select count(*) from {table}").fetchone()[0]
    done = db.execute(f"select count(*) from {table} where {flag}=1").fetchone()[0]
    rounds = 0
    while done < total:
        batch = db.execute(f"select {cols} from {table} where {flag}=0 order by id limit ?",(size,)).fetchall()
        try:
            with db:
                callback(db,batch)
        except TimeoutError:
            if len(batch)==1:
                raise SystemExit(f"{table} 单条仍超时，进度已保留。记录 ID={batch[0][0]}")
            size=max(1,len(batch)//2)
            print(f"{table} 超时，改为每批 {size}",flush=True)
            continue
        done+=len(batch)
        rounds+=1
        if rounds==1 or rounds%10==0 or done==total:
            print(f"{table} {done}/{total}",flush=True)


def report(db, directory, cutoff):
    names = ",".join(lit(x) for x in sorted(TOOLS))
    labels = ["有沙箱工具回执","有调用请求，未匹配到回执","事件无法解析或已缺失","有未识别工具回执","无模型或工具事件","未见沙箱工具调用"]
    counts=[0]*len(labels)
    invalid=0
    sql=f"""select r.id,thread,created,status,invalid,case
      when hit or exists(select 1 from unnamed u join calls c on c.run=u.run and c.cid=u.cid
        where u.run=r.id and c.name in ({names})) then 0
      when requested then 1 when invalid then 2
      when exists(select 1 from unnamed u where u.run=r.id and not exists
        (select 1 from calls c where c.run=u.run and c.cid=u.cid)) then 3
      when not exists(select 1 from events e where e.run=r.id) then 4 else 5 end
      from runs r order by created,id"""
    tmp=directory/"detail.partial"
    with tmp.open("w",encoding="utf-8-sig",newline="") as f:
        out=csv.writer(f)
        out.writerow(["run_id","thread_id","创建时间_北京","状态","无法解析或缺失事件数","沙箱证据"])
        for *row,level in db.execute(sql):
            counts[level]+=1
            invalid+=row[-1]
            out.writerow([*row,labels[level]])
    tmp.replace(directory/"detail.csv")
    total=sum(counts)
    print(f"北京时间 {START} 至 {cutoff}，总 Run 数 {total}")
    for label,n in zip(labels,counts):
        print(label,n)
    print("无法解析或已缺失的事件数",invalid)
    if total:
        print(f"有回执的 Run 占比 {counts[0]}/{total} = {counts[0]/total:.2%}")
        attempts=sum(counts[:2])
        print(f"有请求或回执的 Run 占比 {attempts}/{total} = {attempts/total:.2%}")
    print("逐 Run 明细",directory/"detail.csv")


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--out",type=Path,default=Path("run-sandbox-dec07-r3"))
    directory=ap.parse_args().out.resolve()
    os.umask(0o077)
    directory.mkdir(exist_ok=True)
    with (directory/"lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        db=sqlite3.connect(directory/"progress.sqlite")
        db.executescript("""
        create table if not exists snapshot(cutoff text, hi integer);
        create table if not exists runs(id text primary key,thread text,created text,status text,indexed integer default 0,
          hit integer default 0,requested integer default 0,invalid integer default 0);
        create index if not exists run_progress on runs(indexed,id);
        create table if not exists events(id integer primary key,run text,done integer default 0);
        create index if not exists event_progress on events(done,id);
        create index if not exists by_run on events(run);
        create table if not exists calls(run text,cid text,name text,primary key(run,cid,name));
        create table if not exists unnamed(run text,cid text,primary key(run,cid));
        """)
        initialize(db)
        cutoff,hi=db.execute("select cutoff,hi from snapshot").fetchone()
        total=db.execute("select count(*) from runs").fetchone()[0]
        print(f"统计截止 {cutoff}，范围内 Run 数 {total}，断点目录 {directory}",flush=True)
        process(db,"runs","indexed","id,thread",128,lambda d,b:index_events(d,b,cutoff,hi))
        process(db,"events","done","id,run",512,read_events)
        report(db,directory,cutoff)
        db.close()


if __name__=="__main__":
    main()
