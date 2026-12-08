"""The result every check returns, and the thresholds most of them share.

Every reconciliation, tie-out and scrutiny check in the platform returns a
ReconResult: a status, a human message and optional supporting tables. The
workbook builder writes these results straight onto the schedules, and the
web layer stores and re-renders them, so this one type is the contract
between the checks and everything that displays them.
"""
from dataclasses import dataclass, field

import pandas as pd

MATERIALITY_AMOUNT = 500.0   # £ - absolute variance below this is never flagged
VARIANCE_PCT_THRESHOLD = 0.10  # 10% movement year-on-year triggers a flag


@dataclass
class ReconResult:
    name: str
    status: str  # "ok" | "review" | "error" | "n/a"
    message: str
    detail: pd.DataFrame = field(default_factory=pd.DataFrame)
    # An optional second, differently-shaped supporting table written
    # below `detail` on the same sheet (see workbook build_recon_sheet)
    # - e.g. vat_cross_check attaches the actual nominal activity postings
    # that make up a flagged variance, so a preparer has real candidate
    # reconciling items in front of them instead of just "check for timing
    # differences" with nothing to check against.
    extra_detail: pd.DataFrame = field(default_factory=pd.DataFrame)
    extra_detail_label: str = ""
    # A third, optional table for the full detail behind a check's own
    # "matched"/"successful" count - not just the exceptions extra_detail
    # already carries. e.g. vat_reconciliation shows every matched Box 1/
    # Box 4 pair here (GL row <-> filed return row, with the implied VAT
    # rate), so "142 matched" is never just a trusted number with nothing
    # to check it against.
    matched_detail: pd.DataFrame = field(default_factory=pd.DataFrame)
    matched_detail_label: str = ""
    # Set from outside the checks (the generate pipeline, never the check
    # itself - checks stay pure deterministic logic with no API calls) by the
    # optional, opt-in reconciliation-explanation agent - see
    # app/review/reconciliation_agent.py. A short, clearly-labelled
    # AI-assisted note on a flagged check, or "" if the feature is off, the
    # check isn't flagged, or the agent had nothing useful to add beyond the
    # deterministic message.
    ai_note: str = ""
