"""Campus Trust Score (Grades A-D) & progressive credit limit calculator."""

from __future__ import annotations

from dataclasses import dataclass

from peerquad.config import (
    CAMPUS_MAX_BORROWER_CAP_PAISE,
    CAMPUS_STARTER_CAP_PAISE,
    CAMPUS_TIER2_CAP_PAISE,
    CAMPUS_TIER3_CAP_PAISE,
)


GRADE_APR_BPS = {
    "A": 1400,  # 14.00% APR
    "B": 1800,  # 18.00% APR
    "C": 2100,  # 21.00% APR
    "D": 2400,  # 24.00% APR
}


@dataclass(frozen=True)
class TrustScoreResult:
    score: int
    grade: str
    apr_bps: int
    unlocked_limit_paise: int
    breakdown: dict[str, int]
    next_unlock_hint: str


def calculate_campus_trust_score(
    *,
    academic_year: int,
    college_domain_verified: bool,
    monthly_allowance_paise: int,
    stipend_paise: int,
    aa_consent_verified: bool,
    on_time_repayments_count: int,
    late_repayments_count: int = 0,
) -> TrustScoreResult:
    """Compute explainable Campus Trust Score (0-100), Grade A-D, APR, and progressive cap."""
    # 1. Institutional & Academic Standing (max 25 pts)
    identity_pts = 10 if college_domain_verified else 0
    year_pts = min(max(academic_year, 1), 4) * 3 + (3 if academic_year >= 4 else 0)
    academic_score = min(25, identity_pts + year_pts)

    # 2. Cash-Flow Stability via Allowance / Stipend & Account Aggregator (max 35 pts)
    monthly_inflow = max(0, monthly_allowance_paise) + max(0, stipend_paise)
    if monthly_inflow >= 1_500_000:      # >= ₹15,000/mo
        inflow_pts = 25
    elif monthly_inflow >= 800_000:    # >= ₹8,000/mo
        inflow_pts = 20
    elif monthly_inflow >= 400_000:    # >= ₹4,000/mo
        inflow_pts = 14
    elif monthly_inflow > 0:
        inflow_pts = 8
    else:
        inflow_pts = 0
    aa_pts = 10 if aa_consent_verified else 0
    cashflow_score = min(35, inflow_pts + aa_pts)

    # 3. Platform Repayment Streak (max 40 pts, starts at 20 baseline for new verified students)
    baseline_pts = 20
    streak_bonus = min(20, max(0, on_time_repayments_count) * 5)
    late_penalty = max(0, late_repayments_count) * 12
    repayment_score = max(0, min(40, baseline_pts + streak_bonus - late_penalty))

    total_score = max(0, min(100, academic_score + cashflow_score + repayment_score))

    if total_score >= 82:
        grade = "A"
    elif total_score >= 68:
        grade = "B"
    elif total_score >= 52:
        grade = "C"
    else:
        grade = "D"

    # Progressive Limit Unlocking (Never over-lend on Cycle 1! Scales up to ₹50,000 RBI single-pair cap)
    if on_time_repayments_count >= 3 and late_repayments_count == 0 and total_score >= 70:
        unlocked_limit = CAMPUS_MAX_BORROWER_CAP_PAISE  # ₹50,000
        hint = "Max campus tier unlocked (₹50,000). Maintain 100% on-time streak to keep Grade A/B APR."
    elif on_time_repayments_count >= 2 and late_repayments_count == 0:
        unlocked_limit = CAMPUS_TIER3_CAP_PAISE  # ₹25,000
        hint = "Complete 1 more clean repayment to unlock the ₹50,000 max campus tier."
    elif on_time_repayments_count >= 1 and late_repayments_count == 0:
        unlocked_limit = CAMPUS_TIER2_CAP_PAISE  # ₹10,000
        hint = "Complete 1 more clean repayment to unlock ₹25,000 (and 2 more for ₹50,000!)."
    else:
        unlocked_limit = CAMPUS_STARTER_CAP_PAISE  # ₹2,000 Cycle 1 starter limit
        hint = "Cycle 1 starter cap is ₹2,000. Repay 1 loan on time to unlock ₹10,000 (and up to ₹50,000)!"

    return TrustScoreResult(
        score=total_score,
        grade=grade,
        apr_bps=GRADE_APR_BPS[grade],
        unlocked_limit_paise=unlocked_limit,
        breakdown={
            "academic_standing": academic_score,
            "cashflow_stability": cashflow_score,
            "repayment_track": repayment_score,
        },
        next_unlock_hint=hint,
    )
