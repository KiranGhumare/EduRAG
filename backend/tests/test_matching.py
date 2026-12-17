from types import SimpleNamespace

from app.services.chat_service import find_referenced_material


def mats(*names):
    return [SimpleNamespace(id=i, filename=n) for i, n in enumerate(names)]


def test_generic_filename_words_do_not_match():
    # The old substring match picked lecture_notes.pdf for any message containing "notes"
    materials = mats("lecture_notes.pdf", "syllabus.pdf")
    assert find_referenced_material("Can you summarize my notes on recursion?", materials) is None


def test_no_substring_matches_inside_words():
    # "art" used to match inside "start"
    assert find_referenced_material("where do I start?", mats("art_history.pdf")) is None


def test_numbered_reference_selects_the_right_file():
    materials = mats("lecture5_bitmap_indexes.pdf", "lecture6_btrees.pdf")
    picked = find_referenced_material("generate 5 hard MCQs from lecture 5", materials)
    assert picked.filename == "lecture5_bitmap_indexes.pdf"


def test_abbreviations_and_leading_zeros():
    materials = mats("Lec05-Transactions.pdf", "Lec06-Recovery.pdf")
    assert find_referenced_material("quiz me on lecture 5", materials).filename == "Lec05-Transactions.pdf"


def test_full_filename_mention():
    materials = mats("bitmap_indexes.pdf", "btree_indexes.pdf")
    assert find_referenced_material("questions from bitmap_indexes please",
                                    materials).filename == "bitmap_indexes.pdf"


def test_single_topic_word_is_not_enough():
    # One shared topic word shouldn't restrict retrieval to one file
    assert find_referenced_material("explain recursion", mats("recursion.pdf", "graphs.pdf")) is None


def test_ambiguous_tie_returns_none():
    materials = mats("week3_sql_joins_part_a.pdf", "week3_sql_joins_part_b.pdf")
    assert find_referenced_material("go over week 3 sql joins", materials) is None


def test_exact_name_beats_a_near_duplicate():
    materials = mats("week3_sql_joins.pdf", "week3_sql_joins_v2.pdf")
    picked = find_referenced_material("go over week 3 sql joins", materials)
    assert picked.filename == "week3_sql_joins.pdf"
