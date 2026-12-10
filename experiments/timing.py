import sys,io,types,time,os,statistics as st
sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8")
exec(open(os.path.join(os.path.dirname(os.path.abspath(__file__)),"rank_exp.py"),encoding="utf-8").read().split("methods=[")[0])
pairs=[(cvs[a.get("cv_id") or a["cv_snapshot"]["cv_document_id"]],jobs[a["job_id"]]) for a in apps if (a.get("cv_id") or a["cv_snapshot"].get("cv_document_id")) in cvs and a["job_id"] in jobs]
def tm(f,rep=5):
    ts=[]
    for _ in range(rep):
        t=time.perf_counter(); [f(c,j) for c,j in pairs]; ts.append((time.perf_counter()-t)/len(pairs)*1000)
    return st.median(ts)
print("pairs",len(pairs),"avg chunks",sum(len(c["cv_vector_ref"]) for c,_ in pairs)/len(pairs), "avg words", sum(len(c["raw_text"].split()) for c,_ in pairs)/len(pairs))
print("dense ms",round(tm(lambda c,j:dense(c["cv_vector_ref"],j["jd_vector_ref"])),3))
print("sparse ms",round(tm(lambda c,j:sparse(c["raw_text"],j["jd_search_text"])),3))
sys.path.insert(0,ROOT)  # ROOT defined in rank_exp.py
stub=types.ModuleType("app.services.nlp_engine"); stub.INDUSTRY_SKILL_MAP={}; sys.modules["app.services.nlp_engine"]=stub
import importlib; dfm=importlib.import_module("app.services.document_forensics"); import pymupdf as fitz
d=fitz.open()
for k in range(2):
    p=d.new_page(width=595,height=842)
    for i in range(45): p.insert_text((50,40+i*17),"Developed payment APIs with FastAPI and PostgreSQL for two million users in 2023.",fontsize=10)
b=d.tobytes()
for _ in range(3): dfm.detect_hidden_text(b,"cv.pdf")  # warm-up (imports, font cache)
ts=[]; cpu=[]
for _ in range(100):
    t=time.perf_counter(); c=time.process_time(); dfm.detect_hidden_text(b,"cv.pdf")
    ts.append((time.perf_counter()-t)*1000); cpu.append((time.process_time()-c)*1000)
# Wall time is what the user waits for, but it rises when other programs load the CPU;
# the CPU time of this process is less sensitive to that. Measure on an idle machine.
print("forensics 2-page PDF ms median",round(st.median(ts),2),"p95",round(sorted(ts)[int(.95*len(ts))-1],2),
      "| cpu ms median",round(st.median(cpu),2))
