"""Detect high-confidence encoding damage at new text entry points."""

import json
import re


_CORRUPT_CHAR = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff\ufffd]')
_QUESTION_RUN = re.compile(r'\?{3,}')
_CJK = re.compile(r'[\u3400-\u9fff\U00020000-\U000323af]')
_CJK_PUNCTUATION = '，。；：！？、（）【】《》“”‘’'
_UTF8_TRAIL_AS_LATIN = r'[\x80-\xbf€‚ƒ„…†‡ˆ‰Š‹ŒŽ‘’“”•–—˜™š›œžŸ]'
_UTF8_MOJIBAKE = re.compile(r'[ÃÂ]' + _UTF8_TRAIL_AS_LATIN + r'|[â-ï]' + _UTF8_TRAIL_AS_LATIN + r'{2}'
                            r'|[ð-ô]' + _UTF8_TRAIL_AS_LATIN + r'{3}|锟斤拷')


def text_damage(value):
    """Return an actionable diagnosis for recognizable damage, if present."""
    damaged = _CORRUPT_CHAR.search(value)
    if damaged:
        return f'encoding damage (U+{ord(damaged[0]):04X} at character {damaged.start() + 1})'
    for run in _QUESTION_RUN.finditer(value):
        left = value[value.rfind('\n', 0, run.start()) + 1:run.start()].strip()
        line_end = value.find('\n', run.end())
        right = value[run.end():line_end if line_end >= 0 else len(value)].strip()
        embedded = left and _CJK.search(right) and (_CJK.search(left[-1] + right[0])
                    or left[-1] in _CJK_PUNCTUATION or right[0] in _CJK_PUNCTUATION)
        if not (left or right) or len(run[0]) >= 5 or embedded:
            return f'possible shell-encoding loss ({run[0]!r} at character {run.start() + 1})'
    suspect = _UTF8_MOJIBAKE.search(value)
    if suspect:
        return f'probable misdecoded UTF-8 ({suspect[0]!r} at character {suspect.start() + 1})'
    return None


def validate_new_text(payload, *, label='payload'):
    """Reject damaged text with a field path. Use when accepting new text, not on replay."""
    issues = []

    def walk(value, path):
        if isinstance(value, str):
            issue = text_damage(value)
            if issue:
                issues.append(f'{path}: {issue}')
        elif isinstance(value, dict):
            for key, child in value.items():
                slot = f'{path}.{key}' if isinstance(key, str) and key.isidentifier() else (
                    f'{path}[{json.dumps(key, ensure_ascii=True)}]')
                walk(child, slot)
        elif isinstance(value, (list, tuple)):
            for index, child in enumerate(value):
                walk(child, f'{path}[{index}]')

    walk(payload, label)
    if issues:
        raise ValueError('\n'.join(issues) + '\nUse an explicitly UTF-8 file and check the original text.')
