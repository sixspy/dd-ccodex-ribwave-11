"""切口 11：组序超窗禁覆盖窗内正式（甲路径，全台单选）。

正文落在主链路里：

- 组序字节：UECP 帧头 sqc，经 GroupCodec 接到 RdsGroup.seq_no。
- 接收窗：domain.seq_window.SequenceWindow 按 (PI, 编码车道) 判模 256 滑窗。
- 高水位台账：repos.seq_window_repo.SeqWindowRepo（seq_window 表）。
- 闸门：usecases/submit_reel.py 推进时当场判窗，超窗组无状态丢弃，
  不进正式播出册、不进废组匣，窗内正式行冻结零改写。
- 并发：DeskConnection(immediate=True) 的 BEGIN IMMEDIATE 写锁串行化，
  两路超窗冲刷同被挡，杜绝争用双覆。
"""

CUT_ID = 11
TITLE = "组序超窗禁覆盖窗内正式"
SYMPTOM = "组序超窗覆盖窗内正式记录"
POLICY = "A"  # 甲路径：超窗当场无状态丢弃；发射台拍板后不与乙路径混用。


def wired() -> bool:
    return True
