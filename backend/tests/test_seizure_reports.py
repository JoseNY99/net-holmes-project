"""Pruebas del núcleo documental del módulo Seizure Report."""

from datetime import date
import asyncio
import base64
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from docx import Document
from docx.oxml.ns import qn
from PIL import Image
from pypdf import PdfReader
from starlette.datastructures import Headers, UploadFile
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models  # noqa: F401 - registra el metadata completo
from database import Base
from models.brand import Brand
from models.seizure_report import SeizureFile, SeizureReport
from models.user import User
from schemas.seizure_report import ProductIn, SeizureReportIn, TargetIn
from services import article_capture_service
from services import seizure_report_service as service
from routers import seizure_reports as seizure_router
from services.procedure_reference_service import assign_reference


def fake_report():
    return SimpleNamespace(
        id=99, country="Argentina", province="CABA", city="CABA", operation_date=date(2026, 9, 7),
        case_origin="Inspección", client_name="Nike", brand_name="Nike", brand_names=["Nike"], brand_code="NI",
        police_agency="Policía de la Ciudad", police_unit="División Conductas Ilícitas",
        court="Juzgado PCyF 35", judge="Dra. Celsa Ramírez", media_impact="N/A", political_impact="N/A",
        proposed_fees="450", currency="USD", internal_reference="001-26-NI", seized_goods_total=1250,
        operation_summary="Resultado positivo del procedimiento.",
        products=[SimpleNamespace(brand_name="Nike", client_name="Nike", category="Calzado", description="Zapatillas incautadas", quantity=1250, unit="unidades", notes=None)],
        targets=[SimpleNamespace(establishment_name=None,address="Castelli 264, CABA",investigated_party=None)],
        files=[],
    )


def test_brand_codes_from_corporate_catalogue():
    assert service.brand_code("Puma") == "PU"
    assert service.brand_code("New Era") == "NE"
    assert service.brand_code("Alo") == "AL"


def test_external_impact_txt_maps_media_and_government_separately():
    parsed = service.parse_external_impact_text(
        "Media:\nhttps://noticias.example/operativo\nGovernment:\nMinisterio de Seguridad informó el procedimiento"
    )
    assert parsed == {
        "media_impact": "https://noticias.example/operativo",
        "political_impact": "Ministerio de Seguridad informó el procedimiento",
    }


def test_automatic_access_block_is_detected_without_hiding_normal_articles():
    assert article_capture_service._is_automated_access_block("Bloqueo: acceso automatizado.")
    assert not article_capture_service._is_automated_access_block("Acceso público a la noticia")
    assert article_capture_service._is_usable_heading("Título completo de la noticia", {"width": 700, "height": 90})
    assert not article_capture_service._is_usable_heading("Título completo de la noticia", {"width": 700, "height": 600})


def test_facebook_capture_branch_is_limited_to_facebook_hosts():
    assert article_capture_service._is_facebook_host("www.facebook.com")
    assert article_capture_service._is_facebook_host("m.facebook.com")
    assert not article_capture_service._is_facebook_host("facebook.example.com")
    assert not article_capture_service._is_facebook_host("noticias.com")


def test_external_impact_uses_latest_capture_for_reloaded_url():
    old = SimpleNamespace(kind="photo", include_in_report=True, brand_name=service.MEDIA_IMPACT_PHOTO_SCOPE, caption="https://example.com/nota", stored_name="old.jpg")
    new = SimpleNamespace(kind="photo", include_in_report=True, brand_name=service.MEDIA_IMPACT_PHOTO_SCOPE, caption="https://example.com/nota", stored_name="new.jpg")
    report = SimpleNamespace(files=[old, new])
    assert service._external_impact_photos(report, service.MEDIA_IMPACT_PHOTO_SCOPE) == [new]


def test_external_impact_discards_legacy_full_page_capture(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "STORAGE", tmp_path)
    Image.new("RGB", (1280, 900), "white").save(tmp_path / "legacy.jpg")
    Image.new("RGB", (1100, 180), "white").save(tmp_path / "title.jpg")
    legacy = SimpleNamespace(kind="photo", include_in_report=True, brand_name=service.MEDIA_IMPACT_PHOTO_SCOPE, caption="https://example.com/legacy", stored_name="legacy.jpg")
    title = SimpleNamespace(kind="photo", include_in_report=True, brand_name=service.MEDIA_IMPACT_PHOTO_SCOPE, caption="https://example.com/title", stored_name="title.jpg")
    report = SimpleNamespace(files=[legacy, title])
    assert service._external_impact_photos(report, service.MEDIA_IMPACT_PHOTO_SCOPE) == [title]


def test_external_title_falls_back_to_readable_url_slug():
    assert service._title_from_external_url(
        "https://argentina.gob.ar/noticias/en-la-rioja-incautaron-mercaderia-de-origen-extranjero"
    ) == "En la rioja incautaron mercaderia de origen extranjero"


def test_media_photo_is_embedded_in_media_cell_and_not_operation_photos(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "STORAGE", tmp_path)
    Image.new("RGB", (640, 120), (20, 80, 130)).save(tmp_path / "news.jpg")
    Image.new("RGB", (640, 120), (30, 110, 80)).save(tmp_path / "politics.jpg")
    report = fake_report()
    report.media_impact = "https://fenix951.com.ar/noticia.php?id=357247\nelindependiente.com.ar/pagina.php?id=386218"
    report.political_impact = "https://www.argentina.gob.ar/noticias/operativo"
    report.files = [
        SimpleNamespace(
            kind="photo", include_in_report=True, stored_name="news.jpg", original_name="news.jpg",
            brand_name=service.MEDIA_IMPACT_PHOTO_SCOPE, caption="https://fenix951.com.ar/noticia.php?id=357247", establishment="Título de la noticia",
        ),
        SimpleNamespace(
            kind="photo", include_in_report=True, stored_name="politics.jpg", original_name="politics.jpg",
            brand_name=service.POLITICAL_IMPACT_PHOTO_SCOPE, caption="https://www.argentina.gob.ar/noticias/operativo", establishment="Título oficial",
        ),
    ]
    word = service.generate_docx(report, 1)
    opened = Document(str(word))
    impact = next(table for table in opened.tables if table.cell(0, 0).text == "EXTERNAL IMPACT")
    assert impact.cell(1, 1).text.strip().startswith("https://fenix951.com.ar/noticia.php?id=357247")
    assert impact.cell(1, 1)._tc.xml.index("w:hyperlink") < impact.cell(1, 1)._tc.xml.index("w:drawing")
    assert impact.cell(2, 1)._tc.xml.index("w:hyperlink") < impact.cell(2, 1)._tc.xml.index("w:drawing")
    hyperlink_targets = {
        relationship.target_ref for relationship in opened.part.rels.values()
        if relationship.reltype.endswith("/hyperlink")
    }
    assert "https://fenix951.com.ar/noticia.php?id=357247" in hyperlink_targets
    assert "https://elindependiente.com.ar/pagina.php?id=386218" in hyperlink_targets
    assert "https://www.argentina.gob.ar/noticias/operativo" in hyperlink_targets
    pictures = next(table for table in opened.tables if table.cell(0, 0).text == "PICTURES OF THE OPERATION")
    assert pictures.rows[1].cells[0].text == "N/A"
    # Una captura MEDIA, una tarjeta para el enlace sin captura y una captura POLITICS.
    assert len(opened.inline_shapes) == 3
    pdf = service.generate_pdf(report, 1)
    pdf_targets = set()
    for page in PdfReader(str(pdf)).pages:
        for reference in page.get("/Annots", []):
            annotation = reference.get_object()
            action = annotation.get("/A") or {}
            if action.get("/URI"):
                pdf_targets.add(action["/URI"])
    assert "https://fenix951.com.ar/noticia.php?id=357247" in pdf_targets
    assert "https://elindependiente.com.ar/pagina.php?id=386218" in pdf_targets
    assert "https://www.argentina.gob.ar/noticias/operativo" in pdf_targets


def test_singular_feminine_imputada_is_included_in_infringers(monkeypatch):
    class Page:
        def extract_text(self):
            return "IMPUTADA: María Ejemplo, DNI 12.345.678\nBREVE RESEÑA: Resultado positivo"

    monkeypatch.setattr(service, "PdfReader", lambda _source: SimpleNamespace(pages=[Page()]))
    extracted = service.extract_police_pdf(object())
    assert "María Ejemplo" in extracted["infringers"]


def test_external_impact_txt_generates_automatic_media_captures(monkeypatch):
    monkeypatch.setattr(seizure_router, "capture_article_previews", lambda urls: [
        {"url": url, "title": f"Título {index}", "filename": f"capture_{index}.jpg", "content": f"jpeg-{index}".encode()}
        for index, url in enumerate(urls, 1)
    ])
    upload = UploadFile(
        BytesIO(b"Media:\nhttps://noticias.com/nota\nGovernment:\nhttps://argentina.gob.ar/noticias/operativo"),
        filename="impacto.txt", headers=Headers({"content-type": "text/plain"}),
    )
    result = asyncio.run(seizure_router.extract_external_impact(upload, _user=SimpleNamespace()))
    assert result["media_impact"] == "https://noticias.com/nota"
    assert result["political_impact"] == "https://argentina.gob.ar/noticias/operativo"
    assert [capture["section"] for capture in result["captures"]] == ["media", "politics"]
    assert base64.b64decode(result["captures"][0]["base64"]) == b"jpeg-1"
    assert base64.b64decode(result["captures"][1]["base64"]) == b"jpeg-2"


def test_structured_police_sections_keep_people_units_court_and_address_separate(monkeypatch):
    class Page:
        def extract_text(self):
            return "\n".join([
                "DIRECCIÓN DE INVESTIGACIONES",
                "DIVISIÓN DELITOS COMPLEJOS",
                "DOMICILIO DEL OBJETIVO: Ruta Nacional 40 y Esandi, Bariloche, Río Negro",
                "IMPUTADA: María Ejemplo, DNI 12.345.678, Domicilio: Calle Interna 123",
                "ORGANISMOS INTERVINIENTES: Gendarmería Nacional Argentina",
                "FISCALÍA INTERVINIENTE: Fiscalía Federal de Bariloche",
                "BREVE RESEÑA: Resultado positivo.",
            ])

    monkeypatch.setattr(service, "PdfReader", lambda _source: SimpleNamespace(pages=[Page()]))
    data = service.extract_police_pdf(object())
    assert data["targets"] == ["Ruta Nacional 40 y Esandi, Bariloche, Río Negro"]
    assert "María Ejemplo" in data["infringers"] and "Gendarmería" not in data["infringers"]
    assert data["police_unit"] == "DIRECCIÓN DE INVESTIGACIONES / DIVISIÓN DELITOS COMPLEJOS"
    assert data["court"] == "Fiscalía Federal de Bariloche"


def test_official_reference_formats_and_emission_year(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'references.db'}")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    intelligence, _ = assign_reference(db, "INTELIGENCIA", "Puma")
    market_study, _ = assign_reference(db, "ESTUDIO_MERCADO", "Nike")
    seizure, _ = assign_reference(db, "ALLANAMIENTO", "Puma")
    assert intelligence.endswith("-IN-PU") and intelligence[:3] == "001"
    assert market_study.endswith("-IN-NI") and market_study[:3] == "002"
    assert seizure.endswith("-PU") and "-IN-" not in seizure and seizure[:3] == "001"


def test_word_and_pdf_without_photos(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "STORAGE", tmp_path)
    monkeypatch.setattr(service, "TEMPLATE_DIR", Path(__file__).resolve().parents[1] / "assets" / "seizure_templates")
    report = fake_report()
    pdf = service.generate_pdf(report, 1)
    word = service.generate_docx(report, 1)
    assert len(PdfReader(str(pdf)).pages) >= 2
    opened = Document(str(word))
    title = next(paragraph for paragraph in opened.paragraphs if "ARGENTINA – SEIZURE REPORT" in paragraph.text)
    assert title.style.font.italic is False
    assert title.runs[0].bold is True
    assert title.runs[0].italic is False
    assert title.runs[0].font.size.pt == 24
    assert str(title.runs[0].font.color.rgb) == "1E4459"
    disclaimer = next(table for table in opened.tables if table.cell(0, 0).text == "COMPLIANCE DISCLAIMER")
    assert all(run.font.size.pt == 10 for run in disclaimer.cell(0, 0).paragraphs[0].runs if run.text)
    assert all(
        run.font.size.pt == 7.5
        for paragraph in disclaimer.cell(1, 0).paragraphs for run in paragraph.runs if run.text
    )
    assert opened.tables[1].cell(1, 1).text == "September 7th, 2026"
    assert opened.tables[1].cell(3, 1).text == "Castelli 264, CABA"
    assert opened.tables[1].cell(6, 0).text == "ADDRESS"
    assert opened.tables[1].cell(6, 1).text == "Castelli 264, CABA"
    headings = [table.cell(0, 0).text for table in opened.tables]
    assert "SEIZED PRODUCTS" not in headings
    assert "INTERNAL INFORMATION" in headings
    internal = next(table for table in opened.tables if table.cell(0, 0).text == "INTERNAL INFORMATION")
    authorities = next(table for table in opened.tables if table.cell(0, 0).text == "AUTHORITIES")
    assert authorities._tbl.tblPr.find(qn("w:tblpPr")) is None
    assert internal._tbl.tblPr.find(qn("w:tblpPr")) is None
    assert internal.cell(1, 1).text == "USD $450"
    assert internal.cell(2, 1).text == "001-26-NI"
    police = next(
        table for table in opened.tables
        if any(row.cells[0].text == "POLICE REPORT: CONFIDENTIAL" for row in table.rows)
    )
    police_header_index = next(
        index for index, row in enumerate(police.rows)
        if row.cells[0].text == "POLICE REPORT: CONFIDENTIAL"
    )
    assert police.cell(police_header_index + 1, 0).text == ""
    assert opened.tables[1].cell(5, 1).text == "N/A"
    assert all(
        run.font.size and run.font.size.pt == 11
        for table in opened.tables if table.cell(0, 0).text != "COMPLIANCE DISCLAIMER" for row in table.rows for cell in row.cells
        for paragraph in cell.paragraphs for run in paragraph.runs if run.text
    )
    assert pdf.stat().st_size > 1000 and word.stat().st_size > 1000


def test_word_flow_tables_are_inline(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "STORAGE", tmp_path)
    report = fake_report()
    report.police_agency = "Policía de la Ciudad de Buenos Aires"
    report.police_unit = "SUPERINTENDENCIA DE INVESTIGACIONES FEDERALES / DIRECCIÓN GENERAL DE DELITOS COMPLEJOS / DEPARTAMENTO DELITOS ECONÓMICOS"
    report.court = "JUZGADO NACIONAL EN LO CRIMINAL Y CORRECCIONAL NRO. 3"
    opened = Document(str(service.generate_docx(report, 1)))
    authorities = next(table for table in opened.tables if table.cell(0, 0).text == "AUTHORITIES")
    internal = next(table for table in opened.tables if table.cell(0, 0).text == "INTERNAL INFORMATION")
    assert authorities._tbl.tblPr.find(qn("w:tblpPr")) is None
    assert internal._tbl.tblPr.find(qn("w:tblpPr")) is None


def test_word_appends_every_page_of_police_pdf(monkeypatch, tmp_path):
    from reportlab.pdfgen import canvas

    monkeypatch.setattr(service, "STORAGE", tmp_path)
    monkeypatch.setattr(service, "TEMPLATE_DIR", Path(__file__).resolve().parents[1] / "assets" / "seizure_templates")
    police_path = tmp_path / "police-report.pdf"
    police = canvas.Canvas(str(police_path))
    for page_number in range(1, 4):
        police.drawString(40, 800, f"ACTA POLICIAL PAGINA {page_number}")
        police.showPage()
    police.save()
    report = fake_report()
    report.files = [SimpleNamespace(
        kind="document", include_in_report=True, mime_type="application/pdf",
        original_name="police-report.pdf", stored_name="police-report.pdf",
        size_bytes=police_path.stat().st_size,
    )]

    word = service.generate_docx(report, 1)
    opened = Document(str(word))

    assert len(opened.inline_shapes) == 3
    assert all(shape.width.cm <= 14.36 for shape in opened.inline_shapes)
    police_table = next(
        table for table in opened.tables
        if any(row.cells[0].text == "POLICE REPORT: CONFIDENTIAL" for row in table.rows)
    )
    police_header_index = next(
        index for index, row in enumerate(police_table.rows)
        if row.cells[0].text == "POLICE REPORT: CONFIDENTIAL"
    )
    assert len(police_table.rows) == police_header_index + 4
    for row in police_table.rows[police_header_index + 1:]:
        assert row._tr.trPr.find(qn("w:cantSplit")) is not None
        borders = row.cells[0]._tc.tcPr.find(qn("w:tcBorders"))
        assert borders is not None and borders.find(qn("w:bottom")).get(qn("w:color")) == "C9D3DC"


def test_extract_police_report_fields():
    # La extracción tolera documentos parciales: se prueban patrones sobre un PDF mínimo generado.
    from reportlab.pdfgen import canvas
    from io import BytesIO
    stream=BytesIO(); pdf=canvas.Canvas(stream); pdf.drawString(30,800,"FECHA: MIERCOLES 07/10/2026"); pdf.drawString(30,780,"CAUSA: MPF 146240/2026"); pdf.save(); stream.seek(0)
    data=service.extract_police_pdf(stream)
    assert "07/10/2026" in data["operation_date_text"]
    assert data["court_case_number"] == "MPF 146240/2026"


def test_extract_real_police_structure_fields():
    from reportlab.pdfgen import canvas
    from io import BytesIO
    stream=BytesIO(); pdf=canvas.Canvas(stream)
    lines=["DCC 3", "ASUNTO: INSPECCION LEY DE MARCAS OS 7998/2026", "FECHA: 23/09/2026",
           "LUGAR: Pueyrredón 241, CABA", "IMPUTADO: Persona identificada",
           "MAGISTRADO INTERVENTOR: Fiscalía PCyF Nro 4", "RECURSOS: Personal de brigada",
           "SECUESTRO: SEIS MIL TRESCIENTOS NUEVE (6.309) prendas marcas NIKE, PUMA, LACOSTE",
           "RESEÑA: Resultado positivo de la inspección."]
    for index,line in enumerate(lines): pdf.drawString(30,800-index*22,line)
    pdf.save(); stream.seek(0)
    data=service.extract_police_pdf(stream)
    assert data["operation_date"] == "2026-09-23"
    assert data["targets"] == ["Pueyrredón 241, CABA"]
    assert data["seized_goods_total"] == 6309
    assert {"Nike", "Puma", "Lacoste"}.issubset(set(data["identified_brands"]))


def test_police_location_stops_before_sintesis_and_normalizes_cordoba():
    from reportlab.pdfgen import canvas
    from io import BytesIO
    stream = BytesIO(); pdf = canvas.Canvas(stream)
    lines = [
        "FECHA: 22 de marzo del 2026",
        "LUGAR: RN 9, km 729, Peaje Juárez Celman (Cba).",
        "SINTESIS: Origen localidad de Oran Provincia de Salta, destino final Liniers CABA.",
        "Interviene Juzgado Federal Nro 3 de Córdoba",
    ]
    for index, line in enumerate(lines): pdf.drawString(20, 800 - index * 22, line)
    pdf.save(); stream.seek(0)
    data = service.extract_police_pdf(stream)
    assert data["targets"] == ["RN 9, km 729, Peaje Juárez Celman (Cba)"]
    assert data["city"] == "Juárez Celman"
    assert data["province"] == "Córdoba"


def test_police_location_uses_commercial_site_not_multiple_personal_domiciles():
    from reportlab.pdfgen import canvas
    from io import BytesIO
    stream = BytesIO(); pdf = canvas.Canvas(stream)
    lines = [
        "ASUNTO: Finalización de órdenes de allanamiento",
        "RESEÑA: Se allanaron locales comerciales dentro de la Feria Comercial LA GRAN DULCE, sita en Av. General Paz y 27 de Febrero, Villa Celina, La Matanza, PBA, arrojando resultados positivos.",
        "IMPUTADOS:",
        "1- Persona Uno, Domicilio: Calle Uno 123, CABA",
        "2- Persona Dos, Domicilio: Calle Dos 456, PBA",
    ]
    for index, line in enumerate(lines): pdf.drawString(20, 800 - index * 22, line)
    pdf.save(); stream.seek(0)
    data = service.extract_police_pdf(stream)
    assert data["targets"] == ["Av. General Paz y 27 de Febrero, Villa Celina, La Matanza, PBA"]
    assert data["city"] == "Villa Celina"
    assert data["province"] == "Buenos Aires"


def test_police_location_handles_pdf_text_spacing_and_filename_caba_fallback():
    assert service._police_location_details(
        "Av. General Paz y 27 de Febrero, Villa Celina, La Matanza, PB A"
    ) == ("Villa Celina", "Buenos Aires")

    from reportlab.pdfgen import canvas
    from io import BytesIO
    stream = BytesIO(); pdf = canvas.Canvas(stream)
    pdf.drawString(20, 800, "LUGAR: Av. Avellaneda 3484, galería MAAIAN")
    pdf.save(); stream.seek(0)
    data = service.extract_police_pdf(
        stream, source_name="DIVISIÓN SALUD AVELLANEDA 3484 CABA.pdf"
    )
    assert data["targets"] == ["Av. Avellaneda 3484, galería MAAIAN"]
    assert data["city"] == data["province"] == "CABA"


def test_report_target_format_normalizes_province_and_keeps_caba_city_only():
    report = fake_report()
    report.targets = [SimpleNamespace(
        establishment_name=None,
        address="Av. General Paz y 27 de Febrero, Villa Celina, La Matanza, PBA",
        city="Villa Celina", province="Buenos Aires", investigated_party=None,
    )]
    values = dict(service._report_values(report))
    assert values["SEARCH AND WARRANT TARGETS"] == (
        "Av. General Paz y 27 de Febrero, Villa Celina, La Matanza, Buenos Aires"
    )

    report.targets = [SimpleNamespace(
        establishment_name=None,
        address="PASTEUR 264, COMUNA 03, Ciudad Autónoma de Buenos Aires",
        city="CABA", province="CABA", investigated_party=None,
    )]
    values = dict(service._report_values(report))
    assert values["SEARCH AND WARRANT TARGETS"] == (
        "PASTEUR 264, COMUNA 03, Ciudad Autónoma de Buenos Aires"
    )


def test_police_hierarchy_is_not_mistaken_for_the_force():
    from reportlab.pdfgen import canvas
    from io import BytesIO
    stream=BytesIO(); pdf=canvas.Canvas(stream)
    lines=["DIRECCIÓN LUCHA CONTRA EL CIBERCRIMEN", "DEPARTAMENTO DELITOS TECNOLÓGICOS", "FECHA: 23/09/2026"]
    for index,line in enumerate(lines): pdf.drawString(30,800-index*22,line)
    pdf.save(); stream.seek(0)
    data=service.extract_police_pdf(stream)
    assert data["police_agency"] is None
    assert "DIRECCIÓN LUCHA CONTRA EL CIBERCRIMEN" in data["police_unit"]
    assert "DEPARTAMENTO DELITOS TECNOLÓGICOS" in data["police_unit"]


def test_police_force_is_not_assumed_without_intervening_section():
    from reportlab.pdfgen import canvas
    from io import BytesIO
    stream=BytesIO(); pdf=canvas.Canvas(stream)
    lines=["POLICÍA DE LA CIUDAD", "DIRECCIÓN LUCHA CONTRA EL CIBERCRIMEN", "DIVISIÓN CONDUCTAS TECNOLÓGICAS"]
    for index,line in enumerate(lines): pdf.drawString(30,800-index*22,line)
    pdf.save(); stream.seek(0)
    data=service.extract_police_pdf(stream)
    assert data["police_agency"] is None
    assert "DIRECCIÓN LUCHA CONTRA EL CIBERCRIMEN" in data["police_unit"]


def test_organismos_actuantes_does_not_become_an_infringer():
    from reportlab.pdfgen import canvas
    from io import BytesIO
    stream=BytesIO(); pdf=canvas.Canvas(stream)
    lines=["IMPUTADOS: Teresa Rojas", "ORGANISMOS ACTUANTES: Policía de la Ciudad", "BREVE RESEÑA: Resultado positivo."]
    for index,line in enumerate(lines): pdf.drawString(30,800-index*22,line)
    pdf.save(); stream.seek(0)
    data=service.extract_police_pdf(stream)
    assert data["infringers"] == "Teresa Rojas"
    assert data["operation_summary"] == "Resultado positivo"


def test_explicit_intervening_agencies_are_preserved_with_priority():
    from reportlab.pdfgen import canvas
    from io import BytesIO
    stream=BytesIO(); pdf=canvas.Canvas(stream)
    lines=[
        "DIVISIÓN DELITOS CONTRA LA SALUD Y SEGURIDAD PERSONAL",
        "ORGANISMOS INTERVINIENTES:",
        "Agencia Gubernamental de Control (AGC) - DGFyC.-",
        'Estudio Jurídico "Camino y Asociados".-',
        "BREVE RESEÑA: Resultado positivo.",
    ]
    for index,line in enumerate(lines): pdf.drawString(30,800-index*22,line)
    pdf.save(); stream.seek(0)
    data=service.extract_police_pdf(stream)
    assert data["intervening_agencies_explicit"] is True
    assert data["police_agency"] == (
        "Agencia Gubernamental de Control (AGC) - DGFyC / "
        'Estudio Jurídico "Camino y Asociados"'
    )
    assert data["police_unit"] == "DIVISIÓN DELITOS CONTRA LA SALUD Y SEGURIDAD PERSONAL"


def test_standalone_intervinientes_heading_is_recognized():
    from reportlab.pdfgen import canvas
    from io import BytesIO
    stream=BytesIO(); pdf=canvas.Canvas(stream)
    lines=[
        "INTERVINIENTES:",
        "Agencia Gubernamental de Control (AGC)",
        "Estudio Jurídico Camino y Asociados",
        "BREVE RESEÑA: Resultado positivo.",
    ]
    for index,line in enumerate(lines): pdf.drawString(30,800-index*22,line)
    pdf.save(); stream.seek(0)
    data=service.extract_police_pdf(stream)
    assert data["intervening_agencies_explicit"] is True
    assert data["police_agency"] == (
        "Agencia Gubernamental de Control (AGC) / Estudio Jurídico Camino y Asociados"
    )
    assert data["police_unit"] is None


def test_unit_and_interviene_court_are_classified_separately():
    from reportlab.pdfgen import canvas
    from io import BytesIO
    stream=BytesIO(); pdf=canvas.Canvas(stream)
    lines=[
        "MINISTERIO DE SEGURIDAD NACIONAL",
        "GENDARMERIA NACIONAL ARGENTINA",
        'UNIDAD: Región III "CÓRDOBA" - Escuadrón 65 "CÓRDOBA" (Sección Vial Sinsacate)',
        "FECHA: 22 de marzo del 2026",
        "Interviene Juzgado Federal Nro 3 de CORDOBA",
    ]
    for index,line in enumerate(lines): pdf.drawString(20,800-index*22,line)
    pdf.save(); stream.seek(0)
    data=service.extract_police_pdf(stream)
    assert data["police_agency"] is None
    assert data["police_unit"] == 'Región III "CÓRDOBA" - Escuadrón 65 "CÓRDOBA" (Sección Vial Sinsacate)'
    assert data["court"] == "Juzgado Federal Nro 3 de CORDOBA"


def test_fiscalia_heading_is_detected_as_the_intervening_authority():
    from reportlab.pdfgen import canvas
    from io import BytesIO
    stream=BytesIO(); pdf=canvas.Canvas(stream)
    lines=[
        "FISCALÍA INTERVINIENTE: Fiscalía Penal, Contravencional y de Faltas Nro 8",
        "FECHA: 12/01/2026",
    ]
    for index,line in enumerate(lines): pdf.drawString(20,800-index*22,line)
    pdf.save(); stream.seek(0)
    data=service.extract_police_pdf(stream)
    assert data["court"] == "Fiscalía Penal, Contravencional y de Faltas Nro 8"


def test_court_without_colon_and_multiple_infringer_labels_are_detected():
    from reportlab.pdfgen import canvas
    from io import BytesIO
    stream=BytesIO(); pdf=canvas.Canvas(stream)
    lines=[
        "JUZGADO FEDERAL Nro 3 DE CÓRDOBA",
        "IMPUTADOS:",
        "MILENKA JIMENA SANDOVAL VÁSQUEZ, DNI 42.816.685, argentino",
        "DETENIDO: Leonardo Favio RIZZELLI (DNI N° 35.979.154).",
        "FECHA: 02/12/2026",
    ]
    for index,line in enumerate(lines): pdf.drawString(20,800-index*22,line)
    pdf.save(); stream.seek(0)
    data=service.extract_police_pdf(stream)
    assert data["court"] == "JUZGADO FEDERAL Nro 3 DE CÓRDOBA"
    assert "MILENKA JIMENA SANDOVAL VÁSQUEZ" in data["infringers"]
    assert "Leonardo Favio RIZZELLI" in data["infringers"]
    assert "argentino" not in data["infringers"].lower()


def test_compact_police_date_is_detected_automatically():
    from reportlab.pdfgen import canvas
    from io import BytesIO
    stream = BytesIO(); pdf = canvas.Canvas(stream)
    pdf.drawString(20, 800, "DIVISIÓN ANTIFRAUDE")
    pdf.drawString(20, 778, "FECHA: 27MAY26.-")
    pdf.save(); stream.seek(0)
    assert service.extract_police_pdf(stream)["operation_date"] == "2026-05-27"


def test_report_values_include_imputados_and_detenidos():
    report = fake_report()
    report.targets[0].investigated_party = "DETENIDO: Leonardo Favio RIZZELLI (DNI N° 35.979.154)"
    values = dict(service._report_values(report))
    assert values["INFRINGERS"] == "DETENIDO: Leonardo Favio RIZZELLI (DNI N° 35.979.154)"


def test_pdf_preview_includes_infringers_and_the_same_report_date(monkeypatch, tmp_path):
    """La vista previa consume este mismo PDF, por eso debe contener los mismos datos del Word."""
    monkeypatch.setattr(service, "STORAGE", tmp_path)
    report = fake_report()
    report.targets[0].investigated_party = (
        "IMPUTADO: MILENKA JIMENA SANDOVAL VÁSQUEZ; "
        "DETENIDO: Leonardo Favio RIZZELLI"
    )

    pdf = service.generate_pdf(report, 1)
    text = "\n".join(page.extract_text() or "" for page in PdfReader(str(pdf)).pages)

    assert "September 7th, 2026" in text
    assert "MILENKA JIMENA SANDOVAL" in text
    assert "Leonardo Favio RIZZELLI" in text


def test_pdf_splits_a_long_infringers_value_across_rows(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "STORAGE", tmp_path)
    report = fake_report()
    report.targets[0].investigated_party = "; ".join(
        f"IMPUTADO {index}: Persona Apellido, DNI 12.345.{index:03d}"
        for index in range(120)
    )

    pdf = service.generate_pdf(report, 1)
    text = "\n".join(page.extract_text() or "" for page in PdfReader(str(pdf)).pages)

    assert "IMPUTADO 0" in text
    assert "IMPUTADO 119" in text


def test_old_infringers_value_stops_before_the_next_police_section():
    report = fake_report()
    report.targets[0].investigated_party = (
        "MILENKA SANDOVAL, DNI 42.816.685 ELEMENTOS SECUESTRADOS: mercadería "
        "y documentación"
    )

    values = dict(service._report_values(report))

    assert values["INFRINGERS"] == "MILENKA SANDOVAL, DNI 42.816.685"


def test_all_numbered_detainees_are_preserved_and_ordered():
    report = fake_report()
    report.targets[0].investigated_party = (
        "1- José Miguel Bonifacio Ibarra, DNI: 94.819.779, Domicilio: Av Einstein 4167. "
        "2- Camila Ailin Fernández, DNI: 42.899.742, Domicilio: General Hornos 1219. "
        "3- Macarena Navarro Soledad, DNI: 37.377.395, Domicilio: Esteban Bonorino 8."
    )

    values = dict(service._report_values(report))
    infringers = values["INFRINGERS"]

    assert infringers.count("\n") == 2
    assert "1- José Miguel" in infringers
    assert "2- Camila Ailin" in infringers
    assert "3- Macarena Navarro" in infringers
    assert "Domicilio: Av Einstein 4167" in infringers


def test_report_values_reextract_infringers_from_attached_police_pdf(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "STORAGE", tmp_path)
    (tmp_path / "acta.pdf").write_bytes(b"pdf")
    report = fake_report()
    report.files = [SimpleNamespace(
        kind="document", include_in_report=True, mime_type="application/pdf", stored_name="acta.pdf"
    )]
    monkeypatch.setattr(service, "extract_police_pdf", lambda _path: {
        "infringers": "IMPUTADO: MILENKA SANDOVAL; DETENIDO: LEONARDO RIZZELLI"
    })
    values = dict(service._report_values(report))
    assert values["INFRINGERS"] == "IMPUTADO: MILENKA SANDOVAL\nDETENIDO: LEONARDO RIZZELLI"


def test_report_date_uses_english_ordinal_format():
    assert service._english_report_date(date(2026, 5, 20)) == "May 20th, 2026"
    assert service._english_report_date(date(2026, 5, 21)) == "May 21st, 2026"
    assert service._english_report_date(date(2026, 5, 22)) == "May 22nd, 2026"
    assert service._english_report_date(date(2026, 5, 23)) == "May 23rd, 2026"


def test_photo_caption_does_not_add_the_brand_name():
    photo = SimpleNamespace(caption="", brand_name="New Era", establishment="")
    assert service._photo_caption(photo, 0, "New Era") == ""
    photo.caption = "Gorras secuestradas"
    assert service._photo_caption(photo, 0, "New Era") == "Gorras secuestradas"


def test_general_photos_are_rendered_before_brand_photos():
    report = SimpleNamespace(files=[
        SimpleNamespace(kind="photo", include_in_report=True, brand_name=service.GENERAL_PHOTO_SCOPE, stored_name="general.jpg"),
        SimpleNamespace(kind="photo", include_in_report=True, brand_name="Chanel", stored_name="chanel.jpg"),
        SimpleNamespace(kind="document", include_in_report=True, brand_name=None, stored_name="acta.pdf"),
    ])
    assert [photo.stored_name for photo in service._ordered_report_photos(report)] == ["general.jpg", "chanel.jpg"]


def test_proposed_fees_does_not_repeat_currency():
    assert service._format_proposed_fees("USD", "USD 675") == "USD $675"
    assert service._format_proposed_fees("USD", "675") == "USD $675"
    assert service._format_proposed_fees("USD", "$675") == "USD $675"
    assert service._format_proposed_fees("USD", "USD $$650") == "USD $650"


def test_empty_nationality_label_is_removed_from_infringers():
    value = "José Ibarra, DNI 94.819.779, Nacionalidad:, Estado Civil: Divorciado"
    assert service._strip_nationality(value) == "José Ibarra, DNI 94.819.779, Estado Civil: Divorciado"
    assert service._format_proposed_fees("USD", "N/A") == "N/A"


def test_case_origin_is_limited_to_the_two_corporate_options():
    assert service._format_case_origin("Denuncia") == "Complaint made by CBA International"
    assert service._format_case_origin("Complaint made by CBA International") == "Complaint made by CBA International"
    assert service._format_case_origin("De oficio") == "Ex officio"


def test_parse_separate_product_and_fee_list():
    rows = service.parse_product_list_text(
        "NIKE,1466\nLACOSTE, 775 USD 750\nPUMA, 1025- USD 850\n"
        "ALO, 767 - USD ?? - FOTOS FALTAN\nUNDER ARMOUR 1234 - USD ??"
    )
    indexed = {row["brand_name"]: row for row in rows}
    assert indexed["Nike"] == {"brand_name": "Nike", "quantity": 1466, "proposed_fees": None}
    assert indexed["Lacoste"]["proposed_fees"] == "750"
    assert indexed["Puma"] == {"brand_name": "Puma", "quantity": 1025, "proposed_fees": "850"}
    assert indexed["Under Armour"]["quantity"] == 1234


def test_parse_all_brands_from_whatsapp_product_list():
    rows = service.parse_product_list_text(
        "LABUBU 7850\nOPI 1295\nWARNER 780\nMINIONS 1020\nLEGO 2450\n"
        "AMONG US 1250\nVS PINK 1250 USD 750 FALTAN FOTOS\n"
        "PUMA 765 USD 850 - FALTAN FOTOS"
    )

    assert rows == [
        {"brand_name": "Labubu", "quantity": 7850, "proposed_fees": None},
        {"brand_name": "OPI", "quantity": 1295, "proposed_fees": None},
        {"brand_name": "Warner", "quantity": 780, "proposed_fees": None},
        {"brand_name": "Minions", "quantity": 1020, "proposed_fees": None},
        {"brand_name": "Lego", "quantity": 2450, "proposed_fees": None},
        {"brand_name": "Among Us", "quantity": 1250, "proposed_fees": None},
        {"brand_name": "VS Pink", "quantity": 1250, "proposed_fees": "750"},
        {"brand_name": "Puma", "quantity": 765, "proposed_fees": "850"},
    ]


def test_parse_brand_code_list_without_quantities_or_fees():
    rows = service.parse_product_list_text(
        "LE  Lego\nVP  Victoria's Secret\nRB  Ray Ban\nCH  Chanel\nAL  Alo"
    )
    assert rows == [
        {"brand_name": "Lego", "quantity": 0, "proposed_fees": None},
        {"brand_name": "Victoria's Secret", "quantity": 0, "proposed_fees": None},
        {"brand_name": "Ray Ban", "quantity": 0, "proposed_fees": None},
        {"brand_name": "Chanel", "quantity": 0, "proposed_fees": None},
        {"brand_name": "Alo", "quantity": 0, "proposed_fees": None},
    ]


def test_identify_police_from_photo_ocr(monkeypatch):
    monkeypatch.setattr(service, "extract_image_text", lambda _content: "POLICIA DE LA CIUDAD")
    result = service.identify_police_agency_from_images([b"photo"])
    assert result["police_agency"] == "Policía de la Ciudad de Buenos Aires"
    assert result["evidence"] == "photo_ocr"


def test_extract_federal_police_complaint_structure():
    from reportlab.pdfgen import canvas
    from io import BytesIO
    stream=BytesIO(); pdf=canvas.Canvas(stream)
    lines=["SUPERINTENDENCIA DE INVESTIGACIONES FEDERALES", "DIRECCIÓN GENERAL DEL CIBERCRIMEN",
           "DEPARTAMENTO CIBERDELITOS", "DIVISIÓN DELITOS TECNOLÓGICOS",
           "ASUNTO: Comunicar finalización de Orden de Allanamiento en Isidro Casanova, PBA.",
           "MAGISTRADO: Juzgado Federal N° 3 de Morón a cargo del Dr. Juan CULOTTA, Secretaría N° 10 a cargo del Dr. Pablo ACOSTA.",
           "CAUSA: FSM N° 23.138/2026.-", "FECHA: 22/10/2026.-",
           "DETENIDO: Leonardo Favio RIZZELLI (DNI N° 35.979.154).",
           "DOMICILIO: Otto Krausse N° 649, localidad de Isidro Casanova, Provincia Buenos Aires.-",
           "ELEMENTOS SECUESTRADOS:", "Trescientos sesenta (360) pares de zapatillas",
           "Ciento cincuenta (150) buzos", "Doscientos treinta (230) remeras",
           "Todas de las marcas Nike, Converse, Puma, Under Armour, Adidas y Jordan",
           "Una (1) Plancha de estampado.", "RESEÑA: Se finalizó el allanamiento."]
    for index,line in enumerate(lines):
        if index == 13: pdf.showPage()
        pdf.drawString(25,810-(index % 13)*28,line)
    pdf.save(); stream.seek(0)
    data=service.extract_police_pdf(stream)
    assert data["operation_date"] == "2026-10-22"
    assert data["city"] == "Isidro Casanova" and data["province"] == "Buenos Aires"
    assert data["judge"] == "Juan CULOTTA" and data["prosecutor"] == "Pablo ACOSTA"
    assert data["seized_goods_total"] == 740 and len(data["products"]) == 3
    assert all("Nike" in product["brand_name"] and "Puma" in product["brand_name"] for product in data["products"])
    assert data["other_seized_items"] == ["1 Plancha de estampado"]


def test_crud_totals_workflow_history_and_reference(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    user = User(nombre="Ana", apellido="Test", correo="ana@example.com", password_hash="x", rol="admin")
    db.add(user); db.flush()
    brand = Brand(nombre="Puma", created_by=user.id)
    db.add(brand); db.commit()
    payload = SeizureReportIn(
        brand_id=brand.id, brand_names=["Puma", "Nike", "Converse"], operation_date="2026-10-28",
        targets=[TargetIn(address="Castelli 264, Ciudad Autónoma de Buenos Aires")],
        products=[ProductIn(brand_name="Puma", quantity=12), ProductIn(brand_name="New Era", quantity=8)],
    )
    report = service.apply_payload(db, SeizureReport(created_by=user.id), payload, user.id)
    assert report.seized_goods_total == 20
    assert report.brand_names == ["Puma", "Nike", "Converse"]
    assert report.report_brands[0].brand_id == brand.id
    assert report.report_brands[1].brand_id is None
    assert report.audit_events[0].action == "REPORT_CREATED"
    assert report.audit_events[0].user_id == user.id

    # Guardar nuevamente las mismas marcas no debe violar
    # uq_seizure_report_brand_name en PostgreSQL.
    report = service.apply_payload(db, report, payload, user.id)
    assert report.brand_names == ["Puma", "Nike", "Converse"]
    assert len(report.report_brands) == 3
    db.add_all([
        SeizureFile(report_id=report.id,kind="photo",original_name="evidence.jpg",stored_name="test-evidence.jpg",mime_type="image/jpeg",size_bytes=10,position=0,uploaded_by=user.id,brand_name="Puma"),
        SeizureFile(report_id=report.id,kind="document",document_type="ACTA_POLICIAL",original_name="acta.pdf",stored_name="test-acta.pdf",mime_type="application/pdf",size_bytes=10,position=1,uploaded_by=user.id),
    ]); db.commit(); db.refresh(report)
    service.transition(db, report, "REVISION", "Listo", user)
    service.transition(db, report, "APROBACION", "Aprobado", user)
    assert report.internal_reference == "001-26-PU"
    assert [row.to_status for row in report.history] == ["BORRADOR", "REVISION", "APROBACION"]
    report.files[:] = []
    monkeypatch.setattr(service, "STORAGE", tmp_path)
    approved_word = Document(str(service.generate_docx(report, user.id)))
    internal = next(table for table in approved_word.tables if table.cell(0, 0).text == "INTERNAL INFORMATION")
    assert internal.cell(2, 1).text == "001-26-PU"
    approved_pdf = PdfReader(str(service.generate_pdf(report, user.id)))
    assert "001-26-PU" in "\n".join(page.extract_text() or "" for page in approved_pdf.pages)


def test_split_report_creates_one_draft_per_product_and_copies_evidence(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "STORAGE", tmp_path)
    engine = create_engine(f"sqlite:///{tmp_path / 'split.db'}")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    user = User(nombre="Ana", apellido="Test", correo="split@example.com", password_hash="x", rol="admin")
    db.add(user); db.flush()
    db.add_all([Brand(nombre="Puma", created_by=user.id), Brand(nombre="Nike", created_by=user.id)])
    db.commit()
    payload = SeizureReportIn(
        brand_names=["Puma", "Nike"],
        targets=[TargetIn(address="Castelli 264, CABA")],
        products=[
            ProductIn(brand_name="Puma", client_name="Puma", quantity=12, notes="USD 450"),
            ProductIn(brand_name="Nike", client_name="Nike", quantity=8, notes="USD 650"),
        ],
    )
    report = service.apply_payload(db, SeizureReport(created_by=user.id), payload, user.id)
    (tmp_path / "acta.pdf").write_bytes(b"acta")
    (tmp_path / "puma.jpg").write_bytes(b"puma")
    (tmp_path / "nike.jpg").write_bytes(b"nike")
    (tmp_path / "general.jpg").write_bytes(b"general")
    (tmp_path / "media.jpg").write_bytes(b"media")
    report.files.append(SeizureFile(
        kind="document", document_type="ACTA_POLICIAL", original_name="acta.pdf",
        stored_name="acta.pdf", mime_type="application/pdf", size_bytes=4,
        position=0, uploaded_by=user.id,
    ))
    report.files.extend([
        SeizureFile(kind="photo", original_name="evidence.jpg", stored_name="puma.jpg", mime_type="image/jpeg", size_bytes=4, position=1, uploaded_by=user.id, brand_name="Puma"),
        SeizureFile(kind="photo", original_name="evidence.jpg", stored_name="nike.jpg", mime_type="image/jpeg", size_bytes=4, position=2, uploaded_by=user.id, brand_name="Nike"),
        SeizureFile(kind="photo", original_name="general.jpg", stored_name="general.jpg", mime_type="image/jpeg", size_bytes=7, position=3, uploaded_by=user.id, brand_name=service.GENERAL_PHOTO_SCOPE),
        SeizureFile(kind="photo", original_name="media.jpg", stored_name="media.jpg", mime_type="image/jpeg", size_bytes=5, position=4, uploaded_by=user.id, brand_name=service.MEDIA_IMPACT_PHOTO_SCOPE),
    ])
    db.commit(); db.refresh(report)

    separated = service.split_report_by_product(db, report, user.id)

    assert len(separated) == 2
    assert [[product.brand_name for product in row.products] for row in separated] == [["Puma"], ["Nike"]]
    assert [row.seized_goods_total for row in separated] == [12, 8]
    assert [row.brand_names for row in separated] == [["Puma"], ["Nike"]]
    assert all(len(row.files) == 4 for row in separated)
    assert [[file.brand_name for file in row.files if file.kind == "photo"] for row in separated] == [
        ["Puma", service.GENERAL_PHOTO_SCOPE, service.MEDIA_IMPACT_PHOTO_SCOPE],
        ["Nike", service.GENERAL_PHOTO_SCOPE, service.MEDIA_IMPACT_PHOTO_SCOPE],
    ]
    assert all(row.status == "BORRADOR" for row in separated)
    assert len({row.generation_group for row in separated}) == 1


def test_save_long_investigated_parties_from_police_report(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'long-fields.db'}")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    user = User(nombre="Ana", apellido="Test", correo="long@example.com", password_hash="x", rol="admin")
    db.add(user); db.commit()
    investigated = "; ".join(f"Persona investigada número {index} con documento 12.345.{index:03d}" for index in range(40))
    payload = SeizureReportIn(
        police_unit="División de investigaciones " * 30,
        targets=[TargetIn(address="Pueyrredón 241, CABA", investigated_party=investigated)],
    )
    report = service.apply_payload(db, SeizureReport(created_by=user.id), payload, user.id)
    db.expire_all()
    saved = db.get(SeizureReport, report.id)
    assert saved.targets[0].investigated_party == investigated
    assert len(saved.targets[0].investigated_party) > 250


def test_pdf_layout_with_1_5_20_and_50_mixed_photos(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "STORAGE", tmp_path)
    files = []
    for index in range(50):
        name = f"photo_{index}.jpg"
        size = (1600, 900) if index % 2 == 0 else (800, 1400)
        Image.new("RGB", size, (20 + index, 70, 120)).save(tmp_path / name)
        files.append(SimpleNamespace(kind="photo", include_in_report=True, stored_name=name,
                                     caption=f"Evidencia {index + 1}", mime_type="image/jpeg"))
    report = fake_report()
    for count in (1, 5, 20, 50):
        report.files = files[:count]
        pdf = service.generate_pdf(report, 1)
        reader = PdfReader(str(pdf))
        assert len(reader.pages) >= 3
        assert all(page.mediabox.width > 0 and page.mediabox.height > 0 for page in reader.pages)
