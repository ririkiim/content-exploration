# Sentence-level helpers to drop near-duplicate wiki sentences for movies and TV.

import re


def grams(text):
    text = re.sub(r"[^가-힣a-z0-9]", "", text.casefold())
    return {text[i:i + 3] for i in range(max(0, len(text) - 2))}


def similarity(a, b):
    ga, gb = grams(a), grams(b)
    return len(ga & gb) / max(1, min(len(ga), len(gb)))


def sentences(text):
    # 원문 구간을 그대로 보존. 짧은 날짜 조각은 다음 문장과 묶는다.
    start = 0
    for match in re.finditer(r"[.!?。！？](?:[’”\"])?(?=\s|$)", text):
        end = match.end()
        if len(text[start:end].strip()) < 30:
            continue
        left = start + len(text[start:end]) - len(text[start:end].lstrip())
        yield left, end, text[left:end]
        start = end
    if text[start:].strip():
        left = start + len(text[start:]) - len(text[start:].lstrip())
        yield left, len(text.rstrip()), text[left:].rstrip()


