"""Negocio, almacenamiento y generación documental de Seizure Reports."""

from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from html import escape
import json
import mimetypes
import re
import shutil
import subprocess
import uuid
import zipfile
from urllib.parse import unquote, urlparse

from fastapi import HTTPException, UploadFile
from PIL import Image, ImageDraw, ImageFont
import pytesseract
from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image as RLImage, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy import or_
from sqlalchemy.orm import Session
from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.shared import Cm, Pt, RGBColor

from models.brand import Brand
from models.seizure_report import (
    SeizureAuditEvent, SeizureDocumentVersion, SeizureFile, SeizureHistory, SeizureProduct, SeizureReportBrand,
    SeizureReport, SeizureSequence, SeizureTarget,
)
from services.procedure_reference_service import assign_reference, brand_code as official_brand_code, normalize_report_type


STORAGE = Path(__file__).resolve().parent.parent / "assets" / "seizure_reports"
STORAGE.mkdir(parents=True, exist_ok=True)
TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "assets" / "seizure_templates"
PACKAGED_TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates" / "seizure_reports"
NAVY, CYAN = colors.HexColor("#172f53"), colors.HexColor("#10c5c9")
REPORT_HEADING_COLOR = colors.HexColor("#1E4459")
DISCLAIMER = (
    "The information contained in this report has been obtained through lawful and publicly available sources, "
    "in compliance with applicable regulations of the Argentine Republic, including Article 43 of the National "
    "Constitution, Law No. 25,326 on Personal Data Protection, Law No. 27,401 on Corporate Criminal Liability and "
    "related compliance standards. This report is strictly limited to the information, images, records and documents "
    "expressly included herein and is provided solely for internal compliance, intellectual property protection, "
    "risk assessment and enforcement purposes. Underlying records and working papers remain confidential."
)
BRAND_CODES = {
    "puma":"PU", "new era":"NE", "lacoste":"LC", "tommy hilfiger":"TH", "calvin klein":"CK",
    "under armour":"UA", "mlb":"MLB", "nba":"NBA", "wella company":"WC", "polo":"PRL",
    "ralph lauren":"PRL", "among us":"AU", "universal studios":"US", "lego":"LE",
    "victoria's secret":"VP", "ray ban":"RB", "chanel":"CH", "alo":"AL", "nike":"NI",
}
POLICE_AGENCIES = (
    (r"POLIC[IÍ]A\s+DE\s+LA\s+CIUDAD(?:\s+DE\s+BUENOS\s+AIRES)?", "Policía de la Ciudad de Buenos Aires"),
    (r"POLIC[IÍ]A\s+FEDERAL(?:\s+ARGENTINA)?|\bPFA\b", "Policía Federal Argentina"),
    (r"GENDARMER[IÍ]A(?:\s+NACIONAL(?:\s+ARGENTINA)?)?|\bGNA\b", "Gendarmería Nacional Argentina"),
    (r"PREFECTURA(?:\s+NAVAL(?:\s+ARGENTINA)?)?|\bPNA\b", "Prefectura Naval Argentina"),
    (r"POLIC[IÍ]A\s+DE\s+LA\s+PROVINCIA\s+DE\s+BUENOS\s+AIRES|POLIC[IÍ]A\s+BONAERENSE", "Policía de la Provincia de Buenos Aires"),
)
STATUSES = {"BORRADOR", "REVISION", "APROBACION"}
TRANSITIONS = {
    "BORRADOR": {"REVISION"},
    "REVISION": {"APROBACION"},
    "APROBACION": set(),
}
GENERAL_PHOTO_SCOPE = "__GENERAL__"
MEDIA_IMPACT_PHOTO_SCOPE = "__MEDIA_IMPACT__"
POLITICAL_IMPACT_PHOTO_SCOPE = "__POLITICAL_IMPACT__"
EXTERNAL_IMPACT_PHOTO_SCOPES = {MEDIA_IMPACT_PHOTO_SCOPE, POLITICAL_IMPACT_PHOTO_SCOPE}
OPEN_SANS_DIR = PACKAGED_TEMPLATE_DIR / "fonts"


def _register_report_fonts():
    """Registra las fuentes empaquetadas para que el PDF sea igual en producción."""
    if "OpenSans" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont("OpenSans", str(OPEN_SANS_DIR / "OpenSans-Regular.ttf")))
    if "OpenSans-Bold" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont("OpenSans-Bold", str(OPEN_SANS_DIR / "OpenSans-Bold.ttf")))
    pdfmetrics.registerFontFamily("OpenSans", normal="OpenSans", bold="OpenSans-Bold")


def _english_report_date(value):
    if not value:
        return "N/A"
    day = value.day
    suffix = "th" if 10 < day % 100 < 14 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{value.strftime('%B')} {day}{suffix}, {value.year}"


def _strip_nationality(value):
    """Quita la nacionalidad y conserva nombre, documento y demás datos útiles."""
    text = str(value or "")
    text = re.sub(
        r"\bNacionalidad\s*:?\s*(?=[,;.-])[,;.-]*\s*",
        "", text, flags=re.I,
    )
    text = re.sub(
        r"\s*,?\s*(?:de\s+)?nacionalidad\s*:?\s+[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]+\s*(?:[,;.]\s*-?)?",
        "", text, flags=re.I,
    )
    text = re.sub(
        r"\s*,?\s*(?:argentino|argentina|paraguayo|paraguaya|uruguayo|uruguaya|"
        r"brasileño|brasileña|boliviano|boliviana|chileno|chilena|peruano|peruana)",
        "", text, flags=re.I,
    )
    return re.sub(r"\s+([,;.])", r"\1", text).strip(" ,;.-")


def brand_code(name: str | None) -> str:
    return official_brand_code(name)


def _seizure_template_asset(filename: str) -> Path:
    """Devuelve un recurso empaquetado, incluso cuando /app/assets es un volumen."""
    packaged = PACKAGED_TEMPLATE_DIR / filename
    return packaged if packaged.exists() else TEMPLATE_DIR / filename


def get_report(db: Session, report_id: int) -> SeizureReport:
    report = db.query(SeizureReport).filter_by(id=report_id).first()
    if not report:
        raise HTTPException(404, "Informe de allanamiento no encontrado")
    return report


def list_reports(db, *, search=None, status=None, brand_id=None, country=None, skip=0, limit=20):
    query = db.query(SeizureReport)
    if search:
        value = f"%{search.strip()}%"
        query = query.filter(or_(SeizureReport.internal_reference.ilike(value), SeizureReport.client_case_number.ilike(value)))
    if status:
        query = query.filter(SeizureReport.status == status)
    if brand_id:
        query = query.outerjoin(SeizureReportBrand).filter(or_(
            SeizureReport.brand_id == brand_id, SeizureReportBrand.brand_id == brand_id,
        )).distinct()
    if country:
        query = query.filter(SeizureReport.country == country)
    total = query.count()
    items = query.order_by(SeizureReport.updated_at.desc()).offset(skip).limit(limit).all()
    return {"items": items, "total": total}


def audit_event(db: Session, report_id: int, user_id: int, action: str, *,
                entity_type: str = "report", entity_id: int | None = None, details=None):
    row = SeizureAuditEvent(
        report_id=report_id, user_id=user_id, action=action,
        entity_type=entity_type, entity_id=entity_id,
        details=json.dumps(details, ensure_ascii=False, default=str) if details is not None else None,
    )
    db.add(row)
    return row


def apply_payload(db: Session, report: SeizureReport, data, user_id: int):
    is_new = report.id is None
    data.report_type = normalize_report_type(data.report_type)
    scalar = data.model_dump(exclude={"targets", "products", "brand_names"})
    if not scalar.get("internal_reference") or scalar["internal_reference"].strip().casefold() in {"n/a", "na"}:
        scalar["internal_reference"] = None
    requested_names = []
    seen_names = set()
    for raw_name in data.brand_names:
        name = raw_name.strip()
        key = name.casefold()
        if name and key not in seen_names:
            requested_names.append(name)
            seen_names.add(key)
    selected_catalogue = None
    if data.brand_id:
        selected_catalogue = db.get(Brand, data.brand_id)
        if not selected_catalogue:
            raise HTTPException(422, "La marca seleccionada no existe")
        if selected_catalogue.nombre.casefold() not in seen_names:
            requested_names.insert(0, selected_catalogue.nombre)
            seen_names.add(selected_catalogue.nombre.casefold())
    catalogue = db.query(Brand).all() if requested_names else []
    catalogue_by_name = {item.nombre.casefold(): item for item in catalogue}
    resolved = [(name, catalogue_by_name.get(name.casefold())) for name in requested_names]
    primary_name, primary_brand = resolved[0] if resolved else (None, None)
    scalar["brand_id"] = primary_brand.id if primary_brand else None
    scalar["brand_name"] = primary_name
    scalar["brand_code"] = ((data.brand_code or brand_code(primary_name)).upper() if primary_name else None)
    for key, value in scalar.items():
        setattr(report, key, value)
    report.targets[:] = [SeizureTarget(**target.model_dump()) for target in data.targets]
    # La restricción única es (report_id, brand_name). En una actualización,
    # PostgreSQL puede recibir los INSERT antes que los DELETE pendientes de la
    # colección y rechazar marcas que ya pertenecían al informe. Eliminamos y
    # confirmamos esa colección antes de volver a crearla.
    if not is_new:
        db.query(SeizureReportBrand).filter(
            SeizureReportBrand.report_id == report.id
        ).delete(synchronize_session=False)
        db.flush()
        db.expire(report, ["report_brands"])
    report.report_brands = [
        SeizureReportBrand(brand_id=item.id if item else None, brand_name=name)
        for name, item in resolved
    ]
    report.products[:] = [SeizureProduct(**product.model_dump()) for product in data.products]
    report.seized_goods_total = sum(product.quantity for product in data.products)
    if is_new:
        report.generation_group = str(uuid.uuid4())
        db.add(report)
        db.flush()
        db.add(SeizureHistory(report_id=report.id, to_status="BORRADOR", comment="Borrador creado", user_id=user_id))
    audit_event(db, report.id, user_id, "REPORT_CREATED" if is_new else "REPORT_UPDATED", details={
        "targets": len(data.targets), "products": len(data.products), "brands": requested_names,
        "seized_goods_total": report.seized_goods_total,
    })
    db.commit(); db.refresh(report)
    return report


def transition(db, report, target, comment, user):
    target = target.upper()
    if target not in STATUSES or target not in TRANSITIONS.get(report.status, set()):
        raise HTTPException(409, f"Transición no permitida: {report.status} → {target}")
    if target in {"REVISION", "APROBACION"}:
        missing = []
        photos = [row for row in report.files if row.kind == "photo" and row.brand_name not in EXTERNAL_IMPACT_PHOTO_SCOPES]
        documents = [row for row in report.files if row.kind == "document"]
        if not photos: missing.append("fotografías de la operación")
        if not documents: missing.append("acta o documentación policial")
        if not report.targets: missing.append("domicilio u objetivo")
        if not report.products or report.seized_goods_total <= 0: missing.append("cantidades incautadas")
        if missing:
            raise HTTPException(409, "Información pendiente: " + ", ".join(missing))
    old = report.status
    report.status = target
    db.add(SeizureHistory(report_id=report.id, from_status=old, to_status=target, comment=comment, user_id=user.id))
    audit_event(db, report.id, user.id, "STATUS_CHANGED", details={"from": old, "to": target, "comment": comment})
    if target == "APROBACION" and not report.internal_reference:
        report.internal_reference, report.brand_code = assign_reference(
            db, report.report_type, report.brand_name or report.client_name,
            brand_code_value=report.brand_code,
        )
    db.commit(); db.refresh(report)
    return report


async def store_upload(db, report, upload: UploadFile, kind: str, user_id: int, position: int = 0):
    allowed = {"photo": {"image/jpeg", "image/png", "image/webp"}, "document": {"application/pdf", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}}
    original_name = Path(upload.filename or "archivo").name
    mime_type = upload.content_type
    if not mime_type or mime_type == "application/octet-stream":
        mime_type = mimetypes.guess_type(original_name)[0]
    if mime_type not in allowed[kind]:
        raise HTTPException(415, f"Formato no permitido: {mime_type or 'desconocido'}")
    content = await upload.read()
    if not content or len(content) > 20 * 1024 * 1024:
        raise HTTPException(413, "El archivo debe pesar entre 1 byte y 20 MB")
    if kind == "document":
        duplicate = next((
            row for row in report.files
            if row.kind == kind and row.original_name == original_name and row.size_bytes == len(content)
        ), None)
        if duplicate:
            return duplicate
    suffix = Path(upload.filename or "file").suffix.lower()
    stored = f"{report.id}_{uuid.uuid4().hex}{suffix}"
    target = STORAGE / stored
    target.write_bytes(content)
    if kind == "photo":
        try:
            with Image.open(target) as image: image.verify()
        except Exception:
            target.unlink(missing_ok=True); raise HTTPException(415, "La imagen no es válida")
    elif mime_type == "application/pdf":
        try:
            PdfReader(BytesIO(content))
        except Exception:
            target.unlink(missing_ok=True); raise HTTPException(415, "El PDF no es válido")
    elif not zipfile.is_zipfile(BytesIO(content)):
        target.unlink(missing_ok=True); raise HTTPException(415, "El documento Word no es válido")
    row = SeizureFile(report_id=report.id, kind=kind, original_name=original_name,
                      stored_name=stored, mime_type=mime_type, size_bytes=len(content), position=position,
                      uploaded_by=user_id, document_type="ACTA_POLICIAL" if kind == "document" else None)
    db.add(row); db.flush()
    audit_event(db, report.id, user_id, "FILE_UPLOADED", entity_type="file", entity_id=row.id,
                details={"kind": kind, "name": row.original_name, "size_bytes": row.size_bytes})
    db.commit(); db.refresh(row)
    return row


def split_report_by_product(db: Session, report: SeizureReport, user_id: int) -> list[SeizureReport]:
    """Convierte un borrador con varios productos en un informe por producto."""
    products = list(report.products)
    if len(products) <= 1:
        return [report]

    product_brands = {(product.brand_name or "").strip().casefold() for product in products}
    unassigned_photos = [
        row.original_name for row in report.files
        if row.kind == "photo" and (
            not row.brand_name
            or (
                row.brand_name not in {GENERAL_PHOTO_SCOPE, *EXTERNAL_IMPACT_PHOTO_SCOPES}
                and row.brand_name.strip().casefold() not in product_brands
            )
        )
    ]
    if unassigned_photos:
        raise HTTPException(422, "Asigná una marca válida a cada fotografía antes de separar los informes")

    catalogue = {row.nombre.casefold(): row for row in db.query(Brand).all()}
    source_files = []
    seen_documents = set()
    for row in report.files:
        signature = (row.kind, row.original_name, row.size_bytes)
        if row.kind != "document" or signature not in seen_documents:
            source_files.append(row)
            if row.kind == "document":
                seen_documents.add(signature)

    def belongs_to_product(source: SeizureFile, product: SeizureProduct) -> bool:
        if source.kind != "photo":
            return True
        if source.brand_name in {GENERAL_PHOTO_SCOPE, *EXTERNAL_IMPACT_PHOTO_SCOPES}:
            return True
        return bool(
            source.brand_name
            and product.brand_name
            and source.brand_name.strip().casefold() == product.brand_name.strip().casefold()
        )

    common_fields = (
        "generation_group", "country", "province", "city", "operation_date", "case_origin", "action_type", "report_type",
        "client_case_number", "investigator", "general_notes", "police_agency", "police_unit", "court",
        "judge", "prosecution", "prosecutor", "court_case_number", "authorities_notes", "media_impact",
        "political_impact", "currency", "internal_comments", "background", "operation_summary", "created_by",
    )
    target_values = [{
        key: getattr(target, key) for key in (
            "establishment_name", "address", "city", "province", "country", "description",
            "investigated_party", "notes",
        )
    } for target in report.targets]

    def configure(target_report: SeizureReport, product: SeizureProduct) -> None:
        brand = catalogue.get((product.brand_name or "").casefold())
        target_report.brand_id = brand.id if brand else None
        target_report.brand_name = product.brand_name
        target_report.client_name = product.client_name or product.brand_name
        target_report.brand_code = brand_code(product.brand_name)
        target_report.proposed_fees = product.notes or "N/A"
        target_report.seized_goods_total = product.quantity or 0
        target_report.report_brands = [SeizureReportBrand(
            brand_id=brand.id if brand else None,
            brand_name=product.brand_name,
        )]

    created = [report]
    first = products[0]
    report.internal_reference = None
    report.products[:] = [first]
    report.report_brands.clear()
    db.flush()
    configure(report, first)

    for product in products[1:]:
        clone = SeizureReport(**{key: getattr(report, key) for key in common_fields})
        clone.status = "BORRADOR"
        clone.internal_reference = None
        clone.targets = [SeizureTarget(**values) for values in target_values]
        clone.products = [SeizureProduct(**{
            key: getattr(product, key) for key in (
                "brand_name", "client_name", "category", "description", "quantity", "unit",
                "establishment", "notes",
            )
        })]
        configure(clone, clone.products[0])
        db.add(clone)
        db.flush()
        for source in source_files:
            if not belongs_to_product(source, product):
                continue
            suffix = Path(source.stored_name).suffix
            stored_name = f"{clone.id}_{uuid.uuid4().hex}{suffix}"
            source_path = STORAGE / source.stored_name
            if not source_path.is_file():
                continue
            (STORAGE / stored_name).write_bytes(source_path.read_bytes())
            clone.files.append(SeizureFile(
                kind=source.kind, document_type=source.document_type, original_name=source.original_name,
                stored_name=stored_name, mime_type=source.mime_type, size_bytes=source.size_bytes,
                position=source.position, caption=source.caption, brand_name=source.brand_name,
                establishment=source.establishment, include_in_report=source.include_in_report,
                uploaded_by=source.uploaded_by,
            ))
        clone.history.append(SeizureHistory(to_status="BORRADOR", comment=f"Borrador separado del informe #{report.id}", user_id=user_id))
        audit_event(db, clone.id, user_id, "REPORT_SPLIT", details={"source_report_id": report.id, "product": product.brand_name})
        created.append(clone)

    # El informe original representa el primer producto y conserva únicamente
    # sus fotografías. Los documentos comunes permanecen en todos los informes.
    report.files[:] = [source for source in source_files if belongs_to_product(source, first)]

    audit_event(db, report.id, user_id, "REPORT_SPLIT", details={"created_report_ids": [row.id for row in created[1:]]})
    db.commit()
    for row in created:
        db.refresh(row)
    return created


def _police_location_details(value):
    """Obtiene ciudad/provincia sólo cuando la ubicación aporta evidencia explícita."""
    text = " ".join(str(value or "").split())
    if re.search(r"\b(?:CABA|Capital Federal|Ciudad Aut[oó]noma de Buenos Aires)\b", text, re.I):
        return "CABA", "CABA"

    provinces = {
        "Buenos Aires": r"Buenos Aires|Bs\.?\s*As\.?|P\s*B\s*A",
        "Catamarca": r"Catamarca", "Chaco": r"Chaco", "Chubut": r"Chubut",
        "Córdoba": r"C[oó]rdoba|Cba\.?", "Corrientes": r"Corrientes",
        "Entre Ríos": r"Entre\s+R[ií]os", "Formosa": r"Formosa", "Jujuy": r"Jujuy",
        "La Pampa": r"La\s+Pampa", "La Rioja": r"La\s+Rioja", "Mendoza": r"Mendoza",
        "Misiones": r"Misiones", "Neuquén": r"Neuqu[eé]n", "Río Negro": r"R[ií]o\s+Negro|RN",
        "Salta": r"Salta", "San Juan": r"San\s+Juan", "San Luis": r"San\s+Luis",
        "Santa Cruz": r"Santa\s+Cruz", "Santa Fe": r"Santa\s+Fe",
        "Santiago del Estero": r"Santiago\s+del\s+Estero", "Tierra del Fuego": r"Tierra\s+del\s+Fuego",
        "Tucumán": r"Tucum[aá]n",
    }

    locality = re.search(
        r"\blocalidad\s+(?:de\s+)?(.+?)\s*,?\s*Provincia(?:\s+de)?\s+(.+?)(?=[,.;]|$)",
        text, re.I,
    )
    if locality:
        city, raw_province = locality.group(1).strip(" ,.-"), locality.group(2).strip(" ,.-")
        for canonical, aliases in provinces.items():
            if re.fullmatch(aliases, raw_province, re.I):
                return city, canonical

    for canonical, aliases in provinces.items():
        match = re.search(rf"(?:Provincia(?:\s+de)?\s+|[,(/]\s*)({aliases})\s*[).,;]*\s*$", text, re.I)
        if not match:
            continue
        before = text[:match.start(1)].rstrip(" ,(")
        city_match = re.search(r",\s*([^,()]+?)\s*$", before)
        city = city_match.group(1).strip(" ,.-") if city_match else None
        if canonical == "Buenos Aires" and city and city.casefold() == "la matanza":
            prior = re.search(r",\s*([^,()]+?)\s*,\s*La Matanza\s*$", before, re.I)
            if prior:
                city = prior.group(1).strip(" ,.-")
        if city:
            city = re.sub(r"^(?:Peaje|Localidad)(?:\s+de)?\s+", "", city, flags=re.I).strip()
        if city and re.match(r"(?:RN|Ruta(?:\s+Nacional)?)\b", city, re.I):
            city = None
        return city, canonical
    return None, None


def extract_police_pdf(path_or_bytes, source_name=None) -> dict:
    reader = PdfReader(path_or_bytes)
    extracted = "\n".join(page.extract_text() or "" for page in reader.pages)
    clean_text = extracted.replace("\r", "\n")
    clean_text = re.sub(r"[ \t]+", " ", clean_text)

    labels = (
        r"ASUNTO|MAGISTRADO(?:\s+(?:INTERVENTOR|INTERVINIENTE))?|CAUSA|CAR[ÁA]TULA|FECHA(?:\s+DE\s+LA\s+OPERACI[ÓO]N)?|"
        r"JUZGADO(?:\s+INTERVINIENTE)?|FISCAL[IÍ]A(?:\s+INTERVINIENTE)?|TRIBUNAL(?:\s+INTERVINIENTE)?|AUTORIDAD(?:\s+JUDICIAL)?|"
        r"DETENID[OA]S?|IMPUTAD[OA]S?|INVESTIGAD[OA]S?|DOMICILIO|LUGAR(?:ES)?|PERSONAL(?:\s+AFECTADO)?|"
        r"OBJETIVO(?:S|\s+DEL\s+PROCEDIMIENTO)?|DIRECCI[ÓO]N(?:ES)?|UBICACI[ÓO]N(?:ES)?|"
        r"UNIDAD|DIVISI[ÓO]N|ORGANISMOS?(?:\s+(?:ACTUANTES|INTERVINIENTES?))?|"
        r"FUERZAS?\s+INTERVINIENTES?|INTERVINIENTES?|INTERVIENEN?|"
        r"RECURSOS|ELEMENTOS\s+SECUESTRADOS|SECUESTRO|"
        r"(?:BREVE\s+)?RESE[ÑN]A|S[IÍ]NTESIS|NOVEDAD|VALOR\s+ESTIMATIVO|OBSERVACIONES|ESTADO|FIRMA"
    )

    def one(pattern, flags=re.I):
        match = re.search(pattern, clean_text, flags)
        return " ".join(match.group(1).split()).strip(" .-") if match else None

    def section(label):
        match = re.search(rf"(?:^|\n)\s*(?:{label})\s*:?\s*(.*?)(?=\n\s*(?:{labels})\s*:?|$)", clean_text, re.I | re.S)
        if not match:
            return None
        lines = [" ".join(line.split()).strip() for line in match.group(1).splitlines()]
        return "\n".join(line for line in lines if line).strip()

    def compact(value):
        return " ".join((value or "").split()).strip(" .-") or None

    def people_section(label):
        """Lee listas de personas sin cortar por campos internos como Estado Civil o Domicilio."""
        endings = (
            r"IMPUTAD[OA]S?|DETENID[OA]S?|INVESTIGAD[OA]S?|ELEMENTOS\s+SECUESTRADOS|SECUESTRO|"
            r"JUZGADO(?:\s+INTERVINIENTE)?|FISCAL[IÍ]A(?:\s+INTERVINIENTE)?|TRIBUNAL(?:\s+INTERVINIENTE)?|"
            r"ORGANISMOS?(?:\s+(?:ACTUANTES|INTERVINIENTES?))?|FUERZAS?\s+INTERVINIENTES?|"
            r"PERSONAL(?:\s+AFECTADO)?|RECURSOS|(?:BREVE\s+)?RESE[ÑN]A|OBSERVACIONES|G[ÉE]NESIS|FIRMA"
        )
        match = re.search(
            rf"(?:^|\n)\s*(?:{label})\s*:?\s*(.*?)(?=\n\s*(?:{endings})\s*:?|$)",
            clean_text,
            re.I | re.S,
        )
        return match.group(1).strip() if match else None

    date_text = compact(section(r"FECHA(?:\s+DE\s+LA\s+OPERACI[ÓO]N)?"))
    iso_date = None
    numeric_date = re.search(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", date_text or "")
    if numeric_date:
        iso_date = f"{numeric_date.group(3)}-{int(numeric_date.group(2)):02d}-{int(numeric_date.group(1)):02d}"
    if not iso_date:
        compact_date = re.search(
            r"\b(\d{1,2})\s*[-/.]?\s*(ENE|JAN|FEB|MAR|ABR|APR|MAY|JUN|JUL|AGO|AUG|SEP|SET|OCT|NOV|DIC|DEC)"
            r"\s*[-/.]?\s*(\d{2}|\d{4})\b",
            date_text or "", re.I,
        )
        if compact_date:
            month_numbers = {
                "ENE": 1, "JAN": 1, "FEB": 2, "MAR": 3, "ABR": 4, "APR": 4,
                "MAY": 5, "JUN": 6, "JUL": 7, "AGO": 8, "AUG": 8,
                "SEP": 9, "SET": 9, "OCT": 10, "NOV": 11, "DIC": 12, "DEC": 12,
            }
            day = int(compact_date.group(1))
            month = month_numbers[compact_date.group(2).upper()]
            year = int(compact_date.group(3))
            if year < 100:
                year += 2000
            try:
                iso_date = datetime(year, month, day).date().isoformat()
            except ValueError:
                iso_date = None

    places_text = section(
        r"(?:LUGAR(?:ES)?(?:\s+DEL\s+PROCEDIMIENTO)?|"
        r"DOMICILIO(?:S)?\s+(?:DEL|DE\s+LOS?)\s+(?:OBJETIVO|ALLANAMIENTO)|"
        r"OBJETIVO(?:S|\s+DEL\s+PROCEDIMIENTO)?|UBICACI[ÓO]N(?:ES)?|"
        r"DIRECCI[ÓO]N(?:ES)?\s+(?:DEL|DE\s+LOS?)\s+(?:OBJETIVO|ALLANAMIENTO))"
    )
    # Un DOMICILIO genérico suele pertenecer a una persona investigada. Se usa
    # como objetivo sólo si el documento contiene una única mención inequívoca.
    if not places_text and len(re.findall(r"\bDOMICILIO(?:S)?\s*:", clean_text, re.I)) == 1:
        places_text = section(r"DOMICILIO")

    # Algunos partes describen el inmueble en la reseña, sin un campo LUGAR.
    # Recuperamos sitios operativos explícitos, nunca domicilios personales.
    if not places_text:
        narrative = " ".join(clean_text.split())
        site_match = re.search(
            r"\b(?:local(?:es)?\s+comerciales?|establecimiento(?:s)?|comercio(?:s)?|"
            r"feria\s+comercial|galer[ií]a|predio)\b.{0,400}?\b"
            r"(?:sita|sito|ubicada|ubicado|situada|situado)\s+en\s+(.+?)"
            r"(?=\s*,?\s*(?:arrojando|resultando|dando\s+como|logrando|procediendo)\b|;|(?<!Av)(?<!Gral)(?<!Nro)\.|$)",
            narrative, re.I,
        )
        if site_match:
            places_text = site_match.group(1).strip(" ,;.-")
    places = []
    if places_text:
        qth_entries = re.findall(
            r"\bQTH\s*\d+\s*(.*?)(?=\bQTH\s*\d+\b|$)", places_text, re.I | re.S
        )
        numbered = re.findall(r"(?:^|\n)\s*\d+[).]\s*(.+?)(?=\n\s*\d+[).]|$)", places_text, re.S)
        raw_places = qth_entries or numbered or [places_text]
        for raw_place in raw_places:
            address = re.split(
                r"\b(?:INVESTIGACI[ÓO]N\s+PROPIA|CONFLICTIVIDAD)\s*:", raw_place, maxsplit=1, flags=re.I
            )[0]
            address = " ".join(address.split()).strip(" ,;.-")
            if address and address.casefold() not in {item.casefold() for item in places}:
                places.append(address)

    infringer_parts = []
    for infringer_label in (r"IMPUTAD[OA]S?", r"DETENID[OA]S?", r"INVESTIGAD[OA]S?"):
        value = compact(people_section(infringer_label))
        if value and value.casefold() not in {item.casefold() for item in infringer_parts}:
            infringer_parts.append(value)
    if not infringer_parts:
        for match in re.finditer(
            r"(?:^|\n)\s*(?:IMPUTAD[OA]S?|DETENID[OA]S?|INVESTIGAD[OA]S?)\s*:?-?\s*([^\n]{3,500})",
            clean_text,
            re.I,
        ):
            value = compact(match.group(1))
            if value and value.casefold() not in {item.casefold() for item in infringer_parts}:
                infringer_parts.append(value)
    infringers = "; ".join(filter(None, (_strip_nationality(value) for value in infringer_parts))) or None
    standalone_court = one(
        r"(?:^|\n)\s*((?:JUZGADO|FISCAL[IÍ]A|TRIBUNAL)\b[^:\n]{3,250})(?:\n|$)"
    )
    court = (
        compact(section(r"MAGISTRADO(?:\s+(?:INTERVENTOR|INTERVINIENTE))?"))
        or standalone_court
        or compact(section(r"(?:JUZGADO|FISCAL[IÍ]A|TRIBUNAL|AUTORIDAD(?:\s+JUDICIAL)?)(?:\s+INTERVINIENTE)?"))
        or one(r"(?:JUZGADO|FISCAL[IÍ]A|TRIBUNAL)\s*:\s*([^\n]+)")
        or one(r"(?:^|\n)\s*INTERVIENE(?:N)?\s*:?\s*((?:JUZGADO|FISCAL[IÍ]A|TRIBUNAL)\b[^\n]+)")
        or one(r"(?:^|\n)\s*((?:JUZGADO|FISCAL[IÍ]A|TRIBUNAL)\b[^\n]{3,250})")
    )
    seizure = section(r"(?:ELEMENTOS\s+SECUESTRADOS|SECUESTRO)")
    # La reseña conserva sus saltos y puntuación porque se reproduce como
    # cuerpo principal del informe policial en el Word.
    summary = (section(r"(?:BREVE\s+)?RESE[ÑN]A") or "").rstrip(" .-") or None
    subject = compact(section(r"ASUNTO"))
    intervening_section = section(
        r"(?:ORGANISMOS?(?:\s+(?:ACTUANTES|INTERVINIENTES?))?|FUERZAS?\s+INTERVINIENTES?|INTERVINIENTES?)"
    )
    explicit_unit = one(r"(?:^|\n)\s*((?:UNIDAD|DIVISI[ÓO]N)\b[^\n]{2,250})")
    if explicit_unit and re.match(r"UNIDAD\s*:", explicit_unit, re.I):
        explicit_unit = re.sub(r"^UNIDAD\s*:\s*", "", explicit_unit, flags=re.I)
    intervening_lines = []
    for raw_line in (intervening_section or "").splitlines():
        line = raw_line.strip(" .-")
        if not line:
            continue
        # El salto de línea separa las entradas. Los guiones internos forman
        # parte del nombre o dependencia informada y deben conservarse.
        intervening_lines.append(line)
    intervening_agencies = " / ".join(intervening_lines) or None

    merchandise_terms = r"zapatillas?|calzados?|buzos?|remeras?|camperones?|shorts?|camisetas?|prendas?|pantalones?|gorras?|medias?|camisas?|vestidos?|chaquetas?|bolsos?|carteras?"
    product_rows = []
    other_items = []
    for line in (seizure or "").splitlines():
        normalized_line = " ".join(line.split()).strip(" .-")
        quantity_match = re.search(r"\(\s*([\d.]+)\s*\)\s+(.+)$", normalized_line)
        if not quantity_match:
            continue
        quantity = int(quantity_match.group(1).replace(".", ""))
        item = quantity_match.group(2).strip(" .-")
        if re.search(merchandise_terms, item, re.I):
            product_rows.append((quantity, item))
        else:
            other_items.append(f"{quantity} {item}")

    known_brands = sorted({name.title() for name in BRAND_CODES} | {"Nike", "Jordan", "Adidas", "Levis", "Converse", "Gucci", "Dior", "Versace", "Diesel", "Boss"}, key=len, reverse=True)
    brand_source = " ".join(filter(None, [seizure, summary, subject]))
    identified_brands = [name for name in known_brands if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", brand_source, re.I)]
    amount = sum(quantity for quantity, _ in product_rows) or None
    detected_brand_label = ", ".join(identified_brands) or "Pendiente de clasificación por cliente"
    products = [{
        "brand_name": detected_brand_label,
        "category": item,
        "description": f"Mercadería informada en el acta. Marcas mencionadas: {', '.join(identified_brands) or 'sin detalle'}",
        "quantity": quantity, "unit": "unidades",
        "notes": "Distribución por cliente o marca pendiente de validación humana",
    } for quantity, item in product_rows]
    if not products and seizure:
        amount_match = re.search(r"\(\s*([\d.]+)\s*\)", seizure)
        if amount_match:
            amount = int(amount_match.group(1).replace(".", ""))
            products = [{
                "brand_name": detected_brand_label, "category": "Mercadería incautada",
                "description": f"Total informado por el acta. Marcas mencionadas: {', '.join(identified_brands) or 'sin detalle'}",
                "quantity": amount, "unit": "unidades",
                "notes": "Cantidad total confirmada; distribución por cliente pendiente de validación humana",
            }]

    heading_lines = [" ".join(line.split()) for line in clean_text.splitlines()[:30] if line.strip()]
    institution_lines = [line for line in heading_lines if re.fullmatch(r"(?:SUPERINTENDENCIA|DIRECCI[ÓO]N|DEPARTAMENTO|DIVISI[ÓO]N|DCC|DIC).{0,120}", line, re.I)]
    # Dirección, Departamento y División describen la unidad orgánica, no la
    # fuerza. El organismo sólo se completa cuando está nombrado expresamente.
    # Cuando el parte enumera expresamente los organismos, ese bloque tiene
    # prioridad y se conserva completo, aunque incluya entidades no policiales.
    # Si no existe la sección, el campo queda vacío para revisión humana.
    police_agency = intervening_agencies
    police_unit = (" / ".join(dict.fromkeys(institution_lines)) or explicit_unit or None)

    city, province = _police_location_details(places_text)
    if not city and source_name:
        city, province = _police_location_details(Path(source_name).stem)

    judge = prosecution = prosecutor = None
    if court:
        judge_matches = re.findall(r"a\s+cargo\s+del?\s+(?:Dr[a]?\.?\s+)?([^,.-]+)", court, re.I)
        judge = " ".join(judge_matches[0].split()) if judge_matches else None
        prosecutor = " ".join(judge_matches[1].split()) if len(judge_matches) > 1 else None
        prosecution_match = re.search(r"(Secretar[íi]a\s+(?:N[°ºo.]*)?\s*\d+)", court, re.I)
        prosecution = " ".join(prosecution_match.group(1).split()) if prosecution_match else None

    case_number = compact(section(r"CAUSA")) or one(r"\b(OS\s*\d+/\d{4})\b")
    action_type = "Allanamiento" if re.search(r"allanamiento", " ".join(filter(None, [subject, summary])), re.I) else None
    origin = None
    if re.search(r"\bdenuncia\b", clean_text, re.I):
        origin = "Denuncia"
    elif re.search(r"\boficio\b", clean_text, re.I):
        origin = "Oficio"
    target_details = [{
        "establishment_name": None, "address": address, "city": city, "province": province,
        "country": "Argentina", "investigated_party": None, "description": subject,
    } for address in places]

    return {
        "operation_date_text": date_text, "operation_date": iso_date,
        "case_origin": origin, "case_subject": subject, "action_type": action_type,
        "police_agency": police_agency, "police_unit": police_unit,
        "intervening_agencies_explicit": bool(intervening_agencies),
        "court": court, "judge": judge, "prosecution": prosecution, "prosecutor": prosecutor,
        "court_case_number": case_number, "targets": places, "target_details": target_details,
        "city": city, "province": province, "infringers": infringers,
        "seized_goods_total": amount, "identified_brands": identified_brands, "products": products,
        "other_seized_items": other_items,
        "authorities_notes": "; ".join(other_items) if other_items else None,
        "operation_summary": summary, "background": summary,
        "media_impact": "N/A" if re.search(r"negativo\s+medios", clean_text, re.I) else None,
        "raw_text": clean_text[:20000],
    }


def extract_image_text(content: bytes) -> str:
    """OCR local; no envía evidencia a servicios externos."""
    with Image.open(BytesIO(content)) as image:
        image = image.convert("RGB")
        return pytesseract.image_to_string(image, lang="spa+eng", config="--psm 6")


def identify_police_agency_from_images(contents: list[bytes]) -> dict:
    texts = []
    for content in contents:
        try:
            texts.append(extract_image_text(content))
        except Exception:
            continue
    observed = "\n".join(texts)
    for pattern, name in POLICE_AGENCIES:
        if re.search(pattern, observed, re.I):
            return {"police_agency": name, "evidence": "photo_ocr", "text_detected": observed[:4000]}
    return {"police_agency": None, "evidence": None, "text_detected": observed[:4000]}


def parse_product_list_text(text: str) -> list[dict]:
    canonical = sorted(
        {name.title() for name in BRAND_CODES} |
        {
            "Nike", "Jordan", "Adidas", "Converse", "Levis", "Victoria's Secret", "VS Pink",
            "Tommy Hilfiger", "Under Armour", "Calvin Klein", "New Era", "Chanel",
            "Labubu", "OPI", "Warner", "Minions",
        },
        key=len, reverse=True,
    )
    canonical = [
        {
            "victoria's secret": "Victoria's Secret", "mlb": "MLB", "nba": "NBA", "opi": "OPI",
        }.get(name.casefold(), name)
        for name in canonical
    ]
    code_to_brand = {}
    for name in canonical:
        code = BRAND_CODES.get(name.casefold())
        if code:
            code_to_brand[code.upper()] = name
    rows = []
    for source_line in text.splitlines():
        line = " ".join(source_line.replace("—", "-").split()).strip(" ,;-")
        if not line:
            continue
        code_match = re.match(r"^([A-Z]{2,3})\s+(.+)$", line, re.I)
        coded_brand = code_to_brand.get(code_match.group(1).upper()) if code_match else None
        if coded_brand:
            line = code_match.group(2).strip()
        line = re.sub(r"^NEW\s+ERA(?=\d)", "New Era ", line, flags=re.I)
        line = re.sub(r"^VICTORIAS?\s+SECRETS?", "Victoria's Secret", line, flags=re.I)
        line = re.sub(r"^MBL(?=\s|,|;|-|\d)", "MLB", line, flags=re.I)
        brand = next((name for name in canonical if re.match(rf"^{re.escape(name)}(?=\s|,|;|-|\d)", line, re.I)), None)
        brand = brand or coded_brand
        if not brand:
            continue
        remainder = line[len(brand):] if line.casefold().startswith(brand.casefold()) else ""
        numbers = re.findall(r"(?<![A-Za-z])([\d.]+|\?+)", remainder)
        if not numbers or not numbers[0].replace(".", "").isdigit():
            rows.append({"brand_name": brand, "quantity": 0, "proposed_fees": None})
            continue
        quantity = int(numbers[0].replace(".", ""))
        fee_match = re.search(r"(?:U(?:S)?D|US\$|U\$S|\$)\s*([^\s,;-]+)", remainder, re.I)
        fee = fee_match.group(1) if fee_match else None
        fee_digits = fee.replace(".", "").replace(",", "") if fee else ""
        if "?" in remainder or not fee_digits.isdigit() or int(fee_digits) < 100:
            fee = None
        if brand.casefold() == "mlb":
            brand = "MLB"
        elif brand.casefold() == "nba":
            brand = "NBA"
        rows.append({"brand_name": brand, "quantity": quantity, "proposed_fees": fee})
    unique = {}
    for row in rows:
        unique[row["brand_name"].casefold()] = row
    return list(unique.values())


def parse_external_impact_text(text: str) -> dict:
    """Lee un TXT con bloques `Media` y `Government` sin mezclar categorías."""
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    matches = list(re.finditer(r"(?im)^\s*(Media|Government)\s*:?\s*", normalized))
    values = {"media_impact": None, "political_impact": None}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(normalized)
        value = normalized[match.end():end].strip()
        key = "media_impact" if match.group(1).casefold() == "media" else "political_impact"
        if value:
            values[key] = value
    return values


def _photo_dimensions(path, max_w, max_h):
    with Image.open(path) as image: w, h = image.size
    scale = min(max_w / w, max_h / h)
    return w * scale, h * scale


def _report_infringers(report):
    """Obtiene involucrados guardados y, como respaldo, vuelve a leer el acta."""
    values = []
    seen = set()

    def append(value):
        normalized = _strip_nationality(" ".join(str(value or "").split()).strip(" .-"))
        # Algunos borradores anteriores se guardaron antes de que las secciones
        # del acta se delimitaran correctamente. Evita reproducir desde el
        # siguiente encabezado todo el resto del documento dentro de INFRINGERS.
        boundary = re.search(
            r"\s+(?:ASUNTO|CAUSA|CAR[ÁA]TULA|FECHA(?:\s+DE\s+LA\s+OPERACI[ÓO]N)?|"
            r"JUZGADO(?:\s+INTERVINIENTE)?|FISCAL[IÍ]A(?:\s+INTERVINIENTE)?|TRIBUNAL(?:\s+INTERVINIENTE)?|"
            r"PERSONAL(?:\s+AFECTADO)?|UNIDAD|DIVISI[ÓO]N|"
            r"ORGANISMOS?(?:\s+(?:ACTUANTES|INTERVINIENTES?))?|FUERZAS?\s+INTERVINIENTES?|"
            r"RECURSOS|ELEMENTOS\s+SECUESTRADOS|SECUESTRO|(?:BREVE\s+)?RESE[ÑN]A|"
            r"VALOR\s+ESTIMATIVO|OBSERVACIONES|FIRMA)\s*:?\s+",
            normalized,
            re.I,
        )
        if boundary:
            normalized = normalized[:boundary.start()].strip(" .-")
        numbered = [
            item.strip(" ;-.")
            for item in re.split(r"(?=(?<!\S)\d{1,3}\s*[-)]\s+)", normalized)
            if item.strip(" ;-.")
        ]
        if len(numbered) > 1:
            normalized = "\n".join(numbered)
        else:
            normalized = re.sub(
                r";\s*(?=(?:IMPUTAD[OA]S?|DETENID[OA]S?|INVESTIGAD[OA]S?)\b)",
                "\n",
                normalized,
                flags=re.I,
            )
        if normalized and normalized.casefold() not in seen:
            values.append(normalized)
            seen.add(normalized.casefold())

    for target in getattr(report, "targets", []) or []:
        append(getattr(target, "investigated_party", None))
    if values:
        return "; ".join(values)

    for item in getattr(report, "files", []) or []:
        if item.kind != "document" or not item.include_in_report or item.mime_type != "application/pdf":
            continue
        path = STORAGE / item.stored_name
        if not path.is_file():
            continue
        try:
            append(extract_police_pdf(path).get("infringers"))
        except Exception:
            continue
    return "; ".join(values) or "N/A"


def _report_values(report):
    def format_target(target):
        address = " ".join(str(getattr(target, "address", None) or "").split()).strip(" ,;")
        city = " ".join(str(getattr(target, "city", None) or getattr(report, "city", None) or "").split()).strip(" ,;")
        province = " ".join(str(getattr(target, "province", None) or getattr(report, "province", None) or "").split()).strip(" ,;")
        caba_aliases = {
            "caba", "capital federal", "ciudad autónoma de buenos aires", "ciudad autonoma de buenos aires",
        }
        address_parts = [part.strip().casefold() for part in address.split(",") if part.strip()]
        if address_parts and address_parts[-1] in caba_aliases:
            city, province = "CABA", ""
        if city:
            caba = city.casefold() in caba_aliases
            if caba:
                if not address_parts or address_parts[-1] not in caba_aliases:
                    address = ", ".join(filter(None, [address, "CABA"]))
            else:
                province_aliases = {
                    "Buenos Aires": r"Buenos Aires|Bs\.?\s*As\.?|P\s*B\s*A",
                    "Catamarca": r"Catamarca", "Chaco": r"Chaco", "Chubut": r"Chubut",
                    "Córdoba": r"C[oó]rdoba|Cba\.?", "Corrientes": r"Corrientes",
                    "Entre Ríos": r"Entre\s+R[ií]os", "Formosa": r"Formosa", "Jujuy": r"Jujuy",
                    "La Pampa": r"La\s+Pampa", "La Rioja": r"La\s+Rioja", "Mendoza": r"Mendoza",
                    "Misiones": r"Misiones", "Neuquén": r"Neuqu[eé]n", "Río Negro": r"R[ií]o\s+Negro",
                    "Salta": r"Salta", "San Juan": r"San\s+Juan", "San Luis": r"San\s+Luis",
                    "Santa Cruz": r"Santa\s+Cruz", "Santa Fe": r"Santa\s+Fe",
                    "Santiago del Estero": r"Santiago\s+del\s+Estero", "Tierra del Fuego": r"Tierra\s+del\s+Fuego",
                    "Tucumán": r"Tucum[aá]n",
                }
                for canonical, aliases in province_aliases.items():
                    if province and province.casefold() == canonical.casefold():
                        address = re.sub(
                            rf"\s*,?\s*\(?\s*(?:Provincia(?:\s+de)?\s+)?(?:{aliases})\s*[).,;]*$",
                            "", address, flags=re.I,
                        ).strip(" ,;")
                        province = canonical
                        break
                if city.casefold() not in address.casefold():
                    address = ", ".join(filter(None, [address, city]))
                if province and province.casefold() not in address.casefold():
                    address = ", ".join(filter(None, [address, province]))
        establishment = str(getattr(target, "establishment_name", None) or "").strip()
        return f"{establishment}: {address}" if establishment else address

    targets = "; ".join(filter(None, [format_target(target) for target in report.targets])) or "N/A"
    breakdown = {}
    for product in getattr(report, "products", []):
        key = product.client_name or product.brand_name or "Pending classification"
        breakdown[key] = breakdown.get(key, 0) + (product.quantity or 0)
    breakdown_text = "; ".join(f"{name}: {quantity}" for name, quantity in breakdown.items()) or "N/A"
    products = list(getattr(report, "products", []) or [])
    fee_text = (
        " · ".join(f"{product.brand_name}: {product.notes or 'N/A'}" for product in products)
        if len(products) > 1
        else _format_proposed_fees(report.currency, report.proposed_fees)
    )
    return [
        ("TARGET", ", ".join(getattr(report, "brand_names", []) or []) or report.client_name or "N/A"), ("DATE", _english_report_date(report.operation_date)),
        ("ORIGIN OF THE CASE", _format_case_origin(report.case_origin)), ("SEARCH AND WARRANT TARGETS", targets),
        ("AMOUNT OF SEIZED GOODS", str(report.seized_goods_total)), ("SEIZED GOODS BY CLIENT / BRAND", breakdown_text),
        ("INFRINGERS", _report_infringers(report)),
        ("ADDRESS", targets),
        ("LAW ENFORCEMENT AGENCY", " - ".join(filter(None, [report.police_agency, report.police_unit])) or "N/A"),
        ("JUDGE", " - ".join(filter(None, [report.court, report.judge])) or "N/A"), ("MEDIA", report.media_impact or "N/A"),
        ("POLITICS", report.political_impact or "N/A"), ("PROPOSED FEES", fee_text),
        ("INTERNAL REFERENCE", report.internal_reference or "N/A"),
    ]


def _photo_caption(photo, index, fallback_brand=None):
    parts = [getattr(photo, "caption", None), getattr(photo, "establishment", None)]
    value = " · ".join(value for value in parts if value)
    return value.title() if value.islower() else value


def _format_proposed_fees(currency, value):
    raw = str(value or "N/A").strip()
    if raw.upper() in {"N/A", "NA"}:
        return "N/A"
    currency = str(currency or "").strip().upper()
    amount = re.sub(r"^(?:(?:USD|US\$|U\$S)\s*)?(?:\$\s*)*", "", raw, flags=re.I).strip()
    if currency == "USD":
        return f"USD ${amount}"
    return raw if not currency or raw.upper().startswith(f"{currency} ") else f"{currency} {raw}"


def _format_case_origin(value):
    raw = str(value or "").strip()
    if re.search(r"ex\s*officio|de\s+oficio", raw, re.I):
        return "Ex officio"
    if re.search(r"complaint|denuncia|CBA\s+International", raw, re.I):
        return "Complaint made by CBA International"
    return "N/A"


def _ordered_report_photos(report):
    """Conserva el orden de carga y coloca la evidencia general primero."""
    return sorted(
        (item for item in report.files if item.kind == "photo" and item.include_in_report and getattr(item, "brand_name", None) not in EXTERNAL_IMPACT_PHOTO_SCOPES),
        key=lambda photo: getattr(photo, "brand_name", None) != GENERAL_PHOTO_SCOPE,
    )


def _external_impact_photos(report, scope):
    rows = [
        item for item in report.files
        if item.kind == "photo" and item.include_in_report and getattr(item, "brand_name", None) == scope
        and _external_capture_is_usable(item)
    ]
    # Si el TXT se vuelve a cargar, conserva para cada URL la captura más
    # reciente y evita que el documento reutilice una imagen anterior vacía.
    selected, seen = [], set()
    for item in reversed(rows):
        key = str(getattr(item, "caption", "") or getattr(item, "stored_name", "")).strip()
        if key in seen:
            continue
        seen.add(key)
        selected.append(item)
    return list(reversed(selected))


def _external_capture_is_usable(item) -> bool:
    """Excluye capturas antiguas de página completa que generan grandes cuadros vacíos."""
    path = STORAGE / str(getattr(item, "stored_name", "") or "")
    if not path.is_file():
        return True
    try:
        with Image.open(path) as image:
            width, height = image.size
        # Las capturas nuevas están recortadas a un ancho máximo de 1100 px y
        # pueden ser verticales porque incluyen título, resumen, fecha y foto.
        return bool(height and (width <= 1200 or width / height >= 2.0))
    except Exception:
        return False


def _external_impact_titles(report, scope):
    """Obtiene el último título conocido para cada URL, incluso de capturas antiguas."""
    titles = {}
    for item in report.files:
        if item.kind != "photo" or getattr(item, "brand_name", None) != scope:
            continue
        url = str(getattr(item, "caption", "") or "").strip()
        title = str(getattr(item, "establishment", "") or "").strip()
        if url and title:
            titles[url] = title
    return titles


def _title_from_external_url(url):
    slug = unquote(urlparse(str(url or "")).path.rstrip("/").rsplit("/", 1)[-1])
    title = re.sub(r"[-_]+", " ", slug).strip()
    return title[:1].upper() + title[1:] if title else "Título de la publicación"


def _external_title_card(title):
    """Crea una tarjeta compacta cuando producción no puede capturar el sitio."""
    font_path = OPEN_SANS_DIR / "OpenSans-Bold.ttf"
    font = ImageFont.truetype(str(font_path), 42)
    width, horizontal_padding, vertical_padding = 1100, 42, 30
    max_text_width = width - horizontal_padding * 2
    words, lines, current = str(title or "Título de la publicación").split(), [], ""
    probe = Image.new("RGB", (1, 1), "white")
    drawer = ImageDraw.Draw(probe)
    for word in words:
        candidate = f"{current} {word}".strip()
        if current and drawer.textbbox((0, 0), candidate, font=font)[2] > max_text_width:
            lines.append(current)
            current = word
        else:
            current = candidate
    lines.append(current or "Título de la publicación")
    line_height = 54
    height = vertical_padding * 2 + line_height * len(lines)
    image = Image.new("RGB", (width, height), "white")
    drawer = ImageDraw.Draw(image)
    drawer.rectangle((0, 0, width - 1, height - 1), outline="#D6DCE2", width=2)
    for index, line in enumerate(lines):
        drawer.text((horizontal_padding, vertical_padding + index * line_height), line, font=font, fill="#202020")
    stream = BytesIO()
    image.save(stream, format="JPEG", quality=94)
    stream.seek(0)
    return stream, width, height


def _report_sections(report):
    values = dict(_report_values(report))
    return [
        ("TARGET", [(key, values[key]) for key in ("DATE", "ORIGIN OF THE CASE", "SEARCH AND WARRANT TARGETS", "AMOUNT OF SEIZED GOODS", "SEIZED GOODS BY CLIENT / BRAND", "INFRINGERS", "ADDRESS")]),
        ("AUTHORITIES", [(key, values[key]) for key in ("LAW ENFORCEMENT AGENCY", "JUDGE")]),
        ("EXTERNAL IMPACT", [(key, values[key]) for key in ("MEDIA", "POLITICS")]),
        ("INTERNAL INFORMATION", [(key, values[key]) for key in ("PROPOSED FEES", "INTERNAL REFERENCE")]),
    ]


def _shade_cell(cell, fill):
    shading = OxmlElement("w:shd")
    shading.set(qn("w:fill"), fill)
    cell._tc.get_or_add_tcPr().append(shading)


def _set_cell_text(cell, text, *, color="000000", bold=False, size=9):
    cell.text = ""
    paragraph = cell.paragraphs[0]
    run = paragraph.add_run(str(text))
    run.bold = bold
    run.font.name = "Open Sans"
    run._element.rPr.rFonts.set(qn("w:eastAsia"), "Open Sans")
    run.font.size = Pt(size)
    run.font.color.rgb = RGBColor.from_string(color)
    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER


URL_PATTERN = re.compile(
    r"https?://[^\s<>\"']+|(?:www\.)?[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?"
    r"\.(?:com\.ar|org\.ar|gob\.ar|gov\.ar|net\.ar|com|org|net|info|io|co|ar)"
    r"(?:/[^\s<>\"']*)?",
    re.I,
)


def _add_docx_hyperlink(paragraph, text: str, target: str):
    relationship_id = paragraph.part.relate_to(target, RT.HYPERLINK, is_external=True)
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), relationship_id)
    hyperlink.set(qn("w:history"), "1")
    run = OxmlElement("w:r")
    properties = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "0563C1")
    underline = OxmlElement("w:u")
    underline.set(qn("w:val"), "single")
    fonts = OxmlElement("w:rFonts")
    for attribute in ("ascii", "hAnsi", "eastAsia", "cs"):
        fonts.set(qn(f"w:{attribute}"), "Open Sans")
    size = OxmlElement("w:sz")
    size.set(qn("w:val"), "22")
    properties.extend((fonts, color, underline, size))
    run.append(properties)
    node = OxmlElement("w:t")
    node.text = text
    run.append(node)
    hyperlink.append(run)
    paragraph._p.append(hyperlink)


def _set_cell_text_with_links(cell, text):
    """Conserva el texto y convierte URLs web en enlaces activos."""
    cell.text = ""
    lines = str(text or "N/A").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for line_index, line in enumerate(lines):
        paragraph = cell.paragraphs[0] if line_index == 0 else cell.add_paragraph()
        cursor = 0
        for match in URL_PATTERN.finditer(line):
            if match.start() > cursor:
                paragraph.add_run(line[cursor:match.start()])
            visible = match.group(0).rstrip(".,;:)")
            trailing = match.group(0)[len(visible):]
            target = visible if visible.lower().startswith(("http://", "https://")) else f"https://{visible}"
            _add_docx_hyperlink(paragraph, visible, target)
            if trailing:
                paragraph.add_run(trailing)
            cursor = match.end()
        if cursor < len(line):
            paragraph.add_run(line[cursor:])
        if not line:
            paragraph.add_run("")
    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP


def _external_picture_parts(source):
    """Divide una captura alta en tramos legibles sin alterar su contenido."""
    with Image.open(source) as opened:
        image = opened.convert("RGB")
    max_slice_height = max(1, round(image.width * 13.0 / 10.5))
    parts = []
    for top in range(0, image.height, max_slice_height):
        part = image.crop((0, top, image.width, min(image.height, top + max_slice_height)))
        stream = BytesIO()
        part.save(stream, format="JPEG", quality=92)
        stream.seek(0)
        display_width = 10.5
        display_height = display_width * part.height / part.width
        parts.append((stream, display_width, display_height))
    return parts


def _append_external_picture(cell, source, space_before=0):
    parts = _external_picture_parts(source)
    for index, (image, width, height) in enumerate(parts):
        first = cell.paragraphs[0]
        first_has_content = bool(first.text or first._p.xpath(".//w:hyperlink | .//w:drawing"))
        paragraph = first if len(cell.paragraphs) == 1 and not first_has_content else cell.add_paragraph()
        paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
        paragraph.paragraph_format.space_before = Pt(space_before if index == 0 else 2)
        paragraph.paragraph_format.space_after = Pt(4 if index < len(parts) - 1 else 10)
        paragraph.paragraph_format.keep_together = True
        paragraph.add_run().add_picture(image, width=Cm(width), height=Cm(height))


def _set_external_impact_cell(cell, text, photos, titles=None):
    """Muestra cada enlace seguido de su captura real o título de respaldo."""
    cell.text = ""
    links = list(_external_links(text))
    titles = titles or {}
    used_photo_ids = set()
    for link_index, (visible, target_url) in enumerate(links):
        link_paragraph = cell.paragraphs[0] if link_index == 0 else cell.add_paragraph()
        _add_docx_hyperlink(link_paragraph, visible, target_url)
        link_paragraph.paragraph_format.space_before = Pt(0 if link_index == 0 else 8)
        link_paragraph.paragraph_format.space_after = Pt(4)
        link_paragraph.paragraph_format.keep_with_next = True
        photo = next((
            item for item in photos
            if id(item) not in used_photo_ids
            and str(getattr(item, "caption", "") or "").strip() in {visible, target_url}
        ), None)
        if photo is None and link_index < len(photos):
            photo = photos[link_index]
        if photo is not None:
            used_photo_ids.add(id(photo))
            path = STORAGE / photo.stored_name
            if path.is_file():
                _append_external_picture(cell, path, 0 if link_index == 0 else 8)
        else:
            title = titles.get(target_url) or titles.get(visible) or _title_from_external_url(target_url)
            image, _image_width, _image_height = _external_title_card(title)
            _append_external_picture(cell, image, 0 if link_index == 0 else 8)
    if not links:
        _set_cell_text(cell, text)
    for photo in photos:
        if id(photo) in used_photo_ids:
            continue
        path = STORAGE / photo.stored_name
        if path.is_file():
            _append_external_picture(cell, path, 4)
    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP


def _external_links(text):
    for match in URL_PATTERN.finditer(str(text or "")):
        visible = match.group(0).rstrip(".,;:)")
        target = visible if visible.lower().startswith(("http://", "https://")) else f"https://{visible}"
        yield visible, target


def _add_pdf_external_links(path, report):
    """Añade anotaciones URI al PDF convertido cuando LibreOffice no las conserva."""
    import fitz

    links = list(_external_links(getattr(report, "media_impact", None)))
    links.extend(_external_links(getattr(report, "political_impact", None)))
    if not links:
        return
    document = fitz.open(path)
    changed = False
    try:
        for page in document:
            for visible, target in links:
                for rectangle in page.search_for(visible):
                    page.insert_link({"kind": fitz.LINK_URI, "from": rectangle, "uri": target})
                    changed = True
        if changed:
            document.saveIncr()
    finally:
        document.close()


def _set_report_body(cell, text):
    cell.text = ""
    lines = str(text or "N/A").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for index, raw_line in enumerate(lines):
        line = raw_line.rstrip()
        paragraph = cell.paragraphs[0] if index == 0 else cell.add_paragraph()
        paragraph.paragraph_format.space_before = Pt(0)
        paragraph.paragraph_format.space_after = Pt(6 if line else 3)
        paragraph.paragraph_format.line_spacing = 1.12
        run = paragraph.add_run(line)
        run.font.name = "Open Sans"
        run._element.rPr.rFonts.set(qn("w:eastAsia"), "Open Sans")
        run.font.size = Pt(12)
        normalized = line.strip()
        run.bold = bool(
            normalized.endswith(":")
            or re.match(r"^(?:FECHA DE LA OPERACI[ÓO]N|LUGAR|FUERZA INTERVINIENTE|OBJETO|OBSERVACIONES DE CAMPO)\s*:", normalized, re.I)
        )
    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP


def _prevent_row_split(row):
    properties = row._tr.get_or_add_trPr()
    cant_split = OxmlElement("w:cantSplit")
    properties.append(cant_split)


def _repeat_table_header(row):
    properties = row._tr.get_or_add_trPr()
    header = OxmlElement("w:tblHeader")
    header.set(qn("w:val"), "true")
    properties.append(header)


def _style_document_page_cell(cell):
    """Da a cada página anexada un marco uniforme sin alterar el acta."""
    properties = cell._tc.get_or_add_tcPr()
    margins = properties.first_child_found_in("w:tcMar")
    if margins is None:
        margins = OxmlElement("w:tcMar")
        properties.append(margins)
    for side, value in (("top", 90), ("left", 90), ("bottom", 90), ("right", 90)):
        node = margins.find(qn(f"w:{side}"))
        if node is None:
            node = OxmlElement(f"w:{side}")
            margins.append(node)
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")
    borders = properties.first_child_found_in("w:tcBorders")
    if borders is None:
        borders = OxmlElement("w:tcBorders")
        properties.append(borders)
    for side in ("top", "left", "bottom", "right"):
        border = borders.find(qn(f"w:{side}"))
        if border is None:
            border = OxmlElement(f"w:{side}")
            borders.append(border)
        border.set(qn("w:val"), "single")
        border.set(qn("w:sz"), "6")
        border.set(qn("w:color"), "C9D3DC")
    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP


def _make_table_inline(table):
    """Evita que una tabla flotante se superponga con la siguiente al crecer."""
    properties = table._tbl.tblPr
    floating = properties.find(qn("w:tblpPr"))
    if floating is not None:
        properties.remove(floating)


def _apply_open_sans_to_docx(doc):
    """Aplica Open Sans al texto existente y al generado desde la plantilla."""
    for style in doc.styles:
        if hasattr(style, "font"):
            style.font.name = "Open Sans"
    paragraphs = list(doc.paragraphs)
    table_paragraphs = []
    tables = list(doc.tables)
    for section in doc.sections:
        paragraphs.extend(section.header.paragraphs)
        paragraphs.extend(section.footer.paragraphs)
        tables.extend(section.header.tables)
        tables.extend(section.footer.tables)
    for table in tables:
        for row in table.rows:
            for cell in row.cells:
                paragraphs.extend(cell.paragraphs)
                table_paragraphs.extend(cell.paragraphs)
    for paragraph in paragraphs:
        for run in paragraph.runs:
            run.font.name = "Open Sans"
            fonts = run._element.get_or_add_rPr().get_or_add_rFonts()
            for attribute in ("ascii", "hAnsi", "eastAsia", "cs"):
                fonts.set(qn(f"w:{attribute}"), "Open Sans")
    for paragraph in table_paragraphs:
        for run in paragraph.runs:
            run.font.size = Pt(11)


def _apply_disclaimer_typography(doc):
    """Conserva los tamaños corporativos particulares del aviso legal."""
    for table in doc.tables:
        if not table.rows or table.cell(0, 0).text.strip() != "COMPLIANCE DISCLAIMER":
            continue
        for run in table.cell(0, 0).paragraphs[0].runs:
            run.font.size = Pt(10)
            run.bold = True
        if len(table.rows) > 1:
            for paragraph in table.cell(1, 0).paragraphs:
                for run in paragraph.runs:
                    run.font.size = Pt(7.5)
        break


def _add_corporate_table(doc, title, rows):
    table = doc.add_table(rows=1, cols=2)
    table.style = "Table Grid"
    table.autofit = False
    table.columns[0].width, table.columns[1].width = Cm(5.2), Cm(11.5)
    heading = table.rows[0].cells
    heading[0].merge(heading[1])
    _set_cell_text(heading[0], title, color="1E4459", bold=True, size=11)
    for label, value in rows:
        cells = table.add_row().cells
        cells[0].width, cells[1].width = Cm(5.2), Cm(11.5)
        _shade_cell(cells[0], "1E4459")
        _set_cell_text(cells[0], label, color="FFFFFF", bold=True)
        _set_cell_text(cells[1], value, size=9)
    doc.add_paragraph().paragraph_format.space_after = Pt(1)
    return table


def _generate_pdf_reportlab(report, user_id):
    _register_report_fonts()
    output = STORAGE / f"report_{report.id}_{uuid.uuid4().hex}.pdf"
    styles = getSampleStyleSheet()
    styles["BodyText"].fontName = "OpenSans"
    styles["BodyText"].fontSize = 11
    styles["BodyText"].leading = 13.2
    styles.add(ParagraphStyle(name="Section", parent=styles["Heading1"], textColor=REPORT_HEADING_COLOR, fontName="OpenSans-Bold", fontSize=24, leading=28, spaceAfter=14))
    styles.add(ParagraphStyle(name="WhiteBody", parent=styles["BodyText"], textColor=colors.white, fontName="OpenSans"))
    styles.add(ParagraphStyle(name="WhiteLabel", parent=styles["BodyText"], textColor=colors.white, fontName="OpenSans-Bold"))
    styles.add(ParagraphStyle(name="DisclaimerTitle", parent=styles["WhiteLabel"], fontSize=10, leading=12))
    styles.add(ParagraphStyle(name="DisclaimerBody", parent=styles["WhiteBody"], fontSize=7.5, leading=9))
    disclaimer = Table([
        [Paragraph("COMPLIANCE DISCLAIMER", styles["DisclaimerTitle"])],
        [Paragraph(DISCLAIMER, styles["DisclaimerBody"])],
    ], colWidths=[16.7*cm])
    disclaimer.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#C00000")),
        ("TEXTCOLOR", (0, 0), (-1, -1), colors.white),
        ("BOX", (0, 0), (-1, -1), .5, colors.HexColor("#8A0000")),
        ("LEFTPADDING", (0, 0), (-1, -1), 7), ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story = [Spacer(1, 1), PageBreak(), Paragraph(f"{report.country.upper()} – SEIZURE REPORT", styles["Section"]), disclaimer, Spacer(1, .5*cm)]
    rows, section_rows = [], []
    def split_pdf_value(value, limit=1200):
        """Divide textos extensos para que ninguna fila sea más alta que una página."""
        remaining = str(value)
        chunks = []
        while len(remaining) > limit:
            cut = remaining.rfind(" ", 0, limit + 1)
            if cut < limit // 2:
                cut = limit
            chunks.append(remaining[:cut].strip())
            remaining = remaining[cut:].strip()
        chunks.append(remaining or "N/A")
        return chunks

    for title, values in _report_sections(report):
        section_rows.append(len(rows)); rows.append([Paragraph(f"<b>{title}</b>", styles["BodyText"]), ""])
        for key, value in values:
            for chunk_index, chunk in enumerate(split_pdf_value(value)):
                rows.append([
                    Paragraph(key if chunk_index == 0 else "", styles["WhiteLabel"]),
                    Paragraph(escape(chunk).replace("\n", "<br/>"), styles["BodyText"]),
                ])
    table = Table(rows, colWidths=[5.2*cm, 11.5*cm], repeatRows=0)
    commands = [("GRID",(0,0),(-1,-1),.35,colors.HexColor("#9aa7b7")),("VALIGN",(0,0),(-1,-1),"TOP"),("LEFTPADDING",(0,0),(-1,-1),6),("RIGHTPADDING",(0,0),(-1,-1),6),("TOPPADDING",(0,0),(-1,-1),6),("BOTTOMPADDING",(0,0),(-1,-1),6)]
    for index in range(len(rows)):
        if index in section_rows:
            commands += [("SPAN",(0,index),(1,index)),("TEXTCOLOR",(0,index),(1,index),NAVY),("BACKGROUND",(0,index),(1,index),colors.white)]
        else:
            commands += [("BACKGROUND",(0,index),(0,index),NAVY),("TEXTCOLOR",(0,index),(0,index),colors.white)]
    table.setStyle(TableStyle(commands)); story += [table]
    def pdf_section_heading(title):
        heading = Table([[Paragraph(title, styles["WhiteLabel"])]], colWidths=[16.7*cm])
        heading.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), NAVY), ("TEXTCOLOR", (0, 0), (-1, -1), colors.white),
            ("BOX", (0, 0), (-1, -1), .5, NAVY), ("LEFTPADDING", (0, 0), (-1, -1), 7),
            ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ]))
        return heading
    photos = _ordered_report_photos(report)
    if photos: story += [PageBreak(), pdf_section_heading("PICTURES OF THE OPERATION"), Spacer(1, .35*cm)]
    for index, photo in enumerate(photos):
        path = STORAGE/photo.stored_name; w,h = _photo_dimensions(path, 16.5*cm, 23*cm)
        story += [RLImage(str(path), width=w, height=h)]
        caption = _photo_caption(photo, index)
        if caption:
            story.append(Paragraph(caption, styles["BodyText"]))
        story.append(Spacer(1,.4*cm))
        if index < len(photos)-1: story.append(PageBreak())
    documents, seen_documents = [], set()
    for item in report.files:
        signature = (item.original_name, item.size_bytes)
        if item.kind == "document" and item.include_in_report and item.mime_type == "application/pdf" and signature not in seen_documents:
            documents.append(item)
            seen_documents.add(signature)
    if documents:
        story += [PageBreak(), pdf_section_heading("POLICE REPORT: CONFIDENTIAL"), Spacer(1, .4*cm),
                  Paragraph("The original police documentation is attached in full on the following pages.", styles["BodyText"])]
    def page_decoration(canvas, document):
        canvas.saveState()
        cover = _seizure_template_asset("cover.png")
        if document.page == 1 and cover.exists():
            canvas.drawImage(str(cover), 0, 0, width=A4[0], height=A4[1], preserveAspectRatio=True, mask="auto")
            canvas.restoreState()
            return
        logo = _seizure_template_asset("cba-logo.png")
        if logo.exists():
            canvas.drawImage(str(logo), 1.7*cm, A4[1]-1.2*cm, width=3.6*cm, height=.8*cm, preserveAspectRatio=True, mask="auto")
        canvas.setFillColor(NAVY); canvas.setFont("OpenSans", 7)
        canvas.drawRightString(A4[0]-1.7*cm, A4[1]-.85*cm, "CORPORATE INTELLIGENCE IN ACTION")
        canvas.setStrokeColor(CYAN); canvas.setLineWidth(1)
        canvas.line(1.7*cm, 1.25*cm, A4[0]-1.7*cm, 1.25*cm)
        canvas.setFillColor(NAVY); canvas.setFont("OpenSans-Bold", 8)
        canvas.drawString(1.7*cm, .8*cm, "CONFIDENTIAL REPORT")
        canvas.drawRightString(A4[0]-1.7*cm, .8*cm, f"PAGE {document.page}")
        canvas.restoreState()
    SimpleDocTemplate(str(output), pagesize=A4, rightMargin=1.7*cm,leftMargin=1.7*cm,topMargin=1.6*cm,bottomMargin=1.6*cm, title="Seizure Report").build(story, onFirstPage=page_decoration, onLaterPages=page_decoration)
    if documents:
        merged = PdfWriter();
        for page in PdfReader(str(output)).pages: merged.add_page(page)
        for attachment in documents:
            for page in PdfReader(str(STORAGE/attachment.stored_name)).pages: merged.add_page(page)
        with output.open("wb") as stream: merged.write(stream)
    return output


def generate_docx(report, user_id):
    # `assets` se monta como volumen en producción y puede ocultar los archivos
    # incluidos en la imagen. La plantilla canónica vive fuera de ese volumen;
    # la ruta anterior se conserva para instalaciones existentes.
    template = PACKAGED_TEMPLATE_DIR / "corporate-seizure-report.docx"
    if not template.exists():
        template = TEMPLATE_DIR / "corporate-seizure-report.docx"
    if not template.exists():
        raise HTTPException(500, "No se encontró la plantilla corporativa del Seizure Report")

    output = STORAGE / f"report_{report.id}_{uuid.uuid4().hex}.docx"
    doc = Document(str(template))
    values = dict(_report_values(report))

    for paragraph in doc.paragraphs:
        if "SEIZURE REPORT" in paragraph.text.upper():
            paragraph.clear()
            paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
            paragraph.style.font.italic = False
            run = paragraph.add_run(f"{(report.country or 'ARGENTINA').upper()} – SEIZURE REPORT")
            run.bold = True
            run.italic = False
            run.font.name = "Open Sans"
            run.font.size = Pt(24)
            run.font.color.rgb = RGBColor.from_string("1E4459")
            fonts = run._element.get_or_add_rPr().get_or_add_rFonts()
            for attribute in ("ascii", "hAnsi", "eastAsia", "cs"):
                fonts.set(qn(f"w:{attribute}"), "Open Sans")
            break

    target = doc.tables[1]
    for row, key in enumerate(("DATE", "ORIGIN OF THE CASE", "SEARCH AND WARRANT TARGETS", "AMOUNT OF SEIZED GOODS", "INFRINGERS", "ADDRESS"), 1):
        _set_cell_text(target.cell(row, 1), values[key])

    authorities = doc.tables[2]
    _make_table_inline(authorities)
    for row, key in ((1, "LAW ENFORCEMENT AGENCY"), (2, "JUDGE")):
        _set_cell_text(authorities.cell(row, 1), values[key])

    external_impact = next(
        table for table in doc.tables
        if table.cell(0, 0).text.strip() == "EXTERNAL IMPACT"
    )
    _make_table_inline(external_impact)
    _set_external_impact_cell(
        external_impact.cell(1, 1), values["MEDIA"],
        _external_impact_photos(report, MEDIA_IMPACT_PHOTO_SCOPE),
        _external_impact_titles(report, MEDIA_IMPACT_PHOTO_SCOPE),
    )
    _set_external_impact_cell(
        external_impact.cell(2, 1), values["POLITICS"],
        _external_impact_photos(report, POLITICAL_IMPACT_PHOTO_SCOPE),
        _external_impact_titles(report, POLITICAL_IMPACT_PHOTO_SCOPE),
    )

    internal = next(
        table for table in doc.tables
        if table.cell(0, 0).text.strip() == "INTERNAL INFORMATION"
    )
    _make_table_inline(internal)
    _set_cell_text(internal.cell(1, 1), values["PROPOSED FEES"])
    _set_cell_text(internal.cell(2, 1), values["INTERNAL REFERENCE"])

    photo_table = next(table for table in doc.tables if table.cell(0, 0).text.strip() == "PICTURES OF THE OPERATION")
    photo_cell = photo_table.rows[1].cells[0]
    photo_cell.text = ""
    photos = _ordered_report_photos(report)
    if not photos:
        _set_cell_text(photo_cell, "N/A")
    report_brands = list(getattr(report, "brand_names", []) or [])
    for index, photo in enumerate(photos):
        path = STORAGE / photo.stored_name
        width, height = _photo_dimensions(path, 16.5 * cm, 22.0 * cm)
        paragraph = photo_cell.paragraphs[0] if index == 0 else photo_cell.add_paragraph()
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        paragraph.add_run().add_picture(str(path), width=Cm(width / cm), height=Cm(height / cm))
        fallback_brand = report_brands[0] if len(report_brands) == 1 else None
        caption = photo_cell.add_paragraph(_photo_caption(photo, index, fallback_brand))
        caption.alignment = WD_ALIGN_PARAGRAPH.CENTER
        if index < len(photos) - 1:
            caption.paragraph_format.page_break_after = True

    police_table = next(
        table for table in doc.tables
        if any(row.cells[0].text.strip() == "POLICE REPORT: CONFIDENTIAL" for row in table.rows)
    )
    police_header_index = next(
        index for index, row in enumerate(police_table.rows)
        if row.cells[0].text.strip() == "POLICE REPORT: CONFIDENTIAL"
    )
    police_table.autofit = False
    police_table.cell(police_header_index, 0).paragraphs[0].paragraph_format.page_break_before = True
    summary_cell = police_table.cell(police_header_index + 1, 0)
    # La plantilla corporativa mantiene esta celda vacía. El acta policial se
    # incorpora completa, página por página, inmediatamente después.
    summary_cell.text = ""
    _repeat_table_header(police_table.rows[police_header_index])

    # Word no permite anexar un PDF de forma nativa conservando sus páginas.
    # Renderizamos cada página del acta como imagen para que el documento
    # original quede completo, legible y en el mismo orden al final del informe.
    source_documents, seen_documents = [], set()
    for item in report.files:
        if item.kind != "document" or not item.include_in_report or item.mime_type != "application/pdf":
            continue
        signature = (item.original_name, item.size_bytes)
        if signature not in seen_documents:
            source_documents.append(item)
            seen_documents.add(signature)
    if source_documents:
        import fitz

        page_index = 0
        for source in source_documents:
            source_path = STORAGE / source.stored_name
            if not source_path.is_file():
                continue
            with fitz.open(source_path) as police_pdf:
                for page in police_pdf:
                    target_row = police_table.rows[police_header_index + 1] if page_index == 0 else police_table.add_row()
                    target_cell = target_row.cells[0]
                    _prevent_row_split(target_row)
                    target_cell.text = ""
                    _style_document_page_cell(target_cell)
                    paragraph = target_cell.paragraphs[0]
                    paragraph.paragraph_format.page_break_before = page_index > 0
                    paragraph.paragraph_format.space_before = Pt(0)
                    paragraph.paragraph_format.space_after = Pt(0)
                    paragraph.paragraph_format.keep_together = True
                    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    pixmap = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), alpha=False)
                    image = BytesIO(pixmap.tobytes("jpeg", jpg_quality=92))
                    # La celda útil de la plantilla mide 14,98 cm. Se deja
                    # margen para que el acta nunca sobresalga del cuadro.
                    page_width = 14.35
                    page_height = page_width * page.rect.height / page.rect.width
                    if page_height > 21.7:
                        page_height = 21.7
                        page_width = page_height * page.rect.width / page.rect.height
                    paragraph.add_run().add_picture(image, width=Cm(page_width), height=Cm(page_height))
                    page_index += 1
    _apply_open_sans_to_docx(doc)
    _apply_disclaimer_typography(doc)
    doc.save(output)
    return output


def generate_pdf(report, user_id):
    """Convierte el Word canónico para que PDF y vista previa conserven su diseño."""
    executable = shutil.which("libreoffice") or shutil.which("soffice")
    if not executable:
        raise HTTPException(500, "LibreOffice no está disponible para generar el PDF desde el Word")
    word = generate_docx(report, user_id)
    profile = Path("/tmp") / f"seizure-libreoffice-{uuid.uuid4().hex}"
    try:
        result = subprocess.run(
            [executable, "--headless", f"-env:UserInstallation=file://{profile}",
             "--convert-to", "pdf", "--outdir", str(STORAGE), str(word)],
            capture_output=True, text=True, timeout=120, check=False,
        )
        output = word.with_suffix(".pdf")
        if result.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
            raise HTTPException(500, "No se pudo convertir el Word corporativo a PDF")
        _add_pdf_external_links(output, report)
        return output
    finally:
        word.unlink(missing_ok=True)
        shutil.rmtree(profile, ignore_errors=True)


def register_version(db, report, path, fmt, user_id):
    version = (db.query(SeizureDocumentVersion).filter_by(report_id=report.id, format=fmt).count() + 1)
    row=SeizureDocumentVersion(report_id=report.id,version=version,format=fmt,stored_name=path.name,generated_by=user_id)
    db.add(row); db.flush()
    audit_event(db, report.id, user_id, "DOCUMENT_GENERATED", entity_type="document_version", entity_id=row.id,
                details={"format": fmt, "version": version, "file": path.name})
    db.commit()
    return row
