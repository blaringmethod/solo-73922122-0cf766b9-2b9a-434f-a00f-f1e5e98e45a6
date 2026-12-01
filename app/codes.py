"""试灯轮次编码：缩短汉明 (7,4) 码。

思路
----
每路通道分配一个二进制码字，码字第 r 位为 1 表示该通道在第 r 轮点亮。
灯光师回填的“某灯在各轮亮/灭”序列，就是该灯所接通道的码字（可能含错）。

汉明 (7,4) 码任意两个码字的汉明距离 >= 3。对其做“缩短”（固定若干信息位
为 0 并删掉这些坐标）不会增大码距，因此：

* n = 2        -> 3 位重复码 {000, 111}（码距 3；缩短 3 次只剩 1 个码字，故取特例）
* n = 3,4      -> 缩短 2 次，码长 5，4 个码字
* n = 5..8     -> 缩短 1 次，码长 6，8 个码字

轮数最多 6，满足“最多 7 轮”的约束。

容错保证（至多一轮整份记录有误）
--------------------------------
设真实排列为 P*，错误轮集合为 B（|B| <= 1）。
* P* 与全部回填记录不一致的轮数恰好是 |B| <= 1，所以 P* 一定是候选。
* 任意其他排列 P 至少把一盏灯接到不同通道；两个通道码距 >= 3，即至少 3 轮
  的点亮集合不同，其中至多 |B| 轮落在错误轮上，故 P 至少有 3-|B| >= 2 轮
  与记录不一致，不可能成为候选（候选门槛：不一致轮数 <= 1）。

所以在至多一轮记错的前提下，推断结果永远唯一。
"""

from itertools import product

# 汉明 (7,4) 系统生成矩阵 G = [I4 | P]
_G = (
    (1, 0, 0, 0, 1, 1, 0),
    (0, 1, 0, 0, 1, 0, 1),
    (0, 0, 1, 0, 0, 1, 1),
    (0, 0, 0, 1, 1, 1, 1),
)


def _encode(message: tuple[int, ...]) -> tuple[int, ...]:
    return tuple(
        sum(message[i] * _G[i][j] for i in range(4)) % 2 for j in range(7)
    )


def build_codebook(n: int) -> list[tuple[int, ...]]:
    """为 n 路通道生成 n 个等长码字（码距 >= 3，长度 <= 7）。

    除 n=2 采用 3 位重复码 {000, 111} 外，其余均由汉明 (7,4) 缩短得到：
    缩短 s 次后码长 7-s、码字 2^(4-s)，码距保持 >= 3。

    轮数表：n=2 -> 3；n=3,4 -> 5；n=5..8 -> 6。
    """
    if not 2 <= n <= 8:
        raise ValueError("灯/通道数量 n 必须在 2..8 之间")

    if n == 2:
        codebook = [(0, 0, 0), (1, 1, 1)]
        verify_codebook(codebook)
        return codebook

    size = 1 << (n - 1).bit_length()       # >= n 的最小 2 的幂（size = 2^k）
    shorten = 4 - (size.bit_length() - 1)  # 缩短 4-k 次，码长 7-(4-k)=3+k

    shortened: list[tuple[int, ...]] = []
    for msg in product((0, 1), repeat=4):
        if any(msg[i] == 1 for i in range(shorten)):
            continue  # 被固定为 0 的信息位
        codeword = _encode(msg)
        shortened.append(codeword[shorten:])  # 丢掉固定坐标

    codebook = shortened[:n]
    verify_codebook(codebook)
    return codebook


def hamming_distance(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    return sum(x != y for x, y in zip(a, b))


def verify_codebook(codebook: list[tuple[int, ...]]) -> None:
    """启动期自检：码距必须 >= 3，码长必须 <= 7。"""
    if not codebook:
        raise ValueError("空码本")
    length = len(codebook[0])
    if length > 7:
        raise ValueError(f"码长 {length} 超过 7 轮上限")
    for cw in codebook:
        if len(cw) != length or set(cw) - {0, 1}:
            raise ValueError("非法码字")
    for i in range(len(codebook)):
        for j in range(i + 1, len(codebook)):
            if hamming_distance(codebook[i], codebook[j]) < 3:
                raise ValueError("码本最小码距不足 3，无法容忍一轮误记")
