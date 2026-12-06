"""
Agent Prep Router - "Preparar PDF para agentes"

Endpoints autenticados para criação, acompanhamento por páginas, pesquisa no índice,
download individual de artefatos (Markdown, JSON, PNG, HTML, CSV, PDF original) para
uso no Paperclip e download do pacote ZIP completo para arquivamento.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from app.auth import get_current_user, require_api_write_access
from app.database import User
from app.services.agent_prep_service import agent_prep_manager
from app.services.pdf_utils import (
    get_max_agent_prep_file_bytes,
    get_max_agent_prep_pages,
    read_and_validate_pdf_upload,
)

router = APIRouter(prefix="/api/agent-prep", tags=["agent-prep"])

MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".json": "application/json; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".pdf": "application/pdf",
    ".zip": "application/zip",
}


def _enrich_job_payload(job: dict) -> dict:
    """Adiciona URLs diretas de acesso ao status do job."""
    job_id = job["job_id"]
    enriched = dict(job)
    enriched["links"] = {
        "status": f"/api/agent-prep/jobs/{job_id}",
        "cancel": f"/api/agent-prep/jobs/{job_id}/cancel",
        "index": f"/api/agent-prep/jobs/{job_id}/index",
        "files": f"/api/agent-prep/jobs/{job_id}/files",
        "zip": f"/api/agent-prep/jobs/{job_id}/zip",
        "document_md": f"/api/agent-prep/jobs/{job_id}/files/document.md",
        "index_json": f"/api/agent-prep/jobs/{job_id}/files/index.json",
        "readme_md": f"/api/agent-prep/jobs/{job_id}/files/README_AGENTE.md",
        "source_pdf": f"/api/agent-prep/jobs/{job_id}/files/source.pdf",
    }
    return enriched


@router.get("/capabilities")
async def get_agent_prep_capabilities(
    current_user: User = Depends(get_current_user),
):
    """Retorna disponibilidade de OCR local, limites de upload e parâmetros de renderização."""
    return JSONResponse(content=agent_prep_manager.get_capabilities())


@router.get("/jobs")
async def list_agent_prep_jobs(
    limit: int = Query(25, ge=1, le=100),
    current_user: User = Depends(get_current_user),
):
    """Lista os pacotes preparados disponíveis no servidor para reutilização."""
    jobs = [_enrich_job_payload(j) for j in agent_prep_manager.list_jobs(limit=limit)]
    return JSONResponse(content={"jobs": jobs})


@router.post("/jobs")
async def create_agent_prep_job(
    file: UploadFile = File(..., description="PDF a preparar para consulta por agentes"),
    current_user: User = Depends(require_api_write_access),
):
    """
    Recebe um PDF, valida sua integridade, preserva uma cópia intacta e inicia o
    processamento de todas as páginas em segundo plano com progresso por página.
    """
    pdf_bytes, _pages = await read_and_validate_pdf_upload(
        file,
        label="PDF para Agentes",
        max_file_bytes=get_max_agent_prep_file_bytes(),
        max_pages=get_max_agent_prep_pages(),
    )
    job = agent_prep_manager.create_job(
        pdf_bytes=pdf_bytes,
        original_filename=file.filename or "documento.pdf",
        owner_email=current_user.email,
        run_async=True,
    )
    return JSONResponse(status_code=202, content=_enrich_job_payload(job))


@router.get("/jobs/{job_id}")
async def get_agent_prep_job(
    job_id: str,
    current_user: User = Depends(get_current_user),
):
    """Consulta o status e progresso por página de um pacote em andamento ou concluído."""
    try:
        job = agent_prep_manager.get_job_status(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return JSONResponse(content=_enrich_job_payload(job))


@router.get("/jobs/{job_id}/index")
async def get_agent_prep_index(
    job_id: str,
    q: Optional[str] = Query(None, description="Termo de busca (texto, título, legenda, tabela, figura)"),
    pdf_page: Optional[int] = Query(None, ge=1, description="Filtrar por número da página no PDF"),
    printed_page: Optional[str] = Query(None, description="Filtrar por numeração impressa (ex.: 15, 101, ii)"),
    kind: Optional[str] = Query(None, description="Filtrar por tipo: table, figure, review, error, ocr"),
    current_user: User = Depends(get_current_user),
):
    """Retorna o índice pesquisável completo ou filtrado por termo/página/tipo."""
    try:
        data = agent_prep_manager.get_job_index(
            job_id=job_id,
            q=q,
            pdf_page=pdf_page,
            printed_page=printed_page,
            kind=kind,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Índice ainda não disponível ou pacote não encontrado.") from exc
    return JSONResponse(content=data)


@router.get("/jobs/{job_id}/files")
async def list_agent_prep_files(
    job_id: str,
    pdf_page: Optional[int] = Query(None, ge=1),
    category: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
):
    """Lista todos os arquivos individuais disponíveis para download direto (Paperclip/agentes)."""
    try:
        files = agent_prep_manager.list_job_files(job_id=job_id, pdf_page=pdf_page, category=category)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return JSONResponse(content={"job_id": job_id, "total": len(files), "files": files})


@router.get("/jobs/{job_id}/files/{file_path:path}")
async def download_agent_prep_file(
    job_id: str,
    file_path: str,
    download: bool = Query(False, description="Se true, força Content-Disposition attachment"),
    current_user: User = Depends(get_current_user),
):
    """Entrega individual de qualquer artefato do pacote (Markdown, JSON, PNG, HTML, CSV ou PDF original)."""
    try:
        resolved = agent_prep_manager.resolve_job_file(job_id, file_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    ext = resolved.suffix.lower()
    media_type = MEDIA_TYPES.get(ext, "application/octet-stream")
    headers = {}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{resolved.name}"'
    else:
        headers["Content-Disposition"] = f'inline; filename="{resolved.name}"'

    return FileResponse(
        path=str(resolved),
        media_type=media_type,
        headers=headers,
    )


@router.get("/jobs/{job_id}/zip")
async def download_agent_prep_zip(
    job_id: str,
    current_user: User = Depends(get_current_user),
):
    """Baixa o arquivo ZIP completo do pacote preparado para arquivamento."""
    try:
        job = agent_prep_manager.get_job_status(job_id)
        zip_path = agent_prep_manager.resolve_job_file(job_id, "package.zip")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Pacote ZIP ainda não está pronto ou não foi encontrado.") from exc

    stem = Path(job.get("original_filename") or "documento.pdf").stem
    download_name = f"{stem}_para_agentes.zip"
    return FileResponse(
        path=str(zip_path),
        media_type="application/zip",
        filename=download_name,
    )


@router.post("/jobs/{job_id}/cancel")
async def cancel_agent_prep_job(
    job_id: str,
    current_user: User = Depends(require_api_write_access),
):
    """Solicita parada de um processamento em andamento (ou libera job órfão imediatamente)."""
    try:
        job = agent_prep_manager.cancel_job(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return JSONResponse(content=_enrich_job_payload(job))


@router.delete("/jobs/{job_id}")
async def delete_agent_prep_job(
    job_id: str,
    current_user: User = Depends(require_api_write_access),
):
    """Remove um pacote preparado do armazenamento persistente."""
    try:
        agent_prep_manager.delete_job(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JSONResponse(content={"message": "Pacote removido com sucesso.", "job_id": job_id})
