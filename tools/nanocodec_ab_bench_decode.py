import json, os, resource, shlex, subprocess, time
from concurrent.futures import ThreadPoolExecutor
"""Usage: UPSTREAM_VMAF=... FORK_VMAF=... CLIP_DIR=... STREAM_DIR=... python3 tools/nanocodec_ab_bench_decode.py

A/B with bitstream input: upstream VMAFx and this branch fed by ffmpeg's CPU decoder through a pipe,
against this branch's NVDEC input (--distorted-codec), directly and via --serve. CLIP_DIR holds
<clip>_1280x720_60.yuv (reference); STREAM_DIR holds <clip>.264, its first 120 frames encoded with
  ffmpeg -f rawvideo -pix_fmt yuv420p -s 1280x720 -r 60 -i REF -frames:v 120 -c:v libx264 -preset medium -b:v 1M -bf 0 -f h264 OUT
"""
UP=os.environ["UPSTREAM_VMAF"]; NC=os.environ["FORK_VMAF"]
MODEL=os.environ.get("VMAF_MODEL","model/vmaf_v1.0.16/vmaf_v1.0.16_3d0h.json"); SRC=os.environ["CLIP_DIR"]
S=os.environ["STREAM_DIR"]; OUT=os.environ.get("BENCH_OUT","/tmp/vmafx-ab-bench-decode"); CLIPS=["Johnny","KristenAndSara"]; FR=120; SERVER="nanocodec-gpudec-ab"
def cmd(setup, clip, o):
    common=["-r",f"{SRC}/{clip}_1280x720_60.yuv","-w","1280","-h","720","-p","420","-b","8","--frame_cnt",str(FR),
            "--model",f"path={MODEL}:name=vmaf_v1","--feature","float_ms_ssim","--backend","cuda","--json","-q","-o",o]
    dec=f"ffmpeg -hide_banner -loglevel error -i {S}/{clip}.264 -f rawvideo -pix_fmt yuv420p - | "
    q=lambda a: " ".join(shlex.quote(x) for x in a)
    if setup=="upstream+ffmpeg": return dec+q([UP]+common+["-d","/dev/stdin"])
    if setup=="fork+ffmpeg": return dec+q([NC]+common+["-d","/dev/stdin"])
    if setup=="server+ffmpeg": return dec+q([NC,"--via-server",SERVER]+common+["-d","/dev/stdin"])
    if setup=="fork+nvdec": return q([NC]+common+["-d",f"{S}/{clip}.264","--distorted-codec","h264"])
    if setup=="server+nvdec": return q([NC,"--via-server",SERVER]+common+["-d",f"{S}/{clip}.264","--distorted-codec","h264"])
def server_pid():
    for d in os.listdir("/proc"):
        if d.isdigit():
            try: a=open(f"/proc/{d}/cmdline").read().split("\0")
            except OSError: continue
            if len(a)>2 and a[0]==NC and a[1]=="--serve" and a[2]==SERVER: return int(d)
    raise RuntimeError("no server")
def server_cpu():
    f=open(f"/proc/{server_pid()}/stat").read().rsplit(")",1)[1].split(); return (int(f[11])+int(f[12]))/os.sysconf("SC_CLK_TCK")
def run_set(setup, n, conc):
    jobs=[(CLIPS[i%2],f"{OUT}/{setup}-{i}.json") for i in range(n)]
    c0=resource.getrusage(resource.RUSAGE_CHILDREN); s0=server_cpu(); t0=time.monotonic()
    with ThreadPoolExecutor(conc) as ex:
        codes=list(ex.map(lambda j: subprocess.run(["bash","-o","pipefail","-c",cmd(setup,*j)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode, jobs))
    w=time.monotonic()-t0; c1=resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu=(c1.ru_utime+c1.ru_stime-c0.ru_utime-c0.ru_stime)+(server_cpu()-s0)
    assert all(c==0 for c in codes),(setup,codes); return w,cpu,n*FR
os.makedirs(OUT,exist_ok=True)
subprocess.Popen([NC,"--serve",SERVER],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True); time.sleep(2)
SETUPS=["upstream+ffmpeg","fork+ffmpeg","server+ffmpeg","fork+nvdec","server+nvdec"]
for s in SETUPS: run_set(s,1,1)
res={}
for rnd in range(2):
    for s in (SETUPS if rnd==0 else SETUPS[::-1]):
        for label,n,conc in (("alone",4,1),("x8",24,8)):
            w,c,f=run_set(s,n,conc); res.setdefault((s,label),[]).append((w,c,f,n))
            print(rnd,s,label,f"{f/w:.0f} fps {w/n:.3f} s/run {1000*c/f:.2f} core-s/1000f",flush=True)
pid=server_pid(); os.kill(pid,15)
for i in range(2):
    print(CLIPS[i],{s:round(json.load(open(f"{OUT}/{s}-{i}.json"))["pooled_metrics"]["vmaf_v1"]["mean"],6) for s in SETUPS})
print("SUMMARY")
for k,v in res.items():
    w=sum(x[0] for x in v); c=sum(x[1] for x in v); f=sum(x[2] for x in v); n=sum(x[3] for x in v)
    print(k,f"{f/w:.0f} fps",f"{w/n:.3f} s/run",f"{1000*c/f:.2f} core-s/1000f")
