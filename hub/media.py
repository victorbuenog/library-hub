"""Conservative, presentation-only media grouping; never infer from titles."""

MEDIA_TYPES = {
    'books': 'Books',
    'audio': 'CDs & audio',
    'video': 'Movies & video',
    'other': 'Other',
}

# Exact normalized aliases only. Unknown formats remain visible under All/Other.
_ALIASES = {
    'books': frozenset({'BK', 'BOOK', 'BOOKS', 'PAPERBACK', 'HARDCOVER', 'LARGEPRINT',
                        'LARGEPRINTBOOK', 'GRAPHICNOVEL', 'ONORDERBOOK',
                        "CHILDREN'SBOARDBOOK"}),
    'audio': frozenset({'CD', 'MUSICCD', 'AUDIOCD', 'CDAUDIO', 'AUDIOBOOK',
                        'AUDIOBOOKCD', 'AUDIOBOOKONCD', 'BOOKONCD', 'AB', 'MP3CD'}),
    'video': frozenset({'DVD', 'BLURAY', 'BLURAYDISC', 'VIDEO', 'VIDEODISC', 'VHS',
                        'VIDEOCASSETTE', 'NONSTANDARDVIDEO'}),
}


def is_explicit_audiobook(format: str | None) -> bool:
    """Match unambiguous audiobook labels, not generic audio or abbreviations."""
    if not isinstance(format, str):
        return False
    code = format.strip().upper().replace('_', '').replace('-', '').replace(' ', '')
    return code in {'AUDIOBOOK', 'AUDIOBOOKCD', 'AUDIOBOOKONCD', 'BOOKONCD'}


def media_category(format: str | None) -> str:
    """Return a display category without changing stored/provider format data."""
    if not isinstance(format, str):
        return 'other'
    code = format.strip().upper().replace('_', '').replace('-', '').replace(' ', '')
    for category, aliases in _ALIASES.items():
        if code in aliases:
            return category
    return 'other'
