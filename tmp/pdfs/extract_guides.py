from pathlib import Path
from pypdf import PdfReader
sources = [r'C:\Users\kushw\Downloads\Seed Data Reference Guide.pdf', r'C:\Users\kushw\Downloads\Seed Data_ When and Why to Use It.pdf']
parts = []
for source in sources:
    reader = PdfReader(source)
    parts.append(f'{source} ({len(reader.pages)} pages)')
    for number, page in enumerate(reader.pages, 1):
        parts.append(f'--- PAGE {number} ---\n{page.extract_text() or ""}')
Path('tmp/pdfs/seed_guides.txt').write_text('\n'.join(parts), encoding='utf-8')
