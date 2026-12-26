"""統計の表の数値の書式(core/09_statistics.md §4.1)。

数字は常に3桁以内に収め、超えるぶんは単位を繰り上げて表す。列幅を広げずに桁を読めるようにするため。
"""

from core.ui.model import fmt_bytes, fmt_num, fmt_pct


def digits(text: str) -> int:
    """表示のうち、数字と小数点の桁数(単位と空白を除く)。"""
    return sum(1 for ch in text if ch.isdigit())


def test_counts_stay_plain_integers_below_one_thousand():
    assert fmt_num(0) == "0"
    assert fmt_num(92) == "92"
    assert fmt_num(999) == "999"


def test_counts_switch_units_instead_of_growing_past_three_digits():
    assert fmt_num(1_000) == "1.0k"
    assert fmt_num(12_345) == "12.3k"
    assert fmt_num(123_456) == "123k"
    assert fmt_num(1_234_567) == "1.2M"
    assert fmt_num(1_234_567_890) == "1.2G"
    assert fmt_num(10 ** 13) == "10.0T"


def test_counts_carry_to_the_next_unit_when_rounding_would_make_four_digits():
    assert fmt_num(999_500) == "1.0M"            # 999.5k を丸めると 1000k になるため
    assert fmt_num(999_999) == "1.0M"
    assert fmt_num(999_499) == "999k"


def test_memory_switches_between_b_kb_mb_gb():
    assert fmt_bytes(0) == "0 B"
    assert fmt_bytes(512) == "512 B"
    assert fmt_bytes(1024) == "1.0 KB"
    assert fmt_bytes(191 * 1024 ** 2) == "191 MB"
    assert fmt_bytes(16 * 1024 ** 3) == "16.0 GB"


def test_cpu_is_one_decimal_and_never_reaches_three_digits():
    assert fmt_pct(0) == "0.0%"
    assert fmt_pct(23.05) == "23.1%"
    assert fmt_pct(99.94) == "99.9%"
    assert fmt_pct(100.0) == "99.9%"             # 100% は 99.9% として出す(§4.1)


def test_no_display_ever_uses_more_than_three_digits():
    for n in (0, 1, 999, 1000, 99_999, 999_999, 12_345_678, 9_876_543_210):
        assert digits(fmt_num(n)) <= 3, fmt_num(n)
        assert digits(fmt_bytes(n)) <= 3, fmt_bytes(n)
    for v in (0.0, 9.99, 55.55, 99.99, 100.0):
        assert digits(fmt_pct(v)) <= 3, fmt_pct(v)
