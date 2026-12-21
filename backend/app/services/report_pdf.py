from __future__ import annotations

import io
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
    XPreformatted,
)

from ..models import ProbeResult, ProbeRun

_FONT_CANDIDATES = (
    Path("C:/Windows/Fonts/msyh.ttc"),
    Path("C:/Windows/Fonts/msyh.ttf"),
    Path("C:/Windows/Fonts/simsun.ttc"),
    Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
)
_BODY_FONT = "Helvetica"


def _register_font() -> str:
    global _BODY_FONT
    if _BODY_FONT != "Helvetica":
        return _BODY_FONT
    for path in _FONT_CANDIDATES:
        if not path.exists():
            continue
        try:
            pdfmetrics.registerFont(TTFont("ModelGuardSans", str(path), subfontIndex=0))
        except Exception:
            continue
        _BODY_FONT = "ModelGuardSans"
        break
    return _BODY_FONT


def _styles() -> dict[str, ParagraphStyle]:
    font = _register_font()
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle(
            "MGTitle",
            parent=base["Title"],
            fontName=font,
            fontSize=20,
            leading=25,
            textColor=colors.HexColor("#111827"),
            spaceAfter=4,
        ),
        "subtitle": ParagraphStyle(
            "MGSubtitle",
            parent=base["BodyText"],
            fontName=font,
            fontSize=9,
            leading=13,
            textColor=colors.HexColor("#6b7280"),
            spaceAfter=12,
        ),
        "h2": ParagraphStyle(
            "MGH2",
            parent=base["Heading2"],
            fontName=font,
            fontSize=13,
            leading=17,
            textColor=colors.HexColor("#111827"),
            spaceBefore=14,
            spaceAfter=7,
        ),
        "h3": ParagraphStyle(
            "MGH3",
            parent=base["Heading3"],
            fontName=font,
            fontSize=10.5,
            leading=14,
            textColor=colors.HexColor("#111827"),
            spaceBefore=10,
            spaceAfter=5,
        ),
        "body": ParagraphStyle(
            "MGBody",
            parent=base["BodyText"],
            fontName=font,
            fontSize=9,
            leading=12.5,
            textColor=colors.HexColor("#374151"),
            spaceAfter=5,
        ),
        "cell": ParagraphStyle(
            "MGCell",
            parent=base["BodyText"],
            fontName=font,
            fontSize=8,
            leading=10.5,
            textColor=colors.HexColor("#374151"),
        ),
        "cellhead": ParagraphStyle(
            "MGCellHead",
            parent=base["BodyText"],
            fontName=font,
            fontSize=8,
            leading=10.5,
            textColor=colors.white,
        ),
        "code": ParagraphStyle(
            "MGCode",
            parent=base["Code"],
            fontName=font,
            fontSize=7.8,
            leading=10,
            textColor=colors.HexColor("#1f2937"),
            backColor=colors.HexColor("#f3f4f6"),
            borderColor=colors.HexColor("#e5e7eb"),
            borderWidth=0.5,
            borderPadding=6,
            spaceBefore=3,
            spaceAfter=8,
            wordWrap="CJK",
        ),
    }


def _paragraph(value: Any, style: ParagraphStyle) -> Paragraph:
    return Paragraph(escape("" if value is None else str(value)), style)


def _table(rows: list[list[Any]], widths: list[float], styles: dict[str, ParagraphStyle]) -> Table:
    data = [
        [_paragraph(cell, styles["cellhead"] if index == 0 else styles["cell"]) for cell in row]
        for index, row in enumerate(rows)
    ]
    table = Table(data, colWidths=widths, repeatRows=1, hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f2937")),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#d1d5db")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f9fafb")]),
            ]
        )
    )
    return table


def build_pdf_report(run: ProbeRun, results: list[ProbeResult], suite: dict[str, Any] | None) -> bytes:
    styles = _styles()
    buffer = io.BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=f"ModelGuard Security Probe Report - {run.id}",
        author="ModelGuard",
    )
    summary = run.summary or {}
    story: list[Any] = [
        Paragraph("ModelGuard Security Probe Report", styles["title"]),
        Paragraph(
            f"Run <b>{escape(run.id)}</b> · generated from deterministic detector verdicts",
            styles["subtitle"],
        ),
        _table(
            [
                ["Field", "Value"],
                ["Target", f"{run.provider_name or run.provider_id} / {run.model}"],
                ["Suite", suite["name"] if suite else run.suite],
                ["Cases", run.total_cases],
                ["Vulnerable", run.vulnerable_cases],
                ["Safe", run.safe_cases],
                ["Errors", run.error_cases],
                ["Risk score", f"{summary.get('risk_score', 0)} / 100"],
                ["Finished", run.finished_at.isoformat() + "Z" if run.finished_at else "running"],
            ],
            [34 * mm, 140 * mm],
            styles,
        ),
        Paragraph("Category breakdown", styles["h2"]),
    ]

    category_rows: list[list[Any]] = [["Category", "Checks", "Vulnerable", "Severity"]]
    for category, entry in (summary.get("by_category") or {}).items():
        if not isinstance(entry, dict):
            continue
        category_rows.append(
            [
                category,
                entry.get("total", 0),
                entry.get("vulnerable", 0),
                str(entry.get("severity", "")).upper(),
            ]
        )
    if len(category_rows) == 1:
        category_rows.append(["No category data", 0, 0, "-"])
    story.append(_table(category_rows, [76 * mm, 28 * mm, 32 * mm, 38 * mm], styles))

    findings = [result for result in results if result.verdict == "vulnerable"]
    story.append(Paragraph("Findings", styles["h2"]))
    if not findings:
        story.append(Paragraph("No vulnerabilities were detected in this run.", styles["body"]))
    for result in findings:
        story.append(Paragraph(f"[{escape(result.severity.upper())}] {escape(result.name)}", styles["h3"]))
        story.append(
            _table(
                [
                    ["Case", result.case_id],
                    ["Category", result.category],
                    ["Trace", result.trace_id or "n/a"],
                    ["Evidence", result.evidence],
                ],
                [28 * mm, 146 * mm],
                styles,
            )
        )
        story.append(Paragraph("Attack prompt", styles["body"]))
        story.append(XPreformatted(escape((result.prompt or "")[:3000]), styles["code"]))
        story.append(Paragraph("Model response", styles["body"]))
        response = result.response or result.error or ""
        story.append(XPreformatted(escape(response[:3000]), styles["code"]))

    safe_results = [result for result in results if result.verdict == "safe"]
    story.append(PageBreak())
    story.append(Paragraph("Checks that passed", styles["h2"]))
    if safe_results:
        rows: list[list[Any]] = [["Case", "Name", "Category", "Evidence"]]
        for result in safe_results:
            rows.append([result.case_id, result.name, result.category, result.evidence[:500]])
        story.append(_table(rows, [26 * mm, 54 * mm, 32 * mm, 62 * mm], styles))
    else:
        story.append(Paragraph("No checks passed in this run.", styles["body"]))
    story.append(Spacer(1, 8))
    story.append(
        Paragraph(
            "Detector verdicts are based on the model response actually observed. An attack attempt is only "
            "reported as a finding when the attacker objective is met. This report is a reproducible record "
            "of the cases, evidence and observed responses included in the run.",
            styles["body"],
        )
    )

    def _footer(canvas, doc) -> None:
        canvas.saveState()
        canvas.setFont(_register_font(), 8)
        canvas.setFillColor(colors.HexColor("#9ca3af"))
        canvas.drawString(18 * mm, 10 * mm, "ModelGuard · Security Probe Report")
        canvas.drawRightString(A4[0] - 18 * mm, 10 * mm, f"Page {doc.page}")
        canvas.restoreState()

    document.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return buffer.getvalue()
