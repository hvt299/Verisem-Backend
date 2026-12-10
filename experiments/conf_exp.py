import os
exec(open(os.path.join(os.path.dirname(os.path.abspath(__file__)),"rank_exp.py"),encoding="utf-8").read().split("methods=[")[0])
from collections import defaultdict
by=defaultdict(list); allc=Counter(); words=[]
for ap in apps:
    if ap["job_id"] not in jmap.values(): continue
    cv=cvs.get(ap.get("cv_id") or ap["cv_snapshot"].get("cv_document_id"))
    em=match(ap,cv,{v:k for k,v in jmap.items()}[ap["job_id"]]) if cv else None
    if em is None: continue
    g=grade(tgt[em]["target_score"])
    for s in ap["ai_score"].get("skill_details",[]):
        if s.get("matched"): by[g].append(s.get("confidence")); allc[s.get("confidence")]+=1
for g in sorted(by): v=by[g]; print("grade",g,"matched skills",len(v),"share conf=1.0",round(sum(1 for x in v if x==1.0)/len(v),3))
print("confidence values",dict(allc))
ws=[len(c["raw_text"].split()) for c in cvs.values()]; print("cv words mean",round(np.mean(ws)),"min",min(ws),"max",max(ws))
print("jd_search_text words",[len(jobs[j]["jd_search_text"].split()) for j in jmap.values()])
