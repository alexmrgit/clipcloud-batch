from pathlib import Path

from clipcloud_batch.journal import Row
from clipcloud_batch.output import base_name, file_paths, rephrase_hint, safe_name
from clipcloud_batch.table import build_jobs, guess_mapping, read_table

STYLES = ["HD-HQ", "lowquality", "anime"]


def test_csv_with_synonyms(tmp_path):
    f = tmp_path / "p.csv"
    f.write_text("Description,Style Name,Images,Negative Prompt,File\n"
                 "a red fox,anime,2,text,fox\n"
                 "a castle,,,,\n", "utf-8")
    t = read_table(f)
    m = guess_mapping(t.headers)
    assert m == {"prompt": "Description", "style": "Style Name", "count": "Images", "negative": "Negative Prompt",
                 "name": "File"}
    jobs = build_jobs(t, m, "HD-HQ", STYLES)
    assert (jobs[0].row, jobs[0].prompt, jobs[0].style, jobs[0].count, jobs[0].negative, jobs[0].name) == \
           (2, "a red fox", "anime", 2, "text", "fox")
    assert (jobs[1].style, jobs[1].count, jobs[1].error) == ("HD-HQ", 1, None)


def test_semicolon_csv_and_style_case(tmp_path):
    f = tmp_path / "p.csv"
    f.write_text("prompt;style\nсобака в шляпе;ANIME\n", "utf-8")
    jobs = build_jobs(read_table(f), guess_mapping(["prompt", "style"]), "HD-HQ", STYLES)
    assert jobs[0].prompt == "собака в шляпе" and jobs[0].style == "anime"


def test_cp1251_csv(tmp_path):
    f = tmp_path / "p.csv"
    f.write_bytes("prompt\nкот на крыше\n".encode("cp1251"))
    assert read_table(f).rows == [["кот на крыше"]]


def test_txt_and_headerless(tmp_path):
    f = tmp_path / "p.txt"
    f.write_text("# my prompts\na fox\n\na castle\n", "utf-8")
    t = read_table(f)
    assert t.rows == [["a fox"], ["a castle"]]
    jobs = build_jobs(t, guess_mapping(t.headers), "HD-HQ")
    assert [j.row for j in jobs] == [2, 4]      # line numbers in the file
    g = tmp_path / "p.csv"
    g.write_text("a fox,anime\na castle,HD-HQ\n", "utf-8")
    t = read_table(g)                         # no header: whole lines, with a note
    assert t.rows == [["a fox,anime"], ["a castle,HD-HQ"]] and "No header row" in t.note
    t = read_table(g, header="no")            # the person says: columns, no header
    assert t.headers == ["column 1", "column 2"] and t.rows[0] == ["a fox", "anime"]


def test_xlsx(tmp_path):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Prompt", "Count"])
    ws.append(["a fox", 3])
    ws.append([None, None])
    ws.append(["a castle", 1.0])
    f = tmp_path / "p.xlsx"
    wb.save(f)
    t = read_table(f)
    jobs = build_jobs(t, guess_mapping(t.headers), "HD-HQ", STYLES)
    assert [(j.prompt, j.count) for j in jobs] == [("a fox", 3), ("a castle", 1)]


def test_bad_rows_are_marked():
    from clipcloud_batch.table import Table
    t = Table(["prompt", "style", "count"], [["", "", ""], ["x", "nope", ""], ["y", "", "11"], ["z", "", "1.5"]])
    jobs = build_jobs(t, guess_mapping(t.headers), "HD-HQ", STYLES)
    assert [j.error for j in jobs] == ["no prompt", "unknown style 'nope'", "count must be 1 to 10",
                                       "count '1.5' is not a whole number"]


def test_names_are_safe(tmp_path):
    assert safe_name("../../etc/passwd") == "etc/passwd"
    assert safe_name("C:\\x\\y.png") == "C/x/y"
    r = Row(7, "A Red Fox!", "HD-HQ")
    assert base_name(r, "{row:04d}-{prompt}") == "0007-a-red-fox"
    assert base_name(r, "{style}/{row}") == "HD-HQ/7"
    p = file_paths(tmp_path, r, 2, "png", "{row}", taken={"7-1.png"})
    assert [x.name for x in p] == ["7-r7-1.png", "7-r7-2.png"]


def test_rephrase_hint():
    assert "blood" in rephrase_hint("a knight covered in blood")
    assert "Rewrite" in rephrase_hint("a calm lake")
