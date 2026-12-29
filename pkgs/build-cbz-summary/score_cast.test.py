"""Tests for score_cast.py. Invented chapters only; nothing here is a real book.

Run:
  python3 -I pkgs/build-cbz-summary/score_cast.test.py
"""
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import score_cast  # noqa: E402


def write(folder, rel, summary):
    path = os.path.join(folder, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(summary, f)


def chapter(name, sid=None, quote="I brought the tea"):
    person = {"name": name}
    if sid:
        person["series_id"] = sid
    return {"cast": {"C1": person}, "raw_cast": {"C1": dict(person)},
            "pages": [{"page": "001", "panels": [{"dialogue": [
                {"speaker": name, "speaker_id": "C1", "text": quote}]}]}]}


def test_merge_split_and_partial(tmp):
    expected = os.path.join(tmp, "expected.json")
    library = os.path.join(tmp, "library")
    # Hana and Rin were given the same series ID: a wrong merge, not a correct link.
    write(library, "Paper/.screenplay/c01.json", chapter("Hana", "S1", "I brought the tea"))
    write(library, "Paper/.screenplay/c02.json", chapter("Rin", "S1", "I brought the tea"))
    # Nao is one person split across two IDs: a missed link, not a wrong merge.
    write(library, "Paper/.screenplay/c03.json", chapter("Nao", "S2", "good morning"))
    write(library, "Paper/.screenplay/c04.json", chapter("Nao", "S3", "good morning"))
    # Emi is linked in two chapters and missing from the third: partial.
    write(library, "Paper/.screenplay/c05.json", chapter("Emi", "S4", "see you"))
    write(library, "Paper/.screenplay/c06.json", chapter("Emi", "S4", "see you"))
    write(library, "Paper/.screenplay/c07.json", chapter("Emi", None, "see you"))
    # The same file name in another folder must not replace Paper's chapter.
    write(library, "Other/.screenplay/c01.json", chapter("Ken", "S9", "different line"))
    with open(expected, "w") as f:
        json.dump({
            "chapters": {
                "Paper/.screenplay/c01.json": {"quotes": [{"quote": "I brought the tea", "name": "Hana"}]},
                "Other/.screenplay/c01.json": {"C1": "Ken"},
            },
            "links": [
                ["Hana", "Paper/.screenplay/c01.json:C1", "Paper/.screenplay/c02.json:C1"],
                ["Rin", "Paper/.screenplay/c02.json:C1"],
                ["Nao", "Paper/.screenplay/c03.json:C1", "Paper/.screenplay/c04.json:C1"],
                ["Emi", "Paper/.screenplay/c05.json:C1", "Paper/.screenplay/c06.json:C1",
                 "Paper/.screenplay/c07.json:C1"],
            ],
        }, f)
    rows, links = score_cast.score(library, expected)
    assert any(row[-1] == "correct" and row[2] == "Hana" for row in rows), rows
    assert any(row[-1] == "correct" and row[2] == "Ken" for row in rows), rows
    kinds = {person: kind for person, _members, kind in links}
    assert kinds["Hana"] == "wrong_merge", kinds
    assert kinds["Nao"] == "missed", kinds
    assert kinds["Emi"] == "partial", kinds
    # The same display name in another book must not replace this link.
    write(library, "Other/.screenplay/c02.json", chapter("Hana", "S8", "other hana"))
    with open(expected) as f:
        expected_doc = json.load(f)
    expected_doc["links"].append(
        ["Hana", "Other/.screenplay/c02.json:\"other hana\""])
    with open(expected, "w") as f:
        json.dump(expected_doc, f)
    rows, links = score_cast.score(library, expected)
    kinds = [kind for person, _members, kind in links if person == "Hana"]
    assert "wrong_merge" in kinds and "correct" in kinds, links
    # A removed name must not keep scoring as the old stored name.
    write(library, "Paper/.screenplay/c08.json", chapter("Gone", None, "nobody said this"))
    copy_names = score_cast.rerun(library)
    try:
        with open(os.path.join(copy_names, "Paper/.screenplay/c08.json")) as f:
            cleared = json.load(f)
        assert cleared["cast"]["C1"].get("name") in (None, ""), cleared["cast"]
    finally:
        shutil.rmtree(copy_names)
    before = os.path.getmtime(os.path.join(library, "Paper/.screenplay/c01.json"))
    copy = score_cast.rerun(library)
    try:
        assert not copy.startswith(library)
        assert os.path.getmtime(os.path.join(library, "Paper/.screenplay/c01.json")) == before
    finally:
        shutil.rmtree(copy)


def main():
    tmp = tempfile.mkdtemp(prefix="score-cast-test-")
    try:
        test_merge_split_and_partial(tmp)
    finally:
        shutil.rmtree(tmp)
    print("ok")


if __name__ == "__main__":
    main()
