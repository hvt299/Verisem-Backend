import json,re,math,io,sys,html,os
from collections import Counter
import numpy as np
sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8")
ROOT=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Verisem-Backend/
# DB snapshot (jobs/cvs/applications JSON) made by scripts/backup_collections.py. See README.md.
# Default: the newest backups/backup_*_YYYYMMDD_HHMMSS folder; override with VERISEM_BACKUP_DIR.
def _newest_snapshot():
    d=os.path.join(ROOT,"backups")
    s=[n for n in (os.listdir(d) if os.path.isdir(d) else []) if n.startswith("backup_") and os.path.isfile(os.path.join(d,n,"jobs.json"))]
    return os.path.join(d,max(s,key=lambda n:n[-15:])) if s else ""
B=os.environ.get("VERISEM_BACKUP_DIR") or _newest_snapshot()
if not os.path.isdir(B): sys.exit(f"No DB snapshot found ({B or 'backups/ is empty'}): run scripts/backup_collections.py or set VERISEM_BACKUP_DIR (see experiments/README.md).")
print("snapshot:",os.path.basename(os.path.normpath(B)))
L=lambda n: json.load(open(os.path.join(B,n+".json"),encoding="utf-8"))
bench=json.load(open(os.path.join(ROOT,"data","benchmark_case_study.json"),encoding="utf-8"))
jmap=json.load(open(os.path.join(ROOT,"data","benchmark_job_ids_mapping.json"),encoding="utf-8"))
jobs={j["_id"]:j for j in L("jobs")}; cvs={c["_id"]:c for c in L("cvs")}; apps=L("applications")
# Forensics demo CVs (make_forensics_set.py, e-mail @forensics.example) may be uploaded into benchmark
# jobs for the UI demo; they are not part of the benchmark (conf_exp/timing/recompute exec this prefix).
DEMO_DOMAIN="@forensics.example"
_demo=lambda info: str((info or {}).get("email") or "").lower().endswith(DEMO_DOMAIN)
cvs={k:c for k,c in cvs.items() if not _demo(c.get("candidate_info"))}
apps=[a for a in apps if not _demo(a.get("cv_snapshot",{}).get("candidate_info")) and (a.get("cv_id") or a.get("cv_snapshot",{}).get("cv_document_id")) in cvs]
tgt={c["email"].lower():c for c in bench["candidates"]}
ALPHA={"it":0.35,"finance":0.45}
def grade(s): return 3 if s>=85 else 2 if s>=70 else 1 if s>=50 else 0
tok=lambda t: re.findall(r'\w+',(t or "").lower())
def strip(h): return re.sub(r'<[^>]+>',' ',html.unescape(h or ""))
def dense(cvv,jdv,k=3):
    v2=np.array(jdv,float); n2=np.linalg.norm(v2); s=[]
    for v in cvv:
        v1=np.array(v,float); 
        if len(v1)!=len(v2) or np.linalg.norm(v1)==0: continue
        s.append(float(v1@v2/(np.linalg.norm(v1)*n2))*100)
    s.sort(reverse=True); s=s[:k]; return sum(s)/len(s) if s else 0
def sparse(cvt,jdt):
    cw,jw=tok(cvt),tok(jdt); 
    if not cw or not jw: return 0
    cc,jc=Counter(cw),Counter(jw); k1,b,avg,dl=1.5,.75,400.,len(cw); sc=mx=0
    for w,q in jc.items():
        mx+=q*(q*(k1+1)/(q+k1*(1-b+b*dl/avg)))
        if w in cc: tf=cc[w]; sc+=q*(tf*(k1+1)/(tf+k1*(1-b+b*dl/avg)))
    return min(100,sc/mx*100) if mx else 0
docs=[c["raw_text"] for c in cvs.values()]; N=len(docs)
df=Counter(w for d in docs for w in set(tok(d))); avgdl=np.mean([len(tok(d)) for d in docs])
idf=lambda w: math.log((N-df[w]+.5)/(df[w]+.5)+1)
def bm25(cvt,q):
    cw=tok(cvt); cc=Counter(cw); dl=len(cw); k1,b=1.5,.75
    return sum(idf(w)*cc[w]*(k1+1)/(cc[w]+k1*(1-b+b*dl/avgdl)) for w in set(tok(q)) if w in cc)
def tfidf_cos(cvt,q):
    def vec(t):
        c=Counter(tok(t)); return {w:(1+math.log(f))*math.log((N+1)/(df[w]+1)) for w,f in c.items()}
    a,bq=vec(cvt),vec(q); num=sum(a[w]*bq.get(w,0) for w in a)
    da=math.sqrt(sum(x*x for x in a.values())); db=math.sqrt(sum(x*x for x in bq.values()))
    return num/(da*db) if da and db else 0
def kw(cvt,job):
    names=[s["name"] for s in job.get("required_skills",[])+job.get("preferred_skills",[])]
    t=(cvt or "").lower(); return sum(1 for n in names if n.lower() in t)/max(1,len(names))
def ndcg(rels,k):
    dcg=sum((2**r-1)/math.log2(i+2) for i,r in enumerate(rels[:k]))
    ideal=sorted(rels,reverse=True); idcg=sum((2**r-1)/math.log2(i+2) for i,r in enumerate(ideal[:k]))
    return dcg/idcg if idcg else 0
def mrr(rels): return next((1/(i+1) for i,r in enumerate(rels) if r>=2),0)
def pk(rels,k): return sum(1 for r in rels[:k] if r>=2)/k
def spearman(x,y):
    rx=np.argsort(np.argsort(-np.array(x))); ry=np.argsort(np.argsort(-np.array(y)))
    return float(np.corrcoef(rx,ry)[0,1])

def match(ap,cv,key):
    """Match an application to its labelled candidate: extracted email first,
    then (fallback) the candidate's phone number found in the CV text.
    The fallback is needed because the e-mail regex mis-reads 4/50 PDFs."""
    em=(ap["cv_snapshot"]["candidate_info"].get("email") or "").lower()
    if em in tgt: return em
    rd=re.sub(r"\D","",cv.get("raw_text") or "")
    hits=[c for c in bench["candidates"] if c["target_job_key"]==key and re.sub(r"\D","",c["phone"])[-9:] in rd]
    return hits[0]["email"].lower() if len(hits)==1 else None
methods=["Keyword match","TF-IDF","BM25 (Okapi)","Verisem sparse","BGE-M3 dense","Hybrid S_nlp","Verisem full"]
res={m:[] for m in methods}; info=[]
gdist=Counter()
for key,jid in jmap.items():
    job=jobs[jid]; q=job["jd_search_text"]; jdfull=strip(job.get("description",""))+" "+strip(job.get("requirements",""))
    a=job["industry"].lower() if job.get("industry") else "it"; al=ALPHA.get(a,0.5)
    rows=[]
    for ap in apps:
        if ap["job_id"]!=jid: continue
        cv=cvs.get(ap.get("cv_id") or ap["cv_snapshot"].get("cv_document_id"))
        if not cv: continue
        em=match(ap,cv,key)
        if em is None: continue
        t=cv["raw_text"]; d=dense(cv["cv_vector_ref"],job["jd_vector_ref"]); s=sparse(t,q)
        sc={"Keyword match":kw(t,job),"TF-IDF":tfidf_cos(t,q),"BM25 (Okapi)":bm25(t,q),"Verisem sparse":s,
            "BGE-M3 dense":d,"Hybrid S_nlp":al*d+(1-al)*s,"Verisem full":ap["ai_score"]["total_score"]}
        rows.append((tgt[em]["target_score"],sc))
    for r in rows: gdist[grade(r[0])]+=1
    info.append((key,a,al,len(rows),sum(1 for r in rows if grade(r[0])>=2)))
    for m in methods:
        order=sorted(rows,key=lambda r:-r[1][m]); rels=[grade(r[0]) for r in order]
        res[m].append([ndcg(rels,3),ndcg(rels,5),mrr(rels),pk(rels,3),pk(rels,5),spearman([r[1][m] for r in rows],[r[0] for r in rows])])
print("jobs:",info); print("grade dist:",dict(gdist))
print(f"{'Method':16s} NDCG@3 NDCG@5  MRR   P@3   P@5  Spearman")
for m in methods:
    a=np.array(res[m]).mean(0); print(f"{m:16s} "+"  ".join(f"{x:.3f}" for x in a))
print("--- per job NDCG@5")
for m in methods: print(f"{m:16s}",[round(x[1],3) for x in res[m]])
