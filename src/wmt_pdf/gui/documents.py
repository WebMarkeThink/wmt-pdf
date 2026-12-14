"""Documenti aperti nell'interfaccia: versioni (annulla e ripeti), salvataggio, file recenti."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import re
import shutil
import sys
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from wmt_pdf.i18n import t
from wmt_pdf.source import CliError

MAX_RECENT = 15
MAX_VERSIONS = 50


@dataclass
class Document:
    id: str
    name: str
    path: Path | None  # file sul disco (finestra nativa); None se caricato dal browser
    versions: list[str] = field(default_factory=list)  # id dei file nella cartella di lavoro
    index: int = 0
    saved_index: int = 0
    origin: str | None = None  # file caricato da cui è stato aperto: non è del documento, resta alla chiusura
    pending_fields: int = 0  # campi scritti nella pagina e non ancora applicati (li tiene l'interfaccia)


def _recent_path() -> Path:
    from wmt_pdf.trust import cache_dir

    return cache_dir() / "recenti.json"


def _settings_path() -> Path:
    from wmt_pdf.trust import cache_dir

    return cache_dir() / "impostazioni.json"


def settings() -> dict:
    """Impostazioni dell'interfaccia (lingua, controllo degli aggiornamenti); le mancanti hanno il valore di default."""
    from wmt_pdf.i18n import normalize, system_language

    try:
        data = json.loads(_settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    update_check = data.get("update_check", True)
    auto_ocr = data.get("auto_ocr", False)
    return {
        "language": normalize(data.get("language")) or normalize(os.environ.get("WPDF_LANG")) or system_language(),
        "update_check": update_check if isinstance(update_check, bool) else True,
        "auto_ocr": auto_ocr if isinstance(auto_ocr, bool) else False,
    }


def save_settings(values: dict) -> dict:
    from wmt_pdf.i18n import normalize

    current = settings()
    language = normalize(values.get("language"))
    if values.get("language") is not None and language is None:
        raise ValueError(t("lingua non disponibile"))
    if language:
        current["language"] = language
    if "update_check" in values:
        if not isinstance(values["update_check"], bool):
            raise ValueError(t("impostazione non valida: update_check"))
        current["update_check"] = values["update_check"]
    if "auto_ocr" in values:
        if not isinstance(values["auto_ocr"], bool):
            raise ValueError(t("impostazione non valida: auto_ocr"))
        current["auto_ocr"] = values["auto_ocr"]
    target = _settings_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(current, indent=1), encoding="utf-8")
    return current


def recent() -> list[dict]:
    try:
        items = json.loads(_recent_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    result = []
    for item in items if isinstance(items, list) else []:
        path = Path(str(item.get("path", "")))
        # I file spostati o cancellati spariscono dall'elenco. Quelli in rete restano senza controllarli: un NAS
        # spento farebbe aspettare l'elenco a ogni apertura.
        if _is_network(str(path)) or path.is_file():
            result.append({"path": str(path), "name": path.name, "opened": item.get("opened")})
    return result[:MAX_RECENT]


def remember(path: Path) -> None:
    items = [r for r in recent() if Path(r["path"]) != path]
    items.insert(0, {"path": str(path), "name": path.name,
                     "opened": dt.datetime.now().astimezone().isoformat(timespec="seconds")})
    target = _recent_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(items[:MAX_RECENT], ensure_ascii=False, indent=1), encoding="utf-8")


def forget(path: str) -> None:
    items = [r for r in recent() if r["path"] != path]
    target = _recent_path()
    if target.parent.exists():
        target.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")


def _is_network(text: str) -> bool:
    """Percorso di rete: \\\\server\\cartella in tutte le grafie (anche con / mescolate) o unità mappata in rete."""
    if text.startswith(("\\\\", "//")):
        return True
    if sys.platform != "win32":
        return False
    import ntpath

    drive = ntpath.splitdrive(text.replace("/", "\\"))[0]
    if drive.startswith("\\\\"):
        return True
    if len(drive) == 2 and drive[1] == ":":
        import ctypes

        DRIVE_REMOTE = 4
        return ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == DRIVE_REMOTE  # type: ignore[attr-defined]
    return False


def _plain(text: str) -> str:
    """Il percorso, se ha una delle forme che dà una finestra «Apri» (C:\\… o \\\\server\\cartella\\… su Windows,
    /… altrove); altrimenti ValueError, senza toccare il disco. Le forme speciali di Windows (\\\\?\\, \\\\.\\,
    \\??\\) passano dal sistema senza i suoi controlli e possono portare in rete: mai."""
    if sys.platform != "win32":
        if not text.startswith("/"):
            raise ValueError(t("percorso non valido"))
        return text
    text = text.replace("/", "\\")
    if text.startswith("\\\\"):
        server, _, rest = text[2:].partition("\\")
        share = rest.partition("\\")[0]
        if server and share and server not in ("?", "."):
            return text
    elif re.match(r"[A-Za-z]:\\", text):
        return text
    raise ValueError(t("percorso non valido"))


def _path_key(raw_path) -> str:
    """Chiave per confrontare due percorsi. In rete senza resolve(): seguirebbe il percorso, quindi contatterebbe il
    server prima di sapere se l'utente l'ha scelto."""
    text = _plain(str(raw_path or ""))
    if _is_network(text):
        return os.path.normcase(os.path.normpath(text))
    return os.path.normcase(str(Path(text).resolve()))


def check_local_path(raw_path: str, for_open: bool, network_ok: bool = False) -> Path:
    """Percorsi assoluti. Quelli di rete (NAS, cartelle condivise) solo se scelti dall'utente (`network_ok`): su
    Windows aprirli invia le credenziali al server, che quindi deve essere quello voluto, non uno indicato da altri."""
    text = str(raw_path or "")
    if not text or (_is_network(text) and not network_ok):
        raise ValueError(t("percorsi di rete non ammessi"))
    path = Path(_plain(text))
    if not path.is_absolute():
        raise ValueError(t("percorso non valido"))
    if for_open:
        if path.suffix.lower() not in (".pdf", ".p7m"):
            raise ValueError(t("si aprono solo file PDF o p7m"))
        if not path.is_file():
            raise ValueError(t("file non trovato"))
    return path


class DocumentStore:
    def __init__(self, server):
        self.server = server
        self.docs: dict[str, Document] = {}
        self.lock = threading.RLock()  # il server risponde in parallelo: le versioni cambiano una alla volta
        # Percorsi che l'utente ha scelto nelle finestre di dialogo (o tra i recenti): solo questi si leggono o
        # scrivono. Così nemmeno un altro programma che conosca l'indirizzo locale può usare file a piacere.
        self.allowed: set[str] = set()

    def allow(self, path: str) -> None:
        self.allowed.add(_path_key(path))

    def _is_allowed(self, path) -> bool:
        key = _path_key(path)  # ValueError per un percorso di forma non ammessa: prima di toccare il disco
        if key in self.allowed:
            return True
        for item in recent():
            try:
                if _path_key(item["path"]) == key:
                    return True
            except ValueError:
                continue  # voce dei recenti scritta a mano o da una versione vecchia
        return False

    def get(self, doc_id: str) -> Document:
        doc = self.docs.get(doc_id) if isinstance(doc_id, str) else None
        if doc is None:
            raise ValueError(t("documento sconosciuto"))
        return doc

    def open_file(self, file_id: str) -> Document:
        path = self.server.resolve(file_id)
        doc = Document(uuid.uuid4().hex, path.name, None, [file_id], origin=file_id)
        self.docs[doc.id] = doc
        return doc

    def open_path(self, raw_path: str) -> Document:
        chosen = self._is_allowed(raw_path)  # prima di toccare il disco, o la rete
        path = check_local_path(raw_path, for_open=True, network_ok=chosen)
        if not chosen:
            raise ValueError(t("file non scelto dalla finestra «Apri» né tra i recenti"))
        with path.open("rb") as f:
            head = f.read(1024)
        if path.suffix.lower() == ".pdf" and b"%PDF" not in head:
            raise ValueError(t("il file non è un PDF"))
        if path.stat().st_size > 500 * 1024 * 1024:
            raise ValueError(t("file troppo grande"))
        copy_dir = self.server.workdir / "file" / uuid.uuid4().hex
        copy_dir.mkdir(parents=True)
        copy = copy_dir / path.name
        shutil.copyfile(path, copy)  # si lavora su una copia: l'originale cambia solo con «Salva»
        info = self.server.register(copy)
        doc = Document(uuid.uuid4().hex, path.name, path, [info["id"]])
        self.docs[doc.id] = doc
        remember(path)
        return doc

    def close(self, doc: Document) -> None:
        """Chiude il documento: le sue versioni nella cartella di lavoro non servono più."""
        self.docs.pop(doc.id, None)
        for file_id in doc.versions:
            if file_id != doc.origin:
                self.server.discard(file_id)

    def current(self, doc: Document) -> Path:
        return self.server.resolve(doc.versions[doc.index])

    def state(self, doc: Document) -> dict:
        import pikepdf

        from wmt_pdf.source import PDFIUM_LOCK, load_source

        try:
            source = load_source(self.current(doc))
            # Le pagine con pikepdf: pdfium va usato da un thread alla volta e un comando in corso (un OCR) lo tiene
            # occupato a lungo; contarle non deve aggiungere quell'attesa. pdfium solo se pikepdf non lo legge.
            try:
                with pikepdf.open(io.BytesIO(source.data)) as pdf:
                    pages = len(pdf.pages)
            except pikepdf.PasswordError:
                pages = 0
            except pikepdf.PdfError:
                with PDFIUM_LOCK:
                    pdf = source.open()
                    pages = len(pdf)
                    pdf.close()
        except CliError:
            pages = 0
        return {
            "id": doc.id, "name": doc.name, "path": str(doc.path) if doc.path else None,
            "file_id": doc.versions[doc.index], "pages": pages,
            "can_undo": doc.index > 0, "can_redo": doc.index < len(doc.versions) - 1,
            "modified": doc.index != doc.saved_index, "version": doc.index + 1,
        }

    def push(self, doc: Document, file_id: str) -> None:
        """Nuova versione dopo una modifica: le versioni «ripetibili» oltre la corrente si perdono, come ovunque."""
        if doc.saved_index > doc.index:
            doc.saved_index = -1  # la versione salvata era tra quelle annullate: ora nessuna corrisponde al file
        for dropped in doc.versions[doc.index + 1:]:
            self.server.discard(dropped)
        doc.versions = doc.versions[: doc.index + 1] + [file_id]
        if len(doc.versions) > MAX_VERSIONS:
            drop = len(doc.versions) - MAX_VERSIONS
            for dropped in doc.versions[:drop]:
                self.server.discard(dropped)
            doc.versions = doc.versions[drop:]
            doc.saved_index -= drop
        doc.index = len(doc.versions) - 1

    def undo(self, doc: Document) -> None:
        if doc.index > 0:
            doc.index -= 1

    def redo(self, doc: Document) -> None:
        if doc.index < len(doc.versions) - 1:
            doc.index += 1

    def save(self, doc: Document, raw_path: str | None) -> Path:
        if raw_path:
            chosen = self._is_allowed(raw_path)
            target = check_local_path(raw_path, for_open=False, network_ok=chosen)
            if not chosen:
                raise ValueError(t("percorso non scelto dalla finestra «Salva con nome»"))
            if target.suffix.lower() != ".pdf":
                target = target.with_name(target.name + ".pdf")
        elif doc.path is not None:
            if doc.path.suffix.lower() != ".pdf":
                # Un .p7m è una busta firmata: riscriverlo con il PDF modificato cancellerebbe la firma.
                raise ValueError(t("il documento viene da un file firmato (.p7m): usa «Salva con nome» per un PDF nuovo"))
            target = doc.path
        else:
            raise ValueError(t("serve un percorso: usa «Salva con nome»"))
        tmp = target.with_name(f".{target.name}.wmt-pdf.tmp")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.current(doc), tmp)
            tmp.replace(target)  # sostituzione in un colpo: niente file a metà se qualcosa va storto
        except OSError as exc:
            reason = t("il file è aperto in un altro programma o è in sola lettura") \
                if isinstance(exc, PermissionError) else exc.strerror or str(exc)
            raise ValueError(t("salvataggio non riuscito: {reason}", reason=reason)) from None
        finally:
            tmp.unlink(missing_ok=True)
        doc.path, doc.name, doc.saved_index = target, target.name, doc.index
        remember(target)
        return target
