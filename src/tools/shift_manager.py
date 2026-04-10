"""
シフト管理ツール — Azure Blob Storage を使って医療機関の看護師シフトを管理する。

各操作は operation パラメータで切り替える単一の公開関数 shift_manager を通じて呼び出す。
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Blob Storage ヘルパー
# ---------------------------------------------------------------------------

JST = ZoneInfo("Asia/Tokyo")
CONTAINER_NAME = os.environ.get("SHIFT_STORAGE_CONTAINER_NAME", "shift-data")
INITIALIZED_BLOB = ".initialized"
CONFIG_BLOB = "config.json"

# 診療時間ルール
WEEKDAY_OPEN = 8   # 月〜金 開始時刻
WEEKDAY_CLOSE = 18 # 月〜金 終了時刻
SATURDAY_OPEN = 8
SATURDAY_CLOSE = 12
MAX_SHIFT_HOURS = 8  # 1日最長勤務時間

# 標準シフトスロット（月〜金）
WEEKDAY_SLOTS = [
    ("08:00", "16:00"),
    ("10:00", "18:00"),
]
# 標準シフトスロット（土曜）
SATURDAY_SLOTS = [
    ("08:00", "12:00"),
]


def _get_blob_client(blob_name: str):
    from azure.identity import DefaultAzureCredential, ManagedIdentityCredential
    from azure.storage.blob import BlobServiceClient

    blob_uri = os.environ.get("AzureWebJobsStorage__blobServiceUri")
    client_id = (
        os.environ.get("AZURE_CLIENT_ID")
        or os.environ.get("AzureWebJobsStorage__clientId")
    )

    if blob_uri:
        credential = (
            ManagedIdentityCredential(client_id=client_id)
            if client_id
            else DefaultAzureCredential()
        )
        service = BlobServiceClient(account_url=blob_uri, credential=credential)
    else:
        # ローカル開発用フォールバック（Azurite 接続文字列）
        conn_str = os.environ.get("AzureWebJobsStorage", "")
        if not conn_str:
            raise RuntimeError(
                "Neither AzureWebJobsStorage__blobServiceUri nor AzureWebJobsStorage is set."
            )
        service = BlobServiceClient.from_connection_string(conn_str)

    container = service.get_container_client(CONTAINER_NAME)
    # コンテナが存在しない場合は作成
    try:
        container.get_container_properties()
    except Exception:
        container.create_container()

    return container.get_blob_client(blob_name)


def _blob_exists(blob_name: str) -> bool:
    try:
        _get_blob_client(blob_name).get_blob_properties()
        return True
    except Exception:
        return False


def _read_blob_json(blob_name: str, default: Any = None) -> Any:
    try:
        data = _get_blob_client(blob_name).download_blob().readall()
        return json.loads(data)
    except Exception:
        return default


def _write_blob_json(blob_name: str, obj: Any) -> None:
    content = json.dumps(obj, ensure_ascii=False, indent=2)
    _get_blob_client(blob_name).upload_blob(
        content.encode("utf-8"), overwrite=True,
        content_settings=_json_content_settings()
    )


def _write_blob_text(blob_name: str, text: str) -> None:
    _get_blob_client(blob_name).upload_blob(
        text.encode("utf-8"), overwrite=True
    )


def _json_content_settings():
    from azure.storage.blob import ContentSettings
    return ContentSettings(content_type="application/json; charset=utf-8")


# ---------------------------------------------------------------------------
# 初期設定データ
# ---------------------------------------------------------------------------

DEFAULT_CONFIG = {
    "departments": {
        "内科": ["山田花子", "鈴木一郎", "佐藤美咲", "田中健太", "伊藤さくら"],
        "外科": ["渡辺太郎", "中村英子", "小林雄一", "加藤明美"],
        "小児科": ["吉田智子", "山本裕子", "松本拓哉", "井上美穂"],
        "循環器内科": ["木村正弘", "林由美子", "清水真一"],
        "整形外科": ["山口紀子", "池田幸雄", "橋本奈緒"],
    }
}


# ---------------------------------------------------------------------------
# シフト生成ヘルパー
# ---------------------------------------------------------------------------

def _shifts_blob_name(year: int, month: int) -> str:
    return f"shifts/{year:04d}-{month:02d}.json"


def _leave_requests_blob_name(year: int, month: int) -> str:
    return f"leave_requests/{year:04d}-{month:02d}.json"


def _is_business_day(d: date) -> bool:
    """土曜は営業日、日曜は休診。"""
    return d.weekday() < 6  # 0=月 … 5=土


def _get_slots_for_date(d: date) -> list[tuple[str, str]]:
    if d.weekday() == 5:  # 土曜
        return SATURDAY_SLOTS
    return WEEKDAY_SLOTS


def _build_initial_shift_for_day(
    d: date,
    config: dict,
    existing_shifts: dict,
    monthly_hours: dict,  # staff -> float (累計時間)
) -> dict:
    """
    1日分の初期シフトを均等化ロジックで生成する。
    各診療科に最低1名を割り当て、月累計が少ないスタッフを優先する。
    """
    date_str = d.isoformat()
    if date_str in existing_shifts:
        return {}  # 既存データがある日はスキップ

    slots = _get_slots_for_date(d)
    day_shifts: dict[str, dict[str, list]] = {}

    for dept, staff_list in config["departments"].items():
        if not staff_list:
            continue

        dept_shifts: dict[str, list] = {}
        assigned: list[str] = []

        # 月累計が少ない順にソート
        sorted_staff = sorted(staff_list, key=lambda s: monthly_hours.get(s, 0.0))

        for slot_start, slot_end in slots:
            # このスロットに誰も未割当なら最低1名確保
            if not assigned:
                candidate = sorted_staff[0]
                h = _slot_hours(slot_start, slot_end)
                dept_shifts.setdefault(candidate, []).append(
                    {"start": slot_start, "end": slot_end}
                )
                monthly_hours[candidate] = monthly_hours.get(candidate, 0.0) + h
                assigned.append(candidate)

        day_shifts[dept] = dept_shifts

    return day_shifts


def _slot_hours(start: str, end: str) -> float:
    sh, sm = map(int, start.split(":"))
    eh, em = map(int, end.split(":"))
    return (eh * 60 + em - sh * 60 - sm) / 60.0


def _compute_monthly_hours(shifts_data: dict) -> dict[str, float]:
    """shifts_data から各スタッフの月累計勤務時間を集計する。"""
    totals: dict[str, float] = {}
    for _date_str, dept_map in shifts_data.items():
        for _dept, staff_map in dept_map.items():
            for staff, slot_list in staff_map.items():
                for slot in slot_list:
                    h = _slot_hours(slot["start"], slot["end"])
                    totals[staff] = totals.get(staff, 0.0) + h
    return totals


def _date_range(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


# ---------------------------------------------------------------------------
# パラメータモデル
# ---------------------------------------------------------------------------

class ShiftManagerParams(BaseModel):
    operation: str = Field(
        description=(
            "実行する操作。"
            "load_config / save_config / "
            "add_staff / rename_staff / remove_staff / "
            "load_shifts / get_personal_schedule / "
            "save_shifts / generate_initial_shifts / update_shift_slot / adjust_shift_demand / "
            "submit_leave_request / list_leave_requests / apply_leave_request / "
            "initialize_if_needed"
        )
    )
    # --- 設定 ---
    config: Optional[dict] = Field(default=None, description="save_config 時の設定データ")

    # --- スタッフ ---
    department: Optional[str] = Field(default=None, description="診療科名")
    staff_name: Optional[str] = Field(default=None, description="スタッフ名（追加・削除・照会対象）")
    new_staff_name: Optional[str] = Field(default=None, description="rename_staff 時の新しいスタッフ名")

    # --- シフト ---
    year: Optional[int] = Field(default=None, description="対象年（YYYY）")
    month: Optional[int] = Field(default=None, description="対象月（MM）")
    date_str: Optional[str] = Field(default=None, description="対象日（YYYY-MM-DD）")
    shift_data: Optional[dict] = Field(default=None, description="save_shifts 時の日付→診療科→スタッフ→スロットリスト")

    # --- 個人スケジュール ---
    days: int = Field(default=30, description="get_personal_schedule で取得する日数")

    # --- シフトスロット更新 ---
    slot_start: Optional[str] = Field(default=None, description="スロット開始時刻（HH:MM）")
    slot_end: Optional[str] = Field(default=None, description="スロット終了時刻（HH:MM）")
    action: Optional[str] = Field(default=None, description="add または remove")

    # --- 需要調整 ---
    weekday: Optional[int] = Field(default=None, description="曜日（0=月 … 5=土）")
    time_start: Optional[str] = Field(default=None, description="調整対象の開始時刻（HH:MM）")
    time_end: Optional[str] = Field(default=None, description="調整対象の終了時刻（HH:MM）")
    delta: Optional[int] = Field(default=None, description="人数増减（正: 増加、負: 減少）")
    target_dates: Optional[list[str]] = Field(default=None, description="調整対象の日付リスト（YYYY-MM-DD）")

    # --- 休暇リクエスト ---
    reason: Optional[str] = Field(default=None, description="休暇理由")
    request_id: Optional[str] = Field(default=None, description="休暇リクエストID（apply_leave_request 時）")

    # --- 初期シフト生成 ---
    start_date: Optional[str] = Field(default=None, description="生成開始日（YYYY-MM-DD）")
    end_date: Optional[str] = Field(default=None, description="生成終了日（YYYY-MM-DD）")


ShiftManagerParams.model_rebuild()


# ---------------------------------------------------------------------------
# 公開ツール関数
# ---------------------------------------------------------------------------

async def shift_manager(params: ShiftManagerParams) -> str:
    """医療機関の看護師シフトを管理する。operation パラメータで操作を切り替える。"""

    op = params.operation

    # =========================================================
    # 設定管理
    # =========================================================
    if op == "load_config":
        config = _read_blob_json(CONFIG_BLOB)
        if config is None:
            # 初回: デフォルト設定を保存して返す
            _write_blob_json(CONFIG_BLOB, DEFAULT_CONFIG)
            return json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2)
        return json.dumps(config, ensure_ascii=False, indent=2)

    if op == "save_config":
        if not params.config:
            return "エラー: config が指定されていません。"
        _write_blob_json(CONFIG_BLOB, params.config)
        return "設定を保存しました。"

    # =========================================================
    # スタッフ管理
    # =========================================================
    if op == "add_staff":
        if not params.department or not params.staff_name:
            return "エラー: department と staff_name が必要です。"
        config = _read_blob_json(CONFIG_BLOB, DEFAULT_CONFIG)
        depts = config.setdefault("departments", {})
        depts.setdefault(params.department, [])
        if params.staff_name in depts[params.department]:
            return f"{params.staff_name} は既に {params.department} に登録されています。"
        depts[params.department].append(params.staff_name)
        _write_blob_json(CONFIG_BLOB, config)
        return f"{params.staff_name} を {params.department} に追加しました。"

    if op == "rename_staff":
        if not params.department or not params.staff_name or not params.new_staff_name:
            return "エラー: department、staff_name、new_staff_name が必要です。"
        config = _read_blob_json(CONFIG_BLOB, DEFAULT_CONFIG)
        staff_list = config.get("departments", {}).get(params.department, [])
        if params.staff_name not in staff_list:
            return f"{params.staff_name} は {params.department} に見つかりません。"
        idx = staff_list.index(params.staff_name)
        staff_list[idx] = params.new_staff_name
        _write_blob_json(CONFIG_BLOB, config)

        # 既存シフトデータの名前も更新（直近3か月分）
        today = date.today()
        updated_months = []
        for delta_m in range(0, 3):
            target = date(today.year, today.month, 1) + timedelta(days=32 * delta_m)
            blob_name = _shifts_blob_name(target.year, target.month)
            shifts = _read_blob_json(blob_name)
            if shifts is None:
                continue
            changed = False
            for date_str, dept_map in shifts.items():
                if params.department in dept_map:
                    staff_map = dept_map[params.department]
                    if params.staff_name in staff_map:
                        staff_map[params.new_staff_name] = staff_map.pop(params.staff_name)
                        changed = True
            if changed:
                _write_blob_json(blob_name, shifts)
                updated_months.append(f"{target.year}-{target.month:02d}")

        msg = f"{params.department} の {params.staff_name} を {params.new_staff_name} に変更しました。"
        if updated_months:
            msg += f" シフトデータも更新しました（{', '.join(updated_months)}）。"
        return msg

    if op == "remove_staff":
        if not params.department or not params.staff_name:
            return "エラー: department と staff_name が必要です。"
        config = _read_blob_json(CONFIG_BLOB, DEFAULT_CONFIG)
        staff_list = config.get("departments", {}).get(params.department, [])
        if params.staff_name not in staff_list:
            return f"{params.staff_name} は {params.department} に見つかりません。"
        staff_list.remove(params.staff_name)
        _write_blob_json(CONFIG_BLOB, config)

        # 既存シフトから削除し最低人数割れをチェック
        today = date.today()
        warnings = []
        for delta_m in range(0, 3):
            target = date(today.year, today.month, 1) + timedelta(days=32 * delta_m)
            blob_name = _shifts_blob_name(target.year, target.month)
            shifts = _read_blob_json(blob_name)
            if shifts is None:
                continue
            for date_str, dept_map in shifts.items():
                if params.department in dept_map:
                    dept_map[params.department].pop(params.staff_name, None)
                    remaining = len(dept_map[params.department])
                    if remaining == 0:
                        warnings.append(f"{date_str} の {params.department} が0名になります")
            _write_blob_json(blob_name, shifts)

        msg = f"{params.staff_name} を {params.department} から削除しました。"
        if warnings:
            msg += f"\n⚠️ 最低1名ルール警告:\n" + "\n".join(f"  - {w}" for w in warnings)
            msg += "\n代替スタッフを配置してください。"
        return msg

    # =========================================================
    # シフト参照
    # =========================================================
    if op == "load_shifts":
        if not params.year or not params.month:
            today = date.today()
            y, m = today.year, today.month
        else:
            y, m = params.year, params.month
        blob_name = _shifts_blob_name(y, m)
        shifts = _read_blob_json(blob_name, {})
        return json.dumps(shifts, ensure_ascii=False, indent=2)

    if op == "get_personal_schedule":
        if not params.staff_name:
            return "エラー: staff_name が必要です。"
        today = date.today()
        end = today + timedelta(days=params.days)
        schedule = []

        # 対象期間をまたぐ月を全て走査
        cur = date(today.year, today.month, 1)
        while cur <= end:
            blob_name = _shifts_blob_name(cur.year, cur.month)
            shifts = _read_blob_json(blob_name, {})
            for date_str, dept_map in sorted(shifts.items()):
                d = date.fromisoformat(date_str)
                if d < today or d > end:
                    continue
                for dept, staff_map in dept_map.items():
                    if params.staff_name in staff_map:
                        for slot in staff_map[params.staff_name]:
                            schedule.append({
                                "date": date_str,
                                "department": dept,
                                "start": slot["start"],
                                "end": slot["end"],
                            })
            # 翌月へ
            if cur.month == 12:
                cur = date(cur.year + 1, 1, 1)
            else:
                cur = date(cur.year, cur.month + 1, 1)

        if not schedule:
            return f"{params.staff_name} の今後 {params.days} 日間の勤務予定はありません。"
        lines = [f"=== {params.staff_name} の勤務予定（今後{params.days}日間）==="]
        for s in schedule:
            lines.append(f"  {s['date']}（{_weekday_name(date.fromisoformat(s['date']))}）{s['department']} {s['start']}〜{s['end']}")
        return "\n".join(lines)

    # =========================================================
    # シフト生成・調整
    # =========================================================
    if op == "save_shifts":
        if not params.year or not params.month or not params.shift_data:
            return "エラー: year、month、shift_data が必要です。"
        blob_name = _shifts_blob_name(params.year, params.month)
        existing = _read_blob_json(blob_name, {})
        existing.update(params.shift_data)
        _write_blob_json(blob_name, existing)
        return f"{params.year}-{params.month:02d} のシフトを保存しました。"

    if op == "generate_initial_shifts":
        if not params.start_date or not params.end_date:
            today = date.today()
            start = today
            end = today + timedelta(days=30)
        else:
            start = date.fromisoformat(params.start_date)
            end = date.fromisoformat(params.end_date)

        config = _read_blob_json(CONFIG_BLOB, DEFAULT_CONFIG)

        # 月ごとに処理
        months_processed = set()
        generated_dates = []
        skipped_dates = []

        # 月累計時間キャッシュ（期間全体で共有）
        monthly_hours: dict[str, float] = {}

        # 対象月の既存データを読み込んで累計時間を初期化
        cur_m = date(start.year, start.month, 1)
        end_m = date(end.year, end.month, 1)
        while cur_m <= end_m:
            blob_name = _shifts_blob_name(cur_m.year, cur_m.month)
            existing = _read_blob_json(blob_name, {})
            hours = _compute_monthly_hours(existing)
            for staff, h in hours.items():
                monthly_hours[staff] = monthly_hours.get(staff, 0.0) + h
            months_processed.add((cur_m.year, cur_m.month))
            if cur_m.month == 12:
                cur_m = date(cur_m.year + 1, 1, 1)
            else:
                cur_m = date(cur_m.year, cur_m.month + 1, 1)

        # 月ごとにシフトデータをまとめて更新
        month_shifts: dict[tuple, dict] = {}
        for d in _date_range(start, end):
            if not _is_business_day(d):
                continue
            key = (d.year, d.month)
            blob_name = _shifts_blob_name(d.year, d.month)
            if key not in month_shifts:
                month_shifts[key] = _read_blob_json(blob_name, {})

            existing_shifts_for_month = month_shifts[key]
            if d.isoformat() in existing_shifts_for_month:
                skipped_dates.append(d.isoformat())
                continue

            day_shifts = _build_initial_shift_for_day(
                d, config, existing_shifts_for_month, monthly_hours
            )
            if day_shifts:
                existing_shifts_for_month[d.isoformat()] = day_shifts
                generated_dates.append(d.isoformat())

        # 保存
        for key, shifts_data in month_shifts.items():
            _write_blob_json(_shifts_blob_name(key[0], key[1]), shifts_data)

        lines = [f"初期シフト生成完了: {start} 〜 {end}"]
        lines.append(f"  生成: {len(generated_dates)} 日")
        lines.append(f"  スキップ（既存）: {len(skipped_dates)} 日")
        return "\n".join(lines)

    if op == "update_shift_slot":
        if not all([params.date_str, params.department, params.staff_name,
                    params.slot_start, params.slot_end, params.action]):
            return "エラー: date_str、department、staff_name、slot_start、slot_end、action が必要です。"
        d = date.fromisoformat(params.date_str)
        blob_name = _shifts_blob_name(d.year, d.month)
        shifts = _read_blob_json(blob_name, {})
        day = shifts.setdefault(params.date_str, {})
        dept = day.setdefault(params.department, {})

        if params.action == "add":
            h = _slot_hours(params.slot_start, params.slot_end)
            if h > MAX_SHIFT_HOURS:
                return f"エラー: スロット時間 {h}h が上限 {MAX_SHIFT_HOURS}h を超えています。"
            dept.setdefault(params.staff_name, []).append(
                {"start": params.slot_start, "end": params.slot_end}
            )
            msg = f"{params.date_str} {params.department} に {params.staff_name} ({params.slot_start}〜{params.slot_end}) を追加しました。"
        elif params.action == "remove":
            slot_list = dept.get(params.staff_name, [])
            new_list = [s for s in slot_list if not (s["start"] == params.slot_start and s["end"] == params.slot_end)]
            if len(new_list) == len(slot_list):
                return f"指定のスロットが見つかりません。"
            if new_list:
                dept[params.staff_name] = new_list
            else:
                dept.pop(params.staff_name, None)
            remaining = len(dept)
            warn = ""
            if remaining == 0:
                warn = f"\n⚠️ {params.date_str} の {params.department} が0名になりました。代替スタッフを配置してください。"
            msg = f"{params.date_str} {params.department} から {params.staff_name} のスロットを削除しました。{warn}"
        else:
            return f"エラー: action は 'add' または 'remove' を指定してください。"

        _write_blob_json(blob_name, shifts)
        return msg

    if op == "adjust_shift_demand":
        """
        特定の曜日・時間帯の人数を増減する。
        target_dates が指定された場合はその日付リストを使用する。
        delta > 0 なら追加、delta < 0 なら削除。
        """
        if not params.department or params.delta is None:
            return "エラー: department と delta が必要です。"

        config = _read_blob_json(CONFIG_BLOB, DEFAULT_CONFIG)
        staff_list = config.get("departments", {}).get(params.department, [])
        if not staff_list:
            return f"エラー: {params.department} にスタッフが登録されていません。"

        if params.target_dates:
            target_dates = [date.fromisoformat(ds) for ds in params.target_dates]
        elif params.weekday is not None:
            # 今後4週間の対象曜日を取得
            today = date.today()
            target_dates = [
                today + timedelta(days=i)
                for i in range(28)
                if (today + timedelta(days=i)).weekday() == params.weekday
            ]
        else:
            return "エラー: weekday または target_dates が必要です。"

        slot_start = params.time_start or "08:00"
        slot_end = params.time_end or "16:00"

        results = []
        # 月ごとに処理
        month_shifts: dict[tuple, dict] = {}
        for d in target_dates:
            if not _is_business_day(d):
                continue
            key = (d.year, d.month)
            if key not in month_shifts:
                month_shifts[key] = _read_blob_json(_shifts_blob_name(d.year, d.month), {})
            shifts = month_shifts[key]
            day = shifts.setdefault(d.isoformat(), {})
            dept_map = day.setdefault(params.department, {})

            if params.delta > 0:
                # 既に割り当てられていないスタッフから累計時間が少ない順に追加
                all_shifts_for_month = _compute_monthly_hours(shifts)
                assigned = set(dept_map.keys())
                candidates = sorted(
                    [s for s in staff_list if s not in assigned],
                    key=lambda s: all_shifts_for_month.get(s, 0.0)
                )
                added = 0
                for staff in candidates:
                    if added >= params.delta:
                        break
                    dept_map[staff] = [{"start": slot_start, "end": slot_end}]
                    added += 1
                results.append(f"  {d.isoformat()}: {added} 名追加")
            elif params.delta < 0:
                remove_count = abs(params.delta)
                # 累計時間が多い順に削除（最低1名は残す）
                assigned = list(dept_map.keys())
                if len(assigned) <= 1:
                    results.append(f"  {d.isoformat()}: 最低1名ルールにより削除不可")
                    continue
                all_shifts_for_month = _compute_monthly_hours(shifts)
                candidates = sorted(assigned, key=lambda s: all_shifts_for_month.get(s, 0.0), reverse=True)
                removed = 0
                for staff in candidates:
                    if removed >= remove_count:
                        break
                    if len(dept_map) <= 1:
                        break
                    slot_list = dept_map.get(staff, [])
                    new_slots = [s for s in slot_list if not (s["start"] == slot_start and s["end"] == slot_end)]
                    if len(new_slots) < len(slot_list):
                        if new_slots:
                            dept_map[staff] = new_slots
                        else:
                            del dept_map[staff]
                        removed += 1
                results.append(f"  {d.isoformat()}: {removed} 名削除")

        for key, shifts_data in month_shifts.items():
            _write_blob_json(_shifts_blob_name(key[0], key[1]), shifts_data)

        header = f"{params.department} の需要調整完了（delta={params.delta:+d}, {slot_start}〜{slot_end}）："
        return header + "\n" + "\n".join(results)

    # =========================================================
    # 休暇リクエスト
    # =========================================================
    if op == "submit_leave_request":
        if not all([params.staff_name, params.department, params.date_str]):
            return "エラー: staff_name、department、date_str が必要です。"
        d = date.fromisoformat(params.date_str)
        blob_name = _leave_requests_blob_name(d.year, d.month)
        requests = _read_blob_json(blob_name, [])
        new_req = {
            "id": str(uuid.uuid4()),
            "staff": params.staff_name,
            "department": params.department,
            "date": params.date_str,
            "reason": params.reason or "",
            "status": "pending",
        }
        requests.append(new_req)
        _write_blob_json(blob_name, requests)
        return (
            f"休暇リクエストを受付しました。\n"
            f"  ID: {new_req['id']}\n"
            f"  {params.staff_name}（{params.department}） {params.date_str}"
            + (f" 理由: {params.reason}" if params.reason else "")
        )

    if op == "list_leave_requests":
        today = date.today()
        all_requests = []
        for delta_m in range(0, 3):
            target = date(today.year, today.month, 1) + timedelta(days=32 * delta_m)
            blob_name = _leave_requests_blob_name(target.year, target.month)
            reqs = _read_blob_json(blob_name, [])
            pending = [r for r in reqs if r.get("status") == "pending"]
            all_requests.extend(pending)

        if not all_requests:
            return "未処理の休暇リクエストはありません。"
        lines = ["=== 未処理の休暇リクエスト ==="]
        for r in all_requests:
            lines.append(f"  [{r['id'][:8]}...] {r['staff']}（{r['department']}） {r['date']}" + (f" 理由: {r['reason']}" if r.get('reason') else ""))
        return "\n".join(lines)

    if op == "apply_leave_request":
        if not params.request_id:
            return "エラー: request_id が必要です。"
        today = date.today()
        found_req = None
        found_blob = None
        found_reqs = None

        for delta_m in range(0, 3):
            target = date(today.year, today.month, 1) + timedelta(days=32 * delta_m)
            blob_name = _leave_requests_blob_name(target.year, target.month)
            reqs = _read_blob_json(blob_name, [])
            for r in reqs:
                if r["id"] == params.request_id or r["id"].startswith(params.request_id):
                    found_req = r
                    found_blob = blob_name
                    found_reqs = reqs
                    break
            if found_req:
                break

        if not found_req:
            return f"リクエストID {params.request_id} が見つかりません。"

        d = date.fromisoformat(found_req["date"])
        dept = found_req["department"]
        staff = found_req["staff"]
        shifts_blob = _shifts_blob_name(d.year, d.month)
        shifts = _read_blob_json(shifts_blob, {})

        date_str = found_req["date"]
        day = shifts.get(date_str, {})
        dept_map = day.get(dept, {})

        # 対象スタッフを除去
        dept_map.pop(staff, None)

        # 最低1名チェック + 代替配置
        config = _read_blob_json(CONFIG_BLOB, DEFAULT_CONFIG)
        staff_list = config.get("departments", {}).get(dept, [])
        remaining = list(dept_map.keys())

        substituted = []
        if not remaining:
            # 代替スタッフを均等化で選択
            monthly_hours = _compute_monthly_hours(shifts)
            candidates = sorted(
                [s for s in staff_list if s != staff and s not in dept_map],
                key=lambda s: monthly_hours.get(s, 0.0)
            )
            if candidates:
                sub = candidates[0]
                # 元のスロットを引き継ぐ（なければデフォルト）
                original_slots = shifts.get(date_str, {}).get(dept, {}).get(staff, [
                    {"start": "08:00", "end": "16:00"}
                ])
                dept_map[sub] = original_slots
                substituted.append(sub)

        if date_str not in shifts:
            shifts[date_str] = {}
        shifts[date_str][dept] = dept_map
        _write_blob_json(shifts_blob, shifts)

        # リクエストステータスを approved に更新
        for r in found_reqs:
            if r["id"] == found_req["id"]:
                r["status"] = "approved"
        _write_blob_json(found_blob, found_reqs)

        msg = f"休暇を承認しました: {staff}（{dept}） {date_str}"
        if substituted:
            msg += f"\n  代替スタッフ: {', '.join(substituted)}"
        elif not remaining and not substituted:
            msg += f"\n⚠️ 代替スタッフが見つかりませんでした。手動で配置してください。"
        return msg

    # =========================================================
    # 初回デプロイ初期化
    # =========================================================
    if op == "initialize_if_needed":
        if _blob_exists(INITIALIZED_BLOB):
            marker = _read_blob_text(INITIALIZED_BLOB)
            return f"既に初期化済みです（{marker}）。スキップします。"

        # 設定が未存在なら初期設定を書き込む
        if not _blob_exists(CONFIG_BLOB):
            _write_blob_json(CONFIG_BLOB, DEFAULT_CONFIG)

        # today から 30 日分のシフトを生成
        today = date.today()
        end = today + timedelta(days=30)
        gen_params = ShiftManagerParams(
            operation="generate_initial_shifts",
            start_date=today.isoformat(),
            end_date=end.isoformat(),
        )
        result = await shift_manager(gen_params)

        # 初期化マーカーを書き込む
        now_jst = datetime.now(JST).isoformat()
        _write_blob_text(INITIALIZED_BLOB, now_jst)
        return f"初期化完了 ({now_jst})\n{result}"

    return f"エラー: 不明な operation '{op}' が指定されました。"


# ---------------------------------------------------------------------------
# ユーティリティ
# ---------------------------------------------------------------------------

def _weekday_name(d: date) -> str:
    names = ["月", "火", "水", "木", "金", "土", "日"]
    return names[d.weekday()]


def _read_blob_text(blob_name: str) -> str:
    try:
        return _get_blob_client(blob_name).download_blob().readall().decode("utf-8")
    except Exception:
        return ""
