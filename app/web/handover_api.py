"""交接：建立（共享專案或 .zip，論文另附 PDF）、看進度與結果、修改文件、實驗對照、題目與測驗。
看得到的人（交接人、共享專案成員、管理員）都可以修改文件與題目，因為上一代與下一代都可能發現答案有誤。"""
import asyncio
import re
import secrets
from typing import Literal, Optional
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from app.storage.handover import MAX_ZIP_BYTES, HandoverError, handover_manager

router = APIRouter()
MAX_PDF_BYTES = 50 * 1024 * 1024


def _run(action):
    try:
        return action()
    except HandoverError as error:
        raise HTTPException(status_code=error.status, detail=str(error))


def _upload_dir(user_id):
    folder = handover_manager.root / "uploads" / re.sub(r"[^A-Za-z0-9_-]", "_", user_id)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


@router.post("/api/handover/uploads")
async def upload(request: Request):
    """先把 .zip 或 PDF 上傳成暫存檔，建立交接時再帶上暫存 ID。"""
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > max(MAX_ZIP_BYTES, MAX_PDF_BYTES):
            raise HTTPException(status_code=413, detail="檔案超過 50 MB。")
    if not data:
        raise HTTPException(status_code=400, detail="檔案是空的。")
    kind = "pdf" if bytes(data[:5]) == b"%PDF-" else "zip" if bytes(data[:4]) == b"PK\x03\x04" else None
    if not kind:
        raise HTTPException(status_code=422, detail="只接受 .zip 或 PDF。")
    upload_id = f"{kind}_{secrets.token_hex(12)}"
    (_upload_dir(request.state.user["id"]) / upload_id).write_bytes(bytes(data))
    return {"id": upload_id, "kind": kind, "size": len(data)}


def _take(user_id, upload_id, kind):
    if not upload_id:
        return None
    if not re.fullmatch(rf"{kind}_[0-9a-f]{{24}}", upload_id):
        raise HTTPException(status_code=400, detail="上傳的檔案無效，請重新上傳。")
    path = _upload_dir(user_id) / upload_id
    if not path.is_file():
        raise HTTPException(status_code=400, detail="上傳的檔案已失效，請重新上傳。")
    data = path.read_bytes()
    path.unlink()
    return data


class NewHandover(BaseModel):
    kind: Literal["project", "paper"]
    name: str = Field(max_length=200)
    project_id: Optional[str] = Field(default=None, max_length=100)
    zip_upload: Optional[str] = Field(default=None, max_length=60)
    pdf_upload: Optional[str] = Field(default=None, max_length=60)
    pdf_name: str = Field(default="", max_length=200)


class DocIn(BaseModel):
    content: str = Field(max_length=70000)


class ExperimentIn(BaseModel):
    label: Optional[str] = Field(default=None, max_length=600)
    content: Optional[str] = Field(default=None, max_length=600)
    script: Optional[str] = Field(default=None, max_length=600)
    config: Optional[str] = Field(default=None, max_length=600)
    data: Optional[str] = Field(default=None, max_length=600)
    how: Optional[str] = Field(default=None, max_length=3500)
    status: Optional[Literal["ai", "confirmed", "missing"]] = None


class QuestionIn(BaseModel):
    module: Optional[str] = Field(default=None, max_length=100)
    question: Optional[str] = Field(default=None, max_length=600)
    answer: Optional[str] = Field(default=None, max_length=2500)
    source: Optional[str] = Field(default=None, max_length=1200)


class AnswerIn(BaseModel):
    answer: str = Field(max_length=3500)


def _set(model):
    return {k: v for k, v in model.model_dump().items() if k in model.model_fields_set}


@router.get("/api/handover")
def list_handovers(request: Request):
    from app.storage.memory import memory_manager
    user = request.state.user
    return {"handovers": handover_manager.list_for(user), "projects": memory_manager.list_projects(user["id"])}


@router.post("/api/handover")
def create_handover(data: NewHandover, request: Request):
    user = request.state.user
    zip_data = _take(user["id"], data.zip_upload, "zip")
    pdf_data = _take(user["id"], data.pdf_upload, "pdf")
    return _run(lambda: handover_manager.create(user, data.kind, data.name, data.project_id or None, zip_data, pdf_data, data.pdf_name))


@router.get("/api/handover/{handover_id}")
def get_handover(handover_id: int, request: Request):
    return _run(lambda: handover_manager.detail(handover_id, request.state.user))


@router.get("/api/handover/{handover_id}/map")
def get_map(handover_id: int, request: Request):
    return _run(lambda: handover_manager.code_map(handover_id, request.state.user))


@router.post("/api/handover/{handover_id}/reanalyze")
def reanalyze(handover_id: int, request: Request):
    return _run(lambda: handover_manager.reanalyze(handover_id, request.state.user))


@router.post("/api/handover/{handover_id}/stop")
def stop(handover_id: int, request: Request):
    return _run(lambda: handover_manager.stop(handover_id, request.state.user))


@router.delete("/api/handover/{handover_id}")
def delete(handover_id: int, request: Request):
    _run(lambda: handover_manager.delete(handover_id, request.state.user))
    return {"status": "ok"}


@router.post("/api/handover/{handover_id}/docs/{key}")
def save_doc(handover_id: int, key: str, data: DocIn, request: Request):
    return _run(lambda: handover_manager.save_doc(handover_id, key, data.content, request.state.user))


@router.get("/api/handover/{handover_id}/history/{history_id}")
def history(handover_id: int, history_id: int, request: Request):
    return _run(lambda: handover_manager.history_item(handover_id, history_id, request.state.user))


@router.post("/api/handover/{handover_id}/experiments")
def add_experiment(handover_id: int, data: ExperimentIn, request: Request):
    return _run(lambda: handover_manager.save_experiment(handover_id, _set(data), request.state.user))


@router.post("/api/handover/{handover_id}/experiments/{experiment_id}")
def edit_experiment(handover_id: int, experiment_id: int, data: ExperimentIn, request: Request):
    return _run(lambda: handover_manager.save_experiment(handover_id, _set(data), request.state.user, experiment_id))


@router.delete("/api/handover/{handover_id}/experiments/{experiment_id}")
def delete_experiment(handover_id: int, experiment_id: int, request: Request):
    _run(lambda: handover_manager.delete_experiment(handover_id, experiment_id, request.state.user))
    return {"status": "ok"}


@router.get("/api/handover/{handover_id}/questions")
def questions(handover_id: int, request: Request):
    return _run(lambda: handover_manager.questions(handover_id, request.state.user))


@router.post("/api/handover/{handover_id}/questions")
def add_question(handover_id: int, data: QuestionIn, request: Request):
    return _run(lambda: handover_manager.save_question(handover_id, _set(data), request.state.user))


@router.post("/api/handover/{handover_id}/questions/{question_id}")
def edit_question(handover_id: int, question_id: int, data: QuestionIn, request: Request):
    return _run(lambda: handover_manager.save_question(handover_id, _set(data), request.state.user, question_id))


@router.delete("/api/handover/{handover_id}/questions/{question_id}")
def delete_question(handover_id: int, question_id: int, request: Request):
    _run(lambda: handover_manager.delete_question(handover_id, question_id, request.state.user))
    return {"status": "ok"}


@router.post("/api/handover/{handover_id}/questions/{question_id}/answer")
async def answer(handover_id: int, question_id: int, data: AnswerIn, request: Request):
    user = request.state.user
    return await asyncio.to_thread(lambda: _run(lambda: handover_manager.grade(handover_id, question_id, data.answer, user)))
