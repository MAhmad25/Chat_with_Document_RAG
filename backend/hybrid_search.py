import os
from uuid import uuid4
import time
from pathlib import Path
from pinecone import Pinecone, ServerlessSpec
from dotenv import load_dotenv
from pinecone_text.sparse import BM25Encoder
from langchain_core.documents import Document
load_dotenv()


class HybridSearch:

    def __init__(self, embedding_model):

        self.embedding_model = embedding_model

        self.pc = Pinecone(
            api_key=os.getenv("PINECONE_API_KEY")
        )

        self.index_name = "pdf-hybrid-search"

        dimension = len(
            self.embedding_model.embed_query("test")
        )

        # Create index if it doesn't exist
        if not self.pc.has_index(self.index_name):
            self.pc.create_index(
                name=self.index_name,
                dimension=dimension,
                metric="dotproduct",
                spec=ServerlessSpec(
                    cloud="aws",
                    region="us-east-1"
                )
            )

        # Wait until index is ready
        while not self.pc.describe_index(
            self.index_name
        ).status["ready"]:
            time.sleep(1)

        info = self.pc.describe_index(self.index_name)

        if info.dimension != dimension:
            raise ValueError(
                f"Expected dimension {dimension}, "
                f"but index has {info.dimension}"
            )

        if info.metric != "dotproduct":
            raise ValueError(
                "Hybrid search requires dotproduct metric"
            )

        self.index = self.pc.Index(self.index_name)

        self.bm25 = BM25Encoder()
        self.namespace = None

        self.bm25_path = (
            Path(__file__).parent / "bm25.json"
        )

    def index_documents(self, chunks):

        texts = [chunk.page_content for chunk in chunks]

        if not texts:
            raise ValueError("No document chunks found")

        self.namespace = str(uuid4())

        # Train sparse encoder
        self.bm25.fit(texts)
        self.bm25.dump(str(self.bm25_path))

        # Generate both types of embeddings
        dense_vectors = self.embedding_model.embed_documents(
            texts
        )

        sparse_vectors = self.bm25.encode_documents(
            texts
        )

        vectors = []

        for i, chunk in enumerate(chunks):

            vectors.append({
                "id": f"chunk-{i}",
                "values": dense_vectors[i],
                "sparse_values": sparse_vectors[i],  # type: ignore
                "metadata": {
                    "text": chunk.page_content,
                    "page": chunk.metadata.get("page", 0)
                }
            })

        # Upload in batches
        for start in range(0, len(vectors), 100):
            self.index.upsert(
                vectors=vectors[start:start + 100],
                namespace=self.namespace
            )

        return len(vectors)

    def search(self, query, top_k=4, alpha=0.5):

        if not self.namespace:
            raise ValueError("No document loaded")

        if not 0 <= alpha <= 1:
            raise ValueError("Alpha must be between 0 and 1")

        dense = self.embedding_model.embed_query(query)

        sparse = self.bm25.encode_queries(query)

        dense = [
            value * alpha for value in dense
        ]

        sparse = {
            "indices": sparse["indices"],  # type: ignore
            "values": [
                value * (1 - alpha)
                for value in sparse["values"]  # type: ignore
            ]
        }

        kwargs = {
            "namespace": self.namespace,
            "vector": dense,
            "top_k": top_k,
            "include_metadata": True
        }

        if alpha < 1 and sparse["indices"]:
            kwargs["sparse_vector"] = sparse

        results = self.index.query(**kwargs)

        return [
            Document(
                page_content=match.metadata["text"],  # type: ignore
                metadata={
                    "page": match.metadata.get("page", 0),  # type: ignore
                    "score": match.score
                }
            )
            for match in results.matches
        ]

    def restore(self, namespace):

        self.bm25 = BM25Encoder().load(
            str(self.bm25_path)
        )

        self.namespace = namespace

    def clear(self):

        if self.namespace:
            self.index.delete(
                delete_all=True,
                namespace=self.namespace
            )

        self.namespace = None
        self.bm25 = BM25Encoder()
        self.bm25_path.unlink(missing_ok=True)
