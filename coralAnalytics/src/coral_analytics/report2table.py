import io
import json
from pathlib import Path

from pandas import DataFrame, isna, read_excel


def _attach_hierarchy_and_totals(df_recast: DataFrame) -> DataFrame:
    level_ids: dict[int, int] = {}
    parent_ids: list[int] = []

    for member_id, generation in zip(df_recast["Id"].tolist(), df_recast["gen"].tolist()):
        level_ids[generation] = member_id
        for deeper in [k for k in level_ids if k > generation]:
            del level_ids[deeper]

        if generation > 0:
            if (generation - 1) not in level_ids:
                raise ValueError(
                    f"Hierarchy gap before memberId={member_id} (gen={generation})"
                )
            parent_ids.append(level_ids[generation - 1])
        else:
            parent_ids.append(-1)

    df_recast = df_recast.copy()
    df_recast.insert(loc=3, column="ParentId", value=parent_ids)
    df_recast["ParentId"] = df_recast["ParentId"].astype(int)
    df_recast["Overall"] = 0.0
    df_recast["StructurePending"] = 0.0

    members = {row["Id"]: row for row in df_recast.to_dict(orient="records")}
    children_by_parent: dict[int, list[int]] = {}
    for member in members.values():
        children_by_parent.setdefault(member["ParentId"], []).append(member["Id"])

    def calculate_totals(member_id: int):
        member = members[member_id]
        personal = member["Personal"]
        pending = member["Pending"]
        member["Overall"] += 0 if isna(personal) else personal
        member["StructurePending"] += 0 if isna(pending) else pending
        for child_id in children_by_parent.get(member_id, []):
            child = calculate_totals(child_id)
            member["Overall"] += child["Overall"]
            member["StructurePending"] += child["StructurePending"]
        return member

    for root_id in children_by_parent.get(-1, []):
        calculate_totals(root_id)

    df_recast["Overall"] = df_recast["Id"].map(
        {member_id: member["Overall"] for member_id, member in members.items()}
    )
    df_recast["StructurePending"] = df_recast["Id"].map(
        {member_id: member["StructurePending"] for member_id, member in members.items()}
    )
    return df_recast


def json_report_to_table(report: bytes) -> DataFrame:
    payload = json.loads(report.decode("utf-8"))
    if not isinstance(payload, dict) or not payload.get("success"):
        raise ValueError("JSON report does not contain success=true")

    structure = (payload.get("data") or {}).get("structure")
    if not isinstance(structure, list) or not structure:
        raise ValueError("JSON report contains an empty or missing data.structure")

    rows = []
    for item in structure:
        if item.get("memberId") is None:
            continue
        raw_rank = item.get("rank")
        rank = str(raw_rank).strip() if raw_rank is not None else None
        if rank == "":
            rank = None

        rows.append(
            {
                "rownum": int(item["number"]) if item.get("number") is not None else None,
                "gen": int(str(item["level"]).split(".")[-1]),
                "Id": int(item["memberId"]),
                "Name": item.get("fullName"),
                "Rank": rank,
                "Pending": float(item["unpaidOrders"]) if item.get("unpaidOrders") is not None else 0.0,
                "Personal": float(item["volumePersonal"]) if item.get("volumePersonal") is not None else 0.0,
                "GroupVolume": float(item["volumeGroup"]) if item.get("volumeGroup") is not None else None,
            }
        )

    df_recast = DataFrame(rows)
    if df_recast.empty:
        raise ValueError("JSON report produced zero member rows")
    return _attach_hierarchy_and_totals(df_recast)


def excel_report_to_table(report: bytes) -> DataFrame:
    df_raw = read_excel(io.BytesIO(report), skiprows=6, na_values=[" "])
    excel_to_field = {
        "#": "rownum",
        "Number of Generations": "gen",
        "Club Member (First name/Last name)": "Id",
        "Unnamed: 3": "Name",
        "CNV (Cumulated Network Volume)": "cnv",
        "Rank": "Rank",
        "P": "Pending",
        "PV (Personal Volume)": "Personal",
        "PVG": "GroupVolume",
        "MCR (Maximum Confirmed Rank)": "maxrank",
        "Number of months with zero Volume Points accrued": "zeroMonths",
        "Club Member Status": "status",
    }
    df_renamed = df_raw.rename(columns=excel_to_field)
    df_needed_columns = df_renamed.drop(
        columns=["cnv", "status", "maxrank", "zeroMonths"], errors="ignore"
    )
    df_no_na = df_needed_columns.dropna(subset=["Id"])
    df_recast = df_no_na.convert_dtypes(convert_floating=True, convert_integer=True)
    df_recast["Personal"] = df_recast["Personal"].astype(float)
    df_recast["Pending"] = df_recast["Pending"].astype(float)
    df_recast["Id"] = df_recast["Id"].astype(int)
    df_recast["gen"] = df_recast["gen"].apply(lambda value: int(str(value).split(".")[-1]))
    return _attach_hierarchy_and_totals(df_recast)


def report_to_table(report: bytes, file_name: str | None = None) -> DataFrame:
    if file_name:
        suffix = Path(file_name).suffix.lower()
        if suffix == ".json":
            return json_report_to_table(report)
        if suffix == ".xlsx":
            return excel_report_to_table(report)
    if report.lstrip().startswith(b"{"):
        return json_report_to_table(report)
    return excel_report_to_table(report)
