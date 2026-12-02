# Re-run the CURRENT score_cv on the stored CVs/jobs and compare with the scores stored in the DB snapshot.
import sys,io,types,json,os,statistics as st
sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8")
ROOT=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Verisem-Backend/
sys.path.insert(0,ROOT)
for name,attrs in {"app.services.llm_service":{"extract_cv_metrics_with_llm":lambda *a,**k:None},
                   "app.repositories.skill_repository":{"SkillRepository":object},
                   "app.database.config":{"get_db":lambda:None,"db_instance":None,"Collections":type("C",(),{})}}.items():
    m=types.ModuleType(name); m.__dict__.update(attrs); sys.modules[name]=m
import importlib; ne=importlib.import_module("app.services.nlp_engine")
import csv,glob,os
st_=json.load(open(os.path.join(ROOT,"data","system_settings","system_settings.json"),encoding="utf-8")); st_=st_[0] if isinstance(st_,list) else st_
ne.GLOBAL_SYSTEM_SETTINGS.update({k:st_.get(k,{}) for k in ("industry_weights","action_costs","payment_config")})
mm={}
for f in glob.glob(os.path.join(ROOT,"data","skills","*","*.csv")):
    for r in csv.DictReader(open(f,encoding="utf-8-sig")):
        ind=os.path.basename(os.path.dirname(f)).lower(); main=(r.get("skill_name") or "").lower()
        if not main: continue
        al=[(r.get(k) or "").lower() for k in r if k and k.startswith("alias") and r.get(k)]
        mm.setdefault(ind,{})[main]=list(set([main]+al))
allm={}
for ind,dct in mm.items():
    for m,v in dct.items(): allm[m]=list(set(allm.get(m,[]))|set(v))
mm["all"]=allm; ne.INDUSTRY_SKILL_MAP=mm
from app.services.ai_scoring_service import AIScoringService as S
exec(open(os.path.join(os.path.dirname(os.path.abspath(__file__)),"rank_exp.py"),encoding="utf-8").read().split("methods=[")[0])
d=[];exact=0
for ap in apps:
    cv=cvs.get(ap.get("cv_id") or ap["cv_snapshot"].get("cv_document_id")); job=jobs[ap["job_id"]]
    r,_=S.prepare_and_score_cv(cv,job,job["jd_search_text"])
    x=r["total_score"]-ap["ai_score"]["total_score"]; d.append(x); exact+=abs(x)<0.05
print("pairs",len(d),"identical(±0.05)",exact,"mean abs diff",round(st.mean(abs(x) for x in d),2),"max abs diff",round(max(abs(x) for x in d),2))
