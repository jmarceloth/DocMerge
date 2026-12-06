"""
Testes Automatizados Sintéticos para a funcionalidade "Preparar PDF para agentes" (DocMerge).

Todos os documentos usados nesta suíte são gerados sinteticamente em memória
(sem incluir PDFs reais ou normas técnicas no repositório).
"""

from __future__ import annotations

import csv
import io
import time
import zipfile
from pathlib import Path

import fitz
import pytest
from PIL import Image, ImageDraw
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.database as app_db_mod
import app.middleware as app_mw_mod
from app.database import Base, get_db
from app.main import app
from app.services.agent_prep_service import AgentPrepManager
from app.services.ocr_service import OCRService, OCRStatus
from tests.test_docmerge_auth_and_pdf import login_test_user


# ==============================================================================
# Geradores de PDFs Sintéticos em Memória
# ==============================================================================


def _make_png_bytes(width: int, height: int, bg_color=(245, 245, 245), draw_lines: bool = True) -> bytes:
    img = Image.new("RGB", (width, height), bg_color)
    draw = ImageDraw.Draw(img)
    if draw_lines:
        draw.rectangle([10, 10, width - 10, height - 10], outline=(30, 30, 30), width=3)
        draw.line([20, height // 2, width - 20, height // 2], fill=(0, 80, 180), width=3)
        draw.rectangle([width // 3, height // 4, 2 * width // 3, 3 * height // 4], outline=(200, 40, 40), width=3)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def create_synthetic_technical_pdf() -> bytes:
    """
    Cria um PDF sintético de 5 páginas com:
    - Imagem de fundo repetida em TODAS as 5 páginas (deve ser ignorada como fundo decorativo)
    - Página 1 (PDF 1): Capa sem numeração impressa -> deve ficar desconhecida
    - Página 2 (PDF 2): Impressa '15', com figura técnica + legenda (Esquema TN-S)
    - Página 3 (PDF 3): Impressa '16', com tabela com cabeçalho + linhas numéricas (Tabela 10)
    - Página 4 (PDF 4): Impressa '17', com legenda de tabela sem grade estruturada + símbolo incerto (\ufffd)
    - Página 5 (PDF 5): Números conflitantes no rodapé e cabeçalho sem sequência -> ambígua (desconhecida)
    """
    bg_bytes = _make_png_bytes(400, 560, bg_color=(252, 252, 250), draw_lines=False)
    diagram_bytes = _make_png_bytes(360, 200, bg_color=(255, 255, 255), draw_lines=True)

    doc = fitz.open()
    try:
        # Página 1: Capa
        p1 = doc.new_page(width=595, height=842)
        bg_xref = p1.insert_image(fitz.Rect(0, 0, 595, 842), stream=bg_bytes)
        p1.insert_text(fitz.Point(72, 160), "NORMA TECNICA SINTETICA DE TESTE", fontsize=18)
        p1.insert_text(fitz.Point(72, 200), "Manual de Referencia para Validacao", fontsize=12)

        # Página 2: PDF 2 -> Impressa 15, mista com diagrama + legenda
        p2 = doc.new_page(width=595, height=842)
        p2.insert_image(fitz.Rect(0, 0, 595, 842), xref=bg_xref)
        p2.insert_text(fitz.Point(72, 95), "4.2.2 Esquema TN-S", fontsize=14)
        p2.insert_text(
            fitz.Point(72, 125),
            "No esquema TN-S o condutor neutro e o condutor de protecao sao distintos.",
            fontsize=11,
        )
        p2.insert_image(fitz.Rect(140, 180, 440, 340), stream=diagram_bytes)
        p2.insert_text(fitz.Point(190, 365), "Figura 1 - Esquema TN-S sintetico", fontsize=11)
        p2.insert_text(fitz.Point(520, 810), "15", fontsize=10)

        # Página 3: PDF 3 -> Impressa 16, tabela estruturada com bordas reais
        p3 = doc.new_page(width=595, height=842)
        p3.insert_image(fitz.Rect(0, 0, 595, 842), xref=bg_xref)
        p3.insert_text(fitz.Point(72, 95), "Tabela 10 - Capacidade de conducao sintetica (A)", fontsize=12)

        # Desenha grade 4 linhas x 3 colunas
        x_cols = [72, 210, 350, 490]
        y_rows = [130, 160, 190, 220, 250]
        shape = p3.new_shape()
        for x in x_cols:
            shape.draw_line(fitz.Point(x, y_rows[0]), fitz.Point(x, y_rows[-1]))
        for y in y_rows:
            shape.draw_line(fitz.Point(x_cols[0], y), fitz.Point(x_cols[-1], y))
        shape.finish(color=(0, 0, 0), width=1.0)
        shape.commit()

        table_data = [
            ["Secao (mm2)", "Metodo B1 (2 cond.)", "Metodo B1 (3 cond.)"],
            ["1,5", "17,5", "15,5"],
            ["2,5", "24", "21"],
            ["4,0", "32", "28"],
        ]
        for r_i, row_vals in enumerate(table_data):
            for c_i, val in enumerate(row_vals):
                p3.insert_text(fitz.Point(x_cols[c_i] + 8, y_rows[r_i] + 20), val, fontsize=10)

        p3.insert_text(fitz.Point(520, 810), "16", fontsize=10)

        # Página 4: PDF 4 -> Impressa 17, tabela sem grade (falha estrutural esperada) + texto
        p4 = doc.new_page(width=595, height=842)
        p4.insert_image(fitz.Rect(0, 0, 595, 842), xref=bg_xref)
        p4.insert_text(fitz.Point(72, 95), "Tabela 99 - Tabela sem grade estruturada", fontsize=12)
        p4.insert_text(fitz.Point(72, 130), "ColA   ColB   ColC", fontsize=10)
        p4.insert_text(fitz.Point(72, 150), "10     20     30", fontsize=10)
        p4.insert_text(fitz.Point(520, 810), "17", fontsize=10)

        # Página 5: PDF 5 -> Ambiguidade proposital de numeração (dois números desconexos no topo e rodapé)
        p5 = doc.new_page(width=595, height=842)
        p5.insert_image(fitz.Rect(0, 0, 595, 842), xref=bg_xref)
        p5.insert_text(fitz.Point(520, 42), "88", fontsize=10)
        p5.insert_text(fitz.Point(72, 150), "Pagina de apendice com numeracao ambigua.", fontsize=11)
        p5.insert_text(fitz.Point(520, 810), "42", fontsize=10)

        return doc.tobytes()
    finally:
        doc.close()


def create_synthetic_scanned_pdf(pages: int = 2) -> bytes:
    """Cria um PDF 100% escaneado (apenas imagem cobrindo cada página, sem camada de texto)."""
    scan_bytes = _make_png_bytes(600, 840, bg_color=(248, 248, 248), draw_lines=True)
    doc = fitz.open()
    try:
        for _ in range(pages):
            page = doc.new_page(width=595, height=842)
            page.insert_image(fitz.Rect(0, 0, 595, 842), stream=scan_bytes)
        return doc.tobytes()
    finally:
        doc.close()


# ==============================================================================
# 1. Testes do Motor de Preparação (Digital, Escaneado, Misto, Falhas Parciais)
# ==============================================================================


def test_agent_prep_digital_and_mixed_ignores_background_and_extracts_table_and_figure(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_PACKAGES_DIR", str(tmp_path / "packages"))

    ocr_calls = []

    def fake_ocr(_img, lang):
        ocr_calls.append(lang)
        # Retorna uma linha duplicada do texto nativo + rótulos exclusivos do diagrama
        return (
            "No esquema TN-S o condutor neutro e o condutor de protecao sao distintos.\n"
            "L1 L2 L3 N PE\n"
            "Alimentacao aterrada"
        )

    mgr = AgentPrepManager(ocr_service=OCRService(preferred_lang="por", custom_backend=fake_ocr))
    pdf_bytes = create_synthetic_technical_pdf()

    job = mgr.create_job(
        pdf_bytes=pdf_bytes,
        original_filename="norma_sintetica.pdf",
        owner_email="tester@ielectric.app",
        run_async=False,
    )

    assert job["status"] == "completed"
    assert job["total_pages"] == 5
    assert job["processed_pages"] == 5
    assert job["summary"]["background_images_ignored"] >= 1
    assert job["summary"]["pages_error"] == 0

    job_id = job["job_id"]
    # PDF original preservado intacto
    assert mgr.resolve_job_file(job_id, "source.pdf").read_bytes() == pdf_bytes

    idx = mgr.get_job_index(job_id)
    pages = idx["pages"]
    assert len(pages) == 5

    # Página 1 (capa): sem número impresso -> desconhecida
    assert pages[0]["pdf_page"] == 1
    assert pages[0]["printed_page"] is None
    assert pages[0]["figures"] == []  # Fundo repetido NÃO virou figura!

    # Página 2 (PDF 2 -> impressa 15): mista com figura + OCR deduplicado
    p2 = pages[1]
    assert p2["pdf_page"] == 2
    assert p2["printed_page"] == "15"
    assert p2["page_type"] == "mixed"
    assert len(p2["figures"]) == 1
    fig = p2["figures"][0]
    assert "TN-S" in (fig["caption"] or "")
    assert "L1 L2 L3 N PE" in fig["ocr_text"]
    # Deduplicação em página mista: frase já existente no texto nativo não deve ser duplicada no OCR
    assert "condutor neutro e o condutor de protecao sao distintos" not in fig["ocr_text"].lower()
    assert mgr.resolve_job_file(job_id, fig["image_file"]).exists()

    # Página 3 (PDF 3 -> impressa 16): tabela estruturada HTML + CSV + PNG
    p3 = pages[2]
    assert p3["pdf_page"] == 3
    assert p3["printed_page"] == "16"
    assert len(p3["tables"]) == 1
    tab = p3["tables"][0]
    assert tab["structured_export_available"] is True
    assert "Tabela 10" in (tab["caption"] or "")
    csv_path = mgr.resolve_job_file(job_id, tab["csv_file"])
    html_path = mgr.resolve_job_file(job_id, tab["html_file"])
    png_path = mgr.resolve_job_file(job_id, tab["image_file"])
    assert png_path.exists()
    assert "<table" in html_path.read_text(encoding="utf-8")

    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    assert any("Metodo B1 (2 cond.)" in col for col in rows[0])
    # Linha 2,5 mm² deve manter associação correta com 24 e 21
    row_25 = [r for r in rows[1:] if r and "2,5" in r[0]]
    assert len(row_25) == 1
    assert "24" in row_25[0] and "21" in row_25[0]

    # Página 4 (PDF 4 -> impressa 17): tabela sem grade estruturada sinaliza conferência visual
    p4 = pages[3]
    assert p4["printed_page"] == "17"
    assert len(p4["tables"]) == 1
    assert p4["tables"][0]["structured_export_available"] is False
    assert p4["tables"][0]["needs_visual_review"] is True
    assert mgr.resolve_job_file(job_id, p4["tables"][0]["image_file"]).exists()

    # Página 5: numeração ambígua -> desconhecida (None)
    p5 = pages[4]
    assert p5["printed_page"] is None
    assert p5["printed_page_status"] in ("ambiguous", "unknown")

    # OCR foi chamado somente na figura técnica da página 2 (e NÃO nas páginas puramente digitais)
    assert len(ocr_calls) == 1
    assert ocr_calls[0] == "por"

    # ZIP completo gerado com estrutura esperada
    zip_path = mgr.resolve_job_file(job_id, "package.zip")
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "index.json" in names
        assert "document.md" in names
        assert "source.pdf" in names
        assert "pages/page_002.png" in names
        assert "pages/page_002.md" in names
        assert tab["csv_file"] in names


def test_agent_prep_scanned_pdf_with_and_without_ocr(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_PACKAGES_DIR", str(tmp_path / "packages"))
    scanned_bytes = create_synthetic_scanned_pdf(pages=2)

    # 1) Com OCR disponível em português
    mgr_with_ocr = AgentPrepManager(
        ocr_service=OCRService(
            preferred_lang="por",
            custom_backend=lambda _img, _lang: "Texto escaneado: instalação elétrica 220 V ± 5%",
        )
    )
    job_ok = mgr_with_ocr.create_job(scanned_bytes, "escaneado.pdf", run_async=False)
    assert job_ok["status"] == "completed"
    assert job_ok["summary"]["pages_scanned"] == 2
    idx_ok = mgr_with_ocr.get_job_index(job_ok["job_id"])
    assert idx_ok["pages"][0]["ocr_used"] is True
    md_p1 = mgr_with_ocr.resolve_job_file(job_ok["job_id"], "pages/page_001.md").read_text(encoding="utf-8")
    assert "instalação elétrica 220 V ± 5%" in md_p1

    # 2) Sem OCR disponível -> mensagem clara + imagens preservadas
    unavailable_status = OCRStatus(
        available=False,
        engine=None,
        message="Dependência local de OCR indisponível neste ambiente. Instale tesseract-ocr e tesseract-ocr-por.",
    )
    mgr_no_ocr = AgentPrepManager(ocr_service=OCRService(custom_status=unavailable_status))
    job_no = mgr_no_ocr.create_job(scanned_bytes, "escaneado_sem_ocr.pdf", run_async=False)
    assert job_no["status"] == "completed"
    assert job_no["summary"]["pages_scanned"] == 2
    assert any("OCR indisponível" in w for w in job_no["warnings"])
    idx_no = mgr_no_ocr.get_job_index(job_no["job_id"])
    assert idx_no["pages"][0]["ocr_status"] == "unavailable"
    assert mgr_no_ocr.resolve_job_file(job_no["job_id"], "pages/page_001.png").exists()


def test_agent_prep_partial_page_failure_preserves_other_pages(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_PACKAGES_DIR", str(tmp_path / "packages"))

    doc = fitz.open()
    try:
        for i in range(1, 5):
            p = doc.new_page(width=595, height=842)
            p.insert_text(fitz.Point(72, 100), f"Conteudo valido da pagina {i}", fontsize=12)
            p.insert_text(fitz.Point(520, 810), str(i), fontsize=10)
        pdf_bytes = doc.tobytes()
    finally:
        doc.close()

    def fail_page_2(pno: int):
        if pno == 2:
            raise RuntimeError("Erro simulado na renderizacao da pagina 2")

    mgr = AgentPrepManager(ocr_service=OCRService(custom_status=OCRStatus(available=False, message="OCR off")))
    job = mgr.create_job(pdf_bytes, "parcial.pdf", run_async=False, page_hook=fail_page_2)

    assert job["status"] == "completed_with_warnings"
    assert job["summary"]["pages_ok"] == 3
    assert job["summary"]["pages_error"] == 1
    assert len(job["failed_pages"]) == 1
    assert job["failed_pages"][0]["pdf_page"] == 2

    idx = mgr.get_job_index(job["job_id"])
    assert idx["pages"][0]["status"] == "ok"
    assert idx["pages"][1]["status"] == "error"
    assert "Erro simulado" in idx["pages"][1]["error"]
    assert idx["pages"][2]["status"] == "ok"
    assert idx["pages"][3]["status"] == "ok"
    assert mgr.resolve_job_file(job["job_id"], "pages/page_001.png").exists()
    assert mgr.resolve_job_file(job["job_id"], "pages/page_003.png").exists()
    assert mgr.resolve_job_file(job["job_id"], "package.zip").exists()


def test_reconstruct_table_with_narrow_edge_cells_does_not_raise_index_error():
    """Regressão para tabelas com borda/filete estreito (<=3pt) na última coluna/linha."""
    from types import SimpleNamespace
    from app.services.agent_prep_service import _reconstruct_table_structure

    doc = fitz.open()
    try:
        page = doc.new_page(width=595, height=842)
        page.insert_text(fitz.Point(75, 115), "Col1", fontsize=10)
        page.insert_text(fitz.Point(205, 115), "Col2", fontsize=10)
        page.insert_text(fitz.Point(75, 145), "Val1", fontsize=10)
        page.insert_text(fitz.Point(205, 145), "Val2", fontsize=10)

        # Simula um Table do PyMuPDF com uma célula estreita de 2pt na borda direita e 1.5pt na borda inferior
        fake_table = SimpleNamespace(
            bbox=(70.0, 100.0, 322.0, 161.5),
            row_count=3,
            col_count=3,
            rows=[
                SimpleNamespace(cells=[(70.0, 100.0, 200.0, 130.0), (200.0, 100.0, 320.0, 130.0), (320.0, 100.0, 322.0, 130.0)]),
                SimpleNamespace(cells=[(70.0, 130.0, 200.0, 160.0), (200.0, 130.0, 320.0, 160.0), (320.0, 130.0, 322.0, 160.0)]),
                SimpleNamespace(cells=[(70.0, 160.0, 200.0, 161.5), (200.0, 160.0, 320.0, 161.5), (320.0, 160.0, 322.0, 161.5)]),
            ],
        )

        structure = _reconstruct_table_structure(page, fake_table)
        assert structure["ok"] is True
        assert structure["n_rows"] == 2
        assert structure["n_cols"] == 2
    finally:
        doc.close()


def test_orphaned_processing_job_is_reconciled_and_deletable(tmp_path, monkeypatch):
    """Job preso em 'processing' no disco sem thread ativa (ex.: após redeploy) vira 'interrupted' e pode ser excluído."""
    import json

    packages_dir = tmp_path / "packages"
    orphan_dir = packages_dir / "pkg_20261205_223000_deadbeef"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    (orphan_dir / "job_status.json").write_text(
        json.dumps(
            {
                "job_id": "pkg_20261205_223000_deadbeef",
                "original_filename": "arquivo_interrompido.pdf",
                "status": "processing",
                "created_at": "2026-12-05T22:30:00+00:00",
                "updated_at": "2026-12-05T22:35:00+00:00",
                "total_pages": 350,
                "processed_pages": 273,
                "percent": 78.0,
                "current_stage": "Processando página 274 de 350...",
                "summary": {},
                "zip_ready": False,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_PACKAGES_DIR", str(packages_dir))

    mgr = AgentPrepManager(ocr_service=OCRService(custom_status=OCRStatus(available=False, message="OCR off")))
    fixed = mgr.reconcile_orphaned_jobs()
    assert fixed == 1

    st = mgr.get_job_status("pkg_20261205_223000_deadbeef")
    assert st["status"] == "interrupted"
    assert "reinício" in (st.get("error") or "").lower()

    # Deve permitir exclusão imediata
    mgr.delete_job("pkg_20261205_223000_deadbeef")
    assert not orphan_dir.exists()


def test_cancel_running_job_stops_processing_and_allows_delete(tmp_path, monkeypatch):
    """Cancelar um job em andamento interrompe o loop de páginas, marca 'cancelled' e permite excluir."""
    import threading

    monkeypatch.setenv("AGENT_PACKAGES_DIR", str(tmp_path / "packages"))

    doc = fitz.open()
    try:
        for i in range(1, 11):
            p = doc.new_page(width=595, height=842)
            p.insert_text(fitz.Point(72, 100), f"Pagina {i}", fontsize=12)
        pdf_bytes = doc.tobytes()
    finally:
        doc.close()

    started_page_2 = threading.Event()
    allow_continue = threading.Event()

    def slow_hook(pno: int):
        if pno == 2:
            started_page_2.set()
            allow_continue.wait(timeout=5.0)

    mgr = AgentPrepManager(ocr_service=OCRService(custom_status=OCRStatus(available=False, message="OCR off")))
    job = mgr.create_job(pdf_bytes, "cancelavel.pdf", run_async=True, page_hook=slow_hook)
    job_id = job["job_id"]

    assert started_page_2.wait(timeout=5.0)
    res_cancel = mgr.cancel_job(job_id)
    assert res_cancel["status"] in ("cancelling", "cancelled")
    allow_continue.set()

    final_st = None
    for _ in range(100):
        st = mgr.get_job_status(job_id)
        if st["status"] == "cancelled":
            final_st = st
            break
        time.sleep(0.05)

    assert final_st is not None
    assert final_st["status"] == "cancelled"
    assert final_st["processed_pages"] < 10

    mgr.delete_job(job_id)
    assert mgr.list_jobs() == []


# ==============================================================================
# 2. Testes HTTP / API Autenticada + Segurança + Downloads Individuais e ZIP
# ==============================================================================


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_agent_prep.db"
    uploads_dir = tmp_path / "uploads"
    packages_dir = tmp_path / "agent_packages"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    packages_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DATABASE_PATH", str(db_file))
    monkeypatch.setenv("UPLOADS_DIR", str(uploads_dir))
    monkeypatch.setenv("LETTERHEAD_PATH", str(uploads_dir / "default_letterhead.pdf"))
    monkeypatch.setenv("AGENT_PACKAGES_DIR", str(packages_dir))

    test_engine = create_engine(
        f"sqlite:///{db_file.resolve()}",
        connect_args={"check_same_thread": False, "timeout": 15},
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)
    Base.metadata.create_all(bind=test_engine)

    orig_db_session = app_db_mod.SessionLocal
    orig_mw_session = app_mw_mod.SessionLocal
    app_db_mod.SessionLocal = TestingSessionLocal
    app_mw_mod.SessionLocal = TestingSessionLocal

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app, follow_redirects=False)

    yield {"client": client, "db_session_factory": TestingSessionLocal}

    app.dependency_overrides.clear()
    app_db_mod.SessionLocal = orig_db_session
    app_mw_mod.SessionLocal = orig_mw_session
    test_engine.dispose()


def test_agent_prep_api_end_to_end_security_and_downloads(api_env):
    client = api_env["client"]
    SessionFactory = api_env["db_session_factory"]

    # 1. Sem autenticação -> 401
    assert client.get("/api/agent-prep/capabilities").status_code == 401
    assert client.get("/api/agent-prep/jobs").status_code == 401
    assert client.post("/api/agent-prep/jobs").status_code == 401

    cookies, csrf_token = login_test_user(client, SessionFactory)
    pdf_bytes = create_synthetic_technical_pdf()

    # 2. Sem CSRF -> 403
    res_no_csrf = client.post(
        "/api/agent-prep/jobs",
        files={"file": ("sintetico.pdf", pdf_bytes, "application/pdf")},
        cookies=cookies,
    )
    assert res_no_csrf.status_code == 403

    # 3. Capacidades + Criação autenticada com CSRF
    res_cap = client.get("/api/agent-prep/capabilities", cookies=cookies)
    assert res_cap.status_code == 200
    assert "ocr" in res_cap.json()

    res_create = client.post(
        "/api/agent-prep/jobs",
        files={"file": ("sintetico.pdf", pdf_bytes, "application/pdf")},
        headers={"X-CSRF-Token": csrf_token},
        cookies=cookies,
    )
    assert res_create.status_code == 202
    job_id = res_create.json()["job_id"]

    # 4. Polling de progresso até conclusão
    final_status = None
    for _ in range(100):
        res_st = client.get(f"/api/agent-prep/jobs/{job_id}", cookies=cookies)
        assert res_st.status_code == 200
        payload = res_st.json()
        if payload["status"] in ("completed", "completed_with_warnings", "failed"):
            final_status = payload
            break
        time.sleep(0.05)

    assert final_status is not None
    assert final_status["status"] == "completed"
    assert final_status["total_pages"] == 5
    assert final_status["zip_ready"] is True

    # 5. Pesquisa no índice por termo e por página impressa
    res_search = client.get(f"/api/agent-prep/jobs/{job_id}/index?q=TN-S", cookies=cookies)
    assert res_search.status_code == 200
    assert res_search.json()["total_matches"] == 1
    assert res_search.json()["pages"][0]["pdf_page"] == 2
    assert res_search.json()["pages"][0]["printed_page"] == "15"

    res_printed = client.get(f"/api/agent-prep/jobs/{job_id}/index?printed_page=16", cookies=cookies)
    assert res_printed.status_code == 200
    assert res_printed.json()["pages"][0]["pdf_page"] == 3

    # 6. Listagem e download individual de arquivos (Paperclip)
    res_files = client.get(f"/api/agent-prep/jobs/{job_id}/files", cookies=cookies)
    assert res_files.status_code == 200
    file_paths = {f["path"] for f in res_files.json()["files"]}
    assert "document.md" in file_paths
    assert "index.json" in file_paths
    assert "source.pdf" in file_paths
    assert "pages/page_002.png" in file_paths

    res_md = client.get(f"/api/agent-prep/jobs/{job_id}/files/document.md", cookies=cookies)
    assert res_md.status_code == 200
    assert "Página PDF 2" in res_md.text

    res_png = client.get(f"/api/agent-prep/jobs/{job_id}/files/pages/page_002.png", cookies=cookies)
    assert res_png.status_code == 200
    assert res_png.content[:8] == b"\x89PNG\r\n\x1a\n"

    # Proteção contra path traversal
    res_traversal = client.get(f"/api/agent-prep/jobs/{job_id}/files/../../etc/passwd", cookies=cookies)
    assert res_traversal.status_code in (400, 404)

    # 7. Download do ZIP completo
    res_zip = client.get(f"/api/agent-prep/jobs/{job_id}/zip", cookies=cookies)
    assert res_zip.status_code == 200
    with zipfile.ZipFile(io.BytesIO(res_zip.content), "r") as zf:
        assert "index.json" in zf.namelist()
        assert "document.md" in zf.namelist()

    # 8. Cancelamento e remoção do pacote exigem CSRF
    assert client.post(f"/api/agent-prep/jobs/{job_id}/cancel", cookies=cookies).status_code == 403
    res_cancel = client.post(
        f"/api/agent-prep/jobs/{job_id}/cancel",
        headers={"X-CSRF-Token": csrf_token},
        cookies=cookies,
    )
    assert res_cancel.status_code == 200

    assert client.delete(f"/api/agent-prep/jobs/{job_id}", cookies=cookies).status_code == 403
    res_del = client.delete(
        f"/api/agent-prep/jobs/{job_id}",
        headers={"X-CSRF-Token": csrf_token},
        cookies=cookies,
    )
    assert res_del.status_code == 200
    assert client.get(f"/api/agent-prep/jobs/{job_id}", cookies=cookies).status_code == 404
