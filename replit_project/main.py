"""
FastAPI backend — Replit version.
"""
import asyncio, json, uuid, os, datetime
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
import sender_core as core

app = FastAPI(title="TG Mass Sender")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

ACCOUNTS_FILE = Path("accounts.json")

def _load():
    if ACCOUNTS_FILE.exists():
        try: return json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
        except: pass
    return {}

def _save(data):
    ACCOUNTS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

accounts_db: dict = _load()
running: dict = {}

class AddAccountReq(BaseModel):
    name: str; api_id: int; api_hash: str; phone: str; proxy: Optional[str] = ""

class VerifyCodeReq(BaseModel):
    code: str; password: Optional[str] = ""

class CampaignConfig(BaseModel):
    post_link: str; folders: str
    cooldowns: str = "15,20,25,30,45"
    max_errors: int = 5; daily_limit: int = 0
    warmup: bool = True; burst_size: int = 3
    burst_delay: int = 12; proxy_str: Optional[str] = ""

@app.get("/", response_class=HTMLResponse)
async def index():
    f = Path("index.html")
    return HTMLResponse(f.read_text(encoding="utf-8") if f.exists() else "<h1>index.html not found</h1>")

@app.get("/api/accounts")
def get_accounts():
    out = []
    for aid, a in accounts_db.items():
        status = "running" if aid in running else ("ready" if a.get("session_string") else "unauthorized")
        out.append({"id":aid,"name":a["name"],"phone":a["phone"],"status":status,
                    "stats":running[aid]["stats"] if aid in running else {},
                    "has_session":bool(a.get("session_string")),"config":a.get("config",{})})
    return out

@app.post("/api/accounts")
async def add_account(req: AddAccountReq):
    aid = str(uuid.uuid4())[:8]
    accounts_db[aid] = {"name":req.name,"api_id":req.api_id,"api_hash":req.api_hash,
                        "phone":req.phone,"proxy":req.proxy,"session_string":None,"config":{}}
    _save(accounts_db)
    try:
        await core.start_auth(aid, req.api_id, req.api_hash, req.phone)
        return {"id":aid,"status":"code_sent"}
    except Exception as e:
        del accounts_db[aid]; _save(accounts_db)
        raise HTTPException(400, str(e))

@app.post("/api/accounts/{aid}/resend")
async def resend_code(aid: str):
    if aid not in accounts_db: raise HTTPException(404, "Not found")
    a = accounts_db[aid]
    try:
        await core.start_auth(aid, a["api_id"], a["api_hash"], a["phone"])
        return {"status":"code_sent"}
    except Exception as e:
        raise HTTPException(400, str(e))

@app.post("/api/accounts/{aid}/verify")
async def verify_account(aid: str, req: VerifyCodeReq):
    if aid not in accounts_db: raise HTTPException(404, "Not found")
    try:
        sess = await core.verify_code(aid, req.code, req.password or None)
        accounts_db[aid]["session_string"] = sess
        _save(accounts_db)
        return {"status":"authorized"}
    except RuntimeError as e:
        if "2FA_REQUIRED" in str(e): raise HTTPException(428, "2FA_REQUIRED")
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(400, str(e))

@app.delete("/api/accounts/{aid}")
def delete_account(aid: str):
    if aid not in accounts_db: raise HTTPException(404)
    if aid in running: running[aid]["stop_event"].set()
    del accounts_db[aid]; _save(accounts_db)
    return {"status":"deleted"}

@app.put("/api/accounts/{aid}/config")
def update_config(aid: str, cfg: CampaignConfig):
    if aid not in accounts_db: raise HTTPException(404)
    accounts_db[aid]["config"] = cfg.dict(); _save(accounts_db)
    return {"status":"saved"}

@app.post("/api/accounts/{aid}/start")
async def start_campaign(aid: str):
    if aid not in accounts_db: raise HTTPException(404)
    if aid in running: raise HTTPException(409, "Already running")
    acc = accounts_db[aid]
    if not acc.get("session_string"): raise HTTPException(400, "Not authorized")
    cfg = acc.get("config", {})
    if not cfg.get("post_link"): raise HTTPException(400, "No post_link")

    stop_event = asyncio.Event()
    log_queue  = asyncio.Queue(maxsize=500)
    stats_ref  = {"success":0,"failed":0,"total":0,"skipped":0}

    async def log_cb(level, message):
        entry = {"level":level,"message":message,"ts":datetime.datetime.now().strftime("%H:%M:%S")}
        try: log_queue.put_nowait(entry)
        except asyncio.QueueFull: pass

    async def runner():
        try:
            result = await core.run_campaign({**acc,**cfg,"session_string":acc["session_string"]}, log_cb, stop_event)
            stats_ref.update(result)
        except Exception as e:
            await log_cb("error", f"Campaign error: {e}")
        finally:
            running.pop(aid, None)
            await log_cb("info", "Campaign finished.")

    running[aid] = {"task":asyncio.create_task(runner()),
                    "stop_event":stop_event,"stats":stats_ref,"log_queue":log_queue}
    return {"status":"started"}

@app.post("/api/accounts/{aid}/stop")
def stop_campaign(aid: str):
    if aid not in running: raise HTTPException(404, "Not running")
    running[aid]["stop_event"].set()
    return {"status":"stopping"}

@app.websocket("/ws/{aid}")
async def ws_logs(websocket: WebSocket, aid: str):
    await websocket.accept()
    try:
        while True:
            if aid not in running:
                await asyncio.sleep(0.5)
                try: await websocket.send_json({"level":"ping","message":"","ts":""})
                except: break
                continue
            try:
                entry = await asyncio.wait_for(running[aid]["log_queue"].get(), timeout=1.0)
                await websocket.send_json(entry)
            except asyncio.TimeoutError:
                try: await websocket.send_json({"level":"ping","message":"","ts":""})
                except: break
    except WebSocketDisconnect:
        pass

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
