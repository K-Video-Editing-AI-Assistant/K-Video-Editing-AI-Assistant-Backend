"""자막 키워드의 표기 정규화와 단독 강조 제외 표현."""

_KEYWORD_PUNCTUATION = "!?.,~…\"'“”‘’()[]{}:;，。！？"
KEYWORD_STOPWORDS = frozenset({
    "이", "그", "저", "가", "은", "는", "을", "를", "에", "의", "도", "및",
    "반면", "그리고", "하지만", "그러나", "따라서", "또한", "다만", "즉", "또",
})


def normalize_keyword_word(word: str) -> str:
    return word.strip(_KEYWORD_PUNCTUATION).casefold()

# Only accept known particles after a keyword, rather than arbitrary suffixes.
KEYWORD_PARTICLES = frozenset("이 가 은 는 을 를 에 에서 에게 의 도 만 와 과 로 으로 까지 부터 에서는 에는 이나 나".split())


def keyword_prefix_length(word: str, keyword: str) -> int:
    token = normalize_keyword_word(word)
    if token in KEYWORD_STOPWORDS or not (
        token == keyword or (
            len(keyword) >= 2 and "가" <= keyword[-1] <= "힣"
            and token.startswith(keyword) and token[len(keyword):] in KEYWORD_PARTICLES
        )
    ):
        return 0
    return len(keyword)


def matching_keyword_tokens(words: list[str], start: int, keyword: tuple[str, ...]) -> tuple[int, ...]:
    if start + len(keyword) > len(words):
        return ()
    lengths = tuple(keyword_prefix_length(words[start + offset], token) for offset, token in enumerate(keyword))
    return lengths if all(lengths) else ()
