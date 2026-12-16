"""Pure ranking metrics shared by the component evaluation and offline rescoring."""


def _groups(sample):
    groups = sample.get("expect_sections_all")
    if groups:
        return [g if isinstance(g, list) else [g] for g in groups]
    return [sample["expect_section"]]


def _ranks_per_group(hits, sample):
    return [next((i for i, h in enumerate(hits, 1)
                  if any(w in (h.get("section_path") or "") for w in group)), 0)
            for group in _groups(sample)]


def _recall_at(ranks, k):
    return sum(0 < r <= k for r in ranks) / len(ranks) if ranks else 0.0


def _rr(ranks):
    return sum(1 / r for r in ranks if r) / len(ranks) if ranks else 0.0
