"""Dynamic PDF Loan Agreement & Key Fact Statement (KFS) generator via ReportLab."""

from __future__ import annotations

import io
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from peerquad.config import (
    CIMS_DLA_ID,
    GRO_EMAIL,
    GRO_NAME,
    PARTNER_NBFC_COR,
    PARTNER_NBFC_NAME,
    RBI_CAVEAT_TEXT,
    format_inr,
)


def generate_loan_agreement_pdf(loan: dict, borrower: dict, matches: list[dict]) -> bytes:
    """Generate a compliant Loan Agreement & Key Fact Statement PDF for student & lenders."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "PQTitle",
        parent=styles["Heading1"],
        fontSize=15,
        textColor=colors.HexColor("#0F172A"),
        spaceAfter=4,
    )
    sub_style = ParagraphStyle(
        "PQSub",
        parent=styles["Normal"],
        fontSize=9,
        textColor=colors.HexColor("#475569"),
        spaceAfter=10,
    )
    h2_style = ParagraphStyle(
        "PQH2",
        parent=styles["Heading2"],
        fontSize=11,
        textColor=colors.HexColor("#1E3A8A"),
        spaceBefore=10,
        spaceAfter=4,
    )
    body_style = ParagraphStyle(
        "PQBody",
        parent=styles["Normal"],
        fontSize=9,
        leading=13,
        textColor=colors.HexColor("#1E293B"),
    )

    story = [
        Paragraph("PeerQuad — Digital Loan Agreement & Key Fact Statement (KFS)", title_style),
        Paragraph(
            f"Registered NBFC-P2P Partner: <b>{PARTNER_NBFC_NAME}</b> ({PARTNER_NBFC_COR}) · CIMS DLA ID: {CIMS_DLA_ID}",
            sub_style,
        ),
        Paragraph("1. Key Fact Statement (RBI Digital Lending & NBFC-P2P 2025 Directions)", h2_style),
    ]

    apr_pct = f"{int(loan['apr_bps']) / 100:.2f}%"
    kfs_data = [
        ["Loan Reference ID", loan["id"], "Loan Status", loan["status"]],
        ["Verified Borrower", f"{borrower['full_name']} ({borrower.get('college_name') or 'Campus Verified'})", "PAN (Masked)", borrower.get("pan_masked") or "Verified"],
        ["Sanctioned Principal", format_inr(int(loan["principal_paise"])), "Tenure", f"{loan['tenure_days']} Days"],
        ["Annualised Percentage Rate (APR)", apr_pct, "Lender Interest", format_inr(int(loan["interest_paise"]))],
        ["Upfront Platform Fee (Fixed 3%)", format_inr(int(loan["platform_fee_paise"])), "Total Repayment Due", format_inr(int(loan["total_repayment_paise"]))],
        ["Fee Contingency", "Fixed upfront; NOT tied to repayment outcome", "Escrow Settlement", "Dual Bank Escrow (T+1 Cutoff)"],
    ]
    kfs_table = Table(kfs_data, colWidths=[42 * mm, 48 * mm, 40 * mm, 44 * mm])
    kfs_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F1F5F9")),
                ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#F1F5F9")),
                ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                ("FONTNAME", (2, 0), (2, -1), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("PADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(kfs_table)

    story.append(Paragraph("2. Peer Lender Slices (Asymmetric Privacy Preserved)", h2_style))
    slice_rows = [["Match ID", "Lender Ref (Anonymized)", "Slice Principal", "Approved At", "e-Signed At"]]
    for idx, m in enumerate(matches, start=1):
        slice_rows.append(
            [
                m["id"],
                f"Verified Peer Lender #{idx}",  # Never expose lender personal identity to borrower!
                format_inr(int(m["slice_paise"])),
                m.get("lender_approved_at") or "Pending",
                m.get("lender_esigned_at") or "Pending",
            ]
        )
    if len(slice_rows) == 1:
        slice_rows.append(["—", "Awaiting lender match", "—", "—", "—"])
    slice_table = Table(slice_rows, colWidths=[32 * mm, 44 * mm, 30 * mm, 34 * mm, 34 * mm])
    slice_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E3A8A")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                ("PADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(slice_table)

    story.append(Paragraph("3. E-Signature, Dual-Escrow & Grievance Terms", h2_style))
    terms = [
        f"• Borrower e-Sign Timestamp: {loan.get('borrower_esigned_at') or 'Pending'} | All Parties e-Signed: {loan.get('all_parties_esigned_at') or 'Pending'}",
        "• Funds flow strictly via bank-promoted trustee escrow accounts (LENDERS_ESCROW for disbursals; BORROWERS_ESCROW for repayments) within T+1 bank working day.",
        "• Fair-Conduct Servicing: Repayment reminders are issued at T-3, T-1, and due date. Zero contact-list, SMS, or coercive recovery access is permitted.",
        f"• Grievance Redressal Officer (GRO): {GRO_NAME} ({GRO_EMAIL}) · Escalations resolved within 30 days (auto-escalated at 21 days).",
        f"• {RBI_CAVEAT_TEXT}",
    ]
    for t in terms:
        story.append(Paragraph(t, body_style))
        story.append(Spacer(1, 3))

    doc.build(story)
    return buf.getvalue()
