# Status and roadmap

Where the platform stands and its known limitations. Part of the documentation set: see the [README](../README.md).

## Status

This is a working MVP built and validated against real Xero exports for a
UK client, not a finished product. Xero is the only platform with a
dedicated parser today (see below); QBO/Sage/other exports go through a
generic column-mapping path that works but hasn't been validated against
real QBO/Sage export files yet - if you have sample exports from those,
share them and the mapping aliases can be tightened the same way Xero's
were.

## Known limitations / roadmap

- **The template config now fully drives generation.** Schedule
  enable/disable, `insert_after_sheet` positioning, `numbering.start_at`,
  `header_cells` (which cell each schedule's CLIENT NAME/PERIOD/TITLE block
  lands in), and `materiality` (per-template variance/materiality
  thresholds) are all wired in and generate into a copy of the practice's
  real uploaded template file (see "Practices, templates, and clients"
  above). `materiality` reaches every check that flags on a variance -
  both their Python-computed status and the live Excel formulas the
  formula-linked schedules write - rather than the fixed £500/10%
  defaults regardless of what a template configures.
- **Formula-linked output covers the core schedules, not everything yet.**
  TB Lead Schedule, control accounts, P&L/B&S, category-level and
  asset-level fixed assets, Corporation Tax, and the nominal matrix are
  all live-formula (see "Formula-linked schedules" above), and this now
  works identically whether the base workbook is a fresh one or a loaded
  practice template. The recon check sheets and the closing fixed asset
  register still write Python-computed values - converting those is the
  remaining piece (the recon sheets are the harder half of what's left:
  unlike a rollforward, their headline numbers come from a genuine
  matching decision - which GL posting pairs with which filed VAT
  return line, which bank statement line ties to which TB balance - so
  "convert to a formula" means finding a live way to express a match
  Python already made, not just re-deriving a sum).
- **Inserting into a real template file has a known fidelity cost.**
  Round-tripping a real client's `.xlsx` through openpyxl (load, add sheets,
  save) strips embedded images (e.g. a firm's logo) and dropdown data
  validation lists - confirmed by testing against a real 63-sheet working
  paper file, where a plain load-then-save with zero changes dropped it
  from 24MB to 11MB. Cell values, formulas, and most cell-level formatting
  survive intact; visual branding elements and validation dropdowns don't.
  Worth deciding deliberately (accept the cost, or move to lower-level
  zip/XML sheet injection to avoid it) before this ships for real use, not
  something to discover after the fact.
- **Balance Sheet balance check** assumes the standard account-type
  categorisation (Fixed Asset/Current Asset/Bank/Current Liability/
  Liability/Equity) holds for every account - a genuinely miscategorised
  account in the source TB will show up as an unexplained gap in the
  check, which is the intended behaviour (it's real, not a false
  positive). When the miscategorisation is an Account Type this system
  doesn't recognise as one of the five B/S categories at all (rather than
  a P&L account wrongly typed as a B/S one, which still balances
  correctly on the wrong side and can't be told apart from a genuine
  reclassification), `financial_statements.build_bs_statement` now names
  the specific account(s) responsible - they're excluded from every total
  on the statement, not just one side of the check, so a nonzero one is
  almost always the concrete cause. Surfaced in the check's own message
  and as a highlighted detail table on the generated Balance Sheet sheet
  (`StatementResult.unrecognized_detail`).
- **Bank movement analysis** (a receipts/payments-style matrix, like the
  bank schedules in a full audit file) needs a separate Xero bank
  transactions export - not built yet, no sample data to build it against.
- **QBO/Sage** go through generic column mapping only - no dedicated parser
  yet, since there's no real sample export from either to validate against.
- **VAT return and bank statement** have no dedicated Xero parser (VAT
  returns aren't really a Xero "export" as such, and bank statements come
  from the bank, not the bookkeeping platform) - both go through generic
  mapping today.
- **Live API connectors** (pulling directly from Xero/QBO/Sage instead of
  uploading files) - the `DataSource` abstraction is ready for this, not
  built.
- Payroll data (P30/P32/payslips) for a wages control account rollforward
  is a PDF-form-parsing problem, out of scope for now - a structured
  payroll summary upload would be the more tractable first step if needed.
- **Corporation Tax computation** doesn't compute capital allowances or
  identify disallowable expenses itself - both are manual inputs by design,
  since that needs a fixed asset register and a line-by-line expense review
  this system doesn't have. It also doesn't yet handle augmented profits
  that differ from taxable profits (dividends received from non-51%-group
  companies) - defaults to treating them as equal, which is correct for the
  common case but not universal.
- **Fixed asset register**'s "new additions" table now labels each row
  "Likely genuine addition" or "Possible opening-balance migration -
  review before treating as a new asset" (see "Genuine addition vs.
  opening-balance migration" above) - advisory only, using description/
  reference text and date/source-type signals, so it can still be wrong
  on a client whose posting habits don't match either signal (e.g. a
  migration journal with no identifying text, posted well after the
  period start). It now also suggests which specific register line a
  flagged disposal likely corresponds to (see "Suggested asset ID for a
  possible disposal" above), but only when the posting's own text
  clearly and uniquely names one still-held asset - a disposal with no
  identifying text at all, or one that could equally be either of two
  similar assets, is still left for the preparer to match by hand, same
  as before.
