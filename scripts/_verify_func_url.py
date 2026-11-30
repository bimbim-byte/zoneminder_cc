import json, os, sys, tempfile
from pathlib import Path
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "html_dashboard"))
WORK = Path(tempfile.mkdtemp(prefix="zm_func_"))
os.environ.update({
    "DASH_SECRET_KEY": "x"*44,
    "DASH_USERS_FILE": str(WORK/"dashboard_users.json"),
    "ZM_CREDENTIALS_FILE": str(WORK/"zm_credentials.enc"),
    "CAMERA_FUNCTIONS_FILE": str(WORK/"camera_functions.json"),
    "ZM_USER": "tester", "ZM_PASS": "tester",
    "FUNC_TOKEN": "token-uji-123",
    "SESSION_COOKIE_SECURE": "false",
})
import app as dash
failures=[]
def check(n,c,extra=""):
    print(("  [ OK ]   " if c else "  [GAGAL]  ")+n+("" if c else " "+extra))
    if not c: failures.append(n)
MONITORS=[
 {"id":"1","name":"cam1","capturing":"Always","analysing":"Always","recording":"OnMotion","enabled":True,"deleted":False},
 {"id":"2","name":"cam2","capturing":"Always","analysing":"None","recording":"Always","enabled":True,"deleted":False},
 {"id":"3","name":"cam3","capturing":"None","analysing":"None","recording":"None","enabled":False,"deleted":False},
]
POSTS=[]; TIMEOUT=set()
dash.get_all_monitors_cached=lambda:[dict(m) for m in MONITORS]
def fake_post(path,data,retry=True,timeout=20):
    POSTS.append((path,dict(data)))
    mid=path.split("/")[1].split(".")[0]
    if mid in TIMEOUT: return False,"Tidak dapat menghubungi ZoneMinder: timeout",{}
    return True,"Saved",{}
dash.zm_post_monitor=fake_post
client=dash.app.test_client(); URL="/api/cameras/function"
def get(**p):
    qs="&".join(f"{k}={v}" for k,v in p.items())
    return client.get(f"{URL}?{qs}" if qs else URL)
def reset():
    POSTS.clear(); TIMEOUT.clear()
    f=WORK/"camera_functions.json"
    if f.exists(): f.unlink()
print("[1] Penolakan akses")
check("tanpa token -> 401", get().status_code==401, str(get().status_code))
check("token salah -> 401", get(token="salah").status_code==401)
check("header token salah -> 401", client.get(URL, headers={"X-Func-Token":"salah"}).status_code==401)
env=os.environ["FUNC_TOKEN"]; os.environ["FUNC_TOKEN"]=""
check("FUNC_TOKEN kosong -> 401", get(token=env).status_code==401)
os.environ["FUNC_TOKEN"]=env
reset()
check("tanpa parameter fungsi -> 400", get(token=env).status_code==400)
check("nilai tak dikenal -> 200", get(token=env,capture="Nonexistent").status_code==200)
print("\n[2] Partial update capture=None")
reset(); r=get(token=env,capture="None"); b=r.get_json()
check("HTTP 200", r.status_code==200, str(r.status_code))
check("total 3", b.get("total")==3, str(b)[:200])
check("sukses 3", b.get("success_count")==3, str(b)[:200])
check("3 POST", len(POSTS)==3, str(len(POSTS)))
pl={p.split("/")[1].split(".")[0]:d for p,d in POSTS}
check("cam1 Capturing None", pl["1"]["Monitor[Capturing]"]=="None")
check("cam1 Analysing dipertahankan Always", pl["1"]["Monitor[Analysing]"]=="Always", pl["1"]["Monitor[Analysing]"])
check("cam1 Recording dipertahankan OnMotion", pl["1"]["Monitor[Recording]"]=="OnMotion")
check("cam1 Enabled tetap 1", pl["1"]["Monitor[Enabled]"]=="1")
check("cam3 Enabled tetap 0", pl["3"]["Monitor[Enabled]"]=="0", pl["3"]["Monitor[Enabled]"])
check("cam1 Function None", pl["1"]["Monitor[Function]"]=="None")
check("Device dikirim", "Monitor[Device]" in pl["1"])
st=json.loads((WORK/"camera_functions.json").read_text())
check("triad lama tersimpan cam1", st.get("1",{}).get("capturing")=="Always", str(st))
check("cam3 tidak dicatat", "3" not in st, str(st))
print("\n[3] Matikan penuh + restore")
reset(); r=get(token=env,capture="None",analysis="None",record="None")
check("HTTP 200", r.status_code==200, str(r.status_code))
pl={p.split("/")[1].split(".")[0]:d for p,d in POSTS}
check("cam2 Analysing None", pl["2"]["Monitor[Analysing]"]=="None")
check("cam2 Recording None", pl["2"]["Monitor[Recording]"]=="None")
reset(); r=get(token=env,restore="1"); b=r.get_json()
check("restore 200", r.status_code==200, str(r.status_code))
check("action restore", b.get("action")=="restore", str(b)[:200])
pl={p.split("/")[1].split(".")[0]:d for p,d in POSTS}
check("cam1 pulih Always/Always/OnMotion",(pl["1"]["Monitor[Capturing]"],pl["1"]["Monitor[Analysing]"],pl["1"]["Monitor[Recording]"])==("Always","Always","OnMotion"), str(pl["1"]))
check("cam1 Function Modect", pl["1"]["Monitor[Function]"]=="Modect", pl["1"]["Monitor[Function]"])
print("\n[4] dryrun")
reset(); r=get(token=env,capture="None",dryrun="1"); b=r.get_json()
check("dryrun 200", r.status_code==200)
check("dryrun tanpa POST", len(POSTS)==0, str(POSTS))
check("dryrun would_change 2 (cam3 sudah None)", b.get("would_change")==2, str(b)[:300])
check("dryrun menandai cam3 tidak berubah",
      [d["changed"] for d in b["details"] if d["id"]=="3"]==[False], str(b)[:300])
print("\n[5] Satu kamera macet")
reset(); TIMEOUT.add("2"); r=get(token=env,capture="None",pool="3",timeout="2"); b=r.get_json()
check("HTTP 200 walau timeout", r.status_code==200)
check("2 sukses 1 gagal",(b.get("success_count"),b.get("fail_count"))==(2,1), str(b)[:300])
check("timeout tercatat", b["failed"]["2"]["error"]=="timeout", str(b.get("failed")))
check("tidak menahan lainnya", len(POSTS)==3, str(len(POSTS)))
print("\n[6] Validasi & isolasi")
reset()
check("ids abc -> 400", get(token=env,ids="abc",capture="None").status_code==400)
r=get(token=env,ids="1",capture="None"); check("ids=1 satu kamera", len(POSTS)==1, str(len(POSTS)))
check("pool abc -> 400", get(token=env,pool="abc").status_code==400)
check("endpoint lain 401", client.get("/api/cameras/groups").status_code==401)
print("\n"+"="*50)
print(" HASIL: "+("BERSIH." if not failures else f"{len(failures)} masalah: {failures}"))
sys.exit(1 if failures else 0)
