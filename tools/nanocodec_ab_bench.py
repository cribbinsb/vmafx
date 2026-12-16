"""Usage: UPSTREAM_VMAF=... FORK_VMAF=... CLIP_DIR=... python3 tools/nanocodec_ab_bench.py

Short A/B: unpatched upstream VMAFx vs the nanocodec branch (direct and via its server).
Raw 720p YUV inputs, VMAF v1 + float_ms_ssim on CUDA, 120 frames per run."""
import json, os, resource, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
UP = os.environ["UPSTREAM_VMAF"]  # tools/vmaf of an upstream build
NC = os.environ["FORK_VMAF"]  # tools/vmaf of this branch
MODEL = os.environ.get("VMAF_MODEL", "model/vmaf_v1.0.16/vmaf_v1.0.16_3d0h.json")
SRC = os.environ["CLIP_DIR"]  # holds <clip>_1280x720_60.yuv (reference) and <clip>_1280x720_60_E.yuv (distorted)
CLIPS = ["Johnny", "KristenAndSara"]
OUT = os.environ.get("BENCH_OUT", "/tmp/vmafx-ab-bench")
FRAMES, CONC, JOBS = 120, 8, 24
SERVER = "nanocodec-bench-ab2"
os.makedirs(OUT, exist_ok=True)

def ref(c):
    p = f"{SRC}/{c}_1280x720_60.yuv"
    return p if os.path.exists(p) else f"{SRC}/{c}_1280x720_60_E.yuv"

def argv(setup, clip, out):
    common = ["-r", ref(clip), "-d", f"{SRC}/{clip}_1280x720_60_E.yuv", "-w", "1280", "-h", "720",
              "-p", "420", "-b", "8", "--frame_cnt", str(FRAMES), "--model", f"path={MODEL}:name=vmaf_v1",
              "--feature", "float_ms_ssim", "--backend", "cuda", "--json", "-q", "-o", out]
    if setup == "upstream": return [UP] + common
    if setup == "ours": return [NC] + common
    return [NC, "--via-server", SERVER] + common

def server_pid():
    for d in os.listdir("/proc"):
        if d.isdigit():
            try: a = open(f"/proc/{d}/cmdline").read().split("\0")
            except OSError: continue
            if len(a) > 2 and a[0] == NC and a[1] == "--serve" and a[2] == SERVER: return int(d)
    raise RuntimeError("no server")

def server_cpu():
    if True:
        f = open(f"/proc/{server_pid()}/stat").read().rsplit(")", 1)[1].split()
        return (int(f[11]) + int(f[12])) / os.sysconf("SC_CLK_TCK")

def run_set(setup, n, conc):
    jobs = [(CLIPS[i % 2], f"{OUT}/{setup}-{i}.json") for i in range(n)]
    c0 = resource.getrusage(resource.RUSAGE_CHILDREN); s0 = server_cpu(); t0 = time.monotonic()
    with ThreadPoolExecutor(conc) as ex:
        codes = list(ex.map(lambda j: subprocess.run(argv(setup, *j), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode, jobs))
    wall = time.monotonic() - t0; c1 = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = (c1.ru_utime + c1.ru_stime - c0.ru_utime - c0.ru_stime) + (server_cpu() - s0)
    assert all(c == 0 for c in codes), (setup, codes)
    return wall, cpu, n * FRAMES

SERVER_PROC = subprocess.Popen([NC, "--serve", SERVER], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
time.sleep(2)
print("server pid", server_pid(), flush=True)
# warm-up (also checks every setup works)
for s in ("upstream", "ours", "server"): run_set(s, 1, 1)
res = {}
for rnd in range(2):
    for s in (("upstream", "ours", "server") if rnd == 0 else ("server", "ours", "upstream")):
        for label, n, conc in (("single", 4, 1), ("x8", JOBS, CONC)):
            w, c, f = run_set(s, n, conc)
            res.setdefault((s, label), []).append((w, c, f))
            print(rnd, s, label, f"{f/w:.0f} fps, {w/n:.2f} s/run, {1000*c/f:.2f} core-s/1000f", flush=True)
subprocess.run([NC, "--drain-server", SERVER], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
# score agreement: pooled VMAF / MS-SSIM upstream vs ours vs server on the same clip
for clip_i in range(2):
    vals = []
    for s in ("upstream", "ours", "server"):
        d = json.load(open(f"{OUT}/{s}-{clip_i}.json"))["pooled_metrics"]
        vals.append((round(d["vmaf_v1"]["mean"], 6) if "vmaf_v1" in d else round(d["vmaf"]["mean"], 6), round(d["float_ms_ssim"]["mean"], 8)))
    print(CLIPS[clip_i], vals)
print("SUMMARY")
for k, v in res.items():
    w = sum(x[0] for x in v); c = sum(x[1] for x in v); f = sum(x[2] for x in v)
    print(k, f"{f/w:.0f} fps", f"{1000*c/f:.2f} core-s/1000f")
