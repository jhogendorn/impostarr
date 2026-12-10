from __future__ import annotations

from impostarr.llm import sample_blocks


def test_under_budget_returns_everything_in_one_block():
    items = [str(i) for i in range(10)]
    assert sample_blocks(items, 10) == [items]
    assert sample_blocks(items, 600) == [items]


def test_over_budget_is_four_ordered_blocks_covering_start_and_end():
    items = list(range(1000))
    blocks = sample_blocks(items, 400)
    assert len(blocks) == 4
    assert all(len(b) == 100 for b in blocks)
    assert sum(len(b) for b in blocks) == 400
    assert blocks[0][0] == 0 and blocks[-1][-1] == 999
    flat = [x for b in blocks for x in b]
    assert flat == sorted(set(flat))  # in order, no overlap
    assert all(b == list(range(b[0], b[0] + 100)) for b in blocks)  # contiguous
    gaps = [blocks[i + 1][0] - blocks[i][-1] for i in range(3)]
    assert max(gaps) - min(gaps) <= 1  # evenly spaced


def test_just_over_budget_still_samples_without_overlap():
    blocks = sample_blocks(list(range(41)), 40)
    assert len(blocks) == 4 and sum(len(b) for b in blocks) == 40
    flat = [x for b in blocks for x in b]
    assert flat == sorted(set(flat)) and flat[0] == 0 and flat[-1] == 40
