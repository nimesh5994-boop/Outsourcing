"""Turning check results and DataFrames into plain JSON-safe dicts, for storing on a job (Postgres JSONB) and re-rendering on the job page."""
import pandas as pd


def jsonable(value):
    """A DataFrame cell can hold a pandas Timestamp, a numpy scalar, NaN/NaT,
    or a plain Python value - job["..."] is stored as Postgres JSONB (see
    storage.db.put_entity), which only accepts the plain kind, same reason
    job["summary"]/job["progress"] are built from plain dicts rather than
    passing DataFrame rows straight through."""
    if value is None:
        return None
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d") if not pd.isna(value) else None
    if value is pd.NaT:
        # A bare NaT (e.g. a combined-match row's own "date" field left
        # blank because the source row's date genuinely didn't parse) is
        # its own singleton type, NOT a pd.Timestamp subclass - isinstance
        # above never catches it, so a raw NaT reached json.dumps()
        # unconverted and crashed the whole save with a 500, found live
        # when a VAT reconciliation result contained an unmapped/blank
        # date field.
        return None
    if hasattr(value, "item"):  # numpy scalar (float64/int64/bool_)
        value = value.item()
    if isinstance(value, float) and pd.isna(value):
        return None
    return value


def df_to_records(df: pd.DataFrame) -> list[dict]:
    if df is None or df.empty:
        return []
    return [{col: jsonable(v) for col, v in row.items()} for row in df.to_dict(orient="records")]


def df_columns(df: pd.DataFrame) -> list[str]:
    """The DataFrame's own column order, stored alongside its records so
    job_detail.html's results table can render columns in that order
    rather than a stored record's own key order - Postgres jsonb does
    NOT preserve object key insertion order on a save/reload round trip
    (it re-orders keys by length, then lexicographically), so a table
    with several similar-length column names came back visibly scrambled
    (TOTAL/DIFF ahead of Date, contra-account columns out of the rank-by-
    value order build_matrix put them in) even though every row's VALUES
    still lined up correctly under their own (equally scrambled) keys -
    found live via a screenshot of a standalone section's results, not
    caught by any test that only checked cell values, never column order."""
    if df is None or df.empty:
        return []
    return [str(c) for c in df.columns]


def recon_result_to_dict(result) -> dict:
    return {
        "name": result.name, "status": result.status, "message": result.message,
        "detail": df_to_records(result.detail), "detail_columns": df_columns(result.detail),
        "extra_detail": df_to_records(result.extra_detail), "extra_detail_columns": df_columns(result.extra_detail),
        "extra_detail_label": result.extra_detail_label,
        "matched_detail": df_to_records(getattr(result, "matched_detail", None)),
        "matched_detail_columns": df_columns(getattr(result, "matched_detail", None)),
        "matched_detail_label": getattr(result, "matched_detail_label", ""),
    }


def control_account_result_to_dict(result) -> dict:
    """Same {name/status/message/detail/extra_detail/matched_detail} shape
    recon_result_to_dict produces, so job_detail.html's one results-
    rendering macro handles both without knowing the difference - even
    though ControlAccountResult is a different dataclass with its own
    field names (schedule/breakdown/extra_detail, not detail/extra_detail/
    matched_detail). breakdown (the aged-listing tie-out) is preferred for
    the "extra_detail" slot when present; movement_breakdown (the net-
    movement-by-contact view every OTHER control account gets instead)
    fills the same slot when there's no aged listing to show - a control
    account always has one or the other, never both, so nothing is lost
    picking whichever is populated."""
    breakdown, breakdown_label = result.breakdown, result.breakdown_label
    if breakdown is None or breakdown.empty:
        breakdown, breakdown_label = result.movement_breakdown, result.movement_breakdown_label
    return {
        "name": f"{result.account_code} – {result.account_name}", "status": result.status, "message": result.message,
        "detail": df_to_records(result.schedule), "detail_columns": df_columns(result.schedule),
        "extra_detail": df_to_records(breakdown), "extra_detail_columns": df_columns(breakdown),
        "extra_detail_label": breakdown_label,
        "matched_detail": df_to_records(result.extra_detail), "matched_detail_columns": df_columns(result.extra_detail),
        "matched_detail_label": result.extra_detail_label,
    }


def asset_register_result_to_dict(result) -> dict:
    """AssetRegisterResult (fixed_assets.asset_level_rollforward) has no
    `name` field, unlike FixedAssetResult/ReconResult (it's always exactly
    one register per job, so nothing to name it against), and four data
    tables instead of the generic detail/extra_detail/matched_detail three
    slots this shape carries. Mapped here as: detail = the rolled-forward
    per-asset schedule (the main content), extra_detail = new additions
    found in nominal activity not yet in the register, matched_detail =
    possible disposals. `summary`'s few totals (register NBV vs TB,
    variance) are already stated in `message`, so it isn't duplicated as
    its own table."""
    return {
        "name": "Fixed asset register (asset detail)", "status": result.status, "message": result.message,
        "detail": df_to_records(result.asset_schedule), "detail_columns": df_columns(result.asset_schedule),
        "extra_detail": df_to_records(result.new_additions), "extra_detail_columns": df_columns(result.new_additions),
        "extra_detail_label": "New additions found in nominal activity, not yet in the register",
        "matched_detail": df_to_records(result.possible_disposals), "matched_detail_columns": df_columns(result.possible_disposals),
        "matched_detail_label": "Possible disposals (credit movements on fixed asset cost codes)",
    }


def matrix_result_to_dict(result) -> dict:
    """MatrixResult (nominal_matrix.build_all_matrices) has no `name`
    field, same reasoning as control_account_result_to_dict - synthesised
    from account_code/account_name instead. `matrix` (the date/reference/
    description/contact x contra-account pivot) maps to `detail`;
    `extra_detail` (what's actually inside the OTHER column) carries
    straight across. No matched_detail slot - this result never had a
    third table."""
    return {
        "name": f"{result.account_code} – {result.account_name}", "status": result.status, "message": result.message,
        "detail": df_to_records(result.matrix), "detail_columns": df_columns(result.matrix),
        "extra_detail": df_to_records(result.extra_detail), "extra_detail_columns": df_columns(result.extra_detail),
        "extra_detail_label": result.extra_detail_label,
        "matched_detail": [], "matched_detail_columns": [], "matched_detail_label": "",
    }
