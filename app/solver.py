"""排列推断：在“至多一轮整份记录有误”的模型下枚举候选接法。"""

from itertools import permutations

# 候选门槛：排列与回填记录不一致的轮数不得超过该值
MAX_BAD_ROUNDS = 1


def infer_candidates(lights: list, channels: list, codewords: dict,
                     recorded: list[tuple[int, frozenset]]) -> list[dict]:
    """枚举所有与记录至多 1 轮不一致的一一映射。

    parameters
    ----------
    lights: 灯号列表（保持顺序）。
    channels: 通道号列表（保持顺序）。
    codewords: {通道号: 二进制码字 tuple}。
    recorded: 已回填轮次 [(0 起轮号, 该轮亮起灯号的 frozenset), ...]。

    returns
    -------
    候选映射列表，每项为 {灯号: 通道号}；空列表表示记录互相矛盾。
    """
    candidates: list[dict] = []
    for perm in permutations(channels):
        mapping = dict(zip(lights, perm))
        bad_rounds = 0
        for round_index, observed in recorded:
            predicted = frozenset(
                light
                for light in lights
                if codewords[mapping[light]][round_index] == 1
            )
            if predicted != observed:
                bad_rounds += 1
                if bad_rounds > MAX_BAD_ROUNDS:
                    break
        if bad_rounds <= MAX_BAD_ROUNDS:
            candidates.append(mapping)
    return candidates


def mismatching_rounds(mapping: dict, codewords: dict, lights: list,
                       recorded: list[tuple[int, frozenset]]) -> list[int]:
    """给定映射，列出它与记录不一致的轮号（0 起），便于解释结果。"""
    bad = []
    for round_index, observed in recorded:
        predicted = frozenset(
            light
            for light in lights
            if codewords[mapping[light]][round_index] == 1
        )
        if predicted != observed:
            bad.append(round_index)
    return bad
