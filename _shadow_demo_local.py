from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from tests.test_ladder_shadow import sample, compare
import uvicorn

app = FastAPI()
app.mount("/static", StaticFiles(directory="static"))
args = sample()
args["plan"]["fills"].append({"step": 2, "price": 8500, "qty": 50})
args.update(hold=150, avg=9500, price=8930)

@app.get("/ladder")
def page():
    return FileResponse("static/ladder.html")

@app.get("/api/ladder/state")
def state():
    return {"account_mode":"mock", "now": "2026-12-24T11:00:00", "plans":[dict(
        args["plan"], hold=150, avg=9500, price=8930, name="예시종목", auto_steps=2,
        id="example", next_trigger=8070, invested=1425000, eval_amount=1339500)]}

@app.get("/api/ladder/plans/example/shadow")
def result():
    return compare(**args)

@app.get("/{path:path}")
def fallback(path: str):
    return {}

uvicorn.run(app, host="127.0.0.1", port=18765, log_level="warning")
