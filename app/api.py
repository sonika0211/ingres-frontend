from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pathlib import Path
import re
import sqlite3

try:
    from .text2sql import ask
    from .answer import make_answer
    from .llm import llm
except ImportError:
    from text2sql import ask
    from answer import make_answer
    from llm import llm

BASE = Path(__file__).resolve().parent.parent
DB = BASE / "ingres.db"
GEOJSON = BASE / "data" / "blocks_map.geojson"

app = FastAPI(title="INGRES API", version="1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def db_available():
    return DB.exists()


def query_db(sql, params=()):
    if not db_available():
        raise HTTPException(status_code=503, detail="ingres.db is not generated")
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in con.execute(sql, params)]
    finally:
        con.close()


@app.get("/api/health")
def health():
    return {"database": db_available(), "geojson": GEOJSON.exists()}


@app.get("/api/stats")
def stats():
    totals = query_db("""
        SELECT COUNT(*) AS total_blocks,
               SUM(category='Safe') AS safe,
               SUM(category='Semi-Critical') AS semi_critical,
               SUM(category='Critical') AS critical,
               SUM(category='Over-Exploited') AS over_exploited,
               SUM(category='Not Assessed' OR category='Saline') AS unassessed
        FROM blocks
    """)[0]
    return totals


@app.get("/api/states")
def states():
    return query_db("""
        SELECT state_name, COUNT(*) AS blocks,
               SUM(category='Safe') AS safe,
               SUM(category='Semi-Critical') AS semi_critical,
               SUM(category='Critical') AS critical,
               SUM(category='Over-Exploited') AS over_exploited
        FROM blocks
        WHERE state_name IS NOT NULL
        GROUP BY state_name
        ORDER BY state_name
    """)


@app.get("/api/blocks")
def blocks(state: str | None = None, district: str | None = None,
           category: str | None = None, limit: int = 500):
    clauses, params = [], []
    if state:
        clauses.append("LOWER(state_name)=LOWER(?)")
        params.append(state)
    if district:
        clauses.append("LOWER(district)=LOWER(?)")
        params.append(district)
    if category and category.lower() != "all":
        clauses.append("category=?")
        params.append(category)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(min(max(limit, 1), 2000))
    return query_db(f"""
        SELECT block_id, block, district, state_name, state_code, category,
               net_annual_availability, draft_irrigation,
               draft_domestic_industrial, draft_total, stage_pct,
               lat, lon, area_km2, year
        FROM blocks{where}
        LIMIT ?
    """, params)


@app.get("/api/geojson")
def geojson():
    if not GEOJSON.exists():
        raise HTTPException(status_code=404, detail="blocks_map.geojson has not been generated")
    return FileResponse(GEOJSON, media_type="application/geo+json")


@app.post("/api/chat")
def chat(payload: dict):
    question = str(payload.get("question", "")).strip()
    if not question:
        raise HTTPException(status_code=400, detail="Question is required")
    if not db_available():
        raise HTTPException(status_code=503, detail="ingres.db is not generated")

    result = ask(question, llm)
    answer = make_answer(question, result, llm)
    table = answer["table"]
    records = []
    if table is not None:
        records = table.head(30).where(table.head(30).notna(), None).to_dict(orient="records")

    states = re.findall(
        r"\b(Andhra Pradesh|Arunachal Pradesh|Assam|Bihar|Chhattisgarh|Goa|Gujarat|"
        r"Haryana|Himachal Pradesh|Jharkhand|Karnataka|Kerala|Madhya Pradesh|"
        r"Maharashtra|Manipur|Meghalaya|Mizoram|Nagaland|Odisha|Punjab|Rajasthan|"
        r"Sikkim|Tamil Nadu|Telangana|Tripura|Uttar Pradesh|Uttarakhand|West Bengal|"
        r"Delhi)\b",
        question,
        re.I,
    )
    state = next((s.title() if s.lower() != "odisha" else "Odisha" for s in states), None)
    category_match = re.search(r"(Over-?Exploited|Safe|Semi-?Critical|Critical|Not Assessed|Saline)",
                               question, re.I)
    category = category_match.group(1).replace(" ", "-") if category_match else payload.get("category")

    return {
        "answer": answer["answer"],
        "verified": answer["verified"],
        "table": records,
        "sql": answer["sql"],
        "location": {"state": state, "district": None, "block": None,
                     "administrative_level": "state" if state else "india",
                     "category_filter": category, "assessment_year": 2020},
        "relevant_block_ids": [r.get("block_id") for r in records if r.get("block_id") is not None],
    }
