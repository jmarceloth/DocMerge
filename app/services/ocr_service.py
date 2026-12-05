"""
OCR Service - Extração local de texto em imagens com foco em português (pt-BR).

Suporta primariamente o Tesseract OCR local (via CLI, sem dependências Python
obrigatórias adicionais e 100% compatível com Linux ARM64 e Windows), com
fallback opcional para rapidocr-onnxruntime caso instalado no ambiente.
Quando nenhuma dependência local de OCR está disponível, reporta diagnóstico
claro sem interromper o processamento visual e nativo do PDF.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

from PIL import Image, ImageOps


@dataclass
class OCRStatus:
    """Estado de disponibilidade do OCR no ambiente atual."""

    available: bool
    engine: Optional[str] = None
    binary_path: Optional[str] = None
    languages: List[str] = field(default_factory=list)
    portuguese_available: bool = False
    selected_lang: Optional[str] = None
    message: str = ""

    def to_dict(self) -> dict:
        return {
            "available": self.available,
            "engine": self.engine,
            "languages": list(self.languages),
            "portuguese_available": self.portuguese_available,
            "selected_lang": self.selected_lang,
            "message": self.message,
        }


@dataclass
class OCRResult:
    """Resultado de uma operação de OCR em uma imagem ou região."""

    text: str
    used_engine: Optional[str] = None
    language: Optional[str] = None
    warning: Optional[str] = None
    error: Optional[str] = None


def _find_tesseract_binary() -> Optional[str]:
    """Localiza o executável do Tesseract no ambiente."""
    env_cmd = (os.getenv("TESSERACT_CMD") or "").strip()
    if env_cmd:
        if os.path.isfile(env_cmd):
            return env_cmd
        resolved = shutil.which(env_cmd)
        if resolved:
            return resolved

    in_path = shutil.which("tesseract")
    if in_path:
        return in_path

    common_paths = [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        "/usr/bin/tesseract",
        "/usr/local/bin/tesseract",
    ]
    local_app_data = os.getenv("LOCALAPPDATA")
    if local_app_data:
        common_paths.append(str(Path(local_app_data) / "Programs" / "Tesseract-OCR" / "tesseract.exe"))
        common_paths.append(str(Path(local_app_data) / "Tesseract-OCR" / "tesseract.exe"))

    for candidate in common_paths:
        if os.path.isfile(candidate):
            return candidate
    return None


def _list_tesseract_languages(binary_path: str) -> List[str]:
    """Lista os códigos de idiomas disponíveis no Tesseract."""
    try:
        proc = subprocess.run(
            [binary_path, "--list-langs"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        raw_output = (proc.stdout or "") + "\n" + (proc.stderr or "")
        langs: List[str] = []
        for line in raw_output.splitlines():
            token = line.strip()
            if not token or token.lower().startswith("list of available languages") or ":" in token or " " in token:
                continue
            if token not in langs:
                langs.append(token)
        return langs
    except Exception:
        return []


def _prepare_image_for_ocr(image: Image.Image) -> Image.Image:
    """Prepara uma imagem PIL para melhor legibilidade de rótulos e acentos no OCR."""
    if image.mode == "RGBA":
        bg = Image.new("RGB", image.size, (255, 255, 255))
        bg.paste(image, mask=image.split()[3])
        work = bg
    elif image.mode not in ("RGB", "L"):
        work = image.convert("RGB")
    else:
        work = image.copy()

    # Imagens muito pequenas (ex.: fórmulas ou recortes com rótulos) beneficiam de upscaling
    w, h = work.size
    if max(w, h) < 900 and min(w, h) > 0:
        scale = min(2.0, 900.0 / max(w, h))
        if scale > 1.15:
            work = work.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)

    # Adicionar pequena borda branca para evitar texto encostado na extremidade
    work = ImageOps.expand(work, border=12, fill=(255, 255, 255) if work.mode == "RGB" else 255)
    return work


class OCRService:
    """
    Serviço local de OCR com detecção automática de disponibilidade.

    Permite injeção de um callable `custom_backend(image: Image.Image, lang: str) -> str`
    para testes automatizados determinísticos.
    """

    def __init__(
        self,
        preferred_lang: Optional[str] = None,
        timeout_seconds: int = 30,
        custom_backend: Optional[Callable[[Image.Image, str], str]] = None,
        custom_status: Optional[OCRStatus] = None,
    ) -> None:
        self.preferred_lang = (preferred_lang or os.getenv("AGENT_PREP_OCR_LANG", "por")).strip() or "por"
        self.timeout_seconds = max(5, int(timeout_seconds))
        self._custom_backend = custom_backend
        self._custom_status = custom_status
        self._rapidocr_instance = None
        self._cached_status: Optional[OCRStatus] = None

    def get_status(self, refresh: bool = False) -> OCRStatus:
        """Retorna o status detalhado do OCR local."""
        if self._custom_status is not None:
            return self._custom_status
        if self._custom_backend is not None:
            return OCRStatus(
                available=True,
                engine="custom",
                languages=["por"],
                portuguese_available=True,
                selected_lang=self.preferred_lang,
                message="OCR local configurado (backend customizado).",
            )
        if self._cached_status is not None and not refresh:
            return self._cached_status

        tesseract_bin = _find_tesseract_binary()
        if tesseract_bin:
            langs = _list_tesseract_languages(tesseract_bin)
            has_por = "por" in langs
            has_eng = "eng" in langs
            if has_por and has_eng and self.preferred_lang == "por":
                selected = "por+eng"
                msg = "OCR local ativo via Tesseract (idiomas: por+eng)."
            elif has_por:
                selected = "por"
                msg = "OCR local ativo via Tesseract (idioma: por)."
            elif self.preferred_lang in langs:
                selected = self.preferred_lang
                msg = f"OCR local ativo via Tesseract (idioma: {selected})."
            elif has_eng:
                selected = "eng"
                msg = (
                    "Tesseract encontrado, mas o pacote de idioma português ('por') não está instalado. "
                    "Usando 'eng' como fallback; instale 'tesseract-ocr-por' para melhor reconhecimento de acentos."
                )
            elif langs:
                selected = langs[0]
                msg = (
                    f"Tesseract encontrado sem idioma 'por'; usando '{selected}'. "
                    "Instale 'tesseract-ocr-por' para OCR em português."
                )
            else:
                selected = self.preferred_lang
                msg = (
                    "Tesseract encontrado, mas não foi possível listar idiomas instalados. "
                    "Verifique a instalação dos arquivos tessdata ('por')."
                )

            self._cached_status = OCRStatus(
                available=True,
                engine="tesseract",
                binary_path=tesseract_bin,
                languages=langs,
                portuguese_available=has_por,
                selected_lang=selected,
                message=msg,
            )
            return self._cached_status

        # Fallback opcional: rapidocr_onnxruntime caso instalado no ambiente
        try:
            import rapidocr_onnxruntime  # type: ignore  # noqa: F401

            self._cached_status = OCRStatus(
                available=True,
                engine="rapidocr",
                languages=["latin"],
                portuguese_available=True,
                selected_lang="latin",
                message="OCR local ativo via RapidOCR (ONNX Runtime).",
            )
            return self._cached_status
        except Exception:
            pass

        self._cached_status = OCRStatus(
            available=False,
            engine=None,
            binary_path=None,
            languages=[],
            portuguese_available=False,
            selected_lang=None,
            message=(
                "Dependência local de OCR indisponível neste ambiente. "
                "Para habilitar OCR em português, instale 'tesseract-ocr' e 'tesseract-ocr-por' "
                "(no Linux/Docker) ou instale o Tesseract-OCR com idioma 'por' e configure a variável TESSERACT_CMD. "
                "O texto nativo, as tabelas estruturadas e todas as imagens das páginas e figuras continuam sendo gerados normalmente."
            ),
        )
        return self._cached_status

    def ocr_image(self, image: Image.Image, psm: int = 6) -> OCRResult:
        """Executa OCR na imagem informada usando o backend local disponível."""
        status = self.get_status()
        if not status.available:
            return OCRResult(
                text="",
                used_engine=None,
                language=None,
                warning=status.message,
            )

        prepared = _prepare_image_for_ocr(image)
        try:
            if self._custom_backend is not None:
                text = self._custom_backend(prepared, status.selected_lang or self.preferred_lang)
                return OCRResult(
                    text=(text or "").strip(),
                    used_engine=status.engine,
                    language=status.selected_lang or self.preferred_lang,
                )

            if status.engine == "tesseract" and status.binary_path:
                return self._run_tesseract(prepared, status, psm=psm)

            if status.engine == "rapidocr":
                return self._run_rapidocr(prepared, status)

            return OCRResult(text="", warning=status.message)
        except subprocess.TimeoutExpired:
            return OCRResult(
                text="",
                used_engine=status.engine,
                language=status.selected_lang,
                error=f"Tempo limite excedido ({self.timeout_seconds}s) ao executar OCR na imagem.",
            )
        except Exception as exc:
            return OCRResult(
                text="",
                used_engine=status.engine,
                language=status.selected_lang,
                error=f"Falha ao executar OCR ({type(exc).__name__}): {exc}",
            )
        finally:
            try:
                prepared.close()
            except Exception:
                pass

    def _run_tesseract(self, image: Image.Image, status: OCRStatus, psm: int = 6) -> OCRResult:
        tmp_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                tmp_path = tmp.name
                image.save(tmp, format="PNG")

            cmd = [
                status.binary_path,
                tmp_path,
                "stdout",
                "--psm",
                str(psm),
            ]
            if status.selected_lang:
                cmd.extend(["-l", status.selected_lang])

            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_seconds,
                check=False,
            )
            if proc.returncode != 0:
                stderr_msg = (proc.stderr or "").strip()
                return OCRResult(
                    text="",
                    used_engine="tesseract",
                    language=status.selected_lang,
                    error=f"Tesseract retornou código {proc.returncode}: {stderr_msg[:240]}",
                )

            warning = None
            if not status.portuguese_available:
                warning = (
                    "OCR executado sem o pacote de idioma 'por'; verifique acentos e caracteres especiais na imagem."
                )

            return OCRResult(
                text=(proc.stdout or "").strip(),
                used_engine="tesseract",
                language=status.selected_lang,
                warning=warning,
            )
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _run_rapidocr(self, image: Image.Image, status: OCRStatus) -> OCRResult:
        if self._rapidocr_instance is None:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore

            self._rapidocr_instance = RapidOCR()

        buf = io.BytesIO()
        image.save(buf, format="PNG")
        result, _ = self._rapidocr_instance(buf.getvalue())
        lines = []
        if result:
            for item in result:
                if len(item) >= 2 and item[1]:
                    lines.append(str(item[1]).strip())
        return OCRResult(
            text="\n".join(lines).strip(),
            used_engine="rapidocr",
            language=status.selected_lang,
        )
