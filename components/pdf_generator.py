import io
from copy import deepcopy
import pandas as pd
from xml.sax.saxutils import escape
from PIL import Image as PILImage
from reportlab.lib.pagesizes import letter
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image as RLImage, KeepTogether, Flowable
from reportlab.pdfgen import canvas

from debug_log import log_paso
from utils import ejecutar_con_semaforo, semaforo_generacion_pdf


class StatusBadge(Flowable):
    _PALETA = {
        "Óptimo": ("#047857", "#E7F7EE", "#86D8A7", "#16A34A"),
        "Vigilancia": ("#B45309", "#FFF3E0", "#FDBA74", "#D97706"),
        "Crítico": ("#B91C1C", "#FEECEC", "#FCA5A5", "#DC2626"),
        "Atípico": ("#1D4ED8", "#EFF6FF", "#93C5FD", "#2563EB"),
    }

    def __init__(self, status: str):
        super().__init__()
        self.status = status
        self.foreground, self.background, self.border, self.dot = self._PALETA[status]
        self.font_size = 7
        self.height = 15
        self.width = pdfmetrics.stringWidth(status, "Helvetica-Bold", self.font_size) + 22

    def draw(self):
        self.canv.saveState()
        self.canv.setFillColor(colors.HexColor(self.background))
        self.canv.setStrokeColor(colors.HexColor(self.border))
        self.canv.setLineWidth(0.5)
        self.canv.roundRect(0, 0, self.width, self.height, self.height / 2, stroke=1, fill=1)
        self.canv.setFillColor(colors.HexColor(self.dot))
        self.canv.circle(7, self.height / 2, 2, stroke=0, fill=1)
        self.canv.setFillColor(colors.HexColor(self.foreground))
        self.canv.setFont("Helvetica-Bold", self.font_size)
        self.canv.drawString(12, (self.height - self.font_size) / 2 + 1, self.status)
        self.canv.restoreState()


class NumberedCanvas(canvas.Canvas):
    """
    Canvas personalizado para calcular el total de páginas e incluir 
    un pie de página corporativo con numeración dinámica.
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self.draw_footer(num_pages)
            super().showPage()
        super().save()

    def draw_footer(self, page_count):
        self.saveState()
        self.setFont("Helvetica", 9)
        self.setFillColor(colors.HexColor("#555555"))
        
        self.setStrokeColor(colors.HexColor("#D1D5DB"))
        self.setLineWidth(0.75)
        self.line(54, 45, letter[0] - 54, 45)
        
        footer_left = "Reporte Financiero Automatizado"
        page_text = f"Página {self._pageNumber} de {page_count}"
        
        self.drawString(54, 30, footer_left)
        self.drawRightString(letter[0] - 54, 30, page_text)
        self.restoreState()


def get_base_styles():
    styles = getSampleStyleSheet()
    PRIMARY_COLOR = colors.HexColor("#1E3A8A")
    TEXT_COLOR = colors.HexColor("#1F2937")
    
    custom_styles = {
        "Title": ParagraphStyle(
            'CorpTitle',
            parent=styles.get('Heading1', styles['Normal']),
            fontName='Helvetica-Bold',
            fontSize=22,
            leading=26,
            textColor=PRIMARY_COLOR,
            spaceAfter=6
        ),
        "Subtitle": ParagraphStyle(
            'CorpSubtitle',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=11,
            leading=14,
            textColor=colors.HexColor("#4B5563"),
            spaceAfter=15
        ),
        "Heading": ParagraphStyle(
            'CorpHeading',
            parent=styles['Normal'],  # Heredamos directamente de 'Normal' para evitar errores
            fontName='Helvetica-Bold',
            fontSize=13,
            leading=16,
            textColor=PRIMARY_COLOR,
            spaceBefore=18,
            spaceAfter=6,
            keepWithNext=True # Evita títulos huérfanos al final de la página
        ),
        "Body": ParagraphStyle(
            'CorpBody',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=10,
            leading=14,
            textColor=TEXT_COLOR,
            spaceAfter=8
        ),
        "Callout": ParagraphStyle(
            'CorpCallout',
            parent=styles['Normal'],
            fontName='Helvetica-Oblique',
            fontSize=10,
            leading=14,
            textColor=colors.HexColor("#1F2937"),
            spaceBefore=4,
            spaceAfter=4
        )
    }
    return custom_styles


def create_callout_box(text, styles):
    p = Paragraph(text, styles["Callout"])
    box_table = Table([[p]], colWidths=[letter[0] - 108])
    box_table.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,-1), colors.HexColor("#F3F4F6")),
        ('BOX', (0,0), (-1,-1), 1, colors.HexColor("#1E3A8A")),
        ('TOPPADDING', (0,0), (-1,-1), 8),
        ('BOTTOMPADDING', (0,0), (-1,-1), 8),
        ('LEFTPADDING', (0,0), (-1,-1), 10),
        ('RIGHTPADDING', (0,0), (-1,-1), 10),
    ]))
    return box_table


def _financial_ratio_cards_table(cards):
    if not cards:
        return None

    card_width = 504 / 3
    inner_width = card_width - 12
    card_title_style = ParagraphStyle(
        "FinancialRatioCardTitle",
        fontName="Helvetica-Bold",
        fontSize=7.5,
        leading=9,
        textColor=colors.HexColor("#374151"),
    )
    card_value_style = ParagraphStyle(
        "FinancialRatioCardValue",
        fontName="Helvetica-Bold",
        fontSize=13,
        leading=16,
        textColor=colors.HexColor("#111827"),
    )
    card_description_style = ParagraphStyle(
        "FinancialRatioCardDescription",
        fontName="Helvetica",
        fontSize=7,
        leading=8.5,
        textColor=colors.HexColor("#4B5563"),
    )

    card_tables = []
    card_heights = []
    for card in cards:
        card_table = Table(
            [[Paragraph(escape(card["titulo"]), card_title_style)],
             [Paragraph(escape(card["valor"]), card_value_style)],
             [Paragraph(escape(card["descripcion"]), card_description_style)]],
            colWidths=[inner_width],
        )
        card_table.setStyle(TableStyle([
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ]))
        card_tables.append(card_table)
        card_heights.append(card_table.wrap(inner_width, 100000)[1])

    reference_height = card_heights[0]
    if any(height > reference_height for height in card_heights[1:]):
        reference_height = max(card_heights)
    card_count = len(card_tables)
    while len(card_tables) % 3:
        card_tables.append("")
    card_rows = [
        card_tables[index:index + 3]
        for index in range(0, len(card_tables), 3)
    ]
    cards_table = Table(
        card_rows,
        colWidths=[card_width] * 3,
        rowHeights=[reference_height + 6] * len(card_rows),
    )
    table_style = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]
    for index in range(card_count):
        row_index, column_index = divmod(index, 3)
        table_style.extend([
            ("BACKGROUND", (column_index, row_index), (column_index, row_index), colors.HexColor("#F9FAFB")),
            ("BOX", (column_index, row_index), (column_index, row_index), 0.5, colors.HexColor("#D1D5DB")),
        ])
    cards_table.setStyle(TableStyle(table_style))
    return cards_table


def plotly_fig_to_reportlab_image(
    fig,
    width_pt=500,
    height_pt=None,
    preserve_textfont_size=False,
    render_width=1000,
    render_height=600,
    max_height_pt=580,
):
    if preserve_textfont_size:
        fig = deepcopy(fig)

        font_scale = 0.55 * 1000 / width_pt
        for trace in fig.data:
            if trace.type == "pie" and isinstance(trace.textfont.size, (int, float)):
                trace.textfont.size *= font_scale

    log_paso("Inicio de renderizado de gráfica Plotly con to_image")
    img_bytes = fig.to_image(
        format="png",
        width=fig.layout.width or render_width,
        height=fig.layout.height or render_height,
        scale=3,
    )
    log_paso("Fin de renderizado de gráfica Plotly con to_image")
    img_buffer = io.BytesIO(img_bytes)
    pil_img = PILImage.open(img_buffer)

    # Recorta márgenes transparentes sobrantes para no desperdiciar alto en el PDF
    if pil_img.mode == "RGBA":
        bbox = pil_img.split()[-1].getbbox()
        if bbox:
            pad = 12
            pil_img = pil_img.crop((
                max(0, bbox[0] - pad),
                max(0, bbox[1] - pad),
                min(pil_img.width, bbox[2] + pad),
                min(pil_img.height, bbox[3] + pad),
            ))
            img_buffer = io.BytesIO()
            pil_img.save(img_buffer, format="PNG")

    orig_width, orig_height = pil_img.size

    aspect_ratio = orig_height / orig_width

    if height_pt is None:
        calc_width = width_pt
        calc_height = width_pt * aspect_ratio
    else:
        calc_width = width_pt
        calc_height = height_pt

    # Evita LayoutError si la imagen supera el alto útil de una página
    if max_height_pt is not None and calc_height > max_height_pt:
        escala = max_height_pt / calc_height
        calc_height = max_height_pt
        calc_width = calc_width * escala

    img_buffer.seek(0)
    return RLImage(img_buffer, width=calc_width, height=calc_height)

def _generate_modular_pdf(
    title: str,
    subtitle: str,
    elements: list
) -> bytes:
    log_paso(f"Inicio de generación de PDF ({len(elements)} elementos)")
    buffer = io.BytesIO()
    
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        leftMargin=54,
        rightMargin=54,
        topMargin=54,
        bottomMargin=65
    )
    
    styles = get_base_styles()
    
    # Estilos independientes sin heredar de ningún diccionario externo
    heading_style = ParagraphStyle(
        'CorpHeadingStrict',
        fontName='Helvetica-Bold',
        fontSize=13,
        leading=16,
        textColor=colors.HexColor("#1E3A8A"),
        spaceBefore=18,
        spaceAfter=6,
        keepWithNext=True
    )
    
    chart_title_style = ParagraphStyle(
        'ChartTitle',
        fontName='Helvetica-Bold',
        fontSize=10,
        leading=13,
        textColor=colors.HexColor("#1E3A8A"),
        spaceBefore=8,
        spaceAfter=2,
        keepWithNext=True
    )

    note_style = ParagraphStyle(
        'NoteStyle',
        fontName='Helvetica-Oblique',
        fontSize=9,
        leading=13,
        textColor=colors.HexColor("#4B5563"),
        spaceAfter=4
    )
    
    story = []
    
    story.append(Paragraph(title, styles["Title"]))
    story.append(Paragraph(subtitle, styles["Subtitle"]))
    story.append(Spacer(1, 10))
    
    for element_index, el in enumerate(elements, start=1):
        el_type = el.get("type")
        
        if el_type == "heading":
            # Si es un título independiente sin gráfica directa
            story.append(Paragraph(el["text"], heading_style))
            
        elif el_type == "callout":
            if el.get("text") and el["text"].strip():
                story.append(create_callout_box(el["text"], styles))
                story.append(Spacer(1, 10))

        elif el_type == "financial_ratios":
            block = [
                Paragraph(escape(el["section_title"]), heading_style),
                Paragraph(escape(el["cards_title"]), chart_title_style),
            ]

            cards_table = _financial_ratio_cards_table(el.get("cards", []))
            if cards_table is not None:
                block.extend([cards_table, Spacer(1, 5)])

            block.append(Paragraph(escape(el["matrix_title"]), chart_title_style))

            df = el.get("df")
            if df is not None and not df.empty:
                cols = list(df.columns)
                span_rows = set(df.attrs.get("span_rows", []))
                header_style = ParagraphStyle(
                    "FinancialRatioTableHeader",
                    fontName="Helvetica-Bold",
                    fontSize=7.5,
                    leading=9,
                    textColor=colors.white,
                    alignment=1,
                )
                cell_style = ParagraphStyle(
                    "FinancialRatioTableCell",
                    fontName="Helvetica",
                    fontSize=7,
                    leading=8.5,
                    textColor=colors.HexColor("#1F2937"),
                )
                pillar_style = ParagraphStyle(
                    "FinancialRatioTablePillar",
                    fontName="Helvetica-Bold",
                    fontSize=7.5,
                    leading=9,
                    textColor=colors.HexColor("#1F2937"),
                    alignment=1,
                )
                header = [Paragraph(escape(str(col)), header_style) for col in cols]
                rows = [header]
                for row_index, (_, row) in enumerate(df.iterrows()):
                    if row_index in span_rows:
                        rows.append([
                            Paragraph(escape(str(row[cols[0]])), pillar_style),
                            *[Paragraph("", cell_style) for _ in cols[1:]],
                        ])
                    else:
                        rows.append([
                            Paragraph(escape(str(row[col])), cell_style)
                            for col in cols
                        ])
                first_col_width = 204
                year_col_width = (504 - first_col_width) / max(len(cols) - 1, 1)
                table = Table(
                    rows,
                    colWidths=[first_col_width] + [year_col_width] * (len(cols) - 1),
                    repeatRows=1,
                )
                table_styles = [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E3A8A")),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E5E7EB")),
                    ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                    ("LEFTPADDING", (0, 0), (-1, -1), 4),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                    ("ALIGN", (1, 0), (-1, -1), "CENTER"),
                ]
                for row_index in sorted(span_rows):
                    pdf_row = row_index + 1
                    table_styles.extend([
                        ("SPAN", (0, pdf_row), (-1, pdf_row)),
                        ("BACKGROUND", (0, pdf_row), (-1, pdf_row), colors.HexColor("#E5E7EB")),
                    ])
                table.setStyle(TableStyle(table_styles))
                block.append(table)

            footnotes = el.get("footnotes", [])
            if footnotes:
                footnote_style = ParagraphStyle(
                    "FinancialRatioFootnote",
                    fontName="Helvetica",
                    fontSize=7,
                    leading=9,
                    textColor=colors.HexColor("#4B5563"),
                )
                block.extend(
                    Paragraph(escape(note), footnote_style)
                    for note in footnotes
                )
            insight = el.get("insight", "").strip()
            if insight:
                block.extend([
                    Spacer(1, 5),
                    Paragraph(f"<b>Insight:</b> {escape(insight)}", note_style),
                ])
            if el.get("note", "").strip():
                block.extend([
                    Spacer(1, 5),
                    create_callout_box(escape(el["note"]), styles),
                ])
            story.append(KeepTogether(block))
                
        elif el_type == "table":
            table_block = []
            if "section_title" in el:
                table_block.append(Paragraph(el["section_title"], heading_style))
                table_block.append(Spacer(1, 4))
            if "title" in el:
                table_block.append(Paragraph(el["title"], chart_title_style))
                table_block.append(Spacer(1, 4))
            
            df = el["df"]
            if df is None or df.empty:
                if table_block:
                    story.append(KeepTogether(table_block))
                continue

            if not df.empty:
                cols = list(df.columns)
                num_cols = len(cols)
                total_width = 504  # Ancho total imprimible
                cell_font_size = el.get("cell_font_size", 8)
                cell_leading = cell_font_size + 2
                # Estilos de párrafo para celdas
                th_style = ParagraphStyle(
                    'TableHeaderStyle',
                    fontName='Helvetica-Bold',
                    fontSize=8,
                    leading=10,
                    textColor=colors.white,
                    alignment=1
                )
                
                td_style_center = ParagraphStyle(
                    "TableCellStyleCenter",
                    fontName="Helvetica",
                    fontSize=cell_font_size,
                    leading=cell_leading,
                    textColor=colors.HexColor("#1F2937"),
                    alignment=1,
                )

                td_style_left = ParagraphStyle(
                    "TableCellStyleLeft",
                    fontName="Helvetica",
                    fontSize=cell_font_size,
                    leading=cell_leading,
                    textColor=colors.HexColor("#1F2937"),
                    alignment=0,
                )

                td_style_single = ParagraphStyle(
                    "TableCellStyleSingle",
                    fontName="Helvetica",
                    fontSize=cell_font_size,
                    leading=cell_leading,
                    textColor=colors.HexColor("#1F2937"),
                    alignment=0,
                )
                td_style_span = ParagraphStyle(
                    'TableCellStyleSpan',
                    fontName='Helvetica-Bold',
                    fontSize=cell_font_size,
                    leading=cell_leading,
                    textColor=colors.HexColor("#1F2937"),
                    alignment=1
                )

                span_rows = set(el.get("span_rows") or df.attrs.get("span_rows", []))

                # Estilo específico para tablas de resumen de 1 sola columna (Método de cobro)
                td_style_single = ParagraphStyle(
                    'TableCellSingleStyle',
                    fontName='Helvetica',
                    fontSize=8,
                    leading=11,
                    textColor=colors.HexColor("#1F2937"),
                    alignment=0
                )

                # Definir anchos de columna según el tipo de tabla
                if num_cols == 1:
                    col_widths = [total_width]
                elif "Razón Social" in cols:
                    widths_dict = {
                        "RFC": 85,
                        "Facturación Total": 95,
                        "Razón Social": 264,
                        "%": 60
                    }
                    col_widths = [widths_dict.get(c, total_width / num_cols) for c in cols]
                elif "column_widths_pct" in el:
                    widths_pct = el["column_widths_pct"]
                    if len(widths_pct) != num_cols or any(width < 0 for width in widths_pct) or sum(widths_pct) <= 0:
                        raise ValueError("column_widths_pct debe tener un ancho no negativo por columna y una suma mayor que cero.")
                    scale = total_width / sum(widths_pct)
                    col_widths = [width * scale for width in widths_pct]
                else:
                    col_widths = [total_width / max(num_cols, 1)] * num_cols

                # Construir encabezados y filas
                header_row = [Paragraph(f"<b>{c}</b>", th_style) for c in cols] if num_cols > 1 else []
                
                body_rows = []
                for row_i, (_, row) in enumerate(df.iterrows()):
                    row_cells = []
                    es_fila_combinada = num_cols > 1 and row_i in span_rows
                    for col_i, c in enumerate(cols):
                        val = str(row[c]) if pd.notnull(row[c]) else ""
                        if es_fila_combinada:
                            row_cells.append(Paragraph(val, td_style_span) if col_i == 0 else Paragraph("", td_style_center))
                        elif (
                            el.get("status_badges")
                            and c.startswith("Lectura ")
                            and val in StatusBadge._PALETA
                        ):
                            row_cells.append(StatusBadge(val))
                        elif num_cols == 1:
                            row_cells.append(Paragraph(val, td_style_single))
                        else:
                            align_style = td_style_left if c in ["Razón Social", "Cliente", "Concepto"] else td_style_center
                            row_cells.append(Paragraph(val, align_style))
                    body_rows.append(row_cells)

                table_data = ([header_row] if header_row else []) + body_rows

                cell_scale = el.get("cell_scale", 1.0)
                row_heights = None
                if cell_scale != 1.0:
                    row_heights = [
                        (
                            max(
                                cell.wrap(max(width - 8, 1), 100000)[1]
                                for cell, width in zip(row, col_widths)
                            ) + 8
                        ) * cell_scale
                        for row in table_data
                    ]
                    col_widths = [width * cell_scale for width in col_widths]

                t = Table(table_data, colWidths=col_widths, rowHeights=row_heights)
                if cell_scale != 1.0:
                    t.hAlign = "CENTER"
                
                if num_cols == 1:
                    cell_background = colors.white if el.get("white_background", False) else colors.HexColor("#F9FAFB")
                    t.setStyle(TableStyle([
                        ('BACKGROUND', (0, 0), (-1, -1), cell_background),
                        ('TOPPADDING', (0, 0), (-1, -1), 5),
                        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
                        ('LEFTPADDING', (0, 0), (-1, -1), 10),
                        ('RIGHTPADDING', (0, 0), (-1, -1), 10),
                        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor("#E5E7EB")),
                        ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#E5E7EB")),
                        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                    ]))
                else:
                    table_styles = [
                        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor("#1E3A8A")),
                        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
                        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
                        ('TOPPADDING', (0, 0), (-1, -1), 4),
                        ('LEFTPADDING', (0, 0), (-1, -1), 4),
                        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
                        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor("#F9FAFB")]),
                        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor("#E5E7EB")),
                    ]
                    header_offset = 1 if header_row else 0
                    for row_i in sorted(span_rows):
                        if 0 <= row_i < len(body_rows):
                            r = row_i + header_offset
                            table_styles.extend([
                                ('SPAN', (0, r), (-1, r)),
                                ('BACKGROUND', (0, r), (-1, r), colors.HexColor("#E5E7EB")),
                                ('ALIGN', (0, r), (-1, r), 'CENTER'),
                            ])
                    t.setStyle(TableStyle(table_styles))
                
                table_block.append(t)
                footnote_text = el.get("footnote", "").strip()
                if footnote_text:
                    table_block.append(Spacer(1, 6))
                    table_block.append(Paragraph(escape(footnote_text), note_style))
                note_text = el.get("note", "").strip()
                if note_text:
                    table_block.append(Spacer(1, 10))
                    table_block.append(Paragraph(
                        f"<b>Insight:</b> {escape(note_text)}",
                        note_style
                    ))
                table_block.append(Spacer(1, 12))
                story.append(KeepTogether(table_block))
        elif el_type == "image":
            fig = el["fig"]
            if fig is not None:
                log_paso(f"Preparando gráfica {element_index} para el PDF")
                section_content = []
                
                # Opcional: si viene el título de la sección, lo unimos al bloque protegido de la gráfica
                if "section_title" in el:
                    section_content.append(Paragraph(el["section_title"], heading_style))
                    section_content.append(Spacer(1, 4))
                
                if "title" in el:
                    section_content.append(Paragraph(el["title"], chart_title_style))
                    section_content.append(Spacer(1, 2))
                
                # Soportar un alto personalizado (custom_height) para gráficas que requieran más espacio vertical
                custom_height = el.get("custom_height", None)
                preserve_textfont_size = el.get("preserve_textfont_size", False)
                render_width = el.get("render_width", 1000)
                render_height = el.get("render_height", 600)
                if custom_height:
                    img = plotly_fig_to_reportlab_image(
                        fig,
                        width_pt=el.get("width_pt", 500),
                        height_pt=custom_height,
                        preserve_textfont_size=preserve_textfont_size,
                        render_width=render_width,
                        render_height=render_height,
                    )
                else:
                    img = plotly_fig_to_reportlab_image(
                        fig,
                        width_pt=el.get("width_pt", 485),
                        preserve_textfont_size=preserve_textfont_size,
                        render_width=render_width,
                        render_height=render_height,
                    )
                    
                section_content.append(img)
                
                note_text = el.get("note", "").strip()
                if note_text:
                    section_content.append(Spacer(1, 4))
                    section_content.append(Paragraph(
                        f"<b>Insight:</b> {escape(note_text)}",
                        note_style
                    ))
                
                section_content.append(Spacer(1, 10))
                
                # Esto obliga a que el título de sección, de gráfica, imagen y nota viajen juntos o salten de hoja
                story.append(KeepTogether(section_content))

        elif el_type == "metrics":
            metrics_block = []
            if "title" in el:
                metrics_block.append(Paragraph(el["title"], chart_title_style))
                metrics_block.append(Spacer(1, 4))
            
            metrics_list = el.get("data", [])
            if metrics_list:
                num_cols = len(metrics_list)
                col_width = 504 / max(num_cols, 1)
                
                labels_row = [Paragraph(f"<b>{m[0]}</b>", ParagraphStyle('MLabel', fontName='Helvetica-Bold', fontSize=8, textColor=colors.HexColor("#4B5563"), alignment=1)) for m in metrics_list]
                values_row = [Paragraph(f"<b>{m[1]}</b>", ParagraphStyle('MValue', fontName='Helvetica-Bold', fontSize=14, textColor=colors.HexColor("#1E3A8A"), alignment=1)) for m in metrics_list]
                helps_row = [Paragraph(f"<font size=7 color='#6B7280'>{m[2]}</font>", ParagraphStyle('MHelp', fontName='Helvetica', fontSize=7, textColor=colors.HexColor("#6B7280"), alignment=1)) for m in metrics_list]
                
                metric_table_data = [labels_row, values_row, helps_row]
                
                mt = Table(metric_table_data, colWidths=[col_width] * num_cols)
                mt.setStyle(TableStyle([
                    ('BACKGROUND', (0,0), (-1,-1), colors.HexColor("#F9FAFB")),
                    ('BOX', (0,0), (-1,-1), 0.5, colors.HexColor("#E5E7EB")),
                    ('INNERGRID', (0,0), (-1,-1), 0.5, colors.HexColor("#E5E7EB")),
                    ('TOPPADDING', (0,0), (-1,-1), 6),
                    ('BOTTOMPADDING', (0,0), (-1,-1), 6),
                    ('LEFTPADDING', (0,0), (-1,-1), 6),
                    ('RIGHTPADDING', (0,0), (-1,-1), 6),
                    ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
                    ('ALIGN', (0,0), (-1,-1), 'CENTER'),
                ]))
                metrics_block.append(mt)
                metrics_block.append(Spacer(1, 12))
                story.append(KeepTogether(metrics_block))
                
    log_paso("Inicio de composición final del PDF")
    doc.build(story, canvasmaker=NumberedCanvas)
    log_paso("Fin de composición final del PDF")
    buffer.seek(0)
    pdf_bytes = buffer.getvalue()
    log_paso("Fin de generación de PDF")
    return pdf_bytes


def generate_modular_pdf(
    title: str,
    subtitle: str,
    elements: list
) -> bytes:
    return ejecutar_con_semaforo(
        semaforo_generacion_pdf(),
        _generate_modular_pdf,
        title,
        subtitle,
        elements,
    )
