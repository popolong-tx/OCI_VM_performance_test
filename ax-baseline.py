#!/usr/bin/env python3
"""OCI platform baseline. Schema ax-baseline/1.

Builds a temporary pair of VMs per shape, runs CPU, memory, east-west
network, block volume, and userspace AES tests, writes report.json, then
deletes what it created unless keepResources is set.

Run in OCI Cloud Shell: python3 ax-baseline.py
Cleanup later:        python3 ax-baseline.py --cleanup-only <state.json>
Preview only:         python3 ax-baseline.py --dry-run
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

PLAN = json.loads(base64.b64decode("eyJyZWdpb24iOiJ1cy1hc2hidXJuLTEiLCJvY3B1cyI6NCwibWVtb3J5R2IiOjMyLCJ2b2x1bWVHYiI6MjAwLCJ2cHVzIjoxMjAsImtlZXBSZXNvdXJjZXMiOmZhbHNlLCJzaGFwZXMiOlsiZTUiLCJlNiIsImF4Il19"))

SHAPES = {
    "e5": "VM.Standard.E5.Flex",
    "e6": "VM.Standard.E6.Flex",
    "ax": "VM.Standard.E6.Ax.Flex",
}

DNF_CMD = (
    "ufw disable || true; systemctl disable --now nftables 2>/dev/null || true; "
    "iptables -P INPUT ACCEPT; iptables -P FORWARD ACCEPT; iptables -P OUTPUT ACCEPT; "
    "iptables -F; ip6tables -P INPUT ACCEPT 2>/dev/null || true; "
    "sed -i 's|http://[^ ]*archive.ubuntu.com/ubuntu|http://archive.ubuntu.com/ubuntu|g' /etc/apt/sources.list /etc/apt/sources.list.d/*.sources 2>/dev/null || true; "
    "apt-get update >>/var/log/ax-dnf.log 2>&1 && "
    "DEBIAN_FRONTEND=noninteractive apt-get install -y gcc g++ make autoconf automake libtool "
    "openssl iperf3 fio p7zip-full python3 numactl libaio1t64 tar gzip curl ca-certificates pkg-config "
    ">>/var/log/ax-dnf.log 2>&1 || { tail -n 15 /var/log/ax-dnf.log; exit 1; }"
)
SB_CMD = (
    "if ! command -v sysbench >/dev/null 2>&1; then "
    "{ cd /tmp && curl -fsSL -o sb.tgz https://github.com/akopytov/sysbench/archive/refs/tags/1.0.20.tar.gz "
    "&& rm -rf /tmp/sb && mkdir -p /tmp/sb && tar -xzf sb.tgz -C /tmp/sb --strip-components=1 "
    "&& cd /tmp/sb && ./autogen.sh && export CFLAGS='-O3 -march=native' "
    "&& ./configure --without-mysql && make -j$(nproc) && make install && ldconfig; "
    "} >>/var/log/ax-sysbench.log 2>&1 || { tail -n 20 /var/log/ax-sysbench.log; exit 1; }; fi"
)
CLOUD_INIT = "\n".join(
    [
        "#cloud-config",
        "runcmd:",
        "  - touch /var/log/ax-baseline-ready",
        "",
    ]
)

GUEST_PY = r'''
import json, os, re, shutil, subprocess, time

peer = os.environ["PEER"]
vol_gb = int(os.environ["VOL_GB"])
ocpus = int(os.environ["OCPUS"])
mem_gb = int(os.environ["MEM_GB"])
repeats = int(os.environ.get("REPEATS", "10"))
notes = []
metrics = {}
raw = {}

def keep(key, samples):
    raw[key] = samples
    metrics[key] = median(samples)

def median(samples):
    samples = sorted(samples)
    return samples[len(samples) // 2]

def run(cmd, timeout=180):
    return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)

def json_blob(text):
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None

cpu = ""
mhz = ""
try:
    for line in open("/proc/cpuinfo", encoding="utf-8", errors="replace"):
        if line.lower().startswith("model name") and not cpu:
            cpu = line.split(":", 1)[1].strip()
        if line.lower().startswith("cpu mhz") and not mhz:
            mhz = line.split(":", 1)[1].strip()
except OSError as exc:
    notes.append("cpuinfo: " + str(exc))
if mhz:
    notes.append("采样时 cpu MHz " + mhz)

def sysbench(threads, key):
    if not shutil.which("sysbench"):
        notes.append("sysbench 没装上，整数项跳过")
        return
    samples = []
    for _ in range(repeats):
        proc = run(["sysbench", "cpu", "--threads=%d" % threads, "--cpu-max-prime=20000", "--time=20", "run"], timeout=90)
        match = re.search(r"events per second:\s*([0-9.]+)", proc.stdout)
        if match:
            samples.append(float(match.group(1)))
    if samples:
        metrics[key] = median(samples)
        raw[key] = samples
    else:
        notes.append("sysbench threads=%d 没有结果" % threads)

if "sysbench 没装上" not in " ".join(notes):
    sysbench(1, "cpu1")
    if "sysbench 没装上" not in " ".join(notes):
        sysbench(ocpus, "cpuN")
    mem = []
    for _ in range(repeats):
        proc = run(["sysbench", "memory", "--memory-block-size=1M", "--memory-total-size=20G", "--threads=%d" % ocpus, "run"], timeout=120)
        match = re.search(r"([0-9.]+) MiB/sec", proc.stdout)
        if match:
            mem.append(float(match.group(1)))
    if mem:
        metrics["memMbps"] = median(mem)
        raw["memMbps"] = mem

triad_c = r"""
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <omp.h>
int main(int argc, char **argv) {
    size_t n = (argc > 1) ? strtoull(argv[1], 0, 10) : 20000000ULL;
    double *a = aligned_alloc(64, n * sizeof(double));
    double *b = aligned_alloc(64, n * sizeof(double));
    double *c = aligned_alloc(64, n * sizeof(double));
    if (!a || !b || !c) return 2;
    for (size_t i = 0; i < n; i++) { b[i] = 1.0; c[i] = 2.0; a[i] = 0.0; }
    double scalar = 3.0;
    double best = 0.0, copy = 0.0, scale = 0.0, add = 0.0;
    for (int trial = 0; trial < 5; trial++) {
        double t0 = omp_get_wtime();
        #pragma omp parallel for
        for (size_t i = 0; i < n; i++) c[i] = a[i];
        double dt = omp_get_wtime() - t0;
        if (dt > 0) { double mbs = (2.0 * (double)n * 8.0) / dt / 1e6; if (mbs > copy) copy = mbs; }
        t0 = omp_get_wtime();
        #pragma omp parallel for
        for (size_t i = 0; i < n; i++) b[i] = scalar * c[i];
        dt = omp_get_wtime() - t0;
        if (dt > 0) { double mbs = (2.0 * (double)n * 8.0) / dt / 1e6; if (mbs > scale) scale = mbs; }
        t0 = omp_get_wtime();
        #pragma omp parallel for
        for (size_t i = 0; i < n; i++) c[i] = a[i] + b[i];
        dt = omp_get_wtime() - t0;
        if (dt > 0) { double mbs = (3.0 * (double)n * 8.0) / dt / 1e6; if (mbs > add) add = mbs; }
        t0 = omp_get_wtime();
        #pragma omp parallel for
        for (size_t i = 0; i < n; i++) a[i] = b[i] + scalar * c[i];
        dt = omp_get_wtime() - t0;
        if (dt <= 0) continue;
        double mbs = (3.0 * (double)n * (double)sizeof(double)) / dt / 1e6;
        if (mbs > best) best = mbs;
    }
    printf("copy %.2f\nscale %.2f\nadd %.2f\ntriad %.2f\n", copy, scale, add, best);
    volatile double sink = a[n / 2];
    (void)sink;
    return 0;
}
"""
open("/tmp/ax-triad.c", "w", encoding="utf-8").write(triad_c)
built = run(["gcc", "-O3", "-fopenmp", "-march=native", "-o", "/tmp/ax-triad", "/tmp/ax-triad.c"], timeout=60)
if built.returncode == 0:
    count = min(800000000, max(200000000, mem_gb * 12000000))
    samples = []
    for _ in range(repeats):
        ran = run(["/tmp/ax-triad", str(count)], timeout=600)
        if ran.returncode == 0 and ran.stdout.strip():
            vals = dict(line.split() for line in ran.stdout.splitlines() if " " in line)
            samples.append(vals)
    if samples:
        for name in ("copy", "scale", "add", "triad"):
            metrics[name] = median([float(item[name]) for item in samples])
            raw[name] = [float(item[name]) for item in samples]
    else:
        notes.append("triad 运行失败")
else:
    notes.append("gcc triad 失败")

def net_take(blob, *path):
    cur = blob
    for part in path:
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur

def iperf(args, picks):
    if not shutil.which("iperf3"):
        notes.append("iperf3 缺失")
        return
    bags = {key: [] for key, _, _ in picks}
    for _ in range(repeats):
        proc = run(["iperf3", "-c", peer] + args, timeout=45)
        blob = json_blob(proc.stdout) or json_blob(proc.stderr)
        if not blob:
            continue
        for key, path, scale in picks:
            value = net_take(blob, *path)
            if value is None:
                continue
            try:
                bags[key].append(float(value) / scale)
            except (TypeError, ValueError, ZeroDivisionError):
                pass
    for key, _, _ in picks:
        if bags[key]:
            metrics[key] = median(bags[key])
            raw[key] = bags[key]
        else:
            notes.append(key + " 字段缺失")

iperf(
    ["-t", "10", "-P", "8", "-J"],
    [
        ("tcpMbps", ("end", "sum_received", "bits_per_second"), 1e6),
        ("tcpRetrans", ("end", "sum_sent", "retransmits"), 1),
        ("tcpRttMs", ("end", "sum_received", "mean_rtt"), 1000),
    ],
)
iperf(
    ["-R", "-t", "10", "-P", "8", "-J"],
    [("tcpMbpsRev", ("end", "sum_received", "bits_per_second"), 1e6)],
)
iperf(
    ["-u", "-l", "64", "-b", "0", "-t", "10", "-P", "4", "-J"],
    [
        ("udpPps", ("end", "sum", "packets"), 1),
        ("udpLostPct", ("end", "sum", "lost_percent"), 1),
        ("udpJitterMs", ("end", "sum", "jitter_ms"), 1),
    ],
)
if "udpPps" in metrics:
    seconds = 10
    metrics["udpPps"] = metrics["udpPps"] / seconds
    raw["udpPps"] = [item / seconds for item in raw.get("udpPps", [])]

avgs = []
maxes = []
for _ in range(repeats):
    rr = run(["ping", "-c", "20", "-i", "0.2", "-q", peer], timeout=30)
    rtt = re.search(r"= [\d.]+/([\d.]+)/([\d.]+)/", rr.stdout)
    if rtt:
        avgs.append(float(rtt.group(1)))
        maxes.append(float(rtt.group(2)))
if avgs:
    metrics["rttAvgMs"] = median(avgs)
    raw["rttAvgMs"] = avgs
    metrics["rttMaxMs"] = median(maxes)
    raw["rttMaxMs"] = maxes
else:
    notes.append("ping 没有 RTT")

# ponytail: one TCP_RR sample, not a latency histogram. Add sockperf if p99 matters.
rr_py = r"""
import socket, time, sys
peer, port, n = sys.argv[1], 5202, 2000
s = socket.create_connection((peer, port), timeout=5)
s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
payload = b"x" * 64
s.sendall(b"ready!!!")
s.recv(8)
times = []
for _ in range(n):
    t0 = time.perf_counter()
    s.sendall(payload)
    got = b""
    while len(got) < 64:
        got += s.recv(64 - len(got))
    times.append((time.perf_counter() - t0) * 1e6)
times.sort()
print("%.1f %.1f" % (times[len(times) // 2], times[int(len(times) * 0.99)]))
"""
open("/tmp/ax-rr.py", "w", encoding="utf-8").write(rr_py)
mids = []
p99s = []
for _ in range(repeats):
    rr = run(["python3", "/tmp/ax-rr.py", peer], timeout=60)
    parts = rr.stdout.strip().split()
    if rr.returncode == 0 and len(parts) == 2:
        mids.append(float(parts[0]))
        p99s.append(float(parts[1]))
if mids:
    metrics["tcpRrUs"] = median(mids)
    raw["tcpRrUs"] = mids
    metrics["tcpRrP99Us"] = median(p99s)
    raw["tcpRrP99Us"] = p99s
else:
    notes.append("TCP RR 没有结果")

def root_disk():
    proc = run(["findmnt", "-n", "-o", "SOURCE", "/"], timeout=10)
    source = proc.stdout.strip()
    if not source:
        return ""
    parent = run(["lsblk", "-no", "PKNAME", source], timeout=10)
    name = parent.stdout.strip().splitlines()
    if name and name[0]:
        return name[0].strip()
    base = os.path.basename(source)
    return base.rstrip("0123456789")

def find_disk():
    skip = root_disk()
    best = None
    best_delta = 10 ** 9
    for name in os.listdir("/sys/block"):
        if name.startswith(("loop", "ram", "fd", "dm")):
            continue
        if name == skip:
            continue
        try:
            sectors = int(open("/sys/block/%s/size" % name, encoding="utf-8").read().strip())
        except OSError:
            continue
        gb = sectors * 512 / (1024 ** 3)
        delta = abs(gb - vol_gb)
        if delta < best_delta:
            best_delta = delta
            best = "/dev/" + name
    if best is None or best_delta > max(8, vol_gb * 0.08):
        return None
    return best

disk = find_disk()

def fio(extra, key, field, metric="iops"):
    if not disk:
        notes.append("没找到 %d GB 附近的数据盘" % vol_gb)
        return
    if not shutil.which("fio"):
        notes.append("fio 缺失")
        return
    cmd = [
        "fio", "--name=ax", "--filename", disk, "--direct=1",
        "--runtime=20", "--time_based=1", "--group_reporting", "--output-format=json",
        "--ioengine=libaio",
    ] + extra
    samples = []
    for _ in range(repeats):
        proc = run(cmd, timeout=90)
        blob = json_blob(proc.stdout)
        if not blob or proc.returncode != 0:
            continue
        try:
            block = blob["jobs"][0][field]
            if metric == "lat_ns":
                samples.append(float(block["lat_ns"]["mean"]))
            elif metric == "bw":
                # fio bw is KiB/s. 1M blocks report ~1e6, which is ~1000 MB/s, not 1e6 MB/s.
                samples.append(float(block["bw"]) * 1024 / 1e6)
            else:
                samples.append(float(block["iops"]))
        except (KeyError, IndexError, TypeError, ValueError):
            pass
    if not samples:
        cmd = [item if item != "libaio" else "psync" for item in cmd]
        proc = run(cmd, timeout=90)
        blob = json_blob(proc.stdout)
        notes.append("fio 改用 psync")
        try:
            block = blob["jobs"][0][field]
            samples.append(float(block["iops"]))
        except (KeyError, IndexError, TypeError, ValueError):
            notes.append(key + " 字段缺失")
            return
    metrics[key] = median(samples)
    raw[key] = samples

fio(["--rw=randread", "--bs=4k", "--iodepth=1", "--numjobs=1", "--readonly"], "fioReadLatNs", "read", "lat_ns")
fio(["--rw=randread", "--bs=4k", "--iodepth=32", "--numjobs=4", "--readonly"], "fioReadIops", "read")
fio(["--rw=read", "--bs=1M", "--iodepth=32", "--numjobs=4", "--readonly"], "fioSeqReadMbps", "read", "bw")
fio(["--rw=write", "--bs=1M", "--iodepth=32", "--numjobs=4"], "fioSeqWriteMbps", "write", "bw")
fio(["--rw=randwrite", "--bs=4k", "--iodepth=32", "--numjobs=4"], "fioWriteIops", "write")
fio(["--rw=randwrite", "--bs=4k", "--iodepth=1", "--numjobs=1", "--fsync=1"], "fioFsyncIops", "write")

if shutil.which("openssl"):
    samples = []
    for _ in range(repeats):
        proc = run(["openssl", "speed", "-seconds", "5", "-bytes", "16384", "-evp", "AES-256-GCM"], timeout=30)
        text = proc.stdout + "\n" + proc.stderr
        match = re.search(r"AES-256-GCM\s+([0-9.]+)k", text, re.I)
        if match:
            samples.append(float(match.group(1)) * 1000.0)
    if samples:
        metrics["aesGcm"] = median(samples)
        raw["aesGcm"] = samples
    else:
        notes.append("openssl 没有解析出 aes-256-gcm")
else:
    notes.append("openssl 缺失")

if shutil.which("7zz") or shutil.which("7z"):
    bin = "7zz" if shutil.which("7zz") else "7z"
    samples = []
    for _ in range(repeats):
        proc = run([bin, "b", "-mmt=%d" % ocpus], timeout=180)
        match = re.search(r"Avr:\s+\d+\s+(\d+)", proc.stdout)
        if match:
            samples.append(float(match.group(1)))
    if samples:
        metrics["sevenZip"] = median(samples)
        raw["sevenZip"] = samples
    else:
        notes.append("7-zip 没有结果")
else:
    notes.append("7-zip 没装上")

seen = []
deduped = []
for note in notes:
    if note not in seen:
        seen.append(note)
        deduped.append(note)

print(json.dumps({
    "ok": True,
    "cpuModel": cpu,
    "nproc": os.cpu_count(),
    "metrics": metrics,
    "raw": raw,
    "notes": deduped,
}))
'''


def log(message: str) -> None:
    stamp = time.strftime("%H:%M:%S", time.gmtime())
    print("%s %s" % (stamp, message), flush=True)


def placements(ads: list[str], fds: list[str]) -> list[tuple]:
    # ponytail: regional subnet already spans ADs. One pair per cross-AD hop, not every FD.
    names = fds[:3] or ["FAULT-DOMAIN-1"]
    home = ads[0]
    pairs = [((home, fd), (home, fd), "s%d" % (i + 1)) for i, fd in enumerate(names)]
    pairs += [
        ((home, names[i]), (home, names[(i + 1) % len(names)]), "x%d" % (i + 1))
        for i in range(len(names))
        if len(names) > 1
    ]
    # shape list is empty in an AD that does not offer the shape; skip those hops
    offered = [ad for ad in ads if ad]
    pairs += [
        ((offered[i], names[0]), (offered[(i + 1) % len(offered)], names[0]), "a%d" % (i + 1))
        for i in range(len(offered))
        if len(offered) > 1
    ]
    return pairs


def drop_pair(oci: Oci, state: dict, pair: list[dict]) -> None:
    ids = [item["ocid"] for item in pair if item.get("ocid")]
    for instance_id in ids:
        try:
            oci(
                ["compute", "instance", "terminate", "--instance-id", instance_id, "--preserve-boot-volume", "false", "--force"],
                timeout=120,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            log("terminate %s: %s" % (instance_id, exc))
    for instance_id in ids:
        for _ in range(40):
            try:
                body = oci(["compute", "instance", "get", "--instance-id", instance_id], timeout=60, check=False)
            except (subprocess.TimeoutExpired, OSError):
                break
            life = (body.get("data") or {}).get("lifecycle-state")
            if not life or life == "TERMINATED":
                break
            time.sleep(10)
    for volume_id in list(state.get("volumes", [])):
        for _ in range(12):
            try:
                attachments = oci(["compute", "volume-attachment", "list", "--compartment-id", state["compartmentId"],
                                    "--volume-id", volume_id], timeout=60, check=False).get("data") or []
                for attachment in attachments:
                    if attachment.get("lifecycle-state") in ("ATTACHED", "ATTACHING"):
                        oci(["compute", "volume-attachment", "detach", "--volume-attachment-id", attachment["id"], "--force"],
                            timeout=60, check=False)
                if any(item.get("lifecycle-state") in ("ATTACHED", "ATTACHING", "DETACHING") for item in attachments):
                    time.sleep(15)
                    continue
                oci(["bv", "volume", "delete", "--volume-id", volume_id, "--force"], timeout=60, check=False)
                body = oci(["bv", "volume", "get", "--volume-id", volume_id], timeout=60, check=False)
            except (subprocess.TimeoutExpired, OSError) as exc:
                log("volume %s: %s" % (volume_id, exc))
                break
            life = (body.get("data") or {}).get("lifecycle-state")
            if not life or life in ("TERMINATING", "TERMINATED"):
                break
            time.sleep(15)
    state["volumes"] = []
    state["instances"] = [item for item in state.get("instances", []) if item not in ids]


def validate(plan: dict) -> list[str]:
    errors = []
    region = plan.get("region", "")
    if not isinstance(region, str) or not region.replace("-", "").isalnum():
        errors.append("bad region")
    compartment = plan.get("compartmentId", "")
    if not isinstance(compartment, str) or not (
        compartment.startswith("ocid1.compartment.") or compartment.startswith("ocid1.tenancy.")
    ):
        errors.append("bad compartment")
    subnet = plan.get("subnetId") or ""
    if subnet and not str(subnet).startswith("ocid1.subnet."):
        errors.append("bad subnet")
    cidr = str(plan.get("sshCidr") or "0.0.0.0/0")
    plan["sshCidr"] = cidr
    parts = cidr.split("/")
    if len(parts) != 2 or parts[1] == "" or not parts[1].isdigit():
        errors.append("bad cidr")
    ocpus = plan.get("ocpus")
    memory = plan.get("memoryGb")
    if not isinstance(ocpus, int) or not 1 <= ocpus <= 94:
        errors.append("bad ocpus")
    if not isinstance(memory, int) or memory < ocpus or memory > 712 or memory > ocpus * 64:
        errors.append("bad memory")
    volume = plan.get("volumeGb")
    vpus = plan.get("vpus")
    if not isinstance(volume, int) or not 100 <= volume <= 2048:
        errors.append("bad volume")
    if not isinstance(vpus, int) or vpus < 10 or vpus > 120 or vpus % 10 != 0:
        errors.append("bad vpus")
    shapes = plan.get("shapes") or []
    if not shapes or any(item not in SHAPES for item in shapes):
        errors.append("bad shapes")
    return errors


class Oci:
    def __init__(self, region: str):
        self.env = os.environ.copy()
        self.env["PATH"] = os.path.expanduser("~/bin") + ":" + self.env.get("PATH", "")
        self.env["OCI_CLI_REGION"] = region
        self.env["OCI_CLI_SUPPRESS_FILE_PERMISSIONS_WARNING"] = "True"

    def __call__(self, args: list[str], timeout: int = 180, check: bool = True) -> dict:
        cmd = ["oci", *args, "--output", "json"]
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, env=self.env)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "oci failed")[-1200:]
            if check:
                raise RuntimeError(detail)
            log(detail)
            return {}
        text = proc.stdout
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end < start:
            if check:
                raise RuntimeError(text[-800:] or "empty oci response")
            return {}
        return json.loads(text[start : end + 1])


def ssh(key: Path, known: Path, ip: str, remote: str, timeout: int = 30, data: str | None = None) -> subprocess.CompletedProcess[str]:
    cmd = [
        "ssh",
        "-i",
        str(key),
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "UserKnownHostsFile=%s" % known,
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=12",
        "ubuntu@%s" % ip,
        remote,
    ]
    return subprocess.run(cmd, input=data, text=True, capture_output=True, timeout=timeout)


def wait_ready(key: Path, known: Path, ip: str) -> bool:
    for _ in range(60):
        try:
            proc = ssh(key, known, ip, "test -f /var/log/ax-baseline-ready", timeout=20)
            if proc.returncode == 0:
                return True
        except (subprocess.TimeoutExpired, OSError):
            pass
        time.sleep(15)
    return False


def cleanup(oci: Oci, state: dict) -> None:
    log("开始释放资源")
    for instance_id in state.get("instances", []):
        try:
            oci(
                ["compute", "instance", "terminate", "--instance-id", instance_id, "--preserve-boot-volume", "false", "--force"],
                timeout=120,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            log("terminate %s: %s" % (instance_id, exc))
    for instance_id in state.get("instances", []):
        for _ in range(60):
            try:
                body = oci(["compute", "instance", "get", "--instance-id", instance_id], timeout=60, check=False)
            except (subprocess.TimeoutExpired, OSError):
                break
            life = (body.get("data") or {}).get("lifecycle-state")
            if not life or life == "TERMINATED":
                break
            time.sleep(15)
    for volume_id in state.get("volumes", []):
        for _ in range(12):
            try:
                attachments = oci(
                    ["compute", "volume-attachment", "list", "--compartment-id", state["compartmentId"], "--volume-id", volume_id],
                    timeout=60,
                    check=False,
                ).get("data") or []
                for attachment in attachments:
                    if attachment.get("lifecycle-state") in ("ATTACHED", "ATTACHING"):
                        oci(
                            ["compute", "volume-attachment", "detach", "--volume-attachment-id", attachment["id"], "--force"],
                            timeout=60,
                            check=False,
                        )
                if any(item.get("lifecycle-state") in ("ATTACHED", "ATTACHING", "DETACHING") for item in attachments):
                    time.sleep(15)
                    continue
                oci(["bv", "volume", "delete", "--volume-id", volume_id, "--force"], timeout=60, check=False)
                body = oci(["bv", "volume", "get", "--volume-id", volume_id], timeout=60, check=False)
            except (subprocess.TimeoutExpired, OSError) as exc:
                log("volume %s: %s" % (volume_id, exc))
                break
            life = (body.get("data") or {}).get("lifecycle-state")
            if not life or life in ("TERMINATING", "TERMINATED"):
                break
            time.sleep(15)
    if state.get("nsgId"):
        for _ in range(12):
            try:
                proc = subprocess.run(
                    ["oci", "network", "nsg", "delete", "--nsg-id", state["nsgId"], "--force", "--output", "json"],
                    text=True,
                    capture_output=True,
                    timeout=180,
                    env=oci.env,
                )
                if proc.returncode == 0:
                    break
                log("nsg: " + ((proc.stderr or proc.stdout or "")[-200:]))
            except (subprocess.TimeoutExpired, OSError) as exc:
                log("nsg: %s" % exc)
                break
            time.sleep(15)
    if not state.get("createdNetwork"):
        log("保留已有子网，不删除 VCN")
        return
    if state.get("rtId"):
        try:
            oci(
                ["network", "route-table", "update", "--rt-id", state["rtId"], "--route-rules", "[]", "--force"],
                timeout=180,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            log("route: %s" % exc)
    for _ in range(12):
        if not state.get("subnetId"):
            break
        try:
            proc = subprocess.run(
                ["oci", "network", "subnet", "delete", "--subnet-id", state["subnetId"], "--force", "--output", "json"],
                text=True,
                capture_output=True,
                timeout=180,
                env=oci.env,
            )
            if proc.returncode == 0:
                break
        except (subprocess.TimeoutExpired, OSError):
            pass
        time.sleep(10)
    if state.get("igwId"):
        try:
            oci(["network", "internet-gateway", "delete", "--ig-id", state["igwId"], "--force"], timeout=180, check=False)
        except (subprocess.TimeoutExpired, OSError) as exc:
            log("igw: %s" % exc)
    if state.get("vcnId"):
        for _ in range(12):
            try:
                proc = subprocess.run(
                    ["oci", "network", "vcn", "delete", "--vcn-id", state["vcnId"], "--force", "--output", "json"],
                    text=True,
                    capture_output=True,
                    timeout=180,
                    env=oci.env,
                )
                if proc.returncode == 0:
                    break
            except (subprocess.TimeoutExpired, OSError):
                pass
            time.sleep(10)
    log("释放结束")


def write_html(report: dict, path: Path) -> None:
    def cell(text: object) -> str:
        raw = "" if text is None else str(text)
        return raw.replace("&", "&").replace("<", "<").replace(">", ">")

    rows = []
    metrics = ["cpu1", "cpuN", "triad", "tcpMbps", "tcpMbpsRev", "tcpRetrans", "tcpRttMs", "udpPps", "udpLostPct", "udpJitterMs", "rttAvgMs", "rttMaxMs", "tcpRrUs", "tcpRrP99Us", "fioReadLatNs", "fioReadIops", "fioSeqReadMbps", "fioFsyncIops", "aesGcm"]
    for metric in metrics:
        cols = []
        for result in report["results"]:
            value = (result.get("metrics") or {}).get(metric, "")
            cols.append("<td>%s</td>" % cell(value))
        rows.append("<tr><th>%s</th>%s</tr>" % (metric, "".join(cols)))
    heads = "".join(
        "<th>%s<br>%s</th>" % (cell(result.get("case") or result["shapeId"]), cell(result.get("placement", "")))
        for result in report["results"]
    )
    notes = []
    for result in report["results"]:
        for note in result.get("notes") or []:
            notes.append("<li>%s: %s</li>" % (cell(result.get("case") or result["shapeId"]), cell(note)))
    for warning in report.get("warnings") or []:
        notes.append("<li>%s</li>" % cell(warning))
    html = (
        "<!doctype html><meta charset=utf-8><title>%s</title>"
        "<style>body{font:15px/1.5 sans-serif;background:#10140f;color:#e6efe4;margin:2rem}"
        "table{border-collapse:collapse}td,th{border:1px solid #2a3328;padding:.4rem .6rem;text-align:right}"
        "th{text-align:left}</style>"
        "<h1>平台基线 %s</h1><p>把 report.json 放回基线台看判定。这份 HTML 只有原始数字。</p>"
        "<table><tr><th>指标</th>%s</tr>%s</table><ul>%s</ul>"
        % (cell(report["runId"]), cell(report["runId"]), heads, "".join(rows), "".join(notes))
    )
    path.write_text(html, encoding="utf-8")


def pick_image(oci: Oci, compartment: str, shape: str) -> str:
    body = oci(
        [
            "compute", "image", "list",
            "--compartment-id", compartment,
            "--operating-system", "Canonical Ubuntu",
            "--operating-system-version", "24.04",
            "--shape", shape,
            "--sort-by", "TIMECREATED",
            "--sort-order", "DESC",
            "--limit", "40",
        ],
        timeout=180,
    )
    images = body.get("data") or []
    for image in images:
        name = image.get("display-name") or ""
        lowered = name.lower()
        if "aarch64" in lowered or "gpu" in lowered or "arm" in lowered:
            continue
        if image.get("id"):
            return image["id"]
    raise RuntimeError("没有找到 %s 可用的 Ubuntu 24.04 镜像" % shape)


def create_network(oci: Oci, plan: dict, state: dict, run_id: str) -> None:
    compartment = plan["compartmentId"]
    if plan.get("subnetId"):
        body = oci(["network", "subnet", "get", "--subnet-id", plan["subnetId"]])
        state["subnetId"] = plan["subnetId"]
        state["vcnId"] = body["data"]["vcn-id"]
        state["subnetCidr"] = body["data"]["cidr-block"]
        state["createdNetwork"] = False
        state["warnings"].append("使用已有子网，脚本不会改安全列表。子网需放行网段内全部协议，以及 SSH CIDR 的 22 端口。")
    else:
        vcn = oci(
            [
                "network", "vcn", "create",
                "--compartment-id", compartment,
                "--cidr-block", "10.50.0.0/16",
                "--display-name", run_id + "-vcn",
                "--dns-label", "ax" + run_id[-6:],
                "--freeform-tags", json.dumps({"ax-baseline": run_id}),
                "--wait-for-state", "AVAILABLE",
                "--max-wait-seconds", "600",
            ],
            timeout=700,
        )
        state["vcnId"] = vcn["data"]["id"]
        state["rtId"] = vcn["data"]["default-route-table-id"]
        state["slId"] = vcn["data"]["default-security-list-id"]
        igw = oci(
            [
                "network", "internet-gateway", "create",
                "--compartment-id", compartment,
                "--vcn-id", state["vcnId"],
                "--is-enabled", "true",
                "--display-name", run_id + "-igw",
                "--wait-for-state", "AVAILABLE",
                "--max-wait-seconds", "600",
            ],
            timeout=700,
        )
        state["igwId"] = igw["data"]["id"]
        oci(
            [
                "network", "route-table", "update",
                "--rt-id", state["rtId"],
                "--force",
                "--route-rules", json.dumps([{"cidrBlock": "0.0.0.0/0", "networkEntityId": state["igwId"]}]),
            ]
        )
        ingress = [
            {
                "source": plan["sshCidr"],
                "sourceType": "CIDR_BLOCK",
                "protocol": "6",
                "isStateless": False,
                "tcpOptions": {"destinationPortRange": {"min": 22, "max": 22}},
            },
            {"source": "10.50.0.0/16", "sourceType": "CIDR_BLOCK", "protocol": "all", "isStateless": False},
        ]
        egress = [{"destination": "0.0.0.0/0", "protocol": "all", "isStateless": False}]
        oci(
            [
                "network", "security-list", "update",
                "--security-list-id", state["slId"],
                "--force",
                "--ingress-security-rules", json.dumps(ingress),
                "--egress-security-rules", json.dumps(egress),
            ]
        )
        subnet = oci(
            [
                "network", "subnet", "create",
                "--compartment-id", compartment,
                "--vcn-id", state["vcnId"],
                "--cidr-block", "10.50.1.0/24",
                "--display-name", run_id + "-sub",
                "--dns-label", "sub" + run_id[-6:],
                "--prohibit-public-ip-on-vnic", "false",
                "--freeform-tags", json.dumps({"ax-baseline": run_id}),
                "--wait-for-state", "AVAILABLE",
                "--max-wait-seconds", "600",
            ],
            timeout=700,
        )
        state["subnetId"] = subnet["data"]["id"]
        state["subnetCidr"] = "10.50.1.0/24"
        state["createdNetwork"] = True
    nsg = oci(
        [
            "network", "nsg", "create",
            "--compartment-id", compartment,
            "--vcn-id", state["vcnId"],
            "--display-name", run_id + "-nsg",
            "--freeform-tags", json.dumps({"ax-baseline": run_id}),
            "--wait-for-state", "AVAILABLE",
            "--max-wait-seconds", "600",
        ],
        timeout=700,
    )
    state["nsgId"] = nsg["data"]["id"]
    rules = [
        {
            "direction": "INGRESS",
            "source": plan["sshCidr"],
            "sourceType": "CIDR_BLOCK",
            "protocol": "6",
            "isStateless": False,
            "tcpOptions": {"destinationPortRange": {"min": 22, "max": 22}},
        },
        {
            "direction": "INGRESS",
            "source": "10.50.0.0/16",
            "sourceType": "CIDR_BLOCK",
            "protocol": "all",
            "isStateless": False,
        },
        {
            "direction": "EGRESS",
            "destination": "0.0.0.0/0",
            "destinationType": "CIDR_BLOCK",
            "protocol": "all",
            "isStateless": False,
        },
    ]
    oci(["network", "nsg", "rules", "add", "--nsg-id", state["nsgId"], "--security-rules", json.dumps(rules)])


def launch_pair(oci: Oci, plan: dict, state: dict, run_id: str, shape_id: str, image: str, bench_at: tuple, peer_at: tuple, key_pub: Path, cloudinit: Path, tag: str) -> list[dict]:
    hosts = []
    shape = SHAPES[shape_id]
    for role, (ad, fd) in (("bench", bench_at), ("peer", peer_at)):
        name = "%s-%s" % (run_id, tag + ("a" if role == "bench" else "b"))
        log("启动 %s %s" % (name, fd))
        body = oci(
            [
                "compute", "instance", "launch",
                "--compartment-id", plan["compartmentId"],
                "--availability-domain", ad,
                "--fault-domain", fd,
                "--shape", shape,
                "--shape-config", json.dumps({"ocpus": plan["ocpus"], "memoryInGBs": plan["memoryGb"]}),
                "--image-id", image,
                "--subnet-id", state["subnetId"],
                "--assign-public-ip", "true",
                "--nsg-ids", json.dumps([state["nsgId"]]),
                "--ssh-authorized-keys-file", str(key_pub),
                "--display-name", name,
                "--freeform-tags", json.dumps({"ax-baseline": run_id, "role": role}),
                "--user-data-file", str(cloudinit),
                "--wait-for-state", "RUNNING",
                "--max-wait-seconds", "1800",
            ],
            timeout=1900,
        )
        instance_id = body["data"]["id"]
        state["instances"].append(instance_id)
        vnic = oci(["compute", "instance", "list-vnics", "--instance-id", instance_id])
        nic = (vnic.get("data") or [{}])[0]
        host = {
            "shapeId": shape_id,
            "role": role,
            "displayName": name,
            "ocid": instance_id,
            "publicIp": nic.get("public-ip"),
            "privateIp": nic.get("private-ip"),
            "faultDomain": fd,
            "availabilityDomain": ad,
        }
        if role == "bench":
            volume = oci(
                [
                    "bv", "volume", "create",
                    "--compartment-id", plan["compartmentId"],
                    "--availability-domain", ad,
                    "--display-name", name + "-data",
                    "--size-in-gbs", str(plan["volumeGb"]),
                    "--vpus-per-gb", str(plan["vpus"]),
                    "--freeform-tags", json.dumps({"ax-baseline": run_id}),
                    "--wait-for-state", "AVAILABLE",
                    "--max-wait-seconds", "900",
                ],
                timeout=1000,
            )
            volume_id = volume["data"]["id"]
            state["volumes"].append(volume_id)
            oci(
                [
                    "compute", "volume-attachment", "attach",
                    "--instance-id", instance_id,
                    "--volume-id", volume_id,
                    "--type", "paravirtualized",
                    "--wait-for-state", "ATTACHED",
                    "--max-wait-seconds", "600",
                ],
                timeout=700,
            )
        hosts.append(host)
    return hosts


def bench_shape(key: Path, known: Path, plan: dict, hosts: list[dict]) -> dict:
    bench = next(item for item in hosts if item["role"] == "bench")
    peer = next(item for item in hosts if item["role"] == "peer")
    shape_id = bench["shapeId"]
    if not bench.get("publicIp") or not peer.get("publicIp") or not peer.get("privateIp"):
        return {"shapeId": shape_id, "ok": False, "error": "缺少公网或私网地址", "metrics": {}, "notes": []}
    log("等待 cloud-init %s" % bench["displayName"])
    for host in hosts:
        ready = wait_ready(key, known, host["publicIp"])
        if not ready:
            return {"shapeId": shape_id, "ok": False, "error": host["displayName"] + " cloud-init 超时", "metrics": {}, "notes": []}
    # ponytail: build sysbench here, not in cloud-init. A failed runcmd must not write the ready flag.
    script = "/tmp/ax-build.sh"
    payload = "cat > " + script + " <<'EOF'\n" + DNF_CMD + "\n" + SB_CMD + "\nEOF"
    ssh(key, known, bench["publicIp"], payload, timeout=40)
    ssh(key, known, peer["publicIp"], payload, timeout=40)
    built = ssh(key, known, bench["publicIp"], "sudo -n bash " + script, timeout=900)
    if built.returncode != 0:
        raise RuntimeError("sysbench 编译失败: " + (built.stdout or "")[-400:])
    peer_install = ssh(key, known, peer["publicIp"], "sudo -n bash " + script, timeout=900)
    if peer_install.returncode != 0:
        raise RuntimeError("对端安装失败: " + (peer_install.stdout or "")[-400:])
    # ponytail: shlex.quote splits <<'EOF' into <<'EOF' so bash -lc never writes the unit file.
    wrote = ssh(key, known, peer["publicIp"], "cat > /tmp/ax-iperf.sh", timeout=20, data="#!/bin/sh\nexec iperf3 -s\n")
    if wrote.returncode != 0:
        raise RuntimeError("iperf3 脚本没写上: " + ((wrote.stderr or "") + (wrote.stdout or ""))[-400:])
    up = ssh(
        key,
        known,
        peer["publicIp"],
        "cat > /tmp/ax-iperf-up.sh",
        timeout=20,
        data=(
            "#!/bin/bash\n"
            "set -x\n"
            "chmod +x /tmp/ax-iperf.sh\n"
            "systemctl stop ax-iperf.service >/dev/null 2>&1 || true\n"
            "systemctl reset-failed ax-iperf.service >/dev/null 2>&1 || true\n"
            "systemd-run --unit=ax-iperf /tmp/ax-iperf.sh\n"
            "sleep 1\n"
            "ss -ltn | grep -q 5201 || { echo NOT-LISTENING; ss -ltn; exit 1; }\n"
        ),
    )
    if up.returncode != 0:
        raise RuntimeError("iperf3 启动脚本没写上: " + ((up.stderr or "") + (up.stdout or ""))[-400:])
    started = ssh(key, known, peer["publicIp"], "sudo -n bash /tmp/ax-iperf-up.sh", timeout=40)
    if started.returncode != 0:
        raise RuntimeError("iperf3 没起来: " + ((started.stderr or "") + (started.stdout or ""))[-400:])
    peer_py = (
        "import socket\n"
        "s = socket.socket()\n"
        "s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "s.bind(('', 5202))\n"
        "s.listen(8)\n"
        "while True:\n"
        "    c, _ = s.accept()\n"
        "    c.recv(8)\n"
        "    c.sendall(b'ready!!!')\n"
        "    buf = b''\n"
        "    while True:\n"
        "        data = c.recv(65536)\n"
        "        if not data:\n"
        "            break\n"
        "        buf += data\n"
        "        while len(buf) >= 64:\n"
        "            c.sendall(buf[:64])\n"
        "            buf = buf[64:]\n"
        "    c.close()\n"
    )
    uploaded = ssh(key, known, peer["publicIp"], "cat > /tmp/ax-rr-peer.py", timeout=30, data=peer_py)
    if uploaded.returncode != 0:
        raise RuntimeError("rr 对端没写上: " + ((uploaded.stderr or "") + (uploaded.stdout or ""))[-400:])
    rr_up = ssh(
        key,
        known,
        peer["publicIp"],
        "cat > /tmp/ax-rr-up.sh",
        timeout=20,
        data=(
            "#!/bin/bash\n"
            "set -x\n"
            "systemctl stop ax-rr.service >/dev/null 2>&1 || true\n"
            "systemctl reset-failed ax-rr.service >/dev/null 2>&1 || true\n"
            "systemd-run --unit=ax-rr /usr/bin/python3 /tmp/ax-rr-peer.py\n"
            "sleep 1\n"
            "ss -ltn | grep -q 5202\n"
        ),
    )
    if rr_up.returncode != 0:
        raise RuntimeError("rr 启动脚本没写上: " + ((rr_up.stderr or "") + (rr_up.stdout or ""))[-400:])
    rr_started = ssh(key, known, peer["publicIp"], "sudo -n bash /tmp/ax-rr-up.sh", timeout=40)
    if rr_started.returncode != 0:
        raise RuntimeError("rr 没起来: " + ((rr_started.stderr or "") + (rr_started.stdout or ""))[-400:])
    upload = ssh(key, known, bench["publicIp"], "cat > /tmp/ax-guest.py", timeout=30, data=GUEST_PY)
    if upload.returncode != 0:
        return {"shapeId": shape_id, "ok": False, "error": "上传 guest 失败", "metrics": {}, "notes": [upload.stderr[-400:]]}
    remote = "sudo -n env PEER=%s VOL_GB=%s OCPUS=%s MEM_GB=%s python3 /tmp/ax-guest.py" % (
        shlex.quote(peer["privateIp"]),
        int(plan["volumeGb"]),
        int(plan["ocpus"]),
        int(plan["memoryGb"]),
    )
    log("压测 %s -> %s" % (bench["privateIp"], peer["privateIp"]))
    proc = ssh(key, known, bench["publicIp"], remote, timeout=7200)
    text = proc.stdout or ""
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        return {
            "shapeId": shape_id,
            "ok": False,
            "error": "guest 没有返回 JSON",
            "metrics": {},
            "notes": [(proc.stderr or "")[-500:]],
        }
    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return {"shapeId": shape_id, "ok": False, "error": "guest JSON 无法解析", "metrics": {}, "notes": []}
    payload["shapeId"] = shape_id
    payload["availabilityDomain"] = bench.get("availabilityDomain")
    payload["faultDomain"] = bench.get("faultDomain")
    payload["peerFaultDomain"] = peer.get("faultDomain")
    payload["peerAvailabilityDomain"] = peer.get("availabilityDomain")
    same_ad = bench.get("availabilityDomain") == peer.get("availabilityDomain")
    same_fd = bench.get("faultDomain") == peer.get("faultDomain")
    payload["placement"] = "same-fd" if same_ad and same_fd else "cross-fd" if same_ad else "cross-ad"
    payload.setdefault("metrics", {})
    payload.setdefault("notes", [])
    payload["ok"] = True
    return payload


def ensure_keypair(workdir: Path) -> tuple[Path, Path]:
    key = workdir / "id_rsa"
    pub = workdir / "id_rsa.pub"
    if not key.exists():
        subprocess.run(
            ["ssh-keygen", "-t", "rsa", "-b", "4096", "-f", str(key), "-N", "", "-C", "ax-baseline"],
            check=True,
            text=True,
            capture_output=True,
        )
    os.chmod(key, 0o600)
    return key, pub


def build_report(plan: dict, run_id: str, started: str, state: dict, hosts: list[dict], results: list[dict]) -> dict:
    return {
        "schema": "ax-baseline/1",
        "runId": run_id,
        "startedAt": started,
        "finishedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "sample": False,
        "plan": plan,
        "hosts": hosts,
        "results": results,
        "warnings": state.get("warnings") or [],
    }


def run(plan: dict) -> int:
    errors = validate(plan)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 2
    if not shutil_which("oci"):
        print("找不到 oci 命令。在 Cloud Shell 或已配置 OCI CLI 的机器上运行。", file=sys.stderr)
        return 2
    for tool in ("ssh", "ssh-keygen"):
        if not shutil_which(tool):
            print("缺少 " + tool, file=sys.stderr)
            return 2
    run_id = "axb-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    workdir = Path("ax-baseline-results") / run_id
    workdir.mkdir(parents=True, exist_ok=True)
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    oci = Oci(plan["region"])
    state: dict = {
        "runId": run_id,
        "region": plan["region"],
        "compartmentId": plan["compartmentId"],
        "createdNetwork": False,
        "instances": [],
        "volumes": [],
        "warnings": [],
    }
    hosts: list[dict] = []
    results: list[dict] = []
    done = {path.stem for path in workdir.glob("*.json")} - {"state", "report"}
    if done:
        log("已完成，跳过: " + ", ".join(sorted(done)))
    keep = bool(plan.get("keepResources"))
    try:
        key, pub = ensure_keypair(workdir)
        known = workdir / "known_hosts"
        cloudinit = workdir / "cloud-init.yaml"
        cloudinit.write_text(CLOUD_INIT, encoding="utf-8")
        (workdir / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
        ads = [item["name"] for item in oci(["iam", "availability-domain", "list"]).get("data") or []]
        if plan.get("availabilityDomain"):
            ads = [plan["availabilityDomain"]]
        if not ads:
            raise RuntimeError("没有可用域")
        log("可用域 " + ", ".join(ads))
        create_network(oci, plan, state, run_id)
        (workdir / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
        fd_body = oci(["iam", "fault-domain", "list", "--compartment-id", plan["compartmentId"], "--availability-domain", ads[0]])
        fds = [item["name"] for item in fd_body.get("data") or []] or ["FAULT-DOMAIN-1"]
        offered = []
        for ad in ads:
            found = oci(
                ["compute", "shape", "list", "--compartment-id", plan["compartmentId"], "--availability-domain", ad],
                timeout=180,
            )
            if any(item.get("shape") == SHAPES[plan["shapes"][0]] for item in found.get("data") or []):
                offered.append(ad)
            else:
                log("机型不在 " + ad)
        if not offered:
            raise RuntimeError("没有可用域提供该机型")
        log("可开机型的可用域 " + ", ".join(offered))
        for shape_id in plan["shapes"]:
            image = pick_image(oci, plan["compartmentId"], SHAPES[shape_id])
            for bench_at, peer_at, tag in placements(offered, fds):
                label = "%s-%s" % (shape_id, tag)
                if label in done:
                    results.append(json.loads((workdir / ("%s.json" % label)).read_text(encoding="utf-8")))
                    continue
                pair: list[dict] = []
                # ponytail: capacity moves between ADs. Try the planned AD, then the others that list the shape.
                tried = []
                for hop in range(len(offered)):
                    attempt = (offered[(offered.index(bench_at[0]) + hop) % len(offered)], bench_at[1])
                    peer_attempt = (offered[(offered.index(peer_at[0]) + hop) % len(offered)], peer_at[1])
                    if attempt[0] == peer_attempt[0] and bench_at[0] != peer_at[0]:
                        continue  # a cross-AD pair must stay cross-AD
                    tried.append(attempt[0])
                    try:
                        log("组合 %s %s -> %s" % (label, attempt, peer_attempt))
                        pair = launch_pair(oci, plan, state, run_id, shape_id, image, attempt, peer_attempt, pub, cloudinit, tag)
                        break
                    except Exception as exc:
                        log("%s 在 %s 失败，换域: %s" % (label, attempt[0], str(exc)[:120]))
                        if pair:
                            drop_pair(oci, state, pair)
                            pair = []
                else:
                    results.append({"shapeId": shape_id, "case": label, "ok": False, "error": "所有可用域都失败 " + ",".join(tried), "metrics": {}, "notes": []})
                    continue
                try:
                    hosts.extend(pair)
                    (workdir / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
                    result = bench_shape(key, known, plan, pair)
                    result["case"] = label
                    results.append(result)
                    (workdir / ("%s.json" % label)).write_text(json.dumps(result, indent=2), encoding="utf-8")
                except Exception as exc:
                    log("%s 失败: %s" % (label, exc))
                    results.append({"shapeId": shape_id, "case": label, "ok": False, "error": str(exc)[-500:], "metrics": {}, "notes": []})
                    if "编译失败" in str(exc):
                        raise
                finally:
                    if not keep and pair:
                        drop_pair(oci, state, pair)
                    (workdir / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
                    report = build_report(plan, run_id, started, state, hosts, results)
                    (workdir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        report = build_report(plan, run_id, started, state, hosts, results)
        (workdir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        write_html(report, workdir / "report.html")
        log("报告已写入 %s/report.json" % workdir)
        ok = any(item.get("ok") and item.get("metrics") for item in results)
        return 0 if ok else 1
    finally:
        (workdir / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
        if keep:
            log("已保留主机。之后可运行: python3 ax-baseline.py --cleanup-only %s/state.json" % workdir)
        else:
            try:
                cleanup(oci, state)
            except Exception:
                traceback.print_exc()


def shutil_which(name: str) -> str | None:
    from shutil import which
    return which(name)


def apply_overrides(argv: list[str], plan: dict) -> list[str]:
    """Pop typed flags. Missing --compartment falls through to validate()."""
    ints = {"--ocpus": "ocpus", "--memory": "memoryGb", "--volume": "volumeGb",
            "--vpus": "vpus", "--repeats": "repeats"}
    texts = {"--compartment": "compartmentId", "--region": "region",
             "--ssh-cidr": "sshCidr", "--subnet": "subnetId"}
    out = []
    i = 0
    while i < len(argv):
        if argv[i] in ints and i + 1 < len(argv):
            plan[ints[argv[i]]] = int(argv[i + 1])
            i += 2
            continue
        if argv[i] in texts and i + 1 < len(argv):
            plan[texts[argv[i]]] = argv[i + 1]
            i += 2
            continue
        out.append(argv[i])
        i += 1
    return out


def main(argv: list[str]) -> int:
    plan = dict(PLAN)
    argv = apply_overrides(argv, plan)
    if "--dry-run" in argv:
        compile(GUEST_PY, "<guest>", "exec")
        errors = validate(plan)
        summary = {
            "dryRun": True,
            "valid": not errors,
            "errors": errors,
            "region": plan.get("region"),
            "shapes": [SHAPES[item] for item in plan.get("shapes") or [] if item in SHAPES],
            "ocpus": plan.get("ocpus"),
            "memoryGb": plan.get("memoryGb"),
            "tests": ["cpu1", "cpuN", "triad", "tcpMbps", "tcpMbpsRev", "tcpRetrans", "tcpRttMs", "udpPps", "udpLostPct", "udpJitterMs", "rttAvgMs", "rttMaxMs", "tcpRrUs", "tcpRrP99Us", "fioReadLatNs", "fioReadIops", "fioSeqReadMbps", "fioFsyncIops", "aesGcm"],
            "placements": ["same-fd x3", "cross-fd x3", "cross-ad x3"],
            "repeats": plan.get("repeats", 10),
        }
        print(json.dumps(summary, indent=2))
        return 0 if not errors else 2
    if "--cleanup-only" in argv:
        index = argv.index("--cleanup-only")
        if index + 1 >= len(argv):
            print("需要 state.json 路径", file=sys.stderr)
            return 2
        state = json.loads(Path(argv[index + 1]).read_text(encoding="utf-8"))
        cleanup(Oci(state["region"]), state)
        return 0
    return run(plan)


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        raise SystemExit(130)
