import os,json,secrets
from datetime import datetime,timezone
from urllib.parse import urlparse
from flask import Flask,render_template,request,redirect,url_for,session,flash,abort
from flask_sqlalchemy import SQLAlchemy
import requests
from bs4 import BeautifulSoup

app=Flask(__name__)
app.secret_key=os.environ.get("SECRET_KEY",secrets.token_hex(32))
uri=os.environ.get("DATABASE_URL","sqlite:///portal.db")
if uri.startswith("postgres://"): uri=uri.replace("postgres://","postgresql://",1)
app.config["SQLALCHEMY_DATABASE_URI"]=uri
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"]=False
db=SQLAlchemy(app)
ALLOWED={x.strip().lower() for x in os.environ.get("SOURCE_ALLOWED_HOSTS","quizard-beta-v1-o-a0a22711dc92.herokuapp.com").split(",")}

class Test(db.Model):
 id=db.Column(db.Integer,primary_key=True); title=db.Column(db.String(200),nullable=False); source_url=db.Column(db.Text); published=db.Column(db.Boolean,default=True)
 questions=db.relationship("Question",cascade="all,delete-orphan",backref="test")
class Question(db.Model):
 id=db.Column(db.Integer,primary_key=True); test_id=db.Column(db.Integer,db.ForeignKey("test.id"),nullable=False); number=db.Column(db.Integer); text=db.Column(db.Text); options_json=db.Column(db.Text); correct_index=db.Column(db.Integer); section=db.Column(db.String(40),default="General")
 @property
 def options(self): return json.loads(self.options_json)
class Attempt(db.Model):
 id=db.Column(db.Integer,primary_key=True); test_id=db.Column(db.Integer,db.ForeignKey("test.id")); student_name=db.Column(db.String(100)); answers_json=db.Column(db.Text,default="{}"); score=db.Column(db.Integer,default=0); correct=db.Column(db.Integer,default=0); incorrect=db.Column(db.Integer,default=0); skipped=db.Column(db.Integer,default=0)
 test=db.relationship("Test")

def is_admin(): return bool(session.get("admin"))
def parse_public_json(html):
 soup=BeautifulSoup(html,"html.parser"); roots=[]
 for s in soup.find_all("script"):
  raw=(s.string or s.get_text() or "").strip()
  if raw.startswith("{") or raw.startswith("["):
   try: roots.append(json.loads(raw))
   except Exception: pass
 found=[]; seen=set()
 def walk(x):
  if isinstance(x,dict):
   q=next((x.get(k) for k in ("question","question_text","text","content") if isinstance(x.get(k),str)),None)
   opts=next((x.get(k) for k in ("options","choices") if isinstance(x.get(k),list)),None)
   if q and opts and len(opts)>=2:
    vals=[str(o.get("text",o.get("value",""))) if isinstance(o,dict) else str(o) for o in opts]
    if q not in seen:
     seen.add(q); a=next((x.get(k) for k in ("correct_index","correct_answer","correctAnswer","answer","correct_option") if x.get(k) is not None),None); idx=None
     if isinstance(a,int): idx=a if 0<=a<len(vals) else (a-1 if 1<=a<=len(vals) else None)
     elif isinstance(a,str):
      if a.upper() in "ABCDE" and len(a)==1: idx=ord(a.upper())-65
      elif a in vals: idx=vals.index(a)
     found.append({"q":q,"opts":vals,"idx":idx,"section":str(x.get("subject",x.get("section","General")))[:40]})
   for v in x.values(): walk(v)
  elif isinstance(x,list):
   for v in x: walk(v)
 for r in roots: walk(r)
 return found

def import_url(url):
 p=urlparse(url)
 if p.scheme!="https" or p.hostname.lower() not in ALLOWED: raise ValueError("Only approved HTTPS source host is allowed.")
 r=requests.get(url,timeout=20,headers={"User-Agent":"SumitTestPortal/1.0"}); r.raise_for_status()
 qs=parse_public_json(r.text)
 if not qs: raise ValueError("Public page HTML mein structured Questions/Options nahi mile. Authorized export/JSON required; private endpoints ya access controls bypass nahi kiye jayenge.")
 return qs

@app.route("/")
def home(): return render_template("home.html",tests=Test.query.filter_by(published=True).all())
@app.route("/admin",methods=["GET","POST"])
def admin():
 if request.method=="POST":
  pw=request.form.get("password",""); expected=os.environ.get("ADMIN_PASSWORD","")
  if expected and secrets.compare_digest(pw,expected): session["admin"]=True; return redirect(url_for("admin"))
  flash("Wrong admin password")
 if not is_admin(): return render_template("login.html")
 return render_template("admin.html",tests=Test.query.all())
@app.post("/admin/import")
def import_test():
 if not is_admin(): abort(403)
 try:
  title=request.form.get("title","Imported Test").strip() or "Imported Test"; url=request.form.get("url","").strip(); qs=import_url(url)
  t=Test(title=title,source_url=url); db.session.add(t); db.session.flush()
  for i,q in enumerate(qs,1): db.session.add(Question(test_id=t.id,number=i,text=q["q"],options_json=json.dumps(q["opts"],ensure_ascii=False),correct_index=q["idx"],section=q["section"]))
  db.session.commit(); flash(f'{len(qs)} questions imported; answer keys found: {sum(q["idx"] is not None for q in qs)}')
 except Exception as e: db.session.rollback(); flash("Import failed: "+str(e))
 return redirect(url_for("admin"))
@app.post("/admin/json")
def import_json():
 if not is_admin(): abort(403)
 try:
  data=json.loads(request.form["data"]); qs=data if isinstance(data,list) else data["questions"]
  t=Test(title=request.form["title"].strip()); db.session.add(t); db.session.flush()
  for i,q in enumerate(qs,1):
   opts=q["options"]; ans=q.get("correct_index",q.get("answer"))
   if isinstance(ans,str) and len(ans)==1 and ans.upper() in "ABCDE": ans=ord(ans.upper())-65
   if ans is not None: ans=int(ans)
   if ans is not None and not 0<=ans<len(opts): ans=None
   db.session.add(Question(test_id=t.id,number=i,text=q["question"],options_json=json.dumps(opts,ensure_ascii=False),correct_index=ans,section=q.get("section","General")))
  db.session.commit(); flash("JSON import complete")
 except Exception as e: db.session.rollback(); flash("JSON import failed: "+str(e))
 return redirect(url_for("admin"))
@app.post("/admin/logout")
def logout(): session.clear(); return redirect(url_for("home"))
@app.route("/test/<int:tid>",methods=["GET","POST"])
def start(tid):
 t=Test.query.get_or_404(tid)
 if request.method=="POST":
  name=request.form.get("name","").strip()
  if not name: flash("Name required"); return redirect(url_for("start",tid=tid))
  a=Attempt(test_id=tid,student_name=name); db.session.add(a); db.session.commit(); session["attempt_id"]=a.id; return redirect(url_for("paper",aid=a.id))
 return render_template("start.html",test=t)
@app.route("/attempt/<int:aid>",methods=["GET","POST"])
def paper(aid):
 a=Attempt.query.get_or_404(aid)
 if session.get("attempt_id")!=aid and not is_admin(): abort(403)
 qs=Question.query.filter_by(test_id=a.test_id).order_by(Question.number).all()
 if request.method=="POST":
  ans={}
  for q in qs:
   v=request.form.get("q"+str(q.id))
   if v is not None and v.isdigit() and 0<=int(v)<len(q.options): ans[str(q.id)]=int(v)
  a.answers_json=json.dumps(ans); a.correct=a.incorrect=a.skipped=0
  for q in qs:
   v=ans.get(str(q.id))
   if v is None: a.skipped+=1
   elif q.correct_index is not None and v==q.correct_index: a.correct+=1
   elif q.correct_index is not None: a.incorrect+=1
  if all(q.correct_index is not None for q in qs): a.score=a.correct*4-a.incorrect
  db.session.commit(); return redirect(url_for("result",aid=aid))
 return render_template("paper.html",a=a,qs=qs)
@app.route("/result/<int:aid>")
def result(aid):
 a=Attempt.query.get_or_404(aid)
 if session.get("attempt_id")!=aid and not is_admin(): abort(403)
 qs=Question.query.filter_by(test_id=a.test_id).order_by(Question.number).all(); ans=json.loads(a.answers_json or "{}")
 return render_template("result.html",a=a,qs=qs,ans=ans,complete=all(q.correct_index is not None for q in qs))
@app.route("/health")
def health(): return {"status":"ok"}
with app.app_context(): db.create_all()
