"""Explicit credit-free lexical retrieval; not equivalent to embedding search."""
from pathlib import Path
import re
from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter


class LocalDocs:
    def __init__(self, directory=None):
        directory = directory or Path(__file__).resolve().parents[2] / 'docs/clusters'
        documents = [Document(page_content=p.read_text(), metadata={'source': str(p), 'filename': p.name})
                     for p in sorted(Path(directory).glob('*.md'))]
        if not documents:
            raise ValueError('No cluster documentation found')
        splitter = RecursiveCharacterTextSplitter(chunk_size=1000, chunk_overlap=200)
        self.docs = [(d, set(re.findall(r'\w+', d.page_content.lower()))) for d in splitter.split_documents(documents)]

    def similarity_search(self, query, k=3):
        if type(k) is not int or not 1 <= k <= 20:
            raise ValueError('k must be an integer in 1..20')
        terms = set(re.findall(r'\w+', query.lower()))
        ranked = sorted(self.docs, key=lambda pair: len(terms & pair[1]), reverse=True)
        return [document for document, _ in ranked[:k]]
