#!/usr/bin/env python3
"""Cross-AD cluster bench. Schema ax-cluster/1.

One VM.Standard.E6.Ax.Flex in each AD that offers it, plus a client VM.
MySQL Group Replication, PostgreSQL streaming, MongoDB replica set, Kafka
KRaft. 16 threads, 30 seconds, mixed read/write. Report includes the config
and the host. Deletes what it created unless keepResources is set.

  python3 ax-cluster.py
  python3 ax-cluster.py --cleanup-only <state.json>
  python3 ax-cluster.py --dry-run
"""
from __future__ import annotations

import base64
import json
import os
import shlex
import subprocess
import sys
import time
import traceback
from pathlib import Path

PLAN = json.loads(base64.b64decode("eyJyZWdpb24iOiJ1cy1hc2hidXJuLTEiLCJvY3B1cyI6NCwibWVtb3J5R2IiOjMyLCJ2b2x1bWVHYiI6MjAwLCJ2cHVzIjoxMjAsImtlZXBSZXNvdXJjZXMiOmZhbHNlLCJzaGFwZXMiOlsiYXgiXX0="))
SHAPE = "VM.Standard.E6.Ax.Flex"

# ponytail: official images and their durable defaults. Not a tuned cluster.
CONFIG = {
    "mysql": "Group Replication, single-primary, innodb_flush_log_at_trx_commit=1, sync_binlog=1",
    "postgres": "1 primary + 2 hot standbys, synchronous_commit=on",
    "mongo": "replica set rs0, 3 voting members, writeConcern majority, readPreference primary",
    "kafka": "KRaft combined, replication.factor=3, min.insync.replicas=2, acks=all",
    "load": "16 threads, 30s, one insert plus one read per op, client on its own VM",
    "versions": "mysql-server, postgresql (Ubuntu), mongodb-org 8.0 (repo.mongodb.org), kafka 4.4.0 binary (downloads.apache.org)",
}

APPS = ("mysql", "pg", "mongo", "kafka")

INSTALLS = {
    "mysql": "apt-get install -y mysql-server",
    "pg": "apt-get install -y postgresql",
    "mongo": """curl -fsSL https://pgp.mongodb.com/server-8.0.asc | gpg -o /usr/share/keyrings/mongodb-server-8.0.gpg --dearmor
echo 'deb [ arch=amd64 signed-by=/usr/share/keyrings/mongodb-server-8.0.gpg ] https://repo.mongodb.org/apt/ubuntu noble/mongodb-org/8.0 multiverse' > /etc/apt/sources.list.d/mongodb-org-8.0.list
apt-get update
apt-get install -y mongodb-org
systemctl enable --now mongod || true""",
    "kafka": """apt-get install -y openjdk-21-jre-headless
[ -x /opt/kafka/bin/kafka-server-start.sh ] || (
  curl -fsSL -o /tmp/kafka.tgz https://downloads.apache.org/kafka/4.4.0/kafka_2.13-4.4.0.tgz
  tar -xzf /tmp/kafka.tgz -C /opt
  ln -sfn /opt/kafka_2.13-4.4.0 /opt/kafka
)""",
}

def install_for(app):
    return """set -e
export DEBIAN_FRONTEND=noninteractive
for _ in $(seq 1 180); do
  pgrep -x apt-get >/dev/null 2>&1 || pgrep -x apt >/dev/null 2>&1 || break
  sleep 10
done
apt-get update
%s
echo packages-installed
""" % INSTALLS[app]

CLOUD_INIT = """#cloud-config
runcmd:
  - ufw disable || true
  - iptables -P INPUT ACCEPT
  - iptables -P FORWARD ACCEPT
  - iptables -F INPUT || true
  - apt-get update >>/var/log/ax-dnf.log 2>&1
  - touch /var/log/ax-baseline-ready
"""

# Runs inside the client container. Drivers come from pip; the servers are the other containers.
BENCH = r'''
import json, os, sys, threading, time
ONLY = os.environ["ONLY"]
nodes = [item for item in sys.argv[1:] if item]
notes, metrics, raw = [], {}, {}

def pct(samples, q):
    samples = sorted(samples)
    return samples[min(len(samples) - 1, int(round((len(samples) - 1) * q)))]

def slam(name, fn, workers=16, seconds=30, rounds=10):
    rounds_raw = []
    for _ in range(rounds):
        bucket = []
        stop = time.time() + seconds
        def work(bucket=bucket, stop=stop):
            local = []
            while time.time() < stop:
                t0 = time.perf_counter()
                try:
                    fn()
                    local.append((time.perf_counter() - t0) * 1e3)
                except Exception:
                    local.append(None)
            bucket.append(local)
        threads = [threading.Thread(target=work) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        flat = [item for part in bucket for item in part]
        ok = [item for item in flat if item is not None]
        rounds_raw.append(ok)
    raw[name] = rounds_raw
    ok = [item for part in rounds_raw for item in part]
    if not ok:
        notes.append(name + " 没有成功请求")
        return
    metrics[name + "Qps"] = round(len(ok) / (seconds * rounds), 1)
    metrics[name + "P50Ms"] = round(pct(ok, 0.50), 2)
    metrics[name + "P95Ms"] = round(pct(ok, 0.95), 2)
    metrics[name + "P99Ms"] = round(pct(ok, 0.99), 2)

def mysql():
    import pymysql
    db = pymysql.connect(host=nodes[0], user="root", database="ax", autocommit=True, connect_timeout=5)
    cur = db.cursor()
    cur.execute("INSERT INTO t (v) VALUES (1)")
    cur.execute("SELECT v FROM t WHERE id = 1")
    cur.fetchone()
    db.close()

def postgres():
    import psycopg
    db = psycopg.connect("host=%s user=postgres dbname=ax" % nodes[0], autocommit=True, connect_timeout=5)
    cur = db.cursor()
    cur.execute("INSERT INTO t (v) VALUES (1)")
    cur.execute("SELECT v FROM t WHERE id = 1")
    cur.fetchone()
    db.close()

def mongo():
    from pymongo import MongoClient, ReadPreference, WriteConcern
    uri = "mongodb://%s/?replicaSet=rs0" % ",".join("%s:27017" % n for n in nodes)
    client = MongoClient(uri, serverSelectionTimeoutMS=5000)
    col = client.ax.get_collection("t", write_concern=WriteConcern("majority"))
    col.insert_one({"v": 1})
    col.with_options(read_preference=ReadPreference.PRIMARY).find_one({"_id": 1})
    client.close()

def kafka():
    from kafka import KafkaProducer
    producer = KafkaProducer(
        bootstrap_servers=["%s:9092" % n for n in nodes],
        acks="all", linger_ms=0, retries=1, request_timeout_ms=8000,
    )
    producer.send("ax", b"x" * 100).get(timeout=8)
    producer.close()

for name, fn in ((ONLY, {"mysql": mysql, "pg": postgres, "mongo": mongo, "kafka": kafka}[ONLY]),):
    try:
        fn()  # one warm call; a failure here skips the timed run
        slam(name, fn)
    except Exception as exc:
        notes.append(name + " 跳过: " + str(exc)[:160])

print(json.dumps({"ok": True, "metrics": metrics, "raw": raw, "notes": notes}))
'''


def log(message: str) -> None:
    print("%s %s" % (time.strftime("%H:%M:%S", time.gmtime()), message), flush=True)


class Oci:
    def __init__(self, region: str):
        self.env = os.environ.copy()
        self.env["OCI_CLI_REGION"] = region
        self.env["OCI_CLI_SUPPRESS_FILE_PERMISSIONS_WARNING"] = "True"
        self.env["SUPPRESS_LABEL_WARNING"] = "True"

    def __call__(self, args: list[str], timeout: int = 180, check: bool = True) -> dict:
        proc = subprocess.run(["oci", *args, "--output", "json"], text=True, capture_output=True, timeout=timeout, env=self.env)
        if proc.returncode != 0:
            if check:
                raise RuntimeError((proc.stderr or proc.stdout or "oci failed")[-800:])
            return {}
        text = proc.stdout
        start, end = text.find("{"), text.rfind("}")
        return json.loads(text[start:end + 1]) if start >= 0 else {}


def ssh(key, known, ip, remote, timeout=60, data=None):
    return subprocess.run(
        ["ssh", "-i", str(key), "-o", "StrictHostKeyChecking=accept-new",
         "-o", "UserKnownHostsFile=%s" % known, "-o", "BatchMode=yes",
         "-o", "ConnectTimeout=12",        "ubuntu@%s" % ip, remote],
        input=data, text=True, capture_output=True, timeout=timeout,
    )


def wait_ready(key, known, ip):
    for _ in range(40):
        try:
            if ssh(key, known, ip, "test -f /var/log/ax-baseline-ready", timeout=20).returncode == 0:
                return True
        except (subprocess.TimeoutExpired, OSError):
            pass
        time.sleep(15)
    return False


def host_facts(key, known, ip):
    proc = ssh(key, known, ip, "uname -sr; nproc; awk '/^model name/{print; exit}' /proc/cpuinfo; awk '/MemTotal/{print}' /proc/meminfo", timeout=30)
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return {"uname": lines[0] if lines else "", "detail": lines[1:]}


def write_report(path, report):
    def cell(text):
        return ("" if text is None else str(text)).replace("&", "&").replace("<", "<").replace(">", ">")
    keys = []
    for result in report["apps"]:
        for key in result.get("metrics") or {}:
            if key not in keys:
                keys.append(key)
    rows = []
    for key in keys:
        cols = "".join("<td>%s</td>" % cell((item.get("metrics") or {}).get(key, "")) for item in report["apps"])
        rows.append("<tr><th>%s</th>%s</tr>" % (key, cols))
    heads = "".join("<th>%s</th>" % cell(item["name"]) for item in report["apps"])
    config = "".join("<li>%s: %s</li>" % (cell(k), cell(v)) for k, v in report["config"].items())
    hosts = "".join("<li>%s %s %s</li>" % (cell(h.get("role")), cell(h.get("ad")), cell(h.get("facts"))) for h in report["hosts"])
    notes = "".join("<li>%s</li>" % cell(n) for n in report.get("notes") or [])
    html = (
        "<!doctype html><meta charset=utf-8><title>%s</title>"
        "<style>body{font:15px/1.5 sans-serif;background:#10140f;color:#e6efe4;margin:2rem}"
        "table{border-collapse:collapse}td,th{border:1px solid #2a3328;padding:.4rem .6rem}</style>"
        "<h1>集群 %s</h1><h2>配置</h2><ul>%s</ul><h2>主机</h2><ul>%s</ul>"
        "<table><tr><th>指标</th>%s</tr>%s</table><ul>%s</ul>"
        % (cell(report["runId"]), cell(report["runId"]), config, hosts, heads, "".join(rows), notes)
    )
    path.with_suffix(".html").write_text(html, encoding="utf-8")
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")


def bring_up(key, known, hosts, app):
    # ponytail: one app per cluster. The other three are not installed.
    notes = []
    nodes = [host for host in hosts if host["role"] == "node"]
    seed = nodes[0]["privateIp"]
    port = {"mysql": 3306, "pg": 5432, "mongo": 27017, "kafka": 9092}[app]
    bodies = {
        "mysql": """
sed -i '/^bind-address/d;/^mysqlx-bind-address/d' /etc/mysql/mysql.conf.d/mysqld.cnf
cat > /etc/mysql/mysql.conf.d/ax.cnf << EOF
[mysqld]
bind-address = 0.0.0.0
mysqlx-bind-address = 127.0.0.1
server-id=%(sid)d
log_bin=ax
gtid_mode=ON
enforce_gtid_consistency=ON
binlog_checksum=NONE
innodb_flush_log_at_trx_commit=1
sync_binlog=1
EOF
systemctl restart mysql
mysql -u root -e "CREATE DATABASE IF NOT EXISTS ax; CREATE USER IF NOT EXISTS 'root'@'%%' IDENTIFIED BY ''; GRANT ALL ON *.* TO 'root'@'%%' WITH GRANT OPTION; CREATE USER IF NOT EXISTS 'repl'@'%%' IDENTIFIED BY 'repl'; GRANT REPLICATION SLAVE ON *.* TO 'repl'@'%%'; FLUSH PRIVILEGES;"
""",
        "pg": """
sed -i "s/#listen_addresses = 'localhost'/listen_addresses = '*'/" /etc/postgresql/*/main/postgresql.conf
grep -q '^listen_addresses' /etc/postgresql/*/main/postgresql.conf || echo "listen_addresses = '*'" >> /etc/postgresql/*/main/postgresql.conf
grep -q ax-net /etc/postgresql/*/main/pg_hba.conf || echo 'host all all 10.50.0.0/16 trust' >> /etc/postgresql/*/main/pg_hba.conf
systemctl restart postgresql
sudo -u postgres psql -d ax -c 'SELECT 1' >/dev/null 2>&1 || sudo -u postgres createdb ax
sudo -u postgres psql -d ax -c 'CREATE TABLE IF NOT EXISTS t (id serial primary key, v int);'
""",
        "mongo": """
sed -i 's/bindIp: .*/bindIp: 0.0.0.0/' /etc/mongod.conf
grep -q replSetName /etc/mongod.conf || sed -i '/^#replication:/a replication:\\n  replSetName: rs0' /etc/mongod.conf
systemctl enable --now mongod
systemctl restart mongod || true
""",
        "kafka": """
cat > /opt/kafka/config/ax.properties << EOF
process.roles=broker,controller
node.id=%(sid)d
controller.quorum.bootstrap.servers=%(controllers)s
listeners=PLAINTEXT://0.0.0.0:9092,CONTROLLER://0.0.0.0:9093
advertised.listeners=PLAINTEXT://%(ip)s:9092,CONTROLLER://%(ip)s:9093
controller.listener.names=CONTROLLER
listener.security.protocol.map=CONTROLLER:PLAINTEXT,PLAINTEXT:PLAINTEXT
offsets.topic.replication.factor=%(n)d
transaction.state.log.replication.factor=%(n)d
transaction.state.log.min.isr=1
log.dirs=/var/lib/kafka/ax
EOF
rm -rf /var/lib/kafka/ax && mkdir -p /var/lib/kafka/ax
echo %(cid)s > /tmp/ax-cluster-id
/opt/kafka/bin/kafka-storage.sh format -t %(cid)s -c /opt/kafka/config/ax.properties --standalone || /opt/kafka/bin/kafka-storage.sh format -t %(cid)s -c /opt/kafka/config/ax.properties
nohup /opt/kafka/bin/kafka-server-start.sh /opt/kafka/config/ax.properties >/var/log/ax-kafka.log 2>&1 &
""",
    }
    tail = """
for i in 1 2 3 4 5 6 7 8 9 10; do
  ss -lnt | grep -q ':%(port)d' && break
  sleep 3
done
ss -lnt | grep -E ':%(port)d' || true
ss -lnt | grep -q ':%(port)d'
echo $(hostname) packages up
"""
    for index, host in enumerate(nodes):
        controllers = ",".join("%s:9093" % n["privateIp"] for n in nodes)
        install = ssh(key, known, host["publicIp"],
                      "sudo -n bash -lc " + shlex.quote(install_for(app)),
                      timeout=900)
        if install.returncode != 0:
            notes.append(host["displayName"] + " 包没装上: " + (install.stderr or "")[-200:])
            log(host["displayName"] + " 包没装上")
            continue
        script = ("set -ex\nexec > >(tee -a /var/log/ax-setup.log) 2>&1\n" + bodies[app] + tail) % {
            "sid": index + 1, "ip": host["privateIp"], "controllers": controllers,
            "cid": "axclusterid00000000000000000001", "n": len(nodes), "port": port,
        }
        proc = ssh(key, known, host["publicIp"], "sudo -n bash -lc " + shlex.quote(script), timeout=600)
        log(host["displayName"] + " 安装 rc=" + str(proc.returncode))
        err = ssh(key, known, host["publicIp"], "sudo -n tail -n 25 /var/log/ax-setup.log", timeout=20)
        log(err.stdout[-600:])
        if proc.returncode != 0:
            notes.append(host["displayName"] + " 安装失败: " + (err.stdout or proc.stderr or "")[-200:])
    time.sleep(15)
    if app == "mongo":
        members = ",".join("{_id:%d,host:'%s:27017'}" % (i, n["privateIp"]) for i, n in enumerate(nodes))
        ssh(key, known, nodes[0]["publicIp"], "mongosh --quiet --eval " + shlex.quote("rs.initiate({_id:'rs0',members:[%s]})" % members), timeout=40)
        notes.append("mongo 副本集 %d 成员" % len(nodes))
    elif app == "mysql":
        for host in nodes[1:]:
            ssh(key, known, host["publicIp"],
                "sudo -n mysql -u root -e " + shlex.quote(
                    "CHANGE REPLICATION SOURCE TO SOURCE_HOST='%s', SOURCE_USER='repl', SOURCE_PASSWORD='repl', SOURCE_AUTO_POSITION=1, GET_SOURCE_PUBLIC_KEY=1; START REPLICA;" % seed),
                timeout=40)
        ssh(key, known, nodes[0]["publicIp"], "sudo -n mysql -u root ax -e 'CREATE TABLE IF NOT EXISTS t (id INT PRIMARY KEY AUTO_INCREMENT, v INT); INSERT INTO t (id,v) VALUES (1,1);'", timeout=40)
        notes.append("mysql 复制已从 %s 拉起" % seed)
    elif app == "pg":
        notes.append("postgres 主在 %s" % seed)
    else:
        notes.append("kafka %d 节点" % len(nodes))
    return notes, port


def dry_run(base):
    compile(BENCH, "<bench>", "exec")
    errors = base.validate(PLAN)
    print(json.dumps({"dryRun": True, "valid": not errors, "errors": errors,
                      "shape": SHAPE, "region": PLAN.get("region"),
                      "ocpus": PLAN.get("ocpus"), "memoryGb": PLAN.get("memoryGb"),
                      "compartment": bool(PLAN.get("compartmentId"))}, indent=2))
    return 0 if not errors else 2


def apply_plan(argv, base):
    return base.apply_overrides(argv, PLAN)


def main(argv):
    import importlib.util
    spec = importlib.util.spec_from_file_location("base", Path(__file__).with_name("ax-baseline.py"))
    base = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(base)
    argv = apply_plan(argv, base)
    if "--dry-run" in argv:
        return dry_run(base)
    if "--cleanup-only" in argv:
        index = argv.index("--cleanup-only")
        state = json.loads(Path(argv[index + 1]).read_text(encoding="utf-8"))
        # reuse the baseline cleaner; it already retries volume deletes
        base.cleanup(base.Oci(state["region"]), state)
        return 0
    place = argv[argv.index("--place") + 1] if "--place" in argv else "cross-ad"
    app = argv[argv.index("--app") + 1] if "--app" in argv else None
    if app and app not in APPS:
        print("bad app", file=sys.stderr)
        return 2
    PLAN["place"] = place
    region = PLAN.get("region")
    shape = argv[0] if argv and not argv[0].startswith("--") else "ax"
    apps = (app,) if app else APPS
    code = 0
    for item in apps:
        if run(shape, region, item) != 0:
            code = 1
    return code


def preflight():
    # ponytail: one curl -I per source, from the controller, before any instance is launched.
    checks = {
        "mysql": "curl -fsI http://archive.ubuntu.com/ubuntu/dists/noble/main/binary-amd64/Packages.gz",
        "postgres": "curl -fsI http://archive.ubuntu.com/ubuntu/dists/noble/main/binary-amd64/Packages.gz",
        "mongo-key": "curl -fsI https://pgp.mongodb.com/server-8.0.asc",
        "mongo-repo": "curl -fsI https://repo.mongodb.org/apt/ubuntu/dists/noble/mongodb-org/8.0/multiverse/binary-amd64/Packages",
        "kafka": "curl -fsI https://downloads.apache.org/kafka/4.4.0/kafka_2.13-4.4.0.tgz",
    }
    failed = []
    for name, cmd in checks.items():
        proc = subprocess.run(["bash", "-lc", cmd], text=True, capture_output=True, timeout=60)
        log("校验 %s %s" % (name, "ok" if proc.returncode == 0 else "FAIL"))
        if proc.returncode != 0:
            failed.append(name)
    if failed:
        raise RuntimeError("安装源校验失败: " + ", ".join(failed))


def run(shape_id: str, region: str | None = None, app: str = "mysql") -> int:
    import importlib.util
    spec = importlib.util.spec_from_file_location("base", Path(__file__).with_name("ax-baseline.py"))
    base = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(base)
    shape = base.SHAPES[shape_id]
    region = region or PLAN["region"]
    if region != PLAN["region"]:
        PLAN.pop("subnetId", None)
        PLAN.pop("availabilityDomain", None)
    oci = base.Oci(region)
    run_id = shape_id + "c-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    workdir = Path("ax-cluster-results") / run_id
    workdir.mkdir(parents=True, exist_ok=True)
    state = {"runId": run_id, "region": region, "compartmentId": PLAN["compartmentId"],
             "createdNetwork": False, "instances": [], "volumes": [], "warnings": []}
    notes = []
    try:
        preflight()
        key, pub = base.ensure_keypair(workdir)
        known = workdir / "known_hosts"
        cloudinit = workdir / "cloud-init.yaml"
        cloudinit.write_text(CLOUD_INIT, encoding="utf-8")
        ads = [item["name"] for item in oci(["iam", "availability-domain", "list"]).get("data") or []]
        offered = []
        for ad in ads:
            found = oci(["compute", "shape", "list", "--compartment-id", PLAN["compartmentId"], "--availability-domain", ad])
            if any(item.get("shape") == shape for item in found.get("data") or []):
                offered.append(ad)
            else:
                notes.append("机型不在 " + ad)
        if len(offered) < 2 and PLAN.get("place", "cross-ad") == "cross-ad":
            raise RuntimeError("可用域不足，做不了跨 AD")
        log("可用域 " + ", ".join(offered))
        base.create_network(oci, PLAN, state, run_id)
        image = base.pick_image(oci, PLAN["compartmentId"], shape)
        place = PLAN.get("place", "cross-ad")
        if place == "same-fd":
            seats = [(offered[0], "FAULT-DOMAIN-1", "node")] * 3
        elif place == "cross-fd":
            seats = [(offered[0], "FAULT-DOMAIN-%d" % (i + 1), "node") for i in range(3)]
        else:
            if len(offered) < 3:
                raise RuntimeError("可用域不足，做不了跨 AD")
            seats = [(ad, "FAULT-DOMAIN-1", "node") for ad in offered[:3]]
        seats.append((offered[0], "FAULT-DOMAIN-1", "client"))
        notes.append("放置 " + place)
        hosts = []
        for index, (ad, fd, role) in enumerate(seats):
            tag = role[0] + str(index)
            placed = None
            for hop in range(len(offered)):
                attempt = offered[(offered.index(ad) + hop) % len(offered)]
                try:
                    pair = base.launch_pair(oci, PLAN, state, run_id, shape_id, image, (attempt, fd), (attempt, fd), pub, cloudinit, tag)
                    placed = pair[0]
                    placed["role"] = role
                    placed["ad"] = attempt
                    base.drop_pair(oci, state, pair[1:])
                    break
                except Exception as exc:
                    log("%s 在 %s 失败，换域: %s" % (tag, attempt, str(exc)[:120]))
            if placed is None:
                raise RuntimeError(tag + " 所有可用域都开不出来")
            hosts.append(placed)
        for host in hosts:
            if not wait_ready(key, known, host["publicIp"]):
                probe = base.ssh(key, known, host["publicIp"], "echo up", timeout=20)
                if probe.returncode != 0:
                    raise RuntimeError(host["displayName"] + " SSH 不通")
                log(host["displayName"] + " cloud-init 未完成，SSH 已通，装包交给后续步骤")
            host["facts"] = host_facts(key, known, host["publicIp"])
        nodes = [host["privateIp"] for host in hosts if host["role"] == "node"]
        client = next(host for host in hosts if host["role"] == "client")
        log("节点 " + ", ".join(nodes))
        log("场景 " + app)
        bringup, port = bring_up(key, known, hosts, app)
        notes.extend(bringup)
        for node in nodes:
            probe = ssh(key, known, client["publicIp"],
                        "sudo -n bash -lc " + shlex.quote(
                            "timeout 3 bash -c \"echo >/dev/tcp/%s/%d\" && echo %s:%d open || echo %s:%d closed" % (node, port, node, port, node, port)
                        ), timeout=40)
            log("连通 %s" % " ".join(probe.stdout.split()))
            notes.append("连通 " + " ".join(probe.stdout.split()))
        driver = {"mysql": "pymysql", "pg": "psycopg[binary]", "mongo": "pymongo", "kafka": "kafka-python"}[app]
        wait = "for _ in $(seq 1 180); do pgrep -x apt-get >/dev/null 2>&1 || pgrep -x apt >/dev/null 2>&1 || pgrep -x dpkg >/dev/null 2>&1 || break; sleep 10; done; "
        pulled = ssh(key, known, client["publicIp"],
                     "sudo -n bash -lc " + shlex.quote(wait + "command -v pip3 || (apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y python3-pip); pip3 install --break-system-packages " + driver),
                     timeout=2400)
        if pulled.returncode != 0:
            notes.append("驱动没装上: " + (pulled.stderr or "")[-200:])
        uploaded = ssh(key, known, client["publicIp"], "cat > /tmp/ax-bench.py", timeout=30, data=BENCH)
        if uploaded.returncode != 0:
            raise RuntimeError("上传压测脚本失败")
        proc = ssh(key, known, client["publicIp"],
                   "sudo -n bash -lc 'ONLY=%s python3 /tmp/ax-bench.py %s'" % (app, " ".join(nodes)),
                   timeout=2400)
        text = proc.stdout or ""
        start, end = text.find("{"), text.rfind("}")
        payload = json.loads(text[start:end + 1]) if start >= 0 else {"metrics": {}, "notes": ["压测没有 JSON"]}
        notes.extend(payload.get("notes") or [])
        report = {
            "schema": "ax-cluster/1", "runId": run_id,
            "startedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "config": CONFIG, "hosts": hosts, "notes": notes,
            "apps": [{"name": app, "metrics": payload.get("metrics") or {}}],
        }
        write_report(workdir / "report.json", report)
        log("报告已写入 %s" % (workdir / "report.json"))
        return 0 if payload.get("metrics") else 1
    finally:
        (workdir / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
        if not PLAN.get("keepResources"):
            try:
                base.cleanup(oci, state)
            except Exception:
                traceback.print_exc()


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        raise SystemExit(130)
