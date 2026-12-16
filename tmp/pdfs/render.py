import pypdfium2 as pdfium
sources = [(r'C:\Users\kushw\Downloads\Local Desktop Assistant Milestone & Seed Data Guide.pdf', [3], 'guide'), (r'C:\Users\kushw\Downloads\Local Desktop Assistant Backend and Agent Layer.pdf', [9, 10], 'backend')]
for path, pages, prefix in sources:
    pdf = pdfium.PdfDocument(path)
    for index in pages:
        page = pdf[index]
        image = page.render(scale=1.2).to_pil()
        image.save(f'tmp/pdfs/{prefix}-page-{index+1}.png')
