"""
PDF Services - PyMuPDF-based PDF manipulation & upload validation
Handles: Merge with letterhead, Combine PDFs, Optimize/Compress, and strict PDF validation
"""

import io
import math
import os
import re
from typing import Dict, List, Optional, Tuple
import fitz  # PyMuPDF
from PIL import Image
from fastapi import UploadFile, HTTPException


_FOOTER_ZONE_RATIO = 0.85
_ISOLATED_NUM_ZONE_RATIO = 0.88
_FOOTER_LINE_Y_TOLERANCE = 4.0
_FOOTER_RULE_MAX_GAP = 25.0
_FOOTER_RULE_MAX_HEIGHT = 4.0
_FOOTER_RULE_MIN_WIDTH_RATIO = 0.25

_PAGE_WORD_RE = re.compile(
    r"\b(?:p[aá]gina|p[aá]g\.?|page|pg\.?)\s*\d{1,4}(?:\s*(?:de|of|/)\s*\d{1,4})?\b",
    re.IGNORECASE,
)
_PAGE_FRACTION_RE = re.compile(
    r"(?:^|[\s|•·—–\-])\d{1,4}\s*(?:/|de|of)\s*\d{1,4}\s*$",
    re.IGNORECASE,
)
_PAGE_DASHED_NUM_RE = re.compile(r"^\s*[-–—]\s*\d{1,4}\s*[-–—]\s*$")
_ISOLATED_NUM_RE = re.compile(r"^\s*(\d{1,4})\s*$")


def _normalize_footer_text(text: str) -> str:
    """Normaliza texto de rodapé substituindo dígitos para comparar repetição entre páginas."""
    normalized = text.strip().lower()
    normalized = re.sub(r"\d+", "#", normalized)
    normalized = re.sub(r"[\u2013\u2014]+", "-", normalized)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized


def _extract_visual_lines(page: fitz.Page) -> List[Dict]:
    """Extrai linhas visuais de texto agrupando spans na mesma coordenada vertical."""
    raw_lines: List[Dict] = []
    text_dict = page.get_text("dict")
    for block in text_dict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            span_texts = [s.get("text", "").strip() for s in spans if s.get("text", "").strip()]
            if not span_texts:
                continue
            bbox = line.get("bbox")
            if not bbox:
                continue
            x0, y0, x1, y1 = bbox
            raw_lines.append(
                {
                    "x0": x0,
                    "y0": y0,
                    "x1": x1,
                    "y1": y1,
                    "y_mid": (y0 + y1) / 2.0,
                    "span_texts": span_texts,
                }
            )

    raw_lines.sort(key=lambda item: (item["y_mid"], item["x0"]))
    merged: List[Dict] = []
    for item in raw_lines:
        if merged and abs(item["y_mid"] - merged[-1]["y_mid"]) <= _FOOTER_LINE_Y_TOLERANCE:
            prev = merged[-1]
            prev["x0"] = min(prev["x0"], item["x0"])
            prev["y0"] = min(prev["y0"], item["y0"])
            prev["x1"] = max(prev["x1"], item["x1"])
            prev["y1"] = max(prev["y1"], item["y1"])
            prev["y_mid"] = (prev["y0"] + prev["y1"]) / 2.0
            prev["span_texts"].extend(item["span_texts"])
        else:
            merged.append(
                {
                    "x0": item["x0"],
                    "y0": item["y0"],
                    "x1": item["x1"],
                    "y1": item["y1"],
                    "y_mid": item["y_mid"],
                    "span_texts": list(item["span_texts"]),
                }
            )

    for entry in merged:
        entry["text"] = " ".join(entry["span_texts"]).strip()
    merged.sort(key=lambda item: item["y0"])
    return merged


def _is_page_number_footer_line(
    line: Dict,
    page_index: int,
    total_pages: int,
    page_height: float,
) -> bool:
    """Identifica se uma linha na zona inferior contém padrão típico de numeração de página."""
    text = line["text"]
    if not text:
        return False

    candidates = [text] + line["span_texts"]
    for cand in candidates:
        if _PAGE_WORD_RE.search(cand):
            return True
        if _PAGE_DASHED_NUM_RE.match(cand):
            return True
        if _PAGE_FRACTION_RE.search(cand):
            # Evita falso positivo em textos longos de parágrafo que terminem com uma data/fração
            if len(cand) <= 80 or cand is not text:
                return True

    if line["y0"] >= _ISOLATED_NUM_ZONE_RATIO * page_height:
        match = _ISOLATED_NUM_RE.match(text)
        if match:
            num = int(match.group(1))
            if num == page_index + 1 or (total_pages >= 2 and 1 <= num <= total_pages + 2):
                return True

    return False


def detect_content_footer_cuts(content_doc: fitz.Document) -> List[Optional[float]]:
    """
    Detecta a coordenada vertical (y) de início do rodapé original em cada página
    do PDF de conteúdo, permitindo ignorá-lo sem afetar o corpo do documento.

    Retorna uma lista com a coordenada y de corte (ou None quando nenhum rodapé é detectado).
    """
    total_pages = len(content_doc)
    all_page_lines: List[List[Dict]] = []
    page_heights: List[float] = []
    page_widths: List[float] = []

    for page_idx in range(total_pages):
        page = content_doc[page_idx]
        page_heights.append(page.rect.height)
        page_widths.append(page.rect.width)
        all_page_lines.append(_extract_visual_lines(page))

    # Mapeia linhas normalizadas repetidas na zona inferior em múltiplas páginas
    repeated_keys: set = set()
    if total_pages >= 2:
        occurrences: Dict[Tuple[str, int], set] = {}
        for page_idx, lines in enumerate(all_page_lines):
            h = page_heights[page_idx]
            if h <= 0:
                continue
            for line in lines:
                if line["y0"] < _FOOTER_ZONE_RATIO * h:
                    continue
                norm = _normalize_footer_text(line["text"])
                if not norm:
                    continue
                # Agrupa em faixas de ~2% da altura para tolerar pequenas variações de baseline
                y_bucket = int(round((line["y0"] / h) * 50))
                for bucket in (y_bucket - 1, y_bucket, y_bucket + 1):
                    key = (norm, bucket)
                    occurrences.setdefault(key, set()).add(page_idx)

        min_repeat_pages = max(2, math.ceil(total_pages * 0.5))
        for key, pages_set in occurrences.items():
            if len(pages_set) >= min_repeat_pages:
                repeated_keys.add(key)

    cuts: List[Optional[float]] = []
    for page_idx in range(total_pages):
        page = content_doc[page_idx]
        h = page_heights[page_idx]
        w = page_widths[page_idx]
        lines = all_page_lines[page_idx]
        if not lines or h <= 0 or w <= 0:
            cuts.append(None)
            continue

        footer_cut_y: Optional[float] = None
        footer_line_indices: set = set()

        # Percorre de baixo para cima: só aceita linhas contíguas a partir da borda inferior
        for idx in range(len(lines) - 1, -1, -1):
            line = lines[idx]
            if line["y0"] < _FOOTER_ZONE_RATIO * h:
                break

            norm = _normalize_footer_text(line["text"])
            y_bucket = int(round((line["y0"] / h) * 50))
            is_repeated = (norm, y_bucket) in repeated_keys
            is_page_num = _is_page_number_footer_line(line, page_idx, total_pages, h)

            if is_repeated or is_page_num:
                footer_line_indices.add(idx)
                footer_cut_y = line["y0"] if footer_cut_y is None else min(footer_cut_y, line["y0"])
            else:
                # Encontrou conteúdo normal abaixo/acima: interrompe para não cortar corpo do texto
                break

        if footer_cut_y is None:
            cuts.append(None)
            continue

        # Determina a borda inferior do último texto de corpo acima do rodapé detectado
        last_body_y1 = 0.0
        for idx, line in enumerate(lines):
            if idx not in footer_line_indices and line["y1"] <= footer_cut_y + 1.0:
                last_body_y1 = max(last_body_y1, line["y1"])

        # Procura linha divisória horizontal imediatamente acima do texto de rodapé
        # (inspeciona tanto o rect do drawing quanto sub-itens 'l'/'re' agrupados pelo Chromium/Skia)
        try:
            rule_candidates: List[fitz.Rect] = []
            for drawing in page.get_drawings():
                rect = drawing.get("rect")
                if rect:
                    rule_candidates.append(rect)
                for item in drawing.get("items", ()):
                    if not item:
                        continue
                    op = item[0]
                    if op == "l" and len(item) >= 3:
                        p1, p2 = item[1], item[2]
                        rule_candidates.append(
                            fitz.Rect(
                                min(p1.x, p2.x),
                                min(p1.y, p2.y),
                                max(p1.x, p2.x),
                                max(p1.y, p2.y),
                            )
                        )
                    elif op == "re" and len(item) >= 2:
                        rule_candidates.append(fitz.Rect(item[1]))

            for rect in rule_candidates:
                if rect.height <= _FOOTER_RULE_MAX_HEIGHT and rect.width >= _FOOTER_RULE_MIN_WIDTH_RATIO * w:
                    if (footer_cut_y - _FOOTER_RULE_MAX_GAP) <= rect.y0 <= (footer_cut_y + 2.0):
                        if rect.y0 >= last_body_y1:
                            footer_cut_y = min(footer_cut_y, rect.y0)
        except Exception:
            pass

        safe_cut_y = max(0.0, footer_cut_y - 2.0)
        if last_body_y1 > 0.0:
            safe_cut_y = max(safe_cut_y, min(footer_cut_y, last_body_y1 + 1.0))

        # Segurança adicional: nunca cortar além da zona máxima de rodapé
        if safe_cut_y < (_FOOTER_ZONE_RATIO - 0.05) * h:
            cuts.append(None)
        else:
            cuts.append(safe_cut_y)

    return cuts


def _apply_isolated_multiply_overlay(
    output_doc: fitz.Document,
    new_page: fitz.Page,
    gs_xref: int,
    new_content_xrefs: List[int],
    new_xobj_xrefs: List[int],
) -> None:
    """
    Aplica Blend Mode Multiply sobre um Form XObject com Transparency Group isolado (/I true).

    Isso garante que o fundo branco opaco do PDF de conteúdo (comum em PDFs gerados por
    navegadores, Word ou HTML) torne-se transparente sobre o timbrado (preservando cabeçalho,
    marca d'água e rodapé), mantendo intacto texto branco sobre caixas/tabelas escuras.
    """
    if not new_content_xrefs:
        return

    for xobj_xref in new_xobj_xrefs:
        output_doc.xref_set_key(
            xobj_xref,
            "Group",
            "<</Type/Group/S/Transparency/CS/DeviceRGB/I true>>",
        )

    output_doc.xref_set_key(
        new_page.xref,
        "Group",
        "<</Type/Group/S/Transparency/CS/DeviceRGB>>",
    )

    res_type, res_val = output_doc.xref_get_key(new_page.xref, "Resources")
    if res_type == "xref":
        res_xref = int(res_val.split()[0])
        gs_key = "ExtGState"
    else:
        res_xref = new_page.xref
        gs_key = "Resources/ExtGState"

    gs_type, gs_val = output_doc.xref_get_key(res_xref, gs_key)
    if gs_type == "xref":
        gs_dict_xref = int(gs_val.split()[0])
        output_doc.xref_set_key(gs_dict_xref, "DocMergeMul", f"{gs_xref} 0 R")
    elif gs_type == "dict":
        output_doc.xref_set_key(res_xref, f"{gs_key}/DocMergeMul", f"{gs_xref} 0 R")
    else:
        output_doc.xref_set_key(res_xref, gs_key, f"<</DocMergeMul {gs_xref} 0 R>>")

    for c_xref in new_content_xrefs:
        stream = output_doc.xref_stream(c_xref)
        wrapped = b"q /DocMergeMul gs\n" + stream + b"\nQ\n"
        output_doc.update_stream(c_xref, wrapped)


def get_max_upload_file_bytes() -> int:
    """Retorna o limite máximo por arquivo enviado em bytes (padrão: 25 MB)."""
    mb = float(os.getenv("MAX_UPLOAD_FILE_SIZE_MB", "25"))
    return int(max(0.0001, mb) * 1024 * 1024)


def get_max_total_upload_bytes() -> int:
    """Retorna o limite máximo total de payload de arquivos por requisição em bytes (padrão: 60 MB)."""
    mb = float(os.getenv("MAX_TOTAL_UPLOAD_SIZE_MB", "60"))
    return int(max(0.0001, mb) * 1024 * 1024)


def get_max_combine_files() -> int:
    """Retorna a quantidade máxima de arquivos permitida na combinação (padrão: 20)."""
    return max(2, int(os.getenv("MAX_COMBINE_FILES", "20")))


def get_max_pdf_pages() -> int:
    """Retorna o número máximo de páginas permitido por operação síncrona (padrão: 300)."""
    return max(1, int(os.getenv("MAX_PDF_PAGES", "300")))


def get_max_agent_prep_pages() -> int:
    """Retorna o número máximo de páginas para 'Preparar PDF para agentes' (padrão: 1000)."""
    default_pages = max(1000, get_max_pdf_pages())
    env_val = os.getenv("AGENT_PREP_MAX_PAGES")
    if env_val is not None and env_val.strip():
        return max(1, int(env_val))
    return default_pages


def get_max_agent_prep_file_bytes() -> int:
    """Retorna o limite máximo por arquivo para 'Preparar PDF para agentes' (padrão: 100 MB)."""
    default_mb = max(100.0, float(os.getenv("MAX_UPLOAD_FILE_SIZE_MB", "25")))
    env_val = os.getenv("AGENT_PREP_MAX_FILE_SIZE_MB")
    mb = float(env_val) if (env_val is not None and env_val.strip()) else default_mb
    return int(max(0.0001, mb) * 1024 * 1024)


def validate_pdf_bytes(
    data: bytes,
    label: str = "Arquivo PDF",
    max_pages: Optional[int] = None,
) -> int:
    """
    Valida assinatura mágica (%PDF-), integridade estrutural com PyMuPDF,
    ausência de criptografia por senha e limite de páginas.
    Retorna a quantidade de páginas do documento.
    """
    if not data:
        raise HTTPException(status_code=400, detail=f"{label}: o arquivo enviado está vazio.")

    if b"%PDF-" not in data[:1024]:
        raise HTTPException(
            status_code=400,
            detail=f"{label}: cabeçalho inválido. Apenas arquivos PDF reais são aceitos.",
        )

    doc = None
    try:
        try:
            doc = fitz.open(stream=data, filetype="pdf")
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=f"{label}: arquivo PDF corrompido ou inválido.",
            ) from exc

        if not getattr(doc, "is_pdf", True):
            raise HTTPException(
                status_code=400,
                detail=f"{label}: o documento não é um PDF válido.",
            )

        if doc.needs_pass:
            raise HTTPException(
                status_code=400,
                detail=f"{label}: o PDF está protegido por senha e não pode ser processado.",
            )

        page_count = len(doc)
        if page_count < 1:
            raise HTTPException(
                status_code=400,
                detail=f"{label}: o PDF não contém páginas.",
            )

        limit_pages = max_pages if max_pages is not None else get_max_pdf_pages()
        if page_count > limit_pages:
            raise HTTPException(
                status_code=400,
                detail=f"{label}: o PDF possui {page_count} páginas e excede o limite de {limit_pages} páginas.",
            )

        return page_count
    finally:
        if doc is not None:
            doc.close()


async def read_and_validate_pdf_upload(
    file: UploadFile,
    label: str = "Arquivo PDF",
    max_file_bytes: Optional[int] = None,
    max_pages: Optional[int] = None,
) -> Tuple[bytes, int]:
    """
    Lê um UploadFile em blocos limitados (prevenindo exaustão de memória)
    e valida que se trata de um documento PDF íntegro.
    Retorna (bytes_do_pdf, quantidade_de_paginas).
    """
    filename = (file.filename or "").strip()
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(
            status_code=400,
            detail=f"{label}: apenas arquivos com extensão .pdf são permitidos.",
        )

    limit_bytes = max_file_bytes if max_file_bytes is not None else get_max_upload_file_bytes()
    chunk_size = 256 * 1024
    buffer = bytearray()

    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        buffer.extend(chunk)
        if len(buffer) > limit_bytes:
            limit_mb = limit_bytes / (1024 * 1024)
            raise HTTPException(
                status_code=413,
                detail=f"{label} ('{filename}'): tamanho excede o limite máximo permitido ({limit_mb:.1f} MB).",
            )

    pdf_bytes = bytes(buffer)
    pages = validate_pdf_bytes(pdf_bytes, label=f"{label} ('{filename}')", max_pages=max_pages)
    return pdf_bytes, pages


class PDFService:
    """PDF manipulation service using PyMuPDF"""

    @staticmethod
    async def merge_with_letterhead(
        content_bytes: bytes,
        letterhead_bytes: bytes,
        scale: float = 0.85,
        ignore_content_footer: bool = True,
    ) -> bytes:
        """
        Merge content PDF with letterhead background without occluding the letterhead.

        - Uses an isolated Transparency Group (/I true) with Multiply blend mode so opaque
          white page backgrounds in the content PDF become transparent over the letterhead
          (preserving header, watermark, and footer) while keeping white text on dark fills
          intact.
        - Optionally detects and ignores the original footer/page-number band of the content
          PDF when ignore_content_footer=True.
        """
        content_doc = None
        letterhead_doc = None
        output_doc = None
        try:
            content_doc = fitz.open(stream=content_bytes, filetype="pdf")
            letterhead_doc = fitz.open(stream=letterhead_bytes, filetype="pdf")
            output_doc = fitz.open()

            letterhead_page = letterhead_doc[0]
            letterhead_width = letterhead_page.rect.width
            letterhead_height = letterhead_page.rect.height

            footer_cuts = (
                detect_content_footer_cuts(content_doc)
                if ignore_content_footer
                else [None] * len(content_doc)
            )

            # ExtGState compartilhado para composição Multiply (fundo branco transparente)
            gs_xref = output_doc.get_new_xref()
            output_doc.update_object(gs_xref, "<</Type/ExtGState/BM/Multiply>>")

            for page_num in range(len(content_doc)):
                new_page = output_doc.new_page(
                    width=letterhead_width,
                    height=letterhead_height,
                )

                new_page.show_pdf_page(
                    new_page.rect,
                    letterhead_doc,
                    0,
                )

                content_page = content_doc[page_num]
                content_rect = content_page.rect

                fit_scale = min(
                    letterhead_width / content_rect.width,
                    letterhead_height / content_rect.height,
                )
                effective_scale = fit_scale * scale

                full_scaled_width = content_rect.width * effective_scale
                full_scaled_height = content_rect.height * effective_scale
                x_offset = (letterhead_width - full_scaled_width) / 2
                y_offset = (letterhead_height - full_scaled_height) / 2

                footer_cut_y = footer_cuts[page_num]
                clip_rect = None
                if footer_cut_y is not None and content_rect.y0 < footer_cut_y < content_rect.y1:
                    clip_rect = fitz.Rect(
                        content_rect.x0,
                        content_rect.y0,
                        content_rect.x1,
                        footer_cut_y,
                    )
                    # Remove também o texto do rodapé da camada pesquisável/copiável
                    footer_redact_rect = fitz.Rect(
                        content_rect.x0,
                        footer_cut_y,
                        content_rect.x1,
                        content_rect.y1,
                    )
                    content_page.add_redact_annot(footer_redact_rect, fill=False)
                    content_page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)

                    scaled_width = clip_rect.width * effective_scale
                    scaled_height = clip_rect.height * effective_scale
                else:
                    scaled_width = full_scaled_width
                    scaled_height = full_scaled_height

                target_rect = fitz.Rect(
                    x_offset,
                    y_offset,
                    x_offset + scaled_width,
                    y_offset + scaled_height,
                )

                before_contents = set(new_page.get_contents())
                before_xobjs = {x[0] for x in new_page.get_xobjects()}

                new_page.show_pdf_page(
                    target_rect,
                    content_doc,
                    page_num,
                    clip=clip_rect,
                )

                new_content_xrefs = [
                    xref for xref in new_page.get_contents() if xref not in before_contents
                ]
                new_top_xobj_xrefs = [
                    x[0]
                    for x in new_page.get_xobjects()
                    if x[0] not in before_xobjs and x[2] == 0
                ]
                _apply_isolated_multiply_overlay(
                    output_doc,
                    new_page,
                    gs_xref,
                    new_content_xrefs,
                    new_top_xobj_xrefs,
                )

                page_number_text = f"{page_num + 1} / {len(content_doc)}"
                text_point = fitz.Point(
                    letterhead_width - 60,
                    letterhead_height - 20,
                )
                new_page.insert_text(
                    text_point,
                    page_number_text,
                    fontsize=10,
                    color=(0, 0, 0),
                    fontname="helv",
                )

            output_bytes = output_doc.tobytes(
                garbage=4,
                deflate=True,
            )
            return output_bytes
        finally:
            if content_doc is not None:
                content_doc.close()
            if letterhead_doc is not None:
                letterhead_doc.close()
            if output_doc is not None:
                output_doc.close()

    @staticmethod
    async def combine_pdfs(pdf_files_bytes: List[bytes]) -> bytes:
        """
        Combine multiple PDFs into one.
        """
        output_doc = None
        try:
            output_doc = fitz.open()

            for pdf_bytes in pdf_files_bytes:
                pdf_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
                try:
                    output_doc.insert_pdf(pdf_doc)
                finally:
                    pdf_doc.close()

            output_bytes = output_doc.tobytes(
                garbage=4,
                deflate=True,
            )
            return output_bytes
        finally:
            if output_doc is not None:
                output_doc.close()

    @staticmethod
    async def optimize_pdf(
        pdf_bytes: bytes,
        quality: int = 80,
    ) -> bytes:
        """
        Optimize PDF by aggressively compressing and downscaling images.
        """
        doc = None
        try:
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            MAX_IMAGE_DIM = 1920

            for page_num in range(len(doc)):
                page = doc[page_num]
                image_list = page.get_images(full=True)

                for img in image_list:
                    xref = img[0]

                    try:
                        base_image = doc.extract_image(xref)
                        image_bytes = base_image["image"]

                        pil_image = Image.open(io.BytesIO(image_bytes))
                        original_width, original_height = pil_image.size

                        if max(original_width, original_height) > MAX_IMAGE_DIM:
                            if original_width > original_height:
                                new_width = MAX_IMAGE_DIM
                                new_height = int(original_height * (MAX_IMAGE_DIM / original_width))
                            else:
                                new_height = MAX_IMAGE_DIM
                                new_width = int(original_width * (MAX_IMAGE_DIM / original_height))

                            pil_image = pil_image.resize((new_width, new_height), Image.Resampling.LANCZOS)

                        if pil_image.mode not in ("RGB", "L"):
                            if pil_image.mode == "RGBA":
                                background = Image.new("RGB", pil_image.size, (255, 255, 255))
                                background.paste(pil_image, mask=pil_image.split()[3])
                                pil_image = background
                            else:
                                pil_image = pil_image.convert("RGB")

                        output = io.BytesIO()
                        pil_image.save(
                            output,
                            format="JPEG",
                            quality=quality,
                            optimize=True,
                            progressive=True,
                        )
                        compressed_bytes = output.getvalue()

                        if len(compressed_bytes) < len(image_bytes):
                            rects = page.get_image_rects(xref)
                            img_rect = rects[0] if rects else None

                            if img_rect:
                                page.delete_image(xref)
                                page.insert_image(
                                    img_rect,
                                    stream=compressed_bytes,
                                )

                    except Exception as e:
                        print(f"Could not compress image {xref}: {e}")
                        continue

            output_bytes = doc.tobytes(
                garbage=4,
                deflate=True,
                clean=True,
                deflate_images=True,
                deflate_fonts=True,
            )
            return output_bytes
        finally:
            if doc is not None:
                doc.close()
