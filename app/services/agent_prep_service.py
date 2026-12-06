"""
Agent Prep Service - "Preparar PDF para agentes"

Processa um PDF inteiro em uma única operação usando PyMuPDF + Pillow (+ OCR
local opcional em português), produzindo uma cópia de consulta reutilizável:
- PDF original preservado intacto (source.pdf)
- Índice pesquisável completo (index.json) distinguindo página do PDF vs impressa
- Texto em Markdown dividido em blocos por página (document.md e pages/page_XXX.md)
- Representação visual legível de todas as páginas (pages/page_XXX.png)
- Recortes em alta resolução de figuras, diagramas, fórmulas e tabelas (assets/)
- Tabelas estruturadas em HTML (com rowspan/colspan) e CSV (cabeçalhos compostos)
  quando a reconstrução for segura, ou alerta explícito de conferência visual
- Pacote ZIP para arquivamento (package.zip) + acesso individual a cada arquivo
"""

from __future__ import annotations

import csv
import gc
import html
import io
import json
import math
import os
import re
import shutil
import tempfile
import threading
import time
import unicodedata
import uuid
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import fitz  # PyMuPDF
from PIL import Image

from app.database import get_agent_packages_dir
from app.services.ocr_service import OCRService, OCRStatus


# ==============================================================================
# Configurações e Constantes
# ==============================================================================

JOB_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{8,64}$")

CAPTION_FIGURE_RE = re.compile(
    r"^(?:Figura|Fig\.?|Esquema|Diagrama|Circuito|Gr[áa]fico|Curva|[ÁA]baco)\s+[A-Za-z0-9][A-Za-z0-9.\-]*",
    re.IGNORECASE,
)
CAPTION_TABLE_RE = re.compile(
    r"^(?:Tabela|Quadro)\s+[A-Za-z0-9][A-Za-z0-9.\-]*",
    re.IGNORECASE,
)
HEADING_NUMBERED_RE = re.compile(
    r"^(?:(?:\d+(?:\.\d+){1,5}\s+[A-Za-zÀ-ÿ])|(?:Anexo\s+[A-Z]\b)|(?:Cap[íi]tulo\s+\d+\b)|(?:Se[çc][ãa]o\s+\d+\b))",
    re.IGNORECASE,
)
ROMAN_RE = re.compile(r"^(?=[ivxlcdm]+$)m{0,3}(cm|cd|d?c{0,3})(xc|xl|l?x{0,3})(ix|iv|v?i{0,3})$", re.IGNORECASE)
EXPLICIT_PAGE_RE = re.compile(
    r"(?:p[áa]gina|p[áa]g\.?|page|p\.)\s*([ivxlcdm]+|\d{1,4})(?:\s*(?:/|de|of)\s*\d{1,4})?\b",
    re.IGNORECASE,
)
FRACTION_PAGE_RE = re.compile(r"^(\d{1,4})\s*/\s*(\d{1,4})$")
ARABIC_ISOLATED_RE = re.compile(r"^[-–—]?\s*(\d{1,4})\s*[-–—]?$")

# Símbolos que indicam fórmula técnica/matemática
MATH_FORMULA_RE = re.compile(r"[≤≥±≠≈∞√∫∑∏∆Ωµ]|(?:[A-Za-z][A-Za-z0-9_]{0,3}\s*[=≤≥<>]\s*[^\s]{2,})")

# Faixa de caracteres de substituição em contextos técnicos (vs copyright/bullets comuns)
COPYRIGHT_NOISE_RE = re.compile(r"©\s*ABNT|Todos os direitos reservados", re.IGNORECASE)


def get_page_render_dpi() -> int:
    return max(96, min(300, int(os.getenv("AGENT_PREP_PAGE_DPI", "150"))))


def get_crop_render_dpi() -> int:
    return max(150, min(350, int(os.getenv("AGENT_PREP_CROP_DPI", "250"))))


def get_ocr_render_dpi() -> int:
    return max(150, min(350, int(os.getenv("AGENT_PREP_OCR_DPI", "220"))))


# ==============================================================================
# Utilitários de Texto, Numeração e Segurança de Arquivos
# ==============================================================================


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: Path, payload: dict) -> None:
    """Grava arquivo JSON atomicamente no mesmo diretório para leitura segura durante polling."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.stem}_",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            json.dump(payload, tmp, ensure_ascii=False, indent=2)
            tmp.flush()
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _sanitize_filename(filename: str) -> str:
    base = Path(filename or "documento.pdf").name
    # Remove apenas caracteres de controle e caracteres inválidos em sistemas de arquivos, preservando acentos
    cleaned = re.sub(r'[\x00-\x1f<>:"/\\|?*]+', "_", base).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        cleaned = "documento.pdf"
    if not cleaned.lower().endswith(".pdf"):
        cleaned += ".pdf"
    return cleaned[:160]


def _normalize_search_text(text: str) -> str:
    """Remove acentos e normaliza espaços para busca insensível a acentuação/caixa."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", stripped).strip().lower()


def _roman_to_int(value: str) -> Optional[int]:
    s = (value or "").strip().lower()
    if not s or not ROMAN_RE.match(s):
        return None
    mapping = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
    total = 0
    prev = 0
    for ch in reversed(s):
        cur = mapping[ch]
        if cur < prev:
            total -= cur
        else:
            total += cur
            prev = cur
    return total if 1 <= total <= 200 else None


def _clean_extracted_line(text: str) -> str:
    """Limpa espaços redundantes preservando símbolos, unidades e acentos."""
    if not text:
        return ""
    # Normaliza apenas espaços horizontais múltiplos; mantém símbolos Unicode
    text = text.replace("\xa0", " ").replace("\u200b", "")
    text = re.sub(r"[ \t]+", " ", text).strip()
    return text


def _reconstruct_line_text_with_superscripts(line_dict: dict) -> str:
    """
    Reconstrói o texto de uma linha a partir dos spans do PyMuPDF,
    preservando símbolos, acentos e unidades com sobrescritos simples (ex.: mm²).
    """
    spans = line_dict.get("spans") or []
    if not spans:
        return ""

    sup_map = {"0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴", "5": "⁵", "6": "⁶", "7": "⁷", "8": "⁸", "9": "⁹"}
    parts: List[str] = []
    prev_span: Optional[dict] = None

    for sp in spans:
        raw = sp.get("text", "")
        if not raw:
            continue
        size = float(sp.get("size") or 0.0)
        bbox = sp.get("bbox") or (0.0, 0.0, 0.0, 0.0)

        if prev_span is not None:
            prev_size = float(prev_span.get("size") or 0.0)
            prev_bbox = prev_span.get("bbox") or (0.0, 0.0, 0.0, 0.0)
            prev_text = (prev_span.get("text") or "").rstrip()
            token = raw.strip()
            # Detecta sobrescrito numérico de unidade (ex.: mm + 2 -> mm²)
            if (
                token in sup_map
                and size > 0
                and prev_size > 0
                and size <= prev_size * 0.82
                and bbox[1] < prev_bbox[1] + (prev_bbox[3] - prev_bbox[1]) * 0.25
                and prev_text.endswith(("mm", "cm", "m", "dm", "km", "10"))
            ):
                if parts and parts[-1].endswith(" "):
                    parts[-1] = parts[-1].rstrip()
                parts.append(sup_map[token])
                prev_span = sp
                continue

        parts.append(raw)
        prev_span = sp

    return _clean_extracted_line("".join(parts))


def _deduplicate_ocr_against_native(ocr_text: str, native_text: str) -> str:
    """
    Em páginas mistas, remove do texto OCR linhas que já constam no texto nativo,
    evitando duplicação e preservando rótulos exclusivos de imagens/diagramas.
    """
    if not ocr_text:
        return ""
    if not native_text:
        return ocr_text.strip()

    native_norm = _normalize_search_text(native_text)
    native_lines = {
        _normalize_search_text(line)
        for line in native_text.splitlines()
        if len(_normalize_search_text(line)) >= 4
    }

    kept_lines: List[str] = []
    seen_ocr: Set[str] = set()
    for raw_line in ocr_text.splitlines():
        line = _clean_extracted_line(raw_line)
        if not line:
            continue
        norm = _normalize_search_text(line)
        if not norm:
            continue
        # Mantém rótulos curtos técnicos (ex.: L1, L2, PE, PEN, N, Z, V, A) mesmo que letras apareçam no texto
        if len(norm) >= 12 and (norm in native_lines or norm in native_norm):
            continue
        if norm in seen_ocr:
            continue
        seen_ocr.add(norm)
        kept_lines.append(line)

    return "\n".join(kept_lines).strip()


def _is_meaningful_replacement_char(line: str) -> bool:
    """
    Distingue '\ufffd' em contextos técnicos/fórmulas de '\ufffd' usados apenas
    como travessão de copyright ou marcador de lista de fontes legadas.
    """
    if "\ufffd" not in line:
        return False
    if COPYRIGHT_NOISE_RE.search(line):
        return False
    stripped = line.strip()
    # Marcador de lista isolado ("\ufffd") ou no início de item textual ("\ufffd para a segurança...")
    if stripped == "\ufffd":
        return False
    if stripped.startswith("\ufffd") and stripped.count("\ufffd") == 1:
        rest = stripped[1:].lstrip()
        if not rest:
            return False
        if not re.match(r"^[0-9(\[=<>≤≥±]", rest) and not MATH_FORMULA_RE.search(rest):
            return False
    return True


def _sanitize_display_text_line(line: str) -> str:
    """Limpa artefatos triviais de bullet/travessão corrompido preservando '\ufffd' técnicos."""
    if "\ufffd" not in line:
        return line
    if COPYRIGHT_NOISE_RE.search(line):
        return line.replace("\ufffd", "—")
    stripped = line.strip()
    if stripped == "\ufffd":
        return "•"
    if stripped.startswith("\ufffd") and stripped.count("\ufffd") == 1:
        rest = stripped[1:].lstrip()
        if rest and not re.match(r"^[0-9(\[=<>≤≥±]", rest) and not MATH_FORMULA_RE.search(rest):
            return f"• {rest}"
    return line


# ==============================================================================
# Passada 0: Preflight Global (Fundos Decorativos, Ruído Repetido e Numeração)
# ==============================================================================


def _extract_page_number_candidates(page: fitz.Page, table_bboxes: Optional[List[fitz.Rect]] = None) -> List[dict]:
    """
    Extrai candidatos de numeração impressa das bandas de cabeçalho e rodapé de uma página.
    Evita confundir anos de copyright, datas, números de norma e células de tabela.
    """
    rect = page.rect
    h = rect.height
    w = rect.width
    if h <= 0 or w <= 0:
        return []

    candidates: List[dict] = []
    seen: Set[Tuple[str, str]] = set()
    page_dict = page.get_text("dict")
    table_bboxes = table_bboxes or []

    for block in page_dict.get("blocks", []):
        if block.get("type") != 0:
            continue
        b_rect = fitz.Rect(block["bbox"])

        # Ignora texto vertical rotacionado na margem lateral (ex.: carimbo de licença)
        if b_rect.height > b_rect.width * 3.5 and (b_rect.x1 < w * 0.08 or b_rect.x0 > w * 0.92):
            continue

        for line in block.get("lines", []):
            l_rect = fitz.Rect(line["bbox"])
            in_top = l_rect.y1 <= h * 0.115
            in_bot = l_rect.y0 >= h * 0.885
            if not (in_top or in_bot):
                continue

            # Descarta linhas dentro de tabelas conhecidas
            if any(l_rect.intersects(tb) for tb in table_bboxes):
                continue

            band = "top" if in_top else "bottom"
            extreme_margin = (l_rect.y1 <= h * 0.085) or (l_rect.y0 >= h * 0.915)
            line_text = _reconstruct_line_text_with_superscripts(line)
            if not line_text:
                continue

            # 1) Padrão explícito ("Página 15", "Pág. 15", "Page iv")
            exp_match = EXPLICIT_PAGE_RE.search(line_text)
            if exp_match:
                val = exp_match.group(1).strip()
                if val.isdigit():
                    num = int(val)
                    if 1 <= num <= 9999:
                        key = ("arabic", str(num))
                        if key not in seen:
                            seen.add(key)
                            candidates.append(
                                {
                                    "raw": str(num),
                                    "kind": "arabic",
                                    "value": num,
                                    "band": band,
                                    "explicit": True,
                                    "extreme_margin": extreme_margin,
                                }
                            )
                else:
                    rval = _roman_to_int(val)
                    if rval is not None:
                        key = ("roman", val.lower())
                        if key not in seen:
                            seen.add(key)
                            candidates.append(
                                {
                                    "raw": val.lower(),
                                    "kind": "roman",
                                    "value": rval,
                                    "band": band,
                                    "explicit": True,
                                    "extreme_margin": extreme_margin,
                                }
                            )
                continue

            # 2) Padrão "15 / 209"
            frac_match = FRACTION_PAGE_RE.match(line_text)
            if frac_match:
                num = int(frac_match.group(1))
                den = int(frac_match.group(2))
                if 1 <= num <= den <= 9999:
                    key = ("arabic", str(num))
                    if key not in seen:
                        seen.add(key)
                        candidates.append(
                            {
                                "raw": str(num),
                                "kind": "arabic",
                                "value": num,
                                "band": band,
                                "explicit": True,
                                "extreme_margin": extreme_margin,
                            }
                        )
                continue

            # 3) Linha inteira sendo número isolado arábico ou romano
            m_arabic = ARABIC_ISOLATED_RE.match(line_text)
            if m_arabic:
                num = int(m_arabic.group(1))
                if 1 <= num <= 9999 and not (1900 <= num <= 2100 and not extreme_margin):
                    key = ("arabic", str(num))
                    if key not in seen:
                        seen.add(key)
                        candidates.append(
                            {
                                "raw": str(num),
                                "kind": "arabic",
                                "value": num,
                                "band": band,
                                "explicit": False,
                                "extreme_margin": extreme_margin,
                            }
                        )
                continue

            if len(line_text) <= 8 and ROMAN_RE.match(line_text.strip()):
                rval = _roman_to_int(line_text.strip())
                if rval is not None and rval <= 60:
                    raw_r = line_text.strip().lower()
                    key = ("roman", raw_r)
                    if key not in seen:
                        seen.add(key)
                        candidates.append(
                            {
                                "raw": raw_r,
                                "kind": "roman",
                                "value": rval,
                                "band": band,
                                "explicit": False,
                                "extreme_margin": extreme_margin,
                            }
                        )
                continue

            # 4) Caso onde o número está em um span separado na mesma linha de rodapé/cabeçalho
            # (ex.: "© ABNT 2004 — Todos os direitos reservados   15" ou "206   © ABNT 2004...")
            if extreme_margin:
                for sp in line.get("spans", []):
                    tok = _clean_extracted_line(sp.get("text", ""))
                    if not tok:
                        continue
                    sp_rect = fitz.Rect(sp["bbox"])
                    # Em rodapé/cabeçalho misto, o número de página costuma ficar nas bordas ou isolado no span
                    if ARABIC_ISOLATED_RE.match(tok):
                        num = int(ARABIC_ISOLATED_RE.match(tok).group(1))
                        # Evita anos como 2004 dentro de "© ABNT 2004"
                        if 1900 <= num <= 2100 and COPYRIGHT_NOISE_RE.search(line_text):
                            continue
                        if 1 <= num <= 9999 and (
                            sp_rect.x0 < w * 0.25 or sp_rect.x1 > w * 0.75 or COPYRIGHT_NOISE_RE.search(line_text)
                        ):
                            key = ("arabic", str(num))
                            if key not in seen:
                                seen.add(key)
                                candidates.append(
                                    {
                                        "raw": str(num),
                                        "kind": "arabic",
                                        "value": num,
                                        "band": band,
                                        "explicit": False,
                                        "extreme_margin": True,
                                    }
                                )
                    elif len(tok) <= 6 and ROMAN_RE.match(tok):
                        rval = _roman_to_int(tok)
                        if rval is not None and rval <= 60 and (sp_rect.x0 < w * 0.25 or sp_rect.x1 > w * 0.75):
                            key = ("roman", tok.lower())
                            if key not in seen:
                                seen.add(key)
                                candidates.append(
                                    {
                                        "raw": tok.lower(),
                                        "kind": "roman",
                                        "value": rval,
                                        "band": band,
                                        "explicit": False,
                                        "extreme_margin": True,
                                    }
                                )

    return candidates


def _resolve_printed_page_numbers(
    doc: fitz.Document,
    candidates_by_page: Dict[int, List[dict]],
) -> Dict[int, dict]:
    """
    Resolve a numeração impressa de cada página (1-based) usando:
    1. PageLabels embutidos no PDF (quando explicitamente definidos)
    2. Validação de consistência sequencial (pdf_page - printed_value = constante)
    3. Regras conservadoras para ambiguidade (se ambíguo -> printed_page=None)
    """
    total_pages = len(doc)
    resolved: Dict[int, dict] = {}

    # 1. Verifica se o PDF possui PageLabels explícitos e não triviais
    has_pdf_labels = bool(doc.get_page_labels())
    if has_pdf_labels:
        for pno in range(1, total_pages + 1):
            label = (doc[pno - 1].get_label() or "").strip()
            if label:
                resolved[pno] = {
                    "printed_page": label,
                    "status": "identified",
                    "confidence": "high",
                    "source": "pdf_page_label",
                }
        if len(resolved) >= max(1, int(total_pages * 0.5)):
            for pno in range(1, total_pages + 1):
                if pno not in resolved:
                    resolved[pno] = {
                        "printed_page": None,
                        "status": "unknown",
                        "confidence": "none",
                        "source": None,
                    }
            return resolved
        resolved.clear()

    # 2. Calcula frequência de offsets (kind, pdf_page - value) ao longo do documento
    offset_counts: Counter[Tuple[str, int]] = Counter()
    for pno, cands in candidates_by_page.items():
        per_page_offsets: Set[Tuple[str, int]] = set()
        for c in cands:
            per_page_offsets.add((c["kind"], pno - c["value"]))
        for off in per_page_offsets:
            offset_counts[off] += 1

    # Offsets válidos de sequência precisam aparecer em ao menos 2 páginas
    # (ou >= 1 se o documento tiver apenas 1 página)
    min_seq_support = 1 if total_pages == 1 else 2
    valid_offsets = {off for off, count in offset_counts.items() if count >= min_seq_support}

    for pno in range(1, total_pages + 1):
        cands = candidates_by_page.get(pno) or []
        if not cands:
            resolved[pno] = {
                "printed_page": None,
                "status": "unknown",
                "confidence": "none",
                "source": None,
            }
            continue

        # Pontua cada candidato combinando suporte de sequência global + vizinhos + margem + explicitude
        scored: List[Tuple[float, dict]] = []
        for c in cands:
            off = (c["kind"], pno - c["value"])
            seq_support = offset_counts[off]
            score = 0.0

            if off in valid_offsets:
                score += 10.0 + min(seq_support, 50) * 0.5

            # Checa continuidade imediata com página anterior/posterior
            for delta in (-1, 1):
                neighbor_cands = candidates_by_page.get(pno + delta) or []
                if any(nc["kind"] == c["kind"] and nc["value"] == c["value"] + delta for nc in neighbor_cands):
                    score += 8.0

            if c.get("explicit"):
                score += 6.0
            if c.get("extreme_margin"):
                score += 2.0

            scored.append((score, c))

        scored.sort(key=lambda item: item[0], reverse=True)
        best_score, best = scored[0]

        # Verifica ambiguidade: dois candidatos diferentes com pontuação competitiva
        if len(scored) > 1:
            second_score, second = scored[1]
            if best["raw"] != second["raw"] and (best_score - second_score) < 3.5:
                resolved[pno] = {
                    "printed_page": None,
                    "status": "ambiguous",
                    "confidence": "low",
                    "source": "margin_conflict",
                    "candidates": [c["raw"] for _, c in scored[:4]],
                }
                continue

        # Aceita se tiver suporte sequencial ou explicitude ou único candidato claro em doc pequeno
        best_off = (best["kind"], pno - best["value"])
        if best_off in valid_offsets and offset_counts[best_off] >= 2:
            resolved[pno] = {
                "printed_page": best["raw"],
                "status": "identified",
                "confidence": "high",
                "source": f"margin_{best['band']}_sequence",
            }
        elif best.get("explicit"):
            resolved[pno] = {
                "printed_page": best["raw"],
                "status": "identified",
                "confidence": "high",
                "source": f"explicit_{best['band']}",
            }
        elif total_pages <= 3 and len(cands) == 1 and best.get("extreme_margin"):
            resolved[pno] = {
                "printed_page": best["raw"],
                "status": "identified",
                "confidence": "medium",
                "source": f"margin_{best['band']}_single",
            }
        else:
            # Sem suporte sequencial em documento multipágina -> trata como desconhecida para evitar falsos positivos
            resolved[pno] = {
                "printed_page": None,
                "status": "unknown",
                "confidence": "none",
                "source": None,
            }

    return resolved


def _preflight_document(doc: fitz.Document) -> dict:
    """
    Passada leve em todas as páginas para identificar:
    - xrefs de imagens de fundo/decorativas repetidas em várias páginas
    - textos rotacionados/repetidos de marca d'água de margem
    - mapa de numeração impressa por página
    """
    total_pages = len(doc)
    xref_page_counts: Counter[int] = Counter()
    xref_pages_with_text: Counter[int] = Counter()
    xref_avg_coverage: Dict[int, List[float]] = {}
    margin_rotated_lines: Counter[str] = Counter()
    candidates_by_page: Dict[int, List[dict]] = {}

    for idx in range(total_pages):
        pno = idx + 1
        page = doc[idx]
        p_area = max(1.0, page.rect.width * page.rect.height)
        page_native_chars = len(re.sub(r"\s+", "", page.get_text("text") or ""))
        has_native_text = page_native_chars >= 30
        seen_xrefs: Set[int] = set()

        for img in page.get_images(full=True):
            xref = int(img[0])
            if xref not in seen_xrefs:
                xref_page_counts[xref] += 1
                if has_native_text:
                    xref_pages_with_text[xref] += 1
                seen_xrefs.add(xref)
            rects = page.get_image_rects(xref)
            for r in rects:
                cov = (r.width * r.height) / p_area
                xref_avg_coverage.setdefault(xref, []).append(cov)

        # Coleta texto vertical de margem para identificar carimbo de licença repetido
        seen_rot: Set[str] = set()
        for b in page.get_text("blocks"):
            if b[6] != 0:
                continue
            bx0, by0, bx1, by1 = b[:4]
            bw = bx1 - bx0
            bh = by1 - by0
            if bh > bw * 3.5 and (bx1 < page.rect.width * 0.08 or bx0 > page.rect.width * 0.92):
                txt = _clean_extracted_line(b[4].replace("\n", " "))
                if len(txt) >= 15 and txt not in seen_rot:
                    margin_rotated_lines[txt] += 1
                    seen_rot.add(txt)

        candidates_by_page[pno] = _extract_page_number_candidates(page)

    # Identifica xrefs decorativos/fundo repetidos (apenas quando presentes majoritariamente em páginas com texto nativo,
    # evitando classificar páginas escaneadas sem camada de texto como fundo decorativo)
    bg_xrefs: Set[int] = set()
    repeat_threshold = max(3, math.ceil(total_pages * 0.15)) if total_pages >= 3 else 999999
    for xref, count in xref_page_counts.items():
        covs = xref_avg_coverage.get(xref) or [0.0]
        avg_cov = sum(covs) / len(covs)
        text_ratio = xref_pages_with_text[xref] / max(1, count)
        if text_ratio < 0.5:
            continue
        if count >= repeat_threshold:
            bg_xrefs.add(xref)
        elif total_pages >= 2 and count == total_pages and avg_cov >= 0.70:
            bg_xrefs.add(xref)

    # Identifica textos repetidos de carimbo vertical/licença
    repeated_rotated_threshold = max(3, math.ceil(total_pages * 0.30)) if total_pages >= 3 else 999999
    repeated_rotated_texts = {
        txt for txt, cnt in margin_rotated_lines.items() if cnt >= repeated_rotated_threshold
    }

    printed_pages = _resolve_printed_page_numbers(doc, candidates_by_page)

    return {
        "total_pages": total_pages,
        "background_xrefs": bg_xrefs,
        "xref_page_counts": dict(xref_page_counts),
        "repeated_rotated_texts": repeated_rotated_texts,
        "printed_pages": printed_pages,
    }


# ==============================================================================
# Reconstrução Geométrica de Tabelas (HTML com rowspan/colspan + CSV composto)
# ==============================================================================


def _cluster_coords(values: List[float], tol: float = 3.5) -> List[float]:
    if not values:
        return []
    ordered = sorted(values)
    clusters: List[List[float]] = [[ordered[0]]]
    for v in ordered[1:]:
        if abs(v - clusters[-1][-1]) <= tol:
            clusters[-1].append(v)
        else:
            clusters.append([v])
    return [sum(c) / len(c) for c in clusters]


def _nearest_index(edges: List[float], val: float) -> int:
    best_i = 0
    best_d = abs(edges[0] - val)
    for i, e in enumerate(edges[1:], start=1):
        d = abs(e - val)
        if d < best_d:
            best_d = d
            best_i = i
    return best_i


def _extract_cell_text(page: fitz.Page, cell_bbox: Tuple[float, float, float, float]) -> str:
    """Extrai texto limpo de uma célula específica preservando sobrescritos como mm²."""
    clip = fitz.Rect(cell_bbox)
    # Pequena contração para evitar capturar texto encostado na borda vizinha
    if clip.width > 4 and clip.height > 4:
        clip = fitz.Rect(clip.x0 + 0.6, clip.y0 + 0.5, clip.x1 - 0.6, clip.y1 - 0.5)
    d = page.get_text("dict", clip=clip)
    lines_out: List[str] = []
    for block in d.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            txt = _reconstruct_line_text_with_superscripts(line)
            if txt:
                lines_out.append(txt)
    joined = " ".join(lines_out)
    # Junta unidades que quebraram em linha (ex.: "mm 2" -> "mm²")
    joined = re.sub(r"\b(mm|cm|dm|m)\s+2\b", r"\1²", joined)
    joined = re.sub(r"\b(mm|cm|dm|m)\s+3\b", r"\1³", joined)
    return _clean_extracted_line(joined)


def _is_numeric_or_value_row(cells: List[dict], n_cols: int) -> bool:
    """Heurística para distinguir linhas de dados de linhas de cabeçalho."""
    if not cells:
        return False
    # Linha com 1 única célula cobrindo toda a largura (ex.: "Cobre", "Alumínio") -> seção de dados, não cabeçalho
    if len(cells) == 1 and cells[0]["colspan"] >= max(2, n_cols - 1):
        txt = cells[0]["text"].strip().lower()
        if txt in ("cobre", "alumínio", "aluminio", "copper", "aluminum"):
            return True
    non_empty = [c["text"].strip() for c in cells if c["text"].strip()]
    if len(non_empty) < 2:
        return False
    # Ignora linha de numeração de colunas "(1)", "(2)", "(3)"...
    if all(re.match(r"^\(\d+\)$", t) for t in non_empty):
        return False
    # Ignora linha de número de condutores carregados "2, 3, 2, 3..." (curta repetitiva no cabeçalho)
    if len(cells) == n_cols - 1 and set(non_empty).issubset({"2", "3", "1", "4"}):
        return False
    numeric_like = sum(
        1 for t in non_empty if re.match(r"^[<>≤≥±]?\s*\d[\d\s.,/]*(\s*[%A-Za-z°²³Ωµ]+)?$", t)
    )
    return numeric_like >= max(2, int(len(non_empty) * 0.6))


def _reconstruct_table_structure(page: fitz.Page, table_obj: Any) -> dict:
    """
    Reconstrói a grade 2D fiel de uma tabela detectada pelo PyMuPDF usando
    as bounding boxes reais de cada célula, preservando rowspan e colspan.
    """
    xs: List[float] = []
    ys: List[float] = []
    raw_cells: List[Tuple[float, float, float, float]] = []

    for row in table_obj.rows:
        for cell in row.cells:
            if cell is None:
                continue
            x0, y0, x1, y1 = float(cell[0]), float(cell[1]), float(cell[2]), float(cell[3])
            if x1 - x0 < 1.0 or y1 - y0 < 1.0:
                continue
            xs.extend([x0, x1])
            ys.extend([y0, y1])
            raw_cells.append((x0, y0, x1, y1))

    col_edges = _cluster_coords(xs, tol=3.5)
    row_edges = _cluster_coords(ys, tol=3.0)
    n_cols = max(0, len(col_edges) - 1)
    n_rows = max(0, len(row_edges) - 1)

    if n_cols < 2 or n_rows < 2:
        return {
            "ok": False,
            "n_rows": n_rows,
            "n_cols": n_cols,
            "confidence": "low",
            "needs_visual_review": True,
            "review_reasons": ["Estrutura tabular insuficiente (<2 linhas ou <2 colunas) após reconstrução geométrica."],
        }

    # Monta células posicionadas na grade (r0, c0, rowspan, colspan)
    occupied: List[List[bool]] = [[False] * n_cols for _ in range(n_rows)]
    grid_rows: List[List[dict]] = [[] for _ in range(n_rows)]
    # Mapa de cada posição (r, c) para o texto da célula que a cobre
    expanded_grid: List[List[str]] = [[""] * n_cols for _ in range(n_rows)]

    # Deduplica células quase idênticas
    seen_rects: Set[Tuple[int, int, int, int]] = set()
    extracted_char_count = 0
    has_replacement_chars = False
    cell_count = 0
    empty_cells = 0

    for x0, y0, x1, y1 in raw_cells:
        c0 = _nearest_index(col_edges, x0)
        c1 = _nearest_index(col_edges, x1)
        r0 = _nearest_index(row_edges, y0)
        r1 = _nearest_index(row_edges, y1)

        # Descarta micro-células/filetes degenerados colapsados na mesma borda (ou além da última borda)
        if c0 >= n_cols or r0 >= n_rows or c1 <= c0 or r1 <= r0:
            continue

        c0 = max(0, min(c0, n_cols - 1))
        r0 = max(0, min(r0, n_rows - 1))
        c1 = max(c0 + 1, min(c1, n_cols))
        r1 = max(r0 + 1, min(r1, n_rows))
        key = (r0, c0, r1, c1)
        if key in seen_rects:
            continue
        seen_rects.add(key)

        if occupied[r0][c0]:
            continue

        txt = _extract_cell_text(page, (x0, y0, x1, y1))
        if _is_meaningful_replacement_char(txt):
            has_replacement_chars = True
        extracted_char_count += len(txt)
        cell_count += 1
        if not txt:
            empty_cells += 1

        rowspan = r1 - r0
        colspan = c1 - c0
        cell_info = {
            "row": r0,
            "col": c0,
            "rowspan": rowspan,
            "colspan": colspan,
            "text": txt,
        }
        grid_rows[r0].append(cell_info)
        for rr in range(r0, r1):
            for cc in range(c0, c1):
                occupied[rr][cc] = True
                expanded_grid[rr][cc] = txt

    # Preenche lacunas não cobertas (se alguma célula não tiver borda fechada)
    for r in range(n_rows):
        for c in range(n_cols):
            if not occupied[r][c]:
                cell_rect = (col_edges[c], row_edges[r], col_edges[c + 1], row_edges[r + 1])
                txt = _extract_cell_text(page, cell_rect)
                if _is_meaningful_replacement_char(txt):
                    has_replacement_chars = True
                extracted_char_count += len(txt)
                cell_count += 1
                if not txt:
                    empty_cells += 1
                grid_rows[r].append(
                    {
                        "row": r,
                        "col": c,
                        "rowspan": 1,
                        "colspan": 1,
                        "text": txt,
                    }
                )
                occupied[r][c] = True
                expanded_grid[r][c] = txt
        grid_rows[r].sort(key=lambda item: item["col"])

    # Detecta quantas linhas iniciais pertencem ao cabeçalho
    header_rows_count = 1
    for r in range(min(n_rows - 1, 8)):
        if r > 0 and _is_numeric_or_value_row(grid_rows[r], n_cols):
            header_rows_count = r
            break
        # Se a linha contém "(1)", "(2)"... ela é a última linha do cabeçalho
        non_empty = [c["text"].strip() for c in grid_rows[r] if c["text"].strip()]
        if non_empty and all(re.match(r"^\(\d+\)$", t) for t in non_empty):
            header_rows_count = r + 1
            break
        header_rows_count = r + 1
    if header_rows_count >= n_rows:
        header_rows_count = 1

    # Avalia cobertura de texto da tabela em relação ao texto nativo dentro do bbox
    tb_rect = fitz.Rect(table_obj.bbox)
    native_in_bbox = _clean_extracted_line(page.get_text("text", clip=tb_rect))
    native_alnum = len(re.sub(r"\s+", "", native_in_bbox))
    extracted_alnum = len(re.sub(r"\s+", "", "".join(c["text"] for row in grid_rows for c in row)))
    coverage_ratio = (extracted_alnum / native_alnum) if native_alnum > 0 else 0.0

    review_reasons: List[str] = []
    if native_alnum < 6:
        review_reasons.append("Tabela sem texto nativo suficiente (possível tabela em imagem/escaneada).")
    if native_alnum >= 20 and coverage_ratio < 0.65:
        review_reasons.append(
            f"Cobertura textual da grade ({coverage_ratio:.0%}) abaixo do limiar de segurança; conferir visualmente."
        )
    if has_replacement_chars:
        review_reasons.append(
            "Foram detectados símbolos/caracteres sem mapeamento Unicode () em células da tabela; conferir visualmente."
        )

    if native_alnum < 6 or (native_alnum >= 20 and coverage_ratio < 0.45):
        confidence = "low"
        needs_visual_review = True
    elif review_reasons:
        confidence = "medium"
        needs_visual_review = True
    else:
        confidence = "high"
        needs_visual_review = False

    return {
        "ok": confidence in ("high", "medium"),
        "n_rows": n_rows,
        "n_cols": n_cols,
        "header_rows_count": header_rows_count,
        "grid_rows": grid_rows,
        "expanded_grid": expanded_grid,
        "coverage_ratio": round(coverage_ratio, 3),
        "confidence": confidence,
        "needs_visual_review": needs_visual_review,
        "review_reasons": review_reasons,
    }


def _render_table_html(
    structure: dict,
    caption: Optional[str] = None,
    context_notes: Optional[List[str]] = None,
    pdf_page: int = 0,
    printed_page: Optional[str] = None,
) -> str:
    """Gera HTML semântico autocontido com rowspan/colspan fiéis."""
    grid_rows = structure["grid_rows"]
    header_rows_count = structure["header_rows_count"]
    printed_label = printed_page if printed_page else "desconhecida"
    title_text = caption or f"Tabela (Página PDF {pdf_page}, Página impressa {printed_label})"

    lines = [
        "<!DOCTYPE html>",
        '<html lang="pt-BR">',
        "<head>",
        '<meta charset="utf-8">',
        f"<title>{html.escape(title_text)}</title>",
        "<style>",
        "body { font-family: system-ui, -apple-system, sans-serif; margin: 16px; color: #111827; }",
        "table { border-collapse: collapse; width: 100%; font-size: 13px; }",
        "caption { text-align: left; font-weight: 700; margin-bottom: 8px; font-size: 15px; }",
        "th, td { border: 1px solid #9ca3af; padding: 5px 8px; text-align: center; vertical-align: middle; }",
        "thead th { background: #f3f4f6; font-weight: 700; }",
        "tr.group-row td { background: #fef3c7; font-weight: 700; text-align: left; }",
        ".meta { font-size: 12px; color: #4b5563; margin-bottom: 10px; }",
        "</style>",
        "</head>",
        "<body>",
        f'<div class="meta">Página PDF: {pdf_page} | Página impressa: {html.escape(printed_label)} | Confiança: {html.escape(structure["confidence"])}</div>',
    ]
    if context_notes:
        notes_html = "<br>".join(html.escape(n) for n in context_notes)
        lines.append(f'<div class="meta">{notes_html}</div>')

    lines.append("<table>")
    lines.append(f"  <caption>{html.escape(title_text)}</caption>")

    n_cols = structure["n_cols"]

    # THEAD
    lines.append("  <thead>")
    for r_idx in range(header_rows_count):
        row = grid_rows[r_idx]
        if not row or all(not c["text"].strip() for c in row):
            continue
        lines.append("    <tr>")
        for cell in row:
            attrs = []
            if cell["rowspan"] > 1:
                attrs.append(f'rowspan="{cell["rowspan"]}"')
            if cell["colspan"] > 1:
                attrs.append(f'colspan="{cell["colspan"]}"')
            attr_str = (" " + " ".join(attrs)) if attrs else ""
            lines.append(f"      <th{attr_str}>{html.escape(cell['text'])}</th>")
        lines.append("    </tr>")
    lines.append("  </thead>")

    # TBODY
    lines.append("  <tbody>")
    for r_idx in range(header_rows_count, len(grid_rows)):
        row = grid_rows[r_idx]
        if not row or all(not c["text"].strip() for c in row):
            continue
        is_group = len(row) == 1 and row[0]["colspan"] >= max(2, n_cols - 1)
        tr_cls = ' class="group-row"' if is_group else ""
        lines.append(f"    <tr{tr_cls}>")
        for cell in row:
            attrs = []
            if cell["rowspan"] > 1:
                attrs.append(f'rowspan="{cell["rowspan"]}"')
            if cell["colspan"] > 1:
                attrs.append(f'colspan="{cell["colspan"]}"')
            attr_str = (" " + " ".join(attrs)) if attrs else ""
            lines.append(f"      <td{attr_str}>{html.escape(cell['text'])}</td>")
        lines.append("    </tr>")
    lines.append("  </tbody>")
    lines.append("</table>")
    lines.append("</body>")
    lines.append("</html>")
    return "\n".join(lines) + "\n"


def _render_table_csv(structure: dict) -> str:
    """
    Exporta a tabela em CSV plano preservando a hierarquia completa dos cabeçalhos
    em cada coluna (ex.: 'Métodos de referência | A1 | 2 | (2)') e propagando
    eventuais linhas de grupo/seção (ex.: 'Cobre', 'Alumínio') como primeira coluna.
    """
    n_cols = structure["n_cols"]
    header_rows_count = structure["header_rows_count"]
    expanded = structure["expanded_grid"]
    grid_rows = structure["grid_rows"]

    # Monta cabeçalho composto por coluna removendo duplicatas adjacentes causadas por rowspan
    col_headers: List[str] = []
    for c in range(n_cols):
        parts: List[str] = []
        for r in range(header_rows_count):
            val = expanded[r][c].strip()
            if val and (not parts or parts[-1] != val):
                parts.append(val)
        col_headers.append(" | ".join(parts) if parts else f"Coluna {c + 1}")

    # Detecta se existem linhas de grupo (1 célula cobrindo toda a tabela no corpo)
    has_group_rows = False
    for r in range(header_rows_count, len(grid_rows)):
        row = grid_rows[r]
        if len(row) == 1 and row[0]["colspan"] >= max(2, n_cols - 1) and row[0]["text"].strip():
            has_group_rows = True
            break

    buf = io.StringIO()
    writer = csv.writer(buf)
    if has_group_rows:
        writer.writerow(["Grupo / Seção"] + col_headers)
    else:
        writer.writerow(col_headers)

    current_group = ""
    for r in range(header_rows_count, len(grid_rows)):
        row = grid_rows[r]
        if not row or all(not c["text"].strip() for c in row):
            continue
        if len(row) == 1 and row[0]["colspan"] >= max(2, n_cols - 1) and row[0]["text"].strip():
            current_group = row[0]["text"].strip()
            continue
        row_values = [expanded[r][c].strip() for c in range(n_cols)]
        if has_group_rows:
            writer.writerow([current_group] + row_values)
        else:
            writer.writerow(row_values)

    return buf.getvalue()


# ==============================================================================
# Detecção de Regiões Visuais, Legendas, Títulos e Fórmulas
# ==============================================================================


def _merge_nearby_rects(rects: List[fitz.Rect], gap: float = 10.0) -> List[fitz.Rect]:
    """Agrupa retângulos muito próximos que compõem uma mesma figura/diagrama."""
    if not rects:
        return []
    merged = [fitz.Rect(r) for r in rects]
    changed = True
    while changed:
        changed = False
        new_list: List[fitz.Rect] = []
        used = [False] * len(merged)
        for i in range(len(merged)):
            if used[i]:
                continue
            cur = fitz.Rect(merged[i])
            used[i] = True
            for j in range(i + 1, len(merged)):
                if used[j]:
                    continue
                expanded = fitz.Rect(cur.x0 - gap, cur.y0 - gap, cur.x1 + gap, cur.y1 + gap)
                if expanded.intersects(merged[j]):
                    cur.include_rect(merged[j])
                    used[j] = True
                    changed = True
            new_list.append(cur)
        merged = new_list
    return sorted(merged, key=lambda r: (round(r.y0, 1), round(r.x0, 1)))


def _extract_page_text_structure(
    page: fitz.Page,
    repeated_rotated_texts: Set[str],
) -> dict:
    """
    Extrai texto nativo estruturado da página, além de títulos (headings),
    legendas (captions), linhas de contexto e eventuais alertas de fórmulas incertas.
    """
    p_rect = page.rect
    w, h = p_rect.width, p_rect.height
    page_dict = page.get_text("dict")

    blocks_info: List[dict] = []
    all_font_sizes: List[float] = []

    for b in page_dict.get("blocks", []):
        if b.get("type") != 0:
            continue
        b_rect = fitz.Rect(b["bbox"])
        lines_text: List[str] = []
        block_sizes: List[float] = []
        block_bold = False
        has_uncertain_symbol = False

        # Verifica se é bloco vertical rotacionado na margem
        is_rotated_margin = (b_rect.height > b_rect.width * 3.5) and (
            b_rect.x1 < w * 0.08 or b_rect.x0 > w * 0.92
        )

        for line in b.get("lines", []):
            txt = _reconstruct_line_text_with_superscripts(line)
            if not txt:
                continue
            if _is_meaningful_replacement_char(txt):
                has_uncertain_symbol = True
            txt_clean = _sanitize_display_text_line(txt)
            lines_text.append(txt_clean)

            for sp in line.get("spans", []):
                sz = float(sp.get("size") or 0.0)
                if sz > 0:
                    block_sizes.append(sz)
                    all_font_sizes.append(sz)
                flags = int(sp.get("flags") or 0)
                font_name = (sp.get("font") or "").lower()
                if (flags & 16) or "bold" in font_name or "black" in font_name:
                    block_bold = True

        full_block_text = "\n".join(lines_text).strip()
        if not full_block_text:
            continue

        joined_one_line = _clean_extracted_line(full_block_text.replace("\n", " "))
        if is_rotated_margin and joined_one_line in repeated_rotated_texts:
            continue

        avg_size = (sum(block_sizes) / len(block_sizes)) if block_sizes else 0.0
        blocks_info.append(
            {
                "bbox": b_rect,
                "text": full_block_text,
                "one_line": joined_one_line,
                "avg_size": avg_size,
                "is_bold": block_bold,
                "has_uncertain_symbol": has_uncertain_symbol,
                "in_header_footer": (b_rect.y1 <= h * 0.085) or (b_rect.y0 >= h * 0.92),
            }
        )

    blocks_info.sort(key=lambda item: (round(item["bbox"].y0, 1), round(item["bbox"].x0, 1)))
    median_size = sorted(all_font_sizes)[len(all_font_sizes) // 2] if all_font_sizes else 10.0

    headings: List[str] = []
    captions: List[dict] = []
    formula_alerts: List[dict] = []
    body_blocks: List[str] = []

    for idx, blk in enumerate(blocks_info):
        txt = blk["text"]
        one_line = blk["one_line"]

        # Mantém no corpo de texto tudo que não for puramente ruído de copyright extremo
        if not (blk["in_header_footer"] and COPYRIGHT_NOISE_RE.search(one_line)):
            body_blocks.append(txt)

        if blk["in_header_footer"]:
            continue

        # Legendas de Figuras / Tabelas / Gráficos
        if CAPTION_FIGURE_RE.match(one_line):
            captions.append({"kind": "figure", "text": one_line, "bbox": blk["bbox"]})
        elif CAPTION_TABLE_RE.match(one_line):
            captions.append({"kind": "table", "text": one_line, "bbox": blk["bbox"]})

        # Títulos / Seções (descarta linhas puramente numéricas / linhas de tabela)
        has_letters = bool(re.search(r"[A-Za-zÀ-ÿ]{2,}", one_line))
        alpha_ratio = len(re.findall(r"[A-Za-zÀ-ÿ]", one_line)) / max(1, len(re.sub(r"\s+", "", one_line)))
        if (
            has_letters
            and alpha_ratio >= 0.35
            and len(one_line) <= 140
            and not CAPTION_FIGURE_RE.match(one_line)
            and not CAPTION_TABLE_RE.match(one_line)
        ):
            is_numbered_heading = bool(HEADING_NUMBERED_RE.match(one_line)) and (
                blk["is_bold"] or blk["avg_size"] >= median_size * 1.02 or len(one_line) <= 95
            )
            is_large_heading = blk["avg_size"] >= median_size * 1.25 and len(one_line) >= 3
            if (is_numbered_heading or is_large_heading) and one_line not in headings:
                headings.append(one_line)

        # Alerta de fórmula/símbolo técnico incerto
        if blk["has_uncertain_symbol"]:
            formula_alerts.append(
                {
                    "kind": "formula",
                    "bbox": blk["bbox"],
                    "snippet": one_line[:220],
                    "reason": "Símbolo matemático ou técnico sem mapeamento Unicode confiável () no texto nativo; conferir visualmente.",
                }
            )

    native_text = "\n\n".join(body_blocks).strip()
    return {
        "native_text": native_text,
        "blocks": blocks_info,
        "headings": headings,
        "captions": captions,
        "formula_alerts": formula_alerts,
    }


def _find_caption_for_rect(
    rect: fitz.Rect,
    captions: List[dict],
    blocks: List[dict],
    kind: str,
    used_caption_indices: Set[int],
) -> Tuple[Optional[str], List[str]]:
    """
    Associa a legenda mais próxima a um retângulo de figura ou tabela,
    capturando também notas imediatas (ex.: 'NOTA ...' ou condições da tabela).
    """
    best_idx: Optional[int] = None
    best_dist = 999999.0
    notes: List[str] = []

    for idx, cap in enumerate(captions):
        if idx in used_caption_indices:
            continue
        if cap["kind"] != kind:
            continue
        c_rect: fitz.Rect = cap["bbox"]
        if kind == "table":
            # Legenda de tabela normalmente fica acima da grade
            if c_rect.y1 <= rect.y0 + 15:
                dist = rect.y0 - c_rect.y1
                if dist <= 160 and dist < best_dist:
                    best_dist = dist
                    best_idx = idx
            elif c_rect.y0 >= rect.y1 - 10:
                dist = (c_rect.y0 - rect.y1) + 40  # leve penalidade por estar abaixo
                if dist <= 110 and dist < best_dist:
                    best_dist = dist
                    best_idx = idx
        else:
            # Legenda de figura normalmente fica abaixo da imagem (às vezes com NOTA entre imagem e legenda)
            if c_rect.y0 >= rect.y1 - 10:
                dist = c_rect.y0 - rect.y1
                if dist <= 110 and dist < best_dist:
                    best_dist = dist
                    best_idx = idx
            elif c_rect.y1 <= rect.y0 + 10:
                dist = (rect.y0 - c_rect.y1) + 35
                if dist <= 90 and dist < best_dist:
                    best_dist = dist
                    best_idx = idx

    caption_text: Optional[str] = None
    if best_idx is not None:
        used_caption_indices.add(best_idx)
        cap_obj = captions[best_idx]
        caption_text = cap_obj["text"]
        c_rect = cap_obj["bbox"]

        # Captura notas/condições entre a legenda e o objeto (ex.: Condutores/Isolação na Tabela 36 ou NOTA na Figura 2)
        y_top = min(rect.y1, c_rect.y1) if c_rect.y0 >= rect.y1 - 10 else c_rect.y1
        y_bot = max(rect.y0, c_rect.y0) if c_rect.y0 >= rect.y1 - 10 else rect.y0
        if y_bot > y_top:
            for blk in blocks:
                if blk["in_header_footer"]:
                    continue
                br = blk["bbox"]
                if br.y0 >= y_top - 4 and br.y1 <= y_bot + 4 and blk["one_line"] != caption_text:
                    if not CAPTION_FIGURE_RE.match(blk["one_line"]) and not CAPTION_TABLE_RE.match(blk["one_line"]):
                        notes.append(blk["one_line"])

    return caption_text, notes


def _render_clip_png(page: fitz.Page, clip_rect: fitz.Rect, out_path: Path, dpi: int = 250, padding: float = 8.0) -> Tuple[int, int]:
    """Renderiza um recorte da página em PNG com padding seguro e libera o pixmap imediatamente."""
    p_rect = page.rect
    padded = fitz.Rect(
        max(p_rect.x0, clip_rect.x0 - padding),
        max(p_rect.y0, clip_rect.y0 - padding),
        min(p_rect.x1, clip_rect.x1 + padding),
        min(p_rect.y1, clip_rect.y1 + padding),
    )
    if padded.is_empty or padded.width < 1.0 or padded.height < 1.0:
        padded = fitz.Rect(p_rect)
    zoom = dpi / 72.0
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=padded, alpha=False)
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        pix.save(str(out_path))
        return pix.width, pix.height
    finally:
        pix = None


# ==============================================================================
# Motor de Preparação do Pacote de Agentes
# ==============================================================================


class AgentPrepManager:
    """
    Gerencia jobs de preparação de PDF para agentes:
    - persistência em <DATA_DIR>/agent_packages/<job_id>/
    - acompanhamento de progresso por página
    - controle de memória e isolamento de falhas por página
    - consulta/pesquisa no índice, download individual e ZIP
    """

    def __init__(self, ocr_service: Optional[OCRService] = None) -> None:
        self._ocr_service = ocr_service or OCRService()
        self._lock = threading.Lock()
        self._active_threads: Dict[str, threading.Thread] = {}
        self._cancel_events: Dict[str, threading.Event] = {}

    def _is_job_running(self, job_id: str) -> bool:
        with self._lock:
            t = self._active_threads.get(job_id)
            return t is not None and t.is_alive()

    def _read_raw_status(self, job_id: str) -> dict:
        job_dir = self._job_dir(job_id)
        status_file = job_dir / "job_status.json"
        if not status_file.exists():
            raise FileNotFoundError("Pacote não encontrado.")
        for attempt in range(5):
            try:
                return json.loads(status_file.read_text(encoding="utf-8"))
            except (PermissionError, json.JSONDecodeError):
                if attempt == 4:
                    raise
                time.sleep(0.02)
        raise FileNotFoundError("Pacote não encontrado.")

    def _reconcile_if_orphaned(self, job_id: str, data: dict) -> dict:
        """
        Se um job ficou marcado como 'queued', 'processing' ou 'cancelling' no disco,
        mas não existe nenhuma thread ativa neste processo (ex.: após reinício/redeploy
        do container), marca-o automaticamente como 'interrupted' para liberar exclusão.
        """
        st = data.get("status")
        if st in ("queued", "processing", "cancelling") and not self._is_job_running(job_id):
            processed = data.get("processed_pages", 0)
            total = data.get("total_pages", 0)
            data["status"] = "interrupted"
            data["current_stage"] = f"Interrompido na página {processed} de {total} (reinício do servidor)."
            data["error"] = (
                "O processamento foi interrompido por um reinício ou redeploy do servidor antes de concluir. "
                "Você pode excluir este pacote e enviar o PDF novamente."
            )
            data["updated_at"] = _now_iso()
            try:
                _atomic_write_json(self._job_dir(job_id) / "job_status.json", data)
            except Exception:
                pass
        return data

    def reconcile_orphaned_jobs(self) -> int:
        """Varre pacotes no startup do servidor e marca jobs órfãos como interrompidos."""
        base = get_agent_packages_dir()
        if not base.exists():
            return 0
        fixed = 0
        for entry in base.iterdir():
            if not entry.is_dir():
                continue
            status_file = entry / "job_status.json"
            if not status_file.exists():
                continue
            try:
                data = json.loads(status_file.read_text(encoding="utf-8"))
                before = data.get("status")
                updated = self._reconcile_if_orphaned(entry.name, data)
                if updated.get("status") != before:
                    fixed += 1
            except Exception:
                continue
        return fixed

    @property
    def ocr_service(self) -> OCRService:
        return self._ocr_service

    def get_capabilities(self) -> dict:
        from app.services.pdf_utils import get_max_agent_prep_file_bytes, get_max_agent_prep_pages

        ocr_status = self._ocr_service.get_status()
        return {
            "ocr": ocr_status.to_dict(),
            "limits": {
                "max_upload_file_size_mb": round(get_max_agent_prep_file_bytes() / (1024 * 1024), 1),
                "max_pdf_pages": get_max_agent_prep_pages(),
            },
            "rendering": {
                "page_dpi": get_page_render_dpi(),
                "crop_dpi": get_crop_render_dpi(),
                "ocr_dpi": get_ocr_render_dpi(),
            },
        }

    def _job_dir(self, job_id: str) -> Path:
        if not JOB_ID_PATTERN.match(job_id or ""):
            raise ValueError("Identificador de pacote inválido.")
        base = get_agent_packages_dir().resolve()
        target = (base / job_id).resolve()
        if not target.is_relative_to(base):
            raise ValueError("Caminho de pacote inválido.")
        return target

    def resolve_job_file(self, job_id: str, relative_path: str) -> Path:
        """Resolve com segurança um arquivo individual dentro de um pacote, bloqueando path traversal."""
        job_dir = self._job_dir(job_id)
        if not job_dir.exists():
            raise FileNotFoundError("Pacote não encontrado.")
        rel = (relative_path or "").strip().lstrip("/").replace("\\", "/")
        if not rel or ".." in rel.split("/"):
            raise ValueError("Caminho de arquivo inválido.")
        candidate = (job_dir / rel).resolve()
        if not candidate.is_relative_to(job_dir) or not candidate.is_file():
            raise FileNotFoundError("Arquivo não encontrado no pacote.")
        return candidate

    def create_job(
        self,
        pdf_bytes: bytes,
        original_filename: str,
        owner_email: Optional[str] = None,
        run_async: bool = True,
        page_hook: Optional[Callable[[int], None]] = None,
    ) -> dict:
        """
        Cria um novo pacote persistente preservando source.pdf e dispara o processamento.
        `page_hook` é opcional e usado em testes para simular falhas parciais controladas.
        """
        job_id = f"pkg_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
        job_dir = self._job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "pages").mkdir(exist_ok=True)
        (job_dir / "assets" / "figures").mkdir(parents=True, exist_ok=True)
        (job_dir / "assets" / "tables").mkdir(parents=True, exist_ok=True)
        (job_dir / "assets" / "visuals").mkdir(parents=True, exist_ok=True)

        safe_name = _sanitize_filename(original_filename)
        source_pdf_path = job_dir / "source.pdf"
        source_pdf_path.write_bytes(pdf_bytes)

        # Descobre total de páginas rapidamente
        doc = fitz.open(str(source_pdf_path))
        try:
            total_pages = len(doc)
        finally:
            doc.close()

        ocr_status = self._ocr_service.get_status()
        status_payload = {
            "job_id": job_id,
            "original_filename": safe_name,
            "owner_email": owner_email,
            "status": "queued",
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
            "completed_at": None,
            "total_pages": total_pages,
            "processed_pages": 0,
            "current_page": 0,
            "percent": 0.0,
            "current_stage": "Preparando análise inicial do documento...",
            "ocr": ocr_status.to_dict(),
            "failed_pages": [],
            "warnings": [],
            "summary": {
                "pages_ok": 0,
                "pages_error": 0,
                "pages_scanned": 0,
                "pages_mixed": 0,
                "pages_digital": 0,
                "tables_total": 0,
                "tables_structured": 0,
                "tables_visual_only": 0,
                "figures_total": 0,
                "visual_review_items": 0,
                "background_images_ignored": 0,
                "printed_pages_identified": 0,
                "printed_pages_unknown": 0,
            },
            "source_pdf_size_bytes": len(pdf_bytes),
            "zip_ready": False,
            "error": None,
        }
        _atomic_write_json(job_dir / "job_status.json", status_payload)

        cancel_event = threading.Event()
        if run_async:
            thread = threading.Thread(
                target=self._run_job_safe,
                args=(job_id, page_hook),
                name=f"agent-prep-{job_id}",
                daemon=True,
            )
            with self._lock:
                self._active_threads[job_id] = thread
                self._cancel_events[job_id] = cancel_event
            thread.start()
        else:
            with self._lock:
                self._active_threads[job_id] = threading.current_thread()
                self._cancel_events[job_id] = cancel_event
            self._run_job_safe(job_id, page_hook)
            status_payload = self.get_job_status(job_id)

        return status_payload

    def get_job_status(self, job_id: str) -> dict:
        data = self._read_raw_status(job_id)
        return self._reconcile_if_orphaned(job_id, data)

    def list_jobs(self, limit: int = 30) -> List[dict]:
        base = get_agent_packages_dir()
        if not base.exists():
            return []
        jobs: List[dict] = []
        for entry in base.iterdir():
            if not entry.is_dir():
                continue
            status_file = entry / "job_status.json"
            if not status_file.exists():
                continue
            try:
                data = json.loads(status_file.read_text(encoding="utf-8"))
                data = self._reconcile_if_orphaned(entry.name, data)
                jobs.append(data)
            except Exception:
                continue
        jobs.sort(key=lambda item: item.get("created_at") or "", reverse=True)
        return jobs[:limit]

    def cancel_job(self, job_id: str) -> dict:
        """Solicita cancelamento de um job em andamento (ou encerra imediatamente se órfão)."""
        job_dir = self._job_dir(job_id)
        data = self._read_raw_status(job_id)
        st = data.get("status")

        if st in ("completed", "completed_with_warnings", "failed", "cancelled", "interrupted"):
            return data

        with self._lock:
            ev = self._cancel_events.get(job_id)
            t = self._active_threads.get(job_id)
            is_running = t is not None and t.is_alive()

        if is_running and ev is not None:
            ev.set()
            data["status"] = "cancelling"
            data["current_stage"] = "Cancelando processamento..."
            data["updated_at"] = _now_iso()
            _atomic_write_json(job_dir / "job_status.json", data)
            return data

        # Job órfão sem thread viva -> marca como cancelado imediatamente
        data["status"] = "cancelled"
        data["current_stage"] = "Processamento interrompido/cancelado."
        data["error"] = "Processamento cancelado pelo usuário (job sem processo ativo)."
        data["updated_at"] = _now_iso()
        _atomic_write_json(job_dir / "job_status.json", data)
        return data

    def delete_job(self, job_id: str) -> None:
        job_dir = self._job_dir(job_id)
        if not job_dir.exists():
            raise FileNotFoundError("Pacote não encontrado.")
        with self._lock:
            t = self._active_threads.get(job_id)
            is_running = t is not None and t.is_alive()
        if is_running:
            raise RuntimeError(
                "Este pacote ainda está em processamento. Clique em 'Parar' primeiro e aguarde alguns segundos para excluir."
            )
        shutil.rmtree(job_dir)

    def get_job_index(
        self,
        job_id: str,
        q: Optional[str] = None,
        pdf_page: Optional[int] = None,
        printed_page: Optional[str] = None,
        kind: Optional[str] = None,
    ) -> dict:
        index_path = self.resolve_job_file(job_id, "index.json")
        data = json.loads(index_path.read_text(encoding="utf-8"))

        if not any([q, pdf_page is not None, printed_page, kind]):
            return data

        norm_q = _normalize_search_text(q) if q else ""
        target_printed = (printed_page or "").strip().lower()
        target_kind = (kind or "").strip().lower()

        matched_pages: List[dict] = []
        for page_entry in data.get("pages", []):
            if pdf_page is not None and page_entry.get("pdf_page") != pdf_page:
                continue
            if target_printed and str(page_entry.get("printed_page") or "").strip().lower() != target_printed:
                continue
            if target_kind:
                if target_kind == "table" and not page_entry.get("tables"):
                    continue
                if target_kind == "figure" and not page_entry.get("figures"):
                    continue
                if target_kind == "error" and page_entry.get("status") != "error":
                    continue
                if target_kind == "review" and not page_entry.get("visual_review_items"):
                    continue
                if target_kind == "ocr" and not page_entry.get("ocr_used"):
                    continue

            if norm_q:
                haystack_parts = [
                    str(page_entry.get("pdf_page", "")),
                    str(page_entry.get("printed_page") or ""),
                    " ".join(page_entry.get("headings") or []),
                    " ".join(page_entry.get("captions") or []),
                    page_entry.get("text_preview") or "",
                    page_entry.get("search_text") or "",
                ]
                for fig in page_entry.get("figures") or []:
                    haystack_parts.append(fig.get("caption") or "")
                    haystack_parts.append(fig.get("ocr_text") or "")
                for tab in page_entry.get("tables") or []:
                    haystack_parts.append(tab.get("caption") or "")
                    haystack_parts.append(" ".join(tab.get("context_notes") or []))
                haystack = _normalize_search_text(" ".join(haystack_parts))
                if norm_q not in haystack:
                    continue

            matched_pages.append(page_entry)

        return {
            "job_id": data.get("job_id"),
            "document": data.get("document"),
            "filters": {
                "q": q,
                "pdf_page": pdf_page,
                "printed_page": printed_page,
                "kind": kind,
            },
            "total_matches": len(matched_pages),
            "pages": matched_pages,
        }

    def list_job_files(self, job_id: str, pdf_page: Optional[int] = None, category: Optional[str] = None) -> List[dict]:
        """Lista todos os arquivos individuais disponíveis para download direto (Paperclip/agentes)."""
        job_dir = self._job_dir(job_id)
        if not job_dir.exists():
            raise FileNotFoundError("Pacote não encontrado.")

        files_out: List[dict] = []
        for path in sorted(job_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(job_dir).as_posix()
            if rel in ("job_status.json", "package.zip"):
                continue

            cat = "root"
            inferred_page: Optional[int] = None
            if rel.startswith("pages/"):
                cat = "page_image" if rel.endswith(".png") else "page_markdown"
                m = re.search(r"page_(\d+)\.", rel)
                if m:
                    inferred_page = int(m.group(1))
            elif rel.startswith("assets/figures/"):
                cat = "figure"
                m = re.search(r"p(\d+)_", rel)
                if m:
                    inferred_page = int(m.group(1))
            elif rel.startswith("assets/tables/"):
                cat = "table"
                m = re.search(r"p(\d+)_", rel)
                if m:
                    inferred_page = int(m.group(1))
            elif rel.startswith("assets/visuals/"):
                cat = "visual_review"
                m = re.search(r"p(\d+)_", rel)
                if m:
                    inferred_page = int(m.group(1))
            elif rel == "source.pdf":
                cat = "source_pdf"
            elif rel in ("index.json", "document.md", "README_AGENTE.md"):
                cat = "bundle_doc"

            if pdf_page is not None and inferred_page != pdf_page:
                continue
            if category and cat != category:
                continue

            files_out.append(
                {
                    "path": rel,
                    "category": cat,
                    "pdf_page": inferred_page,
                    "size_bytes": path.stat().st_size,
                    "url": f"/api/agent-prep/jobs/{job_id}/files/{rel}",
                    "download_url": f"/api/agent-prep/jobs/{job_id}/files/{rel}?download=1",
                }
            )
        return files_out

    def _run_job_safe(self, job_id: str, page_hook: Optional[Callable[[int], None]] = None) -> None:
        try:
            self._process_job(job_id, page_hook=page_hook)
        except Exception as exc:
            try:
                job_dir = self._job_dir(job_id)
                status = self.get_job_status(job_id)
                status["status"] = "failed"
                status["error"] = f"Falha fatal ao preparar PDF ({type(exc).__name__}): {exc}"
                status["current_stage"] = "Falha no processamento"
                status["updated_at"] = _now_iso()
                _atomic_write_json(job_dir / "job_status.json", status)
            except Exception:
                pass
        finally:
            with self._lock:
                self._active_threads.pop(job_id, None)
                self._cancel_events.pop(job_id, None)

    def _is_cancelled(self, job_id: str) -> bool:
        with self._lock:
            ev = self._cancel_events.get(job_id)
            return ev is not None and ev.is_set()

    def _mark_cancelled(self, job_dir: Path, status: dict) -> None:
        status["status"] = "cancelled"
        status["current_stage"] = (
            f"Cancelado pelo usuário na página {status.get('processed_pages', 0)} de {status.get('total_pages', 0)}."
        )
        status["error"] = "Processamento cancelado pelo usuário."
        status["updated_at"] = _now_iso()
        _atomic_write_json(job_dir / "job_status.json", status)

    def _process_job(self, job_id: str, page_hook: Optional[Callable[[int], None]] = None) -> None:
        job_dir = self._job_dir(job_id)
        status = self._read_raw_status(job_id)
        source_pdf_path = job_dir / "source.pdf"
        ocr_status: OCRStatus = self._ocr_service.get_status()

        status["status"] = "processing"
        status["current_stage"] = "Analisando estrutura global, fundos repetidos e numeração impressa..."
        status["updated_at"] = _now_iso()
        _atomic_write_json(job_dir / "job_status.json", status)

        page_dpi = get_page_render_dpi()
        crop_dpi = get_crop_render_dpi()
        ocr_dpi = get_ocr_render_dpi()

        pages_index: List[dict] = []
        all_tables_index: List[dict] = []
        all_figures_index: List[dict] = []
        all_review_items: List[dict] = []
        failed_pages: List[dict] = []
        global_warnings: List[str] = []
        ocr_warning_added = False

        if not ocr_status.available:
            global_warnings.append(ocr_status.message)
            ocr_warning_added = True
        elif not ocr_status.portuguese_available:
            global_warnings.append(ocr_status.message)

        doc = fitz.open(str(source_pdf_path))
        try:
            preflight = _preflight_document(doc)
            total_pages = preflight["total_pages"]
            bg_xrefs: Set[int] = preflight["background_xrefs"]
            repeated_rotated_texts: Set[str] = preflight["repeated_rotated_texts"]
            printed_pages_map: Dict[int, dict] = preflight["printed_pages"]

            status["total_pages"] = total_pages
            status["summary"]["background_images_ignored"] = len(bg_xrefs)
            status["warnings"] = list(global_warnings)
            status["updated_at"] = _now_iso()
            _atomic_write_json(job_dir / "job_status.json", status)

            for idx in range(total_pages):
                if self._is_cancelled(job_id):
                    self._mark_cancelled(job_dir, status)
                    return

                pdf_page_num = idx + 1
                printed_info = printed_pages_map.get(
                    pdf_page_num,
                    {"printed_page": None, "status": "unknown", "confidence": "none", "source": None},
                )
                printed_page_val: Optional[str] = printed_info.get("printed_page")
                if printed_page_val:
                    status["summary"]["printed_pages_identified"] += 1
                else:
                    status["summary"]["printed_pages_unknown"] += 1

                status["current_page"] = pdf_page_num
                status["current_stage"] = f"Processando página {pdf_page_num} de {total_pages}..."
                if pdf_page_num == 1 or pdf_page_num % 2 == 0 or total_pages <= 20:
                    status["updated_at"] = _now_iso()
                    _atomic_write_json(job_dir / "job_status.json", status)

                try:
                    if page_hook is not None:
                        page_hook(pdf_page_num)

                    page = doc[idx]
                    page_result = self._process_single_page(
                        job_id=job_id,
                        job_dir=job_dir,
                        page=page,
                        pdf_page_num=pdf_page_num,
                        printed_info=printed_info,
                        bg_xrefs=bg_xrefs,
                        repeated_rotated_texts=repeated_rotated_texts,
                        page_dpi=page_dpi,
                        crop_dpi=crop_dpi,
                        ocr_dpi=ocr_dpi,
                        ocr_status=ocr_status,
                    )

                    pages_index.append(page_result["index_entry"])
                    all_tables_index.extend(page_result["tables"])
                    all_figures_index.extend(page_result["figures"])
                    all_review_items.extend(page_result["visual_review_items"])

                    status["summary"]["pages_ok"] += 1
                    p_type = page_result["index_entry"]["page_type"]
                    if p_type == "scanned":
                        status["summary"]["pages_scanned"] += 1
                    elif p_type == "mixed":
                        status["summary"]["pages_mixed"] += 1
                    else:
                        status["summary"]["pages_digital"] += 1

                    for t in page_result["tables"]:
                        status["summary"]["tables_total"] += 1
                        if t.get("structured_export_available"):
                            status["summary"]["tables_structured"] += 1
                        else:
                            status["summary"]["tables_visual_only"] += 1
                    status["summary"]["figures_total"] += len(page_result["figures"])
                    status["summary"]["visual_review_items"] += len(page_result["visual_review_items"])

                    if page_result.get("ocr_needed_but_unavailable") and not ocr_warning_added:
                        global_warnings.append(ocr_status.message)
                        ocr_warning_added = True

                except Exception as page_exc:
                    err_msg = f"Falha ao processar página {pdf_page_num} ({type(page_exc).__name__}): {page_exc}"
                    failed_entry = {
                        "pdf_page": pdf_page_num,
                        "printed_page": printed_page_val,
                        "error": err_msg,
                    }
                    failed_pages.append(failed_entry)
                    status["summary"]["pages_error"] += 1

                    # Grava Markdown informativo da página com erro para manter continuidade do pacote
                    err_md_rel = f"pages/page_{pdf_page_num:03d}.md"
                    printed_display = printed_page_val or "desconhecida"
                    err_md = (
                        f"## Página PDF {pdf_page_num} (Página impressa: {printed_display})\n\n"
                        f"> **ERRO PARCIAL DE PROCESSAMENTO:** {err_msg}\n\n"
                        "Consulte o arquivo `source.pdf` na página indicada.\n"
                    )
                    (job_dir / err_md_rel).write_text(err_md, encoding="utf-8")

                    pages_index.append(
                        {
                            "pdf_page": pdf_page_num,
                            "printed_page": printed_page_val,
                            "printed_page_status": printed_info.get("status", "unknown"),
                            "status": "error",
                            "error": err_msg,
                            "page_type": "error",
                            "ocr_used": False,
                            "ocr_status": "error",
                            "headings": [],
                            "captions": [],
                            "markdown_file": err_md_rel,
                            "image_file": None,
                            "tables": [],
                            "figures": [],
                            "visual_review_items": [
                                {
                                    "kind": "page_error",
                                    "pdf_page": pdf_page_num,
                                    "printed_page": printed_page_val,
                                    "reason": err_msg,
                                    "image_file": None,
                                }
                            ],
                            "text_preview": "",
                            "search_text": err_msg,
                        }
                    )

                status["processed_pages"] = pdf_page_num
                status["percent"] = round((pdf_page_num / max(1, total_pages)) * 100.0, 1)
                status["failed_pages"] = failed_pages
                status["warnings"] = list(global_warnings)

                # Controle rigoroso de memória em PDFs extensos
                if pdf_page_num % 10 == 0:
                    try:
                        fitz.TOOLS.store_shrink(100)
                    except Exception:
                        pass
                    gc.collect()
        finally:
            doc.close()
            try:
                fitz.TOOLS.store_shrink(100)
            except Exception:
                pass
            gc.collect()

        # Verifica cancelamento antes de consolidar arquivos e ZIP
        if self._is_cancelled(job_id):
            self._mark_cancelled(job_dir, status)
            return

        # Montagem incremental de document.md lendo os arquivos individuais de página em disco
        status["current_stage"] = "Consolidando document.md, index.json e pacote ZIP..."
        status["updated_at"] = _now_iso()
        _atomic_write_json(job_dir / "job_status.json", status)

        self._write_consolidated_markdown(
            job_dir=job_dir,
            original_filename=status["original_filename"],
            total_pages=status["total_pages"],
            ocr_status=ocr_status,
            failed_pages=failed_pages,
            summary=status["summary"],
            pages_index=pages_index,
        )

        printed_to_pdf: Dict[str, List[int]] = {}
        for p_entry in pages_index:
            pp = p_entry.get("printed_page")
            if pp:
                printed_to_pdf.setdefault(str(pp), []).append(p_entry["pdf_page"])

        index_payload = {
            "schema_version": "1.0",
            "job_id": job_id,
            "generated_at": _now_iso(),
            "document": {
                "original_filename": status["original_filename"],
                "source_pdf": "source.pdf",
                "source_pdf_size_bytes": status["source_pdf_size_bytes"],
                "total_pages": status["total_pages"],
                "markdown_file": "document.md",
                "readme_file": "README_AGENTE.md",
                "zip_file": "package.zip",
            },
            "ocr": ocr_status.to_dict(),
            "summary": status["summary"],
            "warnings": global_warnings,
            "failed_pages": failed_pages,
            "printed_to_pdf_pages": printed_to_pdf,
            "tables": all_tables_index,
            "figures": all_figures_index,
            "visual_review_items": all_review_items,
            "pages": pages_index,
        }
        _atomic_write_json(job_dir / "index.json", index_payload)

        self._write_agent_readme(job_dir, status, index_payload)
        self._build_zip_archive(job_dir)

        status["status"] = "completed_with_warnings" if failed_pages else "completed"
        status["percent"] = 100.0
        status["current_stage"] = (
            f"Concluído com {len(failed_pages)} falha(s) parcial(is) registrada(s)."
            if failed_pages
            else "Concluído com sucesso."
        )
        status["zip_ready"] = True
        status["completed_at"] = _now_iso()
        status["updated_at"] = _now_iso()
        _atomic_write_json(job_dir / "job_status.json", status)

    def _process_single_page(
        self,
        job_id: str,
        job_dir: Path,
        page: fitz.Page,
        pdf_page_num: int,
        printed_info: dict,
        bg_xrefs: Set[int],
        repeated_rotated_texts: Set[str],
        page_dpi: int,
        crop_dpi: int,
        ocr_dpi: int,
        ocr_status: OCRStatus,
    ) -> dict:
        printed_page: Optional[str] = printed_info.get("printed_page")
        printed_display = printed_page or "desconhecida"
        p_rect = page.rect
        p_area = max(1.0, p_rect.width * p_rect.height)

        # 1. Extração de texto nativo, títulos, legendas e sinais de fórmulas incertas
        text_struct = _extract_page_text_structure(page, repeated_rotated_texts)
        native_text: str = text_struct["native_text"]
        blocks: List[dict] = text_struct["blocks"]
        headings: List[str] = text_struct["headings"]
        captions: List[dict] = text_struct["captions"]
        formula_alerts: List[dict] = text_struct["formula_alerts"]

        useful_native_len = len(re.sub(r"\s+", "", native_text))

        # 2. Analisa imagens da página separando fundos/decorativos de imagens técnicas ou scan
        raw_page_images = page.get_images(full=True)
        non_bg_image_rects: List[Tuple[int, fitz.Rect, int, int]] = []
        full_page_scan_candidate = False
        ignored_bg_on_page = 0

        for img in raw_page_images:
            xref = int(img[0])
            img_w, img_h = int(img[2]), int(img[3])
            rects = page.get_image_rects(xref)
            if not rects:
                continue

            if xref in bg_xrefs:
                ignored_bg_on_page += 1
                continue

            for r in rects:
                cov = (r.width * r.height) / p_area
                # Se a página quase não tem texto nativo e uma imagem cobre >=40% da página -> página escaneada
                if useful_native_len < 30 and cov >= 0.40:
                    full_page_scan_candidate = True
                    continue

                # Em página com texto nativo, imagem cobrindo >=82% é fundo/timbrado decorativo
                if useful_native_len >= 80 and cov >= 0.82:
                    ignored_bg_on_page += 1
                    continue

                # Ignora micro-ícones, linhas/filetes decorativos extremos
                if r.width < 16 or r.height < 14:
                    ignored_bg_on_page += 1
                    continue
                aspect = max(r.width / max(1.0, r.height), r.height / max(1.0, r.width))
                if aspect > 18.0 and min(r.width, r.height) < 28:
                    ignored_bg_on_page += 1
                    continue

                non_bg_image_rects.append((xref, fitz.Rect(r), img_w, img_h))

        # Classifica o tipo da página
        if full_page_scan_candidate:
            page_type = "scanned"
        elif useful_native_len < 15 and not non_bg_image_rects and len(page.get_drawings()) < 10:
            page_type = "blank"
        elif non_bg_image_rects:
            page_type = "mixed"
        else:
            page_type = "digital"

        # 3. Renderização visual da página inteira
        page_img_rel = f"pages/page_{pdf_page_num:03d}.png"
        effective_page_dpi = max(page_dpi, 180) if page_type == "scanned" else page_dpi
        page_img_w, page_img_h = _render_clip_png(
            page=page,
            clip_rect=p_rect,
            out_path=job_dir / page_img_rel,
            dpi=effective_page_dpi,
            padding=0.0,
        )

        # 4. OCR da página inteira se for escaneada
        page_ocr_text = ""
        page_ocr_used = False
        page_ocr_status = "not_needed"
        page_ocr_note: Optional[str] = None
        ocr_needed_but_unavailable = False

        if page_type == "scanned":
            if ocr_status.available:
                zoom = ocr_dpi / 72.0
                pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
                try:
                    pil_img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                    try:
                        ocr_res = self._ocr_service.ocr_image(pil_img, psm=6)
                    finally:
                        pil_img.close()
                finally:
                    pix = None

                if ocr_res.error:
                    page_ocr_status = "error"
                    page_ocr_note = ocr_res.error
                else:
                    page_ocr_text = _deduplicate_ocr_against_native(ocr_res.text, native_text)
                    page_ocr_used = bool(page_ocr_text)
                    page_ocr_status = "completed"
                    page_ocr_note = ocr_res.warning
            else:
                page_ocr_status = "unavailable"
                page_ocr_note = ocr_status.message
                ocr_needed_but_unavailable = True

        # 5. Detecção e reconstrução de tabelas
        used_caption_indices: Set[int] = set()
        tables_out: List[dict] = []
        visual_review_items: List[dict] = []
        table_bboxes: List[fitz.Rect] = []

        detected_tables = []
        try:
            finder = page.find_tables()
            detected_tables = list(finder.tables) if finder and finder.tables else []
        except Exception:
            detected_tables = []

        t_seq = 0
        for tab in detected_tables:
            tb_rect = fitz.Rect(tab.bbox)
            if tb_rect.width < 40 or tb_rect.height < 20:
                continue
            if getattr(tab, "row_count", 0) < 2 or getattr(tab, "col_count", 0) < 2:
                continue

            caption_text, context_notes = _find_caption_for_rect(
                tb_rect, captions, blocks, kind="table", used_caption_indices=used_caption_indices
            )

            # Evita falso positivo em capa/quadro decorativo sem legenda e com pouquíssimo texto
            native_in_tb = _clean_extracted_line(page.get_text("text", clip=tb_rect))
            if not caption_text and tab.row_count <= 2 and tab.col_count <= 3 and len(native_in_tb) < 60:
                continue

            t_seq += 1
            table_bboxes.append(tb_rect)
            table_id = f"p{pdf_page_num:03d}_tab{t_seq:02d}"
            img_rel = f"assets/tables/{table_id}.png"
            _render_clip_png(page, tb_rect, job_dir / img_rel, dpi=crop_dpi, padding=8.0)

            html_rel: Optional[str] = None
            csv_rel: Optional[str] = None
            structured_available = False
            try:
                structure = _reconstruct_table_structure(page, tab)
                if structure.get("ok"):
                    html_rel = f"assets/tables/{table_id}.html"
                    csv_rel = f"assets/tables/{table_id}.csv"
                    html_content = _render_table_html(
                        structure=structure,
                        caption=caption_text,
                        context_notes=context_notes,
                        pdf_page=pdf_page_num,
                        printed_page=printed_page,
                    )
                    csv_content = _render_table_csv(structure)
                    (job_dir / html_rel).write_text(html_content, encoding="utf-8")
                    (job_dir / csv_rel).write_text(csv_content, encoding="utf-8-sig")
                    structured_available = True
            except Exception as tab_exc:
                html_rel = None
                csv_rel = None
                structured_available = False
                structure = {
                    "ok": False,
                    "n_rows": getattr(tab, "row_count", 0),
                    "n_cols": getattr(tab, "col_count", 0),
                    "confidence": "low",
                    "needs_visual_review": True,
                    "review_reasons": [
                        f"Não foi possível reconstruir a grade estruturada ({type(tab_exc).__name__}); "
                        "utilize a imagem legível da tabela para conferência visual."
                    ],
                }

            table_entry = {
                "id": table_id,
                "pdf_page": pdf_page_num,
                "printed_page": printed_page,
                "caption": caption_text,
                "context_notes": context_notes,
                "rows": structure.get("n_rows", tab.row_count),
                "cols": structure.get("n_cols", tab.col_count),
                "confidence": structure.get("confidence", "low"),
                "structured_export_available": structured_available,
                "needs_visual_review": bool(structure.get("needs_visual_review", not structured_available)),
                "review_reasons": list(structure.get("review_reasons") or []),
                "image_file": img_rel,
                "html_file": html_rel,
                "csv_file": csv_rel,
                "bbox": [round(c, 1) for c in (tb_rect.x0, tb_rect.y0, tb_rect.x1, tb_rect.y1)],
            }
            tables_out.append(table_entry)

            if table_entry["needs_visual_review"]:
                visual_review_items.append(
                    {
                        "kind": "table",
                        "id": table_id,
                        "pdf_page": pdf_page_num,
                        "printed_page": printed_page,
                        "caption": caption_text,
                        "reason": "; ".join(table_entry["review_reasons"])
                        or "Estrutura da tabela ambígua; conferir pela imagem.",
                        "image_file": img_rel,
                    }
                )

        # Se há legenda de "Tabela X" sem tabela estruturada associada -> sinaliza e exporta recorte visual
        for idx, cap in enumerate(captions):
            if cap["kind"] != "table" or idx in used_caption_indices:
                continue
            used_caption_indices.add(idx)
            t_seq += 1
            table_id = f"p{pdf_page_num:03d}_tab{t_seq:02d}"
            c_rect: fitz.Rect = cap["bbox"]
            # Recorta da legenda até o fim útil da página (ou próxima legenda)
            crop_y1 = min(p_rect.y1 - 35, c_rect.y1 + 380)
            crop_rect = fitz.Rect(max(p_rect.x0 + 20, 30), max(p_rect.y0, c_rect.y0 - 4), p_rect.x1 - 20, crop_y1)
            img_rel = f"assets/tables/{table_id}.png"
            _render_clip_png(page, crop_rect, job_dir / img_rel, dpi=crop_dpi, padding=6.0)
            reason = (
                "Legenda de tabela detectada, mas a grade estruturada não pôde ser reconstruída com segurança; "
                "use a imagem recortada para conferência visual."
            )
            tables_out.append(
                {
                    "id": table_id,
                    "pdf_page": pdf_page_num,
                    "printed_page": printed_page,
                    "caption": cap["text"],
                    "context_notes": [],
                    "rows": 0,
                    "cols": 0,
                    "confidence": "low",
                    "structured_export_available": False,
                    "needs_visual_review": True,
                    "review_reasons": [reason],
                    "image_file": img_rel,
                    "html_file": None,
                    "csv_file": None,
                    "bbox": [round(c, 1) for c in (crop_rect.x0, crop_rect.y0, crop_rect.x1, crop_rect.y1)],
                }
            )
            visual_review_items.append(
                {
                    "kind": "table",
                    "id": table_id,
                    "pdf_page": pdf_page_num,
                    "printed_page": printed_page,
                    "caption": cap["text"],
                    "reason": reason,
                    "image_file": img_rel,
                }
            )

        # 6. Detecção e exportação de figuras, diagramas, gráficos e fórmulas em imagem
        figures_out: List[dict] = []
        candidate_fig_rects: List[fitz.Rect] = []
        for _xref, r, _iw, _ih in non_bg_image_rects:
            # Ignora imagem inteiramente contida numa tabela estruturada já exportada
            inside_table = any(
                tb.contains(r) or ((r & tb).get_area() / max(1.0, r.get_area()) > 0.85) for tb in table_bboxes
            )
            if inside_table:
                continue
            candidate_fig_rects.append(r)

        merged_fig_rects = _merge_nearby_rects(candidate_fig_rects, gap=8.0)

        fig_seq = 0
        for f_rect in merged_fig_rects:
            caption_text, fig_notes = _find_caption_for_rect(
                f_rect, captions, blocks, kind="figure", used_caption_indices=used_caption_indices
            )
            is_small_formula = (
                caption_text is None and (f_rect.height < 65 or f_rect.width < 130) and f_rect.width >= 24
            )
            is_chart = bool(
                caption_text and re.search(r"\b(?:gr[áa]fico|curva|[áa]baco)\b", caption_text, re.IGNORECASE)
            )

            # Evita exportar micro-símbolos decorativos soltos sem legenda (< 24pt de largura)
            if caption_text is None and f_rect.width < 24 and f_rect.height < 65:
                continue

            fig_seq += 1
            fig_id = f"p{pdf_page_num:03d}_fig{fig_seq:02d}"
            kind_label = "formula_image" if is_small_formula else ("chart" if is_chart else "diagram")
            img_rel = f"assets/figures/{fig_id}.png"
            fw, fh = _render_clip_png(page, f_rect, job_dir / img_rel, dpi=crop_dpi, padding=8.0)

            # OCR direcionado na região da figura/diagrama em páginas mistas (evita duplicar texto nativo)
            fig_ocr_text = ""
            fig_ocr_status = "not_needed"
            fig_ocr_note: Optional[str] = None
            if ocr_status.available:
                with Image.open(job_dir / img_rel) as fig_pil:
                    ocr_res = self._ocr_service.ocr_image(fig_pil, psm=6)
                if ocr_res.error:
                    fig_ocr_status = "error"
                    fig_ocr_note = ocr_res.error
                else:
                    fig_ocr_text = _deduplicate_ocr_against_native(ocr_res.text, native_text)
                    fig_ocr_status = "completed"
                    fig_ocr_note = ocr_res.warning
                    if fig_ocr_text:
                        page_ocr_used = True
            else:
                fig_ocr_status = "unavailable"
                fig_ocr_note = ocr_status.message
                ocr_needed_but_unavailable = True

            needs_review = kind_label in ("formula_image", "chart")
            review_reason = None
            if kind_label == "formula_image":
                review_reason = "Fórmula em imagem detectada; conferência visual recomendada para símbolos e expoentes."
            elif kind_label == "chart":
                review_reason = "Gráfico/curva detectado; leitura numérica automática é incerta, conferir pela imagem."

            fig_entry = {
                "id": fig_id,
                "pdf_page": pdf_page_num,
                "printed_page": printed_page,
                "kind": kind_label,
                "caption": caption_text,
                "notes": fig_notes,
                "image_file": img_rel,
                "width_px": fw,
                "height_px": fh,
                "ocr_status": fig_ocr_status,
                "ocr_text": fig_ocr_text,
                "ocr_note": fig_ocr_note,
                "needs_visual_review": needs_review,
                "review_reason": review_reason,
                "bbox": [round(c, 1) for c in (f_rect.x0, f_rect.y0, f_rect.x1, f_rect.y1)],
            }
            figures_out.append(fig_entry)

            if needs_review:
                visual_review_items.append(
                    {
                        "kind": kind_label,
                        "id": fig_id,
                        "pdf_page": pdf_page_num,
                        "printed_page": printed_page,
                        "caption": caption_text,
                        "reason": review_reason,
                        "image_file": img_rel,
                    }
                )

        # 6b. Figuras ou gráficos puramente vetoriais (quando há legenda Figura/Gráfico sem imagem raster associada)
        unmatched_fig_captions = [
            (idx, cap) for idx, cap in enumerate(captions) if cap["kind"] == "figure" and idx not in used_caption_indices
        ]
        if unmatched_fig_captions:
            drawing_rects = []
            for d in page.get_drawings():
                dr = fitz.Rect(d["rect"])
                if dr.width < 2 and dr.height < 2:
                    continue
                if any(tb.contains(dr) for tb in table_bboxes):
                    continue
                if dr.y1 < p_rect.height * 0.08 or dr.y0 > p_rect.height * 0.92:
                    continue
                drawing_rects.append(dr)
            vector_clusters = _merge_nearby_rects(drawing_rects, gap=14.0)
            vector_clusters = [r for r in vector_clusters if r.width >= 60 and r.height >= 45]

            for idx, cap in unmatched_fig_captions:
                c_rect = cap["bbox"]
                # Escolhe o cluster vetorial mais próximo acima da legenda
                best_cluster: Optional[fitz.Rect] = None
                best_dist = 999999.0
                for cl in vector_clusters:
                    if cl.y1 <= c_rect.y0 + 15:
                        dist = c_rect.y0 - cl.y1
                        if dist <= 120 and dist < best_dist:
                            best_dist = dist
                            best_cluster = cl
                if best_cluster is None:
                    continue
                used_caption_indices.add(idx)
                fig_seq += 1
                fig_id = f"p{pdf_page_num:03d}_fig{fig_seq:02d}"
                is_chart = bool(re.search(r"\b(?:gr[áa]fico|curva|[áa]baco)\b", cap["text"], re.IGNORECASE))
                kind_label = "chart" if is_chart else "vector_diagram"
                img_rel = f"assets/figures/{fig_id}.png"
                fw, fh = _render_clip_png(page, best_cluster, job_dir / img_rel, dpi=crop_dpi, padding=10.0)
                needs_review = is_chart
                reason = (
                    "Gráfico/curva vetorial; leitura numérica automática é incerta, conferir pela imagem."
                    if is_chart
                    else None
                )
                figures_out.append(
                    {
                        "id": fig_id,
                        "pdf_page": pdf_page_num,
                        "printed_page": printed_page,
                        "kind": kind_label,
                        "caption": cap["text"],
                        "notes": [],
                        "image_file": img_rel,
                        "width_px": fw,
                        "height_px": fh,
                        "ocr_status": "not_needed",
                        "ocr_text": "",
                        "ocr_note": None,
                        "needs_visual_review": needs_review,
                        "review_reason": reason,
                        "bbox": [round(c, 1) for c in (best_cluster.x0, best_cluster.y0, best_cluster.x1, best_cluster.y1)],
                    }
                )
                if needs_review:
                    visual_review_items.append(
                        {
                            "kind": kind_label,
                            "id": fig_id,
                            "pdf_page": pdf_page_num,
                            "printed_page": printed_page,
                            "caption": cap["text"],
                            "reason": reason,
                            "image_file": img_rel,
                        }
                    )

        # 7. Alertas de fórmulas/símbolos incertos no texto nativo (fora de tabelas já sinalizadas)
        vis_seq = 0
        for f_alert in formula_alerts:
            a_rect: fitz.Rect = f_alert["bbox"]
            if any(tb.intersects(a_rect) for tb in table_bboxes):
                continue
            vis_seq += 1
            vis_id = f"p{pdf_page_num:03d}_vis{vis_seq:02d}"
            vis_rel = f"assets/visuals/{vis_id}.png"
            _render_clip_png(page, a_rect, job_dir / vis_rel, dpi=crop_dpi, padding=12.0)
            visual_review_items.append(
                {
                    "kind": "formula",
                    "id": vis_id,
                    "pdf_page": pdf_page_num,
                    "printed_page": printed_page,
                    "snippet": f_alert["snippet"],
                    "reason": f_alert["reason"],
                    "image_file": vis_rel,
                }
            )

        # 8. Grava Markdown individual da página
        page_md_rel = f"pages/page_{pdf_page_num:03d}.md"
        md_lines = [
            f"## Página PDF {pdf_page_num} (Página impressa: {printed_display})",
            "",
            f"- **Tipo da página:** `{page_type}`",
            f"- **Imagem da página:** [{page_img_rel}](../{page_img_rel})",
        ]
        if headings:
            md_lines.append(f"- **Títulos/Seções:** {' | '.join(headings)}")
        if captions:
            md_lines.append(f"- **Legendas:** {' | '.join(c['text'] for c in captions)}")
        if page_ocr_note:
            md_lines.append(f"- **Aviso de OCR:** {page_ocr_note}")
        md_lines.append("")

        if native_text:
            md_lines.append("### Texto nativo extraído")
            md_lines.append("")
            md_lines.append(native_text)
            md_lines.append("")

        if page_ocr_text:
            md_lines.append("### Texto reconhecido por OCR (página escaneada)")
            md_lines.append("")
            md_lines.append(page_ocr_text)
            md_lines.append("")

        if figures_out:
            md_lines.append("### Figuras, diagramas e elementos visuais")
            md_lines.append("")
            for fig in figures_out:
                cap_title = fig["caption"] or f"Elemento visual ({fig['kind']})"
                md_lines.append(f"- **{fig['id']}** — {cap_title}")
                md_lines.append(f"  - Imagem: [{fig['image_file']}](../{fig['image_file']}) ({fig['width_px']}x{fig['height_px']} px)")
                if fig["notes"]:
                    md_lines.append(f"  - Notas associadas: {' | '.join(fig['notes'])}")
                if fig["ocr_text"]:
                    indented_ocr = fig["ocr_text"].replace("\n", " / ")
                    md_lines.append(f"  - Texto OCR da figura: `{indented_ocr}`")
                elif fig["ocr_status"] == "unavailable":
                    md_lines.append("  - OCR da figura: indisponível no ambiente atual — consulte a imagem recortada.")
                if fig["needs_visual_review"] and fig["review_reason"]:
                    md_lines.append(f"  - **Conferência visual recomendada:** {fig['review_reason']}")
            md_lines.append("")

        if tables_out:
            md_lines.append("### Tabelas detectadas")
            md_lines.append("")
            for tab in tables_out:
                cap_title = tab["caption"] or f"Tabela {tab['id']}"
                md_lines.append(f"- **{tab['id']}** — {cap_title}")
                if tab["context_notes"]:
                    md_lines.append(f"  - Contexto: {' | '.join(tab['context_notes'])}")
                md_lines.append(f"  - Imagem legível: [{tab['image_file']}](../{tab['image_file']})")
                if tab["structured_export_available"]:
                    md_lines.append(
                        f"  - Estrutura ({tab['rows']}x{tab['cols']}, confiança `{tab['confidence']}`): "
                        f"[HTML](../{tab['html_file']}) | [CSV](../{tab['csv_file']})"
                    )
                else:
                    md_lines.append("  - **Extração estruturada indisponível/incerta:** utilize a imagem da tabela para conferência visual.")
                if tab["needs_visual_review"] and tab["review_reasons"]:
                    md_lines.append(f"  - **Conferência visual recomendada:** {'; '.join(tab['review_reasons'])}")
            md_lines.append("")

        if visual_review_items:
            formula_only = [v for v in visual_review_items if v["kind"] == "formula"]
            if formula_only:
                md_lines.append("### Alertas de fórmulas e símbolos para conferência visual")
                md_lines.append("")
                for item in formula_only:
                    md_lines.append(
                        f"- **{item['id']}**: {item['reason']} Trecho: `{item.get('snippet', '')}` "
                        f"([recorte](../{item['image_file']}))"
                    )
                md_lines.append("")

        (job_dir / page_md_rel).write_text("\n".join(md_lines), encoding="utf-8")

        combined_text = "\n".join(p for p in [native_text, page_ocr_text] if p).strip()
        preview = _clean_extracted_line(combined_text.replace("\n", " "))[:360]
        # Texto compacto indexado para busca rápida por API sem precisar ler todos os .md do disco
        search_corpus_parts = [
            combined_text[:3000],
            " ".join(headings),
            " ".join(c["text"] for c in captions),
            " ".join(f.get("ocr_text") or "" for f in figures_out),
        ]
        search_text = _clean_extracted_line(" ".join(search_corpus_parts).replace("\n", " "))[:3500]

        index_entry = {
            "pdf_page": pdf_page_num,
            "printed_page": printed_page,
            "printed_page_status": printed_info.get("status", "unknown"),
            "printed_page_confidence": printed_info.get("confidence", "none"),
            "status": "ok",
            "page_type": page_type,
            "native_char_count": len(native_text),
            "ocr_used": page_ocr_used,
            "ocr_status": page_ocr_status,
            "ocr_note": page_ocr_note,
            "background_images_ignored": ignored_bg_on_page,
            "headings": headings,
            "captions": [c["text"] for c in captions],
            "markdown_file": page_md_rel,
            "image_file": page_img_rel,
            "image_size_px": [page_img_w, page_img_h],
            "tables": tables_out,
            "figures": figures_out,
            "visual_review_items": visual_review_items,
            "text_preview": preview,
            "search_text": search_text,
        }

        return {
            "index_entry": index_entry,
            "tables": tables_out,
            "figures": figures_out,
            "visual_review_items": visual_review_items,
            "ocr_needed_but_unavailable": ocr_needed_but_unavailable,
        }

    def _write_consolidated_markdown(
        self,
        job_dir: Path,
        original_filename: str,
        total_pages: int,
        ocr_status: OCRStatus,
        failed_pages: List[dict],
        summary: dict,
        pages_index: List[dict],
    ) -> None:
        doc_md_path = job_dir / "document.md"
        with doc_md_path.open("w", encoding="utf-8") as out:
            out.write(f"# Pacote para Agentes — {original_filename}\n\n")
            out.write(f"- **Total de páginas no PDF:** {total_pages}\n")
            out.write(f"- **Páginas processadas com sucesso:** {summary['pages_ok']}\n")
            out.write(f"- **Páginas com falha parcial:** {summary['pages_error']}\n")
            out.write(f"- **Tabelas detectadas:** {summary['tables_total']} (estruturadas: {summary['tables_structured']}, somente imagem: {summary['tables_visual_only']})\n")
            out.write(f"- **Figuras/diagramas recortados:** {summary['figures_total']}\n")
            out.write(f"- **Itens sinalizados para conferência visual:** {summary['visual_review_items']}\n")
            out.write(f"- **OCR local:** {ocr_status.message}\n")
            out.write("- **PDF original preservado:** `source.pdf`\n")
            out.write("- **Índice pesquisável:** `index.json`\n\n")

            if failed_pages:
                out.write("## Falhas Parciais Registradas\n\n")
                for fp in failed_pages:
                    out.write(
                        f"- Página PDF {fp['pdf_page']} (impressa: {fp.get('printed_page') or 'desconhecida'}): {fp['error']}\n"
                    )
                out.write("\n")

            out.write("---\n\n")

            for entry in pages_index:
                md_rel = entry.get("markdown_file")
                if not md_rel:
                    continue
                md_file = job_dir / md_rel
                if md_file.exists():
                    # Ajusta links relativos de `../assets/...` e `../pages/...` para a raiz do pacote
                    content = md_file.read_text(encoding="utf-8")
                    content = content.replace("](../pages/", "](pages/").replace("](../assets/", "](assets/")
                    out.write(content)
                    out.write("\n---\n\n")

    def _write_agent_readme(self, job_dir: Path, status: dict, index_payload: dict) -> None:
        readme = f"""# Guia de Consulta para Agentes — {status['original_filename']}

Este pacote foi preparado pelo **DocMerge** para consulta reutilizável por agentes (incluindo uso no Paperclip) sem necessidade de renderizar o PDF original.

## Estrutura do Pacote

- `index.json`: índice pesquisável completo contendo o mapeamento entre **página do PDF** (`pdf_page`) e **página impressa** (`printed_page`), títulos, legendas, tabelas, figuras, alertas de conferência visual e eventuais falhas parciais.
- `document.md`: texto completo consolidado em Markdown dividido em blocos por página.
- `pages/page_XXX.md`: texto e referências individuais de cada página.
- `pages/page_XXX.png`: imagem legível de cada página inteira.
- `assets/figures/`: recortes em alta resolução de figuras, diagramas, gráficos e fórmulas em imagem (acompanhados de legenda e texto OCR quando disponível).
- `assets/tables/`: recortes PNG legíveis das tabelas e, quando a extração estruturada for confiável, as versões estruturadas `.html` (preservando `rowspan`/`colspan`) e `.csv` (cabeçalhos compostos por coluna).
- `assets/visuals/`: recortes de regiões sinalizadas para conferência visual (como símbolos ou fórmulas incertas).
- `source.pdf`: cópia intacta do PDF original enviado.

## Fluxo Recomendado de Consulta

1. Pesquise termos, títulos, legendas ou números de página (PDF ou impressa) em `index.json`.
2. Abra `pages/page_XXX.md` para ler o conteúdo completo da página localizada.
3. Para tabelas, consulte o `.csv` ou `.html` quando `structured_export_available: true`; se `needs_visual_review: true`, confira o `.png` correspondente.
4. Para diagramas, circuitos, esquemas e gráficos, consulte diretamente o recorte em `assets/figures/` ou a página inteira em `pages/page_XXX.png`.
"""
        (job_dir / "README_AGENTE.md").write_text(readme, encoding="utf-8")

    def _build_zip_archive(self, job_dir: Path) -> Path:
        zip_path = job_dir / "package.zip"
        tmp_zip = job_dir / ".package.zip.tmp"
        try:
            with zipfile.ZipFile(tmp_zip, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                for path in sorted(job_dir.rglob("*")):
                    if not path.is_file():
                        continue
                    rel = path.relative_to(job_dir).as_posix()
                    if rel in ("job_status.json", "package.zip", ".package.zip.tmp"):
                        continue
                    zf.write(path, arcname=rel)
            os.replace(tmp_zip, zip_path)
            return zip_path
        finally:
            if tmp_zip.exists():
                try:
                    tmp_zip.unlink()
                except OSError:
                    pass


# Instância padrão compartilhada pelo roteador FastAPI
agent_prep_manager = AgentPrepManager()
