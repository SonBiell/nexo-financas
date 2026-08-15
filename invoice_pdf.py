from __future__ import annotations

from html import escape
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


TEAL = colors.HexColor("#0f766e")
TEAL_DARK = colors.HexColor("#115e59")
INK = colors.HexColor("#172033")
MUTED = colors.HexColor("#64748b")
LINE = colors.HexColor("#dbe4ea")
PALE = colors.HexColor("#ecfeff")


def money(value: int | None) -> str:
    amount = (value or 0) / 100
    return f"R$ {amount:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def br_date(value: str | None) -> str:
    if not value:
        return "-"
    raw = value[:10]
    return f"{raw[8:10]}/{raw[5:7]}/{raw[:4]}"


def reference_label(reference_month: str) -> str:
    return f"{reference_month[5:7]}/{reference_month[:4]}"


def expense_label(item: dict) -> str:
    labels = {
        "fuel": "Abastecimento",
        "oil_change": "Troca de óleo",
        "maintenance": "Manutenção",
        "other": "Outros",
    }
    fuel_labels = {"gasoline": "Gasolina", "ethanol": "Etanol"}
    label = labels.get(item.get("expense_type"), "Despesa automotiva")
    if item.get("fuel_type"):
        label += f" - {fuel_labels.get(item['fuel_type'], item['fuel_type'])}"
    if item.get("description"):
        label += f" - {item['description']}"
    return label


def build_auto_posto_invoice_pdf(
    invoice: dict,
    user: dict,
    items: list[dict],
    limit_cents: int,
) -> bytes:
    """Build a paid Auto Posto invoice receipt with an itemized expense table."""

    output = BytesIO()
    document = SimpleDocTemplate(
        output,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=20 * mm,
        title=f"Fatura Auto Posto {reference_label(invoice['reference_month'])}",
        author="Nexo Finanças",
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "InvoiceTitle",
        parent=styles["Title"],
        fontName="Helvetica-Bold",
        fontSize=20,
        leading=24,
        textColor=colors.white,
        spaceAfter=0,
    )
    subtitle_style = ParagraphStyle(
        "InvoiceSubtitle",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=9,
        leading=13,
        textColor=colors.HexColor("#ccfbf1"),
    )
    section_style = ParagraphStyle(
        "InvoiceSection",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=11,
        leading=14,
        textColor=TEAL_DARK,
        spaceBefore=8,
        spaceAfter=7,
    )
    body_style = ParagraphStyle(
        "InvoiceBody",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=12,
        textColor=INK,
    )
    small_style = ParagraphStyle(
        "InvoiceSmall",
        parent=body_style,
        fontSize=7.5,
        leading=10,
        textColor=MUTED,
    )
    table_header_style = ParagraphStyle(
        "InvoiceTableHeader",
        parent=small_style,
        textColor=colors.white,
    )
    right_style = ParagraphStyle("InvoiceRight", parent=body_style, alignment=TA_RIGHT)

    story = []
    header = Table(
        [[
            Paragraph("NEXO<br/><font size='9'>Finanças pessoais</font>", title_style),
            Paragraph(
                f"FATURA AUTO POSTO<br/><font size='16'><b>{reference_label(invoice['reference_month'])}</b></font>",
                ParagraphStyle("HeaderRight", parent=subtitle_style, alignment=TA_RIGHT),
            ),
        ]],
        colWidths=[90 * mm, 76 * mm],
    )
    header.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), TEAL),
        ("BOX", (0, 0), (-1, -1), 0, TEAL),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 0), (-1, -1), 12),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 12),
    ]))
    story.extend([header, Spacer(1, 9 * mm)])

    identity = Table(
        [
            [Paragraph("USUÁRIO", small_style), Paragraph("FECHAMENTO", small_style), Paragraph("PAGAMENTO", small_style)],
            [
                Paragraph(f"<b>{escape(user.get('full_name') or user.get('username') or 'Usuário Nexo')}</b>", body_style),
                Paragraph(f"<b>{br_date(invoice.get('closed_on'))}</b>", body_style),
                Paragraph(f"<b>{br_date(invoice.get('paid_at'))}</b>", body_style),
            ],
        ],
        colWidths=[76 * mm, 45 * mm, 45 * mm],
    )
    identity.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), PALE),
        ("BOX", (0, 0), (-1, -1), 0.6, LINE),
        ("INNERGRID", (0, 0), (-1, -1), 0.35, LINE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    story.extend([identity, Spacer(1, 6 * mm), Paragraph("Resumo da fatura", section_style)])

    summary = Table(
        [
            [Paragraph("TOTAL DA FATURA", small_style), Paragraph("LIMITE CONTRATADO", small_style), Paragraph("LIMITE RESTAURADO", small_style)],
            [
                Paragraph(f"<b>{money(invoice.get('total_cents'))}</b>", body_style),
                Paragraph(f"<b>{money(limit_cents)}</b>", body_style),
                Paragraph(f"<b>{money(invoice.get('total_cents'))}</b>", body_style),
            ],
        ],
        colWidths=[55.3 * mm, 55.3 * mm, 55.3 * mm],
    )
    summary.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f8fafc")),
        ("BOX", (0, 0), (-1, -1), 0.6, LINE),
        ("INNERGRID", (0, 0), (-1, -1), 0.35, LINE),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    story.extend([summary, Spacer(1, 6 * mm), Paragraph("Gastos do período", section_style)])

    table_rows = [[
        Paragraph("Data", table_header_style),
        Paragraph("Descrição", table_header_style),
        Paragraph("Km", table_header_style),
        Paragraph("Valor", ParagraphStyle("HeaderValue", parent=table_header_style, alignment=TA_RIGHT)),
    ]]
    for item in items:
        table_rows.append([
            Paragraph(br_date(item.get("occurred_on")), body_style),
            Paragraph(escape(expense_label(item)), body_style),
            Paragraph(f"{item['odometer_km']:,}".replace(",", ".") if item.get("odometer_km") is not None else "-", right_style),
            Paragraph(f"<b>{money(item.get('amount_cents'))}</b>", right_style),
        ])
    table_rows.append([
        "",
        Paragraph(f"<b>{len(items)} lançamento{'s' if len(items) != 1 else ''}</b>", body_style),
        Paragraph("<b>Total</b>", right_style),
        Paragraph(f"<b>{money(invoice.get('total_cents'))}</b>", right_style),
    ])

    details = LongTable(table_rows, colWidths=[24 * mm, 94 * mm, 20 * mm, 28 * mm], repeatRows=1)
    details.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), TEAL_DARK),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#f8fafc")]),
        ("BACKGROUND", (0, -1), (-1, -1), PALE),
        ("LINEABOVE", (0, -1), (-1, -1), 0.8, TEAL),
        ("GRID", (0, 0), (-1, -2), 0.3, LINE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.extend([
        details,
        Spacer(1, 7 * mm),
        Paragraph(
            "Pagamento confirmado. O valor desta fatura foi devolvido ao limite disponível do Auto Posto. "
            "Este documento é um comprovante gerado pelo Nexo com base nos lançamentos cadastrados pelo usuário.",
            small_style,
        ),
    ])

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setStrokeColor(LINE)
        canvas.line(18 * mm, 15 * mm, A4[0] - 18 * mm, 15 * mm)
        canvas.setFillColor(MUTED)
        canvas.setFont("Helvetica", 7)
        canvas.drawString(18 * mm, 10.5 * mm, "Nexo Finanças - Fatura Auto Posto")
        canvas.drawRightString(A4[0] - 18 * mm, 10.5 * mm, f"Página {doc.page}")
        canvas.restoreState()

    document.build(story, onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()
