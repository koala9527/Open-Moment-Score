from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from openpyxl import Workbook

from db import get_conn, init_db
from schemas import ConfigUpdate, SampleBatch, SampleCreate, ScoreRunRequest

BASE_DIR = Path(__file__).resolve().parent
APP_TITLE = "Open Moment Score"
PROMPT_VERSION = "v1"
JSON_RE = re.compile(r"\{.*\}", re.DOTALL)
RUN_LOCK = threading.Lock()
ACTIVE_JOB_LOCK = threading.Lock()
ACTIVE_JOB_ID: int | None = None

app = FastAPI(title=APP_TITLE)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def get_config_map(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute("SELECT key, value FROM app_config").fetchall()
    return {row["key"]: row["value"] for row in rows}


def parse_int(value: Any, default: int | None = None) -> int | None:
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    try:
        return int(float(text))
    except ValueError:
        return default


def parse_float(value: Any, default: float | None = None) -> float | None:
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    try:
        return float(text)
    except ValueError:
        return default


def parse_image_links(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "[]"
    try:
        data = json.loads(text)
        if isinstance(data, list):
            return json.dumps(data, ensure_ascii=False)
    except json.JSONDecodeError:
        pass
    return json.dumps([text], ensure_ascii=False)


def make_source_id(row: dict[str, Any], row_index: int) -> str:
    for key in ("source_id", "moment_id", "id"):
        value = str(row.get(key, "")).strip()
        if value:
            return value
    basis = json.dumps(row, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha1(basis.encode("utf-8")).hexdigest()[:24]
    return f"row-{row_index}-{digest}"


def normalize_import_row(row: dict[str, Any], row_index: int) -> tuple | None:
    title = str(row.get("title", "")).strip()
    if not title:
        return None
    source_id = make_source_id(row, row_index)
    return (
        source_id,
        title,
        str(row.get("city", "") or "").strip() or None,
        parse_int(row.get("city_id")),
        str(row.get("created_at", "") or "").strip() or None,
        str(row.get("thumbnail", "") or "").strip() or None,
        parse_image_links(row.get("image_links")),
        json.dumps(row, ensure_ascii=False),
    )


def import_csv_content(content: bytes) -> dict[str, int]:
    text = content.decode("utf-8-sig", errors="ignore")
    reader = csv.DictReader(io.StringIO(text))
    conn = get_conn()
    inserted = 0
    skipped = 0
    try:
        for idx, row in enumerate(reader, start=1):
            normalized = normalize_import_row(row, idx)
            if normalized is None:
                skipped += 1
                continue
            conn.execute(
                """
                INSERT INTO raw_items (
                    source_id, title, city, city_id, created_at, thumbnail, image_links, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    title = excluded.title,
                    city = excluded.city,
                    city_id = excluded.city_id,
                    created_at = excluded.created_at,
                    thumbnail = excluded.thumbnail,
                    image_links = excluded.image_links,
                    raw_json = excluded.raw_json
                """,
                normalized,
            )
            inserted += 1
        conn.commit()
        return {"inserted": inserted, "skipped": skipped}
    finally:
        conn.close()


def extract_json(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = re.sub(r"^json", "", cleaned).strip()
    match = JSON_RE.search(cleaned)
    if not match:
        raise ValueError(f"No JSON object found in response: {text[:300]}")
    return json.loads(match.group(0))


def score_batch_request(cfg: dict[str, str], samples: list[str], items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    sample_block = "\n".join(f"- {title}" for title in samples) if samples else "（暂无人工样本）"
    items_json = json.dumps([{"id": item["id"], "title": item["title"]} for item in items], ensure_ascii=False)
    prompt = cfg["prompt"].replace("{samples}", sample_block) + f"\n\n待评标题JSON：\n{items_json}"
    payload = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": "You are a precise content scoring engine. Return pure JSON only."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.2,
        "max_tokens": 4000,
    }
    resp = requests.post(
        cfg["base_url"].rstrip("/") + "/chat/completions",
        headers={
            "Authorization": f"Bearer {cfg['api_key']}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=180,
    )
    resp.raise_for_status()
    content = resp.json()["choices"][0]["message"]["content"]
    parsed = extract_json(content)
    results = parsed.get("results")
    if not isinstance(results, list):
        raise ValueError("Model response missing results array")
    return results, content


def score_items_resilient(cfg: dict[str, str], samples: list[str], items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not items:
        return []
    try:
        model_results, raw_response = score_batch_request(cfg, samples, items)
        indexed = {str(item.get("id")): item for item in model_results}
        merged = []
        for source in items:
            key = str(source["id"])
            found = indexed.get(key)
            if not found:
                merged.append({
                    "id": source["id"],
                    "status": "error",
                    "score": None,
                    "passed": 0,
                    "reason": "模型结果缺少该条目",
                    "matched_sample": "",
                    "raw_response": raw_response,
                    "error_text": "missing_result",
                })
                continue
            score = parse_float(found.get("score"), None)
            if score is None:
                merged.append({
                    "id": source["id"],
                    "status": "error",
                    "score": None,
                    "passed": 0,
                    "reason": str(found.get("reason") or "分数缺失"),
                    "matched_sample": str(found.get("matched_sample") or ""),
                    "raw_response": raw_response,
                    "error_text": "invalid_score",
                })
                continue
            merged.append({
                "id": source["id"],
                "status": "success",
                "score": round(float(score), 2),
                "passed": 0,
                "reason": str(found.get("reason") or ""),
                "matched_sample": str(found.get("matched_sample") or ""),
                "raw_response": raw_response,
                "error_text": None,
            })
        return merged
    except Exception as exc:
        if len(items) == 1:
            return [{
                "id": items[0]["id"],
                "status": "error",
                "score": None,
                "passed": 0,
                "reason": "模型请求失败",
                "matched_sample": "",
                "raw_response": "",
                "error_text": str(exc),
            }]
        middle = max(1, len(items) // 2)
        return score_items_resilient(cfg, samples, items[:middle]) + score_items_resilient(cfg, samples, items[middle:])


def update_job(conn: sqlite3.Connection, job_id: int, **fields: Any) -> None:
    if not fields:
        return
    keys = list(fields.keys())
    values = [fields[key] for key in keys]
    assignments = ", ".join(f"{key} = ?" for key in keys)
    conn.execute(f"UPDATE jobs SET {assignments} WHERE id = ?", (*values, job_id))
    conn.commit()


def get_samples(conn: sqlite3.Connection, limit: int = 30) -> list[str]:
    rows = conn.execute(
        "SELECT title FROM sample_titles ORDER BY created_at DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [row["title"] for row in rows]


def fetch_candidates(conn: sqlite3.Connection, force_rescore: bool, limit: int | None) -> list[sqlite3.Row]:
    sql = """
        SELECT raw_items.id, raw_items.title
        FROM raw_items
        LEFT JOIN score_results ON score_results.item_id = raw_items.id
        WHERE raw_items.title IS NOT NULL AND TRIM(raw_items.title) != ''
    """
    params: list[Any] = []
    if not force_rescore:
        sql += " AND score_results.item_id IS NULL"
    sql += " ORDER BY raw_items.id DESC"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def save_score_rows(conn: sqlite3.Connection, cfg: dict[str, str], pass_score: float, rows: list[dict[str, Any]]) -> tuple[int, int]:
    success = 0
    failed = 0
    for row in rows:
        score = row.get("score")
        passed = 1 if score is not None and float(score) >= pass_score and row.get("status") == "success" else 0
        if row.get("status") == "success":
            success += 1
        else:
            failed += 1
        conn.execute(
            """
            INSERT INTO score_results (
                item_id, status, score, passed, reason, matched_sample, model, prompt_version,
                raw_response, error_text, scored_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_id) DO UPDATE SET
                status = excluded.status,
                score = excluded.score,
                passed = excluded.passed,
                reason = excluded.reason,
                matched_sample = excluded.matched_sample,
                model = excluded.model,
                prompt_version = excluded.prompt_version,
                raw_response = excluded.raw_response,
                error_text = excluded.error_text,
                scored_at = excluded.scored_at
            """,
            (
                row["id"],
                row["status"],
                row.get("score"),
                passed,
                row.get("reason"),
                row.get("matched_sample"),
                cfg["model"],
                PROMPT_VERSION,
                row.get("raw_response"),
                row.get("error_text"),
                now_text(),
            ),
        )
    conn.commit()
    return success, failed


def run_score_job(job_id: int, force_rescore: bool, limit: int | None) -> None:
    global ACTIVE_JOB_ID
    conn = get_conn()
    try:
        cfg = get_config_map(conn)
        api_key = (cfg.get("api_key") or "").strip()
        if not api_key:
            update_job(conn, job_id, status="failed", finished_at=now_text(), error="缺少 API Key")
            return
        samples = get_samples(conn)
        batch_size = max(1, min(parse_int(cfg.get("batch_size"), 100) or 100, 100))
        pass_score = parse_float(cfg.get("pass_score"), 70.0) or 70.0
        candidates = fetch_candidates(conn, force_rescore=force_rescore, limit=limit)
        update_job(conn, job_id, total=len(candidates), meta_json=json.dumps({"batch_size": batch_size}, ensure_ascii=False))
        processed = success = failed = 0
        for index in range(0, len(candidates), batch_size):
            chunk = [row_to_dict(row) for row in candidates[index:index + batch_size]]
            results = score_items_resilient(cfg, samples, chunk)
            ok_count, err_count = save_score_rows(conn, cfg, pass_score, results)
            processed += len(chunk)
            success += ok_count
            failed += err_count
            update_job(conn, job_id, processed=processed, success=success, failed=failed)
        update_job(conn, job_id, status="done", finished_at=now_text(), processed=processed, success=success, failed=failed)
    except Exception as exc:
        update_job(conn, job_id, status="failed", finished_at=now_text(), error=str(exc))
    finally:
        conn.close()
        with ACTIVE_JOB_LOCK:
            ACTIVE_JOB_ID = None
        RUN_LOCK.release()


def latest_job(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 1").fetchone()


def sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value).replace("'", "''")
    return f"'{text}'"


def query_export_rows(conn: sqlite3.Connection, min_score: float, passed_only: bool) -> list[sqlite3.Row]:
    where = "WHERE score_results.item_id IS NOT NULL AND COALESCE(score_results.score, 0) >= ?"
    params: list[Any] = [min_score]
    if passed_only:
        where += " AND score_results.passed = 1"
    return conn.execute(
        f"""
        SELECT raw_items.source_id, raw_items.title, raw_items.city, raw_items.city_id, raw_items.created_at,
               raw_items.thumbnail, raw_items.image_links,
               score_results.score, score_results.passed, score_results.reason,
               score_results.matched_sample, score_results.model, score_results.status, score_results.scored_at
        FROM raw_items
        JOIN score_results ON score_results.item_id = raw_items.id
        {where}
        ORDER BY score_results.score DESC, raw_items.id DESC
        """,
        params,
    ).fetchall()


@app.on_event("startup")
def startup_event() -> None:
    init_db()


@app.get("/")
def index() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.get("/api/config")
def api_get_config() -> dict[str, str]:
    conn = get_conn()
    try:
        return get_config_map(conn)
    finally:
        conn.close()


@app.post("/api/config")
def api_update_config(body: ConfigUpdate) -> dict[str, bool]:
    payload = body.model_dump(exclude_none=True)
    if not payload:
        raise HTTPException(400, "No fields provided")
    conn = get_conn()
    try:
        for key, value in payload.items():
            conn.execute(
                """
                INSERT INTO app_config (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, str(value), now_text()),
            )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.get("/api/samples")
def api_list_samples() -> list[dict[str, Any]]:
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, title, note, created_at FROM sample_titles ORDER BY created_at DESC, id DESC"
        ).fetchall()
        return [row_to_dict(row) for row in rows]
    finally:
        conn.close()


@app.post("/api/samples")
def api_create_sample(body: SampleCreate) -> dict[str, Any]:
    title = body.title.strip()
    if not title:
        raise HTTPException(400, "title is required")
    conn = get_conn()
    try:
        cursor = conn.execute(
            "INSERT INTO sample_titles (title, note) VALUES (?, ?)",
            (title, body.note),
        )
        conn.commit()
        row = conn.execute(
            "SELECT id, title, note, created_at FROM sample_titles WHERE id = ?",
            (cursor.lastrowid,),
        ).fetchone()
        return row_to_dict(row) or {}
    except sqlite3.IntegrityError:
        raise HTTPException(409, "sample already exists")
    finally:
        conn.close()


@app.post("/api/samples/batch")
def api_create_samples_batch(body: SampleBatch) -> dict[str, Any]:
    titles = []
    seen = set()
    for title in body.titles:
        cleaned = title.strip()
        if cleaned and cleaned not in seen:
            titles.append(cleaned)
            seen.add(cleaned)
    if not titles:
        raise HTTPException(400, "No valid titles provided")
    conn = get_conn()
    inserted = 0
    try:
        for title in titles:
            try:
                conn.execute("INSERT INTO sample_titles (title) VALUES (?)", (title,))
                inserted += 1
            except sqlite3.IntegrityError:
                continue
        conn.commit()
        return {"ok": True, "count": inserted}
    finally:
        conn.close()


@app.delete("/api/samples/{sample_id}")
def api_delete_sample(sample_id: int) -> dict[str, bool]:
    conn = get_conn()
    try:
        cursor = conn.execute("DELETE FROM sample_titles WHERE id = ?", (sample_id,))
        conn.commit()
        if cursor.rowcount == 0:
            raise HTTPException(404, "sample not found")
        return {"ok": True}
    finally:
        conn.close()


@app.post("/api/import/csv")
async def api_import_csv(file: UploadFile = File(...)) -> dict[str, Any]:
    content = await file.read()
    if not content:
        raise HTTPException(400, "empty file")
    result = import_csv_content(content)
    return {"ok": True, **result, "filename": file.filename}


@app.get("/api/items/raw")
def api_raw_items(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    query: str = Query(""),
) -> dict[str, Any]:
    conn = get_conn()
    try:
        where = "WHERE 1=1"
        params: list[Any] = []
        if query.strip():
            where += " AND (title LIKE ? OR city LIKE ? OR source_id LIKE ?)"
            like = f"%{query.strip()}%"
            params.extend([like, like, like])
        total = conn.execute(f"SELECT COUNT(*) FROM raw_items {where}", params).fetchone()[0]
        params.extend([page_size, (page - 1) * page_size])
        rows = conn.execute(
            f"""
            SELECT id, source_id, title, city, city_id, created_at, thumbnail, imported_at
            FROM raw_items
            {where}
            ORDER BY id DESC
            LIMIT ? OFFSET ?
            """,
            params,
        ).fetchall()
        return {"items": [row_to_dict(row) for row in rows], "total": total, "page": page, "page_size": page_size}
    finally:
        conn.close()


@app.get("/api/items/scored")
def api_scored_items(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    query: str = Query(""),
    min_score: float = Query(0, ge=0, le=100),
    passed_only: bool = Query(False),
) -> dict[str, Any]:
    conn = get_conn()
    try:
        where = "WHERE score_results.item_id IS NOT NULL"
        params: list[Any] = []
        if query.strip():
            where += " AND (raw_items.title LIKE ? OR raw_items.city LIKE ? OR score_results.reason LIKE ?)"
            like = f"%{query.strip()}%"
            params.extend([like, like, like])
        where += " AND COALESCE(score_results.score, 0) >= ?"
        params.append(min_score)
        if passed_only:
            where += " AND score_results.passed = 1"
        total = conn.execute(
            f"SELECT COUNT(*) FROM raw_items LEFT JOIN score_results ON score_results.item_id = raw_items.id {where}",
            params,
        ).fetchone()[0]
        params.extend([page_size, (page - 1) * page_size])
        rows = conn.execute(
            f"""
            SELECT raw_items.id, raw_items.source_id, raw_items.title, raw_items.city, raw_items.created_at,
                   score_results.status, score_results.score, score_results.passed, score_results.reason,
                   score_results.matched_sample, score_results.model, score_results.error_text, score_results.scored_at
            FROM raw_items
            LEFT JOIN score_results ON score_results.item_id = raw_items.id
            {where}
            ORDER BY score_results.score DESC, raw_items.id DESC
            LIMIT ? OFFSET ?
            """,
            params,
        ).fetchall()
        return {"items": [row_to_dict(row) for row in rows], "total": total, "page": page, "page_size": page_size}
    finally:
        conn.close()


@app.get("/api/stats")
def api_stats() -> dict[str, Any]:
    conn = get_conn()
    try:
        total_raw = conn.execute("SELECT COUNT(*) FROM raw_items").fetchone()[0]
        total_scored = conn.execute("SELECT COUNT(*) FROM score_results").fetchone()[0]
        total_passed = conn.execute("SELECT COUNT(*) FROM score_results WHERE passed = 1").fetchone()[0]
        total_samples = conn.execute("SELECT COUNT(*) FROM sample_titles").fetchone()[0]
        avg_score = conn.execute("SELECT ROUND(AVG(score), 2) FROM score_results WHERE status = 'success'").fetchone()[0]
        job = latest_job(conn)
        return {
            "total_raw": total_raw,
            "total_scored": total_scored,
            "total_passed": total_passed,
            "total_samples": total_samples,
            "avg_score": avg_score or 0,
            "job": row_to_dict(job),
        }
    finally:
        conn.close()


@app.get("/api/progress")
def api_progress() -> dict[str, Any]:
    conn = get_conn()
    try:
        job = latest_job(conn)
        if not job:
            return {"running": False, "job": None}
        payload = row_to_dict(job) or {}
        payload["running"] = payload.get("status") == "running"
        return payload
    finally:
        conn.close()


@app.post("/api/score/run")
def api_score_run(body: ScoreRunRequest) -> dict[str, Any]:
    global ACTIVE_JOB_ID
    if not RUN_LOCK.acquire(blocking=False):
        raise HTTPException(409, "已有打分任务在运行")
    conn = get_conn()
    try:
        cfg = get_config_map(conn)
        if not (cfg.get("api_key") or "").strip():
            RUN_LOCK.release()
            raise HTTPException(400, "请先配置 API Key")
        cursor = conn.execute(
            "INSERT INTO jobs (kind, status, total, processed, success, failed, meta_json) VALUES (?, ?, 0, 0, 0, 0, ?)",
            ("score", "running", json.dumps(body.model_dump(), ensure_ascii=False)),
        )
        job_id = cursor.lastrowid
        conn.commit()
        with ACTIVE_JOB_LOCK:
            ACTIVE_JOB_ID = job_id
        thread = threading.Thread(target=run_score_job, args=(job_id, body.force_rescore, body.limit), daemon=True)
        thread.start()
        return {"ok": True, "job_id": job_id}
    finally:
        conn.close()


@app.get("/api/similar")
def api_similar(limit: int = Query(20, ge=1, le=100), q: str = Query("")) -> list[dict[str, Any]]:
    conn = get_conn()
    try:
        query_text = q.strip()
        if not query_text:
            query_text = " ".join(get_samples(conn, limit=12))
        if not query_text.strip():
            return []
        try:
            rows = conn.execute(
                """
                SELECT raw_items.id, raw_items.source_id, raw_items.title, raw_items.city, raw_items.created_at,
                       bm25(raw_items_fts) AS rank
                FROM raw_items_fts
                JOIN raw_items ON raw_items.id = raw_items_fts.rowid
                WHERE raw_items_fts MATCH ?
                ORDER BY rank
                LIMIT ?
                """,
                (query_text, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            like = f"%{query_text}%"
            rows = conn.execute(
                "SELECT id, source_id, title, city, created_at, 0 AS rank FROM raw_items WHERE title LIKE ? ORDER BY id DESC LIMIT ?",
                (like, limit),
            ).fetchall()
        return [row_to_dict(row) for row in rows]
    finally:
        conn.close()


@app.get("/api/export/excel")
def api_export_excel(min_score: float = Query(70, ge=0, le=100), passed_only: bool = Query(True)):
    conn = get_conn()
    try:
        rows = query_export_rows(conn, min_score=min_score, passed_only=passed_only)
    finally:
        conn.close()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "qualified_items"
    headers = [
        "source_id", "title", "city", "city_id", "created_at", "thumbnail", "image_links",
        "score", "passed", "reason", "matched_sample", "model", "status", "scored_at",
    ]
    sheet.append(headers)
    for row in rows:
        data = row_to_dict(row) or {}
        sheet.append([data.get(key) for key in headers])
    buffer = io.BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    filename = f"qualified-items-{int(min_score)}.xlsx"
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/export/sql")
def api_export_sql(min_score: float = Query(70, ge=0, le=100), passed_only: bool = Query(True), table: str = Query("qualified_titles")):
    conn = get_conn()
    try:
        rows = query_export_rows(conn, min_score=min_score, passed_only=passed_only)
    finally:
        conn.close()
    safe_table = re.sub(r"[^A-Za-z0-9_]", "_", table) or "qualified_titles"
    lines = [
        f"CREATE TABLE IF NOT EXISTS {safe_table} (",
        "    source_id TEXT,",
        "    title TEXT,",
        "    city TEXT,",
        "    city_id INTEGER,",
        "    created_at TEXT,",
        "    thumbnail TEXT,",
        "    image_links TEXT,",
        "    score REAL,",
        "    passed INTEGER,",
        "    reason TEXT,",
        "    matched_sample TEXT,",
        "    model TEXT,",
        "    status TEXT,",
        "    scored_at TEXT",
        ");",
        "",
    ]
    for row in rows:
        data = row_to_dict(row) or {}
        values = ", ".join(sql_literal(data.get(key)) for key in [
            "source_id", "title", "city", "city_id", "created_at", "thumbnail", "image_links",
            "score", "passed", "reason", "matched_sample", "model", "status", "scored_at",
        ])
        lines.append(
            f"INSERT INTO {safe_table} (source_id, title, city, city_id, created_at, thumbnail, image_links, score, passed, reason, matched_sample, model, status, scored_at) VALUES ({values});"
        )
    content = "\n".join(lines)
    return PlainTextResponse(content, headers={"Content-Disposition": 'attachment; filename="qualified-items.sql"'})
