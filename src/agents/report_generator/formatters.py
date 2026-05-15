"""Report formatters — HTML email and PDF output."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from .generator import Report

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# HTML email formatter
# ---------------------------------------------------------------------------

def _status_color(status: str) -> str:
    return {
        "PASS": "#28a745",
        "FAIL": "#dc3545",
        "FLAGGED": "#ffc107",
        "UNKNOWN": "#6c757d",
    }.get(status, "#6c757d")


def _render_rows_table(rows: list[dict]) -> str:
    if not rows:
        return "<p><em>No attendance records for this period.</em></p>"

    # Group by employee for daily reports
    by_emp: dict[str, list[dict]] = {}
    for r in rows:
        by_emp.setdefault(r["employee_id"], []).append(r)

    lines = [
        '<table style="width:100%;border-collapse:collapse;font-size:13px;">',
        "<thead>"
        "<tr style='background:#343a40;color:#fff;'>"
        "<th style='padding:8px;border:1px solid #dee2e6;'>Employee</th>"
        "<th style='padding:8px;border:1px solid #dee2e6;'>Department</th>"
        "<th style='padding:8px;border:1px solid #dee2e6;'>Date</th>"
        "<th style='padding:8px;border:1px solid #dee2e6;'>Status</th>"
        "</tr>"
        "</thead>"
        "<tbody>",
    ]
    for row in rows:
        color = _status_color(row.get("status", "UNKNOWN"))
        lines.append(
            f"<tr>"
            f"<td style='padding:6px 8px;border:1px solid #dee2e6;'>{row.get('name','')} ({row.get('employee_id','')})</td>"
            f"<td style='padding:6px 8px;border:1px solid #dee2e6;'>{row.get('department') or 'N/A'}</td>"
            f"<td style='padding:6px 8px;border:1px solid #dee2e6;'>{row.get('date','')}</td>"
            f"<td style='padding:6px 8px;border:1px solid #dee2e6;'>"
            f"<span style='background:{color};color:#fff;padding:2px 8px;border-radius:3px;'>{row.get('status','')}</span>"
            f"</td>"
            f"</tr>",
        )
    lines.append("</tbody></table>")
    return "\n".join(lines)


def _render_dept_summaries(summaries: list[dict]) -> str:
    if not summaries:
        return ""
    rows_html = "".join(
        f"<tr>"
        f"<td style='padding:6px 8px;border:1px solid #dee2e6;'>{s['department']}</td>"
        f"<td style='padding:6px 8px;border:1px solid #dee2e6;text-align:center;'>{s['total']}</td>"
        f"<td style='padding:6px 8px;border:1px solid #dee2e6;text-align:center;'>{s['present']}</td>"
        f"<td style='padding:6px 8px;border:1px solid #dee2e6;text-align:center;'>{s['absent']}</td>"
        f"<td style='padding:6px 8px;border:1px solid #dee2e6;text-align:center;'>{s['flagged']}</td>"
        f"<td style='padding:6px 8px;border:1px solid #dee2e6;text-align:center;'>{s['attendance_rate']}%</td>"
        f"</tr>"
        for s in summaries
    )
    return (
        "<h3>Department Summary</h3>"
        "<table style='width:100%;border-collapse:collapse;font-size:13px;'>"
        "<thead>"
        "<tr style='background:#e9ecef;'>"
        "<th style='padding:8px;border:1px solid #dee2e6;'>Department</th>"
        "<th style='padding:8px;border:1px solid #dee2e6;text-align:center;'>Total</th>"
        "<th style='padding:8px;border:1px solid #dee2e6;text-align:center;'>Present</th>"
        "<th style='padding:8px;border:1px solid #dee2e6;text-align:center;'>Absent</th>"
        "<th style='padding:8px;border:1px solid #dee2e6;text-align:center;'>Flagged</th>"
        "<th style='padding:8px;border:1px solid #dee2e6;text-align:center;'>Rate</th>"
        "</tr>"
        "</thead><tbody>" + rows_html + "</tbody></table>"
    )


def format_as_html_email(report: Report, *, recipient_name: Optional[str] = None) -> str:
    """
    Render a Report as a full HTML email document.

    Parameters
    ----------
    report : Report object
    recipient_name : optional display name for the greeting

    Returns
    -------
    Complete HTML string suitable for sending as an email body.
    """
    type_label = report.type.value.upper()
    scope_label = f"{report.department}" if report.department else report.scope.value.replace("_", " ").title()

    greeting = f"Hi {recipient_name}," if recipient_name else "Hello,"
    rows_as_dicts = [r.to_dict() for r in report.rows]
    dept_as_dicts = [s.to_dict() for s in report.department_summaries]

    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family:Arial,sans-serif;max-width:800px;margin:auto;padding:20px;">
  <div style="background:#343a40;color:#fff;padding:20px;border-radius:4px 4px 0 0;">
    <h2 style="margin:0;">Attendance Report — {type_label}</h2>
    <p style="margin:4px 0 0;">{scope_label} &nbsp;|&nbsp; {report.start_date} to {report.end_date}</p>
  </div>
  <div style="border:1px solid #dee2e6;border-top:none;padding:20px;background:#fff;">
    <p>{greeting}</p>

    <h3>Summary</h3>
    <table style="margin-bottom:16px;font-size:14px;">
      <tr><td style="padding:4px 12px;"><strong>Report ID</strong></td><td style="padding:4px 12px;">{report.id}</td></tr>
      <tr><td style="padding:4px 12px;"><strong>Employees</strong></td><td style="padding:4px 12px;">{report.employee_count}</td></tr>
      <tr><td style="padding:4px 12px;"><strong>Total Records</strong></td><td style="padding:4px 12px;">{report.row_count}</td></tr>
      <tr><td style="padding:4px 12px;"><strong>Company Attendance Rate</strong></td>
          <td style="padding:4px 12px;"><strong>{report.company_attendance_rate}%</strong></td></tr>
      <tr><td style="padding:4px 12px;"><strong>Generated At</strong></td><td style="padding:4px 12px;">{report.generated_at.strftime('%Y-%m-%d %H:%M:%S UTC')}</td></tr>
      <tr><td style="padding:4px 12px;"><strong>Generation Time</strong></td><td style="padding:4px 12px;">{report.generation_time_ms:.1f} ms</td></tr>
    </table>

    {''.join(_render_dept_summaries(dept_as_dicts) if dept_as_dicts else '').strip() or ''}

    <h3>Attendance Records</h3>
    {_render_rows_table(rows_as_dicts)}
  </div>
  <div style="background:#f8f9fa;padding:12px 20px;border-radius:0 0 4px 4px;border:1px solid #dee2e6;border-top:none;font-size:12px;color:#6c757d;">
    This report was automatically generated. For questions contact HR.
  </div>
</body>
</html>"""


# ---------------------------------------------------------------------------
# PDF formatter
# ---------------------------------------------------------------------------

def format_as_pdf(
    report: Report,
    *,
    output_path: Optional[str | Path] = None,
) -> tuple[bytes, Optional[Path]]:
    """
    Render a Report as a PDF file.

    Uses reportlab to build a printable PDF document.

    Parameters
    ----------
    report : Report object
    output_path : explicit output file path; auto-generates one if not given

    Returns
    -------
    (pdf_bytes, path) — path is the same as output_path (or the auto-generated
    path). Raises if reportlab is unavailable.
    """
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib import colors
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import cm
        from reportlab.platypus import (
            SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable,
        )
        from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    except ImportError:
        logger.error("reportlab is required for PDF output. Install with: pip install reportlab")
        raise RuntimeError("reportlab is required for PDF output. Install with: pip install reportlab")

    if output_path is None:
        ts = report.generated_at.strftime("%Y%m%d_%H%M%S")
        out_dir = Path(os.environ.get("REPORT_OUTPUT_DIR", str(Path(__file__).parent)))
        output_path = out_dir / f"attendance_{report.type.value}_{ts}.pdf"
    else:
        output_path = Path(output_path)

    doc = SimpleDocTemplate(
        str(output_path),
        pagesize=A4,
        leftMargin=2 * cm,
        rightMargin=2 * cm,
        topMargin=2 * cm,
        bottomMargin=2 * cm,
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ReportTitle",
        parent=styles["Title"],
        fontSize=18,
        spaceAfter=6,
    )
    subtitle_style = ParagraphStyle(
        "SubTitle",
        parent=styles["Normal"],
        fontSize=11,
        textColor=colors.HexColor("#6c757d"),
        spaceAfter=12,
    )

    story: list = []

    # Header
    type_label = report.type.value.upper()
    scope_label = f"{report.department}" if report.department else report.scope.value.replace("_", " ").title()
    story.append(Paragraph(f"Attendance Report — {type_label}", title_style))
    story.append(Paragraph(
        f"{scope_label} &nbsp;|&nbsp; {report.start_date} to {report.end_date}",
        subtitle_style,
    ))
    story.append(HRFlowable(width="100%", thickness=1, color=colors.HexColor("#dee2e6")))
    story.append(Spacer(1, 0.5 * cm))

    # Summary metadata
    meta = [
        ["Report ID", report.id],
        ["Employees", str(report.employee_count)],
        ["Total Records", str(report.row_count)],
        ["Company Attendance Rate", f"{report.company_attendance_rate}%"],
        ["Generated At", report.generated_at.strftime("%Y-%m-%d %H:%M:%S UTC")],
        ["Generation Time", f"{report.generation_time_ms:.1f} ms"],
    ]
    meta_table = Table(meta, colWidths=[5 * cm, 10 * cm])
    meta_table.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 10),
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("TEXTCOLOR", (0, 0), (0, -1), colors.HexColor("#343a40")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ROWBACKGROUNDS", (0, 0), (-1, -1), [colors.HexColor("#f8f9fa"), colors.white]),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(meta_table)
    story.append(Spacer(1, 0.5 * cm))

    # Department summaries
    if report.department_summaries:
        story.append(Paragraph("Department Summary", styles["Heading2"]))
        dept_data = [["Department", "Total", "Present", "Absent", "Flagged", "Rate"]] + [
            [s.department, str(s.total), str(s.present), str(s.absent), str(s.flagged), f"{s.attendance_rate}%"]
            for s in report.department_summaries
        ]
        dept_table = Table(dept_data, colWidths=[5 * cm, 1.5 * cm, 1.5 * cm, 1.5 * cm, 1.5 * cm, 2 * cm])
        dept_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#343a40")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 9),
            ("ALIGN", (1, 0), (-1, -1), "CENTER"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.HexColor("#f8f9fa"), colors.white]),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#dee2e6")),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(dept_table)
        story.append(Spacer(1, 0.5 * cm))

    # Attendance records
    story.append(Paragraph("Attendance Records", styles["Heading2"]))
    if report.rows:
        row_data = [["Employee", "Dept", "Date", "Status"]] + [
            [r.name or r.employee_id, r.department or "—", r.date, r.status.value]
            for r in report.rows
        ]
        rows_table = Table(row_data, colWidths=[5 * cm, 3 * cm, 3 * cm, 2 * cm])
        rows_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#343a40")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("ALIGN", (2, 0), (-1, -1), "CENTER"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.HexColor("#f8f9fa"), colors.white]),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#dee2e6")),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]))
        story.append(rows_table)
    else:
        story.append(Paragraph("<em>No attendance records for this period.</em>", styles["Normal"]))

    doc.build(story)
    logger.info("PDF report written to %s", output_path)
    return output_path.read_bytes(), output_path