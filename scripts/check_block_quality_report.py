"""Cross-check paired downloads produced by .e2e/quality.js. No Office dependency."""
import sys
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1] / 'docs/planning' / (
    'block-score' if '--score-report' in sys.argv else 'block-advanced' if '--advanced' in sys.argv else 'block-quality')
W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'


def check(name, count, figures):
    lines = (ROOT / f'{name}.txt').read_text(encoding='utf-8-sig').splitlines()
    with ZipFile(ROOT / f'{name}.docx') as file:
        doc = ElementTree.fromstring(file.read('word/document.xml'))
        assert file.testzip() is None
        assert len(list(doc.iter(W + 'tbl'))) == count
        assert len(list(doc.iter(W + 'drawing'))) == figures
        page = doc.find('.//' + W + 'pgSz')
        assert int(page.get(W+'w')) < int(page.get(W+'h'))
    text = ''.join(t.text or '' for t in doc.iter(W + 't'))
    assert 'token' not in text and 'candidate' not in text
    for line in lines:
        if line.startswith(('分段位置', '剖面 x', '上 (', '下 (', '左 (', '右 (')):
            continue
        if line and line[0].isdigit() and '\t' in line:
            continue
        for cell in line.split('\t'):
            assert cell in text, (name, cell)
    print(name, count, 'tables and', figures, 'figures verified')


if __name__ == '__main__':
    check('preview', 1, 4)
    check('formal', 5, 6)
    check('failed', 5, 6)
    check('undo', 5, 6)
    undo = (ROOT / 'undo.txt').read_text(encoding='utf-8-sig').splitlines()
    formal = (ROOT / 'formal.txt').read_text(encoding='utf-8-sig').splitlines()
    assert '已撤销' in undo[1] and formal[4] == undo[4]
    assert sum('已写入 ·' in line for line in formal) == 5
    assert '提交失败' in (ROOT / 'failed.txt').read_text(encoding='utf-8-sig')