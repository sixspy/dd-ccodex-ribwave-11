"""推进一条带轴。

三条收口，全台单选甲路径，不与乙路径混用：

- 预览不可播：照旧进废组匣（载荷留退票）。
- 可播且组序在解码接收窗内：写正式播出册，并在同一笔事务推进该流高水位。
- 可播但组序滑出窗外（陈年迟到）：甲路径当场无状态丢弃——不进正式播出册、
  不进废组匣（废组匣不留载荷副本），只在入台带轴留 blocked 台账，
  窗内正在播出的正式行原样冻结、零改写，高水位不被废组推进。

整个推进在 BEGIN IMMEDIATE 写事务里串行，两路并发超窗冲刷都只能被挡，
不会出现两路同写覆盖窗内记录。
"""

from __future__ import annotations

from ribwave.config import Settings, isoformat, utc_now
from ribwave.domain.models import Reason
from ribwave.domain.seq_window import REASON_CODE, SequenceWindow
from ribwave.repos.air_repo import AirRepo
from ribwave.repos.base import DeskConnection
from ribwave.repos.reel_repo import ReelRepo
from ribwave.repos.scrap_repo import ScrapRepo
from ribwave.repos.seq_window_repo import SeqWindowRepo
from ribwave.repos.staff_repo import StaffRepo
from ribwave.usecases.faults import DeskFault
from ribwave.usecases.preview_group import PreviewGroup

LANES = {
    "主值": "主编码",
    "备值": "备编码",
    "夜班": "监听编码",
}

VERDICT_AIRED = "aired"
VERDICT_SCRAPPED = "scrapped"
VERDICT_BLOCKED = "blocked"


class SubmitReel:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.preview = PreviewGroup(settings)
        self.reels = ReelRepo()
        self.air = AirRepo()
        self.scrap = ScrapRepo()
        self.staff = StaffRepo()
        self.seq_windows = SeqWindowRepo()
        self.window = SequenceWindow()

    def push(self, badge: str, reel_no: str, hex_body: str, note: str = "", when: str | None = None) -> dict:
        cleaned_no = (reel_no or "").strip()
        if not cleaned_no:
            raise DeskFault(400, "带号是空的")
        if len(cleaned_no) > 40:
            raise DeskFault(400, "带号太长")
        moment = when or isoformat(utc_now())
        remark = (note or "").strip()[:200]
        # 立即写锁：读高水位、判窗、入册、推进水位在同一串行事务内完成。
        with DeskConnection(self.settings.db_path, immediate=True) as con:
            view = self.preview.run(con, hex_body)
            person = self.staff.get_by_badge(con, badge)
            lane = LANES.get(str(person["desk"]), "未排班") if person else "未排班"
            segment_addr, segment_text = _segment(view)

            window_verdict = None
            if view["airable"] and view.get("seq_no") is not None:
                high = self.seq_windows.high_water(con, view["pi_hex"], lane)
                window_verdict = self.window.judge(int(view["seq_no"]), high)
                if not window_verdict.inside:
                    reason = Reason(window_verdict.reason_code, window_verdict.reason_text)
                    view["airable"] = False
                    view["reasons"] = list(view.get("reasons") or []) + [reason.as_dict()]

            out_of_window = window_verdict is not None and not window_verdict.inside
            verdict = VERDICT_AIRED if view["airable"] else (
                VERDICT_BLOCKED if out_of_window else VERDICT_SCRAPPED
            )
            reel = self.reels.insert(
                con,
                reel_no=cleaned_no,
                hex_body=str(view.get("normalized") or ""),
                note=remark,
                badge=badge,
                received_at=moment,
                verdict=verdict,
                pi_hex=str(view.get("pi_hex") or ""),
                group_label=str(view.get("group_code") or ""),
                ps_text=segment_text,
            )
            aired = None
            piled = None
            blocked = None
            if view["airable"]:
                slot = self.air.place(
                    con,
                    {
                        "reel_id": reel["id"],
                        "pi_hex": view["pi_hex"],
                        "group_code": view["group_code"],
                        "group_type": int(view["group_type"]),
                        "version": view["version"],
                        "pty": int(view["pty"]),
                        "pty_name": view["pty_name"],
                        "tp": int(view["tp"] or 0),
                        "ta": -1 if view["ta"] is None else int(view["ta"]),
                        "music": -1 if view["music"] is None else int(view["music"]),
                        "segment_addr": segment_addr,
                        "segment_text": segment_text,
                        "af_codes": ",".join(str(item["code"]) for item in view["af"]),
                        "af_text": " / ".join(str(item["label"]) for item in view["af"]),
                        "encoder_lane": lane,
                        "crc_mode": view["crc_mode"],
                        "aired_at": moment,
                    },
                )
                # 只有窗内正式入册才推进高水位；超窗废组走不到这里。
                if window_verdict is not None and window_verdict.next_high is not None:
                    self.seq_windows.advance(
                        con,
                        view["pi_hex"],
                        lane,
                        int(window_verdict.next_high),
                        moment,
                    )
                aired = slot.as_dict()
            elif out_of_window:
                # 甲路径：无状态丢弃。废组匣不留载荷副本，播出册零改写。
                blocked = {
                    "reel_id": int(reel["id"]),
                    "reel_no": cleaned_no,
                    "reason_code": REASON_CODE,
                    "reason_text": window_verdict.reason_text,
                    "pi_hex": str(view.get("pi_hex") or ""),
                    "seq_no": int(view["seq_no"]),
                    "high_seq": window_verdict.high,
                    "blocked_at": moment,
                }
            else:
                reasons = view["reasons"] or [{"code": "REJECT", "text": "不能进槽"}]
                ticket = self.scrap.pile(
                    con,
                    reel_id=int(reel["id"]),
                    reason_code=str(reasons[0]["code"]),
                    reason_text="；".join(str(item["text"]) for item in reasons),
                    pi_hex=str(view.get("pi_hex") or ""),
                    hex_body=str(view.get("normalized") or ""),
                    piled_at=moment,
                )
                piled = ticket.as_dict()
                piled["reel_no"] = cleaned_no
        return {
            "reel": reel,
            "on_air": aired,
            "scrap": piled,
            "blocked": blocked,
            "preview": view,
        }


def _segment(view: dict) -> tuple[int, str]:
    if view.get("ps_address") is not None and view.get("ps_pair"):
        return int(view["ps_address"]), str(view["ps_pair"])
    radio = view.get("radiotext") or None
    if radio and radio.get("clean") and radio.get("text"):
        return int(radio["address"]), str(radio["text"])
    clock = view.get("clock") or None
    if clock and clock.get("ok") and clock.get("iso"):
        return 0, str(clock["iso"])
    if view.get("ps_pair"):
        return int(view.get("ps_address") or 0), str(view["ps_pair"])
    return 0, ""
